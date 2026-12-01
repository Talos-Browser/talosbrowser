"""Tests de pick v2 (P4): option != texto tecleado, min_chars, Escape antes de NO_MATCH, aria-controls/
aria-activedescendant. Unitarios con FakePage."""
import pytest
from _fakes import FakePage, FakeTalos

from talos.recipe import Recipe
from talos.runner import RecipeRunner, _StepError

_OSEL = '[role="option"], li[role="option"], [role="listbox"] li, .autocomplete-option'


def _runner():
    return RecipeRunner(FakeTalos())


def _vals(**k):
    return {"query": "", "start_url": "", **k}


def _el(**ev):
    return {"visible": True, "eval": ev}


def test_pick_option_distinct_from_typed_roundtrip_and_hash():
    r = Recipe("w").pick("País", "colom", selector="#p", option="Colombia", min_chars=3)
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].value == "colom" and r2.steps[0].option == "Colombia" and r2.steps[0].min_chars == 3
    r3 = r.copy()
    r3.steps[0].option = "Chile"
    assert r3.structural_hash() != r.structural_hash()        # option cambia el hash (decertifica)


def test_pick_min_chars_fail_fast():
    page = FakePage(dom={"#p": [_el(tag="input", type="text")]})
    r = Recipe("w").pick("País", "co", selector="#p", option="Colombia", min_chars=3)
    with pytest.raises(_StepError, match="min_chars"):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)


def test_pick_partial_type_selects_full_option():
    page = FakePage(dom={"#p": [_el(tag="input", type="text")],
                         _OSEL: [{"visible": True, "text": "Colombia"}, {"visible": True, "text": "Colombia Britanica"}]})
    r = Recipe("w").pick("País", "colom", selector="#p", option="Colombia")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("click", _OSEL) in page.actions                   # clickeó la opción EXACTA (no "Colombia Britanica")


def test_pick_no_match_dismisses_with_escape_and_raises():
    page = FakePage(dom={"#p": [_el(tag="input", type="text")], _OSEL: [{"visible": True, "text": "Chile"}]})
    r = Recipe("w").pick("País", "colom", selector="#p", option="Colombia")
    with pytest.raises(_StepError, match="NO_MATCH"):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("press", "#p", "Escape") in page.actions          # Escape ANTES de rendirse (no commit fantasma)


def test_pick_panel_reads_aria_controls():
    page = FakePage(dom={"#p": [{"visible": True, "attrs": {"aria-controls": "lb"}}], "#lb": [{"visible": True}]})
    panel = RecipeRunner._pick_panel(page, page.locator("#p").first)
    assert panel is not None


def test_pick_panel_none_without_aria_controls():
    page = FakePage(dom={"#p": [{"visible": True}]})
    assert RecipeRunner._pick_panel(page, page.locator("#p").first) is None


def test_pick_active_text_by_activedescendant():
    page = FakePage(dom={"#p": [{"visible": True, "attrs": {"aria-activedescendant": "opt-1"}}],
                         "#opt-1": [{"visible": True, "text": "Colombia"}]})
    assert RecipeRunner._pick_active_text(page, page.locator("#p").first, None) == "Colombia"


def test_pick_keyboard_mode_arrows_to_active_and_enters():
    # mode='keyboard': ArrowDown mueve activedescendant a "Colombia" → Enter
    page = FakePage(dom={"#p": [{"visible": True, "attrs": {"aria-activedescendant": "opt-0"}}],
                         "#opt-0": [{"visible": True, "text": "Colombia"}],
                         _OSEL: [{"visible": True, "text": "Colombia"}]})
    r = Recipe("w").pick("País", "colom", selector="#p", option="Colombia", mode="keyboard")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("press", "#p", "ArrowDown") in page.actions and ("press", "#p", "Enter") in page.actions
