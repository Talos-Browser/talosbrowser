"""Ledger DURABLE de envíos irreversibles — el corazón del *at-most-once*.

Por qué existe (primer hallazgo de la revisión adversarial): el ``Journal`` NO sirve como registro de at-most-once —
es OPCIONAL (checkpoint None → en memoria), se DESCARTA ante cualquier deriva de identidad (cambió el hash de la
receta, la consulta trae un espacio distinto, el caller timestampa el path), su ``save`` no es atómico, y un
archivo corrupto se trata como "empezar limpio" (**fail-OPEN** justo en el archivo cuya ausencia significa "quizá
ya se envió"). Un submit que aterrizó y luego un crash a mitad → la próxima corrida no ve la marca → DOBLE ENVÍO.

Este ledger lo arregla: vive por **IDEMPOTENCY KEY explícita** (``recipe|business-key``, NO el structural_hash
que cambia al auto-reparar), es **atómico** (``tmp`` + ``os.replace``), guarda **historia append-only** (forense),
y es **FAIL-CLOSED**: si el archivo existe pero no se puede parsear, se lanza :class:`LedgerCorrupt` y el runner
se NIEGA a enviar (no se puede probar 'no enviado' → no reenviar a ciegas). Es OBLIGATORIO para recetas con submit.

Estados por clave: ``none`` (nunca intentado) → ``inflight`` (click despachado, sin confirmar) → ``committed``
(confirmado) | ``ambiguous`` (despachado, no confirmó — el timeout ambiguo). ``inflight``/``ambiguous`` NUNCA se
auto-reintentan: se reconcilian LEYENDO el portal (testigo ``skip_when``) o quedan para revisión.

Concurrencia: ``threading.Lock`` protege el read-modify-write dentro de UN proceso (el BatchRunner es un proceso).
Cross-proceso exigiría file-lock del SO — fuera de v1 (documentado).
"""
from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .errors import TalosError

log = logging.getLogger("talos.submitledger")

NONE = "none"
INFLIGHT = "inflight"
COMMITTED = "committed"
AMBIGUOUS = "ambiguous"


class LedgerCorrupt(TalosError, RuntimeError):
    """El archivo del ledger existe pero no se puede parsear → fail-closed (el runner NO debe enviar)."""


class LedgerLockError(TalosError, RuntimeError):
    """No se pudo adquirir el lock del SO DONDE SÍ existe implementación → ``claim()`` falla-cerrado: sin
    exclusividad probada NO se reclama el submit (el runner cuarentena en vez de arriesgar doble envío)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- lock del SO cross-PROCESO (fcntl en POSIX / msvcrt en Windows; degrada a no-op) ----------------
try:
    import fcntl

    _HAS_OS_LOCK = True

    def _os_lock(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)

    def _os_unlock(fh) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
except ImportError:  # Windows
    try:
        import msvcrt

        _HAS_OS_LOCK = True

        def _os_lock(fh) -> None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)   # bloquea (reintenta ~10s) 1 byte

        def _os_unlock(fh) -> None:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except ImportError:  # ningún lock del SO disponible → best-effort (solo threading dentro del proceso)
        _HAS_OS_LOCK = False

        def _os_lock(fh) -> None:  # noqa: D401
            pass

        def _os_unlock(fh) -> None:
            pass


class SubmitLedger:
    """Registro durable de intentos de envío, por idempotency key. Ver el módulo para el porqué."""

    def __init__(self, path: "str | Path"):
        self.path = Path(path)
        self._lock = threading.Lock()

    # --- lectura fail-closed ----------------------------------------------------------------------
    def selfcheck(self) -> None:
        """Verifica que el ledger sea legible (o no exista aún). Lanza :class:`LedgerCorrupt` si está corrupto.
        El runner lo llama al arrancar una receta de escritura: corrupto → aborta limpio (no envía)."""
        # Bajo el mismo file-lock que _write/claim: en Windows, abrir self.path (read_text) mientras OTRO proceso hace
        # os.replace(tmp, self.path) hace fallar el rename con WinError 5 (open de Python no lleva FILE_SHARE_DELETE).
        # Serializar lecturas y escrituras por el <path>.lock evita que la lectura solape con el replace ajeno.
        with self._file_lock():
            self._read()

    def _read(self) -> dict:
        if not self.path.exists():
            return {}                                  # inexistente = fresco (NO es corrupto): se puede enviar
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            raise LedgerCorrupt(f"{self.path}: {e}") from e
        if not isinstance(data, dict):
            raise LedgerCorrupt(f"{self.path}: estructura raíz inesperada ({type(data).__name__})")
        return data

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        # DURABILIDAD además de atomicidad: os.replace es atómico (viejo-completo o nuevo-completo) pero NO
        # garantiza que los bytes lleguen a disco estable. La marca 'inflight' es un WAL que protege lo IRREVERSIBLE
        # (el submit); si un corte de energía / panic del kernel ocurre tras marcar pero antes del writeback, el
        # ledger revertiría a NONE y la próxima corrida REENVIARÍA (doble envío). fsync del tmp ANTES del replace
        # (y del directorio DESPUÉS, en POSIX) cierra esa ventana — igual que IdempotencyLedger._append.
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, indent=2))
            fh.flush()
            try:
                os.fsync(fh.fileno())                  # empuja el CONTENIDO del tmp a disco antes de publicarlo
            except Exception:  # noqa: BLE001 — algunos FS/handles no soportan fsync; el flush ya empujó al SO
                pass
        os.replace(tmp, self.path)                     # atómico: o el archivo viejo COMPLETO o el nuevo COMPLETO
        try:                                           # durar la propia entrada de directorio del rename (POSIX)
            dfd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except (OSError, AttributeError):              # Windows no permite fsync de un directorio → best-effort
            pass

    @contextmanager
    def _file_lock(self, *, fail_closed: bool = False):
        """Sección crítica cross-PROCESO (threading.Lock DENTRO del proceso + lock del SO sobre ``<path>.lock``
        ENTRE procesos). Protege el read-modify-write (``_set``/``claim``). ``fail_closed=True`` (claim y ``_set``,
        que reescriben el archivo entero): si EXISTE lock del SO pero NO se pudo adquirir → :class:`LedgerLockError`
        (no arriesgar doble envío). ``fail_closed`` False (lecturas): best-effort, degrada al threading.Lock."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lockpath = self.path.with_suffix(self.path.suffix + ".lock")
        with self._lock:
            fh = open(lockpath, "a+")
            locked = False
            try:
                try:
                    _os_lock(fh)
                    locked = True
                except Exception as e:  # noqa: BLE001
                    if fail_closed and _HAS_OS_LOCK:      # hay lock del SO pero falló → NO garantizamos exclusividad
                        raise LedgerLockError(f"{lockpath}: {e}") from e
                    # sin lock del SO, o _set best-effort → seguir solo con el threading.Lock
                yield
            finally:
                if locked:
                    try:
                        _os_unlock(fh)
                    except Exception:  # noqa: BLE001
                        pass
                fh.close()

    # --- consultas -------------------------------------------------------------------------------
    def state(self, key: str) -> str:
        # file-lock (no solo threading.Lock): serializa con el os.replace de _write/claim de OTRO proceso; sin él, en
        # Windows la lectura abierta sobre self.path haría fallar ese rename con WinError 5 (ver selfcheck).
        with self._file_lock():
            return self._read().get(key, {}).get("state", NONE)

    def entry(self, key: str) -> dict:
        with self._file_lock():
            return dict(self._read().get(key, {}))

    # --- transiciones ----------------------------------------------------------------------------
    @staticmethod
    def _apply_transition(d: dict, key: str, state: str, extra: dict) -> None:
        e = d.get(key, {})
        hist = list(e.get("history", []))
        hist.append({"state": state, "at": _now(), **extra})
        e.update({"state": state, "at": _now(), "history": hist[-20:], **extra})
        d[key] = e

    def _set(self, key: str, state: str, *, never_from: tuple = (), **extra) -> None:
        # Fail-closed como claim(): _set reescribe el archivo ENTERO, así que sin el candado del SO (en Windows
        # msvcrt.locking se rinde tras ~10 s) pisaría lo que otro proceso escriba entre la lectura y la escritura,
        # p. ej. su claim none→inflight: tras un corte la próxima corrida vería 'none' y reenviaría (doble envío).
        try:
            with self._file_lock(fail_closed=True):
                d = self._read()
                cur = d.get(key, {}).get("state", NONE)
                if cur in never_from:
                    # Otro proceso cambió la clave entre nuestro claim y ahora (la confirmó, o despachó y quedó
                    # ambigua): no se pisa con una marca que habilitaría reenviarla.
                    log.warning("submit ledger: la clave ya está en '%s'; no se anota '%s'", cur, state)
                    return
                self._apply_transition(d, key, state, extra)
                self._write(d)
        except LedgerLockError:
            if state == INFLIGHT:
                raise                                  # el WAL antes del click no queda sin escribir en silencio
            # La clave conserva su estado (tras un claim, 'inflight': se reconcilia leyendo el portal, nunca se
            # reenvía a ciegas). Perder esta marca es seguro; reescribir sin candado, no.
            log.warning("submit ledger: sin el candado del SO no se anota '%s' (la clave conserva su estado)", state)

    def claim(self, key: str, *, allowed_from: tuple = (NONE,), **inflight_extra) -> tuple:
        """COMPARE-AND-SET atómico cross-proceso. Si el estado está en ``allowed_from`` (default SOLO ``none``) →
        lo pone ``inflight`` y devuelve ``(prev, True)`` = 'lo reclamé YO, envío yo'. Si no → ``(estado, False)`` =
        'otro lo tiene / ya está'. El gap entre 'leer' y 'marcar inflight' queda dentro del file-lock → seguro
        ENTRE procesos. ``force_resubmit`` pasa ``allowed_from=(none, inflight, ambiguous)`` (decisión explícita del
        operador de reenviar). Lanza :class:`LedgerLockError` si no hay exclusividad probada (fail-closed)."""
        with self._file_lock(fail_closed=True):
            d = self._read()
            cur = d.get(key, {}).get("state", NONE)
            if cur in allowed_from:
                self._apply_transition(d, key, INFLIGHT, inflight_extra)
                self._write(d)
                return (cur, True)
            return (cur, False)

    def mark_inflight(self, key: str, **extra) -> None:
        """WAL: ANTES del click. Si el proceso muere aquí, la próxima corrida ve 'inflight' y NO reenvía a ciegas."""
        self._set(key, INFLIGHT, **extra)

    def mark_committed(self, key: str, receipt: Optional[str] = None) -> None:
        self._set(key, COMMITTED, receipt=receipt)

    def mark_ambiguous(self, key: str, reason: Optional[str] = None) -> None:
        self._set(key, AMBIGUOUS, reason=reason)

    def mark_not_sent(self, key: str, reason: Optional[str] = None) -> None:
        """El click NO se despachó (elemento no resuelto, etc.) = NO enviado (seguro). Revierte a 'none'. Si entre el
        claim y esta marca otro proceso dejó la clave en 'committed' o 'ambiguous', se conserva (bajarla a 'none'
        permitiría reenviar algo que quizá ya salió)."""
        self._set(key, NONE, never_from=(COMMITTED, AMBIGUOUS), reason=reason)
