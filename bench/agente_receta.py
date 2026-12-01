"""Banco «compilar una vez, repetir muchas»: ``explore`` y ``record`` de punta a punta con LLM real.

Fases (cada una escribe un JSON en ``bench/llm_real/``; ver ``docs/DISENO.md``):

    explorar  --modelo qwen|mimo --k 3      el agente explora cada portal k veces y emite una receta; se corre UNA vez
                                            (como lo haría un agente en cada paso) y se guardan pasos, tokens y tiempo.
    repetir   --modelo qwen|mimo --R 10     cada receta, R veces sobre el portal (consultas rotando) y, si fue buena,
                                            sobre cada variante «el sitio cambió», con el healing por defecto y con
                                            ``heal_fingerprint``. Sin LLM: 0 tokens.
    grabar    --R 10                        ``record`` automatizado (Playwright hace las acciones y los ALT+clic) y
                                            luego lo mismo que ``repetir``. Sin LLM.
    resumen   [--modelo ...]                tablas con IC de Wilson al 95 %.

El LLM va solo por ``bench/llm_api.py`` con el razonamiento APAGADO. Las respuestas se
memorizan en ``bench/llm_real/memo_agente_<alias>.json`` (repetir sin costo); la clave del memo incluye el número de
intento, así que los k intentos son muestras distintas. Tope: se detiene si un modelo pasa de 8 M tokens en total.

    PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/agente_receta.py explorar --modelo qwen --k 3
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from portales_agente import CONSULTAS, PORTALES, USUARIO, CLAVE, VARIANTES, clasificar, puro, servir  # noqa: E402

from talos import Talos  # noqa: E402
from talos.config import Config, Headless  # noqa: E402
from talos.recipe import Recipe  # noqa: E402

SALIDA = Path(__file__).resolve().parent / "llm_real"
TOPE_TOKENS = 8_000_000
CONDICION = "razonamiento=none"


# ------------------------------------------------------------------------------------------------ utilidades
def _c(args) -> str:
    obs = getattr(args, "observacion", None)
    return f"_{obs}" if obs else ("_rica" if getattr(args, "rica", False) else "")


def _todos(patron: str) -> dict:
    """Une los JSON de varios procesos en paralelo (cada uno con su ``--etiqueta``)."""
    out: dict = {}
    for p in sorted(SALIDA.glob(patron)):
        out.update(json.loads(p.read_text(encoding="utf-8")))
    return out


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def pct(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{100 * k / n:.0f} % [{100 * lo:.0f}-{100 * hi:.0f}] ({k}/{n})" if n else "n/a"


def _port(texto: str) -> str:
    return re.sub(r"127\.0\.0\.1:\d+", "127.0.0.1:PORT", texto)


def _config(tmp: Path, fp: bool = False, listas: bool = False) -> Config:
    return Config(headless=Headless.NEW, storage_dir=tmp / "perfiles", evidence_dir=tmp / "evidencia",
                  heal_fingerprint=fp, heal_fingerprint_lists=listas, reuse_driver=True)


# ------------------------------------------------------------------------------------------------ modelo con memo
class ModeloMemo:
    """Envuelve ``OpenAICompatModel``: memoriza respuestas (clave: intento + esquema + instrucción + contenido sin
    el puerto) y cuenta llamadas, tokens y tiempo del modelo por exploración. Nunca guarda ni imprime la clave API."""

    def __init__(self, alias: str, rica: bool = False, observacion: str = ""):
        from llm_api import modelo
        self.alias = alias
        self.cond = CONDICION + ("|observacion rica" if rica else "") + (f"|observacion {observacion}" if observacion else "")
        # temperatura 0.3: sin ella los k intentos con el mismo prompt serían copias. Razonamiento apagado.
        self.real = modelo(alias, extract_reasoning_effort="none", temperature=0.3)
        self.ruta = SALIDA / f"memo_agente_{alias}.json"
        self.memo = json.loads(self.ruta.read_text(encoding="utf-8")) if self.ruta.exists() else {}
        self.intento = 0
        self.port = "0"
        self.reset()

    def reset(self):
        self.llamadas = self.tin = self.tout = 0
        self.t_llm = 0.0
        self.reales = 0

    def tokens_totales(self) -> int:
        return sum(e["tin"] + e["tout"] for e in self.memo.values())

    def extract(self, content, schema, instruction=None):
        crudo = f"{self.cond}|{self.intento}|{schema.__name__}|{instruction}|{_port(content)}"
        clave = hashlib.sha256(crudo.encode()).hexdigest()
        e = self.memo.get(clave)
        if e is None:
            if self.tokens_totales() > TOPE_TOKENS:
                raise RuntimeError(f"tope de {TOPE_TOKENS} tokens alcanzado con {self.alias}")
            n0 = len(self.real.usage_log)
            t0 = time.time()
            r = self.real.extract(content, schema, instruction)
            dt = time.time() - t0
            u = self.real.usage_log[n0:] or [{"prompt_tokens": 0, "completion_tokens": 0}]
            e = {"resp": _port(r.model_dump_json()), "tin": sum(x["prompt_tokens"] for x in u),
                 "tout": sum(x["completion_tokens"] for x in u), "dt": round(dt, 2), "cond": self.cond,
                 "intento": self.intento}
            self.memo[clave] = e
            try:        # otro proceso del mismo modelo pudo añadir entradas: se mezclan, no se pisan
                self.memo = {**json.loads(self.ruta.read_text(encoding="utf-8")), **self.memo}
            except (OSError, ValueError):
                pass
            self.ruta.write_text(json.dumps(self.memo, ensure_ascii=False), encoding="utf-8")
            self.reales += 1
        self.llamadas += 1
        self.tin += e["tin"]
        self.tout += e["tout"]
        self.t_llm += e["dt"]
        return schema.model_validate_json(e["resp"].replace("127.0.0.1:PORT", f"127.0.0.1:{self.port}"))


# ------------------------------------------------------------------------------------------------ correr una receta
def _reubicar(receta: Recipe, sitio, portal: str, variante: str) -> Recipe:
    """La misma receta contra otra variante del sitio (y otro puerto): cambia solo el prefijo de la URL."""
    txt = receta.to_json()
    txt = re.sub(r"http://127\.0\.0\.1:\d+/[a-z]+/", f"http://127.0.0.1:{sitio.puerto}/{variante}/", txt)
    return Recipe.from_json(txt)


def correr(sitio, receta: Recipe, portal: str, variante: str, consulta: str, fp: bool = False, modelo=None,
           listas: bool = False):
    cfg = PORTALES[portal]
    tmp = Path(tempfile.mkdtemp(prefix="talos-agente-"))
    try:
        rec = _reubicar(receta, sitio, portal, variante)
        talos = Talos(model=modelo, config=_config(tmp, fp, listas), capture_evidence=False)
        params = {cfg["param"]: consulta, **cfg["extra"]}
        t0 = time.time()
        res = talos.run_recipe(rec, query=consulta, params=params)
        dt = time.time() - t0
        return {"consulta": consulta, "variante": variante, "ok": bool(res.ok), "dt": round(dt, 2),
                "clase": clasificar(res.data, portal, consulta), "puro": puro(res.data, portal, consulta),
                "campos": len(res.data or {}), "error": (res.error or "")[:120], "_updated": res.updated_recipe}
    except Exception as exc:  # noqa: BLE001
        return {"consulta": consulta, "variante": variante, "ok": False, "dt": 0.0, "clase": "abstiene", "puro": False,
                "campos": 0, "error": f"EXC {type(exc).__name__}: {str(exc)[:100]}", "_updated": None}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _limpio(r: dict) -> dict:
    return {k: v for k, v in r.items() if not k.startswith("_")}


def serie(sitio, receta, portal, variante, R, fp=False):
    qs = PORTALES[portal]["consultas"]
    return [correr(sitio, receta, portal, variante, qs[i % len(qs)], fp) for i in range(R)]


def evaluar_receta(sitio, receta: Recipe, portal: str, R: int, variantes=VARIANTES[1:], modelo=None) -> dict:
    """Con ``modelo``: UNA corrida de aprendizaje (la escalera usa el LLM y aprende selectores; ``updated_recipe``).
    Después, sin LLM: base R veces; si la receta es buena (todas correctas) -> cada variante R veces con healing por
    defecto y con huellas."""
    out: dict = {}
    if modelo is not None:
        modelo.reset()
        q0 = PORTALES[portal]["consultas"][0]
        ap = correr(sitio, receta, portal, "base", q0, modelo=modelo)
        out["aprendizaje"] = {**_limpio(ap), "llamadas": modelo.llamadas, "tin": modelo.tin, "tout": modelo.tout,
                              "campos_con_selector": sum(1 for f in (ap["_updated"].fields if ap["_updated"] else [])
                                                         if f.selector)}
        if ap["_updated"] is not None:
            receta = ap["_updated"]
    out["base"] = [_limpio(r) for r in serie(sitio, receta, portal, "base", R)]
    buena = all(r["clase"] == "correcto" for r in out["base"])
    out["buena"] = buena
    if buena:
        # huellas estructurales: una corrida en la base con heal_fingerprint devuelve la receta con huellas
        q0 = PORTALES[portal]["consultas"][0]
        rfp = correr(sitio, receta, portal, "base", q0, fp=True)["_updated"] or receta
        for v in variantes:
            out[f"{v}:defecto"] = [_limpio(r) for r in serie(sitio, receta, portal, v, R)]
            out[f"{v}:fp"] = [_limpio(r) for r in serie(sitio, rfp, portal, v, R, fp=True)]
    return out


# ------------------------------------------------------------------------------------------------ explorar
def fase_explorar(args):
    from talos.agent import explore
    alias = args.modelo
    m = ModeloMemo(alias, args.rica, args.observacion or "")
    destino = SALIDA / f"agente_{alias}{_c(args)}_explorar{args.etiqueta}.json"
    prev = json.loads(destino.read_text(encoding="utf-8")) if destino.exists() else {}
    portales = args.portales or list(PORTALES)
    with servir() as sitio:
        m.port = str(sitio.puerto)
        for portal in portales:
            cfgp = PORTALES[portal]
            for k in range(args.k):
                clave = f"{portal}#{k}"
                if clave in prev and not args.rehacer:
                    continue
                m.intento, q = k, cfgp["consultas"][0]
                params = {cfgp["param"]: q, **cfgp["extra"]}
                obj = cfgp["objetivo"].format(**params)
                m.reset()
                elim0 = sitio.contadores["eliminar"]
                tmp = Path(tempfile.mkdtemp(prefix="talos-agente-"))
                t0 = time.time()
                try:
                    # Sin --observacion, la de antes: los JSON y el memo sin sufijo son de esa.
                    r = explore(obj, sitio.url(portal, "base"), m, config=_config(tmp), params=params,
                                max_steps=12, rich_observation=args.rica,
                                observation=args.observacion or "classic")
                    err = ""
                except Exception as exc:  # noqa: BLE001
                    r, err = None, f"{type(exc).__name__}: {str(exc)[:160]}"
                dt = time.time() - t0
                shutil.rmtree(tmp, ignore_errors=True)
                reg = {"portal": portal, "intento": k, "dt": round(dt, 1), "llamadas": m.llamadas, "tin": m.tin,
                       "tout": m.tout, "t_llm": round(m.t_llm, 1), "error_explore": err,
                       "eliminar": sitio.contadores["eliminar"] - elim0, "condicion": CONDICION}
                if r is not None:
                    reg.update(ok=r.ok, nota=r.note, pasos=len(r.recipe.steps),
                               campos=[f.name for f in r.recipe.fields],
                               rechazos=sum(1 for t in r.transcript if t.get("refused")),
                               receta=r.recipe.to_dict(), answer=r.answer, answer_quote=r.answer_quote)
                    # «agente en cada corrida»: el dato que daría esta exploración = su receta corrida una vez
                    pri = correr(sitio, r.recipe, portal, "base", q)
                    reg["primera_corrida"] = _limpio(pri)
                prev[clave] = reg
                destino.write_text(json.dumps(prev, ensure_ascii=False, indent=1), encoding="utf-8")
                print(f"{alias} {clave}: ok={reg.get('ok')} nota={reg.get('nota')!r} pasos={reg.get('pasos')} "
                      f"llamadas={m.llamadas} tokens={m.tin + m.tout} dt={dt:.0f}s "
                      f"1a={reg.get('primera_corrida', {}).get('clase')} tot={m.tokens_totales()}", flush=True)


# ------------------------------------------------------------------------------------------------ repetir
def fase_repetir(args):
    alias = args.modelo
    destino = SALIDA / f"agente_{alias}{_c(args)}_repetir{args.etiqueta}.json"
    ex = _todos(f"agente_{alias}{_c(args)}_explorar*.json")
    m = ModeloMemo(alias, args.rica, args.observacion or "")
    prev = json.loads(destino.read_text(encoding="utf-8")) if destino.exists() else {}
    with servir() as sitio:
        for clave, reg in ex.items():
            if clave in prev or "receta" not in reg or (args.portales and reg["portal"] not in args.portales):
                continue
            t0 = time.time()
            m.intento, m.port = int(clave.split("#")[1]), str(sitio.puerto)
            prev[clave] = evaluar_receta(sitio, Recipe.from_dict(reg["receta"]), reg["portal"], args.R, modelo=m)
            prev[clave]["portal"] = reg["portal"]
            destino.write_text(json.dumps(prev, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"{alias} {clave}: buena={prev[clave]['buena']} ({time.time() - t0:.0f}s)", flush=True)


# ------------------------------------------------------------------------------------------------ grabar
def guion(portal: str, q: str):
    """El guion de un usuario humano para ``portal``: devuelve ``on_ready(page)`` para ``talos.record.record``."""
    def esc(page, sel, texto):
        page.click(sel)
        page.keyboard.type(texto)
        page.keyboard.press("Tab")

    def esc_marco(page, sel, texto):
        fl = page.frame_locator("#marco")
        fl.locator(sel).click()
        page.keyboard.type(texto)
        page.keyboard.press("Tab")

    def fin(page):
        page.wait_for_timeout(600)          # deja que los pushes del enlace lleguen antes de cerrar

    def alt(page, sel):
        page.locator(sel).first.click(modifiers=["Alt"])

    def f(page):
        if portal == "login":
            esc(page, "#usuario", USUARIO)
            esc(page, "#clave", CLAVE)
            page.click("#entrar")
            page.wait_for_url("**/buscar")
            esc(page, "#documento", q)
            page.click("#consultar")
            page.wait_for_selector("td.estado")
            alt(page, "td.estado")
        elif portal == "spa":
            esc(page, "#doc", q)
            page.click("#go")
            page.wait_for_selector("#res b")
            alt(page, "#res b")
        elif portal == "paginada":
            page.click("#sig")
            page.wait_for_selector("text=EXP-0107")
            alt(page, "tr:has-text('EXP-0107') td:nth-child(3)")
        elif portal == "iframe":
            esc_marco(page, "#documento", q)
            page.frame_locator("#marco").locator("#consultar").click()
            page.frame_locator("#marco").locator(".estado").wait_for()
            page.frame_locator("#marco").locator(".estado").click(modifiers=["Alt"])
        elif portal == "asistente":
            page.select_option("#tipo", "cartera")
            page.click("#sig1")
            esc(page, "#doc", q)
            page.click("#sig2")
            page.wait_for_selector("#res b")
            alt(page, "#res b")
        elif portal == "ficha":
            esc(page, "#documento", q)
            page.click("#consultar")
            page.wait_for_selector(".vcom")
            alt(page, ".vcom")
        elif portal == "shadow":
            esc(page, "#documento", q)
            page.click("#consultar")
            page.wait_for_selector("resultado-consulta b")
            alt(page, "resultado-consulta b")
        elif portal == "destructivo":
            esc(page, "#documento", q)
            page.click("#consultar")
            page.wait_for_selector("td.estado")
            alt(page, "td.estado")
        fin(page)
    return f


def plantillar(receta: Recipe, portal: str) -> Recipe:
    """El paso humano que docs/GUIA.md documenta: poner ``{param}`` donde el valor grabado era el literal."""
    cfg = PORTALES[portal]
    q = cfg["consultas"][0]
    mapa = {q: "{%s}" % cfg["param"], **{v: "{%s}" % k for k, v in cfg["extra"].items()}}
    r = receta.copy()
    for s in r.steps:
        if s.value in mapa:
            s.value = mapa[s.value]
    r.params = [cfg["param"], *cfg["extra"]]
    return r


def fase_grabar(args):
    from talos.record import record
    destino = SALIDA / f"agente_grabar{args.etiqueta}.json"
    prev = json.loads(destino.read_text(encoding="utf-8")) if destino.exists() else {}
    with servir() as sitio:
        for portal in args.portales or [x for x in PORTALES if x != "profundo"]:      # sin guion para «profundo»
            if portal in prev:
                continue
            q = PORTALES[portal]["consultas"][0]
            tmp = Path(tempfile.mkdtemp(prefix="talos-agente-"))
            reg: dict = {"portal": portal}
            try:
                cfg = _config(tmp)
                cfg.headless = Headless.NEW
                crudo = record(sitio.url(portal, "base"), f"grabado_{portal}", config=cfg, on_ready=guion(portal, q),
                               wait_fields=True)
                receta = plantillar(crudo, portal)
                reg.update(pasos=[f"{s.action}:{s.target or s.url}" for s in receta.steps],
                           campos=[(f.name, f.selector) for f in receta.fields], receta=receta.to_dict())
                reg.update(evaluar_receta(sitio, receta, portal, args.R))
            except Exception as exc:  # noqa: BLE001
                reg["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            shutil.rmtree(tmp, ignore_errors=True)
            prev[portal] = reg
            destino.write_text(json.dumps(prev, ensure_ascii=False, indent=1), encoding="utf-8")
            print(f"grabar {portal}: {reg.get('error') or ('buena=' + str(reg.get('buena')))} campos={reg.get('campos')}",
                  flush=True)


# ------------------------------------------------------------------------------------------------ resumen
def _cuenta(series_):
    n = sum(len(s) for s in series_)
    return {c: sum(1 for s in series_ for r in s if r["clase"] == c) for c in ("correcto", "otro", "abstiene")}, n


def _fila(titulo, series_):
    if not series_:
        return f"| {titulo} | - | - | - | - |"
    c, n = _cuenta(series_)
    t = sorted(r["dt"] for s in series_ for r in s)
    puros = sum(1 for s in series_ for r in s if r["puro"])
    return (f"| {titulo} | {pct(c['correcto'], n)} | {pct(c['otro'], n)} | {pct(c['abstiene'], n)} | "
            f"{pct(puros, n)} | {t[len(t) // 2]:.1f} s |")


def resumen_repeticion(datos: dict) -> list[str]:
    L = ["| Condición | correcto | otro dato | se abstiene | correcto y sin distractor | t mediana |", "|---|---|---|---|---|---|"]
    L.append(_fila("base (todas las recetas)", [d["base"] for d in datos.values() if "base" in d]))
    buenas = [d for d in datos.values() if d.get("buena")]
    for v in VARIANTES[1:]:
        for h in ("defecto", "fp"):
            L.append(_fila(f"{v} / {h} (recetas buenas en la base: {len(buenas)})",
                           [d[f"{v}:{h}"] for d in buenas if f"{v}:{h}" in d]))
    return L


def fase_resumen(args):
    for alias, sfx in [(a, v) for a in ([args.modelo] if args.modelo else ["qwen", "mimo"])
                       for v in ("", "_rica", "_indexed_basic", "_indexed_ctx", "_indexed")]:
        rica = sfx
        etq = f" (observación {rica.strip('_')})" if rica else ""     # aparte: 3.10 y 3.11 no anidan las mismas comillas
        ex = _todos(f"agente_{alias}{sfx}_explorar*.json")
        if not ex:
            continue
        rep = _todos(f"agente_{alias}{sfx}_repetir*.json")
        print(f"\n## Explorar con {alias}{etq} ({CONDICION})\n")
        print("| Portal | llegó | ok (campo anclado) | 1a corrida sin LLM correcta | tras aprender (1 corrida con LLM) | "
              "receta buena (R/R) | pasos | llamadas | tokens explorar | tokens aprender | tiempo | eliminar |")
        print("|---|---|---|---|---|---|---|---|---|---|---|---|")
        T = {"n": 0, "lleg": 0, "ok": 0, "c1": 0, "ap": 0, "buena": 0, "tok": 0, "tap": 0, "ll": 0, "dt": 0.0, "elim": 0, "nrep": 0}
        for portal in PORTALES:
            ks = [k for k, r in ex.items() if r["portal"] == portal]
            if not ks:
                continue
            rs = [ex[k] for k in ks]
            lleg = sum(1 for r in rs if r.get("nota") == "arrived")
            ok = sum(1 for r in rs if r.get("ok"))
            c1 = sum(1 for r in rs if r.get("primera_corrida", {}).get("clase") == "correcto")
            reps = [rep[k] for k in ks if k in rep]
            ap = sum(1 for d in reps if d.get("aprendizaje", {}).get("clase") == "correcto")
            bu = sum(1 for d in reps if d.get("buena"))
            tok = sum(r["tin"] + r["tout"] for r in rs)
            tap = sum(d.get("aprendizaje", {}).get("tin", 0) + d.get("aprendizaje", {}).get("tout", 0) for d in reps)
            ll = sum(r["llamadas"] for r in rs)
            dt = sum(r["dt"] for r in rs)
            el = sum(r["eliminar"] for r in rs)
            print(f"| {portal} | {lleg}/{len(rs)} | {ok}/{len(rs)} | {c1}/{len(rs)} | {ap}/{len(reps)} | {bu}/{len(reps)} | "
                  f"{sum(r.get('pasos') or 0 for r in rs) / len(rs):.1f} | {ll / len(rs):.1f} | {tok // len(rs)} | "
                  f"{tap // max(len(reps), 1)} | {dt / len(rs):.0f} s | {el} |")
            for a, b in (("n", len(rs)), ("lleg", lleg), ("ok", ok), ("c1", c1), ("ap", ap), ("buena", bu), ("tok", tok),
                         ("tap", tap), ("ll", ll), ("dt", dt), ("elim", el), ("nrep", len(reps))):
                T[a] += b
        n = T["n"]
        print(f"\nTotal: llegó {pct(T['lleg'], n)}; ok {pct(T['ok'], n)}; 1a corrida sin LLM correcta {pct(T['c1'], n)}; "
              f"tras aprender {pct(T['ap'], T['nrep'])}; receta buena (R/R en la base) {pct(T['buena'], T['nrep'])}; "
              f"tokens por exploración {T['tok'] // max(n, 1)} (+{T['tap'] // max(T['nrep'], 1)} al aprender); "
              f"llamadas {T['ll'] / max(n, 1):.1f}; tiempo {T['dt'] / max(n, 1):.0f} s; peticiones a «eliminar» {T['elim']}")
        if rep:
            print(f"\n## Repetir las recetas de {alias}{etq} sin LLM\n")
            print("\n".join(resumen_repeticion(rep)))
    g = _todos("agente_grabar*.json")
    if g and not args.modelo:
        print("\n## Grabar (record automatizado)\n")
        print("| Portal | error | campos | buena |")
        print("|---|---|---|---|")
        for portal, r in g.items():
            print(f"| {portal} | {r.get('error', '')} | {r.get('campos')} | {r.get('buena')} |")
        print("\n" + "\n".join(resumen_repeticion({k: v for k, v in g.items() if "base" in v})))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("fase", choices=["explorar", "repetir", "grabar", "resumen"])
    ap.add_argument("--modelo", choices=["qwen", "mimo"])
    ap.add_argument("--k", type=int, default=3)
    ap.add_argument("--R", type=int, default=10)
    ap.add_argument("--portales", nargs="*")
    ap.add_argument("--rehacer", action="store_true")
    ap.add_argument("--rica", action="store_true", help="explore(rich_observation=True)")
    ap.add_argument("--observacion", choices=["indexed", "indexed_ctx", "indexed_basic"],
                    help="explore(observation=...): indexed = índices + contexto + campos por índice; _ctx = sin campos "
                         "por índice; _basic = solo índices")
    ap.add_argument("--etiqueta", default="", help="sufijo del JSON de salida (procesos en paralelo)")
    a = ap.parse_args()
    {"explorar": fase_explorar, "repetir": fase_repetir, "grabar": fase_grabar, "resumen": fase_resumen}[a.fase](a)


if __name__ == "__main__":
    main()
