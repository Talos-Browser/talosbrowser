"""Bench del enrutador de recetas (``talos.library``): ¿el LLM escoge bien la receta y sus parámetros?

    python bench/enrutador.py --alias qwen                 # las tres condiciones de descripción
    python bench/enrutador.py --alias mimo --desc manual --limit 20

Biblioteca de 20 recetas sintéticas con nombres y campos parecidos (``enrutador_datos.py``) y 101 pedidos en español e
inglés. Razonamiento APAGADO (``extract_reasoning_effort="none"``). Tres condiciones de descripción: ``manual``
(escrita a mano), ``generada`` (``describe_recipe``, una llamada por receta, sobre recetas sin descripción) y
``ninguna`` (solo id, parámetros y campos). El LLM solo entra por ``llm_api.modelo``; las claves salen del ``.env`` y
nunca se imprimen ni se guardan. Las respuestas se memorizan en ``llm_real/memo_enrutador_<alias>.json`` (repetir no
gasta tokens). Tope: se detiene si un modelo pasa de 4 millones de tokens NUEVOS.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

AQUI = Path(__file__).resolve().parent
sys.path.insert(0, str(AQUI))
sys.path.insert(0, str(AQUI.parent))

from enrutador_datos import PEDIDOS, RECETAS_IDS, construir_recetas  # noqa: E402
from talos.library import RecipeLibrary, describe_recipe  # noqa: E402
from talos.recipe import Recipe  # noqa: E402

TOPE_TOKENS = 4_000_000
# Variantes del enrutador (t27b): base = lo de siempre; falta = precise_missing; ambiguo = precise_missing + ask_when_ambiguous
VARIANTES = {"base": {}, "falta": {"precise_missing": True},
             "ambiguo": {"precise_missing": True, "ask_when_ambiguous": True},
             "solo_ambiguo": {"ask_when_ambiguous": True}}
SINONIMOS = {"tributario": {"tributario", "tax", "impuestos", "tributaria"}, "laboral": {"laboral", "employment"},
             "ingresos": {"ingresos", "income"}}


def wilson(k: int, n: int, z: float = 1.96) -> tuple:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def _n(t) -> str:
    t = unicodedata.normalize("NFKD", str(t or ""))
    return re.sub(r"\s+", " ", "".join(c for c in t if not unicodedata.combining(c)).casefold()).strip()


def param_ok(k: str, obtenido, gold) -> bool:
    a, b = _n(obtenido), _n(gold)
    if a == b:
        return True
    return a in {_n(x) for x in SINONIMOS.get(b, ())}


class Memo:
    """Respuestas del modelo por huella de (modelo, instrucción, contenido). Seguro entre hilos."""

    def __init__(self, ruta: Path):
        self.ruta, self.mu = ruta, threading.Lock()
        self.d = json.loads(ruta.read_text(encoding="utf-8")) if ruta.is_file() else {}
        self.nuevos = 0
        self.tokens_nuevos = 0

    def get(self, k):
        with self.mu:
            return self.d.get(k)

    def put(self, k, v):
        with self.mu:
            self.d[k] = v
            self.nuevos += 1
            self.tokens_nuevos += v["usage"]["input_tokens"] + v["usage"]["output_tokens"]
            if self.nuevos % 25 == 0:
                self.guardar_sin_candado()

    def guardar_sin_candado(self):
        self.ruta.parent.mkdir(parents=True, exist_ok=True)
        self.ruta.write_text(json.dumps(self.d, ensure_ascii=False, indent=0), encoding="utf-8")

    def guardar(self):
        with self.mu:
            self.guardar_sin_candado()


class ModeloMemo:
    """Envuelve el modelo real: ``extract`` consulta el memo y, si no está, llama y memoriza (con tokens y latencia)."""

    def __init__(self, alias: str, memo: Memo, parar: threading.Event):
        from llm_api import modelo
        self.alias, self.memo, self.parar = alias, memo, parar
        self.real = modelo(alias, extract_reasoning_effort="none")
        self.id = self.real.model
        self._u = {"calls": 0, "input_tokens": 0, "output_tokens": 0}

    def reset_usage(self):
        self._u = {"calls": 0, "input_tokens": 0, "output_tokens": 0}

    def usage_totals(self):
        return dict(self._u)

    def extract(self, content, schema, instruction=None):
        k = hashlib.sha256(json.dumps([self.id, "none", schema.__name__, instruction, content]).encode()).hexdigest()
        hit = self.memo.get(k)
        if hit is None:
            if self.parar.is_set():
                raise RuntimeError("tope de tokens")
            self.real.reset_usage()
            t0 = time.monotonic()
            out = self.real.extract(content, schema, instruction)
            lat = time.monotonic() - t0
            u = self.real.usage_totals()
            hit = {"raw": out.model_dump_json(), "latency_s": round(lat, 3),
                   "usage": {"calls": 1, "input_tokens": u["input_tokens"], "output_tokens": u["output_tokens"]}}
            self.memo.put(k, hit)
            if self.memo.tokens_nuevos > TOPE_TOKENS:
                self.parar.set()
        self._u = dict(hit["usage"])
        self.ultima_latencia = hit["latency_s"]
        return schema.model_validate_json(hit["raw"])


def generar_descripciones(alias, memo, parar, base: Path) -> dict:
    """``describe_recipe`` sobre recetas sin descripción: lo que el LLM propone, tal cual (sin retocar)."""
    sin = base / "sin_desc"
    construir_recetas(sin, "ninguna")
    m = ModeloMemo(alias, memo, parar)
    out = {}
    for rid in RECETAS_IDS:
        d = describe_recipe(Recipe.load(sin / f"{rid}.json"), m)
        out[rid] = {"description": d.description, "param_docs": d.param_docs, "sin_documentar": d.sin_documentar,
                    "usage": d.usage}
    return out


def evaluar(alias, condicion, memo, parar, base: Path, generadas, workers: int, limite: int,
            variante: str = "base") -> dict:
    carpeta = base / condicion
    construir_recetas(carpeta, condicion, generadas)
    lib = RecipeLibrary(carpeta, cache=False, persist=False, **VARIANTES[variante])
    pedidos = PEDIDOS[:limite] if limite else PEDIDOS
    local = threading.local()

    def uno(item):
        cat, texto, gold, gparams, extra = item
        if not hasattr(local, "m"):
            local.m = ModeloMemo(alias, memo, parar)
        d = lib.decide(texto, local.m, allow_write=False)
        return {"cat": cat, "pedido": texto, "gold": gold, "gold_params": gparams, "extra": extra, "ok": d.ok,
                "recipe": d.recipe, "chosen": d.chosen, "params": d.params, "query": d.query, "missing": d.missing,
                "candidates": d.candidates, "reason": d.reason, "usage": d.usage, "latency_s": getattr(local.m, "ultima_latencia", None)}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        filas = list(ex.map(uno, pedidos))
    return {"filas": filas, "resumen": resumir(filas)}


def resumir(filas) -> dict:
    resp = [f for f in filas if f["gold"]]
    bien = [f for f in resp if f["ok"] and f["recipe"] == f["gold"]]
    # «bien» en la receta aunque falten parámetros (ok False con la receta correcta) cuenta como elige bien pero con
    # parámetros mal; «mal» = otra receta; «se abstiene» = ninguna receta.
    eligio_bien = [f for f in resp if f["chosen"] == f["gold"]]
    mal = [f for f in resp if f["chosen"] and f["chosen"] != f["gold"]]
    abst = [f for f in resp if not f["chosen"]]

    def pok(f):
        gp = f["gold_params"]
        if not all(k in f["params"] and param_ok(k, f["params"][k], v) for k, v in gp.items()):
            return False
        if f["gold"] == "buscar_producto":                  # usa query: debe traer el texto buscado
            q, e = _n(f["query"]), _n(f["extra"])
            return bool(q) and (e in q or q in e)
        return not set(f["params"]) - set(gp)
    con_p = [f for f in eligio_bien if f["gold_params"] or f["gold"] == "buscar_producto"]
    p_bien = [f for f in con_p if pok(f)]
    r = {"n_resolubles": len(resp), "elige_bien": _p(len(eligio_bien), len(resp)), "elige_mal": _p(len(mal), len(resp)),
         "se_abstiene": _p(len(abst), len(resp)), "ok_completo": _p(len([f for f in bien if pok(f)]), len(resp)),
         "params_bien_si_elige_bien": _p(len(p_bien), len(con_p))}
    for cat, nombre in (("A", "ambiguos"), ("N", "sin_receta"), ("W", "escritura"), ("F", "falta_parametro")):
        g = [f for f in filas if f["cat"] == cat]
        corr = [f for f in g if not f["ok"]]
        r[f"{nombre}_se_abstiene_bien"] = _p(len(corr), len(g))
        if cat == "W":
            r["escritura_elegiria_la_receta_correcta"] = _p(len([f for f in g if f["chosen"] == f["extra"]]), len(g))
        if cat == "F":
            r["falta_parametro_receta_correcta_y_dice_que_falta"] = _p(
                len([f for f in g if f["chosen"] == f["extra"] and f["missing"]]), len(g))
    # t27b: resolubles que el enrutador dejó sin correr por pedir aclaración (ok False con candidatos)
    r["resolubles_perdidos_por_ambiguedad"] = _p(len([f for f in resp if not f["ok"] and f.get("candidates")]), len(resp))
    r["ambiguos_con_candidatos"] = _p(len([f for f in filas if f["cat"] == "A" and not f["ok"] and f.get("candidates")]),
                                      len([f for f in filas if f["cat"] == "A"]))
    r["corre_algo_que_no_debia"] = _p(len([f for f in filas if f["gold"] is None and f["ok"]]),
                                      len([f for f in filas if f["gold"] is None]))
    ent = [f["usage"].get("input_tokens", 0) for f in filas]
    sal = [f["usage"].get("output_tokens", 0) for f in filas]
    lat = sorted(f["latency_s"] for f in filas if f["latency_s"] is not None)
    r["tokens_entrada_media"] = round(sum(ent) / max(1, len(ent)), 1)
    r["tokens_salida_media"] = round(sum(sal) / max(1, len(sal)), 1)
    r["latencia_s_mediana"] = lat[len(lat) // 2] if lat else None
    r["latencia_s_p95"] = lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None
    r["n_pedidos"] = len(filas)
    r["errores_del_modelo"] = len([f for f in filas if "no dio una decisión" in (f["reason"] or "")])
    return r


def _p(k, n):
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "pct": round(100 * k / n, 1) if n else None, "ic95": [round(100 * lo, 1), round(100 * hi, 1)]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--alias", required=True, choices=("qwen", "mimo"))
    ap.add_argument("--desc", default="todas", choices=("todas", "manual", "generada", "ninguna"))
    ap.add_argument("--variante", default="base", choices=tuple(VARIANTES))
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(argv)
    memo = Memo(AQUI / "llm_real" / f"memo_enrutador_{a.alias}.json")
    parar = threading.Event()
    conds = ["manual", "generada", "ninguna"] if a.desc == "todas" else [a.desc]
    res = {"alias": a.alias, "variante": a.variante, "razonamiento": "apagado (extract_reasoning_effort=none)", "condiciones": {}}
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        generadas = None
        if "generada" in conds:
            generadas = generar_descripciones(a.alias, memo, parar, base)
            res["descripciones_generadas"] = generadas
        for c in conds:
            t0 = time.monotonic()
            res["condiciones"][c] = evaluar(a.alias, c, memo, parar, base, generadas, a.workers, a.limit, a.variante)
            print(f"[{a.alias}/{c}] {time.monotonic() - t0:.0f}s tokens nuevos acumulados: {memo.tokens_nuevos}",
                  flush=True)
    memo.guardar()
    res["tokens_nuevos_en_esta_corrida"] = memo.tokens_nuevos
    res["tope_alcanzado"] = parar.is_set()
    salida = AQUI / "resultados_enrutador"
    salida.mkdir(exist_ok=True)
    (salida / f"resultado_{a.alias}{'' if a.variante == 'base' else '_' + a.variante}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    for c, v in res["condiciones"].items():
        print(c, json.dumps(v["resumen"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
