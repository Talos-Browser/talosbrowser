"""Tests de la VERIFICACIÓN por paso (F1b): traza ordenada, eco estricto, expect estructurado,
exclusión de login, scoping a recetas de escritura. Unitarios con FakePage (sin navegador)."""
import pytest
from _fakes import FakePage, FakeTalos

from talos.recipe import Recipe, Step
from talos.runner import RecipeRunner, _StepError


def _runner():
    return RecipeRunner(FakeTalos())


def _meta(write=False):
    m = {"selector_sources": {}, "field_rungs": {}, "captcha": None}
    if write:
        m["write_recipe"] = True
    return m


def _vals(**k):
    return {"query": "", "start_url": "", **k}


def _el(**eval_info):
    return {"visible": True, "eval": eval_info}


# --- traza ORDENADA del write-set -----------------------------------------------------------------
def test_trace_records_ordered_writes_with_index():
    page = FakePage(dom={"#c": [_el(tag="input", type="text")], "#t": [_el(tag="select")],
                         "#e": [_el(tag="input", type="text")]})
    r = (Recipe("w").fill("Cédula", "{q}", selector="#c")
         .select("Tipo", "natural", selector="#t").press("Doc", "Enter", selector="#e"))
    meta = _meta()
    run = _runner()
    for i in range(3):
        run._exec_step(page, r, i, r.steps[i], _vals(q="123"), True, meta=meta)
    trace = meta["submitted"]["trace"]
    assert [e["idx"] for e in trace] == [0, 1, 2]                 # ORDEN por índice, sin colisión
    assert trace[0]["action"] == "fill" and trace[0]["value"] == "123"
    assert trace[1]["action"] == "select" and trace[1]["value"] == "natural"   # SELECT sí se traza
    assert trace[2]["action"] == "press" and trace[2]["value"] == "Enter"      # PRESS sí se traza


def test_trace_excludes_login_steps():
    meta = _meta()
    RecipeRunner._trace_write(meta, -1, Step(action="fill", target="user", value="admin"), {}, "#u")
    assert "trace" not in meta.get("submitted", {})              # login (i<0) NO entra al write-set


def test_trace_records_upload_files():
    meta = _meta()
    RecipeRunner._trace_write(meta, 2, Step(action="upload", target="Soporte", value="{f}"),
                              {"f": "/a.pdf"}, "#file", files=["/a.pdf"])
    e = meta["submitted"]["trace"][0]
    assert e["idx"] == 2 and e["action"] == "upload" and e["files"] == ["/a.pdf"]


def test_repeated_targets_do_not_collide_in_trace():
    meta = _meta()
    for i in range(2):
        RecipeRunner._trace_write(meta, i, Step(action="fill", target="Item", value=f"v{i}"), {}, f"#i{i}")
    vals = [e["value"] for e in meta["submitted"]["trace"]]
    assert vals == ["v0", "v1"]                                  # dos "Item" NO se pisan (el dict sí lo haría)


# --- eco estricto ---------------------------------------------------------------------------------
def test_echo_value_passes_on_match():
    page = FakePage(dom={"#c": [{"visible": True, "value": "123"}]})
    RecipeRunner._echo_value(page, Step(action="fill", target="X", value="123"), 0, {}, "#c")  # no raise


def test_echo_value_raises_on_mismatch_wrong_field():
    page = FakePage(dom={"#c": [{"visible": True, "value": "OTRO"}]})
    with pytest.raises(_StepError, match="ECO"):
        RecipeRunner._echo_value(page, Step(action="fill", target="Cédula", value="123"), 0, {}, "#c")


def test_echo_value_raises_on_empty_silent_reject():
    page = FakePage(dom={"#c": [{"visible": True, "value": ""}]})
    with pytest.raises(_StepError, match="ECO"):
        RecipeRunner._echo_value(page, Step(action="fill", target="X", value="123"), 0, {}, "#c")


def test_echo_checkbox_state_match_and_mismatch():
    page = FakePage(dom={"#a": [{"visible": True, "checked": True, "eval": {"tag": "input", "type": "checkbox"}}]})
    RecipeRunner._echo_value(page, Step(action="fill", target="Acepto", value="si"), 0, {}, "#a")  # ok: on==on
    with pytest.raises(_StepError):
        RecipeRunner._echo_value(page, Step(action="fill", target="Acepto", value="no"), 0, {}, "#a")  # off!=on


def test_echo_unreadable_does_not_block():
    class _Boom:
        def locator(self, sel):
            raise RuntimeError("no DOM")
    RecipeRunner._echo_value(_Boom(), Step(action="fill", target="X", value="1"), 0, {}, "#x")  # no raise


# --- expect estructurado (dict, no gramática string) ----------------------------------------------
def test_expect_value_pass_and_fail():
    page = FakePage(dom={"#r": [{"visible": True, "value": "VIGENTE"}]})
    run = _runner()
    assert run._eval_expect(page, {"kind": "value", "sel": "#r", "eq": "VIGENTE"}, {})[0] is True
    assert run._eval_expect(page, {"kind": "value", "sel": "#r", "eq": "OTRO"}, {})[0] is False


def test_expect_count_visible_absent_url():
    page = FakePage(dom={".row": [{"visible": True}, {"visible": True}], "#w": [{"visible": True}]},
                    url="http://x/enviar")
    run = _runner()
    assert run._eval_expect(page, {"kind": "count", "sel": ".row", "eq": "2"}, {})[0] is True
    assert run._eval_expect(page, {"kind": "count", "sel": ".row", "eq": "3"}, {})[0] is False
    assert run._eval_expect(page, {"kind": "visible", "sel": "#w"}, {})[0] is True
    assert run._eval_expect(page, {"kind": "absent", "sel": "#missing"}, {})[0] is True
    assert run._eval_expect(page, {"kind": "url", "eq": "enviar"}, {})[0] is True
    assert run._eval_expect(page, {"kind": "url", "eq": "otro"}, {})[0] is False


def test_expect_selector_with_css_colon_and_equals():
    # el selector trae ':' y '=' — NO se rompe porque expect es un DICT, no una gramática string
    page = FakePage(dom={'input[name="a"]:enabled': [{"visible": True, "value": "X"}]})
    ok, _ = _runner()._eval_expect(page, {"kind": "value", "sel": 'input[name="a"]:enabled', "eq": "X"}, {})
    assert ok is True


def test_expect_renders_templates():
    page = FakePage(dom={"#eco": [{"visible": True, "value": "1234567"}]})
    ok, _ = _runner()._eval_expect(page, {"kind": "value", "sel": "#eco", "eq": "{query}"}, {"query": "1234567"})
    assert ok is True


def test_step_expect_failure_raises_step_error():
    page = FakePage(dom={"#c": [_el(tag="input", type="text")], "#r": [{"visible": False}]})
    r = Recipe("w").fill("C", "1", selector="#c", expect={"kind": "visible", "sel": "#r"})
    with pytest.raises(_StepError, match="expect"):
        _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True, meta=_meta())


# --- scoping: auto-eco SOLO en recetas de escritura -----------------------------------------------
def test_autoecho_scoped_to_write_recipes():
    page = FakePage(dom={"#c": [{"visible": True, "value": "OTRO", "eval": {"tag": "input", "type": "text"}}]})
    step = Step(action="fill", target="C", value="123")
    # receta de LECTURA (meta sin write_recipe): NO auto-eco aunque el DOM diga OTRO
    _runner()._verify_step(page, step, 0, {}, "#c", _meta(write=False))          # no raise
    # receta de ESCRITURA: el auto-eco detecta el mismatch
    with pytest.raises(_StepError, match="ECO"):
        _runner()._verify_step(page, step, 0, {}, "#c", _meta(write=True))
