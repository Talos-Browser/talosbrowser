"""``Talos.run`` por una fuente (ruta ``Source``) no da por buena una página de error del servidor.

Antes: un portal sin captcha que respondía 503 con su página de mantenimiento salía ``ok=True`` y ``data`` era el
texto de esa página. Ahora, con ``Config.fail_on_http_error`` (encendido), el documento final 5xx o 401/403/407/429
da ``ok=False``, ``data=None`` y ``meta['http_status']``; con ``False``, como antes. Chromium real."""
from __future__ import annotations

import http.server
import threading

import pytest

from talos import Config, Talos
from talos.sources.base import Source


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@pytest.fixture(scope="module")
def srv():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            st = 503 if self.path.startswith("/caido") else (404 if self.path.startswith("/nohay") else 200)
            cuerpo = f"<html><body><h1>pagina {st}</h1></body></html>".encode()
            self.send_response(st)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()
    s.server_close()


def _fuente(url):
    class F(Source):
        name = "portal"
        start_url = url
        requires_captcha = False

        def navigate(self, page, query):
            page.goto(url)

        def submit(self, page):
            pass

        def extract(self, page):
            return {"titulo": page.inner_text("h1")}

    return F()


def _correr(tmp_path, url, **kw):
    cfg = Config(evidence_dir=tmp_path / "ev", storage_dir=tmp_path / "perfil", **kw)
    return Talos(sources=[_fuente(url)], config=cfg).run("portal", "x")


def test_pagina_503_no_es_exito_ni_dato(srv, tmp_path):
    r = _correr(tmp_path, srv + "/caido")
    assert r.ok is False and r.data is None
    assert r.meta.get("http_status") == 503 and "503" in (r.error or "")


def test_fail_on_http_error_false_vuelve_a_lo_de_antes(srv, tmp_path):
    r = _correr(tmp_path, srv + "/caido", fail_on_http_error=False)
    assert r.ok is True and r.data == {"titulo": "pagina 503"}


def test_pagina_200_y_404_siguen_igual(srv, tmp_path):
    r = _correr(tmp_path, srv + "/bien")
    assert r.ok is True and r.data == {"titulo": "pagina 200"} and "http_status" not in r.meta
    r = _correr(tmp_path, srv + "/nohay")                # un 404 puede ser el «no existe» del portal: no cuenta
    assert r.ok is True and r.data == {"titulo": "pagina 404"}
