"""Sellado portable de secretos en reposo: cookies de sesión del perfil, almacén de la cuenta, caché HTTP y
``TalosSession.save``.

* **Windows**: DPAPI como siempre (lo aplica cada módulo con su entropía; este módulo no lo cambia).
* **Los demás SO, con clave**: AES-256-GCM (``cryptography``, dependencia obligatoria). Formato v1::

      b"TSK1" | versión (1 B) | id de la clave (8 B) | atadura (8 B) | nonce (12 B) | cifrado + etiqueta (16 B)

  El AAD es la cabecera entera más ``propósito \\0 contexto`` (``session-cookies`` + la carpeta del perfil,
  ``account`` + el nombre de la cuenta, ``http-cache`` + el nombre de la entrada, ``talos-session``): el archivo de
  otra identidad o de otro uso no se abre aunque la clave sea la misma. La atadura (8 B de sha256 del propósito y el
  contexto) y el id de la clave van en claro solo para dar un error claro; quien decide es la etiqueta GCM.
* **Sin clave** (y sin DPAPI): como antes (cada módulo: en claro con permiso 0600, o se niega), con UN aviso por
  proceso y uso. Un archivo ya sellado no se reescribe en claro por faltar la clave (:func:`refuse_downgrade`).

Clave (32 bytes): ``Config.seal_key`` o el ``seal_key=`` de cada API > ``TALOS_SEAL_KEY`` (base64) >
``TALOS_SEAL_KEY_FILE`` (archivo con los 32 bytes o con su base64; es como Docker monta un secreto, en
``/run/secrets/<nombre>``). Una clave mal formada o un archivo de clave que falta es un error claro
(:class:`SealKeyError`), nunca una caída silenciosa al claro. La clave no va a logs, ``repr``, mensajes ni archivos:
solo su id (HMAC-SHA256 truncado a 8 bytes, no deja deducir la clave). De la clave se derivan con HKDF la de AES y,
aparte, la del id. El nonce es aleatorio (96 bits): por clave, el límite prudente son 2^32 sellados.

En memoria: la clave derivada vive en un ``bytearray`` que se pone a cero cuando la :class:`SealKey` se libera
(o con :meth:`SealKey.wipe`), y lo que este módulo lee de ``TALOS_SEAL_KEY_FILE`` (el archivo, su base64 y los 32
bytes) se borra al terminar de usarlo. :func:`forget_keys` suelta la caché del proceso (lo llama
``TalosBrowser.stop()`` con ``seal_profile``). Límite: ``TALOS_SEAL_KEY`` sigue en ``os.environ`` y una
``Config.seal_key`` es un objeto de quien la pasó; ninguno de los dos se puede borrar desde aquí.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re
import stat
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from .metrics import get_logger, log_kv
from .session_cookies import SessionFileError

MAGIC = b"TSK1"
_VERSION = 1
_LARGO_KID = 8
_LARGO_ATADURA = 8
_LARGO_NONCE = 12
_LARGO_TAG = 16
_CABECERA = len(MAGIC) + 1 + _LARGO_KID + _LARGO_ATADURA + _LARGO_NONCE
_INFO_AES = b"TalosBrowser/seal/aes-256-gcm/v1"
_INFO_KID = b"TalosBrowser/seal/key-id/v1"
ENV_KEY = "TALOS_SEAL_KEY"
ENV_KEY_FILE = "TALOS_SEAL_KEY_FILE"
_PISTA = "define TALOS_SEAL_KEY (base64 de 32 bytes), TALOS_SEAL_KEY_FILE o Config.seal_key"


def _log():
    return get_logger("talos.seal")


class SealKeyError(SessionFileError, ValueError):
    """La clave de sellado está mal configurada (no es de 32 bytes, base64 inválido, archivo que no se lee). El
    mensaje dice DE DÓNDE vino, nunca su contenido."""


def has_dpapi() -> bool:
    """¿Hay DPAPI? (Windows). Función aparte para simular otro SO en las pruebas."""
    return os.name == "nt"


def _borrar(buf: Any) -> None:
    """Pone a cero un búfer que creó ESTE módulo (nunca uno de quien llama). ``bytearray``: en su sitio. ``bytes``:
    solo en CPython y si su contenido está donde se espera (si no, no toca nada); son inmutables para Python, pero
    nadie más tiene estos (los crea este módulo y no salen de él)."""
    if isinstance(buf, bytearray):
        buf[:] = bytes(len(buf))
        return
    if not isinstance(buf, bytes) or len(buf) < 2 or sys.implementation.name != "cpython":
        return
    try:
        import ctypes
        dir_ = id(buf) + bytes.__basicsize__ - 1          # PyBytesObject.ob_sval
        if ctypes.string_at(dir_, len(buf)) == buf:
            ctypes.memset(dir_, 0, len(buf))
    except Exception:  # noqa: BLE001 — sin ctypes no se borra; el resto sigue igual
        pass


class SealKey:
    """Clave de sellado ya validada. Guarda el objeto AES (con la clave derivada), no el texto que la trajo, y
    ``repr``/``str`` solo muestran su id y su origen. Dos ``SealKey`` son iguales si su id lo es. La clave derivada
    vive en un ``bytearray`` propio que se pone a cero al liberarse la ``SealKey`` o con :meth:`wipe`."""

    __slots__ = ("_aes", "_dk", "kid", "source")

    def __init__(self, material: bytes, source: str = "seal_key"):
        if not isinstance(material, (bytes, bytearray)) or len(material) != 32:
            raise SealKeyError(f"{source}: la clave de sellado debe tener 32 bytes (AES-256)")
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        derivada = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO_AES).derive(material)
        self._dk = bytearray(derivada)               # la única copia que queda: AESGCM guarda una referencia a ella
        _borrar(derivada)
        self._aes = AESGCM(self._dk)
        self.kid = hmac.digest(material, _INFO_KID, "sha256")[:_LARGO_KID]   # OpenSSL: limpia su contexto al salir
        self.source = source

    def wipe(self) -> None:
        """Pone a cero la clave derivada y deja esta ``SealKey`` inservible (sellar o abrir con ella da
        :class:`SealKeyError`). Lo hace solo al liberarse; llamarlo a mano rompe a quien aún la use."""
        dk = getattr(self, "_dk", None)
        self._aes = None                             # primero el AES (OpenSSL limpia su contexto al liberarlo)
        self._dk = None
        if dk is not None:
            _borrar(dk)

    def __del__(self):
        try:
            self.wipe()
        except Exception:  # noqa: BLE001 — al cerrar el intérprete puede faltar todo
            pass

    @property
    def key_id(self) -> str:
        return self.kid.hex()

    def __repr__(self) -> str:
        return f"SealKey(id={self.key_id}, source={self.source})"

    __str__ = __repr__

    def __eq__(self, otro: Any) -> bool:
        return isinstance(otro, SealKey) and hmac.compare_digest(self.kid, otro.kid)

    def __hash__(self) -> int:
        return hash(self.kid)

    def __reduce__(self):
        raise TypeError("una SealKey no se serializa (llevaría la clave)")


def generate_key() -> str:
    """Una clave nueva en base64 (32 bytes de ``os.urandom``), lista para ``TALOS_SEAL_KEY`` o un secreto."""
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _de_base64(texto: str) -> Optional[bytes]:
    s = "".join(texto.split()).replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    try:
        return base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        return None


_BLANCOS = b" \t\r\n\x0b\x0c"
_URLSAFE = bytes.maketrans(b"-_", b"+/")
_B64 = re.compile(rb"[A-Za-z0-9+/]*={0,2}")


def _de_base64_bytes(texto: "bytes | bytearray") -> Optional[bytes]:
    """Como :func:`_de_base64` pero sobre bytes y sin dejar copias de texto: cada paso intermedio es un
    ``bytearray`` que se borra al salir (el resultado lo borra quien llama)."""
    pasos: list = []
    try:
        t = bytearray(texto)                           # copia propia (la de quien llama no se toca)
        pasos.append(t)
        t = t.translate(None, _BLANCOS)
        pasos.append(t)
        t = t.translate(_URLSAFE)
        pasos.append(t)
        if not _B64.fullmatch(t):
            return None
        relleno = -len(t) % 4
        p = bytearray(len(t) + relleno)                # sin crecer en su sitio: crecer deja la copia vieja suelta
        pasos.append(p)
        p[:len(t)] = t
        p[len(t):] = b"=" * relleno
        return binascii.a2b_base64(p)
    except (binascii.Error, ValueError):
        return None
    finally:
        for b in pasos:
            _borrar(b)


def coerce_key(valor: Any, source: str = "seal_key") -> Optional[SealKey]:
    """``None``/vacío → ``None``; una :class:`SealKey` tal cual; ``bytes`` de 32 → esa clave; texto (o bytes) en
    base64 de 32 bytes → esa clave. Otra cosa → :class:`SealKeyError` (sin el valor en el mensaje)."""
    if valor is None or (isinstance(valor, (str, bytes, bytearray)) and len(valor) == 0):
        return None
    if isinstance(valor, SealKey):
        return valor
    if isinstance(valor, (bytes, bytearray)):
        if len(valor) == 32:
            return SealKey(valor, source)
        crudo = _de_base64_bytes(valor)
        try:
            if crudo is None or len(crudo) != 32:
                raise SealKeyError(f"{source}: se esperan 32 bytes o su base64 (p. ej. de talos.seal.generate_key())")
            return SealKey(crudo, source)
        finally:
            _borrar(crudo)
    if isinstance(valor, str):
        crudo = _de_base64(valor)
        try:
            if crudo is None or len(crudo) != 32:
                raise SealKeyError(f"{source}: se espera el base64 de 32 bytes (p. ej. de talos.seal.generate_key())")
            return SealKey(crudo, source)
        finally:
            _borrar(crudo)
    raise SealKeyError(f"{source}: tipo no admitido ({type(valor).__name__}); se espera base64 o 32 bytes")


_CACHE_MU = threading.Lock()
_CACHE: dict = {}                     # una sola entrada: (origen, huella) → SealKey


def _cacheada(marca: tuple, fabricar) -> SealKey:
    with _CACHE_MU:
        k = _CACHE.get(marca)
        if k is None:
            k = fabricar()
            _CACHE.clear()
            _CACHE[marca] = k
        return k


def forget_keys() -> int:
    """Suelta las claves de la caché del proceso (las de ``TALOS_SEAL_KEY`` y ``TALOS_SEAL_KEY_FILE``). Quien aún
    tenga una (otro navegador abierto, un :class:`~talos.sealedprofile.SealedProfile`) la sigue usando; cuando nadie
    la tiene, su clave derivada se pone a cero. La siguiente :func:`resolve_key` vuelve a leer el archivo. Devuelve
    cuántas soltó."""
    with _CACHE_MU:
        n = len(_CACHE)
        _CACHE.clear()
    return n


_PERMISOS_AVISADOS: set = set()
_SECRETOS_ORQUESTADOR = ("/run/secrets/", "/var/run/secrets/")


def _avisar_permisos(ruta: str, st: os.stat_result) -> bool:
    """Un aviso por proceso y archivo si ``TALOS_SEAL_KEY_FILE`` lo pueden leer o escribir otros (grupo u otros
    usuarios) o es de otro usuario que no es root, como hace ``ssh`` con una llave privada; no es un error. Sin aviso
    en Windows (los bits de modo no dicen nada) ni bajo ``/run/secrets`` (Docker, compose, Kubernetes): allí los
    permisos los pone el orquestador y dentro del contenedor solo corre la cuenta. Devuelve si avisó."""
    if os.name == "nt" or ruta.startswith(_SECRETOS_ORQUESTADOR):
        return False
    getuid = getattr(os, "getuid", None)
    abierto = bool(st.st_mode & 0o077)
    ajeno = getuid is not None and st.st_uid not in (0, getuid())
    if not (abierto or ajeno) or ruta in _PERMISOS_AVISADOS:
        return False
    _PERMISOS_AVISADOS.add(ruta)
    log_kv(_log(), logging.WARNING, "seal_key_file_permissions", path=ruta, mode=oct(stat.S_IMODE(st.st_mode)),
           owner_uid=st.st_uid,
           reason="otros usuarios pueden leer o cambiar la clave de sellado; chmod 0600 (o 0400) y que sea del "
                  "usuario que corre Talos")
    return True


def _de_archivo(ruta: str) -> SealKey:
    buf = bytearray(4096)
    try:
        with open(ruta, "rb", buffering=0) as f:          # sin búfer de Python: lo leído va solo a ``buf``
            st = os.fstat(f.fileno())
            marca = ("archivo", ruta, st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))
            with _CACHE_MU:
                k = _CACHE.get(marca)
            if k is not None:
                return k
            _avisar_permisos(ruta, st)
            n = f.readinto(buf)
    except OSError as exc:
        _borrar(buf)
        raise SealKeyError(f"{ENV_KEY_FILE}: no se pudo leer {ruta} ({type(exc).__name__})") from None
    crudo = bytearray(memoryview(buf)[:n])                # sin la copia intermedia de ``buf[:n]``
    _borrar(buf)
    try:
        if n == 32:                                       # 32 bytes crudos (head -c 32 /dev/urandom)
            return _cacheada(marca, lambda: SealKey(crudo, ENV_KEY_FILE))
        return _cacheada(marca, lambda: coerce_key(crudo, ENV_KEY_FILE) or _vacia())
    finally:
        _borrar(crudo)


def _vacia() -> SealKey:
    raise SealKeyError(f"{ENV_KEY_FILE}: el archivo de la clave está vacío")


def resolve_key(explicita: Any = None) -> Optional[SealKey]:
    """La clave vigente: la explícita (``Config.seal_key``/``seal_key=``), si no ``TALOS_SEAL_KEY``, si no
    ``TALOS_SEAL_KEY_FILE``; ``None`` si no hay ninguna. Mal configurada → :class:`SealKeyError`."""
    k = coerce_key(explicita)
    if k is not None:
        return k
    env = os.environ.get(ENV_KEY, "")
    if env.strip():
        return _cacheada(("env", env), lambda: coerce_key(env, ENV_KEY))
    ruta = os.environ.get(ENV_KEY_FILE, "").strip()
    if ruta:
        return _de_archivo(ruta)
    return None


# ---- AES-256-GCM -------------------------------------------------------------------------------------------------
def _atadura(proposito: str, contexto: str) -> bytes:
    return hashlib.sha256(_ad_extra(proposito, contexto)).digest()[:_LARGO_ATADURA]


def _ad_extra(proposito: str, contexto: str) -> bytes:
    return proposito.encode("utf-8") + b"\0" + str(contexto).encode("utf-8", "surrogatepass")


def is_sealed(raw: bytes) -> bool:
    """¿Es un blob AES de este módulo?"""
    return bytes(raw[:len(MAGIC)]) == MAGIC


def _aes_de(key: SealKey):
    aes = key._aes
    if aes is None:
        raise SealKeyError(f"la clave de sellado {key.key_id} ya se borró de la memoria (SealKey.wipe)")
    return aes


def _no_borrada(key: SealKey) -> None:
    """Tras cifrar o descifrar: si otro hilo llamó a :meth:`SealKey.wipe` mientras tanto, AES pudo usar la clave a
    medio poner en cero (``AESGCM`` lee el ``bytearray`` en cada llamada) y lo sellado no valdría: error. ``wipe``
    suelta ``_dk`` ANTES de borrarla, así que si el borrado se solapó, aquí ya se ve ``None``."""
    if key._dk is None:
        raise SealKeyError(f"la clave de sellado {key.key_id} se borró de la memoria a mitad de uso (SealKey.wipe)")


def seal_aes(payload: bytes, key: SealKey, *, purpose: str, context: str = "") -> bytes:
    """Sella ``payload`` atado a ``purpose`` y ``context``."""
    aes = _aes_de(key)
    cab = MAGIC + bytes([_VERSION]) + key.kid + _atadura(purpose, context) + os.urandom(_LARGO_NONCE)
    sellado = cab + aes.encrypt(cab[-_LARGO_NONCE:], bytes(payload), cab + _ad_extra(purpose, context))
    _no_borrada(key)
    return sellado


def open_aes(raw: bytes, key: Optional[SealKey], *, purpose: str, context: str = "") -> bytes:
    """Abre un blob de :func:`seal_aes`. :class:`~talos.session_cookies.SessionFileError` con la causa (sin
    contenido): truncado, otra versión, sin clave, otra clave, otra identidad u otro uso, o alterado."""
    raw = bytes(raw)
    if not is_sealed(raw):
        raise SessionFileError("no es un archivo sellado con AES")
    if len(raw) < _CABECERA + _LARGO_TAG:
        raise SessionFileError("archivo sellado truncado")
    if raw[len(MAGIC)] != _VERSION:
        raise SessionFileError(f"versión de sellado no admitida ({raw[len(MAGIC)]})")
    i = len(MAGIC) + 1
    kid, atadura = raw[i:i + _LARGO_KID], raw[i + _LARGO_KID:i + _LARGO_KID + _LARGO_ATADURA]
    if key is None:
        raise SessionFileError(f"archivo sellado con la clave {kid.hex()} y no hay clave de sellado: {_PISTA}")
    if not hmac.compare_digest(kid, key.kid):
        raise SessionFileError(f"archivo sellado con otra clave ({kid.hex()}; la actual es {key.key_id})")
    if not hmac.compare_digest(atadura, _atadura(purpose, context)):
        raise SessionFileError("el archivo sellado es de otra identidad o de otro uso: no se abre aquí")
    from cryptography.exceptions import InvalidTag
    cab = raw[:_CABECERA]
    try:
        claro = _aes_de(key).decrypt(cab[-_LARGO_NONCE:], raw[_CABECERA:], cab + _ad_extra(purpose, context))
    except InvalidTag:
        _no_borrada(key)                                  # la causa fue un wipe a la vez, no el archivo
        raise SessionFileError("archivo sellado alterado o truncado (no pasa la autenticación)") from None
    _no_borrada(key)
    return claro


# ---- políticas comunes -------------------------------------------------------------------------------------------
def file_is_sealed(path: "str | Path") -> bool:
    """¿El archivo existe y empieza como un blob AES? (``False`` si falta o no se lee.)"""
    try:
        with open(path, "rb") as f:
            return is_sealed(f.read(len(MAGIC)))
    except OSError:
        return False


def refuse_downgrade(path: "str | Path", what: str) -> None:
    """Sin clave, NO se reescribe en claro un archivo que ya estaba sellado: se lanza y el sellado queda intacto
    para cuando vuelva la clave (falla cerrado, como DPAPI)."""
    if file_is_sealed(path):
        raise SessionFileError(f"{what} está sellado y no hay clave de sellado: no se reescribe en claro ({_PISTA})")


_AVISADOS: set = set()
_AVISO_MU = threading.Lock()


def warn_plaintext(what: str) -> None:
    """Un aviso por proceso y uso: sin DPAPI ni clave, ``what`` se guarda en claro (permiso 0600)."""
    with _AVISO_MU:
        if what in _AVISADOS:
            return
        _AVISADOS.add(what)
    log_kv(_log(), logging.WARNING, "seal_plaintext", what=what,
           reason=f"sin DPAPI ni clave de sellado se guarda en claro con permiso 0600; {_PISTA}")
