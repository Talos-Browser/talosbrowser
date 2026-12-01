"""Paridad del camino rápido del selector cacheado (1 ida y vuelta) con el camino de siempre (3)."""
import pytest

from talos import healing as H

HTML = """<!doctype html><body>
<label for="a">Cédula</label><input id="a" name="ced" type="text">
<input id="oculto" name="o" style="display:none">
<input id="invis" name="i" style="visibility:hidden">
<input id="cero" name="z" style="width:0;height:0;padding:0;border:0">
<div style="display:contents"><input id="cont" name="c"></div>
<select id="s" name="ced"><option>x</option></select>
<details><summary>m</summary><input id="dentro" name="d"></details>
<input class="dup" name="p1"><input class="dup" name="p2">
</body>"""

CASOS = [("#a", {"tag": "INPUT", "name": "ced"}), ("#a", {"tag": "SELECT"}), ("#oculto", None), ("#invis", None),
         ("#cero", None), ("#cont", None), ("#s", {"tag": "SELECT", "name": "ced"}), ("#dentro", None),
         ("#no_existe", None), (".dup", None), ("input[name=ced]", {"tag": "INPUT"})]


@pytest.fixture(scope="module")
def pagina():
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception:
            pytest.skip("sin Chromium")
        pg = br.new_page()
        pg.set_content(HTML)
        yield pg
        br.close()


def _res(pg, sel, sig, strict):
    try:
        r = H.resolve_selector(pg, "Cédula", cached=sel, cached_sig=sig, strict=strict)
    except Exception as exc:                      # AmbiguousLocator, etc.
        return ("exc", type(exc).__name__)
    return None if r is None else (r.selector, r.source, r.signature)


@pytest.mark.parametrize("strict", [False, True])
def test_camino_rapido_decide_igual_que_el_lento(pagina, strict):
    try:
        for sel, sig in CASOS:
            H.CACHED_FAST_PATH = False
            lento = _res(pagina, sel, sig, strict)
            H.CACHED_FAST_PATH = True
            rapido = _res(pagina, sel, sig, strict)
            assert rapido == lento, (sel, rapido, lento)
    finally:
        H.CACHED_FAST_PATH = True


def test_camino_rapido_acepta_el_cacheado_valido(pagina):
    H.CACHED_FAST_PATH = True
    r = H.resolve_selector(pagina, "Cédula", cached="#a", cached_sig={"tag": "INPUT", "name": "ced"})
    assert r and r.source == "cached" and r.signature["tag"] == "INPUT"


def test_sin_evaluate_all_cae_al_camino_lento():
    class Doble:                                   # sin evaluate_all: _cached_fast se abstiene
        def locator(self, s):
            return object()
    assert H._cached_fast(Doble(), "#x") is None
