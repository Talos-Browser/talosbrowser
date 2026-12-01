"""``talos record`` no escribe una contraseña tecleada en la receta (iría en claro al JSON)."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos.config import Config, Headless
from talos.record import assemble_recipe, record

CLAVE_SINTETICA = "clave-sintetica-Zx9!"

PAGINA = (b"<html><body><form><input id='usuario' name='usuario' type='text'>"
          b"<input id='clave' name='clave' type='password'></form></body></html>")


def test_assemble_contrasena_va_como_parametro():
    r = assemble_recipe("x", "https://e.test", [
        {"kind": "fill", "selector": "#u", "label": "Usuario", "value": "ana"},
        {"kind": "fill", "selector": "#c", "label": "Clave", "value": CLAVE_SINTETICA, "secret": True},
    ])
    fills = [s for s in r.steps if s.action == "fill"]
    assert fills[0].value == "ana"
    assert fills[1].value == "{clave}" and r.params == ["clave"]
    assert CLAVE_SINTETICA not in r.to_json()


def test_assemble_dos_contrasenas_no_chocan_de_nombre():
    r = assemble_recipe("x", "https://e.test", [
        {"kind": "fill", "selector": "#a", "label": "Clave", "value": "", "secret": True},
        {"kind": "fill", "selector": "#b", "label": "Clave", "value": "", "secret": True},
    ])
    assert r.params == ["clave", "clave_2"]
    assert [s.value for s in r.steps if s.action == "fill"] == ["{clave}", "{clave_2}"]


def test_assemble_sin_etiqueta_usa_password():
    r = assemble_recipe("x", "https://e.test", [{"kind": "fill", "selector": "#c", "label": "", "secret": True}])
    assert r.params == ["password"]


@pytest.fixture(scope="module")
def base():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(PAGINA)))
            self.end_headers()
            self.wfile.write(PAGINA)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def test_record_en_navegador_no_guarda_la_contrasena(base, tmp_path):
    def listo(page):
        for sel, txt in (("#usuario", "ana"), ("#clave", CLAVE_SINTETICA)):
            page.click(sel)
            page.keyboard.type(txt)
            page.keyboard.press("Tab")
        page.wait_for_timeout(600)

    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    r = record(base, "login", config=cfg, on_ready=listo)
    fills = [s.value for s in r.steps if s.action == "fill"]
    assert fills == ["ana", "{clave}"], fills
    assert r.params == ["clave"]
    assert CLAVE_SINTETICA not in r.to_json()
