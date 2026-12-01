"""Descarga de archivos con la sesión del navegador (caso 11): HTTP en streaming con tope y abstención ante la duda.

El navegador hace lo caro (login, captcha, federación); de ahí sale la sesión (:class:`~talos.cookiesession.
TalosSession`) y con ella :func:`download` baja el archivo por HTTP, mucho más barato y sin sumar peticiones de
navegador al freno. Equivocarse sale caro y es SILENCIOSO, así que ante cualquier duda se ABSTIENE (RN-02): ``ok=False``,
``reason`` dice por qué y NO queda ningún archivo en disco:

  ``login``     la cadena de redirecciones o el contenido casa ``login_when`` (sesión caída)
  ``html``      se esperaba un archivo y llegó una página (content-type o sniff del cuerpo)
  ``type``      el tipo no está en ``accept_types`` o el cuerpo no corresponde a lo que dice ser (p. ej. «pdf» sin
                ``%PDF-``)
  ``empty``     cuerpo vacío
  ``throttled`` 403/429/503 de freno (WAF, ráfaga): trae ``retry_after_s``; NO es «documento sin permiso»
  ``too_large`` más grande que ``max_bytes`` (se corta al pasar el tope; el archivo nunca se arma entero en memoria)
  ``status``    cualquier otro >= 400
  ``error``     fallo de red/cliente/disco
  ``egress``    se exige proxy (``require_proxy`` del llamador o de la sesión) y no hay: no se hizo ninguna petición
  ``blocked``   guarda SSRF (``block_private=True`` o ``Config.block_private_networks`` del contexto): un salto va a
                una red interna; no se conectó a ese destino (``detail`` dice el host y el motivo)

Otras piezas: :func:`page_download` (lo mismo por el navegador con ``expect_download``), :func:`fetch_file` (escalera
HTTP → navegador) y :func:`capture_request` (captura el postbacks real de una página para repetirlo cambiando solo
unos campos). El egreso es el de :mod:`talos.http` (``make_requester``): proxy, impersonation y sesión por llamador;
sin ``proxy=`` se usa el de la sesión (``talos_egress``: nació de un contexto de ``TalosBrowser`` o de una cuenta).
La guarda SSRF (:mod:`talos.netguard`) es la de ``make_requester(block_private=True)``: revisa CADA salto y, sin proxy,
conecta a la IP revisada; :func:`fetch_file` la hereda del contexto (``ctx.talos_netguard``).

LIMITACIÓN con patchright: con un ``add_init_script`` en el contexto (Talos los usa) patchright intercepta cada
respuesta de tipo ``Document`` y pide su cuerpo entero por DevTools (``Fetch.getResponseBody``, en base64) antes de
mirar si es HTML; una descarga de más de ~75 MB llena la tubería (tope de 100 MB) y Chromium CIERRA la conexión: el
navegador muere (``TargetClosedError``). Por eso :func:`page_download`, con una página de patchright, intercepta en la
etapa de PETICIÓN la navegación que dispara la acción, la aborta en el navegador (nunca hay respuesta que leer) y baja
el archivo por HTTP con las cookies del contexto (``via='browser-http'``; mismas garantías que :func:`download`).
Con playwright no cambia nada. Detalle en :func:`page_download`."""
from __future__ import annotations


import errno
import logging
import fnmatch
import hashlib
import json
import mimetypes
import os
import re
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import parse_qsl, unquote, unquote_to_bytes, urlencode, urlsplit

from ._atomico import reemplazar
from .errors import TalosError
from .cookiesession import TalosSession
from .http import EgressError, IdleTimeout, close_response, iter_body, make_requester
from .httpflow import classify_failure, header
from .netguard import _SIN_RED, BlockedDestinationError

DEFAULT_ACCEPT: Tuple[str, ...] = (
    "application/pdf", "application/octet-stream", "binary/octet-stream", "application/zip",
    "application/x-zip-compressed", "application/msword", "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument", "application/vnd.oasis.opendocument",
    "application/rtf", "text/csv", "text/plain", "image/*",
)
_CHUNK = 64 * 1024


class _Capturada(Exception):
    """Interna: la ruta de petición de ``page_download`` (patchright) tomó la navegación de la descarga."""


_REASONS = ("login", "html", "empty", "throttled", "too_large", "type", "status", "error", "path_too_long")
_RESERVADOS = frozenset({"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                         *(f"LPT{i}" for i in range(1, 10))})
_MAX_NOMBRE = 150
_HTML_INICIO = re.compile(rb"^\s*(?:<!doctype\s+html|<html|<head|<body|<script|<\?xml|<!--|<meta|<form|<div|<p[\s>]|<title)",
                          re.IGNORECASE)
_HTML_TIPOS = ("text/html", "application/xhtml")
# Firmas que el cuerpo debe tener si el content-type dice ser eso (prefijo del tipo -> firmas aceptadas).
_FIRMAS: Dict[str, Tuple[bytes, ...]] = {
    "application/pdf": (b"%PDF-",),
    "application/zip": (b"PK\x03\x04", b"PK\x05\x06"),
    "application/x-zip-compressed": (b"PK\x03\x04", b"PK\x05\x06"),
    "application/vnd.openxmlformats-officedocument": (b"PK\x03\x04",),
    "image/png": (b"\x89PNG",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF8",),
}


@dataclass
class DownloadResult:
    """Resultado SIEMPRE devuelto (nunca ``None``): ``bool(r)`` es ``r.ok``."""
    ok: bool = False
    path: Optional[Path] = None
    filename: Optional[str] = None
    suggested_name: Optional[str] = None     # nombre saneado que se eligió (Content-Disposition/URL), antes de
                                             # acortarlo para que quepa en la ruta: puede ser más largo que ``filename``
    size: int = 0
    sha256: Optional[str] = None
    content_type: Optional[str] = None
    final_url: Optional[str] = None
    reason: Optional[str] = None             # login|html|empty|throttled|too_large|type|status|error|path_too_long|egress|blocked
    status: Optional[int] = None
    retry_after_s: Optional[float] = None    # espera pedida por el servidor (403/429/503)
    via: str = "http"                        # 'http' | 'browser' | 'browser-http' (:func:`fetch_file`)
    renewed: bool = False                    # el servidor renovó la sesión durante la descarga (to_context)
    detail: str = ""                         # texto corto, sin rutas de disco

    def __bool__(self) -> bool:
        return self.ok


# ---- nombre del archivo ------------------------------------------------------------------------------------
def _params_cd(valor: str) -> List[Tuple[str, str]]:
    """Parámetros ``nombre=valor`` de un ``Content-Disposition`` respetando comillas y ``\\"``."""
    out: List[Tuple[str, str]] = []
    i, n = 0, len(valor)
    # saltar el tipo (attachment/inline)
    j = valor.find(";")
    if j < 0:
        return out
    i = j + 1
    while i < n:
        while i < n and valor[i] in " \t;":
            i += 1
        k = i
        while i < n and valor[i] not in "=;":
            i += 1
        nombre = valor[k:i].strip().lower()
        if i >= n or valor[i] != "=":
            continue
        i += 1
        while i < n and valor[i] in " \t":
            i += 1
        if i < n and valor[i] == '"':
            i += 1
            buf = []
            while i < n and valor[i] != '"':
                if valor[i] == "\\" and i + 1 < n:
                    i += 1
                buf.append(valor[i])
                i += 1
            i += 1
            val = "".join(buf)
        else:
            k = i
            while i < n and valor[i] != ";":
                i += 1
            val = valor[k:i].strip()
        if nombre:
            out.append((nombre, val))
    return out


def parse_content_disposition(valor: Optional[str]) -> Optional[str]:
    """Nombre de archivo de un ``Content-Disposition`` (RFC 6266/5987): ``filename*=UTF-8''…`` gana a ``filename=``
    (con o sin comillas). Sin sanear: pasa por :func:`sanitize_filename`. ``None`` si no trae ninguno."""
    if not valor:
        return None
    ext = plano = None
    for nombre, val in _params_cd(str(valor)):
        if nombre == "filename*" and ext is None:
            m = re.match(r"^([^']*)'[^']*'(.*)$", val, re.DOTALL)
            if m:
                cs = (m.group(1) or "utf-8").strip().lower() or "utf-8"
                try:
                    ext = unquote_to_bytes(m.group(2)).decode(cs, errors="strict")
                except Exception:  # noqa: BLE001 — charset desconocido o bytes inválidos: se cae al plano
                    ext = None
        elif nombre == "filename" and plano is None:
            plano = val
    if ext:
        return ext
    if plano:
        try:                                          # los clientes decodifican cabeceras como latin-1: UTF-8 crudo
            plano = plano.encode("latin-1").decode("utf-8")
        except Exception:  # noqa: BLE001
            pass
        return plano
    return None


def _cortar_seguro(texto: str, n: int) -> str:
    """Recorta ``texto`` a ``n`` caracteres sin dejar un escape ``%XX`` partido al final, un sustituto suelto ni un
    carácter base separado de sus marcas combinantes (si el corte las separa, se quita también el carácter base)."""
    if len(texto) <= n:
        return texto
    corte = texto[:n]
    if unicodedata.category(texto[n]).startswith("M"):
        # el corte cae dentro de un grupo base + marcas: se quitan las marcas que quedaron y también su base
        while corte and unicodedata.category(corte[-1]).startswith("M"):
            corte = corte[:-1]
        if len(corte) > 1:
            corte = corte[:-1]
    corte = re.sub(r"%[0-9A-Fa-f]?$", "", corte)
    if corte and 0xD800 <= ord(corte[-1]) <= 0xDBFF:
        corte = corte[:-1]
    return corte


def sanitize_filename(nombre: Optional[str], default: str = "descarga") -> str:
    """Nombre seguro para Windows y POSIX: sin rutas ni ``..``, sin caracteres inválidos ni de control, sin nombres
    reservados (CON, NUL, COM1…), sin punto/espacio final, largo acotado (conserva la extensión)."""
    n = unicodedata.normalize("NFC", str(nombre or ""))
    n = re.split(r"[\\/]", n)[-1]                                  # solo la última parte: nada de rutas
    n = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", n)
    n = n.strip().rstrip(". ")
    n = n.lstrip(" ")
    if not n or set(n) <= {"."}:
        n = default
    stem, dot, ext = n.rpartition(".")
    if not dot or not stem:                                        # sin extensión (o «.oculto»)
        stem, ext = n, ""
    else:
        ext = "." + ext
    if len(ext) > 12:
        stem, ext = n, ""
    stem = stem.rstrip(". ") or default
    if stem.split(".")[0].upper() in _RESERVADOS:
        stem = "_" + stem
    stem = _cortar_seguro(stem, max(1, _MAX_NOMBRE - len(ext))).rstrip(". ") or default
    return stem + ext


def _nombre_de_url(url: str) -> str:
    try:
        seg = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    except Exception:  # noqa: BLE001
        seg = ""
    return seg


def _extension(ctype: Optional[str]) -> str:
    if not ctype or ctype in ("application/octet-stream", "binary/octet-stream"):
        return ""
    return mimetypes.guess_extension(ctype) or ""


def choose_filename(content_disposition: Optional[str], url: str, content_type: Optional[str] = None) -> str:
    """Nombre ya saneado: ``Content-Disposition`` → último segmento de la URL → ``descarga`` (+ extensión por tipo)."""
    crudo = parse_content_disposition(content_disposition)
    if crudo:
        if re.search(r"%[0-9A-Fa-f]{2}", crudo):          # escapes sin decodificar (portales): UTF-8 estricto o tal cual
            try:
                crudo = unquote_to_bytes(crudo).decode("utf-8", errors="strict")
            except Exception:  # noqa: BLE001
                pass
    else:
        crudo = _nombre_de_url(url)
    nombre = sanitize_filename(crudo)
    if "." not in nombre.strip("."):
        nombre = sanitize_filename(nombre + _extension(content_type))
    return nombre


class RutaDemasiadoLarga(TalosError, OSError):
    """La ruta de destino no cabe ni con el nombre más corto. ``recuperado`` es el archivo ya bajado (renombrado a
    algo corto, si se pudo) para que quien llama no pierda la descarga."""

    def __init__(self, mensaje: str, recuperado: Optional[Path] = None):
        super().__init__(mensaje)
        self.recuperado = recuperado


_SOBRA_SUFIJO = 7                                                  # lugar para « (n)» de las colisiones


def _es_ruta_larga(exc: OSError, dest_dir: Path) -> bool:
    if exc.errno == errno.ENAMETOOLONG or getattr(exc, "winerror", None) == 206:
        return True
    # Windows sin rutas largas responde «no existe» (FileNotFoundError) aunque la carpeta exista
    return isinstance(exc, FileNotFoundError) and dest_dir.is_dir()


def _recortar_nombre(nombre: str, dest_dir: Path) -> str:
    """``nombre`` acortado a lo que cabe en ``dest_dir`` (conserva la extensión y deja lugar para « (n)»)."""
    stem, dot, ext = nombre.rpartition(".")
    if not dot or not stem or len(ext) + 1 > 12:
        stem, ext = nombre, ""
    else:
        ext = "." + ext
    if os.name == "nt":
        cabe = 259 - len(os.path.abspath(dest_dir)) - 1 - _SOBRA_SUFIJO
        stem = _cortar_seguro(stem, max(1, cabe - len(ext)))
    else:
        cabe = max(1, 255 - _SOBRA_SUFIJO - len(ext.encode("utf-8")))      # NAME_MAX es en bytes
        while len(stem.encode("utf-8")) > cabe and len(stem) > 1:
            stem = _cortar_seguro(stem, len(stem) - 1)
    return (stem.rstrip(". ") or "d") + ext


def _publicar(tmp: Path, dest_dir: Path, nombre: str, overwrite: bool) -> Path:
    """Como :func:`_publicar_nombre`, pero si la ruta no cabe (Windows sin rutas largas, NAME_MAX) acorta el nombre
    conservando la extensión; si ni así cabe, no pierde lo bajado: lo deja renombrado y lanza
    :class:`RutaDemasiadoLarga` con ``recuperado``."""
    try:
        return _publicar_nombre(tmp, dest_dir, nombre, overwrite)
    except OSError as exc:
        if not _es_ruta_larga(exc, dest_dir) or not tmp.exists():
            raise
    ext = Path(nombre).suffix if len(Path(nombre).suffix) <= 12 else ""
    intentos: List[str] = []
    for cand in (nombre, "descarga" + ext, "d" + ext):
        cand = _recortar_nombre(cand, dest_dir)
        if cand != nombre and cand not in intentos:
            intentos.append(cand)
    for cand in intentos:
        try:
            return _publicar_nombre(tmp, dest_dir, cand, overwrite)
        except OSError as exc:
            if not _es_ruta_larga(exc, dest_dir) or not tmp.exists():
                raise
    corto = tmp.with_suffix(".bin")                                # fuera del barrido de «.part»
    try:
        os.replace(tmp, corto)
    except OSError:
        corto = tmp
    raise RutaDemasiadoLarga("la ruta de destino no cabe ni con el nombre más corto", corto)


def _publicar_nombre(tmp: Path, dest_dir: Path, nombre: str, overwrite: bool) -> Path:
    """Renombra atómicamente el temporal al destino. Sin ``overwrite`` NUNCA pisa: colisión → ``nombre (1).ext``.
    Usa ``os.link`` (falla si existe) para no depender de comprobar-y-luego-renombrar. Un nombre con la forma de los
    temporales (``.talos-dl-*.part``, lo elige el servidor) lleva ``_`` delante: si no, :func:`_barrer_partes` lo
    borraría una hora después como si fuera un temporal huérfano. Se compara como el barrido (``Path.glob``): sin
    distinguir mayúsculas en Windows (``.TALOS-DL-x.PART`` también)."""
    clave = os.path.normcase(nombre)
    if clave.startswith(".talos-dl-") and clave.endswith(".part"):
        nombre = "_" + nombre
    if overwrite:
        destino = dest_dir / nombre
        reemplazar(tmp, destino)
        return destino
    stem, dot, ext = nombre.rpartition(".")
    if not dot or not stem:
        stem, ext = nombre, ""
    else:
        ext = "." + ext
    for i in range(0, 10_000):
        cand = dest_dir / (nombre if i == 0 else f"{stem} ({i}){ext}")
        try:
            os.link(tmp, cand)
        except FileExistsError:
            continue
        except OSError:                                            # sistema de archivos sin enlaces duros
            if cand.exists():
                continue
            os.replace(tmp, cand)
            return cand
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return cand
    raise OSError("demasiados archivos con el mismo nombre")


# ---- decisiones sobre el contenido -------------------------------------------------------------------------
def _base_tipo(ctype: Optional[str]) -> str:
    return (ctype or "").split(";", 1)[0].strip().lower()


def _acepta(ctype: str, accept: Sequence[str]) -> bool:
    if not ctype:
        return True                                                # sin tipo declarado: decide el sniff
    for a in accept:
        a = a.strip().lower()
        if a and (ctype == a or ctype.startswith(a) or fnmatch.fnmatch(ctype, a)):
            return True
    return False


def _es_html(ctype: str, head: bytes) -> bool:
    return ctype.startswith(_HTML_TIPOS) or bool(_HTML_INICIO.match(head[:2048]))


def _veredicto_contenido(ctype: str, head: bytes, accept: Sequence[str]) -> Optional[str]:
    """``None`` si el contenido parece un archivo aceptable; si no, 'html' o 'type'."""
    espera_html = any(_base_tipo(a).startswith(_HTML_TIPOS) for a in accept)
    if not espera_html and _es_html(ctype, head):
        return "html"
    if not _acepta(ctype, accept):
        return "type"
    for pref, firmas in _FIRMAS.items():
        if ctype.startswith(pref):
            ventana = head[:1024] if pref == "application/pdf" else head[:16]
            if not any(f in ventana if pref == "application/pdf" else ventana.startswith(f) for f in firmas):
                return "type"
            break
    return None


def _casa_login(login_when: Any, url: str, head: bytes) -> bool:
    if login_when is None:
        return False
    texto = head[:65_536].decode("utf-8", errors="replace")
    if callable(login_when):
        try:
            return bool(login_when(url, texto))
        except Exception as _exc:  # noqa: BLE001 — un criterio que revienta no decide: se sigue con lo demás
            logging.getLogger("talos.download").warning("el criterio login_when lanzó una excepción: no decide, se sigue con los demás chequeos (%s)", type(_exc).__name__)
            return False
    if isinstance(login_when, re.Pattern):
        return bool(login_when.search(url) or login_when.search(texto))
    s = str(login_when).lower()
    return bool(s) and (s in url.lower() or s in texto.lower())


class _Cuerpo:
    """Doble mínimo de respuesta para :func:`classify_failure` (necesita ``status_code``/``headers``/``text``)."""

    def __init__(self, resp: Any, head: bytes):
        self.status_code = getattr(resp, "status_code", None)
        self.headers = getattr(resp, "headers", None)
        self.text = head.decode("utf-8", errors="replace")


def _leer_tope(it, limite: int) -> bytes:
    buf = b""
    for c in it:
        buf += c
        if len(buf) >= limite:
            break
    return buf


_PARTE_HUERFANA_S = 3600.0     # .part sin tocar desde hace 1 h: de una descarga cuyo proceso murió a mitad
_BARRIDOS: Dict[str, float] = {}
_BARRIDOS_MU = threading.Lock()


def _barrer_partes(dest: Path) -> None:
    """Borra de ``dest`` los ``.talos-dl-*.part`` sin tocar desde hace ``_PARTE_HUERFANA_S``: los deja un proceso que
    murió a mitad de una descarga (hasta ``max_bytes`` cada uno) y nadie más los borraba. Una descarga viva escribe a
    menudo o se corta antes por ``timeout``/``idle_timeout``; un ``page_download`` que espera al navegador vuelve a
    crear el suyo en ``save_as``. Una vez cada 10 min por carpeta y proceso (no recorre la carpeta en cada descarga)."""
    ahora = time.time()
    clave = os.path.abspath(str(dest))
    with _BARRIDOS_MU:
        if _BARRIDOS.get(clave, 0.0) > ahora:
            return
        _BARRIDOS[clave] = ahora + 600.0
        if len(_BARRIDOS) > 1024:
            _BARRIDOS.pop(next(iter(_BARRIDOS)))
    try:
        for p in dest.glob(".talos-dl-*.part"):
            try:
                if p.stat().st_mtime < ahora - _PARTE_HUERFANA_S:
                    p.unlink()
            except OSError:                             # en uso (Windows) o ya borrado: otro día
                pass
    except OSError:
        pass


def _tmp_en(dest: Path) -> Path:
    _barrer_partes(dest)
    fd, nombre = tempfile.mkstemp(prefix=".talos-dl-", suffix=".part", dir=str(dest))
    os.close(fd)
    return Path(nombre)


def _borrar(p: Optional[Path]) -> None:
    if p is not None:
        try:
            os.unlink(p)
        except OSError:
            pass


# ---- descarga por HTTP -------------------------------------------------------------------------------------
_CABECERAS_DEL_CLIENTE = frozenset({"cookie", "host", "content-length", "content-type", "connection",
                                    "transfer-encoding", "accept-encoding", "user-agent", "upgrade", "te", "trailer",
                                    "keep-alive", "proxy-authorization", "proxy-connection"})


def _cabeceras_extra(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    """``Accept: */*`` más las cabeceras pedidas, sin las que fija el cliente o la sesión (ni las de HTTP/2 ``:x``)."""
    out = {"Accept": "*/*"}
    for k, v in (headers or {}).items():
        nombre = str(k)
        if not nombre or nombre.startswith(":") or nombre.lower() in _CABECERAS_DEL_CLIENTE or v is None:
            continue
        out = {kk: vv for kk, vv in out.items() if kk.lower() != nombre.lower()}
        out[nombre] = str(v)
    return out


def download(session: Any, url: str, dest_dir: Union[str, Path], *, max_bytes: int = 100 * 1024 * 1024,
             accept_types: Sequence[str] = DEFAULT_ACCEPT, login_when: Any = None, timeout: float = 30.0,
             proxy: Optional[str] = None, method: str = "GET", body: Any = None,
             content_type: Optional[str] = None, overwrite: bool = False,
             total_timeout: Optional[float] = None, idle_timeout: Optional[float] = None,
             require_proxy: bool = False, block_private: bool = False,
             allow_hosts: Sequence[str] = (), headers: Optional[Dict[str, str]] = None,
             user_agent: Optional[str] = None) -> DownloadResult:
    """Baja ``url`` con la sesión ``session`` (una :class:`TalosSession` o lo que acepta ``TalosSession.coerce``;
    la renovación del servidor queda en ella: ``session.to_context(ctx)``) a ``dest_dir``. Devuelve SIEMPRE un
    :class:`DownloadResult`; ``ok=False`` no deja ningún archivo (ni temporal). Ver el docstring del módulo.

    ``login_when``: ``str`` (subcadena, sin mayúsculas), ``re.Pattern`` o ``callable(url_final, texto_inicial) ->
    bool``; se evalúa sobre CADA URL de la cadena de redirecciones y sobre el inicio del cuerpo.
    ``max_bytes`` corta en streaming (y pre-chequea ``Content-Length``). ``timeout`` va al cliente HTTP (conexión; en httpx
    también cada lectura, y en curl_cffi con stream es además un low-speed grueso de ``ceil(timeout)`` s). Con
    ``idle_timeout`` (opt-in) pasa a ser SOLO la conexión y ``idle_timeout`` el máximo SIN recibir bytes (igual en
    los dos clientes; al vencer: ``reason='error'``, ``detail='idle_timeout'``, sin archivo parcial); un enlace lento
    pero vivo no se corta. ``total_timeout`` es el tope de TODA la descarga (conexión + lectura): ninguna lectura
    espera más de lo que le queda, así que aborta poco después de vencer aunque el servidor siga mandando trozos lentos
    (igual en los dos clientes; ``reason='error'``, ``detail='total_timeout'``, sin archivo parcial).

    Egreso: ``proxy`` si se da; si no, el de la sesión (``session.talos_egress``). ``require_proxy=True`` (o exigido
    por la sesión) sin proxy → ``reason='egress'`` sin ninguna petición (fail-closed: no IP directa).

    ``block_private`` (apagado = idéntico a antes; también se enciende si ``session`` trae ``talos_netguard``, como un
    contexto de ``TalosBrowser`` con ``Config.block_private_networks``): guarda SSRF en cada salto, IP fijada sin
    proxy. Un destino interno → ``reason='blocked'`` sin conectar a él y sin archivo. ``allow_hosts`` quedan exentos.

    ``headers`` (opcional) se suman a ``Accept: */*`` (p. ej. el ``Referer`` del navegador); los que fija el cliente o
    la sesión (``Cookie``, ``Host``, ``Content-Length``, ``Content-Type``…) se ignoran. ``user_agent`` reemplaza el del
    cliente (p. ej. el del navegador que disparó la descarga)."""
    block_private, allow_hosts = _guarda_de(session, block_private, allow_hosts)
    sess = TalosSession.coerce(session)
    dest = Path(dest_dir)
    res = DownloadResult()
    tmp: Optional[Path] = None
    resp = None
    inactivo = False
    try:
        try:
            guarda: Dict[str, Any] = {"block_private": True, "allow_hosts": tuple(allow_hosts)} if block_private else {}
            if user_agent:
                guarda["user_agent"] = user_agent
            hecho = make_requester(proxy=proxy, session=sess, stream=True, require_proxy=require_proxy, **guarda)
        except EgressError:
            return _fin(res, "egress", detail="require_proxy sin proxy: fail-closed (no IP directa)")
        if hecho is None:
            return _fin(res, "error", detail="no hay cliente HTTP (instala curl_cffi o httpx)")
        _, request = hecho
        limite_t = time.monotonic() + total_timeout if total_timeout else None
        try:
            extra = {"idle_timeout": idle_timeout} if idle_timeout else {}
            resp = request(method, url, timeout=timeout, body=body, content_type=content_type,
                           headers=_cabeceras_extra(headers), **extra)
        except BlockedDestinationError as exc:      # guarda SSRF: el salto no se hizo
            return _fin(res, "blocked", detail=str(exc))
        except Exception as exc:  # noqa: BLE001 — red, DNS, bucle de redirecciones…
            return _fin(res, "error", detail=f"{type(exc).__name__}")
        traza = getattr(resp, "talos", None)
        urls = list(getattr(traza, "urls", None) or [url])
        res.final_url = urls[-1]
        res.status = getattr(resp, "status_code", None)
        res.renewed = bool(getattr(traza, "renewed", False))
        ctype = _base_tipo(header(resp, "content-type"))
        res.content_type = ctype or None
        it = iter_body(resp, _CHUNK, idle_timeout or None)
        if limite_t is not None:                    # opt-in: ninguna lectura puede esperar más que lo que queda
            it = _con_tope_total(it, limite_t)

        # 1) redirección a una página de inicio de sesión (por URL; el contenido se mira abajo)
        if login_when is not None and any(_casa_login(login_when, u, b"") for u in urls):
            return _fin(res, "login", detail="la URL recorrida casa login_when")

        # 2) estados: freno (transitorio) o error
        st = res.status or 0
        if st >= 300:
            head = _leer_tope(it, 65_536) if st in (403, 429, 502, 503, 504) else b""
            if login_when is not None and head and _casa_login(login_when, res.final_url, head):
                return _fin(res, "login", detail="el cuerpo casa login_when")
            transitorio, espera = classify_failure(_Cuerpo(resp, head))
            res.retry_after_s = espera
            if transitorio or st in (429, 503):
                return _fin(res, "throttled", detail=f"HTTP {st}")
            return _fin(res, "status", detail=f"HTTP {st}")

        # 3) Content-Length declarado vs tope
        try:
            declarado = int(header(resp, "content-length") or -1)
        except ValueError:
            declarado = -1
        if declarado > max_bytes:
            return _fin(res, "too_large", detail=f"Content-Length {declarado} > {max_bytes}")

        # 4) primer trozo: sniff (login/html/tipo/vacío) ANTES de escribir nada
        primero = b""
        for c in it:
            if c:
                primero = c
                break
        if not primero:
            return _fin(res, "empty", detail="cuerpo vacío")
        if _casa_login(login_when, res.final_url, primero):
            return _fin(res, "login", detail="el cuerpo casa login_when")
        veredicto = _veredicto_contenido(ctype, primero, accept_types)
        if veredicto:
            return _fin(res, veredicto, detail=f"content-type {ctype or '(ninguno)'} no es un archivo aceptable")

        # 5) nombre y escritura en streaming a un temporal, con tope
        nombre = choose_filename(header(resp, "content-disposition"), res.final_url, ctype)
        res.suggested_name = nombre
        dest.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_en(dest)
        h = hashlib.sha256()
        total = 0
        with open(tmp, "wb") as f:
            for c in _encadenar(primero, it):
                total += len(c)
                if total > max_bytes:
                    return _fin(res, "too_large", detail=f"más de {max_bytes} bytes")
                if limite_t is not None and time.monotonic() > limite_t:
                    return _fin(res, "error", detail="total_timeout")
                h.update(c)
                f.write(c)
        if total == 0:
            return _fin(res, "empty", detail="cuerpo vacío")
        if declarado >= 0 and total != declarado and not header(resp, "content-encoding"):
            return _fin(res, "error", detail=f"cuerpo incompleto ({total} de {declarado} bytes)")
        try:
            final = _publicar(tmp, dest, nombre, overwrite)
        except RutaDemasiadoLarga as larga:                        # lo bajado no se pierde: queda en ``path``
            tmp = None
            res.ok, res.reason, res.detail = False, "path_too_long", "la ruta de destino no cabe"
            res.path, res.size, res.sha256 = larga.recuperado, total, h.hexdigest()
            res.filename = larga.recuperado.name if larga.recuperado else None
            return res
        tmp = None
        res.ok, res.path, res.filename, res.size, res.sha256 = True, final, final.name, total, h.hexdigest()
        res.reason = None
        return res
    except Exception as exc:  # noqa: BLE001 — la función promete devolver siempre un resultado
        res.ok = False
        # curl_cffi: el low-speed de respaldo (código 28) cuenta como inactividad cuando se pidió idle_timeout
        tope = isinstance(exc, _TopeTotal)
        inactivo = tope or isinstance(exc, IdleTimeout) or (bool(idle_timeout) and getattr(exc, "code", None) == 28)
        res.reason = "error"
        res.detail = "total_timeout" if tope else "idle_timeout" if inactivo else type(exc).__name__
        return res
    finally:
        if resp is not None:
            if inactivo:                    # el servidor está mudo: cerrar puede esperar al hilo de curl → aparte
                threading.Thread(target=close_response, args=(resp,), daemon=True).start()
            else:
                close_response(resp)
        _borrar(tmp)


def _guarda_de(portador: Any, block_private: bool, allow_hosts: Sequence[str]) -> Tuple[bool, Tuple[str, ...]]:
    """``(block_private, allow_hosts)``: lo pedido más la guarda que traiga ``portador`` (``talos_netguard`` de un
    contexto o una sesión). Heredar solo puede ENCENDERLA, nunca apagarla."""
    heredada = getattr(portador, "talos_netguard", None)
    exentos = tuple(allow_hosts or ())
    if heredada is not None:
        exentos += tuple(sorted(getattr(heredada, "allow_hosts", ()) or ()))
    return bool(block_private or heredada is not None), exentos


def _url_bloqueada(guard: Any, url: Optional[str]) -> Optional[str]:
    """El error de la guarda si ``url`` (de red) va a un destino interno; ``None`` si pasa o no hay guarda."""
    if guard is None or not url or url.split(":", 1)[0].lower() in _SIN_RED:
        return None
    try:
        guard.check_url(url)
    except BlockedDestinationError as exc:
        return str(exc)
    return None


class _TopeTotal(TimeoutError):
    """Venció ``total_timeout`` mientras se esperaba un trozo."""


def _con_tope_total(it, limite: float):
    """Reparte los trozos de ``it`` esperando como mucho hasta ``limite`` (``time.monotonic()``). La lectura corre en
    un hilo aparte para poder abandonarla a tiempo en curl_cffi y en httpx; al vencer lanza ``_TopeTotal`` (quien
    llama cierra la respuesta, lo que destraba al hilo)."""
    import queue as _queue
    q: "_queue.Queue" = _queue.Queue(maxsize=8)
    parar = threading.Event()
    fin = object()

    def _poner(x) -> bool:
        while not parar.is_set():
            try:
                q.put(x, timeout=0.2)
                return True
            except _queue.Full:
                pass
        return False

    def _leer():
        try:
            for c in it:
                if not _poner(c):
                    return
            _poner(fin)
        except BaseException as exc:  # noqa: BLE001 — se re-lanza en el hilo que consume
            _poner(exc)

    threading.Thread(target=_leer, daemon=True).start()
    try:
        while True:
            resto = limite - time.monotonic()
            if resto <= 0:
                raise _TopeTotal("total_timeout")
            try:
                x = q.get(timeout=resto)
            except _queue.Empty:
                raise _TopeTotal("total_timeout") from None
            if x is fin:
                return
            if isinstance(x, BaseException):
                raise x
            yield x
    finally:
        parar.set()


def _encadenar(primero: bytes, it):
    yield primero
    yield from it


def _fin(res: DownloadResult, reason: str, *, detail: str = "") -> DownloadResult:
    """Cierra el resultado como abstención (el ``finally`` de quien llama borra el temporal)."""
    res.ok = False
    res.reason = reason
    res.detail = detail
    res.path = res.filename = res.sha256 = None
    res.size = 0
    return res


# ---- descarga por el navegador -----------------------------------------------------------------------------
def page_download(page: Any, action: Union[str, Callable], dest_dir: Union[str, Path], *,
                  max_bytes: int = 100 * 1024 * 1024, accept_types: Sequence[str] = DEFAULT_ACCEPT,
                  timeout: float = 30.0, overwrite: bool = False) -> DownloadResult:
    """Lo mismo que :func:`download` pero por el navegador: ejecuta ``action`` (``callable(page)`` o un selector al
    que se hace clic) dentro de ``page.expect_download()`` y guarda el archivo con las mismas garantías (tope, sniff,
    nombre saneado, atómico). Mismo :class:`DownloadResult` (``via='browser'``). Con la guarda SSRF del contexto
    (``talos_netguard``) una descarga cuya URL va a una red interna da ``reason='blocked'`` y no se guarda.

    **Con patchright** (página de ``patchright``) el cuerpo de la descarga NO pasa por el navegador: patchright lo
    leería entero por DevTools y una descarga de más de ~75 MB mata a Chromium (ver el docstring del módulo). Se
    instala una ruta de petición; la primera navegación (tipo ``document``, del marco principal o de un marco del MISMO
    sitio: una descarga por un iframe oculto) que dispare la acción se aborta en el navegador y se baja con
    :func:`download`, las cookies del contexto y el ``User-Agent``/``Referer`` del navegador: ``via='browser-http'``,
    mismas garantías (tope, sniff, nombre, atómico, guarda SSRF). Si esa navegación era una PÁGINA (``GET`` que
    responde HTML: «su descarga empezará en…»), se carga en el navegador y se toma la siguiente que ella dispare (hasta
    ``_SALTOS_MAX`` veces, dentro del mismo ``timeout``); si la página no dispara nada, el resultado es el ``html`` de
    ella. Un ``POST`` que responde HTML no se repite (``html``; la página queda donde estaba). Siguen el camino de
    siempre por el navegador: las descargas que no pasan por la red (``blob:``, ``data:``), los marcos de otro sitio
    (anuncios, captchas) y las ventanas nuevas (``target=_blank``: ``expect_download`` de esta página no las ve, igual
    que con playwright). Con playwright no hay cambio."""
    res = DownloadResult(via="browser")
    dest = Path(dest_dir)
    tmp: Optional[Path] = None
    estado: Dict[str, Any] = {"capturada": None, "pase": None}
    ruta_puesta = None
    try:
        if _es_patchright(page):
            ruta_puesta = _poner_ruta_descarga(page, estado)
        fin_t = time.monotonic() + timeout
        paso: Callable[[Any], Any] = action if callable(action) else (lambda p: p.click(action))
        pagina: Optional[DownloadResult] = None     # el salto anterior era una página, no el archivo
        saltos = 0
        while True:
            restante = timeout if not saltos else max(0.1, fin_t - time.monotonic())
            try:
                with page.expect_download(timeout=int(restante * 1000)) as info:
                    paso(page)
                    if ruta_puesta is not None:
                        _esperar_captura(page, info, estado, restante)
            except _Capturada:
                cap = estado["capturada"]
                r = _bajar_capturada(page, cap, dest, max_bytes, accept_types, timeout, overwrite)
                if (r.reason in ("html", "login") and cap["method"] == "GET" and saltos < _SALTOS_MAX
                        and fin_t - time.monotonic() > 1.0):
                    # Era una página («su descarga empezará…»), no el archivo: se carga en el navegador, para que
                    # quede donde la deja la acción, y lo que ella dispare se toma otra vez.
                    saltos += 1
                    pagina = r
                    estado["capturada"], estado["pase"] = None, cap["url"]
                    paso = _ir_a(cap, fin_t)
                    continue
                return r
            except Exception:  # noqa: BLE001
                if pagina is not None:              # la página no disparó ninguna descarga: vale lo que se vio de ella
                    return pagina
                raise
            break
        d = info.value
        res.final_url = getattr(d, "url", None)
        bloqueo = _url_bloqueada(_guarda_de_pagina(page), res.final_url)
        if bloqueo:                                  # guarda SSRF del contexto: el archivo no se guarda
            try:
                d.delete()
            except Exception:  # noqa: BLE001
                pass
            return _fin(res, "blocked", detail=bloqueo)
        visto = _vigilar_tope(page, d, max_bytes)   # antes de failure()/save_as, que esperan a que termine
        if visto is not None:                        # cancelada a mitad (o terminada y ya más grande): sin copia
            try:
                d.delete()
            except Exception:  # noqa: BLE001
                pass
            return _fin(res, "too_large", detail=f"{visto} > {max_bytes}")
        fallo = None
        try:
            fallo = d.failure()
        except Exception:  # noqa: BLE001
            pass
        if fallo:
            return _fin(res, "error", detail="el navegador no completó la descarga")
        dest.mkdir(parents=True, exist_ok=True)
        tmp = _tmp_en(dest)
        d.save_as(str(tmp))
        try:
            d.delete()
        except Exception:  # noqa: BLE001
            pass
        size = tmp.stat().st_size
        if size == 0:
            return _fin(res, "empty", detail="archivo vacío")
        if size > max_bytes:
            return _fin(res, "too_large", detail=f"{size} > {max_bytes}")
        with open(tmp, "rb") as f:
            head = f.read(_CHUNK)
        sugerido = sanitize_filename(getattr(d, "suggested_filename", None) or _nombre_de_url(res.final_url or ""))
        res.suggested_name = sugerido
        ctype = (mimetypes.guess_type(sugerido)[0] or "")
        v = _veredicto_contenido(ctype, head, accept_types)
        if v:
            return _fin(res, v, detail="el archivo descargado no es del tipo esperado")
        res.content_type = ctype or None
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for c in iter(lambda: f.read(_CHUNK), b""):
                h.update(c)
        try:
            final = _publicar(tmp, dest, sugerido, overwrite)
        except RutaDemasiadoLarga as larga:                        # lo bajado no se pierde: queda en ``path``
            tmp = None
            res.ok, res.reason, res.detail = False, "path_too_long", "la ruta de destino no cabe"
            res.path, res.size, res.sha256 = larga.recuperado, size, h.hexdigest()
            res.filename = larga.recuperado.name if larga.recuperado else None
            return res
        tmp = None
        res.ok, res.path, res.filename, res.size, res.sha256 = True, final, final.name, size, h.hexdigest()
        res.reason = None
        return res
    except Exception as exc:  # noqa: BLE001 — timeout sin descarga (p. ej. redirigió al login) incluido
        res.ok = False
        res.reason, res.detail = "error", type(exc).__name__
        return res
    finally:
        if ruta_puesta is not None:
            try:
                page.unroute("**/*", ruta_puesta)
            except Exception:  # noqa: BLE001 — página o contexto ya cerrados
                pass
        _borrar(tmp)


def _es_patchright(page: Any) -> bool:
    """La página es de patchright (por su paquete, no por ``TALOS_DRIVER``: es el objeto el que tiene el defecto)."""
    return type(page).__module__.split(".", 1)[0] == "patchright"


_CABECERAS_DEL_NAVEGADOR = ("referer", "accept-language", "origin")   # las que un portal puede mirar al servir
_SALTOS_MAX = 3             # páginas intermedias seguidas que page_download carga antes de rendirse (patchright)
_SEGUNDO_NIVEL = frozenset({"ac", "co", "com", "edu", "gob", "gov", "mil", "net", "org"})


def _sitio(host: str) -> str:
    """Aproximación del sitio registrable (sin la lista de sufijos públicos): ``a.b.gov.co`` → ``b.gov.co``,
    ``x.ejemplo.com`` → ``ejemplo.com``; una IP o ``localhost`` quedan tal cual."""
    host = (host or "").lower().rstrip(".")
    if not host or ":" in host or host.replace(".", "").isdigit():
        return host
    partes = host.split(".")
    n = 3 if len(partes) >= 3 and len(partes[-1]) == 2 and partes[-2] in _SEGUNDO_NIVEL else 2
    return ".".join(partes[-n:])


def _marco_de_la_descarga(page: Any, request: Any) -> bool:
    """¿La navegación es del marco principal o de un marco del mismo sitio que la página (iframe oculto de descarga)?
    Un marco de otro sitio (anuncio, captcha, analítica) no es la descarga: sigue su camino."""
    try:
        marco = request.frame
        if marco is None or marco == page.main_frame or getattr(marco, "parent_frame", None) is None:
            return True
        destino = _sitio(urlsplit(request.url).hostname or "")
        return bool(destino) and destino == _sitio(urlsplit(page.url).hostname or "")
    except Exception:  # noqa: BLE001 — sin marco que mirar (p. ej. ya se fue): se trata como la descarga
        return True


def _poner_ruta_descarga(page: Any, estado: Dict[str, Any]) -> Any:
    """Ruta de petición que toma la primera navegación de la descarga y la aborta en el navegador, guardando en
    ``estado['capturada']`` lo necesario para repetirla por HTTP. La ruta de Talos corre en la etapa de petición, antes
    que la intercepción de respuesta de patchright: al abortar no hay respuesta y no se llama a
    ``Fetch.getResponseBody``. ``estado['pase']`` deja pasar una vez la URL de una página intermedia que se vuelve a
    cargar en el navegador. Lo demás pasa con ``fallback`` (otras rutas del usuario siguen funcionando). ``None`` si no
    se pudo instalar."""
    def manejar(route: Any, request: Any) -> None:
        try:
            url = request.url
            if request.resource_type != "document" or url.split(":", 1)[0].lower() in _SIN_RED:
                route.fallback()
                return
            if estado.get("pase") and url == estado["pase"]:
                estado["pase"] = None
                route.fallback()
                return
            if estado.get("capturada") is not None or not _marco_de_la_descarga(page, request):
                route.fallback()
                return
            try:
                cuerpo = request.post_data_buffer
            except Exception:  # noqa: BLE001
                cuerpo = None
            cab = {str(k).lower(): str(v) for k, v in (request.headers or {}).items()}
            estado["capturada"] = dict(url=url, method=(request.method or "GET").upper(), body=cuerpo,
                                       content_type=cab.get("content-type"), user_agent=cab.get("user-agent"),
                                       headers={k: v for k, v in cab.items() if k in _CABECERAS_DEL_NAVEGADOR})
            route.abort("aborted")      # ERR_ABORTED: como una descarga, la página no pasa a una de error
        except Exception:  # noqa: BLE001 — la ruta nunca rompe la página
            try:
                route.fallback()
            except Exception:  # noqa: BLE001
                pass
    try:
        page.route("**/*", manejar)
    except Exception:  # noqa: BLE001
        return None
    return manejar


def _esperar_captura(page: Any, info: Any, estado: Dict[str, Any], timeout: float) -> None:
    """Tras la acción, espera (moviendo el loop del driver) a que la ruta tome la navegación o llegue la descarga;
    si la tomó, ``_Capturada`` saca a ``page_download`` del ``expect_download``."""
    fin = time.monotonic() + timeout
    while time.monotonic() < fin:
        if estado.get("capturada") is not None:
            raise _Capturada()
        try:
            if info.is_done():
                return
            page.wait_for_timeout(_VIGIA_PASO_MS)
        except Exception:  # noqa: BLE001 — página cerrada: que decida expect_download
            return


def _ir_a(cap: Dict[str, Any], fin_t: float) -> Callable[[Any], None]:
    """Paso que carga en el navegador la página intermedia ``cap`` (ya vista por HTTP) con su ``Referer``."""
    def ir(page: Any) -> None:
        try:
            page.goto(cap["url"], referer=(cap.get("headers") or {}).get("referer"),
                      timeout=int(max(0.1, fin_t - time.monotonic()) * 1000), wait_until="commit")
        except Exception:  # noqa: BLE001 — «Download is starting» o la página se fue a otro lado: lo decide la espera
            pass
    return ir


def _bajar_capturada(page: Any, capturada: Dict[str, Any], dest: Path, max_bytes: int, accept_types: Sequence[str],
                     timeout: float, overwrite: bool) -> DownloadResult:
    """Baja por HTTP la petición que la ruta abortó, con las cookies del contexto y las garantías de ``download``."""
    ctx = page.context
    sess = TalosSession.from_context(ctx)
    r = download(sess, capturada["url"], dest, max_bytes=max_bytes, accept_types=accept_types, timeout=timeout,
                 method=capturada["method"], body=capturada.get("body"), content_type=capturada.get("content_type"),
                 overwrite=overwrite, headers=capturada.get("headers"), user_agent=capturada.get("user_agent"))
    r.via = "browser-http"
    try:
        if sess.renewed:
            sess.to_context(ctx)
    except Exception:  # noqa: BLE001
        pass
    return r


_VIGIA_PASO_MS = 50         # cada cuánto se mira el parcial de Chromium
_VIGIA_SIN_PARCIAL_S = 2.0  # sin rastro del parcial (navegador remoto, nada escrito): el tope queda para el final
_VIGIA_QUIETO_S = 10.0      # parcial que no crece: se deja a save_as, que espera como antes


def _ruta_artefacto(d: Any) -> Optional[str]:
    """Ruta local donde el driver recibe la descarga (Chromium escribe ``<ruta>.crdownload`` mientras baja y la renombra
    al terminar; medido con Playwright 1.61). Es interna de Playwright y patchright; ``None`` si no está (un doble)."""
    try:
        art = d._impl_obj._artifact
        ruta = getattr(art, "absolute_path", None)         # Playwright <= 1.61 lo copia como atributo
        if not ruta:                                       # >= 1.62 solo queda en el inicializador del objeto
            ruta = art._initializer["absolutePath"]
    except Exception:  # noqa: BLE001
        return None
    return ruta if isinstance(ruta, str) and ruta else None


def _tam(p: str) -> Optional[int]:
    try:
        return os.path.getsize(p)
    except OSError:
        return None


def _vigilar_tope(page: Any, d: Any, max_bytes: int) -> Optional[int]:
    """Mira crecer la descarga en curso y la cancela (``Download.cancel()``) en cuanto pasa ``max_bytes``: Playwright
    no da el avance y ``save_as`` espera el archivo entero, así que sin esto una descarga enorme llenaba el disco antes
    del tope. Devuelve el tamaño visto si pasó el tope (cancelada, o ya terminada y más grande: no se copia) y ``None``
    si terminó dentro del tope, falló o no se puede vigilar (sigue ``save_as`` y el tope de siempre al final)."""
    ruta = _ruta_artefacto(d)
    if ruta is None:
        return None
    parcial = ruta + ".crdownload"
    inicio = cambio = time.monotonic()
    visto, previo = False, -1
    fin = _fin_de_descarga(d)
    bombea = True
    while True:
        final = _tam(ruta)
        if final is not None:                        # terminó (Chromium renombró el parcial)
            return final if final > max_bytes else None
        tam = _tam(parcial)
        ahora = time.monotonic()
        if tam is not None:
            if tam > max_bytes:
                try:
                    d.cancel()
                except Exception:  # noqa: BLE001 — sin cancel: se informa igual; delete() espera al final
                    pass
                return tam
            visto = True
            if tam != previo:
                previo, cambio = tam, ahora
            elif ahora - cambio > _VIGIA_QUIETO_S and (fin is None or fin.done() or not bombea):
                # Quieto y terminada (falló: el parcial queda), o sin saber si terminó: failure() decide. Si se sabe
                # que sigue en curso se sigue mirando: un servidor que se detenía más de la ventana y seguía mandando
                # desarmaba el tope (failure() esperaba el archivo entero; pasada f6).
                return None
        elif visto or ahora - inicio > _VIGIA_SIN_PARCIAL_S:
            return None                              # se borró (falló o se canceló) o nunca apareció aquí
        try:
            page.wait_for_timeout(_VIGIA_PASO_MS)
            bombea = True
        except Exception:  # noqa: BLE001 — página cerrada: la descarga sigue en el contexto
            bombea = False                           # time.sleep no mueve el loop del driver: ``fin`` no avanza
            time.sleep(_VIGIA_PASO_MS / 1000)


def _fin_de_descarga(d: Any) -> Any:
    """Tarea en el loop del driver que termina cuando termina la descarga (``failure()`` del artefacto), para saber
    sin bloquear si sigue en curso; ``page.wait_for_timeout`` la hace avanzar. ``None`` si el objeto no es el de
    Playwright/patchright (un doble, el puente): el vigía queda como antes."""
    try:
        t = d._loop.create_task(d._impl_obj._artifact.failure())
    except Exception:  # noqa: BLE001
        return None
    t.add_done_callback(lambda t: t.cancelled() or t.exception())   # sin «exception was never retrieved»
    return t


def _guarda_de_pagina(page: Any) -> Any:
    try:
        return getattr(page.context, "talos_netguard", None)
    except Exception:  # noqa: BLE001 — un doble sin contexto: sin guarda heredada
        return None


def fetch_file(ctx: Any, url: str, dest_dir: Union[str, Path], *, max_bytes: int = 100 * 1024 * 1024,
               accept_types: Sequence[str] = DEFAULT_ACCEPT, login_when: Any = None, timeout: float = 30.0,
               proxy: Optional[str] = None, method: str = "GET", body: Any = None,
               content_type: Optional[str] = None, overwrite: bool = False, page_action: Any = None,
               page: Any = None, idle_timeout: Optional[float] = None,
               total_timeout: Optional[float] = None, require_proxy: bool = False) -> DownloadResult:
    """Escalera HTTP → navegador. Baja ``url`` por HTTP con ``TalosSession.from_context(ctx)``; lo que el servidor
    renovó vuelve al contexto (``to_context``). Si se abstiene por ``login``/``html``/``type``/``empty`` y hay
    ``page_action`` (``callable(page)`` o selector), cae al navegador (``page`` o la primera página del contexto).
    Ante ``throttled`` NO cae: devuelve la espera (``retry_after_s``) para que quien llama la respete. El egreso HTTP
    es el del contexto (``ctx.talos_egress``) salvo ``proxy=``; ante ``egress`` (``require_proxy`` sin proxy) tampoco
    cae. La guarda SSRF del contexto (``ctx.talos_netguard``) se aplica a HTTP; ante ``blocked`` no cae."""
    sess = TalosSession.from_context(ctx)
    block_private, allow_hosts = _guarda_de(ctx, False, ())
    r = download(sess, url, dest_dir, max_bytes=max_bytes, accept_types=accept_types, login_when=login_when,
                 timeout=timeout, proxy=proxy, method=method, body=body, content_type=content_type,
                 overwrite=overwrite, idle_timeout=idle_timeout, total_timeout=total_timeout,
                 require_proxy=require_proxy, block_private=block_private, allow_hosts=allow_hosts)
    try:
        if sess.renewed:
            sess.to_context(ctx)
    except Exception:  # noqa: BLE001 — contexto muerto: se sigue con lo que haya
        pass
    if r.ok or page_action is None or r.reason not in ("login", "html", "type", "empty"):
        return r
    try:
        pg = page
        if pg is None:
            paginas = list(getattr(ctx, "pages", None) or [])
            pg = paginas[0] if paginas else ctx.new_page()
    except Exception as exc:  # noqa: BLE001
        r.detail = f"{r.detail}; sin página para el respaldo ({type(exc).__name__})"
        return r
    rb = page_download(pg, page_action, dest_dir, max_bytes=max_bytes, accept_types=accept_types, timeout=timeout,
                       overwrite=overwrite)
    if not rb.ok:
        rb.detail = f"http: {r.reason}; navegador: {rb.reason}"
    return rb


# ---- captura de la petición real (postbacks no-JSON) -------------------------------------------------------
_NO_REENVIAR = frozenset({"host", "content-length", "connection", "accept-encoding", "user-agent", "cookie",
                          "proxy-authorization", "transfer-encoding", "upgrade"})


def _pares(cuerpo: str) -> List[Tuple[str, str]]:
    return parse_qsl(cuerpo, keep_blank_values=True)


def _aplicar_pares(pares: List[Tuple[str, str]], overrides: Dict[str, Any], strict: bool) -> List[Tuple[str, str]]:
    """Cambia SOLO los campos pedidos. Escalar: todas las apariciones del campo toman ese valor. Lista/tupla: se
    reparte por orden entre las apariciones (sobran → se agregan tras la última; faltan → se quitan). Orden y demás
    campos repetidos intactos."""
    out = list(pares)
    for campo, valor in overrides.items():
        idx = [i for i, (k, _) in enumerate(out) if k == campo]
        if not idx:
            if strict:
                raise KeyError(f"el campo {campo!r} no está en la petición capturada")
            out.extend((campo, str(v)) for v in (valor if isinstance(valor, (list, tuple)) else [valor]))
            continue
        if isinstance(valor, (list, tuple)):
            vals = [str(v) for v in valor]
            for n, i in enumerate(idx):
                if n < len(vals):
                    out[i] = (campo, vals[n])
            resto = vals[len(idx):]
            quitar = idx[len(vals):] if len(vals) < len(idx) else []
            for j, v in enumerate(resto):
                out.insert(idx[-1] + 1 + j, (campo, v))
            for i in reversed(quitar):
                del out[i]
        else:
            for i in idx:
                out[i] = (campo, str(valor))
    return out


def _json_poner(dato: Any, ruta: str, valor: Any, strict: bool) -> None:
    partes = ruta.split(".")
    cur = dato
    for p in partes[:-1]:
        try:
            cur = cur[int(p)] if isinstance(cur, list) else cur[p]
        except (KeyError, IndexError, ValueError, TypeError):
            raise KeyError(f"la ruta {ruta!r} no existe en el JSON capturado") from None
    ult = partes[-1]
    if isinstance(cur, list):
        try:
            cur[int(ult)] = valor
        except (IndexError, ValueError):
            raise KeyError(f"la ruta {ruta!r} no existe en el JSON capturado") from None
    elif isinstance(cur, dict):
        if ult not in cur and strict:
            raise KeyError(f"el campo {ruta!r} no está en el JSON capturado")
        cur[ult] = valor
    else:
        raise KeyError(f"la ruta {ruta!r} no existe en el JSON capturado")


@dataclass
class CapturedRequest:
    """Una petición real del navegador: método, URL, cabeceras (SIN ``Cookie``) y cuerpo tal como salió."""
    method: str
    url: str
    headers: Dict[str, str]
    body: Optional[str] = None

    @property
    def content_type(self) -> str:
        for k, v in self.headers.items():
            if k.lower() == "content-type":
                return str(v)
        return ""

    def replay(self, requester: Callable, overrides: Optional[Dict[str, Any]] = None, *, timeout: float = 15.0,
               lang: str = "es-CO,es;q=0.9", strict: bool = True) -> Any:
        """Reenvía la petición por ``requester`` (el ``request`` de ``make_requester``, que pone la sesión) cambiando
        SOLO los campos de ``overrides``: del cuerpo ``application/x-www-form-urlencoded`` (orden y campos repetidos
        preservados), de un cuerpo JSON (clave de primer nivel o ruta con puntos ``a.b.0``) o de la query si no hay
        cuerpo. Un campo que no existe → ``KeyError`` (``strict=False`` lo agrega). Devuelve la respuesta."""
        ov = dict(overrides or {})
        url, body = self.url, self.body
        ctype = self.content_type
        base = ctype.split(";", 1)[0].strip().lower()
        if ov:
            if not body:
                p = urlsplit(url)
                nuevos = _aplicar_pares(_pares(p.query), ov, strict)
                url = p._replace(query=urlencode(nuevos)).geturl()
            elif base == "application/json" or base.endswith("+json"):
                dato = json.loads(body)
                for k, v in ov.items():
                    if isinstance(dato, dict) and k in dato:
                        dato[k] = v
                    else:
                        _json_poner(dato, k, v, strict)
                body = json.dumps(dato, ensure_ascii=False, separators=(",", ":"))
            elif base in ("", "application/x-www-form-urlencoded"):
                body = urlencode(_aplicar_pares(_pares(body), ov, strict))
            else:
                raise ValueError(f"no se sabe cambiar campos en un cuerpo {base!r}")
        hdrs = {k: v for k, v in self.headers.items()
                if k.lower() not in _NO_REENVIAR and not k.startswith(":") and not k.lower().startswith("sec-")
                and k.lower() != "content-type"}
        return requester(self.method, url, lang=lang, timeout=timeout, headers=hdrs, body=body,
                         content_type=ctype or None)


class RequestTap:
    """Observador instalado por :func:`capture_request`: guarda las peticiones que casan con el predicado."""

    def __init__(self, predicate: Any, max_captures: int = 20):
        self._pred = predicate
        self.max_captures = max_captures
        self.captured: List[CapturedRequest] = []
        self._page: Any = None

    def _casa(self, cap: CapturedRequest) -> bool:
        p = self._pred
        if p is None:
            return True
        if callable(p):
            return bool(p(cap))
        if isinstance(p, re.Pattern):
            return bool(p.search(cap.url))
        return str(p) in cap.url

    def _on(self, request: Any) -> None:
        try:                                          # solo propiedades síncronas; nunca romper la page
            if len(self.captured) >= self.max_captures:
                return
            try:
                cuerpo = request.post_data
            except Exception:  # noqa: BLE001 — binario: no es un postbacks de formulario/JSON
                cuerpo = None
            cab = {str(k): str(v) for k, v in (request.headers or {}).items()
                   if str(k).lower() not in ("cookie", "cookie2", "proxy-authorization")}
            cap = CapturedRequest(method=(request.method or "GET").upper(), url=request.url, headers=cab,
                                  body=cuerpo)
            if self._casa(cap):
                self.captured.append(cap)
        except Exception:  # noqa: BLE001
            pass

    @property
    def last(self) -> Optional[CapturedRequest]:
        return self.captured[-1] if self.captured else None

    @property
    def first(self) -> Optional[CapturedRequest]:
        return self.captured[0] if self.captured else None

    def close(self) -> None:
        try:
            self._page.remove_listener("request", self._on)
        except Exception:  # noqa: BLE001
            pass


def capture_request(page: Any, predicate: Any = None, *, max_captures: int = 20) -> RequestTap:
    """Engancha ``page.on('request')`` y captura las peticiones REALES que cumplan ``predicate`` (``callable(
    CapturedRequest) -> bool``, subcadena de la URL o ``re.Pattern`` sobre la URL; ``None`` = todas). Generaliza
    :class:`~talos.transport.XhrTap` a postbacks no-JSON (formularios, fragmentos HTML): método, URL, cabeceras sin
    ``Cookie`` y cuerpo. Se lee ``tap.last`` / ``tap.captured`` después de provocar la acción; cada captura sabe
    repetirse con :meth:`CapturedRequest.replay`, cambiando solo los campos que se indiquen (p. ej. el índice de
    página sin tocar la clave que el portal emite en cada vista)."""
    tap = RequestTap(predicate, max_captures)
    tap._page = page
    try:
        page.on("request", tap._on)
    except Exception:  # noqa: BLE001 — sin page.on utilizable no se captura (no rompe nada)
        pass
    return tap
