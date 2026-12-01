"""El ``WriteGuard`` de :mod:`talos.testing` también cubre las ventanas emergentes.

``page.route`` no ve la petición inicial de un popup (lo dice la documentación de Playwright: para eso es
``context.route``). Un ``<form method=post target=_blank>`` mandaba el POST al servidor real y el ``ledger`` quedaba
vacío: ``escaped() == []`` afirmaba que nada había salido."""
from __future__ import annotations

import contextlib
import http.server
import threading

import pytest

from talos.testing import Stub, WriteGuard


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


_FORM = (b'<form id="f" method="post" action="/enviar" target="_blank">'
         b'<input name="dato" value="sintetico"><button id="b" type="submit">enviar</button></form>'
         b'<a id="nueva" href="/otra" target="_blank">otra</a>')


@contextlib.contextmanager
def _servidor():
    posts = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _ok(self, body: bytes):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == "/otra":
                self._ok(b'<form id="g" method="post" action="/enviar2"><button id="c">ir</button></form>')
            else:
                self._ok(_FORM)

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            posts.append((self.path, self.rfile.read(n)))
            self._ok(b"<p id='radicado'>RAD-REAL</p>")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", posts
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)


@contextlib.contextmanager
def _pagina():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        nav = pw.chromium.launch(headless=True)
        try:
            ctx = nav.new_context()
            yield ctx, ctx.new_page()
        finally:
            nav.close()


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_el_post_de_un_popup_no_sale_y_queda_en_el_ledger():
    with _servidor() as (base, posts), _pagina() as (ctx, page):
        guard = WriteGuard()
        guard.install(page)
        page.goto(base + "/", wait_until="load")
        with page.expect_popup(timeout=10_000) as info:
            page.click("#b")
        popup = info.value
        popup.wait_for_load_state("load", timeout=10_000)
        assert posts == []                                   # sin el arreglo: [('/enviar', b'dato=sintetico')]
        assert guard.count("POST") == 1
        assert guard.writes("POST")[0]["resolution"] == "aborted"
        assert guard.escaped() == []


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_el_stub_responde_tambien_en_el_popup_y_en_sus_paginas():
    with _servidor() as (base, posts), _pagina() as (ctx, page):
        guard = WriteGuard(stubs=[Stub(url="**/enviar*", body="<p id='radicado'>RAD-FALSO</p>")])
        guard.install(page)
        page.goto(base + "/", wait_until="load")
        with page.expect_popup(timeout=10_000) as info:
            page.click("#b")
        popup = info.value
        popup.wait_for_selector("#radicado", timeout=10_000)
        assert popup.inner_text("#radicado") == "RAD-FALSO"
        with page.expect_popup(timeout=10_000) as info2:     # otra pestaña: un POST hecho desde ELLA
            page.click("#nueva")
        otra = info2.value
        otra.wait_for_selector("#c", timeout=10_000)
        otra.click("#c")
        otra.wait_for_selector("#radicado", timeout=10_000)
        assert posts == []
        assert [e["url"].rsplit("/", 1)[-1] for e in guard.writes("POST")] == ["enviar", "enviar2"]
        assert all(e["resolution"] == "fulfilled" for e in guard.ledger)


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_dos_installs_en_el_mismo_contexto_registran_una_vez():
    with _servidor() as (base, posts), _pagina() as (ctx, page):
        guard = WriteGuard()
        guard.install(page)
        guard.install(ctx.new_page())                        # el runner puede llamar page_hook por página
        page.goto(base + "/", wait_until="load")
        with page.expect_popup(timeout=10_000) as info:
            page.click("#b")
        info.value.wait_for_load_state("load", timeout=10_000)
        assert posts == []
        assert guard.count("POST") == 1


class _RutaDoble:
    def __init__(self, method, url="http://x/"):
        self.request = type("R", (), {"method": method, "url": url, "post_data": None})()
        self.hechos = []

    def continue_(self):
        self.hechos.append("continue")

    def fallback(self):
        self.hechos.append("fallback")

    def abort(self, *a):
        self.hechos.append("abort")


def test_en_el_contexto_las_lecturas_siguen_con_fallback():
    """Una lectura de un popup sigue con ``fallback()``: las rutas del contexto (guarda SSRF, ``block_resources``)
    siguen aplicando; en la página también (``continue_()`` se las escondía, ver
    ``tests/test_testing_writeguard.py``)."""
    guard = WriteGuard()
    r = _RutaDoble("GET")
    guard._handle_contexto(r)
    assert r.hechos == ["fallback"]
    r = _RutaDoble("GET")
    guard._handle(r)
    assert r.hechos == ["fallback"]
    r = _RutaDoble("POST")
    guard._handle_contexto(r)
    assert r.hechos == ["abort"] and guard.count("POST") == 1


def test_install_en_un_doble_sin_contexto_no_rompe():
    rutas = []
    pagina = type("P", (), {"route": lambda self, patron, h: rutas.append(patron)})()
    WriteGuard().install(pagina)
    assert rutas == ["**/*"]
