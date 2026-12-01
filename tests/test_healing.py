"""Tests de la HUELLA multi-atributo en resolve_selector: detecta el 'match equivocado' (el selector sigue
vivo pero apunta a OTRO elemento tras un rediseño que reusó el id/clase)."""
from _fakes import FakeModel, FakePage

from talos.healing import _choose_element, _sig_matches, resolve_selector
from talos.recipe import Recipe


def test_sig_matches():
    assert _sig_matches(None, {"tag": "INPUT"}) is True                      # sin firma guardada → no refuta
    assert _sig_matches({"tag": "INPUT"}, None) is True
    assert _sig_matches({"tag": "INPUT", "name": "ced"}, {"tag": "INPUT", "name": "ced"}) is True
    assert _sig_matches({"tag": "INPUT"}, {"tag": "SELECT"}) is False        # tag distinto → otro elemento
    assert _sig_matches({"tag": "INPUT", "name": "ced"}, {"tag": "INPUT", "name": "otro"}) is False
    assert _sig_matches({"tag": "INPUT"}, {"tag": "INPUT", "name": "x"}) is True   # atributo nuevo, no refuta


def test_resolve_acepta_cached_con_firma_igual():
    sig = {"tag": "INPUT", "name": "cedula", "type": "text"}
    page = FakePage(dom={"#c": [{"visible": True, "eval": sig}]})
    r = resolve_selector(page, "Cédula", cached="#c", cached_sig=sig)
    assert r and r.selector == "#c" and r.source == "cached" and r.signature == sig


def test_resolve_rechaza_cached_con_firma_distinta():
    # #c AHORA casa un SELECT (no el INPUT que se cacheó) → NO aceptar el cached (llenaría el campo equivocado)
    guardada = {"tag": "INPUT", "name": "cedula"}
    page = FakePage(dom={"#c": [{"visible": True, "eval": {"tag": "SELECT", "name": "otro"}}]})
    r = resolve_selector(page, "Cédula", cached="#c", cached_sig=guardada)
    assert r is None or r.source != "cached"                                # no reusó el selector equivocado


def test_cache_step_selector_guarda_firma():
    r = Recipe("d").fill("Cédula", "{query}")
    sig = {"tag": "INPUT", "name": "cedula"}
    r.cache_step_selector(0, "#c", sig)
    assert r.steps[0].selector == "#c" and r.steps[0].signature == sig
    # roundtrip JSON conserva la firma
    assert Recipe.from_json(r.to_json()).steps[0].signature == sig


# --- self-heal por ELECCIÓN (no por redacción): el LLM elige un índice de la lista enumerada ---------
def _els():
    return [{"i": 0, "role": "textbox", "name": "Número de documento", "type": "text", "sel": "#ced"},
            {"i": 1, "role": "button", "name": "Consultar", "type": "", "sel": "#btn"}]


def test_choose_element_elige_indice():
    page = FakePage(dom={"#btn": [{"visible": True}]}, eval_value=_els())
    model = FakeModel({"razon": "es el botón consultar", "index": 1, "confianza": 0.9})
    assert _choose_element(page, "Consultar", "botón", model) == "#btn"    # usó el selector que derivamos


def test_choose_element_rechaza_ninguno_o_baja_confianza():
    page = FakePage(dom={"#btn": [{"visible": True}]}, eval_value=_els())
    assert _choose_element(page, "X", "botón", FakeModel({"razon": "n", "index": -1, "confianza": 0.9})) is None
    assert _choose_element(page, "X", "botón", FakeModel({"razon": "n", "index": 1, "confianza": 0.2})) is None
