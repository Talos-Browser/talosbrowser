"""Auditoría de ``talos/sitecookies.py``: el sitio renueva la cookie de ``Config.site_cookies`` con OTRA ruta o con
``Domain=`` (cookie de dominio en vez de cookie de host).

Antes las guardas comparaban la clave exacta ``(name, domain, path)``: la renovada con ``Path=/otra`` o
``Domain=mi-sitio.com`` (que Chromium guarda como ``.mi-sitio.com``) no coincidía, así que quedaba en el perfil, en
``persist_session_cookies``, en el estado de ``shared``, en la cuenta y en ``TalosSession.save``, y al reabrir sin la
opción se seguía mandando. Montaje local: el sitio en 127.0.0.1 con puerto libre y datos sintéticos.
"""
from __future__ import annotations

import contextlib
import http.server
import threading
from pathlib import Path

import pytest

from talos.config import Config, Headless
from talos.sitecookies import is_site_cookie, keys, normalize

VALOR = "S3CR3T-paso-f4-91ab"          # sintético
NOMBRE = "talos_paso_f4"


# ---- sin navegador -------------------------------------------------------------------------------------------
def _claves(**c):
    return keys(normalize([{"name": NOMBRE, "value": VALOR, **c}]))


@pytest.mark.parametrize("registro", [
    {"name": NOMBRE, "domain": "mi-sitio.com", "path": "/otra"},          # otra ruta
    {"name": NOMBRE, "domain": ".mi-sitio.com", "path": "/"},             # Domain=mi-sitio.com (cookie de dominio)
    {"name": NOMBRE, "domain": ".MI-SITIO.com", "path": "/x/y"},
    {"name": NOMBRE, "domain": "app.mi-sitio.com", "path": "/"},          # un subdominio del sitio
])
def test_la_renovada_con_otra_ruta_o_dominio_sigue_siendo_del_sitio(registro):
    assert is_site_cookie(registro, _claves(url="https://mi-sitio.com/"))


@pytest.mark.parametrize("registro", [
    {"name": "otra", "domain": "mi-sitio.com", "path": "/"},              # otro nombre: cookie normal del sitio
    {"name": NOMBRE, "domain": "otro-sitio.com", "path": "/"},            # mismo nombre en un sitio ajeno
    {"name": NOMBRE, "domain": "mi-sitio.com.evil.net", "path": "/"},
    {"name": NOMBRE, "domain": "xmi-sitio.com", "path": "/"},
])
def test_caso_bueno_las_demas_cookies_se_guardan_como_siempre(registro):
    assert not is_site_cookie(registro, _claves(url="https://mi-sitio.com/"))
    assert not is_site_cookie(registro, frozenset())                      # opción apagada: nada es del sitio


def test_remove_quita_tambien_las_renovadas_con_otra_ruta_o_dominio():
    from talos.sitecookies import remove

    class Ctx:
        def __init__(self):
            self.jar = [{"name": NOMBRE, "domain": "mi-sitio.com", "path": "/"},
                        {"name": NOMBRE, "domain": "mi-sitio.com", "path": "/otra"},
                        {"name": NOMBRE, "domain": ".mi-sitio.com", "path": "/"},
                        {"name": "sesion", "domain": "mi-sitio.com", "path": "/"}]

        def cookies(self):
            return [dict(c) for c in self.jar]

        def add_cookies(self, cookies):                 # vencida: Chromium borra la de su misma clave
            for v in cookies:
                assert v["value"] == "" and v["expires"] == 1
                self.jar = [c for c in self.jar if (c["name"], c["domain"], c["path"]) !=
                            (v["name"], v["domain"], v["path"])]

        def clear_cookies(self, **kw):                  # en Playwright 1.50–1.60 vacía el jar: no se usa
            raise AssertionError("clear_cookies")

    ctx = Ctx()
    remove(ctx, _claves(url="https://mi-sitio.com/"))
    assert ctx.jar == [{"name": "sesion", "domain": "mi-sitio.com", "path": "/"}]


# ---- navegador (Chromium real) --------------------------------------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


sin_chromium = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@contextlib.contextmanager
def _sitio():
    """``(base, vistas)``; ``/renueva`` responde con la cookie del sitio en otras dos rutas (una persistente y otra de
    sesión) y una cookie normal del sitio, que sí debe quedar."""
    vistas: list = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            vistas.append((self.path, self.headers.get("Cookie") or ""))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if self.path.startswith("/renueva"):
                self.send_header("Set-Cookie", f"{NOMBRE}={VALOR}; Path=/otra; Max-Age=3600")
                self.send_header("Set-Cookie", f"{NOMBRE}={VALOR}; Path=/sesion")
                self.send_header("Set-Cookie", "normal=1; Path=/; Max-Age=3600")
            cuerpo = b"<html><body><p>ok</p></body></html>"
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", vistas
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _cfg(tmp_path, base=None, **kw):
    propias = [{"name": NOMBRE, "value": VALOR, "url": base + "/"}] if base else []
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                  min_delay_ms=0, max_delay_ms=0, nav_timeout_ms=10_000, site_cookies=propias, **kw)


@sin_chromium
@pytest.mark.parametrize("modelo", ["persistent", "shared"])
def test_renovada_en_otra_ruta_no_queda_en_el_perfil_ni_en_la_sesion(tmp_path, modelo):
    from talos.account import _leer_contexto
    from talos.browser import TalosBrowser
    from talos.cookiesession import TalosSession
    with _sitio() as (base, vistas):
        with TalosBrowser(_cfg(tmp_path, base, browser_model=modelo, persist_session_cookies=True)) as tb:
            with tb.context("cuenta_a") as ctx:
                pg = ctx.new_page()
                pg.goto(base + "/renueva")
                rutas = {c["path"] for c in ctx.cookies() if c["name"] == NOMBRE}
                assert {"/", "/otra", "/sesion"} <= rutas                 # el sitio la renovó en otras dos rutas
                assert NOMBRE not in {r["name"] for r in _leer_contexto(ctx)}      # la cuenta no la guarda
                assert "normal" in {r["name"] for r in _leer_contexto(ctx)}       # caso bueno: la normal sí
                ruta = TalosSession.from_context(ctx).save(tmp_path / "sesion.bin", allow_plaintext=True)
                guardadas = {r["name"] for r in TalosSession.load(ruta, allow_plaintext=True).to_records()}
                assert NOMBRE not in guardadas and "normal" in guardadas
        vistas.clear()
        with TalosBrowser(_cfg(tmp_path, None, browser_model=modelo, persist_session_cookies=True)) as tb:
            with tb.context("cuenta_a") as ctx:
                nombres = {c["name"] for c in ctx.cookies()}
                assert NOMBRE not in nombres                              # ni el perfil ni la sesión la reponen
                assert "normal" in nombres                                # caso bueno: lo demás del sitio sigue
                pg = ctx.new_page()
                pg.goto(base + "/otra")
                pg.goto(base + "/sesion")
        assert vistas and all(NOMBRE not in cookie for _r, cookie in vistas)
