"""``read()`` por el navegador con una página de error HTTP."""
import time

import pytest

from talos.reader import _js_render_hints
from tests.test_cobertura_reader import _Page, _nav


class _PageStatus(_Page):
    def __init__(self, status, **kw):
        super().__init__(**kw)
        self._status = status

    def goto(self, url):
        r = super().goto(url)
        r.status = self._status
        return r


@pytest.mark.parametrize("status", [403, 404, 500, 503])
def test_navegador_pagina_de_error_http_no_es_exito(monkeypatch, tmp_path, status):
    r, _t, _reg = _nav(tmp_path, _PageStatus(status), monkeypatch)
    assert r.ok is False and str(status) in r.error
    assert r.metadata["status"] == status
    assert r.markdown                              # el contenido queda para inspeccionarlo


def test_navegador_200_sigue_siendo_exito(monkeypatch, tmp_path):
    r, _t, _reg = _nav(tmp_path, _PageStatus(200), monkeypatch)
    assert r.ok is True and r.metadata["status"] == 200


def test_navegador_pagina_de_error_con_fail_on_http_error_apagado_es_como_antes(monkeypatch, tmp_path):
    """``Config.fail_on_http_error=False`` también apaga esto en ``read`` (vuelve el ``ok=True`` de antes)."""
    from tests.test_cobertura_reader import _T
    monkeypatch.setattr("tests.test_cobertura_reader._T", lambda tmp: _T(tmp, fail_on_http_error=False))
    r, _t, _reg = _nav(tmp_path, _PageStatus(404), monkeypatch)
    assert r.ok is True and r.metadata["status"] == 404


def test_navegador_sin_status_como_antes(monkeypatch, tmp_path):
    r, _t, _reg = _nav(tmp_path, _Page(), monkeypatch)       # el doble viejo no trae status
    assert r.ok is True and "status" not in r.metadata


# --- heurística de shell JS: sin retroceso exponencial ni cuadrático --------------------------------------
def test_raiz_con_muchos_comentarios_y_contenido_no_cuelga():
    # los «<!--v-if-->» de Vue tras <div id="app">: antes 22 comentarios = 3 s y cada 2 más, el cuádruple
    html = '<div id="app">' + "<!---->" * 40 + "<p>contenido</p></div>"
    t = time.perf_counter()
    assert "empty_root" not in _js_render_hints(html)
    assert time.perf_counter() - t < 2.0


def test_raiz_vacia_con_comentarios_se_sigue_detectando():
    assert "empty_root" in _js_render_hints('<div id="root"><!-- a -->\n<!-- b --></div>')
    assert "empty_root" in _js_render_hints('<div id="root"></div>')


def test_contenido_entre_comentarios_no_es_raiz_vacia():
    # antes «.*?» cruzaba el «-->» y el <p> quedaba dentro del «comentario»
    assert "empty_root" not in _js_render_hints('<div id="root"><!-- a --><p>hola</p><!-- b --></div>')


def test_miles_de_aperturas_sin_cerrar_no_son_cuadraticas():
    """Se mide la razón entre 8× y 1× (lo mejor de 3), no un tiempo fijo: con la CPU del servidor ocupada un tope de
    3 s falló sin que nada cambiara. Medido en 3.11 y 3.14: hoy da de 6,5 a 11,4; el código de antes de d1e4ce2, 85."""
    def medir(n):
        html = "<script " * n + "<div " * n + "<div id=root><!-- " * (n // 4)
        mejor = float("inf")
        for _ in range(3):
            t = time.perf_counter()
            _js_render_hints(html)
            mejor = min(mejor, time.perf_counter() - t)
        return mejor
    chico, grande = medir(1250), medir(10000)
    assert grande / max(chico, 1e-3) < 30, (chico, grande)
