"""``repair`` no abre un esquema que no es la web al reconstruir el estado. Lo que abre lo lee el
modelo, así que una receta ajena con ``goto file:///…`` le mandaba un archivo local; ``Config.goto_any_scheme``
lo permite, como en el runner."""
from __future__ import annotations

from contextlib import contextmanager

from _fakes import FakePage, ScriptedModel

from talos.agent import RepairProposal, repair
from talos.config import Config
from talos.recipe import Recipe

LOCAL = "file:///C:/Windows/win.ini"


class _Browser:
    def __init__(self, page):
        self._p = page

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        class _Ctx:
            pages = [self._p]
        yield _Ctx()


def _reparar(monkeypatch, failure, propuestas, cfg=None, receta=None):
    page = FakePage(dom={"#nuevo": [{"visible": True, "text": "Buscar"}]}, eval_value="md")
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda c: _Browser(page))
    if receta is None:
        receta = Recipe("x", start_url="https://e.test")
        receta.goto(LOCAL).click("Buscar", selector="#viejo")
    model = ScriptedModel(propuestas)
    return repair(receta, failure, model, config=cfg or Config(), max_attempts=2), page, model


def test_replay_omite_el_goto_local_y_lo_hace_con_goto_any_scheme(monkeypatch):
    prop = [RepairProposal(diagnosis="d", fix_kind="new_selector", selector="#nuevo")]
    res, page, _ = _reparar(monkeypatch, {"step_index": 1, "error": "x", "url": None}, prop)
    assert res.ok and not any(a[0] == "goto" for a in page.actions)
    res, page, _ = _reparar(monkeypatch, {"step_index": 1, "error": "x", "url": None}, prop,
                            cfg=Config(goto_any_scheme=True))
    assert res.ok and ("goto", LOCAL) in page.actions


def test_url_del_fallo_local_no_se_abre(monkeypatch):
    prop = [RepairProposal(diagnosis="d", fix_kind="new_selector", selector="#nuevo")]
    res, page, model = _reparar(monkeypatch, {"step_index": 1, "error": "x", "url": "view-source:https://e.test"}, prop)
    assert not res.ok and "no se pudo reconstruir el estado" in res.note and "goto_any_scheme" in res.note
    assert page.actions == [] and model.calls == []                  # ni navegó ni le mandó nada al modelo


def test_parche_que_deja_un_goto_local_no_se_da_por_reparado(monkeypatch):
    # RepairProposal no trae URL: un replace_step a goto conserva la del paso, que aquí ya es local
    receta = Recipe("x", start_url="https://e.test")
    receta.goto("https://e.test/a").goto(LOCAL).click("Buscar", selector="#viejo")
    prop = [RepairProposal(diagnosis="d", fix_kind="replace_step", action="goto", wait_for="load")] * 2
    fallo = {"step_index": 1, "error": "x", "url": "https://e.test/a"}
    res, _, model = _reparar(monkeypatch, fallo, list(prop), receta=receta)
    assert not res.ok and "goto fuera de la web rechazada" in model.calls[1]["content"]
    res, _, _ = _reparar(monkeypatch, fallo, list(prop), cfg=Config(goto_any_scheme=True), receta=receta)
    assert res.ok and res.recipe.steps[1].url == LOCAL
