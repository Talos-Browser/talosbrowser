"""``Config.verify_llm_heal``: un selector 'healed' (el LLM) solo se acepta si pasa una verificación barata y
determinista (tipo compatible con la acción, firma cacheada). Chromium real sobre ``set_content`` y un modelo
guionizado (sin red); con el flag apagado todo es idéntico al comportamiento previo."""
import types

import pytest
from playwright.sync_api import sync_playwright

from talos import Config, RecipeRunner
from talos.healing import _compat_type, _Choice, HealedLocator, resolve_selector, verify_healed
from talos.recipe import Recipe
from talos.runner import _StepError

# Sin <label> ni textos que casen la descripción «Qwxyz»: el peldaño semántico no halla nada y entra el LLM.
HTML = """<body>
<input id="a" type="text"><select id="s"><option>x</option><option>y</option></select>
<button id="b" type="button">Aceptar</button><div id="d" onclick="void 0">Enlace falso</div>
<span id="sp">texto</span><input id="c" type="checkbox"><input id="dis" type="text" disabled>
<div id="ce" contenteditable="true">editable</div>
</body>"""


class _Guion:
    """Modelo guionizado: elige (``_Choice``) el elemento cuyo id es ``pick`` y, en el respaldo, redacta ``write``."""

    def __init__(self, pick=None, write=None):
        self.pick, self.write = pick, write
        self.calls = 0

    def extract(self, content, schema, instruction=None):
        self.calls += 1
        if schema is _Choice:
            if self.pick is None:
                return _Choice(razon="n", index=-1, confianza=0.9)
            # la lista enumerada lleva el rol y el nombre; se busca por el orden del DOM de HTML
            return _Choice(razon="r", index=self.order.index(self.pick), confianza=0.9)
        if schema is HealedLocator:
            return HealedLocator(razon="r", selector="#" + (self.write or "zz"), confianza=0.9)
        raise AssertionError(schema)

    order: list = []


@pytest.fixture(scope="module")
def pg():
    with sync_playwright() as p:
        br = p.chromium.launch()
        page = br.new_page()
        page.set_content(HTML)
        # orden real que enumera interactive_elements (solo los que tienen selector estable y son visibles)
        from talos.healing import interactive_elements
        _Guion.order = [e["sel"].lstrip("#") for e in interactive_elements(page)]
        yield page
        br.close()


def _res(pg, pick, action, kind="campo", verify=True, write=None, sig=None, trace=None):
    m = _Guion(pick, write)
    return resolve_selector(pg, "Qwxyz", kind=kind, model=m, cached_sig=sig, verify_heal=verify, action=action,
                            trace=trace), m


def test_compat_type_tabla():
    campo = {"tag": "input", "type": "text"}
    assert _compat_type(campo, "fill") is None
    assert _compat_type({"tag": "input", "type": "checkbox"}, "fill")
    assert _compat_type({"tag": "button", "type": ""}, "fill")
    assert _compat_type({"tag": "textarea"}, "fill") is None
    assert _compat_type({"tag": "div", "ce": True}, "fill") is None
    assert _compat_type({"tag": "input", "type": "text", "ro": True}, "fill") == "solo lectura"
    assert _compat_type({"tag": "select"}, "select") is None and _compat_type(campo, "select")
    assert _compat_type({"tag": "div", "role": "combobox"}, "select") is None
    assert _compat_type({"tag": "button"}, "click") is None and _compat_type(campo, "click")
    assert _compat_type({"tag": "a", "href": True}, "click") is None and _compat_type({"tag": "a"}, "click")
    assert _compat_type({"tag": "span"}, "click") and _compat_type({"tag": "span", "ptr": True}, "click") is None
    assert _compat_type({"tag": "input", "type": "checkbox"}, "check") is None and _compat_type(campo, "check")
    assert _compat_type(campo, "goto") is None                                  # acción sin regla: sin veto
    assert _compat_type({"tag": "button", "dis": True}, "click") == "deshabilitado"


def test_fill_sobre_boton_se_descarta_con_flag_y_pasa_sin_el(pg):
    r, _ = _res(pg, "b", "fill", verify=False)
    assert r is not None and r.source == "healed" and r.selector == "#b"        # comportamiento previo, idéntico
    tr: list = []
    r, _ = _res(pg, "b", "fill", trace=tr)
    assert r is None
    assert tr and tr[0]["ok"] is False and "no admite texto" in tr[0]["motivo"]


def test_fill_sobre_input_pasa(pg):
    tr: list = []
    r, _ = _res(pg, "a", "fill", trace=tr)
    assert r is not None and r.selector == "#a" and r.source == "healed"
    assert tr == [{"selector": "#a", "ok": True, "motivo": "ok"}]


def test_select_check_click_segun_tipo(pg):
    assert _res(pg, "s", "select")[0].selector == "#s"
    assert _res(pg, "a", "select")[0] is None
    assert _res(pg, "c", "check")[0].selector == "#c"
    assert _res(pg, "a", "check")[0] is None
    assert _res(pg, "b", "click", kind="botón")[0].selector == "#b"
    assert _res(pg, "d", "click", kind="botón")[0].selector == "#d"           # div con onclick: clicable
    assert _res(pg, "a", "click", kind="botón")[0] is None                      # un campo de texto no es un botón
    assert _res(pg, "a", "click", kind="botón", verify=False)[0].selector == "#a"


def test_deshabilitado_se_descarta(pg):
    assert _res(pg, "dis", "fill")[0] is None


def test_firma_cacheada_veta_otro_tag(pg):
    assert _res(pg, "a", "fill", sig={"tag": "SELECT"})[0] is None
    assert _res(pg, "a", "fill", sig={"tag": "INPUT", "type": "email"})[0] is None
    assert _res(pg, "a", "fill", sig={"tag": "INPUT", "type": "text", "name": "otro"})[0].selector == "#a"


def test_siguiente_candidato_la_redaccion_de_respaldo(pg):
    tr: list = []
    r, m = _res(pg, "b", "fill", write="a", trace=tr)           # la elección es el botón (mal); lo redactado, el input
    assert r is not None and r.selector == "#a"
    assert [t["ok"] for t in tr] == [False, True] and m.calls == 2
    r, _ = _res(pg, "b", "fill", write="b")                     # ninguno sirve: se abstiene
    assert r is None


def test_verify_healed_error_no_se_acepta(pg):
    ok, why = verify_healed(pg, "#no_existe_jamas", "fill")
    assert ok is False and "no verificable" in why


# ---------------------------------------------------------------- en el runner (meta['healings'])
def _runner(flag):
    m = _Guion("a")
    return RecipeRunner(types.SimpleNamespace(model=m, config=Config(verify_llm_heal=flag))), m


def test_runner_clic_sobre_campo_sin_flag_actua_con_flag_se_abstiene(pg):
    pg.set_content(HTML)
    r = Recipe("t").click("Qwxyz")
    rr, _ = _runner(False)
    meta = {"selector_sources": {}}
    rr._act(pg, r, 0, r.steps[0], {}, meta)                      # como antes: hizo clic en el input equivocado
    assert meta["selector_sources"][0] == "healed"
    assert [h.get("rechazado") for h in meta["healings"]] == [None]
    r = Recipe("t").click("Qwxyz")
    rr, _ = _runner(True)
    meta = {"selector_sources": {}}
    with pytest.raises(_StepError):
        rr._act(pg, r, 0, r.steps[0], {}, meta)
    (h,) = meta["healings"]
    assert h["source"] == "healed" and "no es clicable" in h["rechazado"] and h["candidato"] == "#a"
    assert r.steps[0].selector is None                           # nada cacheado


def test_runner_aceptado_queda_verificado(pg):
    pg.set_content(HTML)
    r = Recipe("t").fill("Qwxyz", "hola")
    rr, _ = _runner(True)
    meta = {"selector_sources": {}}
    rr._act(pg, r, 0, r.steps[0], {}, meta)
    (h,) = meta["healings"]
    assert h["new"] == "#a" and h["source"] == "healed" and h["verificado"] == "ok"
    assert pg.input_value("#a") == "hola"


def test_runner_expect_que_falla_no_cachea_lo_sanado(pg):
    pg.set_content(HTML)
    r = Recipe("t").fill("Qwxyz", "hola", expect={"kind": "value", "sel": "#a", "eq": "otra cosa"})
    rr, _ = _runner(True)
    meta = {"selector_sources": {}}
    with pytest.raises(_StepError, match="expect"):
        rr._act(pg, r, 0, r.steps[0], {}, meta)
    assert r.steps[0].selector is None and r.steps[0].selector_origin != "healed"
    (h,) = meta["healings"]
    assert h["verificado"] == "expect_fallo" and "expect" in h["rechazado"]


# ---------------------------------------------------------------- veto por huella (verify_llm_heal + heal_fingerprint)
HTML_FP = """<body>
<header><input id="busca" type="text" name="q" class="busca"></header>
<form id="f"><input id="p1" type="text" name="nombre" class="campo"><input id="p2" type="text" name="correo" class="campo">
<input id="p3" type="text" name="ciudad" class="campo"><button id="go" type="button">Enviar</button></form>
</body>"""


def _huella(pg, sel):
    from talos.structfp import element_fingerprint
    return element_fingerprint(pg.locator(sel).first, pg)


def test_veto_por_huella_otro_del_mismo_tipo(pg):
    from talos.structfp import fingerprint_veto
    pg.set_content(HTML_FP)
    fp = _huella(pg, "#p3")
    assert fingerprint_veto(pg, "#p3", fp) is None                          # el propio elemento: sin veto
    why = fingerprint_veto(pg, "#p1", fp)                                   # otro input de texto, mismo tipo
    assert why and "prefiere otro" in why
    assert fingerprint_veto(pg, "#p3", None) is None and fingerprint_veto(pg, "", fp) is None
    assert fingerprint_veto(pg, "#no_existe", fp) is None                   # no medible: sin veto (lo decide la firma)


def test_veto_por_huella_no_actua_sin_evidencia_clara(pg):
    from talos.structfp import fingerprint_veto
    pg.set_content(HTML_FP)
    fp = _huella(pg, "#p2")
    assert fingerprint_veto(pg, "#p1", fp, margin=10.0) is None             # margen imposible: nunca veta
    fp_sin_pos = {k: v for k, v in fp.items() if k not in ("pos", "name")}  # sin rasgos que separen a hermanos
    assert fingerprint_veto(pg, "#p1", fp_sin_pos) is None


def test_verify_healed_sin_huella_no_cambia(pg):
    pg.set_content(HTML_FP)
    assert verify_healed(pg, "#p1", "fill") == (True, "ok")
    assert verify_healed(pg, "#p1", "fill", None, None) == (True, "ok")
    ok, why = verify_healed(pg, "#p1", "fill", None, _huella(pg, "#p3"))
    assert ok is False and "huella" in why


def test_resolve_selector_descarta_la_eleccion_vetada_por_la_huella(pg):
    pg.set_content(HTML_FP)
    from talos.healing import interactive_elements
    _Guion.order = [e["sel"].lstrip("#") for e in interactive_elements(pg)]
    fp = _huella(pg, "#p3")
    tr: list = []
    m = _Guion("p1")
    r = resolve_selector(pg, "Qwxyz", kind="campo", model=m, verify_heal=True, action="fill", verify_fp=fp, trace=tr)
    assert r is None and tr and tr[0]["ok"] is False and "huella" in tr[0]["motivo"]
    m = _Guion("p3")                                                         # la correcta pasa
    r = resolve_selector(pg, "Qwxyz", kind="campo", model=m, verify_heal=True, action="fill", verify_fp=fp)
    assert r is not None and r.selector == "#p3"
    m = _Guion("p1")                                                         # sin el flag: la elección equivocada pasa como antes
    r = resolve_selector(pg, "Qwxyz", kind="campo", model=m, verify_heal=False, action="fill", verify_fp=fp)
    assert r is not None and r.selector == "#p1"
