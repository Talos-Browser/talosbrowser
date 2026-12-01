"""Los callables públicos de `talos.__all__` están totalmente anotados.

El conteo vive en `bench/firmas_publicas.py` (mismo criterio): 162 de 186 antes de esta
tanda, 186 de 186 después. Si alguien agrega un callable público sin anotar, esta prueba dice cuál.
"""
from __future__ import annotations

import importlib.util
import pathlib

BENCH = pathlib.Path(__file__).resolve().parent.parent / "bench" / "firmas_publicas.py"


def _medir() -> dict:
    spec = importlib.util.spec_from_file_location("firmas_publicas", BENCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.medir()


def test_todos_los_callables_publicos_estan_anotados():
    r = _medir()
    assert r["total"] >= 180, r["total"]            # el recorrido sigue viendo la API completa
    assert r["faltan"] == [], f"sin anotar: {r['faltan']}"
