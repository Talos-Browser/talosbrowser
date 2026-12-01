"""¿Ayuda un mapa del sitio (``talos.survey``) a ``explore``? (ver ``docs/DISENO.md``).

Tres condiciones sobre los 9 portales sintéticos de ``bench/portales_agente.py`` (``observation="indexed"``):

    sin       explore sin manual (la línea base; mismo prompt de siempre: sus respuestas ya están en el memo)
    prompt    (a) el mapa va en el prompt de decisión
    inicio    (b) una llamada elige en el mapa la página de inicio y explore arranca ahí

Fases (cada una escribe en ``bench/llm_real/``; el LLM va solo por ``bench/llm_api.py``, razonamiento apagado, con las
respuestas memorizadas en ``memo_agente_<alias>.json`` como ``agente_receta.py``):

    mapear                              un survey por portal (sin modelo, 0 tokens) -> mapa_manuales.json
    resumir  --modelo qwen|mimo         el resumen con modelo de UN mapa (profundo), para medir su costo real
    explorar --modelo M --cond C --k 3  k exploraciones por portal; después, su receta R veces sin LLM (receta buena)
    reevaluar [--etiqueta E]            las recetas YA guardadas de ``explorar``, R veces sin LLM con el código de hoy:
                                        cuántas eran buenas y cuántas lo son ahora -> mapa_reevaluar<E>.json (0 tokens)
    resumen                             tablas con IC de Wilson al 95 % (y bootstrap para tokens y segundos)

Tope: 1,5 millones de tokens NUEVOS (llamadas reales al modelo, no las del memo) entre todas las corridas; la cuenta
vive en ``mapa_tokens.json``. Nunca se imprime ni se guarda una clave.

    PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/mapa_sitio.py explorar --modelo qwen --cond prompt
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))      # el talos de ESTE árbol, no uno instalado

import agente_receta as ar  # noqa: E402
from agente_receta import ModeloMemo, SALIDA, _config, _limpio, correr, pct, serie  # noqa: E402
from portales_agente import PORTALES, servir  # noqa: E402

from talos.recipe import Recipe  # noqa: E402
from talos.survey import SiteManual, survey  # noqa: E402

TOPE_NUEVOS = 1_500_000
CONDS = ("sin", "prompt", "inicio")
MANUALES = SALIDA / "mapa_manuales.json"
LIBRO = "mapa_tokens_{}.json"        # un libro por modelo: dos procesos en paralelo no se pisan
BASE = [p for p in PORTALES if p != "profundo"]


def _leer(ruta: Path, defecto):
    return json.loads(ruta.read_text(encoding="utf-8")) if ruta.exists() else defecto


def _libro_total() -> dict:
    return {a: _leer(SALIDA / LIBRO.format(a), {}).get("tokens", 0) for a in ("qwen", "mimo")}


def _libro_sumar(tin: int, tout: int, alias: str) -> int:
    ruta = SALIDA / LIBRO.format(alias)
    d = _leer(ruta, {})
    d["tokens"] = d.get("tokens", 0) + tin + tout
    ruta.write_text(json.dumps(d, indent=1), encoding="utf-8")
    return sum(_libro_total().values())


class ModeloTope(ModeloMemo):
    """``ModeloMemo`` que además cuenta los tokens NUEVOS (llamadas reales) y se detiene al pasar el tope."""

    def extract(self, content, schema, instruction=None):
        antes = len(self.real.usage_log)
        out = super().extract(content, schema, instruction)
        for u in self.real.usage_log[antes:]:
            total = _libro_sumar(u["prompt_tokens"], u["completion_tokens"], self.alias)
            if total > TOPE_NUEVOS:
                raise RuntimeError(f"tope de {TOPE_NUEVOS} tokens nuevos alcanzado")
        return out


def _cargar_manual(portal: str, puerto: int) -> SiteManual:
    txt = json.dumps(_leer(MANUALES, {})[portal]["manual"]).replace("127.0.0.1:PORT", f"127.0.0.1:{puerto}")
    return SiteManual.from_dict(json.loads(txt))


# ------------------------------------------------------------------------------------------------ mapear
def fase_mapear(args):
    prev = _leer(MANUALES, {})
    with servir() as sitio:
        for portal in args.portales or list(PORTALES):
            if portal in prev and not args.rehacer:
                continue
            cfgp = PORTALES[portal]
            tmp = Path(tempfile.mkdtemp(prefix="talos-mapa-"))
            t0 = time.time()
            m = survey(sitio.url(portal, "base"), config=_config(tmp), params={cfgp["param"]: cfgp["consultas"][0]},
                       submit_search=True)
            dt = time.time() - t0
            shutil.rmtree(tmp, ignore_errors=True)
            d = json.loads(json.dumps(m.to_dict()).replace(f"127.0.0.1:{sitio.puerto}", "127.0.0.1:PORT"))
            prev[portal] = {"manual": d, "segundos": round(dt, 1), "paginas": len(m.pages), "endpoints": len(m.endpoints),
                            "caracteres": len(m.to_prompt(4000)), "truncado": m.truncated}
            MANUALES.write_text(json.dumps(prev, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"mapear {portal}: {len(m.pages)} páginas, {len(m.endpoints)} endpoints, {dt:.0f}s, "
                  f"{prev[portal]['caracteres']} caracteres", flush=True)


# ------------------------------------------------------------------------------------------------ resumir
def fase_resumir(args):
    """El resumen escrito por el modelo de UN mapa: costo real en tokens y tiempo, y qué dice."""
    m = ModeloTope(args.modelo, observacion="indexed")
    destino = SALIDA / f"mapa_resumen_{args.modelo}.json"
    with servir() as sitio:
        manual = _cargar_manual("profundo", sitio.puerto)
        from talos.survey import _resumir
        m.reset()
        t0 = time.time()
        _resumir(manual, m)
        dt = time.time() - t0
    # ModeloMemo no expone usage_log: los tokens salen de su cuenta (también si la respuesta vino del memo)
    out = {"portal": "profundo", "segundos": round(dt, 1), "llamadas": m.llamadas, "tokens_entrada": m.tin,
           "tokens_salida": m.tout, "segundos_del_modelo": round(m.t_llm, 1), "resumen": manual.summary}
    destino.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"resumir {args.modelo}: {dt:.0f}s tokens={m.tin}+{m.tout}", flush=True)


# ------------------------------------------------------------------------------------------------ explorar
def fase_explorar(args):
    from talos.agent import explore
    alias, cond = args.modelo, args.cond
    m = ModeloTope(alias, observacion="indexed")
    destino = SALIDA / f"mapa_{alias}_{cond}_explorar{args.etiqueta}.json"
    prev = _leer(destino, {})
    with servir() as sitio:
        m.port = str(sitio.puerto)
        for portal in args.portales or list(PORTALES):
            cfgp = PORTALES[portal]
            q = cfgp["consultas"][0]
            params = {cfgp["param"]: q, **cfgp["extra"]}
            obj = cfgp["objetivo"].format(**params)
            manual = _cargar_manual(portal, sitio.puerto) if cond != "sin" else None
            for k in range(args.k):
                clave = f"{portal}#{k}"
                if clave in prev and not args.rehacer:
                    continue
                m.intento = k
                m.reset()
                tmp = Path(tempfile.mkdtemp(prefix="talos-mapa-"))
                t0 = time.time()
                kw = {"site_manual": manual, "manual_use": cond} if manual is not None else {}
                try:
                    r = explore(obj, sitio.url(portal, "base"), m, config=_config(tmp), params=params, max_steps=12,
                                observation="indexed", **kw)
                    err = ""
                except Exception as exc:  # noqa: BLE001
                    r, err = None, f"{type(exc).__name__}: {str(exc)[:160]}"
                    if "tope de" in err:
                        shutil.rmtree(tmp, ignore_errors=True)
                        raise
                dt = time.time() - t0
                shutil.rmtree(tmp, ignore_errors=True)
                reg = {"portal": portal, "intento": k, "cond": cond, "dt": round(dt, 1), "llamadas": m.llamadas,
                       "tin": m.tin, "tout": m.tout, "t_llm": round(m.t_llm, 1), "error_explore": err}
                if r is not None:
                    reg.update(ok=r.ok, nota=r.note, pasos=len(r.recipe.steps), campos=[f.name for f in r.recipe.fields],
                               receta=r.recipe.to_dict(),
                               inicio_elegido=next((t.get("elegida") for t in r.transcript if t.get("manual")), None))
                    reg["primera_corrida"] = _limpio(correr(sitio, r.recipe, portal, "base", q))
                    # receta buena: la receta, R veces sin LLM sobre el portal (consultas rotando), todas correctas
                    base = serie(sitio, r.recipe, portal, "base", args.R)
                    reg["base"] = [_limpio(x) for x in base]
                    reg["buena"] = all(x["clase"] == "correcto" for x in base)
                prev[clave] = reg
                destino.write_text(json.dumps(prev, ensure_ascii=False, indent=1), encoding="utf-8")
                print(f"{alias} {cond} {clave}: ok={reg.get('ok')} nota={reg.get('nota')!r} pasos={reg.get('pasos')} "
                      f"llamadas={m.llamadas} tokens={m.tin + m.tout} dt={dt:.0f}s buena={reg.get('buena')} "
                      f"ini={reg.get('inicio_elegido') and reg['inicio_elegido'].split('/', 3)[-1]}", flush=True)


def fase_reevaluar(args):
    """Vuelve a correr sin LLM las recetas guardadas por ``explorar`` (las de los dos modelos y las tres condiciones)
    con el código de este árbol: un arreglo del runner se mide sin volver a explorar ni gastar tokens."""
    destino = SALIDA / f"mapa_reevaluar{args.etiqueta}.json"
    out = _leer(destino, {})
    with servir() as sitio:
        for alias in ([args.modelo] if args.modelo else ["qwen", "mimo"]):
            for cond in CONDS:
                for clave, reg in _leer(SALIDA / f"mapa_{alias}_{cond}_explorar.json", {}).items():
                    k = f"{alias}/{cond}/{clave}"
                    if (k in out and not args.rehacer) or "receta" not in reg:
                        continue
                    base = serie(sitio, Recipe.from_dict(reg["receta"]), reg["portal"], "base", args.R)
                    clases: dict = {}
                    for x in base:
                        clases[x["clase"]] = clases.get(x["clase"], 0) + 1
                    out[k] = {"portal": reg["portal"], "antes": bool(reg.get("buena")),
                              "ahora": all(x["clase"] == "correcto" for x in base), "clases": clases}
                    destino.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
                    print(k, "antes", out[k]["antes"], "ahora", out[k]["ahora"], clases, flush=True)
    for alias in ("qwen", "mimo"):
        por: dict = {}
        for k, v in out.items():
            if k.startswith(alias + "/"):
                c = por.setdefault(v["portal"], [0, 0, 0])
                c[0], c[1], c[2] = c[0] + v["antes"], c[1] + v["ahora"], c[2] + 1
        if por:
            a, b, n = (sum(c[i] for c in por.values()) for i in range(3))
            print(f"{alias}: antes {pct(a, n)}, ahora {pct(b, n)} · "
                  + " ".join(f"{p} {x}->{y}/{m}" for p, (x, y, m) in sorted(por.items())))


# ------------------------------------------------------------------------------------------------ resumen
def _ic_media(xs, n=4000, semilla=7):
    """Media con IC bootstrap percentil al 95 %."""
    if not xs:
        return None
    rnd = random.Random(semilla)
    ms = sorted(sum(rnd.choice(xs) for _ in xs) / len(xs) for _ in range(n))
    return sum(xs) / len(xs), ms[int(0.025 * n)], ms[int(0.975 * n)]


def _fmt(t, ent=True):
    if t is None:
        return "n/a"
    f = (lambda v: f"{v:,.0f}".replace(",", ".")) if ent else (lambda v: f"{v:.0f}")
    return f"{f(t[0])} [{f(t[1])}-{f(t[2])}]"


def _seg(r) -> float:
    """Segundos de una exploración. Las del «sin mapa» de los 8 portales viejos salieron del memo (el reloj no incluye
    la espera del modelo): se les suma la latencia que el memo guardó, para comparar con las que sí llamaron."""
    return r["dt"] + (r["t_llm"] if r["cond"] == "sin" and r["portal"] in BASE else 0.0)


def _datos(alias):
    out = {}
    for c in CONDS:
        d = {}
        for p in sorted(SALIDA.glob(f"mapa_{alias}_{c}_explorar*.json")):
            d.update(_leer(p, {}))
        out[c] = d
    return out


def fase_resumen(args):
    man = _leer(MANUALES, {})
    if man:
        print("\n## Costo del mapa (sin modelo, 0 tokens)\n")
        print("| Portal | páginas | endpoints | caracteres en el prompt | segundos | recorrido parcial |")
        print("|---|---|---|---|---|---|")
        for p, d in man.items():
            print(f"| {p} | {d['paginas']} | {d['endpoints']} | {d['caracteres']} | {d['segundos']} | {d['truncado']} |")
        print(f"\nTotal: {sum(d['segundos'] for d in man.values()):.0f} s para los {len(man)} portales.")
    for alias in ([args.modelo] if args.modelo else ["qwen", "mimo"]):
        datos = _datos(alias)
        if not any(datos.values()):
            continue
        print(f"\n## {alias}: explore con `observation=\"indexed\"`, k = 3 por portal\n")
        for etiqueta, portales in (("los 8 portales de siempre", BASE),
                                   ("los 7 sin `iframe` (donde el mapa cambia el problema)",
                                    [x for x in BASE if x != "iframe"]), ("`profundo`", ["profundo"]),
                                   ("los 9", list(PORTALES))):
            print(f"\n### {etiqueta}\n")
            print("| Condición | n | llegó | ok (campo anclado) | 1a corrida correcta | receta buena (R/R) | pasos | "
                  "tokens por explore (media [IC]) | segundos por explore (media [IC]) |")
            print("|---|---|---|---|---|---|---|---|---|")
            for c in CONDS:
                rs = [r for r in datos[c].values() if r["portal"] in portales and "receta" in r]
                allr = [r for r in datos[c].values() if r["portal"] in portales]
                if not allr:
                    print(f"| {c} | 0 | - | - | - | - | - | - | - |")
                    continue
                n = len(allr)
                lleg = sum(1 for r in allr if r.get("nota") == "arrived")
                ok = sum(1 for r in allr if r.get("ok"))
                c1 = sum(1 for r in allr if r.get("primera_corrida", {}).get("clase") == "correcto")
                bu = sum(1 for r in allr if r.get("buena"))
                pasos = sum(r.get("pasos") or 0 for r in rs) / max(len(rs), 1)
                toks = _ic_media([r["tin"] + r["tout"] for r in allr])
                segs = _ic_media([_seg(r) for r in allr])
                print(f"| {c} | {n} | {pct(lleg, n)} | {pct(ok, n)} | {pct(c1, n)} | {pct(bu, n)} | {pasos:.1f} | "
                      f"{_fmt(toks)} | {_fmt(segs, False)} |")
        # por portal: receta buena y tokens
        print("\n### Por portal (receta buena / ok / tokens medios)\n")
        print("| Portal | " + " | ".join(CONDS) + " |")
        print("|---|" + "---|" * len(CONDS))
        for p in PORTALES:
            celdas = []
            for c in CONDS:
                rs = [r for r in datos[c].values() if r["portal"] == p]
                if not rs:
                    celdas.append("-")
                    continue
                celdas.append(f"{sum(1 for r in rs if r.get('buena'))}/{len(rs)} buena, {sum(1 for r in rs if r.get('ok'))}/"
                              f"{len(rs)} ok, {sum(r['tin'] + r['tout'] for r in rs) // len(rs)} tok")
            print(f"| {p} | " + " | ".join(celdas) + " |")
        ini = [r for r in datos["inicio"].values() if r["portal"] == "profundo"]
        if ini:
            print("\nPágina de inicio elegida en `profundo`: " + ", ".join(
                (r.get("inicio_elegido") or "ninguna").split("/", 3)[-1] or "(inicio)" for r in ini))
    nuevos = {k: v for k, v in _libro_total().items() if v}
    if nuevos:
        print(f"\nTokens nuevos gastados (llamadas reales, sin contar el memo): {sum(nuevos.values())} "
              f"({', '.join(f'{k} {v}' for k, v in nuevos.items())}); tope {TOPE_NUEVOS}.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("fase", choices=["mapear", "resumir", "explorar", "reevaluar", "resumen"])
    ap.add_argument("--modelo", choices=["qwen", "mimo"])
    ap.add_argument("--cond", choices=CONDS, default="sin")
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--R", type=int, default=5, help="repeticiones sin LLM de cada receta (receta buena)")
    ap.add_argument("--portales", nargs="*")
    ap.add_argument("--rehacer", action="store_true")
    ap.add_argument("--etiqueta", default="")
    a = ap.parse_args()
    {"mapear": fase_mapear, "resumir": fase_resumir, "explorar": fase_explorar, "reevaluar": fase_reevaluar,
     "resumen": fase_resumen}[a.fase](a)


if __name__ == "__main__":
    main()
