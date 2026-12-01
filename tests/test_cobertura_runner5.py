"""Cobertura de las primitivas de escritura del runner: ``_apply*``, eco y verificación por paso, ``expect``, fecha,
typeahead (pick), clic/tecleo humanos y semilla de humanización.

Lo que se afirma: un valor que no «pegó» falla el paso (nunca se da por escrito), un widget raro se reencamina sin
forzar el DOM, la humanización nunca cambia el resultado y degrada al camino clásico. Sin Chromium."""
from __future__ import annotations

import types

import pytest
from _fakes import FakeLocator
from test_cobertura_runner import RPage, _talos

from talos import runner as R
from talos.recipe import Recipe, Step
from talos.runner import RecipeRunner, _StepError

OPT = '[role="option"], li[role="option"], [role="listbox"] li, .autocomplete-option'


def _rr(tmp_path, **cfg):
    return RecipeRunner(_talos(tmp_path, **cfg))


def _w(**kw):
    """Elemento falso con sniff de widget (``eval`` es lo que devuelve ``loc.evaluate``)."""
    base = {"tag": "input", "type": "text", "role": "", "readonly": False, "disabled": False, "editable": False}
    base.update(kw)
    return {"eval": base}


class _Mouse:
    def __init__(self):
        self.moves = []

    def move(self, x, y):
        self.moves.append((x, y))


class HPage(RPage):
    """Página con ratón y teclado falsos."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.mouse = _Mouse()


class BLoc(FakeLocator):
    """Locator con ``bounding_box`` y ``.page`` (clic humano)."""
    box = {"x": 100.0, "y": 50.0, "width": 40.0, "height": 20.0}

    def bounding_box(self):
        return self.box

    @property
    def first(self):
        return self


# --------------------------------------------------------------------------------------------------
# _apply_fill / _apply / _apply_select
# --------------------------------------------------------------------------------------------------
def test_apply_fill_reencamina_por_widget_y_no_fuerza_los_readonly(tmp_path):
    rr = _rr(tmp_path)
    st = Step(action="fill", value="{v}")
    page = RPage({"#t": [_w(readonly=True)], "#s": [_w(tag="select")], "#c": [_w(type="checkbox")],
                  "#n": [_w()], "#e": [_w(editable=True)]})
    with pytest.raises(_StepError, match="readonly"):
        rr._apply_fill(page.locator("#t").first, st, {"v": "x"})
    assert page.actions == []                                           # NUNCA toca el DOM de un campo de solo lectura
    rr._apply_fill(page.locator("#s").first, st, {"v": "B"})
    rr._apply_fill(page.locator("#c").first, st, {"v": "si"})
    rr._apply_fill(page.locator("#c").first, st, {"v": "no"})
    rr._apply_fill(page.locator("#n").first, st, {"v": "texto"})
    assert page.actions == [("select", "#s", "B"), ("check", "#c", True), ("check", "#c", False),
                            ("fill", "#n", "texto")]


def test_apply_fill_contenteditable_borra_y_escribe_con_el_pipeline_de_entrada(tmp_path):
    rr = _rr(tmp_path)
    page = RPage({"#e": [_w(editable=True)]})
    loc = page.locator("#e").first
    loc.page = page
    rr._apply_fill(loc, Step(action="fill", value="hola"), {})
    assert page.actions == [("click", "#e"), ("press", "#e", "ControlOrMeta+a"), ("press", "#e", "Delete"),
                            ("insert_text", "hola")]
    page.actions.clear()
    rr._apply_fill(loc, Step(action="fill", value="hola", mode="type"), {})
    assert page.actions[:3] == [("click", "#e"), ("press", "#e", "ControlOrMeta+a"), ("press", "#e", "Delete")]
    assert page.actions[3] == ("type", "#e", "hola")                    # mode=type: tecleo real, no insert_text


def test_apply_fill_mode_type_limpia_primero_y_tolera_un_widget_que_no_acepta_fill_vacio(tmp_path):
    rr = _rr(tmp_path)
    page = RPage({"#n": [_w()]})
    loc = page.locator("#n").first
    loc.page = page
    orig = loc.fill

    def _no_vacio(v):
        if v == "":
            raise RuntimeError("no editable")
        orig(v)

    loc.fill = _no_vacio
    rr._apply_fill(loc, Step(action="fill", value="abc", mode="type"), {})
    assert ("type", "#n", "abc") in page.actions                        # siguió tecleando pese a fill('') fallido


def test_apply_despacha_check_press_select_y_click(tmp_path):
    rr = _rr(tmp_path)
    page = RPage({"#a": [_w()]})
    loc = page.locator("#a").first
    rr._apply(loc, Step(action="check", value="0"), {})
    rr._apply(loc, Step(action="press", value=None), {})                # sin value → Enter
    rr._apply(loc, Step(action="press", value="Tab"), {})
    rr._apply(loc, Step(action="select", value="X"), {})
    rr._apply(loc, Step(action="click"), {})
    assert page.actions == [("check", "#a", False), ("press", "#a", "Enter"), ("press", "#a", "Tab"),
                            ("select", "#a", "X"), ("click", "#a")]


def test_apply_select_prueba_value_y_luego_etiqueta():
    llamadas = []

    class _Sel:
        def select_option(self, *a, **k):
            llamadas.append((a, k))
            if a:
                raise RuntimeError("sin value")

    RecipeRunner._apply_select(_Sel(), "Bogotá")
    assert llamadas == [(("Bogotá",), {}), ((), {"label": "Bogotá"})]


# --------------------------------------------------------------------------------------------------
# clic humano, cursor virtual, tecleo humano, semilla
# --------------------------------------------------------------------------------------------------
def _hloc(page):
    loc = BLoc(page, "#b", [{}])
    loc.page = page
    return loc


def test_human_click_sin_semilla_es_el_clic_de_siempre(tmp_path):
    page = HPage({})
    _rr(tmp_path)._human_click(_hloc(page), None)
    assert page.mouse.moves == [] and page.actions == [("click", "#b")]


def test_human_click_con_semilla_mueve_el_cursor_y_recuerda_donde_clico(tmp_path):
    rr = _rr(tmp_path)
    page = HPage({})
    page.viewport_size = {"width": 800, "height": 600}
    rr._human_click(_hloc(page), 7)
    assert page.mouse.moves and page.actions[-1] == ("click", "#b")
    assert rr._cursor == (120.0, 60.0)                                  # centro del elemento
    n = len(page.mouse.moves)
    rr._human_click(_hloc(page), 8)
    assert len(page.mouse.moves) > n
    # el 2º trayecto arranca cerca de donde terminó el 1º, no del centro del viewport (continuidad)
    assert abs(page.mouse.moves[n][0] - 120.0) < abs(page.mouse.moves[n][0] - 400.0)


def test_human_click_degrada_al_clic_directo_si_el_movimiento_falla(tmp_path):
    rr = _rr(tmp_path)
    page = HPage({})

    def _boom(x, y):
        raise RuntimeError("página cerrada")

    page.mouse.move = _boom
    rr._human_click(_hloc(page), 3)
    assert page.actions == [("click", "#b")]                            # el movimiento nunca cambia la semántica
    loc = _hloc(page)
    loc.box = None                                                      # modo invisible: sin bounding_box
    page.actions.clear()
    rr._human_click(loc, 3)
    assert page.actions == [("click", "#b")]


def test_cursor_pos_viewport_legible_ilegible_y_continuidad(tmp_path):
    rr = _rr(tmp_path)
    p1 = HPage({})
    p1.viewport_size = {"width": 1000, "height": 500}
    assert rr._cursor_pos(p1) == (500.0, 250.0)
    assert rr._cursor_pos(HPage({})) == (500.0, 250.0)                   # ya guardado: continuidad
    rr2 = _rr(tmp_path)
    p2 = HPage({})
    p2.viewport_size = {"width": "x"}                                    # KeyError/TypeError al leer
    assert rr2._cursor_pos(p2) == (640.0, 400.0)
    rr3 = _rr(tmp_path)
    assert rr3._cursor_pos(HPage({})) == (640.0, 400.0)                  # sin viewport


def test_type_humanly_clasico_humano_y_degradacion(tmp_path):
    rr = _rr(tmp_path)
    page = HPage({"#i": [_w()]})
    loc = page.locator("#i").first
    loc.page = page
    rr._type_humanly(loc, "ab", None)
    assert page.actions == [("type", "#i", "ab")]                       # flag apagado = delay fijo de hoy
    page.actions.clear()
    rr._type_humanly(loc, "ab", 5)
    assert [a for a in page.actions if a[0] == "type"] == [("type", "#i", "a"), ("type", "#i", "b")]


def test_type_humanly_no_concatena_encima_de_un_tecleo_parcial(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    page = HPage({"#i": [_w()]})
    loc = page.locator("#i").first
    loc.page = page
    # (a) falla ANTES de escribir nada → degrada al tecleo clásico completo
    monkeypatch.setattr(R.human, "type_delays", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    rr._type_humanly(loc, "xyz", 5)
    assert page.actions == [("type", "#i", "xyz")]
    # (b) falla a media escritura → se relanza (reescribir el total encima duplicaría el valor)
    monkeypatch.setattr(R.human, "type_delays", lambda text, **k: [1] * len(text))
    n = []

    def _a_la_segunda(ch, delay=None):
        n.append(ch)
        if len(n) == 2:
            raise RuntimeError("se cortó")

    loc.press_sequentially = _a_la_segunda
    with pytest.raises(RuntimeError):
        rr._type_humanly(loc, "abc", 5)
    assert n == ["a", "b"]


def test_humanize_seed_apagada_fija_derivada_y_con_config_rota(tmp_path):
    r = Recipe("r", identity="idA")
    assert _rr(tmp_path)._humanize_seed(r, 0) is None                   # apagada = camino clásico
    assert _rr(tmp_path, humanize=True, humanize_seed=100)._humanize_seed(r, 3) == 103
    rr = _rr(tmp_path, humanize=True)
    rr._humanize_run_salt = 5
    a, b = rr._humanize_seed(r, 0), rr._humanize_seed(r, 1)
    assert a is not None and b == a + 1                                  # cada paso, su propio ritmo
    rr2 = _rr(tmp_path, humanize=True)
    assert isinstance(rr2._humanize_seed(r, 0), int) and rr2._humanize_run_salt is not None   # salt perezoso
    rr3 = RecipeRunner(types.SimpleNamespace(config=types.SimpleNamespace(
        humanize=True, humanize_seed="no-es-int")))
    assert rr3._humanize_seed(r, 0) is None                              # config ilegible → clásico


# --------------------------------------------------------------------------------------------------
# verificación por paso / eco
# --------------------------------------------------------------------------------------------------
def test_verify_step_expect_falla_y_autoeco_solo_en_escritura(tmp_path):
    rr = _rr(tmp_path)
    page = RPage({"#c": [{"value": "otro"}]})
    st = Step(action="fill", value="uno", expect={"kind": "value", "sel": "#c", "eq": "uno"})
    with pytest.raises(_StepError, match="expect no se cumplió"):
        rr._verify_step(page, st, 0, {}, "#c", {"write_recipe": True})
    rr._verify_step(page, st, -1, {}, "#c", {"write_recipe": True})        # los pasos de login no se verifican
    sin = Step(action="fill", value="uno", target="Campo")
    rr._verify_step(page, sin, 0, {}, "#c", {"write_recipe": False})       # lectura: sin autoeco
    rr._verify_step(page, sin, 0, {}, None, {"write_recipe": True})        # sin selector estable: tampoco
    with pytest.raises(_StepError, match="ECO paso 0"):
        rr._verify_step(page, sin, 0, {}, "#c", {"write_recipe": True})    # escritura: el DOM quedó en 'otro'


def test_verify_step_upload_vacio_falla(tmp_path):
    rr = _rr(tmp_path)
    page = RPage({"#f": [{"eval": 0}]})
    with pytest.raises(_StepError, match="VACÍO"):
        rr._verify_step(page, Step(action="upload", value="a.pdf"), 1, {}, "#f", {"write_recipe": True})
    page2 = RPage({"#f": [{"eval": 2}]})
    rr._verify_step(page2, Step(action="upload", value="a.pdf"), 1, {}, "#f", {"write_recipe": True})
    page3 = RPage({})
    page3.locator = lambda s: (_ for _ in ()).throw(RuntimeError("x"))
    RecipeRunner._echo_upload(page3, Step(action="upload"), 0, "#f")      # no legible: no bloquea (el gate re-verifica)


def test_echo_value_por_widget_y_lectura_imposible():
    st = Step(action="fill", value="Hola  Mundo")
    ok = RPage({"#t": [dict(_w(), value="hola mundo")]})
    RecipeRunner._echo_value(ok, st, 0, {}, "#t")                          # normaliza espacios y mayúsculas
    mal = RPage({"#t": [dict(_w(), value="")]})
    with pytest.raises(_StepError, match="rechazo silencioso"):
        RecipeRunner._echo_value(mal, st, 0, {}, "#t")
    chk = RPage({"#c": [dict(_w(type="checkbox"), checked=True)]})
    RecipeRunner._echo_value(chk, Step(action="check", value="si"), 0, {}, "#c")
    with pytest.raises(_StepError):
        RecipeRunner._echo_value(chk, Step(action="check", value="no"), 0, {}, "#c")
    ce = RPage({"#e": [dict(_w(editable=True), text="contenido")]})
    RecipeRunner._echo_value(ce, Step(action="fill", value="contenido"), 0, {}, "#e")
    sel = RPage({"#s": [dict(_w(tag="select"), value="B", selected_label="Beta")]})
    RecipeRunner._echo_value(sel, Step(action="select", value="Beta"), 0, {}, "#s")
    RecipeRunner._echo_value(ok, st, 0, {}, "#t", want_override="HOLA MUNDO")
    rota = RPage({})
    rota.locator = lambda s: (_ for _ in ()).throw(RuntimeError("x"))
    RecipeRunner._echo_value(rota, st, 0, {}, "#t")                        # ilegible → no bloquea


def test_echo_semantic_compara_y_tolera_no_inputs():
    class _L:
        def __init__(self, v):
            self.v = v

        def input_value(self):
            if isinstance(self.v, Exception):
                raise self.v
            return self.v

    st = Step(action="fill", target="Cédula")
    RecipeRunner._echo_semantic(_L(" ABC "), "abc", 0, st)
    with pytest.raises(_StepError, match="eco no coincide"):
        RecipeRunner._echo_semantic(_L(""), "abc", 0, st)
    RecipeRunner._echo_semantic(_L(RuntimeError("contenteditable")), "abc", 0, st)


def test_eval_expect_todos_los_kinds(tmp_path):
    rr = _rr(tmp_path)
    page = RPage({"#v": [{"value": "uno", "text": "T", "checked": True, "visible": True}],
                  "#h": [{"visible": False}]}, url="https://p/ok?x=1")
    ev = rr._eval_expect
    assert ev(page, {"kind": "value", "sel": "#v", "eq": "UNO"}, {})[0] is True
    assert ev(page, {"kind": "value", "sel": "#v", "eq": "dos"}, {})[0] is False
    assert ev(page, {"kind": "text", "sel": "#v", "eq": "t"}, {})[0] is True
    assert ev(page, {"kind": "checked", "sel": "#v"}, {})[0] is True
    assert ev(page, {"kind": "count", "sel": "#v", "eq": 1}, {})[0] is True
    assert ev(page, {"kind": "count", "sel": "#v", "eq": 2}, {})[0] is False
    assert ev(page, {"kind": "visible", "sel": "#v"}, {})[0] is True
    assert ev(page, {"kind": "visible", "sel": "#h"}, {})[0] is False
    assert ev(page, {"kind": "absent", "sel": "#nada"}, {})[0] is True
    assert ev(page, {"kind": "absent", "sel": "#v"}, {})[1] == "presente"
    assert ev(page, {"kind": "url", "eq": "/ok"}, {})[0] is True
    marco = types.SimpleNamespace(locator=page.locator)                     # FrameLocator: sin .url
    assert ev(marco, {"kind": "url", "eq": "/ok"}, {}, page=page)[0] is True
    assert ev(marco, {"kind": "url", "eq": "/ok"}, {})[0] is False
    assert ev(page, {"kind": "rarito"}, {}) == (True, "")                  # desconocido a nivel paso no bloquea
    ok, why = ev(types.SimpleNamespace(locator=lambda s: (_ for _ in ()).throw(RuntimeError("x"))),
                 {"kind": "visible", "sel": "#v"}, {})
    assert ok is False and "error evaluando expect" in why


# --------------------------------------------------------------------------------------------------
# fecha
# --------------------------------------------------------------------------------------------------
def _date_env(tmp_path, el, **step):
    rr = _rr(tmp_path)
    page = RPage({"#f": [el]})
    page.context = types.SimpleNamespace(pages=[page])
    base = dict(action="date", selector="#f", value="2026-07-17", target="Fecha")
    base.update(step)
    r = Recipe("d", start_url="https://p/")
    r.steps = [Step(**base)]
    meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None, "write_recipe": True}
    return rr, page, r, meta


def test_date_valida_antes_de_tocar_el_campo(tmp_path):
    rr, page, r, meta = _date_env(tmp_path, _w(), value="{f}")
    with pytest.raises(_StepError, match="sin resolver"):
        rr._do_date(page, r, 0, r.steps[0], {}, meta)
    with pytest.raises(_StepError, match="ISO"):
        rr._do_date(page, r, 0, r.steps[0], {"f": "17/07/2026"}, meta)
    r.steps[0].selector = "#no-existe"
    with pytest.raises(_StepError, match="no se resolvió"):
        rr._do_date(page, r, 0, r.steps[0], {"f": "2026-07-17"}, meta)
    assert page.actions == []


def test_date_native_y_type_con_formato_y_eco_por_tripleta(tmp_path):
    rr, page, r, meta = _date_env(tmp_path, dict(_w(type="date"), value="2026-07-17"))
    rr._do_date(page, r, 0, r.steps[0], {}, meta)
    assert ("fill", "#f", "2026-07-17") in page.actions                    # nativo: ISO directo
    assert meta["submitted"]["trace"][-1]["echo"] == "2026-07-17"
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="17/7/2026"), date_format="dd/mm/yyyy")
    rr._do_date(page, r, 0, r.steps[0], {}, meta)                           # la máscara reformateó: misma tripleta
    assert ("type", "#f", "17/07/2026") in page.actions                     # el display según date_format
    assert ("press", "#f", "Tab") in page.actions                           # blur para que el picker confirme
    assert meta["submitted"]["trace"][-1]["fmt"] == "dd/mm/yyyy"


def test_date_eco_distinto_falla_y_readonly_auto_pide_calendario(tmp_path, monkeypatch):
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="18/07/2026"))
    monkeypatch.setattr(FakeLocator, "input_value", lambda self: "18/07/2026")      # el DOM quedó con OTRA fecha
    with pytest.raises(_StepError, match="ECO date"):
        rr._do_date(page, r, 0, r.steps[0], {}, meta)
    rr, page, r, meta = _date_env(tmp_path, _w(readonly=True))
    with pytest.raises(_StepError, match="calendar"):
        rr._do_date(page, r, 0, r.steps[0], {}, meta)
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="x"), expect={"kind": "value", "sel": "#f", "eq": "y"})
    with pytest.raises(_StepError, match="expect no se cumplió"):
        rr._do_date(page, r, 0, r.steps[0], {}, meta)


def test_date_fill_vacio_o_tab_que_fallan_y_eco_ilegible_no_bloquean(tmp_path, monkeypatch):
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="17/07/2026"))
    orig_loc = page.locator

    def _loc(sel):
        loc = orig_loc(sel)

        def _fill(v):
            raise RuntimeError("no fill")

        def _press(k):
            raise RuntimeError("no press")

        loc.fill, loc.press = _fill, _press
        return loc

    page.locator = _loc
    assert rr._do_date(page, r, 0, r.steps[0], {}, meta) is not None
    rr, page, r, meta = _date_env(tmp_path, dict(_w(), value="x"))
    monkeypatch.setattr(FakeLocator, "input_value", lambda self: (_ for _ in ()).throw(RuntimeError("x")))
    assert rr._do_date(page, r, 0, r.steps[0], {}, meta) is not None           # no se pudo releer: el gate re-verifica


# --------------------------------------------------------------------------------------------------
# typeahead (pick)
# --------------------------------------------------------------------------------------------------
def _pick_env(tmp_path, opciones, el=None, escritura=False, **step):
    rr = _rr(tmp_path)
    inp = el or dict(_w(), value="Colombia", attrs={})
    page = RPage({"#cb": [inp], OPT: [{"text": o, "visible": True} for o in opciones]})
    page.context = types.SimpleNamespace(pages=[page])
    base = dict(action="pick", selector="#cb", value="Colom", option="Colombia", target="País")
    base.update(step)
    r = Recipe("p", start_url="https://p/")
    r.steps = [Step(**base)]
    meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None, "write_recipe": escritura}
    return rr, page, r, meta


def test_pick_valida_parametros_y_min_chars_antes_de_teclear(tmp_path):
    rr, page, r, meta = _pick_env(tmp_path, ["Colombia"], value="{v}")
    with pytest.raises(_StepError, match="sin resolver"):
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    r.steps[0].value, r.steps[0].min_chars = "Co", 3
    with pytest.raises(_StepError, match="min_chars"):
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    r.steps[0].min_chars, r.steps[0].selector = None, "#no-existe"
    with pytest.raises(_StepError, match="no se resolvió"):
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    assert page.actions == []


def test_pick_elige_la_opcion_exacta_y_verifica_el_eco_contra_la_opcion(tmp_path, monkeypatch):
    rr, page, r, meta = _pick_env(tmp_path, ["Colombia del Norte", "Colombia"], escritura=True)
    monkeypatch.setattr(FakeLocator, "input_value", lambda self: "Colombia")      # el combobox quedó con la OPCIÓN
    rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    assert ("type", "#cb", "Colom") in page.actions and ("press", "#cb", "Escape") not in page.actions
    assert meta["submitted"]["trace"][-1]["echo"] == "Colombia"
    rr, page, r, meta = _pick_env(tmp_path, ["Colombia"], escritura=True)
    monkeypatch.setattr(FakeLocator, "input_value", lambda self: "Colom")         # quedó el prefijo tecleado
    with pytest.raises(_StepError, match="ECO paso 0"):
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)


def test_pick_sin_la_opcion_exacta_es_no_match_limpio_y_cierra_con_escape(tmp_path):
    rr, page, r, meta = _pick_env(tmp_path, ["Colombiana", "Costa Rica"])
    with pytest.raises(_StepError, match="NO_MATCH") as ei:
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    assert "Costa Rica" in str(ei.value)                                    # enumera lo que sí hay
    assert ("press", "#cb", "Escape") in page.actions                       # jamás commitea la resaltada


def test_pick_expect_explicito_manda_sobre_el_autoeco(tmp_path):
    rr, page, r, meta = _pick_env(tmp_path, ["Colombia"], expect={"kind": "value", "sel": "#cb", "eq": "otra"})
    with pytest.raises(_StepError, match="expect no se cumplió"):
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)


def test_pick_clic_fallido_cae_a_teclado_y_sin_teclado_falla(tmp_path):
    rr, page, r, meta = _pick_env(tmp_path, ["Colombia"])
    orig = page.locator

    def _loc(sel):
        loc = orig(sel)
        if sel == OPT:
            loc2 = loc.nth(0)
            loc2.click = lambda: (_ for _ in ()).throw(RuntimeError("tapado por overlay"))
            loc.nth = lambda j: loc2
        return loc

    page.locator = _loc
    monkey = {}
    rr._pick_keyboard = lambda *a, **k: monkey.setdefault("llamado", True)
    rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    assert monkey["llamado"] is True
    rr._pick_keyboard = lambda *a, **k: False
    with pytest.raises(_StepError, match="ni click ni teclado"):
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    assert ("press", "#cb", "Escape") in page.actions


def test_pick_mode_keyboard_exitoso_y_fallido(tmp_path):
    rr, page, r, meta = _pick_env(tmp_path, ["Colombia"], mode="keyboard")
    rr._pick_keyboard = lambda *a, **k: True
    rr._do_pick(page, r, 0, r.steps[0], {}, meta)
    rr._pick_keyboard = lambda *a, **k: False
    with pytest.raises(_StepError, match="por teclado"):
        rr._do_pick(page, r, 0, r.steps[0], {}, meta)


def test_pick_keyboard_solo_da_enter_cuando_la_activa_es_la_opcion(tmp_path):
    rr = _rr(tmp_path)

    class _Inp:
        def __init__(self, textos, falla_en=None):
            self.textos = iter(textos)
            self.teclas = []
            self.falla_en = falla_en

        def press(self, k):
            self.teclas.append(k)
            if self.falla_en and k == self.falla_en:
                raise RuntimeError("x")

    rr._pick_active_text = lambda root, inp, panel: next(inp.textos, None)
    inp = _Inp(["Colombia del Norte", "colombia"])
    assert rr._pick_keyboard(inp, None, None, "Colombia") is True
    assert inp.teclas == ["ArrowDown", "ArrowDown", "Enter"]               # Enter SOLO tras leer la opción correcta
    inp2 = _Inp([])                                                         # nunca hay opción activa
    assert rr._pick_keyboard(inp2, None, None, "Colombia") is False
    assert "Enter" not in inp2.teclas and len(inp2.teclas) == 20            # jamás Enter a ciegas
    assert rr._pick_keyboard(_Inp(["x"], falla_en="ArrowDown"), None, None, "x") is False
    assert rr._pick_keyboard(_Inp(["x"], falla_en="Enter"), None, None, "x") is False


def test_pick_active_text_por_activedescendant_o_por_aria_selected():
    inp = FakeLocator(RPage(), "#cb", [{"attrs": {"aria-activedescendant": "o2"}}])
    root = RPage({"#o2": [{"text": "Opción 2"}]})
    assert RecipeRunner._pick_active_text(root, inp, None) == "Opción 2"
    inp_sin = FakeLocator(RPage(), "#cb", [{"attrs": {}}])
    panel = RPage({'[role="option"][aria-selected="true"]': [{"text": "Marcada", "visible": True}]})
    assert RecipeRunner._pick_active_text(root, inp_sin, panel) == "Marcada"
    assert RecipeRunner._pick_active_text(RPage({}), inp_sin, None) is None
    rota = RPage({})
    rota.locator = lambda s: (_ for _ in ()).throw(RuntimeError("x"))
    assert RecipeRunner._pick_active_text(rota, inp, None) is None          # errores → «no se sabe»


def test_pick_panel_por_aria_controls_y_wait_option_presupuestada(tmp_path):
    inp = FakeLocator(RPage(), "#cb", [{"attrs": {"aria-controls": "lb"}}])
    root = RPage({"#lb": [{}]})
    assert RecipeRunner._pick_panel(root, inp) is not None
    assert RecipeRunner._pick_panel(RPage({}), inp) is None                  # id inexistente → buscar en toda la raíz
    assert RecipeRunner._pick_panel(root, FakeLocator(RPage(), "#x", [{}])) is None
    inp.get_attribute = lambda n: (_ for _ in ()).throw(RuntimeError("x"))
    assert RecipeRunner._pick_panel(root, inp) is None
    rr = _rr(tmp_path)
    page = RPage({OPT: []})                                                   # sin opciones: espera y vence el presupuesto
    t = iter([0.0, 1.0, 2.0, 3.5])
    import time as _t
    orig = _t.monotonic
    R.time.monotonic = lambda: next(t, 99.0)
    try:
        assert rr._pick_wait_option(page, page, None, "X") is None
    finally:
        R.time.monotonic = orig
    assert ("wait_ms", 150) in page.actions
    rota = RPage({OPT: []})
    rota.wait_for_timeout = lambda ms: (_ for _ in ()).throw(RuntimeError("cerrado"))
    assert rr._pick_wait_option(rota, rota, None, "X") is None               # navegador muerto → sin opción


def test_option_helpers_toleran_locators_rotos():
    rota = RPage({})
    rota.locator = lambda s: (_ for _ in ()).throw(RuntimeError("x"))
    assert RecipeRunner._pick_option(rota, "a") is None
    assert RecipeRunner._enumerate_options(rota) == []
    page = RPage({OPT: [{"text": " Uno ", "visible": True}, {"text": "Oculta", "visible": False}]})
    assert RecipeRunner._enumerate_options(page) == ["Uno"]                  # solo las visibles
    assert RecipeRunner._pick_option(page, "uno") is not None
    assert RecipeRunner._pick_option(page, "oculta") is None
    RecipeRunner._pick_dismiss(types.SimpleNamespace(press=lambda k: (_ for _ in ()).throw(RuntimeError("x"))))
