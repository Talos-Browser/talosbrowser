"""Cobertura final del runner: ramas que quedaban sueltas (reanudación, contratos, ledger ausente, login que falla,
upload con expect, widgets de fecha/typeahead que no responden). Cada una afirma el efecto observable."""
from __future__ import annotations

import types

import pytest
from _fakes import FakeLocator
from test_cobertura_runner import CPage, RPage, _install_browser, _talos
from test_cobertura_runner3 import _Sub
from test_cobertura_runner5 import OPT, _date_env, _pick_env, _w

from talos import runner as R
from talos.journal import DONE, Journal
from talos.recipe import Recipe, Step
from talos.runner import RecipeRunner, _StepError


def _rr(tmp_path, **cfg):
    return RecipeRunner(_talos(tmp_path, **cfg))


# --------------------------------------------------------------------------------------------------
# reanudación y robots
# --------------------------------------------------------------------------------------------------
def test_reanudar_salta_lo_hecho_rebobinando_al_ultimo_goto_y_no_reabre_la_sesion(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#d": [{"text": "V"}]})
    _install_browser(monkeypatch, page)
    r = Recipe("rs", start_url="https://p/a", logged_in_when="#avatar")
    r.goto("https://p/a").fill("c", "x", selector="#c")
    r.goto("https://p/b")
    r.add_field("dato", "d", selector="#d", optional=False)
    j = Journal("rs", "q", recipe_hash=r.structural_hash())
    for k, s in enumerate(r.steps):
        j.record(k, s.action, DONE)
    res = _rr(tmp_path).run(r, "q", journal=j, resume=True)
    assert res.ok is True and res.data == {"dato": "V"}
    assert res.meta["resumed_from"] == 2                                   # rebobinó al último GOTO
    assert page.actions == [("goto", "https://p/b"), ("wait_load", "domcontentloaded")] or \
        [a for a in page.actions if a[0] == "goto"] == [("goto", "https://p/b")]   # no repitió ni el fill ni la sesión


def test_robots_que_permite_deja_seguir(monkeypatch, tmp_path):
    page = CPage({"#d": [{"text": "V"}]})
    _install_browser(monkeypatch, page)
    rr = _rr(tmp_path)
    rr._robots_checker = types.SimpleNamespace(proxy=None, can_fetch=lambda u: True)
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x")
    r.add_field("dato", "d", selector="#d", optional=False)
    assert rr.run(r, "q", respect_robots=True).ok is True


def test_extraccion_final_no_pisa_un_dato_acumulado_con_un_none(monkeypatch, tmp_path):
    page = CPage({"#d": [{"text": "V"}]})                                  # '#o' no existe en la extracción final
    _install_browser(monkeypatch, page)
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x").add_step("extract")
    r.add_field("dato", "d", selector="#d", optional=False)
    r.add_field("otro", "o", selector="#o")
    page.dom["#d"][0]["text"] = "V"
    res = _rr(tmp_path).run(r, "q")
    assert res.ok is True and res.data == {"dato": "V", "otro": None}      # RN-02: lo no hallado, None


# --------------------------------------------------------------------------------------------------
# certificación sin submit alcanzado, transporte no aprendido
# --------------------------------------------------------------------------------------------------
def test_certificacion_cuyo_submit_se_salta_no_certifica_ni_es_exito(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#e": [{}]}, handlers={"checkValidity": True, "aria-invalid": []})
    _install_browser(monkeypatch, page)
    r = Recipe("w", start_url="https://p/x", submit_gate={"require_certification": True})
    r.goto("https://p/x").fill("c", "{query}", selector="#c")
    r.click("Enviar", selector="#e", submit=True, when="visible:#no-esta")   # el submit nunca se alcanza
    res = _rr(tmp_path).run(r, "1", submit_ledger=tmp_path / "l")
    assert res.ok is False and "certified_hash" not in res.updated_recipe.meta   # sin gate verde no se certifica
    assert ("click", "#e") not in page.actions


def test_maybe_learn_transport_sin_nada_que_aprender_deja_la_receta_igual(monkeypatch):
    import talos.transport as T
    monkeypatch.setattr(T, "learn_transport", lambda *a, **k: None)
    rec = Recipe("t")
    RecipeRunner(types.SimpleNamespace())._maybe_learn_transport(
        rec, types.SimpleNamespace(harvest=lambda: []), {}, {}, "q")
    assert rec.transport is None


# --------------------------------------------------------------------------------------------------
# contratos / PDF / sombra
# --------------------------------------------------------------------------------------------------
def test_contratos_campos_sin_patron_listas_validas_y_listas_con_violaciones(tmp_path):
    rr = _rr(tmp_path)
    r = Recipe("c")
    r.add_field("libre", "x")                                                # sin patrón: no se toca
    r.add_field("ids", "x", many=True, pattern=r"^\d+$")
    r.add_field("ok", "x", many=True, pattern=r"^\d+$")
    accum = {"libre": "cualquier cosa", "ids": ["1", "x2", "3"], "ok": ["4", "5"]}
    meta: dict = {}
    c = rr._check_contracts(RPage(), r, accum, "", meta)
    assert accum["ids"] == ["1", "3"] and accum["ok"] == ["4", "5"] and accum["libre"] == "cualquier cosa"
    assert c["pattern_violations"] == ["ids"]
    accum2 = {"ids": ["x", "y"]}
    r2 = Recipe("c")
    r2.add_field("ids", "x", many=True, pattern=r"^\d+$")
    rr._check_contracts(RPage(), r2, accum2, "", {})
    assert accum2["ids"] is None                                             # ningún elemento cumple → None, no []


def test_extract_pdf_ignora_lo_vacio_y_lo_ya_hallado(monkeypatch, tmp_path):
    import talos.ladder as ld
    rr = _rr(tmp_path)
    rr.talos.ocr = object()
    page = RPage()
    page.context = types.SimpleNamespace(request=types.SimpleNamespace(get=lambda url: types.SimpleNamespace(
        body=lambda: b"%PDF")))
    r = Recipe("p")
    r.add_field("a", "x")
    r.add_field("b", "x")
    monkeypatch.setattr(ld, "ocr_extract", lambda data, pend, model, ocr: {"a": "", "b": "B"})
    accum = {"a": None, "b": None}
    meta = {"field_rungs": {}}
    rr._extract_pdf(page, r, accum, meta)
    assert accum == {"a": None, "b": "B"} and meta["field_rungs"] == {"b": "ocr"}   # lo vacío no cuenta como dato


# --------------------------------------------------------------------------------------------------
# _do_submit sin ledger (llamada directa): las mismas decisiones, sin escribir en ningún ledger
# --------------------------------------------------------------------------------------------------
class _SubSinLedger(_Sub):
    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        self.ledger = None


def test_submit_sin_ledger_testigo_presente_salta_y_sin_testigo_queda_ambiguo(tmp_path):
    e = _SubSinLedger(tmp_path, dom={"#c": [{}], "#e": [{}], "#ok": [{}]}, expect_after="visible:#ok")
    assert e.submit() is None and e.meta["submit_outcome"] == "already_done" and not e.clicked()
    e2 = _SubSinLedger(tmp_path)
    res = e2.submit()
    assert e2.clicked() and res.ambiguous is True and e2.meta["submit_outcome"] == "uncertain"


def test_submit_sin_ledger_confirmado_y_fallos_pre_y_post_despacho(tmp_path, monkeypatch):
    e = _SubSinLedger(tmp_path, expect_after="visible:#ok")
    e.page.on_click = lambda sel: e.page.dom.update({"#ok": [{}]})
    from test_cobertura_runner3 import _CL

    class _P(type(e.page)):
        def locator(self, selector):
            return _CL(self, selector, self.dom.get(selector, []))

    e.page.__class__ = _P
    assert e.submit() is None and e.meta["submit_outcome"] == "committed"
    pre = _SubSinLedger(tmp_path)
    monkeypatch.setattr(pre.rr, "_exec_submit_click", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    r1 = pre.submit()
    assert r1.ok is False and pre.meta["submit_outcome"] == "failed_not_sent"
    post = _SubSinLedger(tmp_path)

    def _post(*a, **k):
        post.meta["_submit_dispatched"] = True
        raise TimeoutError("lento")

    monkeypatch.setattr(post.rr, "_exec_submit_click", _post)
    r2 = post.submit()
    assert r2.ambiguous is True and post.meta["submit_outcome"] == "uncertain"


def test_confirm_submit_popup_sin_testigo_o_que_revienta_no_confirma(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    r = Recipe("w", submit_gate={"expect_after": "visible:#ok", "confirm_timeout_ms": 500})
    r.click("Enviar", selector="#e", submit=True)
    principal = CPage({})
    popup = CPage({})
    principal.context = types.SimpleNamespace(pages=[principal, popup])
    assert rr._confirm_submit(principal, r, r.steps[0], {}) is None          # el popup tampoco lo muestra
    real = rr._eval_guard_ex

    def _solo_popup_revienta(p, *a, **k):
        if p is popup:
            raise RuntimeError("popup cerrado")
        return real(p, *a, **k)

    monkeypatch.setattr(rr, "_eval_guard_ex", _solo_popup_revienta)
    assert rr._confirm_submit(principal, r, r.steps[0], {}) is None


# --------------------------------------------------------------------------------------------------
# login que falla, crawl con clic roto, upload con expect
# --------------------------------------------------------------------------------------------------
def test_login_step_que_falla_corta_los_siguientes_pero_espera_el_final(tmp_path, monkeypatch, caplog):
    rr = _rr(tmp_path)
    r = Recipe("l")
    r.login_steps = [Step(action="fill", selector="#u", value="x"), Step(action="click", selector="#b"),
                     Step(action="click", selector="#c")]
    visto = []

    def _exec(page, recipe, i, st, vals, allow, *a, **k):
        visto.append(st.selector)
        if st.selector == "#b":
            raise _StepError("no está")

    monkeypatch.setattr(rr, "_exec_step", _exec)
    page = RPage()
    with caplog.at_level("WARNING"):
        rr._run_login_steps(page, r, {})
    assert visto == ["#u", "#b"] and "login_step 'click' falló" in caplog.text   # '#c' no se intenta tras el fallo
    assert ("wait_load", "networkidle") in page.actions


def test_crawl_clic_que_revienta_termina_sin_perder_lo_acumulado(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    r = Recipe("c")
    r.add_field("items", "x", selector=".item", many=True)
    r.paginate("#sig", max_pages=3)
    page = RPage()
    monkeypatch.setattr(R, "resolve_selector", lambda *a, **k: types.SimpleNamespace(selector="#sig"))
    page.locator = lambda s: (_ for _ in ()).throw(RuntimeError("clic roto"))
    accum = {"items": ["a"]}
    meta: dict = {}
    rr._crawl_pages(page, r, accum, meta)
    assert accum == {"items": ["a"]} and meta["pages_crawled"] == 1


def test_crawl_convierte_un_escalar_previo_en_lista_al_acumular(tmp_path, monkeypatch):
    from test_cobertura_runner4 import PagPage, _lista
    page = PagPage([["a"], ["b"]])
    accum = {"items": "a"}
    _rr(tmp_path)._crawl_pages(page, _lista(), accum, {})
    assert accum["items"] == ["a", "b"]


def test_upload_expect_cumplido_y_no_cumplido(tmp_path):
    rr = _rr(tmp_path)
    r = Recipe("u")
    meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None, "write_recipe": True}
    page = RPage({"#f": [{}], "#ok": [{}]})
    st = Step(action="upload", selector="#f", value="a.pdf", expect={"kind": "visible", "sel": "#ok"})
    rr._exec_step(page, r, 0, st, {}, True, {}, meta)
    st2 = Step(action="upload", selector="#f", value="a.pdf", expect={"kind": "visible", "sel": "#nada"})
    with pytest.raises(_StepError, match="expect no se cumplió"):
        rr._exec_step(page, r, 0, st2, {}, True, {}, meta)


# --------------------------------------------------------------------------------------------------
# _act semántico: expect que pasa / campo no hallado
# --------------------------------------------------------------------------------------------------
def test_act_fill_semantico_con_expect_cumplido_y_campo_no_hallado(tmp_path, monkeypatch):
    page = RPage({"#x": [{"value": "9"}]})
    loc = FakeLocator(page, "#x", page.dom["#x"])
    monkeypatch.setattr(R, "resolve_selector", lambda *a, **k: None)
    monkeypatch.setattr(R, "resolve_selector_discover", lambda *a, **k: (None, None))   # heal_fingerprint (defecto)
    monkeypatch.setattr(R.L, "field", lambda root, target: loc)
    rr = _rr(tmp_path)
    st = Step(action="fill", target="C", value="9", expect={"kind": "value", "sel": "#x", "eq": "9"})
    assert rr._act(page, Recipe("r"), 0, st, {}, {"selector_sources": {}, "write_recipe": True}) is None
    monkeypatch.setattr(R.L, "field", lambda root, target: None)
    with pytest.raises(_StepError, match="no se pudo resolver"):
        rr._act(page, Recipe("r"), 0, st, {}, {"selector_sources": {}, "write_recipe": True})
    monkeypatch.setattr(R.L, "select_field", lambda root, target: None)
    with pytest.raises(_StepError, match="no se pudo resolver"):
        rr._act(page, Recipe("r"), 0, Step(action="select", target="C", value="9"), {},
                {"selector_sources": {}, "write_recipe": True})


def test_act_select_semantico_con_expect_cumplido(tmp_path, monkeypatch):
    page = RPage({"#s": [{"value": "B"}]})
    sel = FakeLocator(page, "#s", page.dom["#s"])
    monkeypatch.setattr(R, "resolve_selector", lambda *a, **k: None)
    monkeypatch.setattr(R.L, "select_field", lambda root, target: sel)
    sel.select_option = lambda *a, **k: None
    st = Step(action="select", target="C", value="B", expect={"kind": "value", "sel": "#s", "eq": "B"})
    assert _rr(tmp_path)._act(page, Recipe("r"), 0, st, {}, {"selector_sources": {}, "write_recipe": True}) is None


# --------------------------------------------------------------------------------------------------
# fecha y typeahead: widgets que no responden a fill('') / Tab / Escape
# --------------------------------------------------------------------------------------------------
def test_date_widget_que_rechaza_fill_vacio_y_tab_se_escribe_igual(tmp_path, monkeypatch):
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="17/07/2026"))
    orig_fill = FakeLocator.fill

    def _fill(self, v):
        if v == "":
            raise RuntimeError("no editable")
        orig_fill(self, v)

    monkeypatch.setattr(FakeLocator, "fill", _fill)
    monkeypatch.setattr(FakeLocator, "press", lambda self, k: (_ for _ in ()).throw(RuntimeError("sin tab")))
    monkeypatch.setattr(FakeLocator, "input_value", lambda self: "17/07/2026")
    assert rr._do_date(page, r, 0, r.steps[0], {}, meta) is not None
    assert ("type", "#f", "17/07/2026") in page.actions


def test_date_via_explicito_expect_cumplido_y_login_sin_traza(tmp_path):
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="x"), via="type",
                                  expect={"kind": "visible", "sel": "#f"})
    assert rr._do_date(page, r, 0, r.steps[0], {}, meta) is not None
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="17/07/2026"))
    assert rr._do_date(page, r, -1, r.steps[0], {}, meta) is not None       # paso de login (i<0): sin traza, sin eco
    assert "submitted" not in meta


def test_pick_expect_cumplido_fill_vacio_que_falla_y_aria_activedescendant_inexistente(tmp_path, monkeypatch):
    rr, page, r, meta = _pick_env(tmp_path, ["Colombia"], expect={"kind": "visible", "sel": "#cb"})
    monkeypatch.setattr(FakeLocator, "fill", lambda self, v: (_ for _ in ()).throw(RuntimeError("x")))
    assert rr._do_pick(page, r, 0, r.steps[0], {}, meta) is not None
    inp = FakeLocator(RPage(), "#cb", [{"attrs": {"aria-activedescendant": "fantasma"}}])
    assert RecipeRunner._pick_active_text(RPage({}), inp, None) is None      # el id no existe: «no se sabe»


def test_pick_option_con_un_elemento_que_revienta_sigue_con_los_demas():
    page = RPage({OPT: [{"text": "Roto", "visible": True}, {"text": "Bueno", "visible": True}]})
    orig = page.locator

    def _loc(sel):
        loc = orig(sel)
        if sel == OPT:
            base_nth = loc.nth

            def nth(j):
                o = base_nth(j)
                if j == 0:
                    o.inner_text = lambda: (_ for _ in ()).throw(RuntimeError("desmontado"))
                return o

            loc.nth = nth
        return loc

    page.locator = _loc
    assert RecipeRunner._pick_option(page, "Bueno") is not None
