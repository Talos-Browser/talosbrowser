"""Cobertura de ``talos.record`` (con navegador doble) y de las ramas sin cubrir de ``assemble_recipe``."""
from __future__ import annotations

import pytest

import importlib

rec = importlib.import_module("talos.record")
from talos.config import Config


class _FakePage:
    def __init__(self):
        self.handlers = {}
        self.visited = []
        self.waited = []

    def on(self, ev, fn):
        self.handlers[ev] = fn

    def goto(self, url):
        self.visited.append(url)

    def wait_for_timeout(self, ms):
        self.waited.append(ms)


class _FakeCtx:
    def __init__(self, page, con_paginas=True):
        self.page = page
        self.con_paginas = con_paginas
        self.bindings = {}
        self.scripts = []
        self.nuevas = 0

    @property
    def pages(self):
        return [self.page] if self.con_paginas else []

    def new_page(self):
        self.nuevas += 1
        return self.page

    def expose_binding(self, name, fn):
        self.bindings[name] = fn

    def add_init_script(self, js):
        self.scripts.append(js)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeBrowser:
    ctx = None
    cfg = None

    def __init__(self, cfg):
        type(self).cfg = cfg

    def context(self, name):
        assert name == "__record__"
        return type(self).ctx

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def fake(monkeypatch):
    page = _FakePage()
    ctx = _FakeCtx(page)
    _FakeBrowser.ctx = ctx
    _FakeBrowser.cfg = None
    monkeypatch.setattr(rec, "TalosBrowser", _FakeBrowser)
    return page, ctx


def test_record_convierte_las_acciones_empujadas_en_receta(fake):
    page, ctx = fake

    def on_ready(p):
        assert p is page
        push = ctx.bindings["__talosPush"]
        push(None, {"kind": "fill", "selector": "#q", "label": "Consulta", "value": "abc"})
        push(None, {"kind": "click", "selector": "#go", "label": "Buscar"})
        push(None, {"kind": "field", "selector": ".r", "label": "Resultado"})

    r = rec.record("https://e.test/", "mi_receta", on_ready=on_ready)
    assert page.visited == ["https://e.test/"]
    assert ctx.scripts == [rec.RECORDER_JS]
    assert [s.action for s in r.steps] == ["goto", "wait", "fill", "click"]
    assert [f.name for f in r.fields] == ["resultado"]
    # Sin config propia: navegador VISIBLE.
    assert _FakeBrowser.cfg.headless.name == "VISIBLE"


def test_record_usa_la_config_dada_y_abre_pagina_si_no_hay(monkeypatch):
    page = _FakePage()
    ctx = _FakeCtx(page, con_paginas=False)
    _FakeBrowser.ctx = ctx
    monkeypatch.setattr(rec, "TalosBrowser", _FakeBrowser)
    cfg = Config()
    rec.record("https://e.test/", "x", config=cfg, on_ready=lambda p: None)
    assert _FakeBrowser.cfg is cfg and ctx.nuevas == 1


def test_filechooser_registra_upload_y_si_falla_no_rompe(fake):
    page, ctx = fake

    def on_ready(p):
        class _El:
            def evaluate(self, js):
                return "#archivo"

        class _Fc:
            element = _El()

        p.handlers["filechooser"](_Fc())

        class _Roto:
            @property
            def element(self):
                raise RuntimeError("sin elemento")

        p.handlers["filechooser"](_Roto())  # se traga el error

    r = rec.record("https://e.test/", "u", on_ready=on_ready)
    ups = [s for s in r.steps if s.action == "upload"]
    assert len(ups) == 1 and ups[0].selector == "#archivo" and ups[0].value == "{archivo}"


def test_record_interactivo_espera_enter(fake, monkeypatch, capsys):
    page, ctx = fake
    llamadas = []
    monkeypatch.setattr("builtins.input", lambda *a: llamadas.append(1) or "")
    rec.record("https://e.test/", "x")
    assert llamadas == [1] and page.waited == []
    assert "Grabando" in capsys.readouterr().out


def test_record_interactivo_sin_stdin_espera_un_plazo(fake, monkeypatch):
    page, _ = fake

    def _eof(*a):
        raise EOFError

    monkeypatch.setattr("builtins.input", _eof)
    rec.record("https://e.test/", "x")
    assert page.waited == [120000]


def test_assemble_recipe_ramas_vacias_y_nombres():
    r = rec.assemble_recipe("n", "https://e.test", None)
    assert [s.action for s in r.steps] == ["goto", "wait"] and r.fields == []
    r = rec.assemble_recipe("n", "https://e.test", [
        {"kind": "upload", "selector": "#f"},                       # label y valor por defecto
        {"kind": "select", "selector": "#s", "label": "Tipo", "value": "CC"},
        {"kind": "field", "selector": ".a", "label": "!!!"},       # slug vacio -> campo_1
        {"kind": "desconocida", "selector": "#z"},                 # se ignora
    ])
    up = [s for s in r.steps if s.action == "upload"][0]
    assert up.target == "archivo" and up.value == "{archivo}"
    assert [s.action for s in r.steps].count("select") == 1
    assert [f.name for f in r.fields] == ["campo_1"]
