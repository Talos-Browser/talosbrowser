"""Autorreparación sin LLM: huella estructural (``Config.heal_fingerprint``), enumeración profunda
(``Config.heal_deep_enum``) y descubrimiento de iframe no declarado. Chromium real sobre HTML sintético local
(``set_content``); con los flags apagados todo es idéntico al comportamiento previo."""
from __future__ import annotations

import json
import types

import pytest
from playwright.sync_api import sync_playwright

from talos import structfp
from talos.config import Config
from talos.healing import _Choice, _choose_element, interactive_elements, resolve_selector
from talos.recipe import Recipe
from talos.runner import RecipeRunner, _StepError

BASE = """<body><header><input id="q" name="q" type="search" placeholder="Buscar en el sitio">
<button id="bq" type="submit" class="btn">Buscar</button></header>
<form id="f"><div class="row"><label for="ced">Número de documento</label>
<input class="form-control c1" id="ced" name="documento"></div>
<div class="row"><label for="nom">Nombre completo</label><input class="form-control c2" id="nom" name="nombre"></div>
<div class="row"><label for="mail">Correo electrónico</label><input class="form-control c3" id="mail" name="email" type="email"></div>
<button type="submit" id="go" class="btn btn-primary">Consultar</button></form></body>"""

# id Y texto cambiados a la vez: ni el selector cacheado (#ced) ni el semántico («Número de documento») hallan nada
MUTADA = """<body><header><input id="q" name="q" type="search" placeholder="Buscar en el sitio">
<button id="bq" type="submit" class="btn">Buscar</button></header>
<form id="f"><div class="row"><label for="x1">Identificación</label>
<input class="form-control c1" id="x1" name="documento"></div>
<div class="row"><label for="x2">Nombres y apellidos</label><input class="form-control c2" id="x2" name="nombre"></div>
<div class="row"><label for="x3">E-mail</label><input class="form-control c3" id="x3" name="email" type="email"></div>
<button type="submit" id="x4" class="btn btn-primary">Buscar ahora</button></form></body>"""

# dos campos idénticos salvo el id, cada uno en su formulario (misma posición relativa): ninguna huella los separa
GEMELOS = """<body><form><div><label for="g1">Nombre completo</label><input class="c" id="g1" name="n"></div></form>
<form><div><label for="g2">Nombre completo</label><input class="c" id="g2" name="n"></div></form></body>"""


@pytest.fixture(scope="module")
def pw_page():
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        yield pg
        br.close()


def _runner(**cfg):
    return RecipeRunner(types.SimpleNamespace(model=None, config=Config(**cfg)))


def _act(runner, page, recipe, i=0):
    meta = {"selector_sources": {}}
    runner._act(page, recipe, i, recipe.steps[i], {"v": "x"}, meta)
    return meta


# ---------------------------------------------------------------- puntuación (sin navegador)
def _fp(**kw):
    base = {"tag": "input", "role": "textbox", "path": ["div", "form"], "cls": ["a"], "txt": "Nombre completo", "pos": 0.5}
    base.update(kw)
    return base


def test_pick_index_ganadora_clara():
    fp = _fp(name="nombre")
    cands = [dict(_fp(name="otro", txt="Otra cosa", cls=["z"], pos=0.0), vis=True), dict(_fp(name="nombre"), vis=True)]
    k, sc, mg = structfp.pick_index(fp, cands)
    assert k == 1 and sc >= structfp.MIN_SCORE and mg >= structfp.MIN_MARGIN


def test_pick_index_se_abstiene_si_hay_empate_o_no_llega_al_umbral():
    fp = _fp()
    gemelas = [dict(_fp(), vis=True), dict(_fp(), vis=True)]
    assert structfp.pick_index(fp, gemelas) is None                                  # sin margen
    lejana = [dict(_fp(tag="div", role="", cls=["q"], txt="zzz", path=["body"], pos=1.0), vis=True)]
    assert structfp.pick_index(fp, lejana) is None                                   # bajo el umbral
    assert structfp.pick_index(fp, [dict(_fp(), vis=False)]) is None                 # invisibles no cuentan


# ---------------------------------------------------------------- la huella
def test_huella_es_pequena_y_no_guarda_valores_del_usuario(pw_page):
    pw_page.set_content("<form><label for='a'>Observaciones</label><textarea id='a' class='t'>DATO-SECRETO-111</textarea>"
                        "<input id='b' name='nombre' placeholder='Su nombre'></form>")
    pw_page.fill("#b", "VALOR-ESCRITO-222")
    for sel in ("#a", "#b"):
        fp = structfp.element_fingerprint(pw_page.locator(sel), pw_page)
        blob = json.dumps(fp, ensure_ascii=False)
        assert "DATO-SECRETO" not in blob and "VALOR-ESCRITO" not in blob
        assert len(blob) < 300 and fp["tag"] in ("textarea", "input")
    assert structfp.element_fingerprint(pw_page.locator("#a"), pw_page)["txt"] == "Observaciones"


def test_huella_rol_efectivo_y_posicion_relativa_al_formulario(pw_page):
    pw_page.set_content(BASE)
    go = structfp.element_fingerprint(pw_page.locator("#go"), pw_page)
    assert go["role"] == "button" and go["tag"] == "button" and go["txt"] == "Consultar"
    # la posición es dentro del <form>: no cuenta el buscador del encabezado
    assert structfp.element_fingerprint(pw_page.locator("#ced"), pw_page)["pos"] == 0
    assert structfp.element_fingerprint(pw_page.locator("#go"), pw_page)["pos"] == 1


# ---------------------------------------------------------------- resolve_selector
def test_resolve_con_id_y_texto_cambiados_flag_apagado_no_halla_nada(pw_page):
    pw_page.set_content(BASE)
    fp = structfp.element_fingerprint(pw_page.locator("#ced"), pw_page)
    r0 = resolve_selector(pw_page, "Número de documento", cached="#ced")
    assert r0 and r0.source == "cached"
    pw_page.set_content(MUTADA)
    assert resolve_selector(pw_page, "Número de documento", cached="#ced") is None      # sin huella: como siempre
    r = resolve_selector(pw_page, "Número de documento", cached="#ced", fingerprint=fp)
    assert r and r.source == "fingerprint" and pw_page.locator(r.selector).evaluate("e => e.id") == "x1"


def test_la_huella_se_abstiene_con_gemelos(pw_page):
    pw_page.set_content(GEMELOS)
    fp = structfp.element_fingerprint(pw_page.locator("#g1"), pw_page)
    assert resolve_selector(pw_page, "Apellidos", cached="#nada", fingerprint=fp) is None


def test_strict_la_ambiguedad_sigue_abstiniendo_y_la_huella_puede_desempatar(pw_page):
    from talos.locators import AmbiguousLocator
    pw_page.set_content(GEMELOS)
    fp = structfp.element_fingerprint(pw_page.locator("#g1"), pw_page)
    with pytest.raises(AmbiguousLocator):                                  # gemelos: la huella no desempata -> se propaga
        resolve_selector(pw_page, "Nombre completo", strict=True, fingerprint=fp)
    with pytest.raises(AmbiguousLocator):                                  # y sin huella, igual que antes
        resolve_selector(pw_page, "Nombre completo", strict=True)


# ---------------------------------------------------------------- runner
def test_runner_aprende_la_huella_y_la_usa_cuando_cambian_id_y_texto(pw_page):
    pw_page.set_content(BASE)
    r = Recipe("t").fill("Número de documento", "{v}")
    rr = _runner(heal_fingerprint=True)
    _act(rr, pw_page, r)
    assert r.steps[0].selector == "#ced" and r.steps[0].fingerprint and r.steps[0].selector_origin is None
    assert len(json.dumps(r.steps[0].fingerprint)) < 300
    pw_page.set_content(MUTADA)
    meta = _act(rr, pw_page, r)
    assert meta["selector_sources"][0] == "fingerprint" and r.steps[0].selector_origin == "fingerprint"
    assert pw_page.locator("#x1").input_value() == "x" and pw_page.locator("#x2").input_value() == ""
    # roundtrip JSON conserva la huella y el origen
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].fingerprint == r.steps[0].fingerprint and r2.steps[0].selector_origin == "fingerprint"


def test_runner_flag_apagado_es_identico(pw_page):
    pw_page.set_content(BASE)
    r = Recipe("t").fill("Número de documento", "{v}")
    _act(_runner(heal_fingerprint=False), pw_page, r)
    assert r.steps[0].fingerprint is None and "fingerprint" not in r.steps[0].to_dict()
    assert "frame_origin" not in r.steps[0].to_dict()
    pw_page.set_content(MUTADA)
    with pytest.raises(_StepError):                      # sin huella: id y texto cambiados = el paso falla, como antes
        _act(_runner(heal_fingerprint=False), pw_page, r)
    # con huella guardada pero el flag apagado tampoco se usa
    r.steps[0].fingerprint = {"tag": "input", "name": "documento", "role": "textbox"}
    with pytest.raises(_StepError):
        _act(_runner(heal_fingerprint=False), pw_page, r)


def test_runner_la_huella_no_pisa_el_selector_si_hay_gemelos_y_se_abstiene(pw_page):
    pw_page.set_content(GEMELOS)
    r = Recipe("g").fill("Apellidos", "{v}")
    r.steps[0].fingerprint = structfp.element_fingerprint(pw_page.locator("#g1"), pw_page)
    with pytest.raises(_StepError):
        _act(_runner(heal_fingerprint=True), pw_page, r)
    assert pw_page.locator("#g1").input_value() == "" and pw_page.locator("#g2").input_value() == ""


def test_runner_origen_fingerprint_cuenta_como_no_confiable_para_el_gate():
    r = Recipe("t").fill("X", "{v}").click("Enviar")
    r.steps[0].selector_origin = "fingerprint"
    meta = {"selector_sources": {}, "submitted": {"trace": [{"idx": 0}]}}
    assert RecipeRunner._healed_writes(r, meta) == [0]
    r.steps[0].expect = {"kind": "value", "sel": "#a", "eq": "{v}"}
    assert RecipeRunner._healed_writes(r, meta) == []      # un expect positivo lo confía, como con 'healed'


def test_recipe_huella_y_frame_descubierto_no_alteran_el_hash():
    a = Recipe("h").fill("Campo", "{v}")
    h0 = a.structural_hash()
    a.cache_step_fingerprint(0, {"tag": "input", "txt": "Campo"})
    a.cache_step_frame(0, "#marco")
    assert a.structural_hash() == h0 and a.steps[0].frame == "#marco" and a.steps[0].frame_origin == "discovered"
    b = Recipe("h").fill("Campo", "{v}")
    b.steps[0].frame = "#marco"                             # declarado por el autor: SÍ cuenta
    assert b.structural_hash() != h0
    a.cache_step_selector(0, "#a", None, origin="healed")
    a.cache_step_selector(0, "#a", None, origin="fingerprint")
    assert a.steps[0].selector_origin == "healed"           # 'healed' no se degrada


# ---------------------------------------------------------------- enumeración profunda
SHADOW = """<body><div id="h"></div><script>(() => {
const s = document.getElementById('h').attachShadow({mode: 'open'});
s.innerHTML = '<label>Correo <input type="email" id="e1"></label><button>Enviar datos</button>';
})();</script></body>"""

SIN_ATRIBUTOS = """<body><form><label>Primero <input></label><label>Segundo <input></label>
<button>Aceptar</button></form></body>"""


def test_enumeracion_clasica_no_cambia_y_la_profunda_atraviesa_shadow(pw_page):
    pw_page.set_content(SHADOW)
    assert interactive_elements(pw_page) == []                       # querySelectorAll no entra al Shadow DOM
    deep = interactive_elements(pw_page, deep=True)
    assert {e["name"] for e in deep} == {"Correo", "Enviar datos"}
    for e in deep:
        s = structfp.resolve_deep_selector(pw_page, e)
        assert s and pw_page.locator(s).count() == 1 and pw_page.locator(s).is_visible()


def test_enumeracion_profunda_lista_sin_atributos_con_selector_derivado(pw_page):
    pw_page.set_content(SIN_ATRIBUTOS)
    assert interactive_elements(pw_page) == []
    deep = interactive_elements(pw_page, deep=True)
    assert len(deep) == 3
    sels = [structfp.resolve_deep_selector(pw_page, e) for e in deep]
    assert all(sels) and len(set(sels)) == 3
    assert any(s.startswith("role=") for s in sels)                  # rol + nombre donde se puede
    assert all(pw_page.locator(s).count() == 1 for s in sels)


def test_enumeracion_profunda_funciona_con_framelocator(pw_page):
    pw_page.set_content("<iframe id='m' srcdoc=\"<label>Dato <input></label>\"></iframe>")
    pw_page.frame_locator("#m").locator("input").wait_for()
    fl = pw_page.frame_locator("#m")
    assert interactive_elements(fl) == []                            # hoy: FrameLocator no tiene .evaluate
    deep = interactive_elements(fl, deep=True)
    assert len(deep) == 1 and deep[0]["name"] == "Dato"


class _Elige:
    def __init__(self, nombre):
        self.nombre = nombre

    def extract(self, content, schema, instruction=None):
        for ln in content.splitlines():
            if f"«{self.nombre}»" in ln:
                return _Choice(razon="r", index=int(ln[1:ln.index("]")]), confianza=0.9)
        return _Choice(razon="n", index=-1, confianza=0.0)


def test_choose_element_profundo_elige_dentro_del_shadow(pw_page):
    pw_page.set_content(SHADOW)
    assert _choose_element(pw_page, "Correo", "campo", _Elige("Correo")) is None             # clásico: no lo ve
    s = _choose_element(pw_page, "Correo", "campo", _Elige("Correo"), deep=True)
    assert s and pw_page.locator(s).evaluate("e => e.id") == "e1"


# ---------------------------------------------------------------- iframe no declarado
IFRAME = "<body><h1>Portal</h1><iframe id='marco' srcdoc=\"" + (
    "<form><label for='a'>Número de documento</label><input id='a' name='documento'></form>").replace('"', "&quot;") + "\"></iframe></body>"

DOS_IFRAMES = ("<body><iframe id='m1' srcdoc=\"<label for='a'>Número de documento</label><input id='a'>\"></iframe>"
               "<iframe id='m2' srcdoc=\"<label for='a'>Número de documento</label><input id='a'>\"></iframe></body>")


def _espera_frames(page, n):
    page.wait_for_function(f"document.querySelectorAll('iframe').length >= {n}")
    for f in page.frames[1:]:
        f.wait_for_load_state()


def test_iframe_no_declarado_se_descubre_y_se_cachea_el_frame(pw_page):
    pw_page.set_content(IFRAME)
    _espera_frames(pw_page, 1)
    r = Recipe("i").fill("Número de documento", "{v}")
    h0 = r.structural_hash()
    _act(_runner(heal_fingerprint=True), pw_page, r)
    assert pw_page.frame_locator("#marco").locator("#a").input_value() == "x"
    st = r.steps[0]
    assert st.frame == "#marco" and st.frame_origin == "discovered" and st.selector == "#a"
    assert r.structural_hash() == h0                     # el frame aprendido no cambia la identidad de la receta
    pw_page.frame_locator("#marco").locator("#a").fill("")
    _act(_runner(heal_fingerprint=True), pw_page, r)     # 2ª vez: ya con frame, directo
    assert pw_page.frame_locator("#marco").locator("#a").input_value() == "x"


def test_iframe_no_declarado_flag_apagado_falla_como_antes(pw_page):
    pw_page.set_content(IFRAME)
    _espera_frames(pw_page, 1)
    r = Recipe("i").fill("Número de documento", "{v}")
    with pytest.raises(_StepError):
        _act(_runner(heal_fingerprint=False), pw_page, r)
    assert r.steps[0].frame is None


def test_dos_iframes_iguales_se_abstiene(pw_page):
    pw_page.set_content(DOS_IFRAMES)
    _espera_frames(pw_page, 2)
    r = Recipe("i").fill("Número de documento", "{v}")
    with pytest.raises(_StepError):
        _act(_runner(heal_fingerprint=True), pw_page, r)
    for m in ("#m1", "#m2"):
        assert pw_page.frame_locator(m).locator("#a").input_value() == ""


def test_huella_no_guarda_el_texto_escrito_en_un_editor_contenteditable(pw_page):
    # div[role=textbox][contenteditable] y combobox-div: su innerText ES lo que escribio el usuario (no una etiqueta)
    pw_page.set_content("<form><div id='e' role='textbox' contenteditable='true' class='ed'>ESCRITO-SECRETO-333</div>"
                        "<div id='c' role='combobox' tabindex='0'>SELECCION-SECRETA-444</div>"
                        "<div id='l' role='textbox' contenteditable aria-label='Notas'>ESCRITO-SECRETO-555</div></form>")
    for sel in ("#e", "#c", "#l"):
        blob = json.dumps(structfp.element_fingerprint(pw_page.locator(sel), pw_page), ensure_ascii=False)
        assert "SECRET" not in blob, blob
    assert structfp.element_fingerprint(pw_page.locator("#l"), pw_page)["txt"] == "Notas"
    for e in structfp.deep_interactive_elements(pw_page):
        assert "SECRET" not in e["name"]

def test_huella_buena_no_se_pisa_con_la_de_una_adivinanza_del_llm(pw_page):
    # un selector 'healed' (LLM sin verificar) no debe reescribir la huella ya aprendida del paso: una elección
    # equivocada envenenaría la reparación sin LLM de las corridas siguientes
    from talos.healing import Resolved
    pw_page.set_content(BASE)
    r = Recipe("t").goto("http://x").fill("Número de documento", "{v}")
    buena = {"tag": "input", "name": "documento", "role": "textbox", "txt": "Número de documento"}
    r.steps[1].fingerprint = dict(buena)
    rr = _runner(heal_fingerprint=True)
    rr._learn_fingerprint(pw_page, r, 1, Resolved("#go", "healed"))
    assert r.steps[1].fingerprint == buena
    rr._learn_fingerprint(pw_page, r, 1, Resolved("#ced", "semantic"))      # una resolución semántica sí la renueva
    assert r.steps[1].fingerprint != buena