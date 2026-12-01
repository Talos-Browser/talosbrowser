"""``extract_blocks`` no se vuelve cuadrático con HTML hostil."""
import time

from talos.embedded import extract_blocks

LIMITE_S = 3.0      # antes: 12 s con 160 KB y 16 s con 90 KB; ahora décimas (la CPU del servidor es compartida)


def test_script_sin_cerrar_repetido_no_es_cuadratico():
    t = time.perf_counter()
    assert extract_blocks("<script>" * 20000) == {}
    assert time.perf_counter() - t < LIMITE_S


def test_apertura_sin_mayor_que_no_es_cuadratica():
    t = time.perf_counter()
    assert extract_blocks("<script " * 20000) == {}
    assert time.perf_counter() - t < LIMITE_S


def test_window_sin_cerrar_repetido_no_es_cuadratico():
    html = "<script>" + "window.__a__ = [ " * 5000 + "</script>"
    t = time.perf_counter()
    assert extract_blocks(html) == {}
    assert time.perf_counter() - t < LIMITE_S


def test_lo_normal_sigue_leyendose():
    html = ('<html><script type="application/ld+json">{"a": "1"}</script><script id="__NEXT_DATA__" '
            'type="application/json">{"b": 2}</script><SCRIPT>window.__S__ = {"c": [1, 2, "}"]};</SCRIPT>'
            '<script>x = "<script>"</script></html>')
    assert extract_blocks(html) == {"ld:0": {"a": "1"}, "next": {"b": 2}, "win:__S__": {"c": [1, 2, "}"]}}


def test_un_script_sin_cierre_al_final_no_pierde_los_anteriores():
    html = '<script type="application/ld+json">{"a": 1}</script><script>window.__X__ = {"z": 1}'
    assert extract_blocks(html) == {"ld:0": {"a": 1}}
