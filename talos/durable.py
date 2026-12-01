"""Primitivas de EJECUCIÓN DURABLE — que un run que se cae a mitad NO repita lo irreversible ni deje basura.

El sistema ya tiene piezas durables PUNTUALES: el :class:`talos.journal.Journal` reanuda una receta desde el
checkpoint, y el :class:`talos.submitledger.SubmitLedger` garantiza *at-most-once* para el ÚNICO submit de una
receta de escritura. Este módulo saca esas garantías del runner y las convierte en primitivas REUTILIZABLES,
para cualquier acción con efectos de lado (pagar, enviar, crear un recurso remoto), no sólo el submit:

- :class:`IdempotencyLedger` — registro append-only (JSONL) de CLAVES ya ejecutadas. ``seen(key)`` + ``mark(key)``
  dan *at-most-once*: se envuelve la acción irreversible en «si la clave ya está, sáltala». Persistente y
  re-leíble (una corrida nueva reconstruye el estado leyendo el disco). Es el espíritu del SubmitLedger pero
  GENÉRICO y por clave arbitraria (no atado al submit de una receta).
- :func:`with_retry` — reintento con backoff EXPONENCIAL y ``sleeper`` INYECTABLE (los tests no duermen de
  verdad). ``retry_on`` selectivo: un error que NO es transitorio se relanza al toque, sin malgastar intentos.
- :func:`run_with_compensation` — saga: una lista de pasos ``(do, undo)``; si un ``do`` falla, se disparan los
  ``undo`` de los pasos YA hechos en orden INVERSO. Es el «rollback» de una transacción que no puede ser atómica
  (varias llamadas remotas independientes): no hay ACID, se COMPENSA.

Filosofía (la del resto del codebase): correcto-o-se-abstiene. Ante la duda de si algo irreversible ya ocurrió,
el diseño se inclina a NO repetirlo (at-most-once), aunque a veces eso implique sub-ejecutar. El hueco clásico
—morir ENTRE la acción y su marca— se acota marcando ANTES (write-ahead): ver :meth:`IdempotencyLedger.mark`.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Tuple, Type, Union

from .errors import TalosError


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# =====================================================================================================
# 1) IdempotencyLedger — at-most-once por CLAVE arbitraria (registro append-only JSONL)
# =====================================================================================================
class IdempotencyLedger:
    """Registro durable append-only (JSONL) de claves ya ejecutadas → *at-most-once* para acciones irreversibles.

    Patrón de uso (envolver lo irreversible):

        led = IdempotencyLedger(".talos/idem.jsonl")
        if not led.seen(key):
            hacer_algo_irreversible()          # pagar, enviar, crear recurso remoto
            led.mark(key, meta={"receipt": r})
        # la 2ª vez que aparezca la MISMA key, seen() es True → se salta

    Persistencia: cada ``mark`` añade UNA línea JSON (``{"key","at","meta"}``) al archivo y hace flush+fsync
    best-effort; una instancia NUEVA reconstruye el conjunto de claves leyendo el archivo (``seen`` vuelve a ser
    True tras reiniciar el proceso). Lectura TOLERANTE: una línea corrupta/truncada (p.ej. un corte a mitad del
    último append) se SALTA en vez de invalidar todo el registro — así el radio de daño es «esa única clave» y no
    «todas las claves» (un fail-open masivo sería catastrófico para acciones irreversibles).

    At-most-once y el hueco do/mark: si el proceso muere ENTRE la acción y su ``mark``, la marca se pierde y la
    clave se re-ejecutaría (at-least-once en ese borde). Para acciones ESTRICTAMENTE irreversibles, marca ANTES de
    actuar (write-ahead): morir tras la marca pero antes de actuar SALTA la acción (at-most-once, puede
    sub-ejecutar) — el lado seguro para lo irreversible. Es la misma disciplina WAL del SubmitLedger
    (``mark_inflight`` antes del click).

    Concurrencia: un ``threading.Lock`` protege el read-modify-write DENTRO de un proceso. La exclusión
    cross-PROCESO sobre el mismo archivo NO está garantizada aquí (a diferencia del SubmitLedger, que toma lock del
    SO en ``claim``): esta primitiva asume un escritor por archivo. Documentado, fuera del alcance de v1.
    """

    def __init__(self, path: "str | Path"):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._seen: set = self._load()               # conjunto de claves reconstruido del disco (re-leíble)

    def _load(self) -> set:
        """Reconstruye el conjunto de claves desde el disco. Salta líneas ilegibles (radio acotado); un archivo que
        existe pero no se puede leer lanza ``OSError`` (nunca arranca vacío)."""
        keys: set = set()
        if not self.path.exists():
            return keys
        # RN-02 / at-most-once: si el archivo EXISTE pero el SO no deja leerlo, NO se arranca «vacío» (eso volvería a
        # ejecutar todo lo ya marcado): el OSError se propaga. Los bytes inválidos (corte a mitad de un carácter
        # multibyte en el último append) se reemplazan: solo se pierde esa línea, nunca todas las claves.
        text = self.path.read_bytes().decode("utf-8", errors="replace")
        # Se corta solo en los separadores ASCII (los que json.dumps siempre escapa), NO con ``splitlines``: esa corta
        # también en U+0085/U+2028/U+2029, que ``json.dumps(ensure_ascii=False)`` deja crudos dentro de una cadena →
        # una clave o un meta con ellos partía su línea en dos, la clave se perdía al releer y la acción irreversible
        # se repetía tras reiniciar (lo mismo que ya se arregló en provenance._parse).
        for line in re.split(r"[\n\r\v\f\x1c-\x1e]", text):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:  # noqa: BLE001 — línea corrupta/truncada → saltarla (no invalida las buenas)
                continue
            k = rec.get("key") if isinstance(rec, dict) else None
            if isinstance(k, str):
                keys.add(k)
        return keys

    def seen(self, key: str) -> bool:
        """¿La clave YA fue ejecutada (marcada)? True → el caller debe SALTAR la acción irreversible."""
        with self._lock:
            return str(key) in self._seen

    def mark(self, key: str, meta: Optional[dict] = None) -> bool:
        """Marca ``key`` como ejecutada (append durable). Devuelve True si la registró AHORA, False si ya estaba.

        Idempotente: la 2ª ``mark`` de una clave NO re-añade la línea (evita crecer sin límite ante reintentos del
        caller) y devuelve False. ``meta`` es contexto forense opcional (recibo, timestamp del efecto, etc.); sólo
        se persiste el de la PRIMERA marca."""
        key = str(key)
        with self._lock:
            if key in self._seen:
                return False
            rec: dict = {"key": key, "at": _now()}
            if meta is not None:
                rec["meta"] = meta
            self._append(rec)
            self._seen.add(key)                      # sólo se agrega TRAS persistir (si el append lanza, no mentimos)
            return True

    def _append(self, rec: dict) -> None:
        """Añade UNA línea JSONL con flush+fsync best-effort (durabilidad de la marca de algo irreversible)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Auto-sanación frente a un append TORN previo: si el último registro quedó truncado (un corte a mitad
        # dejó bytes SIN el '\n' final), escribir a continuación FUSIONARÍA ese fragmento con este registro en una
        # sola línea que json.loads no parsea → se perderían AMBAS claves (fail-OPEN: viola at-most-once). Un '\n'
        # de guarda AÍSLA el fragmento torn como su propia línea corrupta (que _load ya salta) → el radio de daño
        # vuelve a ser "esa única clave", como promete el docstring.
        need_sep = False
        try:
            if self.path.exists():
                size = self.path.stat().st_size
                if size > 0:
                    with self.path.open("rb") as rf:
                        rf.seek(-1, os.SEEK_END)
                        if rf.read(1) != b"\n":
                            need_sep = True
        except OSError:  # no se pudo inspeccionar el último byte → no anteponer (best-effort)
            need_sep = False
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(("\n" if need_sep else "") + json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())                # empuja a disco: un corte tras esto NO pierde la marca
            except Exception:  # noqa: BLE001 — algunos FS/handles no soportan fsync; el flush ya empujó al SO
                pass

    def keys(self) -> set:
        """Copia del conjunto de claves ya marcadas (inspección/forense)."""
        with self._lock:
            return set(self._seen)

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)

    def __contains__(self, key: str) -> bool:
        return self.seen(key)


# =====================================================================================================
# 2) with_retry — reintento con backoff exponencial y sleeper inyectable
# =====================================================================================================
def sleep_ms(ms: float) -> None:
    """Sleeper por defecto de :func:`with_retry`: duerme ``ms`` MILISEGUNDOS de verdad (adapta ``time.sleep``, que
    va en segundos). Se separa a propósito del ``time.sleep`` crudo: el backoff se razona y se testea en ms
    (100→200→400), de modo que el sleeper —el real o el fake que inyectan los tests— recibe esos MISMOS números.
    Inyecta tu propio sleeper para no dormir de verdad (tests) o para instrumentar la espera."""
    time.sleep(max(0.0, float(ms)) / 1000.0)


def with_retry(fn: Callable, *, attempts: int = 3, backoff_ms: float = 100, factor: float = 2.0,
               sleeper: Callable[[float], None] = sleep_ms,
               retry_on: Union[Type[BaseException], Tuple[Type[BaseException], ...]] = Exception,
               on_give_up: Optional[Callable] = None) -> Any:
    """Ejecuta ``fn()`` reintentando con backoff EXPONENCIAL. Devuelve el resultado del primer éxito; si se agotan
    los intentos, RELANZA la última excepción.

    Espera entre el intento k y el k+1 (0-indexado): ``backoff_ms * factor**k`` → con los defaults 100, 200, 400…
    Se duerme SÓLO entre intentos: ``attempts`` intentos ⇒ a lo sumo ``attempts-1`` esperas (tras el último fallo
    no se duerme, se ríndé). El ``sleeper`` recibe esos milisegundos (inyéctalo en tests para NO dormir de verdad
    y para AFIRMAR la secuencia de esperas registrándolas).

    ``retry_on`` (un tipo o una tupla de tipos) es SELECTIVO: una excepción que NO calce se relanza de INMEDIATO,
    sin gastar reintentos ni dormir (un 4xx de parámetro no es un 503 transitorio; distinguirlos evita martillar en
    vano y respeta 'correcto-o-se-abstiene'). ``on_give_up(exc)`` —si se pasa— se invoca justo antes de relanzar,
    con la última excepción (hook de métricas/cuarentena; NO debe lanzar)."""
    attempts = max(1, int(attempts))
    last: Optional[BaseException] = None
    for i in range(attempts):
        try:
            return fn()
        except retry_on as e:                        # sólo lo declarado transitorio entra al reintento
            last = e
            if i + 1 >= attempts:                    # fue el último intento → no dormir, rendirse
                break
            sleeper(backoff_ms * (factor ** i))      # 100, 200, 400, … (en ms)
    if on_give_up is not None:
        on_give_up(last)
    raise last                                        # se agotaron los intentos → relanzar el último fallo


# =====================================================================================================
# 3) run_with_compensation — saga (rollback por compensación en orden inverso)
# =====================================================================================================
class SagaError(TalosError, RuntimeError):
    """Un ``do`` de la saga falló; los pasos previos YA se compensaron (undo) en orden inverso. Lleva el fallo
    ORIGINAL (``original`` y encadenado como ``__cause__``), el índice del paso que falló (``step_index``) y los
    errores que hayan lanzado los propios ``undo`` durante la compensación (``compensation_errors``: lista de
    ``(indice_paso, excepcion)``, best-effort — se intentan TODOS los undo aunque alguno falle)."""

    def __init__(self, original: BaseException, step_index: int, compensation_errors: list):
        self.original = original
        self.step_index = step_index
        self.compensation_errors = compensation_errors
        msg = f"saga abortada en el paso {step_index}: {type(original).__name__}: {original}"
        if compensation_errors:
            msg += f" (+{len(compensation_errors)} undo también fallaron)"
        super().__init__(msg)


def run_with_compensation(steps: "Iterable[tuple[Callable, Callable]]") -> list:
    """Ejecuta una saga: una secuencia de pasos ``(do, undo)``. Corre los ``do`` en orden; si TODOS pasan,
    devuelve la lista de resultados de cada ``do`` (en orden). Si un ``do`` FALLA, dispara los ``undo`` de los
    pasos YA completados en orden INVERSO (compensación/rollback) y relanza como :class:`SagaError` (encadenando el
    fallo original). El ``undo`` del paso que falló NO se ejecuta: su ``do`` no llegó a completarse, no hay nada
    que deshacer.

    ``do`` y ``undo`` son callables SIN argumentos: cada paso cierra (closure) sobre el estado que necesita (lo
    típico: el ``do`` guarda el id del recurso creado en una variable externa y el ``undo`` lo borra). La
    compensación es best-effort: si un ``undo`` lanza, se anota en ``SagaError.compensation_errors`` y se SIGUE
    deshaciendo los demás (un rollback a medias es peor que uno completo con errores anotados)."""
    # VALIDAR la forma de TODOS los pasos ANTES de ejecutar cualquier do(): un step malformado a mitad de saga
    # (p.ej. una tupla de 1 sola posición por un bug del caller) debe lanzar ANTES de causar efectos, no DESPUÉS
    # de que un do() irreversible ya corrió. Si el desempaquetado quedara dentro del bucle de ejecución, un step
    # malformado en i>0 escaparía SIN compensar los do previos (los efectos quedarían huérfanos y el caller
    # recibiría una excepción cruda en vez de SagaError). Materializar + validar de una vez lo cierra.
    steps = list(steps)
    for i, step in enumerate(steps):
        try:
            do, undo = step
        except (TypeError, ValueError) as e:
            raise TypeError(f"paso {i} de la saga malformado: se esperaba (do, undo)") from e
        if not (callable(do) and callable(undo)):
            raise TypeError(f"paso {i} de la saga malformado: do y undo deben ser callables")

    undos: list = []             # los ``undo`` de los do YA ejecutados, en orden (para deshacer en reverso)
    results: list = []
    for i, step in enumerate(steps):
        do, undo = step          # ya validado arriba: desempaquetado seguro (nunca lanza a mitad de efectos)
        try:
            res = do()
        except Exception as e:  # noqa: BLE001 — un do falló → compensar los previos y abortar la saga
            comp_errors = _compensate(undos)
            raise SagaError(e, i, comp_errors) from e
        undos.append(undo)
        results.append(res)
    return results


def _compensate(undos: list) -> list:
    """Ejecuta los ``undo`` en orden INVERSO al que se hicieron. Best-effort: acumula ``(indice, excepcion)`` de
    los que fallen y sigue con el resto — nunca deja de intentar deshacer un paso porque otro undo haya fallado."""
    errors: list = []
    for idx in range(len(undos) - 1, -1, -1):        # del último hecho al primero
        try:
            undos[idx]()
        except Exception as e:  # noqa: BLE001 — undo best-effort: anota el fallo y continúa el rollback
            errors.append((idx, e))
    return errors
