"""Estado APRENDIDO de una receta, guardado por identidad y FUERA del archivo de la receta (``Config.learned_state``).

El runner nunca escribe la receta: lo que aprende (selector cacheado, firma, huella estructural, ``frame`` hallado,
paginación, transporte, JSON embebido, ``revision``) viaja en ``RunResult.updated_recipe`` y solo persiste si quien llama
hace ``.save()``. La CLI, el MCP y ``Talos.do`` no lo hacen, así que la huella se aprendía y se perdía en cada corrida.

Aquí vive en ``<perfil de la identidad>/.talos_learned/<structural_hash>.json`` (con ``learned_state="shared"``, en
``<storage_dir>/.talos_learned/``). Ventajas: sirve con recetas montadas ``:ro`` en Docker, lo de una cuenta (el texto
«Juan Pérez ▾» de una huella) no llega a otra ni a una receta publicada, y dos contenedores con volúmenes distintos no se
pisan. Al empezar, el runner superpone lo guardado sobre la receta si el ``structural_hash`` coincide (si no, lo
ignora); al terminar CON ÉXITO guarda solo si cambió algo. Junto a lo aprendido se guarda lo que traía el ARCHIVO en ese
momento: si el autor cambió después a mano un paso o un campo (un selector corregido; el hash no lo ve), en ese paso o
campo gana el archivo y lo aprendido sobre el valor viejo se descarta. Una corrida fallida no guarda: pudo cachear un selector
equivocado, y una abstención no se convierte en aprendizaje (RN-02).

Escritura atómica (temporal 0600 + ``fsync`` + ``os.replace``). Si falla (disco de solo lectura), un aviso por proceso y
la corrida sigue igual. Sellado: con ``Config.seal_profile`` o ``Config.seal_key`` el archivo va sellado como el resto
del perfil (DPAPI en Windows; AES-256-GCM con la clave de sellado en el resto, atado al uso y al hash, NO a la carpeta,
para que viaje con ``export_profile``/``import_profile``); sin esas opciones va en claro con permiso 0600, igual que la
receta. Un archivo que no se abre (otra clave, alterado) se ignora y no se pisa.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

from ._rutas import resolver
from .metrics import get_logger, log_kv

DIR_NAME = ".talos_learned"
MODES = ("identity", "shared")
_VERSION = 1
_PROPOSITO = "learned-state"
_MAGIC_DPAPI = b"TLS1D"
_ENTROPY = b"TalosBrowser/learned-state/v1"
_STEP_KEYS = ("selector", "signature", "selector_origin", "fingerprint", "frame_origin", "frame_healed", "frame_fp")
_WORKER_RE = re.compile(r"#w\d+$")      # sufijo del clon de un worker de ParallelBatch/AsyncTalos
_AVISADOS: set = set()
_REPLACE_WAIT_S = 2.0          # Windows: os.replace falla mientras otro proceso reemplaza el mismo destino (Recipe.save)
_MU = threading.Lock()


def _log():
    return get_logger("talos.learned")


def _avisar_una_vez(clave: str, evento: str, **kv: Any) -> None:
    with _MU:
        if clave in _AVISADOS:
            return
        _AVISADOS.add(clave)
    log_kv(_log(), logging.WARNING, evento, **kv)


def store_dir(config: Any, identity: str) -> Optional[Path]:
    """Carpeta del almacén para esa identidad (sin crearla) o ``None`` si ``Config.learned_state`` está apagado.
    El clon de un worker (``<base>#w<n>``, :mod:`talos.concurrent`) usa el de su base: es la misma cuenta, y así lo
    que aprende un worker lo ven la base y los demás en vez de quedar repartido entre clones."""
    modo = getattr(config, "learned_state", None)
    if modo not in MODES:
        return None
    identity = _WORKER_RE.sub("", identity) if isinstance(identity, str) else identity
    if modo == "shared":
        return resolver(config.storage_dir) / DIR_NAME
    if getattr(config, "cdp_url", None):     # navegador ajeno: el perfil no es de Talos y no se crea carpeta de identidad
        return None                          # (como resource_cache); "shared" sí guarda
    from .browser import profile_path_for
    return profile_path_for(config, identity) / DIR_NAME


# ---- extracción y superposición ------------------------------------------------------------------------------------
def _step_state(s: Any) -> dict:
    d = {k: getattr(s, k) for k in _STEP_KEYS if getattr(s, k, None) is not None}
    if s.frame_origin == "discovered" and s.frame is not None:
        d["frame"] = s.frame
    return d


def _field_state(f: Any) -> dict:
    d: dict = {}
    if f.selector:
        d["selector"] = f.selector
    if f.fingerprint:
        d["fingerprint"] = f.fingerprint
    if f.frame_healed:
        d["frame_healed"] = f.frame_healed
    if f.frame_fp:
        d["frame_fp"] = f.frame_fp
    if f.item_fields:
        d["items"] = [_field_state(x) for x in f.item_fields]
    return d


def extract(recipe: Any) -> dict:
    """Lo aprendido de ``recipe`` (JSON puro), por posición de paso/campo. No incluye nada estructural."""
    return {
        "steps": [_step_state(s) for s in recipe.steps],
        "login_steps": [_step_state(s) for s in recipe.login_steps],
        "fields": [_field_state(f) for f in recipe.fields],
        "pagination": recipe.pagination,
        "transport": recipe.transport.to_dict() if recipe.transport else None,
        "embedded": recipe.embedded,
        "revision": int(recipe.revision),
    }


def _poner_paso(s: Any, d: dict) -> None:
    for k in _STEP_KEYS:
        if k in d:
            setattr(s, k, d[k])
    if "frame" in d:
        s.frame = d["frame"]


def _poner_campo(f: Any, d: dict) -> None:
    if d.get("selector"):
        f.selector = d["selector"]
    if d.get("fingerprint"):
        f.fingerprint = d["fingerprint"]
    if d.get("frame_healed"):
        f.frame_healed = d["frame_healed"]
    if d.get("frame_fp"):
        f.frame_fp = d["frame_fp"]
    items = d.get("items") or []
    if len(items) == len(f.item_fields):
        for sub, ds in zip(f.item_fields, items):
            _poner_campo(sub, ds)


def _forma_ok(recipe: Any, st: dict) -> bool:
    return (isinstance(st.get("steps"), list) and len(st["steps"]) == len(recipe.steps)
            and isinstance(st.get("login_steps"), list) and len(st["login_steps"]) == len(recipe.login_steps)
            and isinstance(st.get("fields"), list) and len(st["fields"]) == len(recipe.fields)
            and all(isinstance(x, dict) for x in st["steps"] + st["login_steps"] + st["fields"]))


def file_changes(now: dict, then: Any) -> dict:
    """Qué cambió el autor en el archivo desde que se guardó lo aprendido: ``now`` y ``then`` son :func:`extract` del
    archivo hoy y entonces. Devuelve los índices de pasos, pasos de login y campos que difieren, y ``True`` en
    ``pagination``/``transport``/``embedded`` si difieren. ``{}`` si no hay ``then`` (estado guardado sin él)."""
    if not isinstance(then, dict):
        return {}
    out: dict = {}
    for k in ("steps", "login_steps", "fields"):
        a, b = now.get(k) or [], then.get(k)
        out[k] = (set(range(len(a))) if not isinstance(b, list) or len(b) != len(a)
                  else {i for i, (x, y) in enumerate(zip(a, b)) if x != y})
    for k in ("pagination", "transport", "embedded"):
        if now.get(k) != then.get(k):
            out[k] = True
    return out


def overlay(recipe: Any, st: Any, keep: Optional[dict] = None) -> bool:
    """Superpone ``st`` sobre ``recipe`` (la muta). ``False`` y sin tocar nada si no cuadra con su forma. ``keep``
    (:func:`file_changes`): las partes donde gana lo que ya trae ``recipe``."""
    from .recipe import Transport
    if not isinstance(st, dict) or not _forma_ok(recipe, st):
        return False
    try:
        trans = Transport.from_dict(st["transport"]) if st.get("transport") else None
    except Exception:  # noqa: BLE001 — estado malformado: se ignora entero
        return False
    keep = keep or {}
    for i, (s, d) in enumerate(zip(recipe.steps, st["steps"])):
        if i not in keep.get("steps", ()):
            _poner_paso(s, d)
    for i, (s, d) in enumerate(zip(recipe.login_steps, st["login_steps"])):
        if i not in keep.get("login_steps", ()):
            _poner_paso(s, d)
    for i, (f, d) in enumerate(zip(recipe.fields, st["fields"])):
        if i not in keep.get("fields", ()):
            _poner_campo(f, d)
    if "pagination" in st and not keep.get("pagination"):
        recipe.pagination = st["pagination"]
    if "transport" in st and not keep.get("transport"):
        recipe.transport = trans
    if "embedded" in st and not keep.get("embedded"):
        recipe.embedded = st["embedded"]
    try:
        recipe.revision = max(int(recipe.revision), int(st.get("revision", 0)))
    except (TypeError, ValueError):
        pass
    return True


# ---- archivo (atómico, sellado opcional) ---------------------------------------------------------------------------
def _quiere_sellar(config: Any) -> bool:
    return bool(getattr(config, "seal_profile", False)) or getattr(config, "seal_key", None) is not None


def _contexto(h: str) -> str:
    return f"learned/{h}"


def _entropia(h: str) -> bytes:
    return _ENTROPY + b"\0" + h.encode("utf-8")


def _sellar(payload: bytes, config: Any, h: str) -> bytes:
    from . import seal as S
    if S.has_dpapi():
        from .session_cookies import _dpapi
        return _MAGIC_DPAPI + _dpapi(payload, protect=True, entropy=_entropia(h))
    k = S.resolve_key(getattr(config, "seal_key", None))
    if k is None:
        raise S.SealKeyError("sin clave de sellado")
    return S.seal_aes(payload, k, purpose=_PROPOSITO, context=_contexto(h))


def _abrir(raw: bytes, config: Any, h: str) -> bytes:
    from . import seal as S
    if S.is_sealed(raw):
        return S.open_aes(raw, S.resolve_key(getattr(config, "seal_key", None)), purpose=_PROPOSITO,
                          context=_contexto(h))
    if raw.startswith(_MAGIC_DPAPI):
        if not S.has_dpapi():
            raise ValueError("cifrado con DPAPI: solo se abre en Windows")
        from .session_cookies import _dpapi
        return _dpapi(raw[len(_MAGIC_DPAPI):], protect=False, entropy=_entropia(h))
    return raw


def _archivo_sellado(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            cab = f.read(8)
    except OSError:
        return False
    from . import seal as S
    return S.is_sealed(cab) or cab.startswith(_MAGIC_DPAPI)


def load(config: Any, identity: str, h: str) -> Optional[dict]:
    """El estado guardado para ``h`` o ``None`` (no hay, no se abre, no es de ese hash o está malformado)."""
    doc = _load_doc(config, identity, h)
    return None if doc is None else doc["state"]


def _load_doc(config: Any, identity: str, h: str) -> Optional[dict]:
    d = store_dir(config, identity)
    if d is None:
        return None
    p = d / f"{h}.json"
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        _avisar_una_vez(f"r:{p}", "learned_state_unreadable", error=type(exc).__name__)
        return None
    try:
        doc = json.loads(_abrir(raw, config, h).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 — sin contenido en el aviso (puede traer texto de la cuenta)
        _avisar_una_vez(f"o:{p}", "learned_state_ignored", error=type(exc).__name__)
        return None
    if not isinstance(doc, dict) or doc.get("v") != _VERSION or doc.get("hash") != h \
            or not isinstance(doc.get("state"), dict):
        return None
    return doc


class _PerfilCambiado(Exception):
    """La carpeta del perfil ya no es la de cuando empezó la corrida (un ``import_profile(overwrite=True)`` la cambió)."""


# La carpeta del perfil no existía al empezar la corrida (la primera de la identidad). Todo import deja su ficha
# (``profilelock.GEN_NAME``) en la carpeta que llena, y Talos no la pone al crearla para abrir o guardar: si al guardar
# hay carpeta con ficha, la puso un import (ver :func:`_misma_carpeta`).
_SIN_CARPETA = ("sin carpeta",)


def _id_perfil(config: Any, identity: str) -> Optional[tuple]:
    """:func:`talos.profilelock._id_carpeta` de la carpeta del perfil de ``identity`` (solo con
    ``learned_state="identity"``), o :data:`_SIN_CARPETA` si no existe. Antes se termina un cambio cortado, como al
    abrir: si no, la carpeta del import que la corrida va a abrir contaba como puesta después."""
    if getattr(config, "learned_state", None) != "identity":
        return None
    d = store_dir(config, identity)
    if d is None:
        return None
    from .profilelock import _id_carpeta, recover_swap
    ident = _id_carpeta(d.parent)
    if ident is None:
        try:
            recover_swap(d.parent, identity)
        except Exception:  # noqa: BLE001 — lo termina quien abra; aquí cuenta como sin carpeta (a lo sumo no se guarda)
            pass
        ident = _id_carpeta(d.parent)
    return _SIN_CARPETA if ident is None else ident


def _misma_carpeta(antes: tuple, ahora: Optional[tuple]) -> bool:
    """¿Es ``ahora`` (:func:`talos.profilelock._id_carpeta` al guardar) la carpeta de ``antes`` (al empezar)? Sin carpeta
    al empezar, lo es si sigue sin haberla o si la que hay no lleva ficha (la creó Talos al abrir o al guardar). Una
    ficha que no se pudo leer no da ninguna por buena."""
    if antes == _SIN_CARPETA:
        return ahora is None or ahora[2] == b""
    return ahora is not None and ahora[2] is not None and ahora == antes


def _abrir_almacen(d: Path, identity: str, perfil: Optional[tuple]) -> Any:
    """``<perfil>/.talos_learned``, con el candado hermano de la carpeta del perfil tomado; lo devuelve tomado, y quien
    llama lo suelta tras escribir. Así ningún ``import_profile(overwrite=True)`` cambia la carpeta mientras se escribe.

    Se guarda al terminar la corrida, ya sin el candado del perfil. Antes de r6, con ``mkdir(parents=True)``, se creaba
    la carpeta del perfil en el hueco de un import (entre sus dos renombres): el segundo renombre fallaba y la cuenta
    quedaba apartada en ``.<carpeta>.viejo-<n>``. Ahora la carpeta, si falta, se crea como al abrir, tras terminar un
    cambio cortado (:func:`talos.profilelock.recover_swap`). ``perfil``: :func:`_id_perfil` al empezar la corrida. Si la
    que hay es otra (un import la cambió o la llenó mientras la corrida no tenía el candado del perfil),
    :class:`_PerfilCambiado`: lo aprendido es del perfil de antes, que pudo ser de otra cuenta, y no entra en el
    importado (r9; antes entraba). También si la carpeta no existía al empezar (r10: hasta entonces no se miraba)."""
    from .profilelock import ProfileInUseError, _id_carpeta, _tomar_cambio, recover_swap
    carpeta = d.parent
    cambio = _tomar_cambio(carpeta, identity, ocupado_es_none=True)
    if cambio is None:
        raise ProfileInUseError(identity, reason="otro proceso está cambiando la carpeta del perfil")
    try:
        if not os.path.isdir(carpeta):
            recover_swap(carpeta, identity, _con_hermano=True)
        if perfil is not None and not _misma_carpeta(perfil, _id_carpeta(carpeta)):
            raise _PerfilCambiado()
        carpeta.mkdir(parents=True, exist_ok=True)
        d.mkdir(exist_ok=True)
    except BaseException:
        cambio.release()
        raise
    return cambio


def save(config: Any, identity: str, h: str, state: dict, file_state: Optional[dict] = None, *,
         profile_id: Optional[tuple] = None) -> bool:
    """Escribe el estado de forma atómica. ``file_state``: :func:`extract` del archivo de la receta en este momento
    (ver :func:`file_changes`). ``profile_id``: la carpeta del perfil al empezar la corrida (:func:`_id_perfil`); si ya
    es otra, no se guarda. ``False`` (y un aviso por proceso) si no pudo; nunca lanza."""
    d = store_dir(config, identity)
    if d is None:
        return False
    p = d / f"{h}.json"
    tmp = None
    cambio = None
    try:
        if getattr(config, "learned_state", None) == "shared":
            d.mkdir(parents=True, exist_ok=True)
        else:
            cambio = _abrir_almacen(d, identity, profile_id)
        if not _quiere_sellar(config) and _archivo_sellado(p):
            raise PermissionError("el archivo está sellado y no se reescribe en claro")
        doc = {"v": _VERSION, "hash": h, "state": state}
        if file_state is not None:
            doc["file"] = file_state
        blob = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if _quiere_sellar(config):
            if _archivo_sellado(p):                    # (uno en claro previo se reemplaza por el sellado)
                try:
                    _abrir(p.read_bytes(), config, h)  # sellado con otra clave: no se pisa
                except Exception as exc:  # noqa: BLE001
                    raise PermissionError(f"el archivo sellado no se abre ({type(exc).__name__})") from None
            blob = _sellar(blob, config, h)
        fd, tmp = tempfile.mkstemp(prefix=f"{h}.", suffix=".tmp", dir=str(d))      # 0600 en POSIX
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        fin = time.monotonic() + _REPLACE_WAIT_S
        while True:
            try:
                os.replace(tmp, p)
                tmp = None
                break
            except PermissionError:                    # Windows: otro proceso reemplaza/lee el mismo destino
                if time.monotonic() >= fin:
                    raise
                time.sleep(0.005 + random.random() * 0.02)
        return True
    except _PerfilCambiado:
        _avisar_una_vez(f"x:{d}", "learned_state_not_saved", reason="profile_replaced")
        return False
    except Exception as exc:  # noqa: BLE001 — disco de solo lectura, sin clave, sin espacio: la corrida sigue
        _avisar_una_vez(f"w:{d}", "learned_state_not_saved", error=type(exc).__name__)
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if cambio is not None:
            cambio.release()


# ---- ganchos del runner --------------------------------------------------------------------------------------------
class Sesion:
    """Lo que ``RecipeRunner.run`` necesita entre el principio y el final de UNA corrida."""

    def __init__(self, config: Any, identity: str, h: str, base: dict, n_steps: int,
                 file_now: Optional[dict] = None, file_then: Any = None, profile_id: Optional[tuple] = None):
        self.config, self.identity, self.hash, self.base, self.n_steps = config, identity, h, base, n_steps
        self.file_now, self.file_then = file_now, file_then          # lo que trae el archivo hoy / al guardar
        self.profile_id = profile_id                                 # la carpeta del perfil al empezar (ver save)

    def guardar(self, result: Any) -> bool:
        """Guarda lo aprendido por una corrida EXITOSA si cambió respecto del inicio. ``True`` si escribió."""
        upd = getattr(result, "updated_recipe", None)
        if upd is None or not getattr(result, "ok", False) or len(upd.steps) != self.n_steps:
            return False
        try:
            nuevo = extract(upd)
        except Exception:  # noqa: BLE001
            return False
        if nuevo == self.base and (self.file_then is None or self.file_then == self.file_now):
            return False                               # (si el autor cambió el archivo, se guarda su versión nueva)
        return save(self.config, self.identity, self.hash, nuevo, self.file_now, profile_id=self.profile_id)


def begin(config: Any, recipe: Any, identity: Optional[str]) -> "tuple[Any, Optional[Sesion]]":
    """Antes de correr: devuelve ``(receta a correr, sesión)``. Con el almacén apagado, ``(recipe, None)`` y nada más.
    La receta devuelta es una COPIA con lo guardado superpuesto (la del llamador no se muta)."""
    if getattr(config, "learned_state", None) not in MODES:
        return recipe, None
    try:
        from .runner import RecipeRunner
        r = recipe.copy()
        RecipeRunner._inject_captcha(r)               # los índices y el hash son los de la receta que de verdad corre
        h = r.structural_hash()
        ident = identity or r.identity
        perfil = _id_perfil(config, ident)              # antes de leer: lo leído es de esa carpeta
        archivo = extract(r)
        doc = _load_doc(config, ident, h)
        if doc is not None:
            overlay(r, doc["state"], keep=file_changes(archivo, doc.get("file")))
        return r, Sesion(config, ident, h, extract(r), len(r.steps), archivo,
                         doc.get("file") if doc is not None else None, perfil)
    except Exception as exc:  # noqa: BLE001 — el almacén nunca debe tumbar una corrida
        _avisar_una_vez("begin", "learned_state_unavailable", error=type(exc).__name__)
        return recipe, None
