"""Caché de subrecursos INYECTADA (``Config.resource_cache``): compartida por todos los navegadores o una por
identidad, en RAM caliente y en disco.

Por qué (medido; ``bench/cache_tope.py``, ``bench/cache_inyectada.py``):

* Chromium guarda una caché por perfil y ``--disk-cache-size`` no la acota (solo rechaza las entradas de más de 1/8
  del tope; headless-shell lo ignora): con N navegadores son N cachés que crecen y guardan N veces el mismo
  ``jquery.js``.
* Con una ruta puesta en el contexto (``block_resources``, ``block_private_networks``) Chromium no usa su caché: cada
  visita vuelve a bajar todo.

Cómo: una ruta de contexto (``context.route``) para los subrecursos estáticos (``script``, ``stylesheet``, ``image``,
``font``) responde con ``route.fulfill`` lo que ya tiene, y un oyente de ``requestfinished`` guarda lo que llegó
ENTERO de la red (una respuesta cortada termina en ``requestfailed`` y no se guarda). Tres niveles, en este orden:

1. **RAM** (caliente): UNA LRU por proceso con un solo tope (``resource_cache_ram_mb``) para todas las cachés y todos
   los ``TalosBrowser`` del proceso, haya uno o cuarenta navegadores. Un acierto aquí no toca el disco. Las claves
   llevan la carpeta de su caché: dos identidades separadas no se ven entre sí.
2. **Disco**: índice SQLite (WAL, varios procesos a la vez) más un archivo por CONTENIDO (nombre = sha256 del cuerpo:
   el mismo recurso se guarda una vez aunque lo pidan diez navegadores o tres sitios). Tope (``resource_cache_max_mb``)
   LRU por entrada: al pasarlo se va primero lo vencido, luego lo menos usado, hasta el 90 % del tope. Sobrevive a
   reinicios.
3. **Red**: lo que no está (o venció) sigue su camino por la red de Chromium (``route.fallback``), con su huella TLS,
   su proxy y sus cookies de siempre.

Los topes cuentan por entrada su cuerpo, sus cabeceras y un fijo (:data:`_FIJO`): miles de entradas vacías con
cabeceras grandes no lo pasan. Es una cota superior: el disco real es menor, porque un cuerpo repetido se guarda una
sola vez aunque cuente en cada entrada.

Dos alcances (``resource_cache_scope``):

* ``"shared"``: una carpeta para todos los navegadores (``<storage_dir>/resource_cache`` o la que se pase) y un tope
  GLOBAL. Como lo que guarda una identidad lo usa otra, solo se guarda lo que una caché COMPARTIDA puede guardar
  (RFC 9111 §3): ni ``private`` ni la respuesta a una petición con ``Authorization`` o ``Cookie`` sin ``public``/
  ``s-maxage``/``must-revalidate`` (un ``/me.js`` armado con la cookie de A no le llega a B).
* ``"identity"``: cada identidad tiene la suya dentro de su perfil (``<perfil>/TalosResourceCache``), como sus
  cookies, y el tope es POR identidad. Es una caché privada: guarda también ``private`` e ignora ``s-maxage``.

En los dos: GET, 200, sin ``Range``/``Content-Range``, con vida explícita (``s-maxage``/``max-age``/``Expires``) o
heurística (10 % de la edad de ``Last-Modified``, como Chromium; aquí con tope de un día), menos la edad (la mayor
entre ``Age`` y ``ahora − Date``). Nunca se guarda ``no-store``, ``no-cache``, una respuesta con ``Set-Cookie``,
``Vary: *``/``Cookie``/``Authorization``, ni lo que pase del tope por entrada. La clave lleva el sitio de nivel
superior y el ``Origin`` de la petición (Chromium también particiona su caché por sitio superior): lo guardado bajo
``a.com`` no se sirve dentro de ``b.com``.

RN-02 y evidencia: un cuerpo cuyo sha256 no cuadra (archivo alterado o a medias) no se sirve, la entrada se borra y la
petición va a la red. Lo vencido no se sirve: se vuelve a pedir entero y se reemplaza (no hay revalidación con
``304``: con la caché de Chromium apagada la página no tendría el cuerpo). Una respuesta servida desde aquí lleva la
cabecera :data:`MARCA` con un valor aleatorio de este proceso (:data:`MARCA_VALOR`); el alto por host
(:mod:`talos.hostgate`) no la cuenta como respuesta del servidor, y un servidor no puede imitarla.

Límites: solo pasan por Python las URL cuya ruta termina en una extensión estática (:data:`PATRON`); las demás
peticiones no pagan la ida y vuelta al manejador, pero tampoco se cachean, y con la ruta puesta Chromium tampoco las
cachea. Una ruta de PÁGINA que llama ``continue_()`` esconde sus peticiones a esta ruta de contexto (el ``WriteGuard``
de las recetas deja seguir las lecturas con ``fallback()``, que no lo hace). Las peticiones de un service worker no pasan por las rutas. En un contexto ajeno
(``cdp_default_context``) la ruta atiende también las pestañas del dueño mientras Talos lo usa; al salir se quita.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from collections import OrderedDict
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from .metrics import get_logger

log = get_logger("talos.resourcecache")

ALCANCES = ("shared", "identity")
CARPETA_PERFIL = "TalosResourceCache"
MARCA = "x-talos-cache"
MARCA_VALOR = secrets.token_hex(12)  # por proceso: un servidor que mande la cabecera no se hace pasar por la caché
TIPOS = frozenset({"script", "stylesheet", "image", "font"})
# Solo estas URL pasan por el manejador de Python; el resto sigue en el driver sin ida y vuelta.
PATRON = re.compile(r"^[^?#]*\.(?:js|mjs|css|png|jpe?g|gif|webp|avif|svg|ico|bmp|woff2?|ttf|otf|eot)(?:[?#].*)?$",
                    re.IGNORECASE)
MAX_ENTRY_BYTES = 8 * 1024 * 1024
_FIJO = 256                          # lo que cuesta una entrada aparte de su cuerpo y cabeceras (índice, objetos)
_VIDA_HEURISTICA_MAX_S = 86400
_BAJAR_A = 0.9                       # al pasar el tope de disco se recorta hasta el 90 %: no recortar en cada guardado
_TOCAR_CADA_S = 60.0                 # «usado» del disco se actualiza como mucho cada 60 s por entrada
_HUERFANO_S = 600.0                  # archivos sin índice (proceso muerto a medias): se borran pasados 10 min
_PAUSA_DISCO_S = 60.0                # tras un error del disco que no es pasajero, se vuelve a probar a los 60 s
DRENAR_S = 1.0                       # al cerrar el contexto, cuánto se espera a que terminen sus guardados
_ESQUEMA = 2                         # PRAGMA user_version del índice; otro valor = caché vieja, se rehace
_VERSION = 1                         # de la clave
_SHA = re.compile(r"[0-9a-f]{64}")
_NO_REENVIAR = {"set-cookie", "set-cookie2", "content-encoding", "content-length", "transfer-encoding", "connection",
                "keep-alive", MARCA}
_VARY_NO = {"*", "cookie", "authorization"}


def es_acierto(resp: Any) -> bool:
    """¿Esta respuesta la sirvió la caché de este proceso? (la cabecera con el valor aleatorio del proceso)."""
    try:
        return (getattr(resp, "headers", None) or {}).get(MARCA) == MARCA_VALOR
    except Exception:  # noqa: BLE001
        return False


def resolver_carpeta(valor: Any, storage_dir: Any = None, *, scope: str = "shared",
                     profile_dir: Any = None) -> Optional[Path]:
    """Carpeta de la caché: ``None``/``False`` = apagada. Con ``scope="shared"``: ``True`` =
    ``<storage_dir>/resource_cache``, texto o ruta = esa carpeta. Con ``scope="identity"``:
    ``<profile_dir>/TalosResourceCache`` (el perfil de la identidad) para ``True``; una ruta explícita siempre es
    esa carpeta (compartida)."""
    if valor is None or valor is False or valor == "":
        return None
    if scope == "identity" and not (isinstance(valor, (str, Path)) and valor is not True):
        if profile_dir is None:
            raise ValueError("resource_cache_scope='identity' necesita el perfil de la identidad")
        return Path(profile_dir) / CARPETA_PERFIL
    if valor is True:
        if storage_dir is None:
            raise ValueError("resource_cache=True necesita Config.storage_dir; pasa una carpeta")
        return Path(storage_dir) / "resource_cache"
    return Path(valor)


def _directivas(cc: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for parte in (cc or "").split(","):
        k, _, v = parte.strip().partition("=")
        if k.strip():
            out[k.strip().lower()] = v.strip().strip('"')
    return out


def _fecha(v: Optional[str]) -> Optional[float]:
    if not v:
        return None
    try:
        return parsedate_to_datetime(v).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def vida_util(cab_resp: Dict[str, str], cab_req: Dict[str, str], ahora: Optional[float] = None, *,
              compartida: bool = True) -> float:
    """Segundos que la respuesta sigue fresca (cabeceras en minúscula); 0 = no se guarda. ``compartida`` aplica las
    reglas de una caché compartida (sin ``private``, ``Authorization``/``Cookie`` solo con permiso explícito,
    ``s-maxage`` manda); si no, las de una privada. La edad es la mayor entre ``Age`` y ``ahora − Date``
    (RFC 9111 §4.2.3, sin el retardo de la petición)."""
    ahora = time.time() if ahora is None else ahora
    cc = _directivas(cab_resp.get("cache-control", ""))
    if {"no-store", "no-cache"} & cc.keys() or (compartida and "private" in cc):
        return 0.0
    if "cache-control" not in cab_resp and "no-cache" in cab_resp.get("pragma", "").lower():
        return 0.0
    if "set-cookie" in cab_resp or "set-cookie2" in cab_resp:
        return 0.0
    if (compartida and ("authorization" in cab_req or "cookie" in cab_req)
            and not ({"public", "s-maxage", "must-revalidate"} & cc.keys())):
        return 0.0
    vary = {v.strip().lower() for v in cab_resp.get("vary", "").split(",") if v.strip()}
    if vary & _VARY_NO:
        return 0.0
    vida: Optional[float] = None
    for k in (("s-maxage", "max-age") if compartida else ("max-age",)):
        if k in cc:
            try:
                vida = float(max(0, int(cc[k])))
            except ValueError:
                return 0.0
            break
    fecha_resp = _fecha(cab_resp.get("date"))
    fecha = fecha_resp or ahora
    if vida is None and "expires" in cab_resp:
        exp = _fecha(cab_resp.get("expires"))
        vida = max(0.0, exp - fecha) if exp is not None else 0.0
    if vida is None and "last-modified" in cab_resp:
        lm = _fecha(cab_resp.get("last-modified"))
        vida = min(max(0.0, (fecha - lm) / 10.0), _VIDA_HEURISTICA_MAX_S) if lm is not None else 0.0
    if vida is None:
        return 0.0
    try:
        edad = max(0.0, float(cab_resp.get("age") or 0))
    except ValueError:
        edad = 0.0
    if fecha_resp is not None:
        edad = max(edad, ahora - fecha_resp)          # edad aparente: un Date de hace dos horas ya gastó dos horas
    return max(0.0, vida - edad)


def sitio_superior(req: Any) -> Optional[str]:
    """``esquema://host`` de la página de nivel superior de la petición; ``None`` si no se sabe (service worker,
    ``about:blank``): sin sitio no se usa la caché."""
    try:
        u = urlsplit(req.frame.page.main_frame.url)
    except Exception:  # noqa: BLE001
        return None
    if u.scheme not in ("http", "https") or not u.hostname:
        return None
    return f"{u.scheme}://{u.hostname}"


def clave_de(sitio: str, url: str, origin: str = "") -> str:
    return hashlib.sha256(f"v{_VERSION}\n{sitio}\n{origin}\n{url}".encode("utf-8", "surrogatepass")).hexdigest()


def _costo(n_cuerpo: int, cabeceras_json: str, vary_json: str) -> int:
    return n_cuerpo + len(cabeceras_json) + len(vary_json) + _FIJO


class _Entrada:
    __slots__ = ("status", "cabeceras", "vary", "vence", "sha", "cuerpo", "costo")

    def __init__(self, status: int, cabeceras: Dict[str, str], vary: Dict[str, str], vence: float, sha: str,
                 cuerpo: Optional[bytes] = None):
        self.status, self.cabeceras, self.vary, self.vence, self.sha, self.cuerpo = (
            status, cabeceras, vary, vence, sha, cuerpo)
        self.costo = _costo(len(cuerpo or b""), json.dumps(cabeceras), json.dumps(vary))

    def casa(self, cab_req: Dict[str, str]) -> bool:
        return all((cab_req.get(k) or "") == v for k, v in self.vary.items())


class _Ram:
    """LRU en memoria por costo de entrada (una por proceso: :func:`_ram_global`)."""

    def __init__(self, max_bytes: int):
        self.max_bytes = max(0, int(max_bytes))
        self._d: "OrderedDict[str, _Entrada]" = OrderedDict()
        self.bytes = 0
        self._lock = threading.Lock()

    def get(self, clave: str) -> Optional[_Entrada]:
        with self._lock:
            e = self._d.get(clave)
            if e is not None:
                self._d.move_to_end(clave)
            return e

    def put(self, clave: str, e: _Entrada) -> None:
        n = e.costo + len(clave)
        with self._lock:
            self._quitar(clave)
            if n > self.max_bytes:
                return
            self._d[clave] = e
            self.bytes += n
            while self.bytes > self.max_bytes and self._d:
                k, sale = self._d.popitem(last=False)
                self.bytes -= sale.costo + len(k)

    def _quitar(self, clave: str) -> None:
        viejo = self._d.pop(clave, None)
        if viejo is not None:
            self.bytes -= viejo.costo + len(clave)

    def drop(self, clave: str) -> None:
        with self._lock:
            self._quitar(clave)

    def drop_prefijo(self, prefijo: str) -> None:
        with self._lock:
            for k in [k for k in self._d if k.startswith(prefijo)]:
                self._quitar(k)


_RAM: Optional[_Ram] = None
_RAM_LOCK = threading.Lock()


def _ram_global(max_bytes: int) -> _Ram:
    """La LRU del proceso. Su tope es el mayor que haya pedido una caché (un solo tope para todas)."""
    global _RAM
    with _RAM_LOCK:
        if _RAM is None:
            _RAM = _Ram(max_bytes)
        elif max_bytes > _RAM.max_bytes:
            _RAM.max_bytes = int(max_bytes)
        return _RAM


def _pasajero(exc: BaseException) -> bool:
    """``SQLITE_BUSY``/``locked``: otro proceso tiene el índice ocupado más que el ``timeout``. Se salta esta
    operación; el disco sigue en uso."""
    return isinstance(exc, sqlite3.OperationalError) and any(
        s in str(exc).lower() for s in ("locked", "busy"))


class _Disco:
    """Índice SQLite (una conexión por hilo, WAL) + un archivo por contenido en ``cuerpos/``.

    Los archivos se crean y se borran con el candado de escritura del índice tomado (``BEGIN IMMEDIATE``): un
    proceso que recorta no borra el cuerpo que otro acaba de volver a usar."""

    def __init__(self, carpeta: Path, max_bytes: int):
        self.carpeta = Path(carpeta)
        self.cuerpos = _ruta_larga(self.carpeta / "cuerpos")
        self.max_bytes = max(0, int(max_bytes))
        self._local = threading.local()
        self._roto_hasta = 0.0
        self.cuerpos.mkdir(parents=True, exist_ok=True)
        self._con()
        self._limpiar_huerfanos()
        # Y cada _HUERFANO_S mientras siga abierto: con la carpeta compartida, lo que deja un proceso que muere a
        # mitad de un put no lo barría nadie hasta la próxima apertura (un proceso largo no vuelve a abrir).
        self._barrer_en = time.time() + _HUERFANO_S

    @property
    def roto(self) -> bool:
        return time.time() < self._roto_hasta

    def romper(self) -> None:
        self._roto_hasta = time.time() + _PAUSA_DISCO_S

    def _con(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(str(self.carpeta / "indice.sqlite"), timeout=10, isolation_level=None)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            # El WAL crece hasta el checkpoint (1000 páginas = 4 MB por carpeta, una por identidad con «identity»)
            # y no se achica hasta cerrar: checkpoint a las 256 páginas y el archivo recortado a 1 MiB.
            con.execute("PRAGMA wal_autocheckpoint=256")
            con.execute("PRAGMA journal_size_limit=1048576")
            if con.execute("PRAGMA user_version").fetchone()[0] != _ESQUEMA:
                con.execute("BEGIN IMMEDIATE")
                try:
                    if con.execute("PRAGMA user_version").fetchone()[0] != _ESQUEMA:   # otro proceso pudo rehacerlo
                        con.execute("DROP TABLE IF EXISTS entradas")
                        con.execute("DROP TABLE IF EXISTS cuerpos")
                        con.execute("CREATE TABLE entradas (clave TEXT PRIMARY KEY, sha TEXT NOT NULL, "
                                    "status INTEGER NOT NULL, cabeceras TEXT NOT NULL, vary TEXT NOT NULL, "
                                    "vence REAL NOT NULL, bytes INTEGER NOT NULL, usado REAL NOT NULL)")
                        con.execute("CREATE INDEX entradas_sha ON entradas(sha)")
                        con.execute("CREATE INDEX entradas_usado ON entradas(usado)")
                        con.execute("CREATE TABLE cuerpos (sha TEXT PRIMARY KEY, bytes INTEGER NOT NULL)")
                        con.execute(f"PRAGMA user_version = {_ESQUEMA}")
                    con.execute("COMMIT")
                except BaseException:
                    con.execute("ROLLBACK")
                    raise
            self._local.con = con
        return con

    def cerrar(self) -> None:
        """Cierra la conexión de ESTE hilo (las de otros hilos se sueltan al terminar el hilo)."""
        con = getattr(self._local, "con", None)
        self._local.con = None
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass

    def _archivo(self, sha: str) -> Path:
        if not _SHA.fullmatch(sha or ""):
            raise ValueError("sha inválido en el índice")      # nunca una ruta armada con lo que diga el índice
        return self.cuerpos / f"{sha}.bin"

    def get(self, clave: str) -> Optional[_Entrada]:
        con = self._con()
        fila = con.execute("SELECT sha, status, cabeceras, vary, vence, usado FROM entradas WHERE clave = ?",
                           (clave,)).fetchone()
        if fila is None:
            return None
        sha, status, cab, vary, vence, usado = fila
        ahora = time.time()
        if vence <= ahora:
            return None
        if not _SHA.fullmatch(sha or ""):
            log.warning("resource_cache: entrada con sha inválido; descartada")
            con.execute("DELETE FROM entradas WHERE clave = ?", (clave,))
            return None
        try:
            cuerpo = self._archivo(sha).read_bytes()
        except OSError:
            # Lo borró un recorte de otro proceso (o alguien a mano): fuera esta entrada, y la red.
            self._descartar(con, clave, sha, alterado=False)
            return None
        if hashlib.sha256(cuerpo).hexdigest() != sha:
            log.warning("resource_cache: cuerpo alterado; entrada descartada")
            self._descartar(con, clave, sha, alterado=True)
            return None
        if ahora - usado > _TOCAR_CADA_S:
            try:
                con.execute("UPDATE entradas SET usado = ? WHERE clave = ?", (ahora, clave))
            except sqlite3.OperationalError:
                pass                                 # índice ocupado: el acierto vale igual, el LRU se toca otro día
        return _Entrada(status, json.loads(cab), json.loads(vary), vence, sha, cuerpo)

    def _descartar(self, con: sqlite3.Connection, clave: str, sha: str, *, alterado: bool) -> None:
        """Cuerpo que falta (solo esta entrada) o que no cuadra (todas las que lo usan y el archivo)."""
        con.execute("BEGIN IMMEDIATE")
        try:
            if alterado:
                con.execute("DELETE FROM entradas WHERE sha = ?", (sha,))
            else:
                con.execute("DELETE FROM entradas WHERE clave = ? AND sha = ?", (clave, sha))
            sigue = con.execute("SELECT 1 FROM entradas WHERE sha = ? LIMIT 1", (sha,)).fetchone()
            if sigue is None:
                con.execute("DELETE FROM cuerpos WHERE sha = ?", (sha,))
                if alterado:
                    self._borrar(sha)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise

    def put(self, clave: str, e: _Entrada) -> int:
        """Guarda la entrada; devuelve el costo de las entradas que salieron (vencidas o por el tope)."""
        cuerpo = e.cuerpo or b""
        if e.costo > self.max_bytes:
            return 0
        destino = self._archivo(e.sha)
        tmp = None
        if not destino.exists():                     # se escribe FUERA del candado; dentro solo se renombra
            fd, tmp = tempfile.mkstemp(dir=str(self.cuerpos), suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(cuerpo)
            except BaseException:
                _quitar_archivo(tmp)
                raise
        con = self._con()
        ahora = time.time()
        salen = 0
        con.execute("BEGIN IMMEDIATE")
        try:
            if destino.exists():
                try:
                    os.utime(destino)                # que el limpiador de huérfanos no se lo lleve justo ahora
                except OSError:
                    pass
            elif tmp is not None:
                os.replace(tmp, destino)
                tmp = None
            else:                                    # existía al mirar y un recorte ajeno lo borró: se escribe aquí
                _escribir(destino, cuerpo)
            viejo = con.execute("SELECT sha FROM entradas WHERE clave = ?", (clave,)).fetchone()
            con.execute("INSERT OR REPLACE INTO entradas VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (clave, e.sha, e.status, json.dumps(e.cabeceras), json.dumps(e.vary), e.vence, e.costo,
                         ahora))
            con.execute("INSERT INTO cuerpos VALUES (?, ?) ON CONFLICT(sha) DO NOTHING", (e.sha, len(cuerpo)))
            # La clave tenía otro cuerpo (la URL cambió de contenido): si ya nadie lo usa, fuera. Si no, quedaba en
            # disco sin contar para el tope (suma entradas) y el barrido de huérfanos no lo veía (seguía en «cuerpos»).
            if (viejo is not None and viejo[0] != e.sha
                    and con.execute("SELECT 1 FROM entradas WHERE sha = ? LIMIT 1", (viejo[0],)).fetchone() is None):
                con.execute("DELETE FROM cuerpos WHERE sha = ?", (viejo[0],))
                if _SHA.fullmatch(viejo[0] or ""):
                    self._borrar(viejo[0])
            total = con.execute("SELECT COALESCE(SUM(bytes), 0) FROM entradas").fetchone()[0]
            if total > self.max_bytes:
                salen = self._recortar(con, total, ahora, proteger=clave)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            if tmp is not None:
                _quitar_archivo(tmp)                 # otro proceso lo escribió primero
        if ahora >= self._barrer_en:
            self._barrer_en = ahora + _HUERFANO_S
            self._limpiar_huerfanos()
        return salen

    def _recortar(self, con: sqlite3.Connection, total: int, ahora: float, proteger: str) -> int:
        """Con el candado tomado: fuera lo vencido; si sigue por encima del 90 %, lo menos usado. Borra los cuerpos
        que quedan sin entradas (archivo incluido, antes del COMMIT)."""
        meta = int(self.max_bytes * _BAJAR_A)
        salen = con.execute("SELECT COALESCE(SUM(bytes), 0) FROM entradas WHERE vence <= ? AND clave != ?",
                            (ahora, proteger)).fetchone()[0]
        con.execute("DELETE FROM entradas WHERE vence <= ? AND clave != ?", (ahora, proteger))
        total -= salen
        if total > meta:
            fuera = []
            for clave, n in con.execute("SELECT clave, bytes FROM entradas WHERE clave != ? ORDER BY usado ASC",
                                        (proteger,)):
                if total <= meta:
                    break
                fuera.append(clave)
                total -= n
                salen += n
            con.executemany("DELETE FROM entradas WHERE clave = ?", [(k,) for k in fuera])
        for (sha,) in con.execute("SELECT sha FROM cuerpos WHERE sha NOT IN (SELECT sha FROM entradas)").fetchall():
            con.execute("DELETE FROM cuerpos WHERE sha = ?", (sha,))
            if _SHA.fullmatch(sha or ""):
                self._borrar(sha)
        return int(salen)

    def _borrar(self, sha: str) -> None:
        _quitar_archivo(self._archivo(sha))      # en uso por otro proceso (Windows): huérfano, lo limpia otra apertura

    def _limpiar_huerfanos(self) -> None:
        try:
            conocidos = {r[0] for r in self._con().execute("SELECT sha FROM cuerpos")}
            limite = time.time() - _HUERFANO_S
            for f in self.cuerpos.iterdir():
                sha = f.name.split(".", 1)[0]
                if (f.suffix == ".tmp" or sha not in conocidos) and f.stat().st_mtime < limite:
                    _quitar_archivo(f)
        except (OSError, sqlite3.Error):
            pass

    def bytes(self) -> int:
        """Lo que cuenta para el tope (cota superior del disco: un cuerpo repetido cuenta en cada entrada)."""
        return int(self._con().execute("SELECT COALESCE(SUM(bytes), 0) FROM entradas").fetchone()[0])

    def clear(self) -> None:
        con = self._con()
        con.execute("BEGIN IMMEDIATE")
        try:
            shas = [r[0] for r in con.execute("SELECT sha FROM cuerpos")]
            con.execute("DELETE FROM entradas")
            con.execute("DELETE FROM cuerpos")
            for sha in shas:
                if _SHA.fullmatch(sha or ""):
                    self._borrar(sha)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise


def _ruta_larga(p: Path) -> Path:
    r"""En Windows, la ruta absoluta con el prefijo ``\\?\``: una carpeta honda más ``<sha de 64>.bin`` pasa de
    MAX_PATH (260) y, sin ``LongPathsEnabled`` en el sistema, ``os.replace`` falla con WinError 3."""
    if os.name != "nt":
        return p
    s = os.path.abspath(str(p))
    if s.startswith("\\\\?\\"):
        return Path(s)
    if s.startswith("\\\\"):                       # \\servidor\recurso -> \\?\UNC\servidor\recurso
        return Path("\\\\?\\UNC\\" + s[2:])
    return Path("\\\\?\\" + s)


def _escribir(destino: Path, cuerpo: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(destino.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(cuerpo)
        os.replace(tmp, destino)
    except BaseException:
        _quitar_archivo(tmp)
        raise


def _quitar_archivo(p: Any) -> None:
    try:
        os.unlink(p)
    except OSError:
        pass


class ResourceCache:
    """La caché de una carpeta en este proceso (ver el docstring del módulo). Usar :meth:`para`."""

    _registro: Dict[str, "ResourceCache"] = {}
    _lock_reg = threading.Lock()
    efimera = False          # lo fija TalosBrowser al abrir con perfil sellado: la carpeta en RAM se borra al cerrar

    def __init__(self, carpeta: Any, max_disk_bytes: int, max_ram_bytes: int, *, compartida: bool = True,
                 max_entry_bytes: int = MAX_ENTRY_BYTES):
        self.carpeta = Path(carpeta)
        self.compartida = bool(compartida)
        self.max_entry_bytes = int(max_entry_bytes)
        self.ram: Optional[_Ram] = _ram_global(max_ram_bytes) if max_ram_bytes > 0 else None
        self._prefijo = os.path.normcase(os.path.abspath(str(self.carpeta))) + "\n"
        self.disco: Optional[_Disco] = None
        if max_disk_bytes > 0:
            try:
                self.disco = _Disco(self.carpeta, max_disk_bytes)
            except (OSError, sqlite3.Error) as exc:
                log.warning("resource_cache: disco no disponible (%s); solo RAM", type(exc).__name__)
        self.stats = {"ram": 0, "disco": 0, "red": 0, "guardadas": 0, "no_guardables": 0, "fuera_por_tope": 0,
                      "errores": 0}
        self._lock = threading.Lock()

    @classmethod
    def para(cls, carpeta: Any, max_disk_bytes: int, max_ram_bytes: int, *, compartida: bool = True
             ) -> "ResourceCache":
        """Una instancia por carpeta y por proceso (la primera fija el tope de disco y las reglas de esa carpeta)."""
        k = os.path.normcase(os.path.abspath(str(carpeta)))
        with cls._lock_reg:
            c = cls._registro.get(k)
            if c is None:
                c = cls._registro[k] = cls(carpeta, max_disk_bytes, max_ram_bytes, compartida=compartida)
            return c

    def olvidar(self) -> None:
        """Para una carpeta EFÍMERA (la caché dentro del perfil sellado, en RAM, que se borra al cerrar): la quita del
        registro del proceso, suelta sus entradas de la RAM caliente y cierra el índice. Sin esto, la siguiente
        apertura de esa identidad recibiría una caché con la carpeta ya borrada."""
        k = os.path.normcase(os.path.abspath(str(self.carpeta)))
        with ResourceCache._lock_reg:
            if ResourceCache._registro.get(k) is self:
                del ResourceCache._registro[k]
        if self.ram is not None:
            self.ram.drop_prefijo(self._prefijo)
        if self.disco is not None:
            self.disco.cerrar()

    def soltar(self) -> None:
        """Al cerrar un contexto: cierra el índice de ESTE hilo (el próximo uso lo reabre; la RAM caliente sigue). Sin
        esto cada identidad usada dejaba su ``indice.sqlite`` abierto (con ``-wal`` y ``-shm``: 3 handles) hasta salir
        del proceso, y en Windows su carpeta de perfil no se podía borrar ni mover con el contexto ya cerrado."""
        if self.disco is not None:
            self.disco.cerrar()

    def _contar(self, k: str, n: int = 1) -> None:
        with self._lock:
            self.stats[k] += n

    # ---- búsqueda y guardado -----------------------------------------------------------------------------------
    def buscar(self, clave: str, cab_req: Dict[str, str]) -> Optional[_Entrada]:
        k = self._prefijo + clave
        e = self.ram.get(k) if self.ram is not None else None
        if e is not None:
            if e.vence > time.time() and e.casa(cab_req):
                self._contar("ram")
                return e
            self.ram.drop(k)
        if self.disco is None or self.disco.roto:
            return None
        try:
            e = self.disco.get(clave)
        except (OSError, sqlite3.Error, ValueError) as exc:
            self._fallo_disco(exc)
            return None
        if e is None or not e.casa(cab_req):
            return None
        if self.ram is not None:
            self.ram.put(k, e)
        self._contar("disco")
        return e

    def guardar(self, clave: str, e: _Entrada) -> None:
        if self.ram is not None:
            self.ram.put(self._prefijo + clave, e)
        if self.disco is not None and not self.disco.roto:
            try:
                fuera = self.disco.put(clave, e)
            except (OSError, sqlite3.Error, ValueError) as exc:
                self._fallo_disco(exc)
                return
            if fuera:
                self._contar("fuera_por_tope", fuera)
        self._contar("guardadas")

    def _fallo_disco(self, exc: BaseException) -> None:
        self._contar("errores")
        if _pasajero(exc) or self.disco is None:
            return                                   # índice ocupado por otro proceso: solo se salta esta operación
        if not self.disco.roto:
            self.disco.romper()
            log.warning("resource_cache: disco en pausa %.0f s en este proceso (%s); sigue la RAM", _PAUSA_DISCO_S,
                        type(exc).__name__)

    def bytes_disco(self) -> int:
        return self.disco.bytes() if self.disco is not None and not self.disco.roto else 0

    def clear(self) -> None:
        """Vacía esta caché: su disco y sus entradas en la RAM del proceso."""
        if self.ram is not None:
            self.ram.drop_prefijo(self._prefijo)
        if self.disco is not None and not self.disco.roto:
            self.disco.clear()

    # ---- Playwright ------------------------------------------------------------------------------------------
    def instalar(self, ctx: Any) -> None:
        """Ruta y oyentes en el contexto. Registrar ANTES que las demás rutas del contexto: así corre la última y
        el bloqueador y la guarda SSRF deciden primero."""
        pend: set = set()        # lo que este contexto bajó de la red por esta caché y aún no terminó de guardarse

        def ruta(route: Any) -> None:            # un parámetro: Playwright mira la firma para decidir qué pasa
            self._ruta(route, pend)

        def terminada(req: Any) -> None:
            self._terminada(req, pend)

        def fallida(req: Any) -> None:
            pend.discard(req)

        ctx.route(PATRON, ruta)
        ctx.on("requestfinished", terminada)
        ctx.on("requestfailed", fallida)
        ctx.talos_resource_cache = self
        ctx.talos_resource_cache_h = (ruta, terminada, fallida, pend)   # los mismos objetos para quitarlos

    def desinstalar(self, ctx: Any) -> None:
        """Quita la ruta y los oyentes (contexto ajeno que sobrevive a Talos: ``cdp_default_context``)."""
        if getattr(ctx, "talos_resource_cache", None) is not self:
            return
        h = getattr(ctx, "talos_resource_cache_h", None)
        if h is not None:
            ruta, terminada, fallida, _ = h
            for quitar in (lambda: ctx.unroute(PATRON, ruta),
                           lambda: ctx.remove_listener("requestfinished", terminada),
                           lambda: ctx.remove_listener("requestfailed", fallida)):
                try:
                    quitar()
                except Exception:  # noqa: BLE001 — contexto ya cerrado: nada que quitar
                    pass
        for nombre in ("talos_resource_cache", "talos_resource_cache_h"):
            try:
                delattr(ctx, nombre)
            except Exception:  # noqa: BLE001
                pass

    def drenar(self, ctx: Any, plazo_s: Optional[float] = None) -> int:
        """Antes de cerrar el contexto: deja terminar, con tope, el guardado de lo que este contexto bajó de la red.
        ``requestfinished`` corre en su propio greenlet y pide el cuerpo con otra llamada al driver; si el contexto se
        cierra justo después de ``load`` (leer el dato y salir), esa llamada falla (``TargetClosedError``) y la
        entrada no se guarda. Medido en Linux con tres cuentas a la vez: 4 de 10 rondas perdían una. Mientras espera,
        una llamada corta al driver deja correr esos oyentes. Devuelve cuántas quedaron sin terminar."""
        h = getattr(ctx, "talos_resource_cache_h", None)
        pend = h[3] if h is not None else None
        if not pend:
            return 0
        fin = time.monotonic() + (DRENAR_S if plazo_s is None else plazo_s)
        while pend and time.monotonic() < fin:
            try:
                abiertas = [pg for pg in ctx.pages if not pg.is_closed()]
                if abiertas:
                    abiertas[0].wait_for_timeout(10)
                else:
                    ctx.cookies()
            except Exception:  # noqa: BLE001 — navegador cerrado o muerto: nada más que esperar
                break
        return len(pend)

    def _ruta(self, route: Any, pend: Optional[set] = None) -> None:
        try:
            req = route.request
            if req.method != "GET" or req.resource_type not in TIPOS:
                route.fallback()
                return
            cab = req.headers
            sitio = sitio_superior(req)
            if sitio is None or "range" in cab:
                route.fallback()
                return
            e = self.buscar(clave_de(sitio, req.url, cab.get("origin", "")), cab)
            if e is None:
                self._contar("red")
                if pend is not None:
                    pend.add(req)                      # su requestfinished (o requestfailed) la saca
                route.fallback()
                return
            route.fulfill(status=e.status, headers={**e.cabeceras, MARCA: MARCA_VALOR}, body=e.cuerpo)
        except Exception:  # noqa: BLE001 — nunca colgar la navegación desde una ruta
            self._contar("errores")
            try:
                route.fallback()
            except Exception:  # noqa: BLE001
                pass

    def _terminada(self, req: Any, pend: Optional[set] = None) -> None:
        """``requestfinished``: la respuesta llegó entera (una cortada termina en ``requestfailed``)."""
        try:
            self._guardar_terminada(req)
        finally:
            if pend is not None:
                pend.discard(req)

    def _guardar_terminada(self, req: Any) -> None:
        try:
            if req.method != "GET" or req.resource_type not in TIPOS or not PATRON.match(req.url):
                return
            resp = req.response()
            if resp is None or resp.status != 200 or es_acierto(resp):
                return                                  # la sirvió esta caché (o no es 200): nada que guardar
            sitio = sitio_superior(req)
            if sitio is None:
                return
            cab_resp = {str(k).lower(): str(v) for k, v in resp.all_headers().items()}
            cab_req = {str(k).lower(): str(v) for k, v in req.all_headers().items()}
            ahora = time.time()
            vida = vida_util(cab_resp, cab_req, ahora, compartida=self.compartida)
            largo = cab_resp.get("content-length", "")
            if (vida <= 0 or "range" in cab_req or "content-range" in cab_resp or MARCA in cab_resp
                    or (largo.isdigit() and int(largo) > self.max_entry_bytes)):
                self._contar("no_guardables")
                return
            cuerpo = resp.body()
            sin_codificar = cab_resp.get("content-encoding", "identity").strip().lower() in ("", "identity")
            if (len(cuerpo) > self.max_entry_bytes
                    or (sin_codificar and largo.isdigit() and int(largo) != len(cuerpo))):
                self._contar("no_guardables")           # RN-02: un cuerpo que no mide lo anunciado no se guarda
                return
            vary = {}
            for nombre in (v.strip().lower() for v in cab_resp.get("vary", "").split(",") if v.strip()):
                vary[nombre] = req.headers.get(nombre, "")
            guardar = {k: v for k, v in cab_resp.items() if k not in _NO_REENVIAR}
            e = _Entrada(200, guardar, vary, ahora + vida, hashlib.sha256(cuerpo).hexdigest(), cuerpo)
            self.guardar(clave_de(sitio, req.url, req.headers.get("origin", "")), e)
        except Exception:  # noqa: BLE001 — página cerrada a mitad del cuerpo, etc.: no se guarda y ya
            self._contar("errores")
