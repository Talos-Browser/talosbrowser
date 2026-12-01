"""Secretos e identidad: ``repair`` con ``Config.secret_params``. Como en ``explore``, el modelo no ve el
valor secreto (la URL de la página y su contenido tras reponer los pasos con los ``params`` reales) ni queda en la nota;
la página sí recibe el valor real. Sin ``secret_params``, el prompt de siempre. Navegador y modelo falsos, sin red."""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from _fakes import FakePage, ScriptedModel

from talos.agent import RepairProposal, repair
from talos.config import Config, Headless
from talos.recipe import Recipe

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

SECRETO = "S3cr3t-Clave-f6"
PARAMS = {"usuario": "ana", "clave": SECRETO}


# ---- 1. repair no manda el secreto al modelo ------------------------------------------------------------------------
class _Ctx:
    def __init__(self, page):
        self.pages = [page]


class _Nav:
    def __init__(self, page):
        self._page = page

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        yield _Ctx(self._page)


def _receta():
    r = Recipe("consulta", start_url="https://portal.test/entrar", params=["usuario", "clave"])
    r.goto().fill("Clave", "{clave}", selector="#clave").click("Consultar", selector="#boton-viejo")
    return r


def _reparar(monkeypatch, cfg, failure=None):
    # Tras reponer los pasos (login por GET) la URL lleva la clave y la página la repite: _observe la llevaría al modelo.
    page = FakePage(dom={"#clave": [{"visible": True}], "#boton": [{"visible": True, "text": "Consultar"}]},
                    url=f"https://portal.test/panel?clave={SECRETO}&v=1",
                    eval_value=f"## Panel\nclave usada: {SECRETO}")
    page.goto = lambda url: page.actions.append(("goto", url))         # la URL queda la del envío por GET
    model = ScriptedModel([RepairProposal(diagnosis="el botón cambió de id", fix_kind="new_selector",
                                          selector="#boton")])
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda c: _Nav(page))
    res = repair(_receta(), failure or {"step_index": 2, "error": "selector no encontrado", "url": None}, model,
                 config=cfg, params=dict(PARAMS))
    return res, page, model


def test_repair_con_secret_params_el_modelo_no_ve_el_valor(monkeypatch):
    cfg = Config(headless=Headless.NEW, secret_params=("clave",))
    res, page, model = _reparar(monkeypatch, cfg)
    assert res.ok and res.recipe.steps[2].selector == "#boton"
    assert ("fill", "#clave", SECRETO) in page.actions                 # en vivo se tecleó el valor REAL
    assert model.calls and all(SECRETO not in (c["content"] + (c["instruction"] or "")) for c in model.calls)
    assert "clave={clave}" in model.calls[0]["content"]               # ve el marcador, sabe que ahí va la clave
    assert SECRETO not in res.recipe.to_json()


def test_repair_con_secret_params_la_nota_de_un_fallo_no_lleva_el_valor(monkeypatch):
    cfg = Config(headless=Headless.NEW, secret_params=("clave",))

    def _goto_falla(url, **kw):
        raise TimeoutError(f"Timeout 30000ms exceeded navigating to {url}")

    page = FakePage(url="about:blank")
    page.goto = _goto_falla
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda c: _Nav(page))
    falla = {"step_index": 2, "error": "x", "url": f"https://portal.test/panel?clave={SECRETO}"}
    res = repair(_receta(), falla, ScriptedModel([]), config=cfg, params=dict(PARAMS))
    assert not res.ok and "no se pudo reconstruir el estado" in res.note
    assert SECRETO not in res.note


def test_caso_bueno_repair_sin_secret_params_el_prompt_es_el_de_siempre(monkeypatch):
    res, page, model = _reparar(monkeypatch, Config(headless=Headless.NEW))
    assert res.ok and res.recipe.steps[2].selector == "#boton"
    assert f"URL: https://portal.test/panel?clave={SECRETO}&v=1" in model.calls[0]["content"]   # sin declararlo


def test_caso_bueno_repair_el_marcador_del_modelo_queda_en_la_receta(monkeypatch):
    cfg = Config(headless=Headless.NEW, secret_params=("clave",))
    page = FakePage(dom={"#clave2": [{"visible": True}]}, url="https://portal.test/entrar")
    model = ScriptedModel([RepairProposal(diagnosis="el campo cambió", fix_kind="replace_step", action="fill",
                                          selector="#clave2", value="{clave}")])
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda c: _Nav(page))
    res = repair(_receta(), {"step_index": 1, "error": "x", "url": None}, model, config=cfg, params=dict(PARAMS))
    assert res.ok and res.recipe.steps[1].value == "{clave}"          # reusable: el runner lo rellena al correr
