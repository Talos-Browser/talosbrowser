"""¿Cuándo evita Talos el navegador al LEER? Páginas sintéticas (127.0.0.1) con el dato en distintos sitios:
SSR, shell SPA chico/grande, dato solo en JSON embebido (__NEXT_DATA__), JSON-LD y SSR parcial + lista por JS.
Para cada una: ruta tomada por ``Talos.read`` (http|browser), si el dato conocido sale en el markdown y si el
resultado es 'ok' aunque venga vacío (falso éxito).   .venv/Scripts/python.exe bench/techo_evita_navegador.py

``--embedded``: mide ``Config.embedded_json`` (docs/DISENO.md). Por cada página
(JSON-LD, __NEXT_DATA__, window.__INITIAL_STATE__, SSR de control y una con el dato solo en JS) corre una RECETA
con ``prefer_http``: (1) con el flag apagado y (2) con el flag encendido, dos veces (la primera aprende en Chromium,
la segunda debería resolver por HTTP). Informa la ruta de cada corrida y el tiempo por página; las razones se
comparan dentro de la misma tanda (la CPU del servidor es compartida)."""
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from techo_extraccion import _Srv  # noqa: E402

ORO = "Zafiro-Kora-7781"
DATOS = [{"n": f"Articulo {i}", "ref": f"{ORO}-{i}"} for i in range(5)]
RELLENO = "/*" + "x" * 24000 + "*/"
JS = ("<script>const D=%s;document.getElementById('root').innerHTML="
      "'<ul>'+D.map(d=>'<li>'+d.n+' '+d.ref+'</li>').join('')+'</ul>';</script>" % json.dumps(DATOS))
HEAD = "<!doctype html><html><head><meta charset=utf-8><title>t</title></head><body>"
P = {
    "ssr": HEAD + "<main><h1>Lista</h1><ul>" + "".join(f"<li>{d['n']} {d['ref']}</li>" for d in DATOS) +
           "</ul><p>" + "texto de apoyo " * 30 + "</p></main></body></html>",
    "spa_chico": HEAD + "<div id=root></div>" + JS + "</body></html>",
    "spa_grande": HEAD + "<div id=root></div><script>" + RELLENO + "</script>" + JS + "</body></html>",
    "next_data": HEAD + "<div id=root></div><script id=__NEXT_DATA__ type=application/json>" +
                 json.dumps({"props": {"items": DATOS}}) + "</script><script>" + RELLENO + "</script>" +
                 "<script>const D=JSON.parse(document.getElementById('__NEXT_DATA__').textContent).props.items;"
                 "document.getElementById('root').innerHTML=D.map(d=>'<li>'+d.n+' '+d.ref+'</li>').join('');</script>"
                 "</body></html>",
    "jsonld": HEAD + "<script type=application/ld+json>" + json.dumps(
        {"@type": "Product", "name": "Producto", "sku": ORO + "-0"}) + "</script><div id=root></div>"
              "<script>document.getElementById('root').textContent='Producto " + ORO + "-0';</script></body></html>",
    "ssr_parcial": HEAD + "<main><h1>Catalogo</h1><p>" + "introduccion editorial " * 25 +
                   "</p><div id=root></div></main>" + JS + "</body></html>",
}


def _paginas_embebidas():
    """Páginas con el dato en JSON embebido y renderizado por JS en ``#sku`` (el DOM estático NO lo trae)."""
    sku = "ZK-7781-A"
    pintar = "<script>document.getElementById('sku').textContent=%s;</script>"
    ld = ('<script type="application/ld+json">' + json.dumps({"@type": "Product", "sku": sku}) + "</script>")
    nx = ('<script id="__NEXT_DATA__" type="application/json">' + json.dumps(
        {"props": {"pageProps": {"producto": {"sku": sku}}}}) + "</script>")
    win = "<script>window.__INITIAL_STATE__ = " + json.dumps({"catalogo": {"item": {"sku": sku}}}) + ";</script>"
    cuerpo = HEAD + "<h1>Producto</h1><span id=sku></span>"
    return sku, {
        "ld": cuerpo + ld + pintar % json.dumps(sku) + "</body></html>",
        "next": cuerpo + nx + pintar % json.dumps(sku) + "</body></html>",
        "window": cuerpo + win + pintar % "window.__INITIAL_STATE__.catalogo.item.sku" + "</body></html>",
        "ssr": HEAD + "<h1>Producto</h1><span id=sku>" + sku + "</span></body></html>",
        "solo_js": cuerpo + pintar % json.dumps(sku) + "</body></html>",
    }


def _ruta(res):
    m = res.meta or {}
    return ("embedded" if m.get("embedded_json") else "fast_path" if m.get("fast_path")
            else "transport" if m.get("transport") else "browser")


def embebido():
    import time
    from talos import Config, RecipeRunner, Talos
    from talos.recipe import Field, Recipe
    sku, paginas = _paginas_embebidas()
    srv = _Srv({f"/{k}": v.encode() for k, v in paginas.items()})
    filas = []
    try:
        with tempfile.TemporaryDirectory() as tmp:
            for flag in (False, True):
                cfg = Config(prefer_http=True, embedded_json=flag, min_delay_ms=0, max_delay_ms=0,
                             evidence_dir=Path(tmp) / f"ev{int(flag)}", storage_dir=Path(tmp) / f"pf{int(flag)}")
                rr = RecipeRunner(Talos(config=cfg))
                for k in paginas:
                    rec = Recipe(name=f"b_{k}", start_url=f"{srv.url}/{k}",
                                 fields=[Field(name="sku", selector="#sku", optional=False)]).goto(f"{srv.url}/{k}")
                    corridas = []
                    for n in (1, 2):
                        t0 = time.perf_counter()
                        res = rr.run(rec, "")
                        dt = (time.perf_counter() - t0) * 1000
                        rec = res.updated_recipe or rec
                        corridas.append(dict(n=n, ruta=_ruta(res), ok=res.ok, dato=(res.data or {}).get("sku") == sku,
                                             ms=round(dt, 1)))
                    filas.append(dict(flag=flag, pagina=k, corridas=corridas))
    finally:
        srv.close()
    for flag in (False, True):
        seg = [f["corridas"][1] for f in filas if f["flag"] is flag]
        http = [c for c in seg if c["ruta"] != "browser" and c["ok"] and c["dato"]]
        print(f"flag embedded_json={flag}: 2a corrida resuelta por HTTP {len(http)}/{len(seg)}; "
              f"ms/pagina HTTP={[c['ms'] for c in http]}; ms/pagina navegador={[c['ms'] for c in seg if c['ruta'] == 'browser']}")
    print(json.dumps(filas, indent=1))


def main():
    if "--embedded" in sys.argv:
        return embebido()
    from talos import Config, Talos
    srv = _Srv({f"/{k}": v.encode() for k, v in P.items()})
    filas = []
    try:
        t = Talos(config=Config())
        for k in P:
            r = t.read(f"{srv.url}/{k}")
            md = r.markdown or ""
            filas.append(dict(caso=k, ok=r.ok, meta=r.meta, dato_en_markdown=ORO in md, md_chars=len(md),
                              html_bytes=len(P[k])))
        try:
            t.close()
        except Exception:  # noqa: BLE001
            pass
    finally:
        srv.close()
    print(json.dumps(filas, indent=1, default=str))


if __name__ == "__main__":
    main()
