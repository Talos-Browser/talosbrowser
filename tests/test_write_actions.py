"""Tests de las acciones de escritura F4: CHECK, SELECT-escalera, PICK (typeahead). Unitarios con FakePage."""
import pytest
from _fakes import FakePage, FakeTalos

from talos.recipe import CHECK, MUTATING_ACTIONS, PICK, Recipe
from talos.runner import RecipeRunner, _StepError

_OSEL = '[role="option"], li[role="option"], [role="listbox"] li, .autocomplete-option'


def _runner():
    return RecipeRunner(FakeTalos())


def _vals(**k):
    return {"query": "", "start_url": "", **k}


def _el(**eval_info):
    return {"visible": True, "eval": eval_info}


# --- CHECK ----------------------------------------------------------------------------------------
def test_check_action_marks():
    page = FakePage(dom={"#a": [_el(tag="input", type="checkbox")]})
    r = Recipe("w").check("Acepto", "si", selector="#a")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("check", "#a", True) in page.actions


def test_check_action_unmarks():
    page = FakePage(dom={"#a": [_el(tag="input", type="checkbox")]})
    r = Recipe("w").check("Acepto", "no", selector="#a")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("check", "#a", False) in page.actions


def test_check_blocked_in_readonly_mode():
    page = FakePage(dom={"#a": [_el(tag="input", type="checkbox")]})
    r = Recipe("w").check("A", "si", selector="#a")
    with pytest.raises(_StepError):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), allow_mutation=False)


# --- SELECT escalera ------------------------------------------------------------------------------
def test_select_ladder_uses_value_first():
    page = FakePage(dom={"#t": [_el(tag="select")]})
    r = Recipe("w").select("Tipo", "natural", selector="#t")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("select", "#t", "natural") in page.actions


def test_apply_select_falls_back_to_label():
    calls = []

    class _Loc:
        def select_option(self, val=None, label=None):
            if label is None:                     # primer intento (por value) → falla
                raise RuntimeError("no option with that value")
            calls.append(("label", label))
    RecipeRunner._apply_select(_Loc(), "Persona Natural")
    assert calls == [("label", "Persona Natural")]         # cayó a etiqueta visible


# --- PICK (matching de opciones, sin navegador) ---------------------------------------------------
def test_pick_option_matches_exact_normalized():
    page = FakePage(dom={_OSEL: [{"visible": True, "text": "Colombia"},
                                 {"visible": True, "text": "Costa Rica"}]})
    o = RecipeRunner._pick_option(page, "colombia")        # normaliza (case/espacios)
    assert o is not None and o.inner_text() == "Colombia"


def test_pick_option_no_match_returns_none():
    page = FakePage(dom={_OSEL: [{"visible": True, "text": "Colombia"}]})
    assert RecipeRunner._pick_option(page, "Panama") is None


def test_pick_option_skips_substring_only_match():
    # "Col" NO debe casar "Colombia" (elegimos la EXACTA, no la "menos mala") — doctrina None-of-the-above
    page = FakePage(dom={_OSEL: [{"visible": True, "text": "Colombia"}]})
    assert RecipeRunner._pick_option(page, "Col") is None


def test_enumerate_options_lists_visible():
    page = FakePage(dom={_OSEL: [{"visible": True, "text": "Colombia"}, {"visible": True, "text": "Chile"}]})
    assert RecipeRunner._enumerate_options(page) == ["Colombia", "Chile"]


def test_pick_no_match_raises_with_options_listed():
    # el input resuelve (#p) pero no aparecen opciones que casen → NO_MATCH con la lista en el mensaje
    page = FakePage(dom={"#p": [_el(tag="input", type="text")],
                         _OSEL: [{"visible": True, "text": "Chile"}]})
    r = Recipe("w").pick("País", "Colombia", selector="#p")
    with pytest.raises(_StepError, match="NO_MATCH"):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)


# --- roundtrip/hash de las acciones nuevas --------------------------------------------------------
def test_pick_check_roundtrip_and_are_mutating():
    r = Recipe("w").pick("País", "Colombia", selector="#p").check("Acepto", "si", selector="#a")
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].action == PICK and r2.steps[0].value == "Colombia"
    assert r2.steps[1].action == CHECK
    assert PICK in MUTATING_ACTIONS and CHECK in MUTATING_ACTIONS


def test_upload_via_roundtrip_and_hash():
    r = Recipe("w", params=["f"]).upload("Soporte", "{f}", selector="#file", via="chooser")
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].via == "chooser"
    r3 = r.copy()
    r3.steps[0].via = "input"
    assert r3.structural_hash() != r.structural_hash()    # via es ESTRUCTURAL (cambia cómo se sube)
