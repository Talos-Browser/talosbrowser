"""Cookies de SESIÓN que sobreviven al cierre del navegador (opt-in: ``Config.persist_session_cookies``).

Chromium guarda en el perfil las cookies PERSISTENTES (con ``Expires``/``Max-Age``) pero descarta al cerrar las de
SESIÓN, justo donde muchos portales (ASP.NET, WS-Federation, SAML) guardan el inicio de sesión. Este módulo guarda
esas cookies de sesión COMPLETAS (todos sus atributos) en ``<perfil>/.talos_session`` y las repone al reabrir.

Decisiones (y por qué):

* **Solo cookies de sesión** (``expires == -1``). Las persistentes ya las guarda Chromium en su base del perfil;
  reponerlas desde una foto más vieja podría PISAR un valor renovado después (p. ej. si el proceso murió tras la
  última foto). Y nunca se pisa una cookie que el contexto ya tenga con la misma clave (nombre, dominio, ruta,
  partición): lo vivo es más nuevo que la foto.
* **Tope de antigüedad por cookie** (``max_age_s``): cada cookie lleva ``seen_at``, la primera vez que Talos vio ESE
  valor. Una renovación (valor nuevo) la rejuvenece; un valor que lleva más que el tope no se repone. Una foto
  guardada hace un minuto puede llevar una sesión de hace tres días: la antigüedad de la foto no sirve.
* **Prefijos** ``__Secure-`` (exige ``secure``) y ``__Host-`` (exige ``secure``, ruta ``/`` y cookie de host, sin
  dominio con punto): un registro que no cumple se descarta, porque Chromium lo rechaza y ``add_cookies`` es
  TODO-O-NADA por lote (medido con Playwright 1.61: una inválida tumba el lote entero).
* **Secreto.** Es material de suplantación: nunca va a los logs (solo conteos) ni a ``export_profile`` salvo que se
  pida. En Windows ``chmod 0o600`` no protege nada (solo alterna el bit de solo lectura y las ACL heredadas siguen),
  así que se cifra con **DPAPI** (``CryptProtectData`` por ``ctypes``, sin dependencias), con alcance de usuario:
  otro usuario del equipo, o una copia del archivo en otra máquina, no lo puede descifrar, y el MAC de DPAPI hace
  que un archivo plantado por otro usuario se rechace (no se puede fijar una sesión ajena). La entropía lo ata
  además a la carpeta del perfil, como el AES: la copia en el perfil de otra identidad no abre (un ``TSC1D`` de antes,
  con entropía fija, no dice de quién es: por defecto NO se abre, como el de otra identidad; ``migrate_v1`` o
  ``TALOS_DPAPI_REJECT_V1=0`` lo leen y lo reescriben atado, :func:`rebind_v1`). Es la misma protección
  que Chromium da a su propia base de cookies en Windows; sin cifrar, este archivo sería el eslabón débil. Si DPAPI
  falla, NO se escribe en claro (falla cerrado, se avisa en el log). En POSIX, permisos ``0o600`` y se rechaza un
  archivo de otro dueño; con clave de sellado (:mod:`talos.seal`: ``Config.seal_key``, ``TALOS_SEAL_KEY`` o
  ``TALOS_SEAL_KEY_FILE``) va además cifrado con AES-256-GCM y atado a la carpeta del perfil. Sin clave, en claro
  como antes (con un aviso), y un archivo ya sellado no se reescribe en claro.
* **Escritura atómica**: temporal en la misma carpeta (``mkstemp``, 0600) + ``fsync`` + ``os.replace``. Un corte a
  mitad deja la foto anterior COMPLETA; el temporal huérfano lo borra el siguiente dueño del perfil.
* **Un solo escritor**: solo se lee y escribe con el candado del perfil tomado (:mod:`talos.profilelock`).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from ._atomico import reemplazar
from .metrics import get_logger, log_kv
from .errors import TalosError
from .sitecookies import is_site_cookie
from ._marca_cuenta import es_marca

SESSION_FILE = ".talos_session"
_TMP_PREFIX = SESSION_FILE + "."
_TMP_SUFFIX = ".tmp"
_MAGIC_DPAPI = b"TSC2D"          # Windows: blob DPAPI (alcance usuario) atado a propósito y contexto, como el AES
_MAGIC_DPAPI_V1 = b"TSC1D"       # el de antes, con la entropía fija: por defecto no abre; con «=0» se lee y se reata
ENV_REJECT_V1 = "TALOS_DPAPI_REJECT_V1"   # por defecto un TSC1D no se abre; «0»/«false»/«no»/«off» lo admite (migración)
_MAGIC_PLAIN = b"TSC1P"          # POSIX: JSON en claro con permisos 0600
_VERSION = 1
_ENTROPY = b"TalosBrowser/session-cookies/v1"   # entropía FIJA de los blobs TSC1D (solo para leerlos)
_ENTROPY_V2 = b"TalosBrowser/dpapi-bound/v2"    # prefijo de la entropía atada de los TSC2D (:func:`_entropia`)
# Atributos que se conservan (lo que devuelve ``BrowserContext.cookies()`` en 1.61, incluida la partición CHIPS).
_FIELDS = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite", "partitionKey",
           "_crHasCrossSiteAncestor")


def _log():
    return get_logger("talos.session")


def _now() -> float:
    """Reloj de pared (inyectable en pruebas con monkeypatch)."""
    return time.time()


class SessionFileError(TalosError, Exception):
    """El archivo de sesión no se pudo leer/descifrar/validar. El mensaje NUNCA incluye contenido del archivo."""


# ---- DPAPI (Windows) por ctypes ---------------------------------------------------------------------------------
_DPAPI_MU = threading.Lock()
_DPAPI: Optional[dict] = None


def _dpapi_api() -> dict:
    """La clase ``_Blob``, las DLL y las firmas de DPAPI, creadas UNA vez por proceso. Antes se construían en cada
    llamada: cada ``class _Blob(ctypes.Structure)`` y su ``POINTER`` quedan en cachés de ``ctypes`` que no se vacían
    (medido: ~11 KB retenidos por cifrado/descifrado; en una corrida de una hora con ``SessionHost``, decenas de MB)."""
    global _DPAPI
    if _DPAPI is None:
        with _DPAPI_MU:
            if _DPAPI is None:
                import ctypes
                from ctypes import wintypes

                class _Blob(ctypes.Structure):
                    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

                crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                for nombre in ("CryptProtectData", "CryptUnprotectData"):
                    f = getattr(crypt32, nombre)
                    f.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
                                  ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
                    f.restype = wintypes.BOOL
                kernel32.LocalFree.argtypes = [ctypes.c_void_p]
                kernel32.LocalFree.restype = ctypes.c_void_p
                _DPAPI = {"Blob": _Blob, "protect": crypt32.CryptProtectData,
                          "unprotect": crypt32.CryptUnprotectData, "free": kernel32.LocalFree}
    return _DPAPI


def _dpapi(data: bytes, *, protect: bool, entropy: bytes = _ENTROPY) -> bytes:
    """Cifra/descifra con DPAPI (alcance usuario). ``entropy`` separa a cada consumidor: un blob de otro uso de
    Talos (p. ej. :meth:`talos.cookiesession.TalosSession.save`) no se descifra como si fuera este."""
    import ctypes

    api = _dpapi_api()
    _Blob = api["Blob"]
    fn = api["protect"] if protect else api["unprotect"]
    free = api["free"]

    def _in(b: bytes):
        buf = ctypes.create_string_buffer(b, len(b))
        return buf, _Blob(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    _b1, blob_in = _in(data)
    _b2, blob_ent = _in(entropy)
    out = _Blob()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    ok = fn(ctypes.byref(blob_in), None, ctypes.byref(blob_ent), None, None, CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out))
    if not ok:
        raise SessionFileError(f"DPAPI {'cifrar' if protect else 'descifrar'} falló "
                               f"(winerror {ctypes.get_last_error()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        free(ctypes.cast(out.pbData, ctypes.c_void_p))


_PROPOSITO = "session-cookies"


def _entropia(purpose: str, context: str) -> bytes:
    """Entropía DPAPI de un blob ``TSC2D``: ata ``purpose`` y ``context`` como el AAD del AES (:mod:`talos.seal`), así
    el archivo de otra identidad (otra carpeta, otra cuenta, otra entrada de la caché) no se abre aquí. Cada parte va
    con su largo delante: dos pares distintos nunca dan la misma entropía."""
    p = str(purpose).encode("utf-8", "surrogatepass")
    c = str(context).encode("utf-8", "surrogatepass")
    return _ENTROPY_V2 + b"\0" + len(p).to_bytes(4, "big") + p + len(c).to_bytes(4, "big") + c


def _seal(payload: bytes, *, purpose: str = _PROPOSITO, context: str = "", key: Any = None,
          guard: "str | Path | None" = None, what: str = SESSION_FILE) -> bytes:
    """DPAPI en Windows, atado a ``purpose``/``context`` (blob ``TSC2D``). En los demás SO: AES-256-GCM atado a lo
    mismo si hay clave (:mod:`talos.seal`); sin clave, en claro 0600 con un aviso, salvo que ``guard`` ya esté
    sellado (no se baja)."""
    from . import seal as S
    if S.has_dpapi():
        return _MAGIC_DPAPI + _dpapi(payload, protect=True, entropy=_entropia(purpose, context))
    k = S.resolve_key(key)
    if k is not None:
        return S.seal_aes(payload, k, purpose=purpose, context=context)
    if guard is not None:
        S.refuse_downgrade(guard, what)
    S.warn_plaintext(what)
    return _MAGIC_PLAIN + payload


def _unseal(raw: bytes, *, purpose: str = _PROPOSITO, context: str = "", key: Any = None,
            aceptar_v1: bool = False) -> bytes:
    from . import seal as S
    if S.is_sealed(raw):                       # AES: en cualquier SO, solo con la clave
        return S.open_aes(raw, S.resolve_key(key), purpose=purpose, context=context)
    if S.has_dpapi():
        if raw.startswith(_MAGIC_DPAPI):
            try:
                return _dpapi(raw[len(_MAGIC_DPAPI):], protect=False, entropy=_entropia(purpose, context))
            except SessionFileError as exc:
                raise SessionFileError(f"{exc}: de otra identidad, de otro usuario o equipo, o alterado") from None
        if raw.startswith(_MAGIC_DPAPI_V1):
            # De antes del atado (entropía fija): no dice de quién es, y una copia de otra identidad se vería igual.
            # Por defecto no abre (falla cerrado). Solo con TALOS_DPAPI_REJECT_V1=0 (o desde migrate_v1, que el dueño
            # llama sobre carpetas que sabe suyas) se lee, y quien tiene el candado lo reescribe atado (rebind_v1).
            if not aceptar_v1 and _rechaza_v1():
                _avisar_v1_rechazado()
                raise SessionFileError(f"formato DPAPI de antes del atado (TSC1D): rechazado por defecto; para "
                                       f"migrarlo, talos migrate-dpapi o {ENV_REJECT_V1}=0")
            return _dpapi(raw[len(_MAGIC_DPAPI_V1):], protect=False, entropy=_ENTROPY)
        raise SessionFileError("formato no admitido en Windows (se exige DPAPI)")
    if raw.startswith((_MAGIC_DPAPI, _MAGIC_DPAPI_V1)):
        raise SessionFileError("archivo cifrado con DPAPI: solo se abre en Windows, mismo usuario y equipo")
    if not raw.startswith(_MAGIC_PLAIN):
        raise SessionFileError("formato desconocido")
    return raw[len(_MAGIC_PLAIN):]                 # en claro (de antes de la clave): se lee y se resella al guardar


_V1_AVISADO = False


def _rechaza_v1() -> bool:
    """Un ``TSC1D`` no se abre (falla cerrado) salvo que ``TALOS_DPAPI_REJECT_V1`` valga ``0``/``false``/``no``/``off``
    (migración consciente: «estas carpetas son mías»). Sin la variable, vacía o con otro valor, rechaza."""
    return os.environ.get(ENV_REJECT_V1, "").strip().lower() not in ("0", "false", "no", "off")


def _avisar_v1_rechazado() -> None:
    """Un solo aviso por proceso (sin contenido ni rutas) de que se rechazó un ``TSC1D`` y cómo migrarlo."""
    global _V1_AVISADO
    with _DPAPI_MU:
        if _V1_AVISADO:
            return
        _V1_AVISADO = True
    _log().warning("se rechazó un archivo DPAPI de antes del atado (TSC1D): no dice de qué cuenta es. Si las carpetas "
                   "son tuyas, migra con `talos migrate-dpapi <storage_dir>` (o %s=0 una vez); si no, se vuelve a "
                   "iniciar sesión y el siguiente guardado lo ata", ENV_REJECT_V1)


def migrate_file_v1(path: "str | Path", *, purpose: str = _PROPOSITO, context: str, key: Any = None) -> str:
    """Ata un ``TSC1D`` de ``path`` a ``context`` (el que lo reescribe es quien tiene el candado). Devuelve
    ``"atado"``, ``"sin TSC1D"`` (no hay archivo, ya es ``TSC2D``, AES o no es DPAPI) o ``"error: <causa>"``."""
    from . import seal as S
    if not S.has_dpapi():
        return "sin TSC1D"
    p = Path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return "sin TSC1D"
    except OSError as exc:
        return f"error: {type(exc).__name__}"
    if not raw.startswith(_MAGIC_DPAPI_V1):
        return "sin TSC1D"
    try:
        claro = _unseal(raw, purpose=purpose, context=context, key=key, aceptar_v1=True)
    except SessionFileError as exc:
        return f"error: {exc}"
    return "atado" if rebind_v1(p, raw, claro, purpose=purpose, context=context) else "error: no se pudo reescribir"


_SIEMBRA = re.compile(r".*\.tmp-[0-9]+(?:\.[0-9a-f]{16})?")   # la carpeta de paso con que run_concurrent siembra un
                                                                # worker (desde r12, con el proceso_id)


def _es_enlace(p: Path) -> bool:
    """¿``p`` es un enlace simbólico o, en Windows, una unión (junction)? Sin seguirlo; ``False`` si no existe."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    return getattr(st, "st_reparse_tag", 0) in (getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
                                                getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003))


def migrate_v1(storage_dir: "str | Path", identities: "Iterable[str] | None" = None, *, hide_identity: bool = False,
               seal_key: Any = None) -> dict:
    """Migración explícita de una vez: re-ata a su carpeta el ``TSC1D`` de ``.talos_session`` de cada perfil. Quien la
    llama afirma que esas carpetas son suyas (un ``TSC1D`` copiado de otra cuenta quedaría atado a esta). Con el
    candado del perfil (``acquire(0)``): uno en uso no se toca. ``identities=None`` recorre las carpetas de
    ``storage_dir`` que tienen sesión (la clave del informe es entonces el nombre de la carpeta). Informe
    ``{identidad: "atado" | "sin TSC1D" | "en uso" | "error: <causa sin contenido>"}``. Fuera de Windows no hay DPAPI:
    todo sale «sin TSC1D». El almacén de una cuenta se migra con ``SessionHost.migrate_dpapi_v1()``."""
    from .profilelock import ProfileInUseError, ProfileLock
    from .seal import coerce_key
    from .session import _carpeta
    base = Path(storage_dir)
    k = coerce_key(seal_key, "seal_key")
    if identities is None:
        try:
            # Sin las carpetas con punto delante (las de paso de import_profile, .<carpeta>.imp-/.viejo-) ni las de
            # paso de run_concurrent (<carpeta>.tmp-<proceso_id>, que se publica con otro nombre): atarlas a su propio
            # nombre las dejaría ilegibles en su sitio.
            carpetas = [(d.name, d) for d in sorted(base.iterdir())
                        if not d.name.startswith(".") and not _SIEMBRA.fullmatch(d.name) and d.is_dir()
                        and session_path(d).is_file()]
        except OSError:
            carpetas = []
    else:
        carpetas = []
        for i in identities:
            try:
                carpetas.append((str(i), _carpeta(base, str(i), hide_identity, seal_key)))
            except ValueError:      # Windows confunde el nombre con la carpeta de OTRA identidad (Cuenta/cuenta)
                carpetas.append((str(i), None))
    informe: dict = {}
    for nombre, d in carpetas:
        if d is None:
            informe[nombre] = "error: la carpeta es de otra identidad (el sistema de archivos confunde el nombre)"
            continue
        if not d.is_dir():
            informe[nombre] = "sin TSC1D"
            continue
        # Atar es decir «esta sesión es de la carpeta d.name». Si la carpeta o el archivo son un enlace, lo que se lee
        # es de otra carpeta: su sesión pasaría a esta identidad (y la dueña la perdería).
        if _es_enlace(d) or _es_enlace(session_path(d)):
            informe[nombre] = "error: enlace (lo que se lee es de otra carpeta); no se ata"
            continue
        try:
            lock = ProfileLock(d, nombre).acquire(0)
        except ProfileInUseError:
            informe[nombre] = "en uso"
            continue
        except OSError as exc:
            informe[nombre] = f"error: {type(exc).__name__}"
            continue
        try:
            informe[nombre] = migrate_file_v1(session_path(d), context=d.name, key=k)
        finally:
            lock.release()
    return informe


def rebind_v1(path: "str | Path", raw: bytes, payload: bytes, *, purpose: str = _PROPOSITO, context: str = "",
              tmp_prefix: Optional[str] = None, tmp_suffix: str = _TMP_SUFFIX) -> bool:
    """Un ``TSC1D`` (DPAPI de antes del atado) que se acaba de leer de ``path`` y abrir como ``payload`` se reescribe
    atado (``TSC2D``, :func:`_entropia`) en esa misma lectura, no en el siguiente guardado: la ventana en que la copia
    vieja de otra identidad abre se cierra en la primera apertura tras actualizar. Solo lo llama quien tiene el candado
    del archivo (el del perfil, el del almacén de la cuenta, el de la caché). Temporal en la misma carpeta + fsync +
    :func:`talos._atomico.reemplazar`; si el archivo ya no es ``raw`` (escribió otro, y lo suyo es más nuevo) no se
    toca. Un fallo no tumba la lectura: se avisa y el siguiente guardado lo ata. ``True`` si quedó reescrito."""
    from . import seal as S
    if not raw.startswith(_MAGIC_DPAPI_V1) or not S.has_dpapi():
        return False
    p = Path(path)
    tmp = None
    try:
        blob = _MAGIC_DPAPI + _dpapi(payload, protect=True, entropy=_entropia(purpose, context))
        fd, tmp = tempfile.mkstemp(prefix=p.name + "." if tmp_prefix is None else tmp_prefix, suffix=tmp_suffix,
                                   dir=str(p.parent))
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        if p.read_bytes() != raw:
            return False
        reemplazar(tmp, p)
        tmp = None
    except (SessionFileError, OSError) as exc:
        log_kv(_log(), logging.WARNING, "dpapi_v1_not_rebound", purpose=purpose,
               reason=str(exc) if isinstance(exc, SessionFileError) else type(exc).__name__)
        return False
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    log_kv(_log(), logging.INFO, "dpapi_v1_rebound", purpose=purpose)
    return True


def reseal_blob(raw: bytes, *, source: str, target: str, key: Any = None) -> Optional[bytes]:
    """``raw`` (un ``.talos_session`` atado a la carpeta ``source``) re-sellado para la carpeta ``target``: lo usa
    :func:`talos.session.import_profile` con un perfil no sellado importado con otro nombre. DPAPI (``TSC2D`` o
    ``TSC1D``): se abre como ``source`` y se sella como ``target``; solo en Windows, con el mismo usuario y equipo. AES:
    con la clave (``key``; si no, ``TALOS_SEAL_KEY``/``TALOS_SEAL_KEY_FILE``), y sale sellado con la misma. ``None`` si
    no hay nada que re-sellar (en claro: no va atado). :class:`SessionFileError` si no se abre (otro usuario o equipo,
    sin clave, otra clave, alterado), con la causa y sin contenido."""
    from . import seal as S
    if S.is_sealed(raw):
        k = S.resolve_key(key)
        return S.seal_aes(S.open_aes(raw, k, purpose=_PROPOSITO, context=source), k, purpose=_PROPOSITO,
                          context=target)
    if raw.startswith((_MAGIC_DPAPI, _MAGIC_DPAPI_V1)):
        if not S.has_dpapi():
            raise SessionFileError("archivo cifrado con DPAPI: solo se abre en Windows, mismo usuario y equipo")
        return _MAGIC_DPAPI + _dpapi(_unseal(raw, context=source), protect=True, entropy=_entropia(_PROPOSITO, target))
    return None


# ---- claves y validación -------------------------------------------------------------------------------------
def cookie_key(c: dict) -> tuple:
    """Identidad de una cookie para el navegador: (nombre, dominio, ruta, partición)."""
    return (c.get("name"), c.get("domain"), c.get("path") or "/", c.get("partitionKey"))


def value_digest(value: Any) -> str:
    """Huella del valor (para saber si se renovó SIN guardar en memoria otra copia del secreto)."""
    return hashlib.sha256(str(value).encode("utf-8", "surrogatepass")).hexdigest()


def is_session_cookie(c: dict) -> bool:
    try:
        return float(c.get("expires", -1)) < 0
    except (TypeError, ValueError):
        return False


def _restorable(c: Any, now: float) -> Optional[str]:
    """``None`` si la cookie se puede reponer; si no, la causa (``invalid``/``expired``)."""
    if not isinstance(c, dict):
        return "invalid"
    name, domain, path = c.get("name"), c.get("domain"), c.get("path") or "/"
    if not isinstance(name, str) or not name or not isinstance(c.get("value"), str):
        return "invalid"
    if not isinstance(domain, str) or not domain or not isinstance(path, str) or not path.startswith("/"):
        return "invalid"
    try:
        exp = float(c.get("expires", -1))
    except (TypeError, ValueError):
        return "invalid"
    if exp >= 0 and exp <= now:
        return "expired"
    if c.get("sameSite") not in (None, "Strict", "Lax", "None"):
        return "invalid"
    secure = bool(c.get("secure"))
    if c.get("sameSite") == "None" and not secure:
        return "invalid"                       # Chromium rechaza SameSite=None sin Secure
    if name.startswith("__Secure-") and not secure:
        return "invalid"
    if name.startswith("__Host-") and (not secure or path != "/" or domain.startswith(".")):
        return "invalid"
    return None


def _clean(c: dict) -> dict:
    out = {k: c[k] for k in _FIELDS if k in c and c[k] is not None}
    out.setdefault("path", "/")
    return out


# ---- archivo -----------------------------------------------------------------------------------------------------
def session_path(profile_dir: "str | Path") -> Path:
    return Path(profile_dir) / SESSION_FILE


def cleanup_stale_tmp(profile_dir: "str | Path") -> int:
    """Borra temporales huérfanos de una escritura cortada a mitad. Solo debe llamarla el DUEÑO del candado."""
    n = 0
    try:
        for p in Path(profile_dir).glob(_TMP_PREFIX + "*" + _TMP_SUFFIX):
            try:
                p.unlink()
                n += 1
            except OSError:
                pass
    except OSError:
        pass
    return n


def read_records(profile_dir: "str | Path", *, key: Any = None, rebind: bool = False) -> list[dict]:
    """Lee la foto: lista de ``{"cookie": {...}, "seen_at": float}``. ``[]`` si no hay archivo. Lanza
    :class:`SessionFileError` (sin contenido en el mensaje) si existe pero no es legible/válido. Sellada con AES, va
    atada a la carpeta del perfil (su nombre: la identidad): la de otra identidad no se abre. ``rebind=True`` (solo
    con el candado del perfil tomado, como :meth:`SessionCookieKeeper.restore`): un ``TSC1D`` válido queda atado a
    esta carpeta en esta lectura (:func:`rebind_v1`)."""
    p = session_path(profile_dir)
    try:
        with open(p, "rb") as f:
            # Dueño comprobado sobre el MISMO descriptor que se lee (sin carrera entre stat y lectura).
            if os.name != "nt" and hasattr(os, "getuid") and os.fstat(f.fileno()).st_uid != os.getuid():
                raise SessionFileError("el archivo de sesión es de otro usuario")
            raw = f.read()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise SessionFileError(f"no se pudo leer ({type(exc).__name__})") from None
    try:
        claro = _unseal(raw, context=Path(profile_dir).name, key=key)
        doc = json.loads(claro.decode("utf-8"))
    except SessionFileError:
        raise
    except Exception as exc:  # noqa: BLE001 — sin el contenido en el mensaje (es material de sesión)
        raise SessionFileError(f"contenido ilegible ({type(exc).__name__})") from None
    if not isinstance(doc, dict) or doc.get("version") != _VERSION or not isinstance(doc.get("cookies"), list):
        raise SessionFileError("versión o estructura no reconocida")
    if rebind:
        rebind_v1(p, raw, claro, context=Path(profile_dir).name)
    out = []
    for r in doc["cookies"]:
        if isinstance(r, dict) and isinstance(r.get("cookie"), dict):
            try:
                seen = float(r.get("seen_at"))
            except (TypeError, ValueError):
                continue
            out.append({"cookie": r["cookie"], "seen_at": seen})
    return out


def write_records(profile_dir: "str | Path", records: Iterable[dict], *, now: Optional[float] = None,
                  key: Any = None) -> int:
    """Escribe la foto de forma ATÓMICA (temporal + fsync + ``os.replace``). Devuelve cuántas cookies guardó."""
    recs = [{"cookie": _clean(r["cookie"]), "seen_at": float(r["seen_at"])} for r in records]
    doc = {"version": _VERSION, "saved_at": _now() if now is None else now, "cookies": recs}
    blob = _seal(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                 context=Path(profile_dir).name, key=key, guard=session_path(profile_dir))
    d = Path(profile_dir)
    fd, tmp = tempfile.mkstemp(prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX, dir=str(d))   # 0600 en POSIX
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, session_path(d))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return len(recs)


def reseal_clone_dpapi(clone_dir: "str | Path", *, source: str, target: str) -> bool:
    """El clon de un worker de ``run_concurrent`` (``<base>#w<n>``, :mod:`talos.concurrent`) copia el
    ``.talos_session`` del base, que con DPAPI va atado a la carpeta del base (:func:`_entropia`). Aquí se abre como
    ``source`` y se reescribe atado a ``target`` dentro de ``clone_dir`` (el temporal del clon, antes de publicarlo):
    el worker sigue reponiendo la sesión de su base, como antes del atado. Un blob AES o en claro no se toca (con el
    AES el worker no lo abre, igual que hasta ahora), ni uno que no se abre. ``True`` si quedó re-sellado."""
    from . import seal as S
    if not S.has_dpapi():
        return False
    p = session_path(clone_dir)
    try:
        raw = p.read_bytes()
    except OSError:
        return False
    if not raw.startswith((_MAGIC_DPAPI, _MAGIC_DPAPI_V1)):
        return False
    try:
        from .webstorage import write_atomic
        write_atomic(p, _seal(_unseal(raw, context=source), context=target))
    except (SessionFileError, OSError) as exc:
        log_kv(_log(), logging.WARNING, "session_clone_not_resealed", identity=target,
               reason=str(exc) if isinstance(exc, SessionFileError) else type(exc).__name__)
        return False
    return True


# ---- estado por contexto: reponer y guardar -------------------------------------------------------------------
class SessionCookieKeeper:
    """Estado de las cookies de sesión de UN contexto abierto (vive mientras el contexto está abierto y el candado
    del perfil tomado). Recuerda ``seen_at`` por cookie para el tope de antigüedad."""

    def __init__(self, profile_dir: "str | Path", identity: str, *, max_age_s: Optional[float],
                 seal_key: Any = None):
        from .seal import coerce_key
        self.profile_dir = Path(profile_dir)
        self.identity = identity
        self.max_age_s = max_age_s
        self._key = coerce_key(seal_key, "Config.seal_key")   # None = TALOS_SEAL_KEY / TALOS_SEAL_KEY_FILE
        self._seen: dict[tuple, tuple[str, float]] = {}    # clave → (huella del valor, seen_at)
        self.exclude: frozenset = frozenset()     # (name, domain, path) de Config.site_cookies: nunca se guardan

    def restore(self, ctx) -> dict:
        """Repone en ``ctx`` (ANTES de la primera navegación) las cookies de sesión guardadas. Devuelve conteos.
        Nunca lanza: una foto ilegible se ignora con un aviso (sin contenido) y se re-inicia sesión."""
        counts = {"restored": 0, "expired": 0, "too_old": 0, "invalid": 0, "present": 0, "failed": 0}
        cleanup_stale_tmp(self.profile_dir)
        try:
            records = read_records(self.profile_dir, key=self._key, rebind=True)   # con el candado del perfil
        except SessionFileError as exc:
            log_kv(_log(), logging.WARNING, "session_restore_unreadable", identity=self.identity, reason=str(exc))
            return counts
        if not records:
            return counts
        now = _now()
        try:
            live = {cookie_key(c) for c in ctx.cookies()}
        except Exception:  # noqa: BLE001
            live = set()
        to_add: list[tuple[dict, float]] = []
        for r in records:
            c, seen = r["cookie"], r["seen_at"]
            why = _restorable(c, now)
            if why is None and seen > now + 300:
                why = "invalid"                      # seen_at en el futuro: reloj o archivo inconsistente
            if why is None and self.max_age_s is not None and now - seen > float(self.max_age_s):
                why = "too_old"
            if why is None and cookie_key(c) in live:
                why = "present"                      # lo vivo es más nuevo que la foto: no se pisa
            if why is not None:
                counts[why] += 1
                continue
            to_add.append((_clean(c), seen))
        if to_add:
            try:
                ctx.add_cookies([c for c, _ in to_add])
                added = to_add
            except Exception:  # noqa: BLE001 — el lote es TODO-O-NADA: reintentar una a una
                added = []
                for c, seen in to_add:
                    try:
                        ctx.add_cookies([c])
                        added.append((c, seen))
                    except Exception:  # noqa: BLE001 — sin el mensaje: puede citar la cookie
                        counts["failed"] += 1
            for c, seen in added:
                self._seen[cookie_key(c)] = (value_digest(c.get("value")), seen)
            counts["restored"] = len(added)
        log_kv(_log(), logging.INFO, "session_restored", identity=self.identity, **counts)
        return counts

    def save(self, ctx) -> int:
        """Guarda las cookies de sesión actuales de ``ctx``. Lanza si el navegador no responde (la foto anterior
        queda intacta: nunca se escribe una foto vacía por un navegador muerto)."""
        cookies = ctx.cookies()
        now = _now()
        records = []
        seen_new: dict[tuple, tuple[str, float]] = {}
        for c in cookies:
            if (not isinstance(c, dict) or not is_session_cookie(c) or is_site_cookie(c, self.exclude)
                    or es_marca(c)):                 # la marca de cuenta (talos._marca_cuenta) no se guarda
                continue
            k = cookie_key(c)
            dig = value_digest(c.get("value"))
            prev = self._seen.get(k)
            seen = prev[1] if prev is not None and prev[0] == dig else now   # valor renovado → rejuvenece
            seen_new[k] = (dig, seen)
            records.append({"cookie": c, "seen_at": seen})
        if not records and not session_path(self.profile_dir).exists():
            self._seen = seen_new
            return 0                                  # nada que guardar ni foto previa que vaciar
        cleanup_stale_tmp(self.profile_dir)
        n = write_records(self.profile_dir, records, now=now, key=self._key)
        self._seen = seen_new
        log_kv(_log(), logging.INFO, "session_saved", identity=self.identity, cookies=n)
        return n
