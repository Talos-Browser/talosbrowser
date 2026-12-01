"""Cuenta los callables públicos de ``talos.__all__`` con parámetros y retorno anotados.

Un «callable público» es cada función de ``talos.__all__`` y, de cada clase, su ``__init__`` y sus métodos públicos
definidos en ella (sin los heredados, sin propiedades). Está «totalmente anotado» si todos sus parámetros (menos
``self``/``cls``) y el retorno llevan anotación; un ``__init__`` no necesita retorno.

    python bench/firmas_publicas.py           # cifra y lista de los que faltan
    python bench/firmas_publicas.py --json    # {"total": n, "anotados": n, "faltan": [...]}
"""
from __future__ import annotations

import inspect
import json
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))


def _completo(fn, es_init: bool) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True                                   # builtin o extensión: no se mide
    for i, (nombre, p) in enumerate(sig.parameters.items()):
        if i == 0 and nombre in ("self", "cls"):
            continue
        if p.annotation is inspect.Parameter.empty:
            return False
    return es_init or sig.return_annotation is not inspect.Signature.empty


def callables_publicos():
    import talos
    for nombre in talos.__all__:
        obj = getattr(talos, nombre, None)
        if inspect.isclass(obj):
            for k, v in vars(obj).items():
                if k.startswith("_") and k != "__init__":
                    continue
                if isinstance(v, (classmethod, staticmethod)):
                    v = v.__func__
                if inspect.isfunction(v):
                    yield f"{nombre}.{k}", v, k == "__init__"
        elif inspect.isfunction(obj):
            yield nombre, obj, False


def medir() -> dict:
    todos = list(callables_publicos())
    faltan = sorted(n for n, fn, ini in todos if not _completo(fn, ini))
    return {"total": len(todos), "anotados": len(todos) - len(faltan), "faltan": faltan}


if __name__ == "__main__":
    r = medir()
    if "--json" in sys.argv:
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        print(f"{r['anotados']} de {r['total']} ({100 * r['anotados'] // max(1, r['total'])} %) totalmente anotados")
        for n in r["faltan"]:
            print("  falta:", n)
