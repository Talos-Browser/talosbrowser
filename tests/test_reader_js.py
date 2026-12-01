"""read(): páginas armadas por JS caen al navegador por defecto; páginas cortas legítimas siguen por HTTP;
``ReadResult.empty`` y ``require_content`` (opt-in)."""
import pytest

from talos import reader as RD
from talos.reader import ReadResult, read
from tests.test_reader import FakeResp, FakeTalosR, _patch_fetch

_HEAD = "<!doctype html><html><head><meta charset=utf-8><title>t</title></head><body>"
_LARGO = "<p>" + "texto editorial de la introduccion. " * 12 + "</p>"
_SENT = ReadResult(url="u", final_url="u", ok=True, markdown="DEL_NAVEGADOR contenido real", meta={"path": "browser"})


def _browser(monkeypatch):
    monkeypatch.setattr(RD, "_read_browser", lambda *a, **k: _SENT)


@pytest.mark.parametrize("nombre,html", [
    ("spa_chico", _HEAD + "<div id=root></div><script>document.getElementById('root').innerHTML='x'</script></body></html>"),
    ("next_vacio", _HEAD + "<div id=\"__next\"></div><script src=/a.js></script></body></html>"),
    ("app_vacio", _HEAD + "<div id='app'>\n</div><script src=/a.js></script></body></html>"),
    ("reactroot", _HEAD + "<div data-reactroot=\"\"></div><script src=/a.js></script></body></html>"),
    ("noscript", _HEAD + "<noscript>Necesitas activar JavaScript para usar esto</noscript></body></html>"),
    ("jsonld_y_render", _HEAD + "<script type=application/ld+json>{\"@type\":\"Product\"}</script>"
                        "<script>document.body.append('x')</script></body></html>"),
    ("ssr_parcial", _HEAD + "<main><h1>Catalogo</h1>" + _LARGO + "<div id=root></div></main>"
                    "<script>/* arma la lista */</script></body></html>"),
])
def test_pagina_armada_por_js_cae_al_navegador(monkeypatch, tmp_path, nombre, html):
    _patch_fetch(monkeypatch, FakeResp(html))
    _browser(monkeypatch)
    res = read(FakeTalosR(tmp_path), "https://e.com/p")
    assert res.meta["path"] == "browser", nombre


@pytest.mark.parametrize("nombre,html", [
    ("corta_sin_scripts", _HEAD + "<h1>Mantenimiento</h1><p>Volvemos pronto.</p></body></html>"),
    ("solo_jsonld_con_texto", _HEAD + "<script type=application/ld+json>{\"a\":1}</script>"
                              "<p>Aviso corto pero real.</p></body></html>"),
    ("ssr_largo_con_script", _HEAD + "<main><h1>Nota</h1>" + _LARGO + "</main><script src=/a.js></script></body></html>"),
    ("ssr_largo_root_lleno", _HEAD + "<div id=root><main>" + _LARGO + "</main></div><script src=/a.js></script></body></html>"),
])
def test_pagina_legitima_sigue_por_http(monkeypatch, tmp_path, nombre, html):
    _patch_fetch(monkeypatch, FakeResp(html))
    monkeypatch.setattr(RD, "_read_browser", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no al navegador")))
    res = read(FakeTalosR(tmp_path), "https://e.com/p")
    assert res.ok and res.meta["path"] == "http", nombre


def test_empty_siempre_calculado(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HEAD + "</body></html>"))
    res = read(FakeTalosR(tmp_path), "https://e.com/p")
    assert res.ok and res.empty is True                   # sin require_content ok no cambia
    _patch_fetch(monkeypatch, FakeResp(_HEAD + "<main>" + _LARGO + "</main></body></html>"))
    assert read(FakeTalosR(tmp_path), "https://e.com/p").empty is False


def test_require_content_hace_ok_false_si_vacio(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HEAD + "</body></html>"))
    res = read(FakeTalosR(tmp_path), "https://e.com/p", require_content=True)
    assert not res.ok and res.empty and "sin contenido" in res.error


def test_require_content_no_afecta_lectura_con_texto(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HEAD + "<main>" + _LARGO + "</main></body></html>"))
    res = read(FakeTalosR(tmp_path), "https://e.com/p", require_content=True)
    assert res.ok and not res.empty and res.error is None


def test_require_content_tambien_aplica_al_navegador(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HEAD + "<div id=root></div><script src=/a.js></script></body></html>"))
    monkeypatch.setattr(RD, "_read_browser", lambda *a, **k: ReadResult(
        url="u", final_url="u", ok=True, markdown="", empty=True, meta={"path": "browser"}))
    res = read(FakeTalosR(tmp_path), "https://e.com/p", require_content=True)
    assert not res.ok and res.meta["path"] == "browser"


def test_pdf_vacio_marca_empty(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(content=b"%PDF-1.4 escaneado sin texto", ctype="application/pdf"))
    assert read(FakeTalosR(tmp_path), "https://e.com/d.pdf").empty is True
