"""Caché de validadores para GET (opt-in: ``Config.http_cache`` / ``make_fetcher(http_cache=...)``).

Una re-lectura de una página estática baja el cuerpo entero aunque no haya cambiado. Esta caché guarda el cuerpo con
su ``ETag``/``Last-Modified`` y su sha256; la siguiente petición manda ``If-None-Match``/``If-Modified-Since`` y un
``304`` reusa el cuerpo guardado, sin bajarlo.

Decisiones (y por qué):

* **La clave incluye la identidad.** ``sha256(url, UA, idioma, huella de las cookies y cabeceras de almacenamiento web
  que se mandan, cliente y proxy de salida sin contraseña)``. Una entrada de una cuenta NUNCA sirve a otra: con solo
  ``Last-Modified`` un ``304`` de la cuenta B no dice que su página sea igual a la de A. Lo mismo entre proxies de
  países distintos (:func:`via_de`). Las cabeceras que nombra ``Vary`` se guardan con su valor y, si al revalidar no
  coinciden, no se manda ningún validador.
* **Un ``200`` que ya no se puede guardar borra la entrada vieja** (pasó a ``no-store``, trae ``Set-Cookie``, perdió los
  validadores): no se vuelve a ofrecer un cuerpo que el sitio dejó de permitir guardar.
* **No se guarda** (todo lo demás sí): ``Vary: *``, ``Cache-Control: no-store``, una respuesta con ``Set-Cookie``,
  una que no sea 200, una con redirecciones (el ``304`` de otra URL no valdría), una sin ``ETag`` ni
  ``Last-Modified``, o una que pase del tope por entrada.
* **RN-02 / evidencia.** Un ``304`` sin entrada válida (archivo borrado, sha256 que no cuadra, redirección en medio)
  NO es éxito: se repite el GET sin validadores. La respuesta de una revalidación lleva ``revalidated=True``,
  ``network_status=304`` y ``body_sha256`` (el del cuerpo guardado): nunca se presenta como una captura fresca.
* **Secreto.** El cuerpo de una página autenticada es material sensible: el cuerpo de una entrada con identidad (con
  cookies) y TODOS los metadatos van sellados como las cookies de sesión (:mod:`talos.session_cookies`: DPAPI en
  Windows; sin DPAPI, AES-256-GCM atado al nombre de la entrada si hay clave de sellado (:mod:`talos.seal`), si no 0600
  en claro; si DPAPI falla NO se escribe en claro) y los nombres de archivo son hashes (no filtran la URL). Una carpeta
  que ya se selló con AES lleva la marca ``.sealed``: sin clave no guarda nada en claro ahí (no se baja al claro).
  El cuerpo de una petición anónima (pública) va sin sellar (DPAPI cuesta ~23 ms por cada 300 KB, más que bajar el
  cuerpo en loopback) pero su sha256 viaja en los metadatos sellados (con MAC): un cuerpo plantado o alterado no cuadra
  y se trata como entrada inválida (RN-02).
* **Tope** de la carpeta (LRU por bytes: lo más antiguo sin usar sale primero) y por entrada.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from ._atomico import reemplazar
from .metrics import get_logger

log = get_logger("talos.httpcache")

MAX_BYTES = 64 * 1024 * 1024          # tope de la carpeta
MAX_ENTRY_BYTES = 8 * 1024 * 1024     # tope por entrada
_PART_HUERFANO_S = 600.0              # temporal de una escritura que no terminó (proceso muerto a mitad): se borra
_VERSION = 1
# Cabeceras de la respuesta que NO se guardan (la decodificación ya se aplicó al cuerpo; las cookies, nunca).
_NO_GUARDAR = {"set-cookie", "set-cookie2", "content-encoding", "content-length", "transfer-encoding", "connection",
               "keep-alive"}
_PROPOSITO = "http-cache"
_MARCA = ".sealed"                    # la carpeta ya se selló con AES: sin clave no se escribe en claro aquí


def resolver_carpeta(valor: Any, storage_dir: Any = None) -> Optional[Path]:
    """Carpeta de la caché: ``None``/``False`` = apagada; ``True`` = ``<storage_dir>/http_cache``; texto o ruta = esa."""
    if valor is None or valor is False or valor == "":
        return None
    if valor is True:
        if storage_dir is None:
            raise ValueError("http_cache=True necesita Config.storage_dir; pasa una carpeta")
        return Path(storage_dir) / "http_cache"
    return Path(valor)


def con_clave(carpeta: Optional[Path], cfg: Any) -> "Path | HttpCache | None":
    """Con ``Config.seal_key``, la caché ya armada con esa clave (``make_fetcher`` la acepta tal cual); sin ella, la
    carpeta sin cambios (la clave, si hay, sale de ``TALOS_SEAL_KEY``/``TALOS_SEAL_KEY_FILE``)."""
    clave = getattr(cfg, "seal_key", None)
    if carpeta is None or clave is None:
        return carpeta
    return HttpCache(carpeta, seal_key=clave)


def _bajo(h: Any, nombre: str) -> Optional[str]:
    try:
        v = h.get(nombre)
        if v is None and hasattr(h, "items"):
            n = nombre.lower()
            v = next((x for k, x in h.items() if str(k).lower() == n), None)
        return None if v is None else str(v)
    except Exception:  # noqa: BLE001
        return None


def huella_identidad(*partes: Optional[str]) -> str:
    """Huella de lo que identifica a quien pide (cookies, cabeceras de almacenamiento): sin nada = ``anon``."""
    reales = [p for p in partes if p]
    if not reales:
        return "anon"
    return hashlib.sha256("\x00".join(reales).encode("utf-8", "replace")).hexdigest()


def via_de(cliente: str, proxy: Optional[str]) -> str:
    """Por dónde sale la petición: el cliente (curl_cffi y httpx mandan otro ``Accept`` y otra UA real) y el proxy de
    salida SIN la contraseña. El usuario sí cuenta: muchos proveedores eligen ahí el país, y un sitio que cambia el
    contenido por país sin ``Vary`` y con solo ``Last-Modified`` respondería ``304`` con el cuerpo de otro país. La
    contraseña no entra en la clave, porque el nombre del archivo es ese hash y se podría adivinar fuera de línea."""
    if not proxy:
        return cliente or ""
    try:
        p = urlsplit(str(proxy))
        host = (p.hostname or "") + (f":{p.port}" if p.port else "")
        return f"{cliente}|{p.scheme}://{(p.username + '@') if p.username else ''}{host}"
    except ValueError:                                    # un proxy que no se entiende no comparte entradas con nadie
        return f"{cliente}|proxy-ilegible"


def clave_de(url: str, identidad: str, user_agent: str, lang: str, via: str = "") -> str:
    return hashlib.sha256("\x00".join(["v1", url, identidad, user_agent or "", lang or "", via or ""])
                          .encode("utf-8", "replace")).hexdigest()


def valores_vary(nombres: List[str], pedido: Dict[str, str], identidad: str) -> Dict[str, str]:
    """Valor, en la petición ACTUAL, de cada cabecera que nombra ``Vary`` (cookie/authorization = la huella)."""
    out = {}
    for n in nombres:
        n = n.lower()
        out[n] = identidad if n in ("cookie", "authorization") else str(pedido.get(n, ""))
    return out


def nombres_vary(resp: Any) -> Optional[List[str]]:
    """Nombres de ``Vary`` en minúsculas; ``None`` si es ``*`` (no cacheable)."""
    v = _bajo(getattr(resp, "headers", None), "vary")
    if not v:
        return []
    nombres = [x.strip().lower() for x in v.split(",") if x.strip()]
    return None if "*" in nombres else nombres


def _no_store(resp: Any) -> bool:
    cc = (_bajo(getattr(resp, "headers", None), "cache-control") or "").lower()
    return "no-store" in re.split(r"[\s,]+", cc)


class HttpCache:
    """Carpeta de entradas ``<hash>.meta`` + ``<hash>.body`` (ambas selladas). Seguro entre hilos de un proceso."""

    def __init__(self, carpeta: "str | Path", *, max_bytes: int = MAX_BYTES, max_entry_bytes: int = MAX_ENTRY_BYTES,
                 seal_key: Any = None):
        from .seal import coerce_key
        self.dir = Path(carpeta)
        self.max_bytes = int(max_bytes)
        self.max_entry_bytes = int(max_entry_bytes)
        self._lock = threading.Lock()
        self._key = coerce_key(seal_key, "seal_key")    # None = TALOS_SEAL_KEY / TALOS_SEAL_KEY_FILE
        self._marcada = False

    # -- archivos ---------------------------------------------------------------------------------------------
    def _ruta(self, clave: str, ext: str) -> Path:
        return self.dir / f"{clave}.{ext}"

    def _escribir(self, ruta: Path, datos: bytes, sellar: bool = True) -> None:
        from .seal import MAGIC, is_sealed
        from .session_cookies import _seal
        marca = self.dir / _MARCA
        blob = (_seal(datos, purpose=_PROPOSITO, context=ruta.name, key=self._key, guard=marca, what="http_cache")
                if sellar else datos)
        if sellar and not self._marcada and is_sealed(blob):      # la carpeta ya no se baja al claro sin clave
            if not marca.exists():
                fd = os.open(str(marca), os.O_WRONLY | os.O_CREAT, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(MAGIC)
            self._marcada = True
        fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".part", dir=str(self.dir))   # 0600 en POSIX
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(blob)
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            reemplazar(tmp, ruta)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _leer(self, ruta: Path, sellado: bool = True, leido: Optional[list] = None) -> Optional[bytes]:
        from .session_cookies import _unseal
        try:
            crudo = ruta.read_bytes()
            claro = _unseal(crudo, purpose=_PROPOSITO, context=ruta.name, key=self._key) if sellado else crudo
        except Exception:  # noqa: BLE001 — ausente, corrupto o de otro usuario: no hay entrada
            return None
        if leido is not None:
            leido.append(crudo)
        return claro

    def _reatar(self, ruta: Path, leido: list, claro: bytes) -> None:
        """Un ``TSC1D`` (DPAPI de antes del atado) ya validado (los metadatos por su ``clave``, el cuerpo por su
        sha256) queda atado a su archivo en esta misma lectura (:func:`talos.session_cookies.rebind_v1`). Con el
        candado de la caché; entre procesos no hay otro: si el archivo cambió desde la lectura no se toca, y un
        metadato viejo sobre un cuerpo nuevo no cuadra (sha256) y se vuelve a pedir (RN-02)."""
        from .session_cookies import _MAGIC_DPAPI_V1, rebind_v1
        if leido and leido[0].startswith(_MAGIC_DPAPI_V1):
            with self._lock:
                rebind_v1(ruta, leido[0], claro, purpose=_PROPOSITO, context=ruta.name, tmp_prefix=".tmp_",
                          tmp_suffix=".part")

    # -- API --------------------------------------------------------------------------------------------------
    def buscar(self, clave: str) -> Optional[dict]:
        """Metadatos de la entrada (validadores, vary, sha256...) o ``None``. No lee el cuerpo."""
        leido: list = []
        crudo = self._leer(self._ruta(clave, "meta"), leido=leido)
        if crudo is None:
            return None
        try:
            meta = json.loads(crudo.decode("utf-8"))
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(meta, dict) or meta.get("version") != _VERSION or meta.get("clave") != clave:
            return None
        self._reatar(self._ruta(clave, "meta"), leido, crudo)
        return meta

    def cuerpo(self, clave: str, meta: dict) -> Optional[bytes]:
        """Cuerpo guardado, o ``None`` si falta o su sha256 no cuadra con el de los metadatos (RN-02)."""
        leido: list = []
        sellado = bool(meta.get("sellado", True))
        cuerpo = self._leer(self._ruta(clave, "body"), sellado, leido)
        if cuerpo is None or hashlib.sha256(cuerpo).hexdigest() != meta.get("sha256"):
            return None
        if sellado:                                       # un cuerpo público que empiece por «TSC1D» no se toca
            self._reatar(self._ruta(clave, "body"), leido, cuerpo)
        try:                                              # lo usado sube en el LRU
            os.utime(self._ruta(clave, "meta"), None)
        except OSError:
            pass
        return cuerpo

    def borrar(self, clave: str) -> None:
        for ext in ("meta", "body"):
            try:
                self._ruta(clave, ext).unlink()
            except OSError:
                pass

    def guardar(self, clave: str, *, url: str, cuerpo: bytes, headers: Dict[str, str], etag: Optional[str],
                last_modified: Optional[str], vary: Dict[str, str], sellar: bool = True) -> bool:
        """Guarda la entrada. ``False`` si no cabe (tope por entrada) o no se pudo sellar (falla cerrado)."""
        if len(cuerpo) > self.max_entry_bytes or len(cuerpo) > self.max_bytes:
            return False
        meta = {"version": _VERSION, "clave": clave, "url": url, "etag": etag, "last_modified": last_modified,
                "vary": vary, "sellado": bool(sellar), "sha256": hashlib.sha256(cuerpo).hexdigest(), "bytes": len(cuerpo),
                "headers": {k: v for k, v in headers.items() if k.lower() not in _NO_GUARDAR}}
        with self._lock:
            try:
                self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                self._escribir(self._ruta(clave, "body"), cuerpo, sellar)
                self._escribir(self._ruta(clave, "meta"), json.dumps(meta, ensure_ascii=False).encode("utf-8"))
            except Exception as exc:  # noqa: BLE001 — DPAPI/disco: sin caché, nunca en claro
                from .session_cookies import SessionFileError
                log.warning("caché HTTP: no se guardó la entrada (%s)",       # los de sellado no llevan contenido
                            str(exc) if isinstance(exc, SessionFileError) else type(exc).__name__)
                self.borrar(clave)
                return False
            self._recortar()
        return True

    def _recortar(self) -> None:
        """LRU por bytes: borra las entradas menos usadas hasta caber en ``max_bytes``. Un ``.tmp_*.part`` sin tocar
        hace más de ``_PART_HUERFANO_S`` es de una escritura que no terminó (el proceso murió entre escribirlo y
        renombrarlo): se borra. Antes nadie lo borraba ni lo contaba en el tope (hasta 8 MiB por entrada). Los
        recientes no se tocan: pueden ser la escritura en curso de otro proceso."""
        grupos: Dict[str, List[Tuple[Path, int, float]]] = {}
        try:
            archivos = list(self.dir.iterdir())
        except OSError:
            return
        viejo = time.time() - _PART_HUERFANO_S
        for p in archivos:
            if p.suffix == ".part" and p.name.startswith(".tmp_"):
                try:
                    if p.stat().st_mtime < viejo:
                        p.unlink()
                except OSError:
                    pass
                continue
            if p.suffix not in (".meta", ".body"):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            grupos.setdefault(p.stem, []).append((p, st.st_size, st.st_mtime))
        total = sum(t for g in grupos.values() for _p, t, _m in g)
        if total <= self.max_bytes:
            return
        # el uso se marca en el .meta; sin él (huérfano) la entrada es lo primero en salir
        orden = sorted(grupos.items(), key=lambda kv: max((m for p, _t, m in kv[1] if p.suffix == ".meta"),
                                                          default=0.0))
        for _stem, g in orden:
            if total <= self.max_bytes:
                break
            for p, t, _m in g:
                try:
                    p.unlink()
                    total -= t
                except OSError:
                    pass


class _Cabeceras(dict):
    """Cabeceras guardadas, con búsqueda sin distinguir mayúsculas."""

    def __init__(self, d: Dict[str, str]):
        super().__init__({str(k).lower(): v for k, v in d.items()})

    def get(self, k, default=None):
        return super().get(str(k).lower(), default)

    def __getitem__(self, k):
        return super().__getitem__(str(k).lower())

    def __contains__(self, k):
        return super().__contains__(str(k).lower())

    def get_list(self, k):
        v = self.get(k)
        return [] if v is None else [v]


class RespRevalidada:
    """Respuesta reconstruida de la caché tras un ``304``. Se ve como un 200 con el cuerpo guardado, pero NO es una
    captura fresca: ``revalidated=True``, ``network_status=304`` y ``body_sha256`` (el del cuerpo guardado)."""

    revalidated = True
    network_status = 304
    request = None                                        # no hubo petición cuyo cuerpo sea este: sin WARC fresco
    reason = "OK (revalidada)"

    def __init__(self, url: str, content: bytes, headers: Dict[str, str], sha256: str, talos: Any):
        self.url = url
        self.content = content
        self.headers = _Cabeceras(headers)
        self.body_sha256 = sha256
        self.talos = talos
        self.status_code = 200
        self.ok = True
        m = re.search(r"charset=([\w.\-]+)", self.headers.get("content-type", "") or "", re.I)
        self.encoding = (m.group(1) if m else None) or "utf-8"

    @property
    def text(self) -> str:
        try:
            return self.content.decode(self.encoding, "replace")
        except LookupError:
            return self.content.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.text)

    def close(self) -> None:
        return None
