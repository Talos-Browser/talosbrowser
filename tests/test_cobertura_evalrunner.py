"""Cobertura de ``talos.evalrunner``: carga de goldens y puntuacion con un navegador doble."""
from __future__ import annotations

import json
from types import SimpleNamespace

from talos import evalrunner as ev
from talos.recipe import Recipe


def test_golden_case_load_sin_case_json_usa_valores_por_defecto(tmp_path):
    d = tmp_path / "caso1"
    (d / "page").mkdir(parents=True)
    (d / "expected.json").write_text(json.dumps({"fields": {"a": "1"}}), encoding="utf-8")
    (d / "page" / "result.html").write_text("<p>hola</p>", encoding="utf-8")
    c = ev.GoldenCase.load(d)
    assert (c.name, c.query, c.params, c.url) == ("caso1", "", {}, "https://frozen.local/")
    assert c.page_html == "<p>hola</p>" and c.expected == {"fields": {"a": "1"}}


def test_golden_store_raiz_o_receta_inexistente_da_vacio(tmp_path):
    s = ev.GoldenStore(tmp_path / "no_existe")
    assert s.recipes() == [] and s.cases("x") == []
    assert ev.GoldenStore(tmp_path).cases("tampoco") == []


def test_golden_store_cases_ignora_carpetas_sin_expected(tmp_path):
    (tmp_path / "r" / "ok" / "page").mkdir(parents=True)
    (tmp_path / "r" / "ok" / "expected.json").write_text("{}", encoding="utf-8")
    (tmp_path / "r" / "ok" / "page" / "result.html").write_text("x", encoding="utf-8")
    (tmp_path / "r" / "incompleto").mkdir()
    (tmp_path / "r" / "suelto.txt").write_text("x", encoding="utf-8")
    assert [c.name for c in ev.GoldenStore(tmp_path).cases("r")] == ["ok"]


class _Req:
    def __init__(self, url, rt="other"):
        self.url, self.resource_type = url, rt


class _Route:
    def __init__(self, req):
        self.request = req
        self.fulfilled = None
        self.aborted = False

    def fulfill(self, **kw):
        self.fulfilled = kw

    def abort(self):
        self.aborted = True


class _Page:
    def __init__(self):
        self.handler = None
        self.rutas = []

    def route(self, pat, fn):
        assert pat == "**/*"
        self.handler = fn

    def goto(self, url):
        # documento principal -> se sirve; recurso externo -> se aborta (fail-closed)
        for req in (_Req(url), _Req("https://otro.test/x.js"), _Req("https://otro.test/p", "document")):
            r = _Route(req)
            self.handler(r)
            self.rutas.append(r)


class _Ctx:
    def __init__(self, page):
        self.page = page

    def new_page(self):
        return self.page

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _instalar(monkeypatch, page, valores):
    class _B:
        def __init__(self, cfg):
            pass

        def context(self, **kw):
            assert kw == {"service_workers": "block"}
            return _Ctx(page)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("talos.browser.TalosBrowser", _B)
    llamadas = []

    def _extract(p, fields, model):
        llamadas.append((p, model))
        return valores, {}, {"prov": 1}

    monkeypatch.setattr("talos.ladder.extract_fields", _extract)
    return llamadas


def test_eval_read_sirve_la_pagina_congelada_y_aborta_el_resto(monkeypatch):
    page = _Page()
    llamadas = _instalar(monkeypatch, page, {"a": "1", "b": "9"})
    t = SimpleNamespace(config=None)
    cs, values, prov = ev.eval_read(t, Recipe("r", start_url="https://frozen.local/"), "<p>x</p>",
                                    {"fields": {"a": "1", "b": "2"}}, url="https://frozen.local/")
    doc, ajeno, doc2 = page.rutas
    assert doc.fulfilled["body"] == "<p>x</p>" and doc.fulfilled["status"] == 200 and not doc.aborted
    assert ajeno.aborted and ajeno.fulfilled is None
    assert doc2.fulfilled is not None                    # resource_type document tambien se sirve
    assert values == {"a": "1", "b": "9"} and prov == {"prov": 1}
    assert llamadas[0][1] is None
    # b es un valor equivocado: el caso no es exacto
    assert cs.exact is False


def test_eval_read_si_no_se_puede_leer_la_url_se_trata_como_documento(monkeypatch):
    page = _Page()
    _instalar(monkeypatch, page, {})

    class _ReqRoto:
        @property
        def url(self):
            raise RuntimeError("boom")

    ev.eval_read(SimpleNamespace(config=None), Recipe("r"), "<i/>", {})
    r = _Route(_ReqRoto())
    page.handler(r)
    assert r.fulfilled is not None and not r.aborted


def test_eval_recipe_agrega_todos_los_casos(monkeypatch):
    page = _Page()
    _instalar(monkeypatch, page, {"a": "1"})
    casos = [ev.GoldenCase("c1", "<p/>", {"fields": {"a": "1"}}),
             ev.GoldenCase("c2", "<p/>", {"fields": {"a": "2"}})]
    rs = ev.eval_recipe(SimpleNamespace(config=None), Recipe("r"), casos)
    assert rs.n_cases == 2 and rs.exact_cases == 1 and rs.exact_rate == 0.5
