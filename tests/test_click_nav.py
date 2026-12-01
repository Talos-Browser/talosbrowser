"""Ramas de la espera de un CLICK/PRESS con ``nav=True`` (``_vigia_nav``/``_esperar_nav``) sobre una página falsa.

La página falsa guarda sus oyentes y cada ``wait_for_event`` consume un guion: ``("nav", eventos)`` dispara esos
eventos y devuelve; ``("timeout", eventos)`` los dispara y lanza el timeout (lo que pasó durante la espera)."""
import pytest

from talos.recipe import Step
from talos.runner import _NAV_GRACIA_MARCO_MS, _NAV_GRACIA_MS, RecipeRunner


class _Req:
    def __init__(self, frame, nav=True):
        self.frame, self._nav = frame, nav

    def is_navigation_request(self):
        return self._nav


class _Page:
    def __init__(self, guion=()):
        self.main_frame = object()
        self.oyentes: dict = {}
        self.guion = list(guion)
        self.esperas: list = []
        self.cargas: list = []

    def on(self, ev, fn):
        self.oyentes.setdefault(ev, []).append(fn)

    def remove_listener(self, ev, fn):
        self.oyentes[ev].remove(fn)

    def emitir(self, ev, arg):
        for fn in list(self.oyentes.get(ev, [])):
            fn(arg)

    def _disparar(self, eventos):
        for ev in eventos:
            if ev == "pedida":
                self.emitir("request", _Req(self.main_frame))
            elif ev == "hecha":
                self.emitir("framenavigated", self.main_frame)
            elif ev == "otro_marco":
                self.emitir("framenavigated", object())
                self.emitir("request", _Req(object()))

    def wait_for_event(self, ev, predicate=None, timeout=None):
        self.esperas.append((ev, timeout))
        modo, eventos = self.guion.pop(0)
        self._disparar(eventos)
        if modo == "timeout":
            raise TimeoutError("Timeout")
        return self.main_frame

    def wait_for_load_state(self, estado):
        self.cargas.append(estado)


def _oyentes(page):
    return sum(len(v) for v in page.oyentes.values())


def _correr(page, antes=(), *, solo_quitar=False):
    vigia = RecipeRunner._vigia_nav(page, Step(action="click", target="x", nav=True))
    page._disparar(antes)                                     # lo que pasa DURANTE la acción
    RecipeRunner._esperar_nav(page, vigia, solo_quitar=solo_quitar)
    assert _oyentes(page) == 0                                # nunca quedan oyentes colgados
    return page


@pytest.mark.parametrize("step", [Step(action="click", target="x"), Step(action="fill", target="x", nav=True)])
def test_sin_nav_o_sin_clic_no_vigila(step):
    page = _Page()
    assert RecipeRunner._vigia_nav(page, step) is None
    assert _oyentes(page) == 0
    RecipeRunner._esperar_nav(page, None)                     # no hace nada


def test_pagina_sin_eventos_no_vigila():
    class Doble:
        main_frame = None
    assert RecipeRunner._vigia_nav(Doble(), Step(action="press", target="x", nav=True)) is None


def test_ya_navego_durante_la_accion_solo_espera_la_carga():
    page = _correr(_Page(), ["pedida", "hecha"])
    assert page.esperas == [] and page.cargas == ["domcontentloaded"]


def test_pedida_sin_confirmar_espera_con_el_timeout_de_navegacion():
    page = _correr(_Page([("nav", ["hecha"])]), ["pedida"])
    assert page.esperas == [("framenavigated", None)] and page.cargas == ["domcontentloaded"]


def test_pedida_que_nunca_confirma_no_espera_dos_veces():
    page = _correr(_Page([("timeout", [])]), ["pedida"])     # descarga, 204: la navegación no llega a confirmarse
    assert page.esperas == [("framenavigated", None)] and page.cargas == []


def test_navega_dentro_de_la_gracia():
    page = _correr(_Page([("nav", ["pedida", "hecha"])]))
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MS)] and page.cargas == ["domcontentloaded"]


def test_sin_navegacion_en_la_gracia_sigue_sin_cargar():
    page = _correr(_Page([("timeout", ["otro_marco"])]))     # un iframe que navega no cuenta
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MS)] and page.cargas == []


def test_pedida_durante_la_gracia_espera_al_servidor():
    page = _correr(_Page([("timeout", ["pedida"]), ("nav", ["hecha"])]))
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MS), ("framenavigated", None)]
    assert page.cargas == ["domcontentloaded"]


def test_confirmada_justo_al_vencer_la_gracia_espera_la_carga():
    page = _correr(_Page([("timeout", ["pedida", "hecha"])]))
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MS)] and page.cargas == ["domcontentloaded"]


def test_accion_fallida_solo_suelta_los_oyentes():
    page = _correr(_Page(), ["pedida"], solo_quitar=True)
    assert page.esperas == [] and page.cargas == []


# --- CLICK/PRESS DENTRO de un iframe (``step.frame``): se vigila la navegación de ESE iframe, aunque no lleve nav ---

class _Marco:
    def __init__(self, parent=None):
        self.parent_frame = parent
        self.cargas: list = []

    def wait_for_load_state(self, estado):
        self.cargas.append(estado)


class _PageMarco(_Page):
    """Como ``_Page``, con un iframe (``marco``). La página falsa no tiene ``locator``: el iframe del paso no se
    resuelve y cuenta cualquier iframe (la resolución y los iframes anidados los cubre la prueba con Chromium)."""

    def __init__(self, guion=()):
        super().__init__(guion)
        self.marco = _Marco()

    def _disparar(self, eventos):
        for ev in eventos:
            if ev == "pedida_marco":
                self.emitir("request", _Req(self.marco))
            elif ev == "hecha_marco":
                self.emitir("framenavigated", self.marco)
            else:
                super()._disparar([ev])


def _correr_marco(page, antes=(), *, nav=False, marcos=True):
    vigia = RecipeRunner._vigia_nav(page, Step(action="click", target="x", frame="#marco", nav=nav), marcos)
    page._disparar(antes)
    RecipeRunner._esperar_nav(page, vigia)
    assert _oyentes(page) == 0
    return page


def test_iframe_que_navega_durante_la_accion_espera_la_carga_del_iframe():
    page = _correr_marco(_PageMarco(), ["pedida_marco", "hecha_marco"])
    assert page.esperas == [] and page.marco.cargas == ["domcontentloaded"] and page.cargas == []


def test_iframe_que_pidio_navegar_espera_la_confirmacion_sin_gracia():
    page = _correr_marco(_PageMarco([("nav", ["hecha_marco"])]), ["pedida_marco"])
    assert page.esperas == [("framenavigated", None)] and page.marco.cargas == ["domcontentloaded"]


def test_iframe_que_pide_navegar_en_la_gracia_corta():
    page = _correr_marco(_PageMarco([("nav", ["pedida_marco", "hecha_marco"])]))
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MARCO_MS)] and page.marco.cargas == ["domcontentloaded"]


def test_iframe_sin_navegacion_solo_espera_la_gracia_corta():
    page = _correr_marco(_PageMarco([("timeout", [])]))
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MARCO_MS)] and page.marco.cargas == [] and page.cargas == []


def test_iframe_sin_nav_no_cuenta_la_navegacion_del_documento_principal():
    page = _correr_marco(_PageMarco([("timeout", ["pedida", "hecha"])]))
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MARCO_MS)] and page.cargas == [] and page.marco.cargas == []


def test_nav_true_en_un_iframe_usa_la_gracia_larga():
    page = _correr_marco(_PageMarco([("timeout", [])]), nav=True)
    assert page.esperas == [("framenavigated", _NAV_GRACIA_MS)]


def test_wait_frame_navigation_apagado_no_vigila_el_iframe():
    page = _PageMarco()
    assert RecipeRunner._vigia_nav(page, Step(action="click", target="x", frame="#marco"), False) is None
    assert _oyentes(page) == 0
