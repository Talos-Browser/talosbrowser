"""Tests de la accion DATE (P7): triple-compare, formateo ISO->display, native vs type, readonly->calendar."""
import pytest
from _fakes import FakePage, FakeTalos

from talos.recipe import DATE, MUTATING_ACTIONS, Recipe
from talos.runner import RecipeRunner, _StepError, _date_ok, _date_triple, _format_iso


def _runner():
    return RecipeRunner(FakeTalos())


def _vals(**k):
    return {"query": "", "start_url": "", **k}


def _el(**ev):
    return {"visible": True, "eval": ev}


# --- puros -----------------------------------------------------------------------------------------
def test_date_triple_and_ok():
    assert _date_triple("17/07/2026", "dd/mm/yyyy") == (17, 7, 2026)
    assert _date_triple("17/7/2026", "dd/mm/yyyy") == (17, 7, 2026)       # mes sin cero
    assert _date_triple("2026-07-17", "yyyy-mm-dd") == (17, 7, 2026)
    assert _date_ok("17/7/2026", "dd/mm/yyyy", "2026-07-17") is True      # tolera reformateo de mascara
    assert _date_ok("18/07/2026", "dd/mm/yyyy", "2026-07-17") is False    # dia distinto se caza


def test_format_iso():
    assert _format_iso("2026-07-17", "dd/mm/yyyy") == "17/07/2026"
    assert _format_iso("2026-07-17", "d/m/yyyy") == "17/7/2026"
    assert _format_iso("2026-07-05", "mm-dd-yyyy") == "07-05-2026"


# --- accion ----------------------------------------------------------------------------------------
def test_date_roundtrip_and_hash():
    r = Recipe("w").date("Fecha", "2026-07-17", selector="#f", via="type", date_format="dd/mm/yyyy")
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].action == DATE and r2.steps[0].date_format == "dd/mm/yyyy" and DATE in MUTATING_ACTIONS
    r3 = r.copy()
    r3.steps[0].date_format = "mm/dd/yyyy"
    assert r3.structural_hash() != r.structural_hash()


def test_date_native_fills_iso():
    page = FakePage(dom={"#f": [_el(tag="input", type="date")]})          # kind 'special' → native
    r = Recipe("w").date("Fecha", "2026-07-17", selector="#f")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("fill", "#f", "2026-07-17") in page.actions


def test_date_type_press_sequentially_formatted():
    page = FakePage(dom={"#f": [_el(tag="input", type="text")]})          # texto → type
    r = Recipe("w").date("Fecha", "2026-07-17", selector="#f", date_format="dd/mm/yyyy")
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("type", "#f", "17/07/2026") in page.actions                  # ISO -> display


def test_date_readonly_suggests_calendar():
    page = FakePage(dom={"#f": [_el(tag="input", type="text", readonly=True)]})
    r = Recipe("w").date("Fecha", "2026-07-17", selector="#f")
    with pytest.raises(_StepError, match="calendar"):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)


def test_date_bad_iso_rejected():
    page = FakePage(dom={"#f": [_el(tag="input", type="text")]})
    r = Recipe("w").date("Fecha", "17/07/2026", selector="#f")            # NO es ISO
    with pytest.raises(_StepError, match="ISO"):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
