"""Sospechas chicas: pick_index con un solo candidato, campo opcional sin mapa en el JSON embebido,
privacidad del archivo del predictor de render y fallos transitorios que no cuentan como evidencia."""
import json

import pytest

from talos import renderpredict as RP
from talos import structfp

# ---- 1. pick_index con un solo candidato ---------------------------------------------------------------------


def _fp():
    return {"tag": "input", "type": "text", "name": "documento", "txt": "", "cls": ["f"], "path": ["div", "form"],
            "pos": 0.3, "role": "textbox"}


def test_pick_index_un_solo_candidato_malo_no_es_el_mejor():
    malo = {"tag": "a", "type": "", "name": "", "txt": "otra cosa", "cls": ["x"], "path": ["nav"], "pos": 0.9,
            "role": "link", "vis": True}
    assert structfp.pick_index(_fp(), [malo]) is None


def test_pick_index_un_solo_candidato_bueno_se_elige():
    bueno = dict(_fp(), vis=True)
    hit = structfp.pick_index(_fp(), [bueno])
    assert hit is not None and hit[0] == 0 and hit[1] >= structfp.MIN_SCORE


# ---- 3. campo opcional sin mapa ------------------------------------------------------------------------------
pytest.importorskip("selectolax")

from talos import embedded as E  # noqa: E402
from talos.recipe import Field, Recipe  # noqa: E402

SKU = "ZK-7781-A"
HTML = ('<!doctype html><html><body><script type="application/ld+json">'
        + json.dumps({"name": "Cafetera", "sku": SKU}) + "</script></body></html>")


class _Resp:
    status_code = 200
    headers = {"content-type": "text/html"}

    def __init__(self, html):
        self.text = html
        self.content = html.encode()


def test_campo_opcional_sin_mapa_da_none_y_no_rompe_el_resto():
    campos = [Field(name="sku", selector="#sku", optional=False), Field(name="nota", selector="#nota", optional=True)]
    spec = E.learn_embedded(HTML, {"sku": SKU, "nota": None}, Recipe(name="x"))
    assert spec and "nota" not in spec["map"]
    url = "http://127.0.0.1:9/p"
    rec = Recipe(name="emb", start_url=url, fields=campos, embedded=spec).goto(url)
    res = E.embedded_extract(rec, fetch=lambda u, lang, timeout: _Resp(HTML))
    assert res is not None and res.ok is True
    assert res.data["sku"] == SKU
    assert res.data.get("nota") is None


# ---- 2. privacidad del archivo del predictor ----------------------------------------------------------------
def test_archivo_del_predictor_no_guarda_slugs_ni_ids(tmp_path):
    p = tmp_path / "rp.json"
    pred = RP.RenderPredictor(p)
    pred.record("https://ejemplo.test/cliente/ana.perez@correo.test/pedido/9f8e7d6c5b4a39281706", False)
    pred.record("https://ejemplo.test/producto/camisa-azul-xl", False)
    texto = p.read_text(encoding="utf-8")
    assert "ana.perez" not in texto and "camisa-azul" not in texto and "9f8e7d6c" not in texto
    assert "ejemplo.test" in texto                      # el host sí: es lo que da la utilidad


def test_predictor_persistido_conserva_la_decision(tmp_path):
    p = tmp_path / "rp.json"
    url = "https://ejemplo.test/producto/camisa-azul-xl"
    a = RP.RenderPredictor(p, min_history=2, sample=0.0)
    for _ in range(2):
        a.record(url, False)
    b = RP.RenderPredictor(p, min_history=2, sample=0.0)
    assert b.decide(url) == RP.SKIP
    assert b.decide("https://ejemplo.test/producto/otro-slug") == RP.HTTP     # otra ruta no hereda


# ---- 4. fallos transitorios no cuentan ----------------------------------------------------------------------
def test_fallo_transitorio_no_cuenta_como_evidencia_de_navegador(tmp_path):
    pred = RP.RenderPredictor(min_history=2, sample=0.0)
    url = "https://ejemplo.test/producto/1"
    for _ in range(5):
        pred.record(url, False, transient=True)
    assert pred.decide(url) == RP.HTTP
    for _ in range(2):
        pred.record(url, False)
    assert pred.decide(url) == RP.SKIP


def test_read_fallos_de_red_o_5xx_no_ensenan_navegador(monkeypatch, tmp_path):
    from talos import reader as RD
    from talos.config import Config
    from talos.reader import ReadResult, read
    from tests.test_reader import FakeResp, FakeTalosR

    caso = {"r": None}

    def fetcher(proxy=None, **kw):
        def get(url, lang, timeout):
            if isinstance(caso["r"], Exception):
                raise caso["r"]
            return caso["r"]
        return ("fake", get)

    monkeypatch.setattr(RD, "make_fetcher", fetcher)
    monkeypatch.setattr(RD, "_read_browser", lambda talos, url, fmts, **kw: ReadResult(
        url=url, final_url=url, ok=True, markdown="nav", meta={"path": "browser"}))
    t = FakeTalosR(tmp_path)
    t.config = Config(evidence_dir=tmp_path, render_predictor=str(tmp_path / "rp.json"))
    pred = RP.para_config(t.config)
    pred.sample = 0.0
    url = "https://e.com/ruta/1"
    for r in (TimeoutError("t"), FakeResp("x", status=503), FakeResp("x", status=500), FakeResp("x", status=429)):
        caso["r"] = r
        for _ in range(5):
            assert read(t, url).ok
    assert pred.decide(url) == RP.HTTP                                   # ninguno sumó evidencia
    caso["r"] = FakeResp("<html><body><div id='root'></div><script src='/a.js'></script></body></html>")
    for _ in range(3):
        read(t, url)
    assert pred.decide(url) == RP.SKIP                                   # una shell JS sí


def test_fast_path_timeout_y_5xx_no_ensenan_navegador(monkeypatch, tmp_path):
    import talos.fastpath as fp
    from talos.config import Config
    from talos.recipe import Recipe
    from talos.runner import RecipeRunner
    from tests._fakes import FakeTalos

    ft = FakeTalos()
    ft.config = Config(storage_dir=tmp_path, render_predictor=str(tmp_path / "rpf.json"))
    r = RecipeRunner(ft)
    pred = RP.para_config(ft.config)
    pred.sample = 0.0
    res = {"v": None}
    monkeypatch.setattr(fp, "http_extract", lambda recipe, query="", params=None, **kw: res["v"])
    rec = Recipe("d", start_url="https://e.com/lista/7")
    for v in (fp.FastResult(ok=False, url="u", error="http: timeout", transient=True),
              fp.FastResult(ok=False, url="u", status=500)):
        res["v"] = v
        for _ in range(6):
            assert r._try_fast_path(rec, "q", {}) is None
    assert pred.decide("https://e.com/lista/7") == RP.HTTP
    res["v"] = fp.FastResult(ok=False, data={}, url="u", status=200)
    for _ in range(3):
        r._try_fast_path(rec, "q", {})
    assert pred.decide("https://e.com/lista/7") == RP.SKIP
