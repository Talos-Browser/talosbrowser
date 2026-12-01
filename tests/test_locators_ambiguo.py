"""Acción sobre el elemento equivocado (RN-02): con VARIAS candidatas gana la de nombre exacto y luego la que casa con
la firma cacheada (siempre); con ``strict_locators`` lo que siga ambiguo se abstiene con un error que nombra las
candidatas. Sin ambigüedad todo es idéntico. Usa Chromium real sobre HTML sintético local (``set_content``)."""
from __future__ import annotations

import types

import pytest
from playwright.sync_api import sync_playwright

from talos import locators as L
from talos.config import Config
from talos.healing import _differ_much, _sig_matches, element_signature, resolve_selector
from talos.recipe import Recipe
from talos.runner import RecipeRunner, _StepError

SENUELO = """<body>
<div><label for="d2">Número de documento del acudiente</label><input id="d2" name="documento_ac"></div>
<div><label for="d1">Número de documento</label><input id="d1" name="documento"></div>
<button type="button" id="h">Consultar historial</button>
<button type="submit" id="c">Consultar ahora</button></body>"""

# dos candidatas parciales indistinguibles por nombre y sin firma que las separe
GEMELOS = """<body>
<div><label for="a">Documento A</label><input id="a" name="x"></div>
<div><label for="b">Documento B</label><input id="b" name="x"></div></body>"""

PERMUTA = """<body>
<div><label for="nombre">Número de documento</label><input id="nombre" name="nombre"></div>
<div><label for="cedula">Nombre completo</label><input id="cedula" name="cedula"></div></body>"""


@pytest.fixture(scope="module")
def pw_page():
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        yield pg
        br.close()


def _id(loc) -> str:
    return loc.evaluate("e => e.id")


# ---------------------------------------------------------------- por defecto
def test_exacta_gana_a_la_parcial_aunque_la_parcial_va_antes(pw_page):
    pw_page.set_content(SENUELO)
    assert _id(L.field(pw_page, "Número de documento")) == "d1"            # antes: d2 (primera del DOM)


def test_la_firma_cacheada_desempata_cuando_no_hay_exacta(pw_page):
    pw_page.set_content(SENUELO)
    sig = {"tag": "BUTTON", "type": "submit", "name": None, "ph": None, "label": None}
    assert _id(L.button(pw_page, "Consultar", sig=sig)) == "c"             # el señuelo es type=button
    assert _id(L.button(pw_page, "Consultar")) == "h"                      # sin firma: la primera, como antes


def test_sin_ambiguedad_nada_cambia(pw_page):
    pw_page.set_content("<label for='z'>Correo</label><input id='z' name='mail'>")
    assert _id(L.field(pw_page, "Correo")) == "z"
    assert _id(L.field(pw_page, "Correo", strict=True)) == "z"
    assert L.field(pw_page, "Inexistente", strict=True) is None


def test_por_defecto_lo_ambiguo_sigue_siendo_la_primera(pw_page):
    pw_page.set_content(GEMELOS)
    assert _id(L.field(pw_page, "Documento")) == "a"


# ---------------------------------------------------------------- strict_locators
def test_strict_se_abstiene_y_nombra_las_candidatas(pw_page):
    pw_page.set_content(GEMELOS)
    with pytest.raises(L.AmbiguousLocator) as ei:
        L.field(pw_page, "Documento", strict=True)
    assert isinstance(ei.value, LookupError)
    assert len(ei.value.candidates) == 2 and "id=a" in ei.value.candidates[0] and "id=b" in str(ei.value)


def test_strict_con_exacta_o_firma_no_se_abstiene(pw_page):
    pw_page.set_content(SENUELO)
    assert _id(L.field(pw_page, "Número de documento", strict=True)) == "d1"
    sig = {"tag": "BUTTON", "type": "submit"}
    assert _id(L.button(pw_page, "Consultar", sig=sig, strict=True)) == "c"
    with pytest.raises(L.AmbiguousLocator):                                   # sin firma ni exacta
        L.button(pw_page, "Consultar", strict=True)


def test_smart_fill_strict_locators_lanza_ambiguo(pw_page):
    pw_page.set_content(GEMELOS)
    assert L.smart_fill(pw_page, "Documento", "1") is True                    # antes y por defecto: la primera
    with pytest.raises(L.AmbiguousLocator):
        L.smart_fill(pw_page, "Documento", "1", strict_locators=True)


def test_resolve_selector_strict_no_cae_a_first(pw_page):
    pw_page.set_content(GEMELOS)
    assert resolve_selector(pw_page, "Documento").selector in ("#a", "#b")
    with pytest.raises(L.AmbiguousLocator):
        resolve_selector(pw_page, "Documento", strict=True)


def test_resolve_selector_usa_la_firma_cacheada_para_elegir(pw_page):
    pw_page.set_content(SENUELO)
    sig = {"tag": "BUTTON", "type": "submit"}
    r = resolve_selector(pw_page, "Consultar", kind="botón", cached="#ya_no_existe", cached_sig=sig, strict=True)
    assert r.selector == "#c" and r.source == "semantic"


# ---------------------------------------------------------------- veto por etiqueta
def test_sig_matches_label_veto_solo_si_difiere_mucho():
    a = {"tag": "INPUT", "name": "n", "label": "Número de documento"}
    assert _sig_matches(a, {"tag": "INPUT", "name": "n", "label": "Nombre completo"}) is True          # por defecto no
    assert _sig_matches(a, {"tag": "INPUT", "name": "n", "label": "Nombre completo"}, label_veto=True) is False
    assert _sig_matches(a, {"tag": "INPUT", "name": "n", "label": "Nro. de documento"}, label_veto=True) is True
    assert _sig_matches(a, {"tag": "INPUT", "name": "n", "label": None}, label_veto=True) is True      # sin etiqueta
    assert _differ_much("Correo electrónico", "Observaciones") is True
    assert _differ_much("Acepto los términos", "Acepto los términos y condiciones") is False


def test_permuta_de_id_y_name_con_strict_no_reusa_el_cached(pw_page):
    pw_page.set_content(PERMUTA)
    guardada = {"tag": "INPUT", "type": None, "name": "cedula", "ph": None, "label": "Número de documento"}
    # #cedula ahora es el campo «Nombre completo» pero conserva el name guardado: la firma vieja no lo delata
    assert resolve_selector(pw_page, "Número de documento", cached="#cedula", cached_sig=guardada).source == "cached"
    r = resolve_selector(pw_page, "Número de documento", cached="#cedula", cached_sig=guardada, strict=True)
    assert r.selector == "#nombre" and r.source == "semantic"


def test_renombre_total_de_etiqueta_conserva_el_cached_con_strict(pw_page):
    pw_page.set_content("<label for='k'>Identificación</label><input id='k' name='documento'>")
    guardada = {"tag": "INPUT", "type": None, "name": "documento", "ph": None, "label": "Número de documento"}
    r = resolve_selector(pw_page, "Número de documento", cached="#k", cached_sig=guardada, strict=True)
    assert r.source == "cached" and r.selector == "#k"


def test_element_signature_no_cambia_de_forma(pw_page):
    pw_page.set_content("<input id='q' name='n' type='text' placeholder='p'>")
    assert set(element_signature(pw_page.locator("#q"))) == {"tag", "type", "name", "ph", "label"}


# ---------------------------------------------------------------- runner
def _runner(strict: bool):
    t = types.SimpleNamespace(model=None, config=Config(strict_locators=strict))
    return RecipeRunner(t)


def _act(strict: bool, page, recipe):
    meta = {"selector_sources": {}}
    return _runner(strict)._act(page, recipe, 0, recipe.steps[0], {}, meta)


def test_runner_strict_aborta_el_paso_ambiguo_y_por_defecto_actua_como_antes(pw_page):
    pw_page.set_content(GEMELOS)
    r = Recipe("amb").fill("Documento", "123")
    with pytest.raises(_StepError) as ei:
        _act(True, pw_page, r)
    assert "ambiguo" in str(ei.value) and "id=a" in str(ei.value)
    assert pw_page.locator("#a").input_value() == "" and pw_page.locator("#b").input_value() == ""   # no actuó
    _act(False, pw_page, Recipe("amb").fill("Documento", "123"))
    assert pw_page.locator("#a").input_value() == "123"


def test_runner_elige_la_exacta_sin_strict(pw_page):
    pw_page.set_content(SENUELO)
    r = Recipe("exacta").fill("Número de documento", "77")
    _act(False, pw_page, r)
    assert pw_page.locator("#d1").input_value() == "77" and pw_page.locator("#d2").input_value() == ""
    assert Config().strict_locators is False
