"""Cableado de la HUMANIZACIÓN conductual (talos.human) en el runner — opt-in ``config.humanize``.

Regla dura del feature: con el flag APAGADO (default) el comportamiento debe ser IDÉNTICO al de hoy. Con el flag
ENCENDIDO el tecleo pasa a ser CARÁCTER-A-CARÁCTER (con su retardo por tecla) y el clic hace un movimiento previo
del ratón por una trayectoria (talos.human.mouse_path). Todo se prueba con los fakes (sin navegador ni red).

- APAGADO ⇒ una sola llamada ``press_sequentially(val)`` (un único ('type', sel, val)); ningún 'move' antes del clic.
- ENCENDIDO ⇒ un ('type', sel, ch) por carácter + un 'wait_ms' por carácter; y 'move' antes del ('click', sel).
- La semilla es reproducible (config.humanize_seed) o derivada de la identidad; siempre ``None`` si el flag está off.
"""
import pytest
from _fakes import FakeLocator, FakePage, FakeTalos

from talos.config import Config
from talos.recipe import Recipe
from talos.runner import RecipeRunner


def _runner():
    return RecipeRunner(FakeTalos())


def _on_runner(**cfg):
    rr = _runner()
    rr.talos.config = Config(humanize=True, **cfg)
    return rr


def _vals(**k):
    return {"query": "", "start_url": "", **k}


# ======================================================================================================
# _humanize_seed — la puerta opt-in y la reproducibilidad de la semilla
# ======================================================================================================
def test_seed_none_when_no_config():
    # Sin config (los fakes no traen una) ⇒ None ⇒ camino clásico.
    assert _runner()._humanize_seed(Recipe("d"), 0) is None


def test_seed_none_when_flag_off():
    rr = _runner()
    rr.talos.config = Config(humanize=False, humanize_seed=99)   # seed puesta pero flag OFF ⇒ sigue None
    assert rr._humanize_seed(Recipe("d"), 0) is None


def test_seed_uses_config_seed_plus_step_index():
    rr = _on_runner(humanize_seed=100)
    assert rr._humanize_seed(Recipe("d"), 0) == 100
    assert rr._humanize_seed(Recipe("d"), 3) == 103              # +índice de paso ⇒ cada paso su propio ritmo


def test_seed_derived_from_identity_is_stable():
    rr = _on_runner()                                            # humanize_seed=None ⇒ derivar de la identidad
    a1 = rr._humanize_seed(Recipe("d", identity="ident-A"), 0)
    a2 = rr._humanize_seed(Recipe("d", identity="ident-A"), 0)
    b1 = rr._humanize_seed(Recipe("d", identity="ident-B"), 0)
    assert isinstance(a1, int) and a1 == a2                      # misma identidad ⇒ misma semilla (reproducible)
    assert a1 != b1                                              # identidad distinta ⇒ (casi seguro) semilla distinta


# ======================================================================================================
# TECLEO (mode='type', texto plano) — OFF idéntico, ON carácter-a-carácter
# ======================================================================================================
def _type_recipe():
    return Recipe("d").fill("Campo", "hola", selector="#c", mode="type")


def test_type_off_is_single_press_sequentially():
    page = FakePage(dom={"#c": [{"visible": True}]})
    r = _type_recipe()
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    types = [a for a in page.actions if a[0] == "type"]
    assert types == [("type", "#c", "hola")]                    # UNA llamada con el valor entero (delay fijo)
    assert not any(a[0] == "wait_ms" for a in page.actions)     # sin pausas por carácter


def test_type_on_is_char_by_char_with_delays():
    page = FakePage(dom={"#c": [{"visible": True}]})
    r = _type_recipe()
    _on_runner(humanize_seed=7)._exec_step(page, r, 0, r.steps[0], _vals(), True)
    types = [a for a in page.actions if a[0] == "type"]
    assert types == [("type", "#c", "h"), ("type", "#c", "o"),
                     ("type", "#c", "l"), ("type", "#c", "a")]  # una tecla por acción
    waits = [a for a in page.actions if a[0] == "wait_ms"]
    assert len(waits) == 4                                       # un retardo por carácter (cadencia irregular)
    assert all(a[1] >= 1 for a in waits)                         # retardos > 0


def test_type_on_reproducible_by_seed():
    # Misma semilla ⇒ misma secuencia de retardos (determinismo del feature).
    def _delays(seed):
        page = FakePage(dom={"#c": [{"visible": True}]})
        r = _type_recipe()
        _on_runner(humanize_seed=seed)._exec_step(page, r, 0, r.steps[0], _vals(), True)
        return [a[1] for a in page.actions if a[0] == "wait_ms"]
    assert _delays(42) == _delays(42)
    assert _delays(42) != _delays(43)                            # semilla distinta ⇒ cadencia distinta


# ======================================================================================================
# TECLEO contenteditable-type — también carácter-a-carácter cuando ON (deja intacto el modo insert_text)
# ======================================================================================================
def test_contenteditable_type_on_is_char_by_char():
    page = FakePage(dom={"#ed": [{"visible": True, "eval": {"tag": "div", "editable": True}}]})
    r = Recipe("d").fill("Cuerpo", "hi", selector="#ed", mode="type")
    _on_runner(humanize_seed=1)._exec_step(page, r, 0, r.steps[0], _vals(), True)
    types = [a for a in page.actions if a[0] == "type"]
    assert types == [("type", "#ed", "h"), ("type", "#ed", "i")]


def test_contenteditable_insert_text_untouched_when_off():
    # Sin mode='type', el editor usa insert_text (CDP) tal cual hoy — la humanización no lo toca.
    page = FakePage(dom={"#ed": [{"visible": True, "eval": {"tag": "div", "editable": True}}]})
    r = Recipe("d").fill("Cuerpo", "hola mundo", selector="#ed")
    _on_runner(humanize_seed=1)._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("insert_text", "hola mundo") in page.actions
    assert not any(a[0] == "type" for a in page.actions)


# ======================================================================================================
# CLIC — OFF sin movimiento; ON mueve el ratón por una trayectoria antes del click
# ======================================================================================================
class _Mouse:
    """Ratón falso: registra los ``move`` en page.actions para poder afirmar el trazo."""

    def __init__(self, page):
        self.page = page

    def move(self, x, y):
        self.page.actions.append(("move", x, y))


class _ClickLocator(FakeLocator):
    """Locator con ``bounding_box`` (el fake base no lo tiene). ``.first`` preserva el tipo para no perder el box."""

    def bounding_box(self):
        return self._els[0].get("box") if self._els else None

    @property
    def first(self):
        return _ClickLocator(self.page, self.selector, self._els[:1])


class _ClickPage(FakePage):
    def __init__(self, dom=None):
        super().__init__(dom=dom)
        self.mouse = _Mouse(self)
        self.viewport_size = {"width": 1000, "height": 600}

    def locator(self, selector):
        return _ClickLocator(self, selector, self.dom.get(selector, []))


def _click_recipe():
    return Recipe("d").click("Botón", selector="#btn")


def test_click_off_has_no_mouse_move():
    page = _ClickPage(dom={"#btn": [{"visible": True, "box": {"x": 100, "y": 100, "width": 40, "height": 20}}]})
    r = _click_recipe()
    _runner()._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("click", "#btn") in page.actions
    assert not any(a[0] == "move" for a in page.actions)        # OFF: clic seco, sin aproximación del ratón


def test_click_on_moves_mouse_then_clicks():
    page = _ClickPage(dom={"#btn": [{"visible": True, "box": {"x": 100, "y": 100, "width": 40, "height": 20}}]})
    r = _click_recipe()
    _on_runner(humanize_seed=5)._exec_step(page, r, 0, r.steps[0], _vals(), True)
    moves = [a for a in page.actions if a[0] == "move"]
    assert len(moves) >= 2                                       # una trayectoria de varios waypoints
    # el último waypoint cae EXACTO en el centro del bounding_box (120, 110)
    assert moves[-1] == ("move", 120.0, 110.0)
    # y el clic ocurre DESPUÉS del último move (la semántica del clic no cambia)
    assert page.actions.index(("click", "#btn")) > page.actions.index(moves[-1])


def test_click_on_invisible_box_none_degrades_to_direct_click():
    # bounding_box None (modo invisible / fuera de viewport) ⇒ clic directo, sin romper.
    page = _ClickPage(dom={"#btn": [{"visible": True}]})       # sin 'box' ⇒ bounding_box() devuelve None
    r = _click_recipe()
    _on_runner(humanize_seed=5)._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("click", "#btn") in page.actions
    assert not any(a[0] == "move" for a in page.actions)


# ======================================================================================================
# NO REGRESIÓN — con el flag OFF, la secuencia COMPLETA de acciones es idéntica con o sin config presente
# ======================================================================================================
def test_off_actions_identical_with_and_without_config():
    def _run(rr):
        page = FakePage(dom={"#c": [{"visible": True}]})
        r = _type_recipe()
        rr._exec_step(page, r, 0, r.steps[0], _vals(), True)
        return page.actions
    base = _run(_runner())                                       # sin config
    off = _runner()
    off.talos.config = Config(humanize=False)                   # con config, flag OFF
    assert _run(off) == base
