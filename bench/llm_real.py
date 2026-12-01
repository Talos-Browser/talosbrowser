"""Medición con un LLM REAL local (docs/DISENO.md): extracción, anclaje RN-02 y variantes de prompt.

Todo lo medido antes usaba modelos simulados. Aquí el modelo es un endpoint OpenAI-compatible LOCAL (Ollama en
Docker o en el equipo, ver el documento) y el cliente es el de Talos (``talos/models/openai_compat.py``).

  a) ``extraccion``: ``ladder._extract_llm`` sobre un corpus SINTÉTICO de fichas con respuestas conocidas. Reporta
     exactitud por campo, inventos (campo ausente que el modelo rellena), FALSOS RECHAZOS del anclaje RN-02
     (valor correcto que ``_ground_llm_values`` descarta), tokens y latencia.
  c) ``prompt``: prototipo (NO toca ``talos/``) que compara schema completo vs compacto, ``json_object`` vs
     ``json_schema`` estricto y truncado por la cabeza vs ventana alrededor de anclas.

Uso (desde la raíz del repo; PYTHONPATH=<raíz>):
    python bench/llm_real.py extraccion --url http://127.0.0.1:11500/v1 --model talos-qwen --json a.json
    python bench/llm_real.py prompt     --url http://127.0.0.1:11500/v1 --model talos-qwen --json c.json
El corpus es determinista (semilla fija) y ficticio: nada de datos reales.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import sys
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# ------------------------------------------------------------------------------------------ corpus
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
         "noviembre", "diciembre"]
PRODUCTOS = ["Licuadora Mixtron 500", "Bicicleta Rondo 21V", "Lampara Solara LED", "Silla Ergonet Pro",
             "Termo Aislor 1L", "Teclado Keyra Mini", "Mochila Trekko 30L", "Cafetera Brewa Duo",
             "Audifonos Sonik Air", "Escritorio Plano 120", "Ventilador Brisa Max", "Reloj Cronis Sport"]
CIUDADES = ["Medellin", "Bogota", "Cali", "Barranquilla", "Bucaramanga", "Pereira", "Manizales", "Cartagena"]
VENDEDORES = ["Tienda Aurora SAS", "Comercial Pinar", "Distribuciones Lumen", "Almacen El Roble",
              "Importadora Zafiro", "Ferreteria Nogal"]
FILLER = ("el equipo cuenta con garantia limitada y soporte en linea para los clientes registrados "
          "las condiciones de envio dependen de la zona y del transportador elegido por el comprador "
          "consulte los terminos generales del sitio antes de realizar la compra y revise la politica "
          "de devoluciones que aplica a todos los articulos del catalogo vigente").split()

CAMPOS = [  # (nombre, descripción)
    ("producto", "Nombre del producto"),
    ("precio", "Precio de venta"),
    ("fecha", "Fecha de publicación"),
    ("ciudad", "Ciudad de la oferta"),
    ("vendedor", "Nombre del vendedor"),
    ("sku", "Código SKU del producto"),
]


def _precio(rng: random.Random):
    n = rng.randrange(19, 4800) * 1000 + rng.choice([0, 0, 900])
    miles = f"{n:,}".replace(",", ".")
    forma = rng.choice(["${}", "COP {}", "{} pesos"])
    return forma.format(miles), [miles, str(n)]


def _fecha(rng: random.Random):
    d, m, y = rng.randint(1, 28), rng.randint(1, 12), rng.choice([2025, 2026])
    forma = rng.choice(["largo", "iso", "barra"])
    txt = {"largo": f"{d} de {MESES[m - 1]} de {y}", "iso": f"{y}-{m:02d}-{d:02d}", "barra": f"{d:02d}/{m:02d}/{y}"}[forma]
    return txt, (y, m, d)


def _ficha(rng: random.Random, k: int, largo: bool = False) -> dict:
    prod = rng.choice(PRODUCTOS)
    ptxt, pgold = _precio(rng)
    ftxt, fgold = _fecha(rng)
    ciudad, vend = rng.choice(CIUDADES), rng.choice(VENDEDORES)
    con_sku = rng.random() < 0.5
    sku = f"SK-{rng.randint(1000, 9999)}-{rng.choice('ABCDEF')}" if con_sku else None
    ref = f"ENV-{rng.randint(100, 999)}-{rng.choice('XYZ')}"          # distractor: parece un código pero no es el SKU
    estilo = rng.choice(["prosa", "noticia", "lista"])
    s_sku = f" Su codigo SKU es {sku}." if sku else f" La referencia de envio es {ref}."
    if estilo == "prosa":
        partes = [f"<p>Se ofrece {prod} a un precio de {ptxt}. La oferta fue publicada el {ftxt}.</p>",
                  f"<p>El articulo esta disponible en {ciudad} y lo vende {vend}.{s_sku}</p>"]
    elif estilo == "noticia":
        partes = [f"<h2>{prod}</h2><p>{vend} anuncio desde {ciudad} una nueva oferta: el producto sale por {ptxt}.</p>",
                  f"<p>El aviso aparecio el {ftxt}.{s_sku}</p>"]
    else:
        partes = [f"<h2>Resumen del aviso</h2><ul><li>Producto: {prod}, a {ptxt}</li><li>Publicado: {ftxt}</li>"
                  f"<li>Lugar: {ciudad}, vendedor {vend}</li></ul><p>{s_sku.strip()}</p>"]
    relleno = ""
    if largo:       # el dato queda al FINAL de una página larga (para el truncado); hay distractores a lo largo
        r2 = random.Random(k * 31 + 5)
        parrafos = []
        for i in range(70):
            frase = " ".join(r2.choice(FILLER) for _ in range(40))
            if i % 17 == 5:
                frase += " el precio final depende del plan elegido y la fecha de entrega puede variar"
            parrafos.append(f"<p>{frase}.</p>")
        relleno = "".join(parrafos)
        cuerpo = relleno + "".join(partes)
    else:
        cuerpo = "".join(partes)
    html = (f"<!doctype html><html lang=es><head><meta charset=utf-8><title>Aviso {k}</title></head><body>"
            f"<nav><a href='/'>Inicio</a> <a href='/c'>Categorias</a></nav><main>{cuerpo}</main>"
            f"<footer>Todos los derechos reservados</footer></body></html>")
    gold = {"producto": prod, "precio": pgold, "fecha": fgold, "ciudad": ciudad, "vendedor": vend, "sku": sku}
    return dict(id=f"{'largo' if largo else 'ficha'}{k}", estilo=estilo, html=html, gold=gold)


def corpus(n: int = 30, n_largo: int = 12, seed: int = 11):
    rng = random.Random(seed)
    return ([_ficha(rng, k) for k in range(n)], [_ficha(rng, 100 + k, largo=True) for k in range(n_largo)])


# ------------------------------------------------------------------------------------------ puntuación
def _fold(s: str) -> str:
    d = unicodedata.normalize("NFKD", str(s))
    d = "".join(c for c in d if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", " ", d).strip()


def _fecha_tupla(v):
    s = str(v)
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return int(m[1]), int(m[2]), int(m[3])
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        return int(m[3]), int(m[2]), int(m[1])
    m = re.search(r"(\d{1,2}) de (\w+) de (\d{4})", _fold(s).replace(" ", " ")) or \
        re.search(r"(\d{1,2}) (\w+) (?:de )?(\d{4})", _fold(s))
    if m and m[2] in MESES:
        return int(m[3]), MESES.index(m[2]) + 1, int(m[1])
    return None


def correcto(campo: str, v, gold) -> bool:
    """¿El valor ``v`` equivale al oro? Tolerante al formato (miles, fecha ISO/larga/barra), estricto en el contenido."""
    if v is None or gold is None:
        return v is None and gold is None
    if campo == "precio":
        d = re.sub(r"\D", "", str(v))
        return d != "" and d in {re.sub(r"\D", "", g) for g in gold}
    if campo == "fecha":
        return _fecha_tupla(v) == gold
    return _fold(v) == _fold(gold)


# ------------------------------------------------------------------------------------------ modelo
def _modelo(a, **kw):
    from talos.models.openai_compat import OpenAICompatModel
    return OpenAICompatModel(a.model, a.url, extract_max_tokens=a.max_tokens, **kw)


def _campos():
    from talos.recipe import Field
    return [Field(name=n, description=d) for n, d in CAMPOS]


class _Medido:
    """Envuelve el modelo y cronometra cada ``extract`` (latencia por llamada)."""
    def __init__(self, m):
        self.m, self.lat = m, []

    def extract(self, content, schema, instruction=None):
        t0 = time.perf_counter()
        try:
            return self.m.extract(content, schema, instruction)
        finally:
            self.lat.append(time.perf_counter() - t0)


class _Memo:
    """Memoiza (contenido, schema, instrucción) -> respuesta en un JSON (``--memo``): permite repetir el banco y comparar
    reglas del anclaje con EXACTAMENTE las mismas respuestas del modelo, sin volver a llamarlo."""
    def __init__(self, m, path):
        self.m, self.path, self.cache, self.hits = m, path, {}, 0
        if path and Path(path).exists():
            self.cache = json.loads(Path(path).read_text(encoding="utf-8"))

    @staticmethod
    def _key(content, schema, instruction):
        return json.dumps([content, getattr(schema, "__name__", str(schema)), instruction], ensure_ascii=False)

    def extract(self, content, schema, instruction=None):
        k = self._key(content, schema, instruction)
        if k in self.cache:
            self.hits += 1
            return schema(**self.cache[k])
        r = self.m.extract(content, schema, instruction)
        self.cache[k] = r.model_dump()
        Path(self.path).write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8", newline="\n")
        return r

    def usage_totals(self):
        return self.m.usage_totals()


def _pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))] if xs else None


# ------------------------------------------------------------------------------------------ (a) extracción
def modo_extraccion(a) -> dict:
    from playwright.sync_api import sync_playwright
    from talos import ladder
    cortas, _ = corpus(a.n)
    campos = _campos()
    mod = _modelo(a)
    med = _Medido(_Memo(mod, a.memo) if getattr(a, "memo", None) else mod)
    filas = []
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        pg = br.new_context().new_page()
        for c in cortas:
            pg.set_content(c["html"])
            raw = ladder._extract_llm(pg, campos, med)                 # lo que dice el modelo (None = falló o sin dato)
            fin, why = ladder._ground_llm_values(pg, campos, raw)      # lo que deja pasar el anclaje RN-02
            f = dict(id=c["id"], estilo=c["estilo"], raw=raw, fin=fin, why=why, gold=c["gold"])
            if getattr(a, "evidence", False):          # Config.ground_llm_evidence: mismo anclaje + cita con etiqueta
                raw2, cites = ladder._extract_llm_evidence(pg, campos, med)
                g2, why2 = ladder._ground_llm_values(pg, campos, raw2)
                fin2, why3 = ladder._check_evidence(pg, campos, g2, cites)
                f.update(raw2=raw2, fin2=fin2, why2={**why3, **why2}, cites=cites)
            filas.append(f)
        br.close()
    campos_n = [n for n, _ in CAMPOS]
    por: dict[str, dict] = {}
    for n in campos_n:
        d = dict(presentes=0, ok_sin_ancla=0, ok_con_ancla=0, falso_rechazo=0, mal_sin_ancla=0, mal_con_ancla=0,
                 omite=0, ausentes=0, inventos_sin_ancla=0, inventos_con_ancla=0, inventos_rechazados=0)
        for f in filas:
            g, r, x = f["gold"][n], f["raw"].get(n), f["fin"].get(n)
            if g is None:
                d["ausentes"] += 1
                if r not in (None, "", []):
                    d["inventos_sin_ancla"] += 1
                    if x in (None, "", []):
                        d["inventos_rechazados"] += 1
                    else:
                        d["inventos_con_ancla"] += 1
                continue
            d["presentes"] += 1
            if correcto(n, r, g):
                d["ok_sin_ancla"] += 1
                if correcto(n, x, g):
                    d["ok_con_ancla"] += 1
                else:
                    d["falso_rechazo"] += 1
            elif r in (None, "", []):
                d["omite"] += 1
            else:
                d["mal_sin_ancla"] += 1
                if x not in (None, "", []):
                    d["mal_con_ancla"] += 1
        por[n] = d
    tot = {k: sum(d[k] for d in por.values()) for k in next(iter(por.values()))}
    u = mod.usage_totals()
    out = dict(modelo=a.model, paginas=len(filas), campos=por, total=tot,
               exactitud_sin_ancla=round(tot["ok_sin_ancla"] / tot["presentes"], 3),
               exactitud_con_ancla=round(tot["ok_con_ancla"] / tot["presentes"], 3),
               tokens=dict(llamadas=u["calls"], entrada_media=round(u["input_tokens"] / max(1, u["calls"]), 1),
                           salida_media=round(u["output_tokens"] / max(1, u["calls"]), 1)),
               latencia_s=dict(media=round(statistics.mean(med.lat), 2), p50=round(_pct(med.lat, .5), 2),
                               p95=round(_pct(med.lat, .95), 2)),
               fallos_llamada=sum(1 for f in filas if not f["raw"]))
    if getattr(a, "evidence", False):
        ev = dict(presentes=0, ok=0, mal=0, omite=0, falso_rechazo=0, ausentes=0, inventos_aceptados=0,
                  inventos_rechazados=0, ok_sin_evidencia_pero_con_ancla=0, fallos_llamada=0)
        motivos: dict[str, int] = {}
        por_campo: dict[str, dict] = {n: dict(ok=0, presentes=0, falso_rechazo=0, inventos=0) for n in campos_n}
        for f in filas:
            if not f["raw2"]:
                ev["fallos_llamada"] += 1
            for n in campos_n:
                g, r, x = f["gold"][n], f["raw2"].get(n), f["fin2"].get(n)
                if n in f["why2"]:
                    motivos[f["why2"][n]] = motivos.get(f["why2"][n], 0) + 1
                if g is None:
                    ev["ausentes"] += 1
                    if r not in (None, "", []):
                        if x in (None, "", []):
                            ev["inventos_rechazados"] += 1
                        else:
                            ev["inventos_aceptados"] += 1
                            por_campo[n]["inventos"] += 1
                    continue
                ev["presentes"] += 1
                por_campo[n]["presentes"] += 1
                if correcto(n, x, g):
                    ev["ok"] += 1
                    por_campo[n]["ok"] += 1
                elif correcto(n, r, g):
                    ev["falso_rechazo"] += 1
                    por_campo[n]["falso_rechazo"] += 1
                elif r in (None, "", []):
                    ev["omite"] += 1
                else:
                    ev["mal"] += 1
        ev["exactitud"] = round(ev["ok"] / max(1, ev["presentes"]), 3)
        ev["motivos_de_rechazo"] = motivos
        ev["por_campo"] = por_campo
        out["evidencia"] = ev
        out["muestra_falsos_rechazos_evidencia"] = [
            dict(id=f["id"], campo=n, valor=f["raw2"].get(n), cita=f["cites"].get(n), motivo=f["why2"].get(n))
            for f in filas for n in campos_n
            if f["gold"][n] is not None and f["why2"].get(n) and correcto(n, f["raw2"].get(n), f["gold"][n])][:12]
    out["muestra_rechazos"] = [dict(id=f["id"], campo=n, raw=f["raw"].get(n), oro=str(f["gold"][n]))
                               for f in filas for n in f["why"] if f["gold"][n] is not None][:12]
    out["filas"] = [dict(id=f["id"], estilo=f["estilo"], raw=f["raw"], **({"raw2": f["raw2"], "cites": f["cites"]}
                                                                          if "raw2" in f else {})) for f in filas]
    return out


# ------------------------------------------------------------------------------------------ (c) prompt
SYSTEM = ("Extrae datos del CONTENIDO y devuélvelos como JSON que cumpla el SCHEMA. "
          "Usa null donde no haya dato; NUNCA inventes. Responde SOLO JSON válido. "
          "Extrae SOLO lo que aparezca en el contenido. Si un dato no está, deja null. NO inventes.")


def _schema_json():
    from talos.ladder import _build_model
    M, alias = _build_model(_campos())
    return M, alias


def schema_completo(M) -> str:
    return json.dumps(M.model_json_schema(), ensure_ascii=False)


def schema_compacto(M) -> str:
    """Nombre + descripción + tipo, una línea por campo (sin anyOf/title/default)."""
    props = M.model_json_schema().get("properties", {})
    return "\n".join(f"- {k} (texto o null): {v.get('description', '')}" for k, v in props.items())


def truncar_cabeza(md: str, n: int, _anclas=None) -> str:
    return md if len(md) <= n else md[:n].rstrip() + "\n…(truncado)"


def _anclas_de(campos) -> list[str]:
    ws = set()
    for nombre, desc in campos:
        for w in re.findall(r"\w+", _fold(f"{nombre} {desc}")):
            if (len(w) >= 4 or w == "sku") and w not in ("nombre", "codigo", "texto", "valor"):
                ws.add(w)
    return sorted(ws)


def ventana_anclas(md: str, n: int, anclas, radio: int = 350) -> str:
    """Conserva el arranque (título) y las ventanas ±``radio`` alrededor de cada ancla, por puntaje de anclas
    distintas dentro de la ventana, hasta llenar ``n`` caracteres; respeta el orden del documento."""
    if len(md) <= n:
        return md
    # posiciones: minúsculas sin tildes (si la normalización cambia la longitud, se usa solo lower())
    low = "".join(c for c in unicodedata.normalize("NFKD", md.lower()) if unicodedata.category(c) != "Mn")
    if len(low) != len(md):
        low = md.lower()
    cabeza = min(500, n // 5)
    spans = []
    for a_ in anclas:
        for m in re.finditer(re.escape(a_), low):
            spans.append((max(0, m.start() - radio), min(len(md), m.end() + radio), a_))
    # una ventana por celda de 2*radio, puntuada por cuántas anclas distintas cubre
    celdas: dict[int, set] = {}
    for s, _e, a_ in spans:
        celdas.setdefault(s // (radio * 2), set()).add(a_)
    orden = sorted(celdas, key=lambda c: (-len(celdas[c]), c))
    usados = [(0, cabeza)]
    total = cabeza
    for c in orden:
        s, e = c * radio * 2, min(len(md), (c + 1) * radio * 2 + radio)
        if total + (e - s) > n - 20:
            continue
        usados.append((s, e))
        total += e - s
    usados.sort()
    fus: list[list[int]] = []
    for s, e in usados:
        if fus and s <= fus[-1][1]:
            fus[-1][1] = max(fus[-1][1], e)
        else:
            fus.append([s, e])
    return "\n…\n".join(md[s:e].strip() for s, e in fus)


def _llamar(cli, model, M, schema_txt, contenido, formato, max_tokens):
    """Una llamada: devuelve (dict|None, error, prompt_tokens, completion_tokens, segundos)."""
    kw = {}
    if formato == "json_object":
        kw["response_format"] = {"type": "json_object"}
    else:
        kw["response_format"] = {"type": "json_schema",
                                 "json_schema": {"name": "extraccion", "strict": True, "schema": M.model_json_schema()}}
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": f"SCHEMA:\n{schema_txt}\n\nCONTENIDO:\n{contenido}"}]
    t0 = time.perf_counter()
    try:
        r = cli.chat.completions.create(model=model, temperature=0, max_tokens=max_tokens, messages=msgs, **kw)
    except Exception as exc:  # noqa: BLE001
        return None, f"http:{str(exc)[:80]}", 0, 0, time.perf_counter() - t0
    dt = time.perf_counter() - t0
    u = r.usage
    txt = (r.choices[0].message.content or "").strip()
    if txt.startswith("```"):
        txt = txt.strip("`")
        txt = txt[4:].strip() if txt.lower().startswith("json") else txt
    try:
        d = M.model_validate_json(txt).model_dump()
        return d, None, u.prompt_tokens, u.completion_tokens, dt
    except Exception as exc:  # noqa: BLE001
        return None, f"parseo:{str(exc)[:60]}", u.prompt_tokens, u.completion_tokens, dt


def _puntuar_dict(d, gold, alias_inv):
    ok = pres = inv = aus = 0
    for safe, n in alias_inv.items():
        g = gold[n]
        v = (d or {}).get(safe)
        if g is None:
            aus += 1
            inv += 1 if v not in (None, "", []) else 0
        else:
            pres += 1
            ok += 1 if correcto(n, v, g) else 0
    return ok, pres, inv, aus


def modo_prompt(a) -> dict:
    from openai import OpenAI
    from playwright.sync_api import sync_playwright
    from talos.extract import page_to_markdown
    cortas, largas = corpus(a.n, a.n_largo)
    M, alias = _schema_json()
    alias_inv = alias
    cli = OpenAI(base_url=a.url, api_key="x", timeout=300)
    sc, sk = schema_completo(M), schema_compacto(M)
    anclas = _anclas_de(CAMPOS)
    # contenido de cada página (walker de Talos, sin recorte)
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        pg = br.new_context().new_page()
        mds_c, mds_l = [], []
        for lst, dst in ((cortas, mds_c), (largas, mds_l)):
            for c in lst:
                pg.set_content(c["html"])
                dst.append(page_to_markdown(pg))
        br.close()

    def correr(etiqueta, casos, mds, schema_txt, formato, trunc):
        ok = pres = inv = aus = fallos = ptok = ctok = 0
        lats, errs = [], []
        for c, md in zip(casos, mds):
            cont = trunc(md)
            d, err, pt, ct, dt = _llamar(cli, a.model, M, schema_txt, cont, formato, a.max_tokens)
            o, pr, iv, au = _puntuar_dict(d, c["gold"], alias_inv)
            ok += o; pres += pr; inv += iv; aus += au; ptok += pt; ctok += ct; lats.append(dt)
            if err:
                fallos += 1
                errs.append(err)
            print(f"  {etiqueta} {c['id']} ok={o}/{pr} inv={iv} err={err}", file=sys.stderr, flush=True)
        n = len(casos)
        return dict(etiqueta=etiqueta, paginas=n, exactitud=round(ok / pres, 3), inventos=inv, ausentes=aus,
                    fallos_parseo=fallos, tokens_entrada_media=round(ptok / n, 1), tokens_salida_media=round(ctok / n, 1),
                    latencia_media_s=round(statistics.mean(lats), 2), errores=sorted(set(errs))[:3])

    res = {"schema_y_formato": [], "truncado": [], "anclas": anclas, "max_chars": a.max_chars}
    # 1) schema x formato, páginas cortas, sin recorte
    for sn, st in (("completo", sc), ("compacto", sk)):
        for fm in ("json_object", "json_schema"):
            res["schema_y_formato"].append(correr(f"schema={sn} formato={fm}", cortas, mds_c, st, fm, lambda m: m))
    # 2) truncado, páginas LARGAS (dato al final), con la mejor combinación = la de Talos hoy (completo + json_object)
    n_trunc = a.max_chars
    cab = lambda m: truncar_cabeza(m, n_trunc)                      # noqa: E731
    ven = lambda m: ventana_anclas(m, n_trunc, anclas)              # noqa: E731
    res["largas_longitud_media_chars"] = int(statistics.mean(len(m) for m in mds_l))
    res["truncado"].append(correr("truncado=cabeza", largas, mds_l, sc, "json_object", cab))
    res["truncado"].append(correr("truncado=ventana_anclas", largas, mds_l, sc, "json_object", ven))
    # cobertura: ¿el recorte conserva el dato? (independiente del modelo)
    for etq, fn in (("cabeza", cab), ("ventana_anclas", ven)):
        cub = 0
        tot = 0
        for c, md in zip(largas, mds_l):
            t = fn(md)
            for n, g in c["gold"].items():
                if g is None:
                    continue
                tot += 1
                if n == "precio":
                    cub += any(x in t for x in g)
                elif n == "fecha":
                    cub += any(s in t for s in (f"{g[2]} de {MESES[g[1]-1]} de {g[0]}", f"{g[0]}-{g[1]:02d}-{g[2]:02d}",
                                                f"{g[2]:02d}/{g[1]:02d}/{g[0]}"))
                else:
                    cub += str(g) in t
        res.setdefault("cobertura_del_recorte", {})[etq] = round(cub / tot, 3)
    return res


# ------------------------------------------------------------------------------------------ (e) schema compacto
def _props(M) -> dict:
    return M.model_json_schema().get("properties", {})


def _v_json_min(M) -> str:
    """El mismo JSON-schema pero sin ``title``/``anyOf``/``default``: tipo ``string|null`` y descripción."""
    out = {}
    for k, v in _props(M).items():
        t = "array|null" if any(x.get("type") == "array" for x in v.get("anyOf", [])) else "string|null"
        out[k] = {"type": t, "description": v.get("description", "")}
    return json.dumps({"type": "object", "properties": out}, ensure_ascii=False)


def _v_esqueleto(M) -> str:
    """Esqueleto del JSON de salida: cada clave con su descripción como comentario."""
    lin = [f'  "{k}": null,  // {v.get("description", "")}' for k, v in _props(M).items()]
    return "Responde con este JSON; reemplaza cada null por el dato o déjalo null:\n{\n" + "\n".join(lin) + "\n}"


def _v_lista_tipada(M) -> str:
    return "\n".join(f'- "{k}": string|null — {v.get("description", "")}' for k, v in _props(M).items())


def _v_claves(M) -> str:
    """Lista corta + las claves exactas del objeto de salida (para que no las renombre)."""
    ls = "\n".join(f"- {k}: {v.get('description', '')}" for k, v in _props(M).items())
    return f"Campos:\n{ls}\nClaves exactas del JSON de salida: {', '.join(_props(M))}"


def _v_json_min_corto(M) -> str:
    """Como json_min pero la descripción va como valor directo: {"producto": "Nombre del producto (string|null)"}."""
    return json.dumps({k: f"{v.get('description', '')} (string o null)" for k, v in _props(M).items()}, ensure_ascii=False)


def _v_json_min_titulo(M) -> str:
    """json_min + el ``title`` de cada campo (lo único de la estructura completa que json_min quitaba además de anyOf)."""
    out = {}
    for k, v in _props(M).items():
        t = "array|null" if any(x.get("type") == "array" for x in v.get("anyOf", [])) else "string|null"
        out[k] = {"title": v.get("title", k), "type": t, "description": v.get("description", "")}
    return json.dumps({"type": "object", "properties": out}, ensure_ascii=False)


def _v_json_min_anyof(M) -> str:
    """El schema completo sin ``title`` ni ``default`` (conserva el ``anyOf`` de cada campo)."""
    out = {}
    for k, v in _props(M).items():
        out[k] = {"anyOf": v.get("anyOf", []), "description": v.get("description", "")}
    return json.dumps({"type": "object", "properties": out}, ensure_ascii=False)


def _v_talos(M) -> str:
    """Lo que manda ``talos`` por defecto (``Config.llm_compact_schema``): lo medido es lo integrado."""
    from talos.models.openai_compat import compact_schema_text
    return compact_schema_text(M)


VARIANTES = {
    "talos": _v_talos,
    "json_min_titulo": _v_json_min_titulo,
    "json_min_anyof": _v_json_min_anyof,
    "completo": lambda M: schema_completo(M),
    "lista": lambda M: schema_compacto(M),
    "json_min": _v_json_min,
    "esqueleto": _v_esqueleto,
    "lista_tipada": _v_lista_tipada,
    "claves": _v_claves,
    "json_min_corto": _v_json_min_corto,
}


def _wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** .5) / d
    return round(c - h, 3), round(c + h, 3)


def modo_compacto(a) -> dict:
    """Compara formas del schema en el prompt con el MISMO banco; guarda los aciertos por valor para comparar en pareja."""
    from openai import OpenAI
    from playwright.sync_api import sync_playwright
    from talos.extract import page_to_markdown
    cortas, _ = corpus(a.n, 0)
    M, alias_inv = _schema_json()
    cli = OpenAI(base_url=a.url, api_key="x", timeout=300)
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        pg = br.new_context().new_page()
        mds = []
        for c in cortas:
            pg.set_content(c["html"])
            mds.append(page_to_markdown(pg))
        br.close()
    res = {"n_fichas": len(cortas), "variantes": {}}
    for nombre in a.variantes.split(","):
        txt = VARIANTES[nombre](M)
        ok = pres = inv = aus = fallos = ptok = ctok = 0
        lats, aciertos, crudo = [], {}, []
        for c, md in zip(cortas, mds):
            for _intento in range(10):               # si el servidor se reinicia, espera y repite; no es un fallo del modelo
                d, err, pt, ct, dt = _llamar(cli, a.model, M, txt, md, "json_object", a.max_tokens)
                if not (err and "Connection" in err):
                    break
                time.sleep(30)
            o, pr, iv, au = _puntuar_dict(d, c["gold"], alias_inv)
            ok += o; pres += pr; inv += iv; aus += au; ptok += pt; ctok += ct; lats.append(dt)
            fallos += 1 if err else 0
            for safe, n in alias_inv.items():
                if c["gold"][n] is not None:
                    aciertos[f"{c['id']}:{n}"] = bool(correcto(n, (d or {}).get(safe), c["gold"][n]))
            crudo.append(dict(id=c["id"], d=d, err=err))
            print(f"  {nombre} {c['id']} ok={o}/{pr} inv={iv} err={err}", file=sys.stderr, flush=True)
        n = len(cortas)
        res["variantes"][nombre] = dict(
            exactitud=round(ok / pres, 3), ic95=_wilson(ok, pres), aciertos=ok, presentes=pres, inventos=inv,
            ausentes=aus, fallos_parseo=fallos, tokens_entrada_media=round(ptok / n, 1),
            tokens_salida_media=round(ctok / n, 1), latencia_media_s=round(statistics.mean(lats), 2),
            texto_schema=txt, por_valor=aciertos, crudo=crudo)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("modo", choices=["extraccion", "prompt", "compacto"])
    ap.add_argument("--variantes", default="completo,lista",
                    help="compacto: variantes del schema separadas por coma (ver VARIANTES)")
    ap.add_argument("--url", default="http://127.0.0.1:11500/v1")
    ap.add_argument("--model", default="talos-qwen")
    ap.add_argument("--n", type=int, default=30, help="fichas cortas")
    ap.add_argument("--n-largo", dest="n_largo", type=int, default=12, help="fichas largas (truncado)")
    ap.add_argument("--max-tokens", dest="max_tokens", type=int, default=250)
    ap.add_argument("--max-chars", dest="max_chars", type=int, default=6000, help="presupuesto del recorte (modo prompt)")
    ap.add_argument("--json")
    ap.add_argument("--memo", help="extraccion: JSON donde se guardan/reusan las respuestas del modelo")
    ap.add_argument("--evidence", action="store_true",
                    help="extraccion: además mide Config.ground_llm_evidence (valor + cita con etiqueta) sobre las mismas fichas")
    a = ap.parse_args()
    out = {"extraccion": modo_extraccion, "prompt": modo_prompt, "compacto": modo_compacto}[a.modo](a)
    txt = json.dumps(out, indent=1, ensure_ascii=False, default=str)
    if a.json:
        Path(a.json).write_text(txt, encoding="utf-8", newline="\n")
    print(txt)


if __name__ == "__main__":
    main()
