"""Tests del GATE pre-submit autónomo (F2): reconciliación del write-set, checkValidity, señales de error,
blocked_when, expect_before, procedencia estricta. Unitarios con un FakePage que discrimina el evaluate."""
from _fakes import FakePage, FakeTalos

from talos.recipe import Recipe
from talos.runner import RecipeRunner


class GatePage(FakePage):
    """FakePage que responde el evaluate a NIVEL PÁGINA según el JS: checkValidity vs señales de error.
    (El evaluate a nivel LOCATOR — _probe_widget — lo sirve FakeLocator con el 'eval' del elemento.)"""

    def __init__(self, *, valid=True, errors=None, **kw):
        super().__init__(**kw)
        self._valid = valid
        self._errors = list(errors or [])

    def evaluate(self, js, *a):
        if "checkValidity" in js:
            return self._valid
        if "aria-invalid" in js:                 # el _ERROR_SIGNALS_JS
            return self._errors
        return super().evaluate(js, *a)


def _gate(page, recipe, meta):
    return RecipeRunner(FakeTalos())._submit_gate(page, recipe, {}, meta)


def _trace(idx, sel, value, target="C"):
    return {"submitted": {"trace": [{"idx": idx, "action": "fill", "target": target,
                                     "selector": sel, "value": value}]}}


def test_gate_passes_when_all_ok():
    page = GatePage(valid=True, errors=[], dom={"#c": [{"visible": True, "value": "123"}]})
    meta = {"selector_sources": {0: "cached"}, **_trace(0, "#c", "123")}
    g = _gate(page, Recipe("w"), meta)
    assert g["passed"] and g["reasons"] == []


def test_gate_fails_on_writeset_mismatch_cascade_reset():
    # el DOM del campo previo quedó en OTRO (un cambio posterior lo blanqueó/pisó): el eco por-paso pasó verde
    page = GatePage(valid=True, errors=[], dom={"#c": [{"visible": True, "value": "OTRO"}]})
    meta = {"selector_sources": {}, **_trace(0, "#c", "123", target="Municipio")}
    g = _gate(page, Recipe("w"), meta)
    assert not g["passed"]
    assert any("write-set" in r for r in g["reasons"])
    assert g["checks"]["write_mismatch"][0]["target"] == "Municipio"


def test_gate_fails_on_invalid_constraints():
    page = GatePage(valid=False, errors=[], dom={})
    g = _gate(page, Recipe("w"), {})
    assert not g["passed"] and any("checkValidity" in r for r in g["reasons"])


def test_gate_fails_on_visible_error_signals():
    page = GatePage(valid=True, errors=["Cédula inválida"], dom={})
    g = _gate(page, Recipe("w"), {})
    assert not g["passed"] and any("señales de error" in r for r in g["reasons"])


def test_gate_fails_on_blocked_when():
    page = GatePage(valid=True, errors=[], dom={"#throttle": [{"visible": True}]})
    r = Recipe("w")
    r.blocked_when = "#throttle"
    g = _gate(page, r, {})
    assert not g["passed"] and any("blocked_when" in x for x in g["reasons"])


def test_gate_fails_on_expect_before_false():
    page = GatePage(valid=True, errors=[], dom={})          # #btn ausente
    r = Recipe("w")
    r.submit_gate = {"expect_before": "visible:#btn"}
    g = _gate(page, r, {})
    assert not g["passed"] and any("expect_before" in x for x in g["reasons"])


def test_gate_fails_on_healed_provenance():
    page = GatePage(valid=True, errors=[], dom={"#c": [{"visible": True, "value": "123"}]})
    meta = {"selector_sources": {0: "healed"}, **_trace(0, "#c", "123")}
    g = _gate(page, Recipe("w"), meta)
    assert not g["passed"] and any("sanado por LLM" in x for x in g["reasons"])


def test_gate_provenance_can_be_disabled():
    page = GatePage(valid=True, errors=[], dom={"#c": [{"visible": True, "value": "123"}]})
    meta = {"selector_sources": {0: "healed"}, **_trace(0, "#c", "123")}
    r = Recipe("w")
    r.submit_gate = {"strict_provenance": False}
    assert _gate(page, r, meta)["passed"]


def test_gate_reconcile_checkbox_state():
    page = GatePage(valid=True, errors=[],
                    dom={"#a": [{"visible": True, "checked": False, "eval": {"tag": "input", "type": "checkbox"}}]})
    # se escribió "si" (marcar) pero el DOM quedó desmarcado → mismatch
    meta = {"selector_sources": {}, "submitted": {"trace": [
        {"idx": 0, "action": "fill", "target": "Acepto", "selector": "#a", "value": "si"}]}}
    g = _gate(page, Recipe("w"), meta)
    assert not g["passed"] and any("write-set" in r for r in g["reasons"])


def test_gate_skips_writeset_entries_from_other_pages():
    # el selector no resuelve en la página actual (otra página del wizard) → se SALTA, no falsa cuarentena
    page = GatePage(valid=True, errors=[], dom={})
    meta = {"selector_sources": {}, **_trace(0, "#gone", "123")}
    g = _gate(page, Recipe("w"), meta)
    assert g["passed"] and g["checks"]["write_mismatch"] == []


def test_healed_writes_this_run():
    meta = {"selector_sources": {0: "cached", 1: "healed", 2: "semantic"},
            "submitted": {"trace": [{"idx": 0}, {"idx": 1}, {"idx": 2}]}}
    assert RecipeRunner._healed_writes(Recipe("w"), meta) == [1]


def test_healed_writes_persisted_origin_without_expect_is_suspect():
    # A1' determinista: un selector con origin 'healed' PERSISTIDO (cacheado en corrida previa) y SIN expect
    r = Recipe("w").fill("C", "1", selector="#c")
    r.steps[0].selector_origin = "healed"
    meta = {"selector_sources": {0: "cached"}, "submitted": {"trace": [{"idx": 0}]}}
    assert RecipeRunner._healed_writes(r, meta) == [0]


def test_healed_writes_persisted_origin_with_expect_is_trusted():
    r = Recipe("w").fill("C", "1", selector="#c", expect={"kind": "value", "sel": "#c", "eq": "1"})
    r.steps[0].selector_origin = "healed"
    meta = {"selector_sources": {0: "cached"}, "submitted": {"trace": [{"idx": 0}]}}
    assert RecipeRunner._healed_writes(r, meta) == []     # el expect confirma el binding → se confía (sin fuzzy)


def test_selector_origin_sticky_and_excluded_from_hash():
    r = Recipe("w").fill("C", "1", selector="#c")
    r.cache_step_selector(0, "#c2", origin="healed")
    assert r.steps[0].selector_origin == "healed"
    r.cache_step_selector(0, "#c3", origin="cached")      # re-resuelto como cached NO borra el origen healed
    assert r.steps[0].selector_origin == "healed"
    # selector_origin es estado APRENDIDO → NO cambia el hash
    r2 = Recipe("w").fill("C", "1", selector="#c")
    r2.steps[0].selector_origin = "healed"
    assert r2.structural_hash() == Recipe("w").fill("C", "1", selector="#c").structural_hash()


def test_step_nav_roundtrip_and_hash():
    r = Recipe("w")
    r.add_step("click", target="Siguiente", selector="#next", nav=True)
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].nav is True
    r3 = r.copy()
    r3.steps[0].nav = False
    assert r3.structural_hash() != r.structural_hash()    # nav es ESTRUCTURAL (cambia el flujo del gate)


def test_submit_gate_and_param_patterns_roundtrip_and_hash():
    r = Recipe("w", start_url="https://e.com")
    r.submit_gate = {"check_constraints": True, "expect_after": "visible:#radicado"}
    r.param_patterns = {"cedula": r"^\d{6,10}$"}
    r2 = Recipe.from_json(r.to_json())
    assert r2.submit_gate == r.submit_gate and r2.param_patterns == r.param_patterns
    # cambiar el gate DECERTIFICA (cambia el hash)
    r3 = r.copy()
    r3.submit_gate = {"check_constraints": False}
    assert r3.structural_hash() != r.structural_hash()
    # una receta SIN gate/params hace roundtrip con hash idéntico (ausencia no altera el hash → no rompe upgrades)
    base = Recipe("x", start_url="https://e.com").fill("C", "1", selector="#c")
    assert Recipe.from_json(base.to_json()).structural_hash() == base.structural_hash()
