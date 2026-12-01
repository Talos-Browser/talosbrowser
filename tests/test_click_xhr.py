"""Ramas de la espera de los XHR/fetch que dispara un CLICK/PRESS (``_vigia_xhr``/``_esperar_xhr``) sobre una página
falsa. Cada ``wait_for_timeout`` duerme de verdad y dispara los eventos que el guion tenga para ese instante."""
import time

import pytest

from talos import runner as R
from talos.recipe import Step
from talos.runner import RecipeRunner


class _Req:
    def __init__(self, tipo="fetch", nav=False):
        self.resource_type, self._nav = tipo, nav

    def is_navigation_request(self):
        return self._nav


class _Page:
    """``guion``: lista de (segundos desde el inicio de la espera, evento, petición)."""

    def __init__(self, guion=()):
        self.oyentes: dict = {}
        self.guion = sorted(guion, key=lambda x: x[0])
        self.t0 = None

    def on(self, ev, fn):
        self.oyentes.setdefault(ev, []).append(fn)

    def remove_listener(self, ev, fn):
        self.oyentes[ev].remove(fn)

    def emitir(self, ev, arg):
        for fn in list(self.oyentes.get(ev, [])):
            fn(arg)

    def wait_for_timeout(self, ms):
        if self.t0 is None:
            self.t0 = time.monotonic()
        time.sleep(ms / 1000)
        while self.guion and time.monotonic() - self.t0 >= self.guion[0][0]:
            _, ev, req = self.guion.pop(0)
            self.emitir(ev, req)


def _oyentes(page):
    return sum(len(v) for v in page.oyentes.values())


def _esperar(page, antes=(), **kw):
    """Instala el vigía, dispara ``antes`` (lo que pasa DURANTE la acción), espera y devuelve los segundos."""
    vx = RecipeRunner._vigia_xhr(page, Step(action="click", target="Consultar"))
    assert vx is not None
    for ev, req in antes:
        page.emitir(ev, req)
    t = time.monotonic()
    RecipeRunner._esperar_xhr(page, vx, **kw)
    assert _oyentes(page) == 0                              # siempre suelta los oyentes
    return time.monotonic() - t


@pytest.mark.parametrize("step", [Step(action="fill", target="x", value="1"), Step(action="goto", url="http://e/")])
def test_solo_click_o_press(step):
    assert RecipeRunner._vigia_xhr(_Page(), step) is None


def test_pagina_sin_eventos_no_vigila():
    assert RecipeRunner._vigia_xhr(object(), Step(action="click", target="x")) is None


def test_sin_peticion_solo_la_gracia():
    dur = _esperar(_Page())
    assert R._XHR_GRACIA_MS / 1000 <= dur < 1.5, dur


def test_espera_la_respuesta_que_salio_durante_el_clic():
    req = _Req()
    dur = _esperar(_Page([(0.6, "requestfinished", req)]), antes=[("request", req)])
    assert 0.6 + R._XHR_QUIETO_MS / 1000 <= dur < 2.5, dur


def test_la_peticion_que_sale_en_la_gracia_tambien_cuenta():
    req = _Req("xhr")
    dur = _esperar(_Page([(0.1, "request", req), (0.7, "requestfinished", req)]))
    assert dur >= 0.7, dur


def test_una_peticion_encadenada_tras_la_primera_se_espera():
    a, b = _Req(), _Req()
    guion = [(0.3, "requestfinished", a), (0.35, "request", b), (0.9, "requestfailed", b)]
    dur = _esperar(_Page(guion), antes=[("request", a)])
    assert dur >= 0.9, dur


def test_documento_imagen_o_navegacion_no_cuentan():
    pg = _Page()
    dur = _esperar(pg, antes=[("request", _Req("document", nav=True)), ("request", _Req("image")),
                              ("request", _Req("fetch", nav=True))])
    assert dur < 1.5, dur                                    # solo la gracia: nada quedó pendiente


def test_si_el_paso_navego_no_espera():
    req = _Req()
    assert _esperar(_Page(), antes=[("request", req)], navego=True) < 0.1


def test_accion_fallida_solo_suelta_los_oyentes():
    assert _esperar(_Page(), antes=[("request", _Req())], solo_quitar=True) < 0.1


def test_una_peticion_que_no_termina_se_corta_en_el_tope(monkeypatch):
    monkeypatch.setattr(R, "_XHR_TOPE_MS", 600)
    dur = _esperar(_Page(), antes=[("request", _Req())])
    assert 0.6 <= dur < 2.0, dur


def test_wait_click_xhr_apagado_no_vigila(tmp_path):
    from talos import Talos
    from talos.config import Config
    t = Talos(config=Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", wait_click_xhr=False))
    assert RecipeRunner(t)._wait_click_xhr() is False
    t2 = Talos(config=Config(storage_dir=tmp_path / "p2", evidence_dir=tmp_path / "e2"))
    assert RecipeRunner(t2)._wait_click_xhr() is True
