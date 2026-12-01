"""``talos record`` de punta a punta, sin LLM: Chromium real y un servidor local sintético (``bench/portales_agente.py``,
127.0.0.1, puerto libre). Playwright hace de persona (teclea, pulsa, ALT+clic sobre el dato) mientras ``record`` graba;
luego la receta grabada corre con ``Talos.run_recipe`` sobre OTRAS consultas.

Cubre lo que esa corrida de punta a punta destapó: el campo marcado se llamaba como su VALOR («vigente_res_4417») en vez
de su etiqueta; un clic para enfocar un campo se grababa como paso; un dato dentro de un Shadow DOM se grababa como su
anfitrión; los pasos dentro de un ``<iframe>`` perdían el marco; y una página que pinta el dato con retraso (XHR) daba
vacío (``wait_fields``, opt-in). Datos sintéticos."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))

from portales_agente import CLAVE, USUARIO, clasificar, servir  # noqa: E402

from talos import Talos  # noqa: E402
from talos.config import Config, Headless  # noqa: E402
from talos.record import assemble_recipe, record  # noqa: E402


@pytest.fixture(scope="module")
def sitio():
    with servir() as s:
        yield s


def _cfg(tmp_path):
    return Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "evidencia")


def _teclear(page, sel, texto):
    page.click(sel)
    page.keyboard.type(texto)
    page.keyboard.press("Tab")


def _grabar(sitio, portal, tmp_path, guion, **kw):
    def listo(page):
        guion(page)
        page.wait_for_timeout(600)           # los pushes del enlace llegan antes de cerrar el contexto
    return record(sitio.url(portal), f"grabado_{portal}", config=_cfg(tmp_path), on_ready=listo, **kw)


def _correr(receta, portal, consulta, tmp_path, params, **cfg_kw):
    cfg = _cfg(tmp_path)
    for k, v in cfg_kw.items():
        setattr(cfg, k, v)
    talos = Talos(config=cfg, capture_evidence=False)
    return talos.run_recipe(receta, query=consulta, params=params)


def _plantillar(receta, mapa):
    for s in receta.steps:
        if s.value in mapa:
            s.value = mapa[s.value]
    return receta


# ---- login + búsqueda con tabla --------------------------------------------------------------------------------
def test_grabar_login_y_tabla_se_repite_con_otra_consulta(sitio, tmp_path):
    def guion(page):
        _teclear(page, "#usuario", USUARIO)
        _teclear(page, "#clave", CLAVE)
        page.click("#entrar")
        page.wait_for_url("**/buscar")
        _teclear(page, "#documento", "1001")
        page.click("#consultar")
        page.wait_for_selector("td.estado")
        page.locator("td.estado").click(modifiers=["Alt"])

    receta = _grabar(sitio, "login", tmp_path, guion)
    # el dato se llama como su ENCABEZADO, no como su valor (que cambia con cada consulta)
    assert [f.name for f in receta.fields] == ["estado"]
    assert receta.fields[0].description == "Estado"
    # enfocar un campo no es un paso: solo fill, fill, click, fill, click
    assert [s.action for s in receta.steps] == ["goto", "wait", "fill", "fill", "click", "fill", "click"]
    receta = _plantillar(receta, {"1001": "{documento}", USUARIO: "{usuario}", CLAVE: "{clave}"})
    receta.params = ["documento", "usuario", "clave"]
    for doc in ("1002", "1004"):
        res = _correr(receta, "login", doc, tmp_path, {"documento": doc, "usuario": USUARIO, "clave": CLAVE})
        assert res.ok, res.error
        assert clasificar(res.data, "login", doc) == "correcto", (doc, res.data)


# ---- el dato llega por XHR con retraso --------------------------------------------------------------------------
def _guion_spa(page):
    _teclear(page, "#doc", "1001")
    page.click("#go")
    page.wait_for_selector("#res b")
    page.locator("#res b").click(modifiers=["Alt"])


def test_grabar_dato_por_xhr_wait_fields_espera_el_dato(sitio, tmp_path):
    con = _grabar(sitio, "spa", tmp_path, _guion_spa, wait_fields=True)
    assert con.steps[-1].action == "wait" and con.steps[-1].wait_for == con.fields[0].selector
    assert con.fields[0].name == "saldo_a_favor"
    res = _correr(_plantillar(con, {"1001": "{documento}"}), "spa", "1003", tmp_path, {"documento": "1003"})
    assert res.ok and clasificar(res.data, "spa", "1003") == "correcto", res.data
    # sin --wait-fields la receta no lleva el WAIT; con Config.wait_click_xhr (defecto) el clic espera su XHR y el dato
    # llega igual; con wait_click_xhr=False lee antes de que llegue (el comportamiento de antes)
    sin = _grabar(sitio, "spa", tmp_path, _guion_spa)
    assert sin.steps[-1].action != "wait" or sin.steps[-1].wait_for in (None, "networkidle")
    sin = _plantillar(sin, {"1001": "{documento}"})
    res = _correr(sin, "spa", "1003", tmp_path, {"documento": "1003"}, learn_transport=False)
    assert res.ok and clasificar(res.data, "spa", "1003") == "correcto", res.data
    res = _correr(sin, "spa", "1003", tmp_path, {"documento": "1003"}, wait_click_xhr=False, learn_transport=False)
    assert clasificar(res.data, "spa", "1003") != "correcto"


# ---- Shadow DOM ----------------------------------------------------------------------------------------------------
def test_grabar_dato_en_shadow_dom_apunta_al_elemento_no_al_anfitrion(sitio, tmp_path):
    def guion(page):
        _teclear(page, "#documento", "1001")
        page.click("#consultar")
        page.wait_for_selector("resultado-consulta b")
        page.locator("resultado-consulta b").click(modifiers=["Alt"])

    receta = _grabar(sitio, "shadow", tmp_path, guion, wait_fields=True)
    f = receta.fields[0]
    assert f.selector.startswith("html > body > resultado-consulta ") and f.selector.endswith("b")
    assert f.name == "estado_de_la_licencia"
    res = _correr(_plantillar(receta, {"1001": "{documento}"}), "shadow", "1002", tmp_path, {"documento": "1002"})
    assert res.ok and clasificar(res.data, "shadow", "1002") == "correcto", res.data


# ---- iframe -------------------------------------------------------------------------------------------------------
def test_grabar_pasos_dentro_de_un_iframe_llevan_el_marco(sitio, tmp_path):
    def guion(page):
        marco = page.frame_locator("#marco")
        marco.locator("#documento").click()
        page.keyboard.type("1001")
        page.keyboard.press("Tab")
        marco.locator("#consultar").click()
        marco.locator(".estado").wait_for()

    receta = _grabar(sitio, "iframe", tmp_path, guion)
    pasos = [s for s in receta.steps if s.action in ("fill", "click")]
    assert pasos and all(s.frame == "#marco" for s in pasos), [(s.action, s.frame) for s in receta.steps]


# ---- ensamblado puro -------------------------------------------------------------------------------------------
def test_assemble_frame_y_wait_fields():
    acc = [{"kind": "fill", "selector": "#q", "label": "Doc", "value": "1", "frame": "#marco"},
           {"kind": "field", "selector": ".r", "label": "", "value": "x"},
           {"kind": "field", "selector": ".r2", "label": "Saldo", "frame": "#marco"}]
    r = assemble_recipe("x", "http://e/", acc)
    assert r.steps[2].frame == "#marco" and [s.action for s in r.steps] == ["goto", "wait", "fill"]
    assert [f.name for f in r.fields] == ["campo_1", "saldo"]          # sin etiqueta: campo_N, nunca el valor
    w = assemble_recipe("x", "http://e/", acc, wait_fields=True)
    # solo se espera el dato de la página principal (el del iframe no es visible desde ella)
    assert [(s.action, s.wait_for) for s in w.steps[3:]] == [("wait", ".r")]

