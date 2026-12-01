"""Contabilidad de tokens compartida por las DOS rutas de ejecución: ``Talos.run`` (ruta Source, la que usa
el consumidor hoy) y ``RecipeRunner.run`` (ruta receta). Ambas resetean al empezar y agregan al terminar, para que
el costo LLM por corrida sea medible y el log no crezca sin cota.

Ámbito POR CORRIDA. ``reset_usage()``/``usage_totals()`` trabajan sobre el log GLOBAL del modelo: con UNA
instancia compartida entre hilos (``ParallelBatch``, ``AsyncTalos``, el ``ThreadPoolExecutor`` del usuario) una corrida
borraba el conteo de otra y el total sumaba llamadas ajenas. Ahora cada corrida abre un ámbito (:func:`run_scope`, una
``ContextVar``) y el modelo que lo soporta (atributo de CLASE ``_talos_usage_scope``, p. ej. ``OpenAICompatModel``)
anota cada llamada, además de en su log global (que sigue igual), en el ámbito del contexto que la hizo y en los
ámbitos de afuera que lo cubren. Dentro de una corrida, :func:`merge_usage` lee el ámbito; fuera, ``usage_totals()``
como siempre. Un modelo sin el mecanismo se lee con su ``usage_totals()``, como antes.

Hilos dentro de una corrida: una ``ContextVar`` no viaja sola a un hilo nuevo (salvo con
``sys.flags.thread_inherit_context`` en 3.14). Los hilos propios de Talos que llaman al modelo (el pool de celdas de
``captcha.recaptcha``) corren cada tarea en una copia del contexto de quien la lanza. Una llamada SIN ámbito (un hilo
del usuario que no copió el contexto) va a la única corrida abierta sobre ese modelo, que es lo que contaba el log
global antes; si hay varias abiertas a la vez no se sabe de cuál es y no se cuenta en ninguna (sí en el log global):
nunca se le atribuye a otra corrida. Un hilo que hereda el ámbito de una corrida ya cerrada no le suma nada."""
from __future__ import annotations

import contextvars
import threading
from contextlib import contextmanager
from typing import Iterator, List, Optional

_ACTUAL: contextvars.ContextVar = contextvars.ContextVar("talos_uso_corrida", default=None)
_MU = threading.Lock()
_ABIERTOS: dict = {}                     # id(modelo) -> [ámbitos abiertos que lo cubren]
_CLAVES = ("calls", "input_tokens", "output_tokens")


def distinct_usage_models(*models) -> list:
    """Modelos DISTINTOS con contabilidad de tokens (model/extract_model/captcha_model pueden ser el mismo
    objeto o instancias separadas si se enruta por tarea). Deduplica por ``id()``."""
    seen: set = set()
    out: list = []
    for m in models:
        if m is not None and id(m) not in seen and hasattr(m, "usage_totals"):
            seen.add(id(m))
            out.append(m)
    return out


def _con_ambito(m) -> bool:
    """El modelo anota en el ámbito por corrida. Se mira en la CLASE: un envoltorio con ``__getattr__`` que delega en
    un modelo con el mecanismo no lo hereda (las llamadas se anotan con el modelo de adentro, no con el envoltorio)."""
    return bool(getattr(type(m), "_talos_usage_scope", False))


class _Ambito:
    """Uso de UNA corrida, por modelo. Lo escriben varios hilos a la vez (los de la corrida): candado propio."""
    __slots__ = ("padre", "modelos", "abierto", "_mu", "_uso")

    def __init__(self, modelos: list, padre: Optional["_Ambito"]):
        self.padre = padre
        # Referencia fuerte a cada modelo: mientras el ámbito viva, su id() no se recicla para otro objeto.
        self.modelos = {id(m): m for m in modelos if _con_ambito(m)}
        self.abierto = True
        self._mu = threading.Lock()
        self._uso: dict = {}

    def cubre(self, m) -> bool:
        return self.modelos.get(id(m)) is m

    def _anotar(self, mid: int, purpose: str, pt: int, ct: int) -> None:
        with self._mu:
            if not self.abierto:
                return
            u = self._uso.setdefault(mid, {"calls": 0, "input_tokens": 0, "output_tokens": 0, "by_purpose": {}})
            p = u["by_purpose"].setdefault(purpose, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            for d in (u, p):
                d["calls"] += 1
                d["input_tokens"] += pt
                d["output_tokens"] += ct

    def restart(self, models) -> None:
        with self._mu:
            for m in models:
                self._uso.pop(id(m), None)

    def totals(self, m) -> dict:
        """Mismo formato que ``usage_totals()`` del modelo, solo con lo de esta corrida."""
        with self._mu:
            u = self._uso.get(id(m))
            if u is None:
                return {"calls": 0, "input_tokens": 0, "output_tokens": 0, "by_purpose": {}}
            return {**{k: u[k] for k in _CLAVES}, "by_purpose": {p: dict(d) for p, d in u["by_purpose"].items()}}


def current_scope() -> Optional[_Ambito]:
    """Ámbito de la corrida en curso en este contexto (``None`` fuera de toda corrida)."""
    return _ACTUAL.get()


@contextmanager
def run_scope(*models) -> Iterator[_Ambito]:
    """Abre el ámbito de UNA corrida sobre ``models`` en el contexto actual. Anidable: lo de adentro también suma en
    el de afuera. Al salir, el ámbito queda cerrado (lo que llegue tarde no le suma)."""
    amb = _Ambito(distinct_usage_models(*models), _ACTUAL.get())
    marca = _ACTUAL.set(amb)
    with _MU:
        for mid in amb.modelos:
            _ABIERTOS.setdefault(mid, []).append(amb)
    try:
        yield amb
    finally:
        with amb._mu:
            amb.abierto = False
        with _MU:
            for mid in amb.modelos:
                lst = _ABIERTOS.get(mid, [])
                if amb in lst:
                    lst.remove(amb)
                if not lst:
                    _ABIERTOS.pop(mid, None)
        try:
            _ACTUAL.reset(marca)
        except ValueError:  # salida en otro contexto (no pasa con un ``with`` normal): el ámbito ya quedó cerrado
            pass


def _hoja(abiertos: list) -> Optional[_Ambito]:
    """El ámbito más interno si los abiertos forman UNA sola cadena (uno solo, o anidados); si no, ``None``."""
    for a in abiertos:
        cadena, p = set(), a.padre
        while p is not None:
            cadena.add(id(p))
            p = p.padre
        if all(b is a or id(b) in cadena for b in abiertos):
            return a
    return None


def record(model, entry: dict) -> None:
    """Anota una llamada de ``model`` (``entry``: purpose, prompt_tokens, completion_tokens) en su corrida. La llama el
    modelo DESPUÉS de anotarla en su log global. Nunca lanza."""
    try:
        mid, purpose = id(model), str(entry.get("purpose"))
        pt, ct = int(entry.get("prompt_tokens") or 0), int(entry.get("completion_tokens") or 0)
        a = _ACTUAL.get()
        if a is None:                    # hilo sin ámbito: solo si hay UNA corrida (o una cadena) posible
            with _MU:
                a = _hoja(list(_ABIERTOS.get(mid, ())))
        while a is not None:
            if a.cubre(model):
                a._anotar(mid, purpose, pt, ct)
            a = a.padre
    except Exception:  # noqa: BLE001 — la telemetría jamás debe tumbar una llamada real
        pass


def reset_models(models) -> None:
    """``reset_usage()`` de cada modelo (su log GLOBAL, como siempre; uno que falle no impide la corrida) y reinicio
    de lo que la corrida en curso lleva contado de esos modelos (el punto de partida del costo de la corrida)."""
    models = list(models)
    for m in models:
        try:
            m.reset_usage()
        except Exception:  # noqa: BLE001
            pass
    a = _ACTUAL.get()
    if a is not None:
        a.restart(models)


def totals_of(m) -> dict:
    """Uso de ``m`` en la corrida en curso (el ámbito más interno que lo cubre) o, fuera de toda corrida o sin el
    mecanismo, ``m.usage_totals()`` como siempre (puede lanzar lo que lance ese método)."""
    a = _ACTUAL.get()
    while a is not None:
        if a.cubre(m):
            return a.totals(m)
        a = a.padre
    return m.usage_totals()


def merge_usage(models: List) -> dict:
    """Suma el usage de varios modelos (enrutamiento por tarea) en un solo resumen por corrida."""
    total = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "by_purpose": {}}
    for m in models:
        try:
            u = totals_of(m)
        except Exception:  # noqa: BLE001
            continue
        for k in ("calls", "input_tokens", "output_tokens"):
            total[k] += u.get(k, 0)
        for p, d in u.get("by_purpose", {}).items():
            b = total["by_purpose"].setdefault(p, {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            for k in ("calls", "input_tokens", "output_tokens"):
                b[k] += d.get(k, 0)
    return total
