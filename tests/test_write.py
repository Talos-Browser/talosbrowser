"""Pruebas de escritura: PRESS excluido del reconcile, SELECT-por-etiqueta, dedupe de traza,
echo-over-value (pick/date), contenteditable releído por inner_text. Todos son bugs confirmados."""
import pytest
from _fakes import FakePage, FakeTalos

from talos.recipe import Recipe, Step
from talos.runner import RecipeRunner, _StepError


def _runner():
    return RecipeRunner(FakeTalos())


def _vals(**k):
    return {"query": "", "start_url": "", **k}


def _el(**ev):
    return {"visible": True, "eval": ev}


def _trace(*entries):
    return {"submitted": {"trace": list(entries)}}


# --- H2: PRESS no se reconcilia -------------------------------------------------------------------
def test_reconcile_excludes_press():
    page = FakePage(dom={"#c": [{"visible": True, "value": "algo"}]})
    meta = _trace({"idx": 0, "action": "press", "target": "Campo", "selector": "#c", "value": "Enter"})
    assert _runner()._reconcile_writeset(page, meta, {}) == []     # antes: "algo" != "Enter" → cuarentena injusta


# --- SELECT por etiqueta (bug latente) ------------------------------------------------------------
def test_reconcile_select_by_label_matches():
    page = FakePage(dom={"#t": [{"visible": True, "value": "natural", "selected_label": "Persona natural",
                                 "eval": {"tag": "select"}}]})
    meta = _trace({"idx": 0, "action": "select", "target": "Tipo", "selector": "#t", "value": "Persona natural"})
    assert _runner()._reconcile_writeset(page, meta, {}) == []     # se eligió por etiqueta → el eco la acepta


def test_reconcile_select_by_value_matches():
    page = FakePage(dom={"#t": [{"visible": True, "value": "natural", "selected_label": "Persona natural",
                                 "eval": {"tag": "select"}}]})
    meta = _trace({"idx": 0, "action": "select", "target": "Tipo", "selector": "#t", "value": "natural"})
    assert _runner()._reconcile_writeset(page, meta, {}) == []


def test_reconcile_select_wrong_still_caught():
    page = FakePage(dom={"#t": [{"visible": True, "value": "juridica", "selected_label": "Persona jurídica",
                                 "eval": {"tag": "select"}}]})
    meta = _trace({"idx": 0, "action": "select", "target": "Tipo", "selector": "#t", "value": "natural"})
    m = _runner()._reconcile_writeset(page, meta, {})
    assert len(m) == 1 and m[0]["target"] == "Tipo"               # un select REALMENTE equivocado sí se caza


# --- dedupe de traza (relleno-corrección) ---------------------------------------------------------
def test_reconcile_dedupes_keeping_last_write():
    page = FakePage(dom={"#c": [{"visible": True, "value": "nuevo"}]})
    meta = _trace({"idx": 0, "action": "fill", "target": "C", "selector": "#c", "value": "viejo"},
                  {"idx": 1, "action": "fill", "target": "C", "selector": "#c", "value": "nuevo"})
    assert _runner()._reconcile_writeset(page, meta, {}) == []     # antes: la rancia "viejo" != DOM → cuarentena


# --- echo-over-value (PICK/DATE) ------------------------------------------------------------------
def test_reconcile_uses_echo_over_value():
    page = FakePage(dom={"#p": [{"visible": True, "value": "Colombia"}]})
    meta = _trace({"idx": 0, "action": "pick", "target": "País", "selector": "#p",
                   "value": "colom", "echo": "Colombia"})
    assert _runner()._reconcile_writeset(page, meta, {}) == []     # compara contra echo (option), no lo tecleado


# --- contenteditable (H1) -------------------------------------------------------------------------
def test_echo_value_contenteditable_uses_inner_text():
    page = FakePage(dom={"#ed": [{"visible": True, "text": "hola mundo", "eval": {"tag": "div", "editable": True}}]})
    RecipeRunner._echo_value(page, Step(action="fill", target="Cuerpo", value="hola mundo"), 0, {}, "#ed")  # no raise


def test_echo_value_contenteditable_empty_is_caught():
    page = FakePage(dom={"#ed": [{"visible": True, "text": "", "eval": {"tag": "div", "editable": True}}]})
    with pytest.raises(_StepError, match="ECO"):                  # DOM vacío tras escribir → rechazo silencioso
        RecipeRunner._echo_value(page, Step(action="fill", target="Cuerpo", value="hola"), 0, {}, "#ed")


def test_reconcile_contenteditable_uses_inner_text():
    page = FakePage(dom={"#ed": [{"visible": True, "text": "texto", "eval": {"tag": "div", "editable": True}}]})
    meta = _trace({"idx": 0, "action": "fill", "target": "Cuerpo", "selector": "#ed", "value": "texto"})
    assert _runner()._reconcile_writeset(page, meta, {}) == []


def test_apply_fill_contenteditable_types_not_fill():
    page = FakePage(dom={"#ed": [_el(tag="div", editable=True)]})
    r = Recipe("w").fill("Cuerpo", "hola mundo", selector="#ed")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("insert_text", "hola mundo") in page.actions          # teclea de verdad (CDP), no loc.fill()
    assert not any(a[0] == "fill" for a in page.actions)


def test_expect_text_kind_for_contenteditable():
    page = FakePage(dom={"#ed": [{"visible": True, "text": "VIGENTE"}]})
    ok, _ = _runner()._eval_expect(page, {"kind": "text", "sel": "#ed", "eq": "vigente"}, {})
    assert ok is True
