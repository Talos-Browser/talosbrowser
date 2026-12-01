"""``page_download`` con patchright no hace pasar el cuerpo de la descarga por el navegador.

Con un ``add_init_script`` en el contexto (Talos los usa) patchright pide por DevTools el cuerpo entero de cada
respuesta ``Document`` antes de mirar si es HTML: ~75 MB de archivo llenan la tubería (100 MB en base64) y Chromium
muere. Talos aborta esa navegación en la etapa de petición y baja el archivo por HTTP con las cookies del contexto.
Los bytes se generan al vuelo en un servidor local (sin fixtures grandes en disco)."""
from __future__ import annotations

import hashlib
import http.server
import threading
from urllib.parse import parse_qs, urlparse

import pytest

from talos import Config, Headless
from talos.download import page_download

patchright = pytest.importorskip("patchright.sync_api")
TROZO = 1024 * 1024


def _generar(total: int):
    resto = total
    primero = True
    while resto > 0:
        n = min(TROZO, resto)
        yield (b"%PDF-1.4\n" + b"x" * (n - 9)) if primero else b"x" * n
        primero = False
        resto -= n


@pytest.fixture
def servidor():
    visto = {"cookies": [], "archivos": 0, "referer": [], "ua": [], "paginas": 0}

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path in ("/archivo", "/protegido"):
                visto["archivos"] += 1
                visto["cookies"].append(self.headers.get("Cookie") or "")
                visto["referer"].append(self.headers.get("Referer") or "")
                visto["ua"].append(self.headers.get("User-Agent") or "")
                if u.path == "/protegido" and "sesion=abc123" not in (self.headers.get("Cookie") or ""):
                    b = b"<html><body>sin sesion</body></html>"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                total = int(float(q.get("mb", ["1"])[0]) * TROZO)
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="grande.pdf"')
                self.send_header("Content-Length", str(total))
                self.end_headers()
                try:
                    for t in _generar(total):
                        self.wfile.write(t)
                except OSError:
                    pass
                return
            if u.path == "/intermedia":          # «su descarga empezará…»: la página lleva al archivo
                visto["paginas"] += 1
                b = (f"<html><body>espere<script>setTimeout(function(){{location.href='/archivo?{u.query}'}},"
                     f"200)</script></body></html>").encode()
            elif u.path == "/solo-html":
                visto["paginas"] += 1
                b = b"<html><body>no hay archivo</body></html>"
            else:
                destino = {"/pagina-sesion": "/protegido", "/pagina-intermedia": "/intermedia",
                           "/pagina-solo-html": "/solo-html"}.get(u.path, "/archivo")
                b = (f"<html><body><a id='of' href='#' onclick=\"window.location.href='{destino}?"
                     f"{u.query or 'mb=1'}';return false\">d</a></body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

    class S(http.server.ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            pass

    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{s.server_address[1]}", visto
    finally:
        s.shutdown()
        s.server_close()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    import talos._driver as d
    monkeypatch.setenv("TALOS_DRIVER", "patchright")
    d.elegido.cache_clear()
    from talos.browser import TalosBrowser
    cfg = Config(headless=Headless("new"), storage_dir=tmp_path / "perfiles", locale="es-CO",
                 timezone="America/Bogota", min_delay_ms=0, max_delay_ms=0)
    try:
        with TalosBrowser(cfg) as b:
            with b.context(identity="grande") as c:
                yield c
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"navegador no disponible: {type(exc).__name__}")
    finally:
        d.elegido.cache_clear()


def test_100_mb_bajan_y_el_navegador_sigue_vivo(ctx, servidor, tmp_path):
    base, visto = servidor
    pg = ctx.new_page()
    pg.goto(f"{base}/pagina?mb=100", wait_until="domcontentloaded")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=300 * TROZO, timeout=120)
    assert r.ok, (r.reason, r.detail)
    assert r.via == "browser-http" and r.size == 100 * TROZO and r.filename == "grande.pdf"
    h = hashlib.sha256()
    for t in _generar(100 * TROZO):
        h.update(t)
    assert r.sha256 == h.hexdigest()
    assert ctx.cookies() is not None            # el navegador sigue vivo
    assert pg.evaluate("1+1") == 2
    assert pg.url == f"{base}/pagina?mb=100"    # la página queda donde estaba (no pasa a una de error)
    assert visto["archivos"] == 1               # el navegador no pidió el archivo además


def test_pdf_chico_baja_igual(ctx, servidor, tmp_path):
    base, _ = servidor
    pg = ctx.new_page()
    pg.goto(f"{base}/pagina?mb=0.2", wait_until="domcontentloaded")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=10 * TROZO, timeout=60)
    assert r.ok and r.size == int(0.2 * TROZO) and r.path.read_bytes().startswith(b"%PDF-")


def test_baja_con_las_cookies_de_sesion_del_contexto(ctx, servidor, tmp_path):
    base, visto = servidor
    pg = ctx.new_page()
    ctx.add_cookies([{"name": "sesion", "value": "abc123", "url": base}])
    pg.goto(f"{base}/pagina-sesion?mb=1", wait_until="domcontentloaded")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=10 * TROZO, timeout=60)
    assert r.ok and r.via == "browser-http" and r.size == TROZO
    assert any("sesion=abc123" in c for c in visto["cookies"])


def test_sin_cookie_la_abstencion_sale_clara_y_no_queda_archivo(ctx, servidor, tmp_path):
    base, _ = servidor
    pg = ctx.new_page()
    pg.goto(f"{base}/pagina-sesion?mb=1", wait_until="domcontentloaded")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=10 * TROZO, timeout=60)
    assert not r.ok and r.reason in ("status", "throttled", "html") and r.via == "browser-http"
    assert not list((tmp_path / "d").glob("*")) if (tmp_path / "d").exists() else True
    assert ctx.cookies() is not None


def test_el_tope_se_respeta_por_http(ctx, servidor, tmp_path):
    base, _ = servidor
    pg = ctx.new_page()
    pg.goto(f"{base}/pagina?mb=5", wait_until="domcontentloaded")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=2 * TROZO, timeout=60)
    assert not r.ok and r.reason == "too_large"
    assert not list((tmp_path / "d").glob("*")) if (tmp_path / "d").exists() else True


def test_con_referer_y_user_agent_del_navegador(ctx, servidor, tmp_path):
    base, visto = servidor
    pg = ctx.new_page()
    pg.goto(f"{base}/pagina?mb=1", wait_until="domcontentloaded")
    ua = pg.evaluate("navigator.userAgent")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=10 * TROZO, timeout=60)
    assert r.ok and r.via == "browser-http"
    assert visto["referer"][-1] == f"{base}/pagina?mb=1"
    assert visto["ua"][-1] == ua


def test_pagina_intermedia_lleva_al_archivo_grande(ctx, servidor, tmp_path):
    base, visto = servidor
    pg = ctx.new_page()
    pg.goto(f"{base}/pagina-intermedia?mb=80", wait_until="domcontentloaded")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=300 * TROZO, timeout=120)
    assert r.ok, (r.reason, r.detail)
    assert r.via == "browser-http" and r.size == 80 * TROZO and r.filename == "grande.pdf"
    assert pg.url.startswith(f"{base}/intermedia")  # la página quedó donde la deja la acción
    assert visto["archivos"] == 1                    # el archivo se pidió una sola vez, por HTTP
    assert pg.evaluate("1+1") == 2                   # el navegador sigue vivo


def test_pagina_sin_archivo_devuelve_html(ctx, servidor, tmp_path):
    base, visto = servidor
    pg = ctx.new_page()
    pg.goto(f"{base}/pagina-solo-html", wait_until="domcontentloaded")
    r = page_download(pg, "#of", tmp_path / "d", max_bytes=10 * TROZO, timeout=6)
    assert not r.ok and r.reason == "html" and r.via == "browser-http"
    assert pg.url.startswith(f"{base}/solo-html")    # la navegación sí ocurrió en el navegador
    assert visto["archivos"] == 0
    assert not list((tmp_path / "d").glob("*")) if (tmp_path / "d").exists() else True


def test_un_marco_de_otro_sitio_no_se_toma_por_la_descarga():
    # En vivo no se puede: Chrome bloquea un iframe a localhost desde 127.0.0.1 (Local Network Access). Con dobles.
    from types import SimpleNamespace as NS
    from talos.download import _marco_de_la_descarga
    principal = NS(parent_frame=None)
    pagina = NS(main_frame=principal, url="https://www.secop.gov.co/proceso/1")
    hijo = NS(parent_frame=principal)
    assert _marco_de_la_descarga(pagina, NS(frame=principal, url="https://otro.com/archivo.pdf"))
    assert _marco_de_la_descarga(pagina, NS(frame=hijo, url="https://community.secop.gov.co/descarga?id=1"))
    assert not _marco_de_la_descarga(pagina, NS(frame=hijo, url="https://www.google.com/recaptcha/api2/anchor"))
    assert not _marco_de_la_descarga(pagina, NS(frame=hijo, url="https://anuncios.ejemplo.com/x"))


def test_sitio_aproximado():
    from talos.download import _sitio
    assert _sitio("community.secop.gov.co") == _sitio("www.secop.gov.co") == "secop.gov.co"
    assert _sitio("a.ejemplo.com") == "ejemplo.com"
    assert _sitio("127.0.0.1") != _sitio("localhost")

