"""Tests del FILL consciente del widget (F1a del techo de escritura): reencaminar select/checkbox,
diagnosticar readonly, mode='type'. Unitarios con FakePage (sin navegador)."""
import pytest
from _fakes import FakePage, FakeTalos

from talos.recipe import Recipe
from talos.runner import RecipeRunner, _StepError, _probe_widget, _truthy, _widget_kind


def _runner():
    return RecipeRunner(FakeTalos())


def _vals(**k):
    return {"query": "", "start_url": "", **k}


def _el(**eval_info):
    return {"visible": True, "eval": eval_info}


def test_fill_on_select_reroutes_to_select_option():
    page = FakePage(dom={"#tipo": [_el(tag="select")]})
    r = Recipe("d").fill("Tipo", "natural", selector="#tipo")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("select", "#tipo", "natural") in page.actions       # reencaminado
    assert ("fill", "#tipo", "natural") not in page.actions      # NO se usó fill (habría lanzado)


def test_fill_on_checkbox_reroutes_to_set_checked():
    page = FakePage(dom={"#ac": [_el(tag="input", type="checkbox")]})
    r = Recipe("d").fill("Acepto", "si", selector="#ac")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("check", "#ac", True) in page.actions


def test_fill_on_checkbox_with_falsy_value_unchecks():
    page = FakePage(dom={"#ac": [_el(tag="input", type="checkbox")]})
    r = Recipe("d").fill("Acepto", "no", selector="#ac")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("check", "#ac", False) in page.actions


def test_fill_on_role_checkbox_reroutes():
    page = FakePage(dom={"#ac": [_el(tag="div", role="checkbox")]})
    r = Recipe("d").fill("Acepto", "1", selector="#ac")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("check", "#ac", True) in page.actions


def test_fill_readonly_text_raises_diagnostic():
    page = FakePage(dom={"#f": [_el(tag="input", type="text", readonly=True)]})
    r = Recipe("d").fill("Fecha", "01/01/2020", selector="#f")
    with pytest.raises(_StepError, match="readonly"):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert not any(a[0] in ("fill", "type") for a in page.actions)   # NO escribió nada


def test_fill_mode_type_clears_then_press_sequentially():
    page = FakePage(dom={"#f": [_el(tag="input", type="text")]})
    r = Recipe("d").fill("Doc", "123", selector="#f", mode="type")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("type", "#f", "123") in page.actions
    assert ("fill", "#f", "") in page.actions                    # limpió primero (anti-concatenación)


def test_date_input_fills_directly():
    page = FakePage(dom={"#d": [_el(tag="input", type="date")]})
    r = Recipe("d").fill("Fecha", "2020-01-01", selector="#d")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("fill", "#d", "2020-01-01") in page.actions          # date se llena directo (PW valida)


def test_plain_text_fill_unchanged():
    page = FakePage(dom={"#f": [_el(tag="input", type="text")]})
    r = Recipe("d").fill("Doc", "123", selector="#f")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("fill", "#f", "123") in page.actions


def test_no_probe_info_defaults_to_text_fill():
    # sin "eval" (probe → None): comportamiento clásico, no rompe recetas de LECTURA existentes
    page = FakePage(dom={"#c": [{"visible": True}]})
    r = Recipe("d").fill("Cédula", "{query}", selector="#c")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(query="999"), True)
    assert ("fill", "#c", "999") in page.actions


# --- unidades de los clasificadores ---------------------------------------------------------------
def test_widget_kind_classifier():
    assert _widget_kind({"tag": "select"}) == "select"
    assert _widget_kind({"tag": "input", "type": "checkbox"}) == "checkbox"
    assert _widget_kind({"tag": "input", "type": "radio"}) == "radio"
    assert _widget_kind({"tag": "input", "type": "file"}) == "file"
    assert _widget_kind({"tag": "input", "type": "date"}) == "special"
    assert _widget_kind({"tag": "input", "type": "text"}) == "text"
    assert _widget_kind({"tag": "textarea"}) == "text"
    assert _widget_kind({"tag": "div", "editable": True}) == "contenteditable"
    assert _widget_kind({"tag": "div", "role": "checkbox"}) == "checkbox"
    assert _widget_kind(None) == "text"


def test_truthy_helper():
    assert _truthy("si") and _truthy("true") and _truthy("1") and _truthy("x")
    assert not _truthy("") and not _truthy("no") and not _truthy("false")
    assert not _truthy("0") and not _truthy("off") and not _truthy(None)


def test_probe_widget_handles_evaluate_failure():
    class _Boom:
        def evaluate(self, js):
            raise RuntimeError("no DOM")
    assert _probe_widget(_Boom()) is None                        # degrada limpio → luego kind='text'
