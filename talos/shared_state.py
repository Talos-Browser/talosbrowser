"""Estado de una identidad en ``Config(browser_model="shared")``: su ``storage_state`` SELLADO en el perfil.

Con ``shared`` varias identidades comparten un Chromium y cada una abre un contexto NUEVO (``new_context``). Lo que
un perfil persistente guarda en su carpeta, aquí vive en memoria mientras el contexto está abierto; al cerrarlo (y con
:meth:`talos.browser.TalosBrowser.save_session`) se vuelca el ``storage_state`` de Playwright (cookies, localStorage
por origen e IndexedDB) a ``<perfil>/.talos_state`` y al abrir se repone con ``new_context(storage_state=...)``.

Decisiones (y por qué):

* **Sellado** como las cookies de sesión (:mod:`talos.session_cookies`), porque es material de suplantación (todas las
  cookies duraderas de la cuenta): **DPAPI** en Windows (alcance usuario, con su propia entropía atada a la carpeta
  del perfil: un blob de otro uso de Talos o de otra identidad no se abre como este); en los demás SO, **AES-256-GCM** (:mod:`talos.seal`, ``Config.seal_key``,
  ``TALOS_SEAL_KEY`` o ``TALOS_SEAL_KEY_FILE``) atado al propósito ``shared-state`` y a la carpeta del perfil (el
  archivo de otra identidad no se abre aquí); sin clave, en claro con permiso 0600 y un aviso, y un archivo ya
  sellado no se reescribe en claro.
* **Falla cerrado sin destruir.** Si el archivo existe pero no se abre (otra clave, otra identidad, alterado, sin
  clave), el contexto abre EN FRÍO y al cerrar NO se escribe encima: el estado queda intacto para cuando vuelva la
  clave (se avisa en el log, sin contenido). Un archivo plantado por otro usuario no pasa el MAC ni se usa.
* **Paridad con el perfil persistente:** Chromium no guarda en disco las cookies de SESIÓN al cerrar y
  ``storage_state`` sí las exporta; aquí se descartan (las repone ``Config.persist_session_cookies``, como en el perfil).
  Al reponer se descartan las vencidas y las que Chromium rechazaría (prefijos ``__Host-``/``__Secure-``): un lote de
  cookies es todo o nada y una inválida tumbaría el contexto.
* **Escritura atómica** (temporal 0600 en la misma carpeta, ``fsync``, ``os.replace``) y **un solo escritor**: solo
  se lee y escribe con el candado del perfil tomado (:mod:`talos.profilelock`). Un estado que no se pudo leer del
  navegador (contexto ya muerto) no se escribe: queda el anterior, nunca uno vacío.

Lo que NO conserva frente a un perfil persistente está en docs/GUIA.md («Modelos de navegador»).
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .metrics import get_logger, log_kv
from .session_cookies import SessionFileError, _dpapi, _restorable
from .sitecookies import is_site_cookie
from ._marca_cuenta import es_marca

STATE_FILE = ".talos_state"
_TMP_PREFIX = STATE_FILE + "."
_TMP_SUFFIX = ".tmp"
_MAGIC_DPAPI = b"TSS1D"          # Windows: blob DPAPI (alcance usuario)
_MAGIC_PLAIN = b"TSS1P"          # sin DPAPI ni clave: JSON en claro con permiso 0600
_VERSION = 1
_ENTROPY = b"TalosBrowser/shared-state/v1"
_PROPOSITO = "shared-state"


def _entropia(context: str) -> bytes:
    """Entropía DPAPI atada a la carpeta del perfil: el estado de otra identidad no se abre aquí (como el AAD de AES)."""
    return _ENTROPY + b"\0" + str(context).encode("utf-8", "surrogatepass")


def _log():
    return get_logger("talos.session")


def state_path(profile_dir: "str | Path") -> Path:
    return Path(profile_dir) / STATE_FILE


def _seal(payload: bytes, *, context: str, key: Any, guard: Path) -> bytes:
    from . import seal as S
    if S.has_dpapi():
        return _MAGIC_DPAPI + _dpapi(payload, protect=True, entropy=_entropia(context))
    k = S.resolve_key(key)
    if k is not None:
        return S.seal_aes(payload, k, purpose=_PROPOSITO, context=context)
    S.refuse_downgrade(guard, STATE_FILE)
    S.warn_plaintext(STATE_FILE)
    return _MAGIC_PLAIN + payload


def _unseal(raw: bytes, *, context: str, key: Any) -> bytes:
    from . import seal as S
    if S.is_sealed(raw):
        return S.open_aes(raw, S.resolve_key(key), purpose=_PROPOSITO, context=context)
    if S.has_dpapi():
        if not raw.startswith(_MAGIC_DPAPI):
            raise SessionFileError("formato no admitido en Windows (se exige DPAPI)")
        return _dpapi(raw[len(_MAGIC_DPAPI):], protect=False, entropy=_entropia(context))
    if raw.startswith(_MAGIC_DPAPI):
        raise SessionFileError("archivo cifrado con DPAPI: solo se abre en Windows, mismo usuario y equipo")
    if not raw.startswith(_MAGIC_PLAIN):
        raise SessionFileError("formato desconocido")
    return raw[len(_MAGIC_PLAIN):]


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


def read_state(profile_dir: "str | Path", *, key: Any = None, context: Optional[str] = None) -> Optional[dict]:
    """El ``storage_state`` guardado (``{"cookies": [...], "origins": [...]}``) o ``None`` si no hay archivo. Lanza
    :class:`~talos.session_cookies.SessionFileError` (sin contenido en el mensaje) si existe y no se abre o no es
    válido. ``context`` (la identidad a la que está atado; por defecto, el nombre de la carpeta) solo lo cambia el
    resellado del clon de un worker (:func:`reseal_clone`)."""
    p = state_path(profile_dir)
    try:
        with open(p, "rb") as f:
            # Dueño comprobado sobre el MISMO descriptor que se lee (sin carrera entre stat y lectura).
            if os.name != "nt" and hasattr(os, "getuid") and os.fstat(f.fileno()).st_uid != os.getuid():
                raise SessionFileError("el estado de la identidad es de otro usuario")
            raw = f.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SessionFileError(f"no se pudo leer ({type(exc).__name__})") from None
    try:
        doc = json.loads(_unseal(raw, context=context or Path(profile_dir).name, key=key).decode("utf-8"))
    except SessionFileError:
        raise
    except Exception as exc:  # noqa: BLE001 — sin el contenido en el mensaje (es material de sesión)
        raise SessionFileError(f"contenido ilegible ({type(exc).__name__})") from None
    st = doc.get("state") if isinstance(doc, dict) and doc.get("version") == _VERSION else None
    if not isinstance(st, dict) or not isinstance(st.get("cookies", []), list) \
            or not isinstance(st.get("origins", []), list):
        raise SessionFileError("versión o estructura no reconocida")
    return st


def write_state(profile_dir: "str | Path", state: dict, *, key: Any = None, context: Optional[str] = None) -> None:
    """Escribe el estado de forma ATÓMICA (temporal 0600 + fsync + ``os.replace``), atado a ``context`` (por
    defecto, el nombre de la carpeta)."""
    d = Path(profile_dir)
    doc = {"version": _VERSION, "saved_at": time.time(), "state": state}
    blob = _seal(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                 context=context or d.name, key=key, guard=state_path(d))
    fd, tmp = tempfile.mkstemp(prefix=_TMP_PREFIX, suffix=_TMP_SUFFIX, dir=str(d))   # 0600 en POSIX
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, state_path(d))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def reseal_blob(raw: bytes, *, source: str, target: str, key: Any = None, guard: "str | Path") -> Optional[bytes]:
    """``raw`` (un ``.talos_state`` atado a la carpeta ``source``) re-sellado para la carpeta ``target``: lo usa
    :func:`talos.session.import_profile` con un perfil importado con otro nombre. Se abre como ``source`` (DPAPI: mismo
    usuario y equipo; AES: con la clave) y se sella como ``target`` con lo que haya en este SO. ``None`` si no hay nada
    que re-sellar (en claro: no va atado). :class:`~talos.session_cookies.SessionFileError` si no se abre, con la causa
    y sin contenido. ``guard`` es el archivo de destino (no se baja de sellado a claro encima de uno sellado)."""
    if raw.startswith(_MAGIC_PLAIN):
        return None
    try:
        payload = _unseal(raw, context=source, key=key)
        doc = json.loads(payload.decode("utf-8"))
    except SessionFileError:
        raise
    except Exception as exc:  # noqa: BLE001 — sin el contenido en el mensaje (es material de sesión)
        raise SessionFileError(f"contenido ilegible ({type(exc).__name__})") from None
    if not isinstance(doc, dict) or doc.get("version") != _VERSION:
        raise SessionFileError("versión o estructura no reconocida")
    return _seal(payload, context=target, key=key, guard=Path(guard))


def reseal_clone(clone_dir: "str | Path", *, source: str, target: str, key: Any = None) -> bool:
    """El clon de un worker de ``ParallelBatch`` (``<base>#w<n>``, :mod:`talos.concurrent`) copia el ``.talos_state``
    del base, atado a la carpeta del base: en la del clon no se abriría y quedaría bloqueado (en frío y sin guardarse
    nunca). Aquí se abre como ``source`` y se reescribe atado a ``target`` dentro de ``clone_dir`` (el temporal del
    clon, antes de publicarlo). Si no se abre, se borra la copia: el clon arranca en frío y guarda el suyo. Devuelve
    ``True`` si quedó un estado resellado."""
    p = state_path(clone_dir)
    if not p.exists():
        return False
    try:
        st = read_state(clone_dir, key=key, context=source)
        if st is not None:
            write_state(clone_dir, st, key=key, context=target)
            return True
    except SessionFileError as exc:
        log_kv(_log(), logging.WARNING, "shared_state_clone_cold", identity=target, reason=str(exc))
    try:
        p.unlink()
    except OSError:
        pass
    return False


def _cookies_reponibles(cookies: list, now: float) -> "tuple[list, int]":
    """Las cookies que Chromium acepta (``add_cookies``/``storage_state`` es todo o nada): sin vencidas ni las que
    incumplen su prefijo. Devuelve ``(cookies, descartadas)``."""
    out, fuera = [], 0
    for c in cookies:
        if isinstance(c, dict) and _restorable(c, now) is None:
            out.append(c)
        else:
            fuera += 1
    return out, fuera


class SharedStateKeeper:
    """El estado de UNA identidad mientras su contexto compartido está abierto (y el candado del perfil tomado)."""

    def __init__(self, profile_dir: "str | Path", identity: str, *, seal_key: Any = None,
                 keep_session_cookies: bool = False):
        from .seal import coerce_key
        self.profile_dir = Path(profile_dir)
        self.identity = identity
        self._key = coerce_key(seal_key, "Config.seal_key")   # None = TALOS_SEAL_KEY / TALOS_SEAL_KEY_FILE
        self.keep_session_cookies = keep_session_cookies
        self.exclude: frozenset = frozenset()     # (name, domain, path) de Config.site_cookies: nunca se guardan
        self.blocked = False          # True: el archivo existe y no se abrió → no se escribe encima

    def load(self) -> Optional[dict]:
        """El ``storage_state`` para ``new_context`` o ``None`` (sin estado o ilegible: contexto en frío). Nunca lanza."""
        cleanup_stale_tmp(self.profile_dir)
        try:
            st = read_state(self.profile_dir, key=self._key)
        except SessionFileError as exc:
            self.blocked = True
            log_kv(_log(), logging.WARNING, "shared_state_unreadable", identity=self.identity, reason=str(exc))
            return None
        if st is None:
            return None
        cookies, fuera = _cookies_reponibles(st.get("cookies") or [], time.time())
        origins = [o for o in (st.get("origins") or []) if isinstance(o, dict) and isinstance(o.get("origin"), str)]
        log_kv(_log(), logging.INFO, "shared_state_loaded", identity=self.identity, cookies=len(cookies),
               dropped=fuera, origins=len(origins))
        return {"cookies": cookies, "origins": origins}

    def save(self, ctx) -> int:
        """Vuelca el estado de ``ctx``. Lanza si el contexto no responde (el archivo anterior queda intacto). Devuelve
        cuántas cookies guardó; ``-1`` si no se escribió porque el archivo anterior no se pudo abrir."""
        if self.blocked:
            log_kv(_log(), logging.WARNING, "shared_state_not_saved", identity=self.identity,
                   reason="el estado guardado no se pudo abrir: no se escribe encima")
            return -1
        try:
            st = ctx.storage_state(indexed_db=True)
        except TypeError:                              # Playwright < 1.51: sin IndexedDB
            st = ctx.storage_state()
        cookies = [c for c in (st.get("cookies") or []) if isinstance(c, dict) and not is_site_cookie(c, self.exclude)
                   and not es_marca(c)]                # la marca de cuenta (talos._marca_cuenta) no se guarda
        if not self.keep_session_cookies:              # paridad con el perfil: las de sesión no sobreviven al cierre
            cookies = [c for c in cookies if c.get("expires", -1) not in (-1, None)]
        cleanup_stale_tmp(self.profile_dir)
        write_state(self.profile_dir, {"cookies": cookies, "origins": st.get("origins") or []}, key=self._key)
        log_kv(_log(), logging.INFO, "shared_state_saved", identity=self.identity, cookies=len(cookies),
               origins=len(st.get("origins") or []))
        return len(cookies)
