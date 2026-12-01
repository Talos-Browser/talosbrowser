"""Change-tracking por REGISTRO: detecta que un registro CAMBIÓ — el objetivo de estar
más actualizado que un portal de datos abiertos (cazar el cambio antes de que el portal lo publique).

MEJOR que Firecrawl (que difea PROSA por URL+tag, cobra 5 créditos + una llamada LLM por atribución de campo, y
hereda el ruido del diff de texto): aquí el registro ESTRUCTURADO sale GRATIS del recipe/read, el diff es
DETERMINISTA y **SIMÉTRICO** (reusa ``drift._norm`` — resistente a espacios/orden, pero inspectable), y ambos
estados llevan evidencia sha256 (defensa legal). Salida interoperable RFC 6902 (JSON Patch).

Disciplina RN-02 (lo que Firecrawl estructuralmente NO hace): la línea base SOLO se actualiza y el ChangeSet SOLO
se emite si el run está SANO (``classify_result==OK``) — una página BLOCKED/throttle/drift JAMÁS se lee como "el
registro cambió/se vació". **Sin ``removed`` en v1**: la desaparición de un registro es una afirmación cargada
(indeterminado ≠ ausente) → un run no-sano no baja la base ni emite; se devuelve None (el caller lo manda a revisión).
"""
from __future__ import annotations


import logging
import hashlib
import json
import os
import threading
import uuid
import weakref
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, List, Optional

from ._rutas import resolver
from .classify import OK, classify_result
from .drift import _norm

if TYPE_CHECKING:
    from .runner import RunResult


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- lock del SO cross-PROCESO (fcntl POSIX / msvcrt Windows; degrada a no-op best-effort) -----------
# MISMO patrón probado que SubmitLedger: serializa el ciclo get→diff→put de una MISMA clave ENTRE procesos
# (dos corridas de crawl SOLAPADAS sobre el mismo registro). El fail-open del SnapshotStore acota el daño, así
# que aquí es best-effort: si no hay lock del SO disponible, degrada al threading.Lock (cubre el caso in-proceso).
try:
    import fcntl

    def _os_lock(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)

    def _os_unlock(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
except ImportError:  # Windows
    try:
        import msvcrt

        def _os_lock(fh) -> None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)     # bloquea (reintenta ~10s) 1 byte

        def _os_unlock(fh) -> None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except ImportError:  # ningún lock del SO → best-effort (solo threading dentro del proceso)
        def _os_lock(fh) -> None:
            pass

        def _os_unlock(fh) -> None:
            pass


# Locks de THREADING por-clave (keyed por ruta resuelta del .lock), evictables (WeakValueDictionary) para no crecer
# sin cota en un proceso de larga vida. Dos threads de la MISMA clave comparten el MISMO lock → se serializan.
_KEY_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
_KEY_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(key: str) -> threading.Lock:
    with _KEY_LOCKS_GUARD:
        lk = _KEY_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _KEY_LOCKS[key] = lk
        return lk


def _hash(data) -> str:
    """sha256 del registro NORMALIZADO (espacios/mayúsculas/orden de claves) → ancla de auditoría estable."""
    return hashlib.sha256(
        json.dumps(_norm(data), sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def symmetric_diff(before: dict, after: dict, *, ignore: Iterable[str] = ()) -> List[dict]:
    """Discrepancias ``[{field, before, after}]`` — SIMÉTRICO (a diferencia de ``drift.compare``, cuyo None-skip es
    para el carril sombra): un campo que DESAPARECE (after=None) SÍ se reporta (antes salía un falso ``same``).
    ``ignore``: campos que varían por consulta legítimamente (nº certificado, fecha de generación)."""
    before = before or {}
    after = after or {}
    ign = set(ignore)
    out: List[dict] = []
    for name in sorted(set(before) | set(after)):
        if name in ign:
            continue
        b, a = before.get(name), after.get(name)
        if _norm(b) != _norm(a):
            out.append({"field": name, "before": b, "after": a})
    return out


def to_json_patch(changes: List[dict]) -> List[dict]:
    """Cambios → operaciones RFC 6902 (add/remove/replace). Formato de interoperabilidad estándar."""
    ops: List[dict] = []
    for c in changes:
        f = str(c["field"])
        path = "/" + f.replace("~", "~0").replace("/", "~1")
        b, a = c.get("before"), c.get("after")
        if b is None:
            ops.append({"op": "add", "path": path, "value": a})
        elif a is None:
            ops.append({"op": "remove", "path": path})
        else:
            ops.append({"op": "replace", "path": path, "value": a})
    return ops


def _evidence_dict(ev) -> Optional[dict]:
    if ev is None:
        return None
    d = {"sha256": getattr(ev, "sha256", None),
         "html_path": (str(getattr(ev, "html_path", "") or "") or None),
         "screenshot": (str(getattr(ev, "screenshot_path", "") or "") or None),
         "url": getattr(ev, "url", None), "at": getattr(ev, "captured_at", None)}
    return {k: v for k, v in d.items() if v is not None} or None


@dataclass
class ChangeSet:
    key: str
    recipe: str
    query: str
    status: str                                    # "new" | "same" | "changed"  (SIN "removed" en v1)
    changes: List[dict] = field(default_factory=list)     # [{field, before, after}]
    patch: List[dict] = field(default_factory=list)       # RFC 6902
    before_hash: Optional[str] = None
    after_hash: Optional[str] = None
    before_evidence: Optional[dict] = None
    after_evidence: Optional[dict] = None
    detected_at: str = ""
    meta: dict = field(default_factory=dict)


class SnapshotStore:
    """Línea base por registro, en disco (un JSON por clave, atómico ``tmp+os.replace`` como Journal/DLQ).

    Polaridad FAIL-OPEN ante corrupto (distinto del SubmitLedger, que es fail-closed): un snapshot ilegible se
    trata como "no hay base" → el próximo run será ``new``. Correcto AQUÍ porque nada IRREVERSIBLE depende de la
    base (el peor caso es re-emitir un ``new``), a diferencia del ledger donde un fail-open = doble envío.

    PII: el registro contiene el dato de la persona (nombre/cédula/antecedentes) → el archivo ES PII en reposo,
    pero LOCAL (self-hosted, no sale de la máquina — el punto de Talos). El NOMBRE de archivo hashea la clave (no
    expone la cédula en el listado del directorio). Para minimizar más, pásale a ``track`` una ``key`` pre-hasheada."""

    def __init__(self, directory: "str | Path"):
        self.dir = Path(directory)

    def _path(self, key: str) -> Path:
        return self.dir / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:24] + ".json")

    @contextmanager
    def _key_lock(self, key: str):
        """Serializa el ciclo get→diff→put de una MISMA clave (threading.Lock DENTRO del proceso + lock del SO
        sobre ``<hash>.lock`` ENTRE procesos). Cierra el TOCTOU de :func:`track`: dos corridas SOLAPADAS del mismo
        registro (un crawl programado + una re-corrida manual, o dos disparos del scheduler) que leen la misma base
        y ambas la avanzan → emitirían DOS ChangeSets 'changed' para la misma transición. Best-effort/fail-open
        (igual que el store): sin lock del SO disponible degrada al threading.Lock (cubre el caso in-proceso).

        El ``.lock`` no colisiona con ``keys()``/``glob('*.json')`` (sufijo ``.json.lock``, no ``.json``)."""
        self.dir.mkdir(parents=True, exist_ok=True)
        lockpath = self._path(key).with_name(self._path(key).name + ".lock")
        # ``normcase`` colapsa el casing/separadores en Windows (FS case-insensitive; sobre rutas inexistentes
        # ``resolve()`` PRESERVA el casing dado, así que 'store' vs 'STORE' darían locks distintos para el MISMO
        # archivo y los writes no se excluirían). En POSIX es un no-op. Mismo fix que provenance._lock_for.
        tlock = _thread_lock_for(os.path.normcase(str(resolver(lockpath))))   # ref FUERTE mientras dure el with (no se evicta)
        with tlock:
            fh = None
            locked = False
            try:
                try:
                    fh = open(lockpath, "a+")
                    _os_lock(fh)
                    locked = True
                except Exception:  # noqa: BLE001 — sin lock del SO → best-effort (el threading.Lock ya serializa)
                    pass
                yield
            finally:
                if fh is not None:
                    if locked:
                        try:
                            _os_unlock(fh)
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        fh.close()
                    except Exception:  # noqa: BLE001
                        pass

    def get(self, key: str) -> Optional[dict]:
        p = self._path(key)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as _exc:  # noqa: BLE001 — corrupto → tratar como nuevo (fail-OPEN; nada irreversible depende)
            logging.getLogger("talos.changes").warning("snapshot de cambios ilegible: se trata como nuevo (%s)", type(_exc).__name__)
            return None

    def put(self, key: str, snapshot: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self._path(key)
        # Tmp ÚNICO por escritura (pid+uuid), MISMO patrón que corpus/_atomic_write_text y proxypool: un tmp FIJO
        # ('<hash>.json.tmp') hacía que dos escrituras concurrentes de la MISMA clave (change_store compartido en el
        # crawl paralelo, o dos procesos de crawl solapados sobre la misma URL) se pisaran el mismo temporal →
        # write_text truncado + carrera en os.replace (en Windows además PermissionError si el otro handle sigue
        # abierto). Un nombre único elimina la colisión; el fail-open del SnapshotStore ya acota el daño, pero así
        # no se emite un 'new' espurio ni se pierde el 'changed' de una corrida.
        tmp = p.with_name(p.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        try:
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            os.replace(tmp, p)                             # atómico
        except Exception:
            try:
                tmp.unlink()                               # limpiar el temporal si algo falló antes/durante el replace
            except Exception:  # noqa: BLE001
                pass
            raise

    def keys(self) -> List[str]:
        if not self.dir.exists():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json")):
            try:
                k = json.loads(p.read_text(encoding="utf-8")).get("key")
                if k:
                    out.append(k)
            except Exception:  # noqa: BLE001
                continue
        return out


def default_key(result) -> str:
    """Clave por defecto = ``recipe|query`` (filosofía del SubmitLedger). Para PII pásale una key pre-hasheada."""
    return f"{getattr(result, 'recipe', '')}|{getattr(result, 'query', '')}"


def _hay_dato(v) -> bool:
    """Un valor HALLADO: no None, no texto en blanco, no lista/dict vacío."""
    if v is None:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (list, dict, tuple)):
        return len(v) > 0
    return True


def track(result: "RunResult", store: SnapshotStore, *, key: Optional[str] = None, ignore: Iterable[str] = (),
          detected_at: Optional[str] = None, require_evidence: bool = False) -> Optional[ChangeSet]:
    """Versiona el registro de ``result`` contra la base en ``store``. Devuelve un :class:`ChangeSet`
    (new/same/changed) o ``None`` si NO hay veredicto (run no-sano o sin datos → el caller lo manda a revisión;
    JAMÁS se afirma un cambio/vacío sobre una página bloqueada — RN-02).

    - Gate de salud: solo procede si ``classify_result(result) == OK`` (BLOCKED/DRIFT/STRUCTURAL → None).
    - ``ignore``: campos que varían por consulta (no disparan cambio). ``changed`` SOLO si hay diff real tras ignore.
    - En ``changed`` la base se ACTUALIZA al nuevo estado; en ``same``/``new`` no hay diff que aplicar."""
    if classify_result(result) != OK:                      # página bloqueada/drift → sin veredicto (no envenena la base)
        return None
    data = getattr(result, "data", None)
    if not data:                                           # run sano pero sin campos → no hay registro que versionar
        return None
    if isinstance(data, dict) and not any(_hay_dato(v) for v in data.values()):
        return None        # todos los campos en None/vacío (ok por ser opcionales): no hay registro, no un «se vació» (RN-02)
    key = key or default_key(result)
    recipe = getattr(result, "recipe", "")
    query = getattr(result, "query", "")
    after_hash = _hash(data)
    after_ev = _evidence_dict(getattr(result, "evidence", None))
    at = detected_at or _now()

    # Sección crítica por-clave: el ciclo get→diff→put debe ser ATÓMICO frente a corridas SOLAPADAS del MISMO
    # registro (TOCTOU). Sin ella dos runs leen la misma base y ambas la avanzan → DOS 'changed' para la misma
    # transición. Best-effort/fail-open: si el store no expone el lock (duck-typing) se degrada a nullcontext
    # (comportamiento previo). Dentro del crawl paralelo las claves son DISTINTAS → sin contención.
    lock_cm = store._key_lock(key) if hasattr(store, "_key_lock") else nullcontext()
    with lock_cm:
        prev = store.get(key)

        def _snap(h: str) -> dict:
            return {"key": key, "recipe": recipe, "query": query, "data": data, "norm_hash": h,
                    "evidence": after_ev, "at": at, "version": ((prev or {}).get("version", 0) + 1)}

        if prev is None:                                       # primera vez que vemos este registro
            store.put(key, _snap(after_hash))
            return ChangeSet(key=key, recipe=recipe, query=query, status="new", after_hash=after_hash,
                             after_evidence=after_ev, detected_at=at)

        changes = symmetric_diff(prev.get("data") or {}, data, ignore=ignore)
        before_hash = prev.get("norm_hash")
        before_ev = prev.get("evidence")
        if not changes:                                        # nada relevante cambió (quizá solo campos ignorados)
            return ChangeSet(key=key, recipe=recipe, query=query, status="same", before_hash=before_hash,
                             after_hash=after_hash, before_evidence=before_ev, after_evidence=after_ev,
                             detected_at=at)                   # base INTACTA en 'same'

        store.put(key, _snap(after_hash))                      # CAMBIÓ → la base avanza al nuevo estado
        cs = ChangeSet(key=key, recipe=recipe, query=query, status="changed", changes=changes,
                       patch=to_json_patch(changes), before_hash=before_hash, after_hash=after_hash,
                       before_evidence=before_ev, after_evidence=after_ev, detected_at=at)
        if require_evidence and not after_ev:                  # veredicto de cambio SIN evidencia → el consumidor revisa
            cs.meta["evidence_missing"] = True
        return cs


class ChangeLog:
    """Bitácora consultable de ChangeSets (un JSON por cambio, patrón de :class:`talos.dlq.Quarantine`).
    Para revisión/alerta offline. La retención/purga es del consumidor."""

    def __init__(self, directory: "str | Path"):
        self.dir = Path(directory)

    def record(self, cs: ChangeSet) -> Path:
        self.dir.mkdir(parents=True, exist_ok=True)
        stamp = _now().replace(":", "").replace(".", "")
        khash = hashlib.sha256(cs.key.encode("utf-8")).hexdigest()[:8]
        path = self.dir / f"{stamp}_{cs.status}_{khash}.json"
        # Tmp ÚNICO (pid+uuid), igual que SnapshotStore.put: aunque el nombre destino ya lleva timestamp, dos
        # records en el MISMO milisegundo con la misma key/status colisionarían en un tmp fijo → torn write.
        tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        payload = {"key": cs.key, "recipe": cs.recipe, "query": cs.query, "status": cs.status,
                   "changes": cs.changes, "patch": cs.patch, "before_hash": cs.before_hash,
                   "after_hash": cs.after_hash, "before_evidence": cs.before_evidence,
                   "after_evidence": cs.after_evidence, "detected_at": cs.detected_at, "meta": cs.meta}
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink()
            except Exception:  # noqa: BLE001
                pass
            raise
        return path

    def items(self) -> list:
        if not self.dir.exists():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json"), reverse=True):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001
                continue
        return out
