"""``page_download`` aplica ``max_bytes`` mientras el navegador baja, no al terminar.

Antes, ``save_as`` esperaba la descarga entera (Playwright no avisa del avance) y recién entonces se miraba el tamaño:
una descarga enorme por el navegador llenaba el disco (la carpeta de descargas de Chromium y luego la copia temporal)
antes de dar ``too_large``. Chromium escribe la descarga en curso en ``<ruta del artefacto>.crdownload``; Talos lo mira
y llama ``Download.cancel()`` al pasar el tope (medido: el servidor ve el corte y el parcial se borra)."""
from __future__ import annotations

import hashlib
import http.server
import threading
import time

import pytest

from talos.download import page_download

TROZO = 64 * 1024
GRANDE_TROZOS = 640                       # 40 MiB
CHICO = b"%PDF-1.4\n" + b"x" * (200 * 1024) + b"\n%%EOF\n"


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="module")
def navegador():
    if not _chromium_ok():
        pytest.skip("Chromium de Playwright no disponible")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            yield b
        finally:
            b.close()


@pytest.fixture
def servidor():
    visto = {"enviado": 0, "cortado": False, "fin": threading.Event()}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            if self.path == "/":
                b = b'<a id="grande" href="/grande.bin">g</a><a id="chico" href="/chico.pdf">c</a>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
                return
            if self.path == "/chico.pdf":
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="chico.pdf"')
                self.send_header("Content-Length", str(len(CHICO)))
                self.end_headers()
                self.wfile.write(CHICO)
                return
            # sin Content-Length (no hay precheque posible): solo el corte a mitad lo frena
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="grande.bin"')
            self.end_headers()
            try:
                for _ in range(GRANDE_TROZOS):
                    self.wfile.write(b"\0" * TROZO)
                    self.wfile.flush()
                    visto["enviado"] += TROZO
                    time.sleep(0.002)
            except OSError:
                visto["cortado"] = True
            finally:
                visto["fin"].set()

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{s.server_address[1]}", visto
    finally:
        s.shutdown()
        s.server_close()


def test_una_descarga_que_pasa_el_tope_se_corta_mientras_baja(navegador, servidor, tmp_path):
    base, visto = servidor
    ctx = navegador.new_context(accept_downloads=True)
    try:
        pg = ctx.new_page()
        pg.goto(base + "/")
        r = page_download(pg, "#grande", tmp_path / "d", max_bytes=1 << 20, timeout=20)
    finally:
        ctx.close()
    visto["fin"].wait(30)
    assert not r.ok and r.reason == "too_large" and r.path is None
    # sin el corte, el navegador bajaba los 40 MiB enteros antes de mirar el tamaño
    assert visto["cortado"], f"el servidor mandó {visto['enviado']} bytes sin corte"
    assert visto["enviado"] < GRANDE_TROZOS * TROZO // 2
    assert not list((tmp_path / "d").glob("*")) if (tmp_path / "d").exists() else True


def test_una_descarga_bajo_el_tope_sigue_igual(navegador, servidor, tmp_path):
    base, _ = servidor
    ctx = navegador.new_context(accept_downloads=True)
    try:
        pg = ctx.new_page()
        pg.goto(base + "/")
        r = page_download(pg, "#chico", tmp_path / "d", max_bytes=1 << 20, timeout=20)
    finally:
        ctx.close()
    assert r.ok and r.via == "browser" and r.filename == "chico.pdf" and r.size == len(CHICO)
    assert r.sha256 == hashlib.sha256(CHICO).hexdigest()
    assert r.path.read_bytes() == CHICO


def test_terminada_y_mayor_que_el_tope_no_se_copia(navegador, servidor, tmp_path):
    base, _ = servidor
    ctx = navegador.new_context(accept_downloads=True)
    try:
        pg = ctx.new_page()
        pg.goto(base + "/")
        r = page_download(pg, "#chico", tmp_path / "d", max_bytes=1000, timeout=20)
    finally:
        ctx.close()
    assert not r.ok and r.reason == "too_large" and r.path is None
    assert not list((tmp_path / "d").glob("*")) if (tmp_path / "d").exists() else True
