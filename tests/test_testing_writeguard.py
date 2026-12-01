"""La ruta de PÁGINA del ``WriteGuard`` deja seguir las lecturas con ``fallback()``.

Con ``continue_()`` la petición iba directo a la red y las rutas del contexto no la veían: la guarda SSRF de ruta
(``RouteGuard``, la que ``TalosBrowser`` pone con ``block_private_networks``; es la única cuando ``Config.proxy`` tiene
un esquema que el ``GuardProxy`` no encadena), la caché de subrecursos y ``block_resources``. Medido con Chromium:
con el ``WriteGuard`` instalado, la página navegaba a un destino interno y leía su contenido."""
from __future__ import annotations

import contextlib
import http.server
import threading

import pytest

from talos.netguard import NetGuard, RouteGuard
from talos.testing import WriteGuard


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@contextlib.contextmanager
def _servidor():
    golpes = []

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
            golpes.append(("GET", self.path))
            if self.path == "/logo.png":
                self._ok(b"png")
                return
            self._ok(b'<p id="dato">SECRETO-INTERNO</p><img src="/logo.png">'
                     b'<form id="f" method="post" action="/enviar"><button id="b">ir</button></form>')

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            golpes.append(("POST", self.path))
            self._ok(b"<p id='radicado'>RAD-REAL</p>")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", golpes
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)


@contextlib.contextmanager
def _contexto(guard: NetGuard):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        nav = pw.chromium.launch(headless=True)
        try:
            ctx = nav.new_context()
            ctx.route("**/*", RouteGuard(guard))        # como browser._instalar_guarda
            yield ctx
        finally:
            nav.close()


def test_con_el_writeguard_la_guarda_ssrf_de_ruta_sigue_aplicando():
    with _servidor() as (base, golpes), _contexto(NetGuard()) as ctx:     # 127.0.0.1: red interna
        pg = ctx.new_page()
        WriteGuard().install(pg)
        from playwright.sync_api import Error as PlaywrightError
        with pytest.raises(PlaywrightError, match="ERR_BLOCKED_BY_CLIENT"):
            pg.goto(base + "/")
        # con continue_() el servidor interno recibía el GET y la página mostraba su contenido
        assert golpes == []


def test_caso_bueno_las_lecturas_permitidas_cargan_y_la_escritura_no_sale():
    with _servidor() as (base, golpes), _contexto(NetGuard(allow_hosts=["127.0.0.1"])) as ctx:
        pg = ctx.new_page()
        g = WriteGuard()
        g.install(pg)
        pg.goto(base + "/")
        assert pg.inner_text("#dato") == "SECRETO-INTERNO"
        pg.click("#b")
        pg.wait_for_timeout(500)
    assert ("GET", "/") in golpes and not any(m == "POST" for m, _ in golpes)
    assert g.count("POST") == 1 and g.ledger[0]["resolution"] == "aborted" and g.escaped() == []


def test_modo_continue_anota_la_escritura_una_sola_vez():
    with _servidor() as (base, golpes), _contexto(NetGuard(allow_hosts=["127.0.0.1"])) as ctx:
        pg = ctx.new_page()
        g = WriteGuard(on_unmatched_write="continue")
        g.install(pg)
        pg.goto(base + "/")
        with pg.expect_navigation():
            pg.click("#b")
        assert pg.inner_text("#radicado") == "RAD-REAL"
    assert ("POST", "/enviar") in golpes
    assert g.count("POST") == 1 and len(g.escaped()) == 1


def test_block_resources_de_contexto_ve_las_lecturas_y_cuenta_una_vez(tmp_path):
    # Con continue_() la imagen esquivaba el bloqueador de contexto. Con la ruta extra que pone el runner cuando hay
    # page_hook (runner.py, después del hook) cada imagen se aborta y se cuenta una sola vez.
    from talos.browser import TalosBrowser
    from talos.config import Config, Headless
    with _servidor() as (base, golpes):
        cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0,
                     block_resources=("image",), block_private_networks=False)
        with TalosBrowser(cfg) as nav, nav.context("wg") as ctx:
            pg = ctx.new_page()
            WriteGuard().install(pg)
            pg.goto(base + "/", wait_until="load")
            solo_contexto = nav.blocked_resources(ctx)
            pg.route("**/*", ctx.talos_resource_blocker)
            pg.goto(base + "/?2", wait_until="load")
            con_pagina = nav.blocked_resources(ctx)
    assert ("GET", "/logo.png") not in golpes and len(golpes) == 2
    assert solo_contexto == {"image": 1} and con_pagina == {"image": 2}
