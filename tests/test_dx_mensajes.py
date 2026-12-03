"""Mensajes de error con la pista de qué hacer (t22, DX): el texto dice cómo arreglarlo, sin cambiar qué falla."""
from __future__ import annotations

import pytest

from talos import Talos
from talos import reader
from talos.account import SessionHost
from talos.readable import MarkdownDoc
from talos.sessioncheck import login_matcher


@pytest.mark.parametrize("url,ok", [
    ("https://example.com", True), ("http://127.0.0.1:8000/x", True), ("data:text/html,<h1>a</h1>", True),
    ("file:///tmp/a.html", True), ("about:blank", True),
    ("example.com", False), ("example.com:8080/x", False), ("", False), (None, False), ("  ", False),
])
def test_tiene_esquema(url, ok):
    assert reader._tiene_esquema(url) is ok


def test_read_sin_esquema_dice_como_escribirla_y_no_toca_el_navegador():
    r = reader.read(None, "example.com")          # talos=None: si intentara leer, reventaría con AttributeError
    assert r.ok is False and "https://example.com" in r.error
    assert reader.read(None, "").error.startswith("URL vacía")


def test_fuente_no_registrada_lista_las_registradas():
    from talos.sources.base import Source

    class Una(Source):
        name = "una"
        start_url = "https://example.com"

        def navigate(self, page, query): ...
        def extract(self, page): ...

    res = Talos(sources=[Una()])._run_impl("otra", "q", False, None)
    assert not res.ok and "otra" in res.error and "una" in res.error and "sources=" in res.error
    vacio = Talos()._run_impl("otra", "q", False, None)
    assert "ninguna" in vacio.error


def test_lectura_vacia_sin_conversores_trae_pista(monkeypatch, caplog):
    doc = MarkdownDoc(markdown="")
    monkeypatch.setattr(reader, "_sin_motores", lambda: True)
    with caplog.at_level("WARNING", logger="talos.reader"):
        r = reader._assemble("https://x/", "https://x/", "<html></html>", doc, {"markdown"}, False, None, "browser")
    assert r.empty and "talosbrowser[read,fast]" in r.meta["hint"]
    assert any("lectura vacía" in m for m in caplog.messages)


def test_lectura_vacia_con_conversores_no_trae_pista(monkeypatch):
    monkeypatch.setattr(reader, "_sin_motores", lambda: False)
    r = reader._assemble("https://x/", "https://x/", "<html></html>", MarkdownDoc(markdown=""), {"markdown"},
                         False, None, "browser")
    assert r.empty and "hint" not in r.meta


def test_lectura_con_contenido_no_trae_pista(monkeypatch):
    monkeypatch.setattr(reader, "_sin_motores", lambda: True)
    r = reader._assemble("https://x/", "https://x/", "<p>hola mundo uno dos</p>",
                         MarkdownDoc(markdown="hola mundo uno dos"), {"markdown"}, False, None, "http")
    assert not r.empty and "hint" not in r.meta


def test_cuenta_sin_nombre_y_login_when_vacio_dicen_que_pasar():
    with pytest.raises(ValueError, match="name="):
        SessionHost("", storage_dir=".", check_url="https://x/", login_when="url:/login")
    with pytest.raises(ValueError, match="url:/login"):
        login_matcher([])


def test_lectura_vacia_sin_conversores_falla_con_pip_install(monkeypatch):
    monkeypatch.setattr(reader, "_sin_motores", lambda: True)
    r = reader._assemble("https://x/", "https://x/", "<html></html>", MarkdownDoc(markdown=""), {"markdown"},
                         False, None, "http")
    assert r.empty and not r.ok
    assert 'pip install "talosbrowser[read,fast]"' in r.error


def test_sin_modulos_reales_sin_conversores(monkeypatch):
    """Simula que trafilatura, markdownify y selectolax no se pueden importar."""
    import sys
    for m in ("trafilatura", "markdownify", "selectolax", "selectolax.lexbor", "selectolax.parser"):
        monkeypatch.setitem(sys.modules, m, None)
    assert reader._sin_motores()
    r = reader._assemble("https://x/", "https://x/", "<p>hola mundo uno dos</p>",
                         MarkdownDoc(markdown=""), {"markdown"}, False, None, "http")
    assert not r.ok and "talosbrowser[read,fast]" in r.error
