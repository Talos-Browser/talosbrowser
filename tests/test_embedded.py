"""JSON embebido en el HTML (``Config.embedded_json``, opt-in): extracción de bloques (JSON-LD, __NEXT_DATA__,
window.__X__), aprendizaje de la ruta, lectura por HTTP con validación (pattern/obligatorios/confirm_field), caída
al navegador cuando la ruta cambió, tope de tamaño y flag apagado = comportamiento de siempre. Servidor 127.0.0.1."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("selectolax")

from talos import Config, RecipeRunner, Talos  # noqa: E402
from talos import embedded as E  # noqa: E402
from talos import runner as R  # noqa: E402
from talos.recipe import Field, Recipe  # noqa: E402

SKU = "ZK-7781-A"
HEAD = "<!doctype html><html><head><meta charset=utf-8></head><body>"


def _ld(sku=SKU):
    return ('<script type="application/ld+json">' + json.dumps(
        {"@context": "https://schema.org", "@type": "Product", "name": "Cafetera", "sku": sku,
         "offers": {"@type": "Offer", "price": "129900"}}) + "</script>")


def _next(sku=SKU):
    return ('<script id="__NEXT_DATA__" type="application/json">' + json.dumps(
        {"props": {"pageProps": {"producto": {"sku": sku, "precio": 129900}}}}) + "</script>")


def _win(sku=SKU, name="__INITIAL_STATE__"):
    return ("<script>window.%s = " % name + json.dumps({"catalogo": {"item": {"sku": sku}}}) + ";"
            "window.otra = function(){return 1};</script>")


GIGANTE = ('<script type="application/ld+json">' + json.dumps({"sku": SKU, "relleno": "x" * (E.MAX_BLOCK_BYTES + 10)})
           + "</script>")
JS_SIN_JSON = "<script>window.__NUXT__ = {sku: 'ZK-7781-A', f: function(){}};</script>"

PAGINAS = {
    "/ld": HEAD + _ld() + "<div id=root></div></body></html>",
    "/next": HEAD + _next() + "<div id=root></div></body></html>",
    "/win": HEAD + _win() + "<div id=root></div></body></html>",
    "/nuxt": HEAD + _win(name="__NUXT__") + "</body></html>",
    "/cambio": HEAD + '<script type="application/ld+json">{"otra": {"forma": "%s"}}</script></body></html>' % SKU,
    "/ajeno": HEAD + _ld("OTRO-0000") + "</body></html>",
    "/gigante": HEAD + GIGANTE + "</body></html>",
    "/jsnojson": HEAD + JS_SIN_JSON + "</body></html>",
}


class _H(BaseHTTPRequestHandler):
    hits = 0

    def log_message(self, *a):
        pass

    def do_GET(self):
        type(self).hits += 1
        path = self.path.split("?")[0]
        if path == "/brake":
            self.send_response(429)
            self.send_header("Retry-After", "5")
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html>x</html>")
            return
        body = PAGINAS.get(path, "<html></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _receta(base, path, **kw):
    campos = kw.pop("fields", None) or [Field(name="sku", selector="#sku", optional=False)]
    return Recipe(name="emb", start_url=base + path, fields=campos, **kw).goto(base + path)


# ---- extracción de bloques ----------------------------------------------------------------------------
def test_extract_blocks_reconoce_ld_next_y_window():
    html = HEAD + _ld() + _next() + _win() + "</body></html>"
    b = E.extract_blocks(html)
    assert set(b) == {"ld:0", "next", "win:__INITIAL_STATE__"}
    assert b["ld:0"]["sku"] == SKU
    assert b["next"]["props"]["pageProps"]["producto"]["sku"] == SKU
    assert b["win:__INITIAL_STATE__"]["catalogo"]["item"]["sku"] == SKU


def test_window_con_js_no_json_se_descarta_sin_ejecutar():
    # funciones, comillas simples, undefined: NO es JSON → se descarta (jamás eval)
    assert E.extract_blocks(HEAD + JS_SIN_JSON + "</body></html>") == {}
    for lit in ("{a: 1}", "{'a': 1}", '{"a": undefined}', '{"a": 1,}', '{"a": new Date()}'):
        assert E.extract_blocks("<script>window.__X__ = %s;</script>" % lit) == {}


def test_window_balanceado_con_llaves_dentro_de_cadenas():
    b = E.extract_blocks('<script>window.__S__ = {"t": "} ] { \\" ", "n": [1, {"k": 2}]}; var z = {};</script>')
    assert b["win:__S__"]["n"][1]["k"] == 2


def test_tope_de_tamano_descarta_el_bloque_gigante():
    assert E.extract_blocks(HEAD + GIGANTE + "</body></html>") == {}
    gran = '<script>window.__S__ = {"x": "%s"};</script>' % ("y" * (E.MAX_BLOCK_BYTES + 5))
    assert E.extract_blocks(gran) == {}
    # y un bloque válido pequeño junto a uno gigante sí se conserva
    assert "ld:1" in E.extract_blocks(HEAD + GIGANTE + _ld() + "</body></html>")


# ---- aprendizaje --------------------------------------------------------------------------------------
@pytest.mark.parametrize("html,src", [(HEAD + _ld(), "ld:0"), (HEAD + _next(), "next"),
                                      (HEAD + _win(), "win:__INITIAL_STATE__")])
def test_learn_encuentra_la_ruta(html, src):
    spec = E.learn_embedded(html, {"sku": SKU}, Recipe(name="x"))
    assert spec["map"]["sku"][0] == src
    assert E.read_embedded(spec, html) == {"sku": SKU}


def test_learn_abstiene_si_algun_valor_falta_o_no_es_escalar():
    html = HEAD + _ld()
    assert E.learn_embedded(html, {"sku": SKU, "otro": "NO-ESTA"}, Recipe(name="x")) is None     # parcial → no
    assert E.learn_embedded(html, {"sku": SKU, "lista": ["a", "b"]}, Recipe(name="x")) is None   # lista → no
    assert E.learn_embedded(html, {"sku": None}, Recipe(name="x")) is None


def test_read_numero_sale_como_texto_y_contenedor_es_none():
    spec = {"map": {"p": ["next", "props", "pageProps", "producto", "precio"],
                    "c": ["next", "props", "pageProps", "producto"]}}
    assert E.read_embedded(spec, HEAD + _next()) == {"p": "129900", "c": None}


# ---- lectura por HTTP ---------------------------------------------------------------------------------
@pytest.mark.parametrize("path,route", [("/ld", ["ld:0", "sku"]),
                                        ("/next", ["next", "props", "pageProps", "producto", "sku"]),
                                        ("/win", ["win:__INITIAL_STATE__", "catalogo", "item", "sku"]),
                                        ("/nuxt", ["win:__NUXT__", "catalogo", "item", "sku"])])
def test_embedded_extract_lee_por_la_ruta(base, path, route):
    r = _receta(base, path, embedded={"map": {"sku": route}})
    res = E.embedded_extract(r, "")
    assert res.ok and res.data == {"sku": SKU} and res.body


def test_ruta_cambiada_no_valida_y_marca_ok_false(base):
    r = _receta(base, "/cambio", embedded={"map": {"sku": ["ld:0", "sku"]}})
    res = E.embedded_extract(r, "")
    assert res.ok is False and res.data == {"sku": None} and not res.transient


def test_gigante_y_js_no_json_no_dan_dato(base):
    for path in ("/gigante", "/jsnojson"):
        r = _receta(base, path, embedded={"map": {"sku": ["ld:0", "sku"]}})
        assert E.embedded_extract(r, "").ok is False


def test_pattern_obligatorios_y_confirm_field(base):
    ruta = {"map": {"sku": ["ld:0", "sku"]}}
    ok = _receta(base, "/ld", embedded=ruta, fields=[Field(name="sku", selector="#s", optional=False, pattern=r"^ZK-\d+")])
    assert E.embedded_extract(ok, "").ok
    mal = _receta(base, "/ld", embedded=ruta, fields=[Field(name="sku", selector="#s", optional=False, pattern=r"^ABC")])
    assert E.embedded_extract(mal, "").ok is False
    # confirm_field: el eco debe contener el query (token completo)
    conf = _receta(base, "/ld", embedded=ruta, confirm_field="sku")
    assert E.embedded_extract(conf, "ZK-7781-A").ok
    assert E.embedded_extract(conf, "OTRO-0000").ok is False
    ajeno = _receta(base, "/ajeno", embedded=ruta, confirm_field="sku")
    assert E.embedded_extract(ajeno, SKU).ok is False


def test_freno_es_transitorio_y_no_aplica_a_recetas_no_elegibles(base):
    r = _receta(base, "/brake", embedded={"map": {"sku": ["ld:0", "sku"]}})
    res = E.embedded_extract(r, "")
    assert res.ok is False and res.blocked and res.transient
    sin = _receta(base, "/ld")
    assert E.embedded_extract(sin, "") is None                                    # sin ruta aprendida
    cap = _receta(base, "/ld", embedded={"map": {"sku": ["ld:0", "sku"]}}, requires_captcha=True)
    assert E.embedded_extract(cap, "") is None
    pag = _receta(base, "/ld", embedded={"map": {"sku": ["ld:0", "sku"]}}, pagination={"next_selector": "a"})
    assert E.embedded_extract(pag, "") is None


def test_receta_serializa_embedded_solo_si_esta_aprendido(base):
    r = _receta(base, "/ld")
    assert "embedded" not in r.to_dict()
    r.embedded = {"map": {"sku": ["ld:0", "sku"]}}
    assert Recipe.from_dict(r.to_dict()).embedded == r.embedded
    assert r.structural_hash() == _receta(base, "/ld").structural_hash()


# ---- runner: flag apagado = idéntico; encendido = sin navegador; self-heal ------------------------------
class _Boom(Exception):
    pass


class _NoBrowser:
    lanzado = 0

    def __init__(self, *a, **k):
        type(self).lanzado += 1
        raise _Boom("sin navegador")


def _runner(tmp_path, **kw):
    kw.setdefault("min_delay_ms", 0)
    kw.setdefault("max_delay_ms", 0)
    cfg = Config(evidence_dir=tmp_path / "ev", storage_dir=tmp_path / "pf", **kw)
    return RecipeRunner(Talos(config=cfg))


def test_runner_flag_apagado_ignora_la_ruta_y_va_al_navegador(base, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "TalosBrowser", _NoBrowser)
    r = _receta(base, "/ld", embedded={"map": {"sku": ["ld:0", "sku"]}})
    assert Config().embedded_json is False
    _NoBrowser.lanzado = 0
    with pytest.raises(_Boom):
        _runner(tmp_path, prefer_http=True).run(r, "")
    assert _NoBrowser.lanzado == 1


def test_runner_flag_encendido_lee_sin_navegador(base, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "TalosBrowser", _NoBrowser)
    r = _receta(base, "/next", embedded={"map": {"sku": ["next", "props", "pageProps", "producto", "sku"]}})
    _NoBrowser.lanzado = 0
    res = _runner(tmp_path, prefer_http=True, embedded_json=True).run(r, "")
    assert res.ok and res.data == {"sku": SKU} and res.meta.get("embedded_json") and _NoBrowser.lanzado == 0
    # sin prefer_http, la vía HTTP no se intenta aunque el flag esté (gobierna prefer_http)
    with pytest.raises(_Boom):
        _runner(tmp_path, embedded_json=True).run(r, "")


def test_runner_ruta_cambiada_cae_al_navegador_y_descarta_la_ruta(base, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "TalosBrowser", _NoBrowser)
    r = _receta(base, "/cambio", embedded={"map": {"sku": ["ld:0", "sku"]}})
    _NoBrowser.lanzado = 0
    with pytest.raises(_Boom):
        _runner(tmp_path, prefer_http=True, embedded_json=True).run(r, "")
    assert _NoBrowser.lanzado == 1                                   # cayó al navegador (RN-02)
    # self-heal (el runner trabaja sobre una copia): la ruta rota se descarta para re-aprenderla
    rr = _runner(tmp_path, prefer_http=True, embedded_json=True)
    c = r.copy()
    assert rr._try_embedded(c, "", {}) is None and c.embedded is None


def test_runner_transitorio_conserva_la_ruta(base, tmp_path):
    r = _receta(base, "/brake", embedded={"map": {"sku": ["ld:0", "sku"]}})
    assert _runner(tmp_path, prefer_http=True, embedded_json=True)._try_embedded(r, "", {}) is None
    assert r.embedded is not None


class _PageHtml:
    def __init__(self, html):
        self._h = html

    def content(self):
        return self._h


def test_runner_aprende_desde_la_pagina_solo_con_el_flag(base, tmp_path):
    html = HEAD + _ld() + "</body></html>"
    on = _runner(tmp_path, embedded_json=True)
    r = _receta(base, "/ld")
    on._maybe_learn_embedded(r, _PageHtml(html), {"sku": SKU})
    assert r.embedded == {"map": {"sku": ["ld:0", "sku"]}}
    off = _runner(tmp_path)
    r2 = _receta(base, "/ld")
    off._maybe_learn_embedded(r2, _PageHtml(html), {"sku": SKU})
    assert r2.embedded is None
    # una receta con login/captcha no aprende
    r3 = _receta(base, "/ld", requires_captcha=True)
    on._maybe_learn_embedded(r3, _PageHtml(html), {"sku": SKU})
    assert r3.embedded is None


# ---- extremo a extremo con Chromium real: aprende en el navegador, la 2a corrida va por HTTP --------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_e2e_aprende_en_navegador_y_la_segunda_corrida_va_por_http(base, tmp_path):
    from talos.config import Headless
    PAGINAS["/js"] = (HEAD + "<h1>P</h1><span id=sku></span>" + _next() +
                      "<script>document.getElementById('sku').textContent="
                      "JSON.parse(document.getElementById('__NEXT_DATA__').textContent).props.pageProps.producto.sku;"
                      "</script></body></html>")
    try:
        rr = _runner(tmp_path, prefer_http=True, embedded_json=True, headless=Headless.NEW)
        r = _receta(base, "/js")
        res1 = rr.run(r, "")
        assert res1.ok and res1.data == {"sku": SKU} and not res1.meta.get("embedded_json")   # 1a: navegador
        assert res1.updated_recipe.embedded and res1.updated_recipe.embedded["map"]["sku"][0] == "next"
        h1 = _H.hits
        res2 = rr.run(res1.updated_recipe, "")
        assert res2.ok and res2.data == {"sku": SKU} and res2.meta.get("embedded_json")        # 2a: HTTP
        assert _H.hits - h1 == 1
        # flag apagado: no aprende nada
        rr0 = _runner(tmp_path, prefer_http=True, headless=Headless.NEW)
        assert rr0.run(_receta(base, "/js"), "").updated_recipe.embedded is None
    finally:
        PAGINAS.pop("/js", None)
