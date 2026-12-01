"""Medición de ``Config.heal_fingerprint_lists`` (huella de listas y grupos) sobre el portal «paginada» y los demás.

Sin LLM (0 tokens): usa las recetas ya grabadas en ``bench/llm_real/`` (las de campos ``many`` del portal «paginada» y la
grabada con ``agente_receta.py grabar``). Cada receta: una corrida de aprendizaje en la base con la huella de listas
(deja la receta con huellas) y luego R corridas por variante con ``heal_fingerprint_lists`` apagado y encendido
(``heal_fingerprint`` encendido en las dos, que es el defecto). Cuenta correctas / «otro dato» / abstenciones con IC de
Wilson al 95 %. ``otros`` repite lo mismo con una corrida corta en los demás portales para mostrar que no cambian.

    PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/agente_listas.py paginada --R 10
    PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/agente_listas.py otros --R 2
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))      # talos del árbol donde está el banco

import agente_receta as ar  # noqa: E402
from portales_agente import PORTALES, VARIANTES, servir  # noqa: E402

from talos.recipe import Recipe  # noqa: E402

SALIDA = ar.SALIDA

# (archivo, clave) de las recetas de «paginada» con campos de lista (many); la grabada es de un campo escalar
FUENTES_PAGINADA = [
    ("agente_mimo_indexed_basic_explorar.json", "paginada#0"),
    ("agente_mimo_indexed_ctx_explorar.json", "paginada#0"),
    ("agente_mimo_rica_explorar.json", "paginada#0"),
    ("agente_qwen_indexed_basic_explorar.json", "paginada#1"),
    ("agente_grabar.json", "paginada"),
]


def _receta(archivo: str, clave: str) -> Recipe:
    d = json.loads((SALIDA / archivo).read_text(encoding="utf-8"))
    return Recipe.from_dict(d[clave]["receta"])


def _serie(sitio, receta, portal, variante, R, listas):
    qs = PORTALES[portal]["consultas"]
    return [ar._limpio(ar.correr(sitio, receta, portal, variante, qs[i % len(qs)], fp=True, listas=listas))
            for i in range(R)]


def medir(sitio, receta: Recipe, portal: str, R: int, variantes) -> dict:
    q0 = PORTALES[portal]["consultas"][0]
    out: dict = {"base": _serie(sitio, receta, portal, "base", R, False)}
    out["buena"] = all(r["clase"] == "correcto" for r in out["base"])
    if not out["buena"]:
        return out
    # aprendizaje: una corrida en la base con las huellas de listas -> la receta que las lleva (updated_recipe)
    ap = ar.correr(sitio, receta, portal, "base", q0, fp=True, listas=True)
    rfp = ap["_updated"] or receta
    out["campos_con_huella"] = sum(1 for f in rfp.fields if f.fingerprint)
    for v in variantes:
        out[f"{v}:off"] = _serie(sitio, rfp, portal, v, R, False)
        out[f"{v}:on"] = _serie(sitio, rfp, portal, v, R, True)
    return out


def fase_paginada(args):
    destino = SALIDA / f"listas_paginada{args.etiqueta}.json"
    prev = json.loads(destino.read_text(encoding="utf-8")) if destino.exists() else {}
    with servir() as sitio:
        for archivo, clave in FUENTES_PAGINADA:
            k = f"{archivo}:{clave}"
            if k in prev:
                continue
            t0 = time.time()
            prev[k] = medir(sitio, _receta(archivo, clave), "paginada", args.R, VARIANTES[1:])
            destino.write_text(json.dumps(prev, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"{k}: buena={prev[k]['buena']} huellas={prev[k].get('campos_con_huella')} ({time.time() - t0:.0f}s)",
                  flush=True)


def fase_otros(args):
    """Los demás portales con las recetas grabadas: corrida corta, flag apagado y encendido."""
    destino = SALIDA / f"listas_otros{args.etiqueta}.json"
    d = json.loads((SALIDA / "agente_grabar.json").read_text(encoding="utf-8"))
    prev = json.loads(destino.read_text(encoding="utf-8")) if destino.exists() else {}
    with servir() as sitio:
        for portal, reg in d.items():
            if portal in prev or portal == "paginada" or "receta" not in reg or not reg.get("buena"):
                continue
            t0 = time.time()
            prev[portal] = medir(sitio, Recipe.from_dict(reg["receta"]), portal, args.R, ("ids", "textos"))
            destino.write_text(json.dumps(prev, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"{portal}: buena={prev[portal]['buena']} ({time.time() - t0:.0f}s)", flush=True)


def _cuenta(rs):
    n = len(rs)
    return (sum(r["clase"] == "correcto" for r in rs), sum(r["clase"] == "otro" for r in rs),
            sum(r["clase"] == "abstiene" for r in rs), n)


def _celda(rs):
    c, o, a, n = _cuenta(rs)
    lo, hi = ar.wilson(c, n)
    return f"{c}/{n} correctas ({100 * c / n:.0f} % [{100 * lo:.0f}-{100 * hi:.0f}]), {o} otro dato, {a} abstenciones"


def fase_resumen(args):
    for nombre in ("listas_paginada", "listas_otros"):
        p = SALIDA / f"{nombre}{args.etiqueta}.json"
        if not p.exists():
            continue
        d = json.loads(p.read_text(encoding="utf-8"))
        print(f"\n== {nombre}")
        tot: dict = {}
        for k, reg in d.items():
            print(f"{k}: buena={reg.get('buena')} huellas={reg.get('campos_con_huella')}")
            for c, rs in reg.items():
                if ":" in c and isinstance(rs, list):
                    tot.setdefault(c, []).extend(rs)
        for c in sorted(tot):
            print(f"  {c:16s} {_celda(tot[c])}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("fase", choices=["paginada", "otros", "resumen"])
    ap.add_argument("--R", type=int, default=10)
    ap.add_argument("--etiqueta", default="")
    a = ap.parse_args()
    {"paginada": fase_paginada, "otros": fase_otros, "resumen": fase_resumen}[a.fase](a)


if __name__ == "__main__":
    main()
