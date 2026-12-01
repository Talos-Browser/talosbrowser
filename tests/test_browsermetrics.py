"""Higiene del perfil: ``Config.clean_browser_metrics`` borra los ``BrowserMetrics/*.pma`` que deja Chrome con ventana."""
import contextlib
import http.server
import threading

import pytest

from talos.browser import TalosBrowser, _limpiar_browsermetrics
from talos.config import Config, Headless


def test_default_encendido():
    # Por defecto desde 2026-10-21: son métricas internas de Chrome, no datos de la sesión.
    assert Config().clean_browser_metrics is True


@pytest.mark.parametrize("kw, quedan", [(dict(), 0), (dict(clean_browser_metrics=False), 2)])
def test_cableado_al_cerrar_el_contexto(tmp_path, kw, quedan):
    from _fake_pw import FakeContext, browser_with
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", **kw), FakeContext)
    bm = br.profile_dir("a") / "BrowserMetrics"
    bm.mkdir(parents=True)
    for n in ("BrowserMetrics-1.pma", "BrowserMetrics-2.pma"):
        (bm / n).write_bytes(b"x" * 10)
    with br.context("a"):
        pass
    assert len(list(bm.glob("*.pma"))) == quedan


def test_limpiar_borra_solo_pma(tmp_path):
    bm = tmp_path / "BrowserMetrics"
    bm.mkdir()
    (bm / "BrowserMetrics-1A2B-3.pma").write_bytes(b"x" * 10)
    (bm / "BrowserMetrics-spare.pma").write_bytes(b"y")
    (bm / "otro.txt").write_text("queda")
    assert _limpiar_browsermetrics(tmp_path) == 2
    assert [f.name for f in bm.iterdir()] == ["otro.txt"]


def test_limpiar_sin_carpeta(tmp_path):
    assert _limpiar_browsermetrics(tmp_path) == 0


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@contextlib.contextmanager
def _servidor():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body>ok</body></html>")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
@pytest.mark.parametrize("limpiar", [False, True])
def test_real_invisible_deja_o_no_el_pma(tmp_path, limpiar):
    """Medido: con la bandera apagada queda 1 .pma por lanzamiento INVISIBLE; encendida, ninguno."""
    cfg = Config(headless=Headless.INVISIBLE, storage_dir=tmp_path, clean_browser_metrics=limpiar)
    with _servidor() as url:
        for _ in range(2):
            with TalosBrowser(cfg) as br, br.context("bm") as ctx:
                pg = ctx.pages[0] if ctx.pages else ctx.new_page()
                pg.goto(url)
    restos = list((tmp_path / "bm" / "BrowserMetrics").glob("*.pma"))
    assert len(restos) == (0 if limpiar else 2)
