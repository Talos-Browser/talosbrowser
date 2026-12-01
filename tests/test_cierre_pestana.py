"""Soltar un préstamo (``Lease``) no se cuelga si su pestaña quedó en ``chrome-error://``.

Medido (Chromium de Playwright 1.61, ``cdp_url`` + proxy local que falla, py3.10 y py3.12): tras una navegación fallida,
Chromium ignora el ``Target.closeTarget`` de ese instante y ``page.close()`` espera sin plazo. Ver ``talos/_cierre.py``.
"""
import contextlib
import http.server
import json
import threading
import time
import urllib.request

import pytest

from test_cuentas_contexto_ajeno_adopt_session import _chromium_ok, _dos_cuentas
from test_cuentas_marca_contexto import _chrome_con_proxy
from talos._cierre import cerrar_pestana

_URL_FALLIDA = "http://talos-cuenta.invalid/"


class _PaginaDeError:
    """Doble: una pestaña en ``chrome-error://`` que ignora los primeros ``ignora`` cierres, como Chromium."""

    def __init__(self, ignora=0, nunca=False, url="chrome-error://chromewebdata/"):
        self.url, self.ignora, self.nunca = url, ignora, nunca
        self.cierres, self.cerrada, self.args = 0, False, []

    def close(self, run_before_unload=False):
        self.cierres += 1
        self.args.append(run_before_unload)
        if self.run_normal_espera(run_before_unload):
            raise AssertionError("page.close() sin run_before_unload se esperaría sin plazo en una pestaña de error")
        if not self.nunca and self.cierres > self.ignora:
            self.cerrada = True

    @staticmethod
    def run_normal_espera(run_before_unload):
        return not run_before_unload

    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000)
        if self.cerrada:
            raise RuntimeError("TargetClosedError")

    def is_closed(self):
        return self.cerrada


def test_pestana_de_error_se_reintenta_hasta_cerrar():
    p = _PaginaDeError(ignora=2)
    cerrar_pestana(p, plazo_s=10)
    assert p.cerrada and p.cierres == 3 and set(p.args) == {True}


def test_pestana_de_error_que_no_cierra_no_se_espera_mas_que_el_plazo():
    p = _PaginaDeError(nunca=True)
    t0 = time.monotonic()
    cerrar_pestana(p, plazo_s=0.6)
    assert not p.cerrada and 0.5 <= time.monotonic() - t0 < 5 and p.cierres >= 2


def test_pestana_normal_se_cierra_como_siempre():
    visto = []

    class Normal:
        url = "http://127.0.0.1:1/"

        def close(self, *a, **kw):
            visto.append((a, kw))

    cerrar_pestana(Normal())
    assert visto == [((), {})]
    cerrar_pestana(object())                      # sin .close: best-effort, no lanza


def test_navegador_muerto_no_lanza():
    class Muerta:
        url = "chrome-error://chromewebdata/"

        def close(self, run_before_unload=False):
            raise RuntimeError("Target closed")

    t0 = time.monotonic()
    cerrar_pestana(Muerta(), plazo_s=30)
    assert time.monotonic() - t0 < 5


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_chromium_cdp_lease_en_chrome_error_se_suelta_y_cierra_la_pestana(tmp_path):
    """El caso real: tras ``goto`` fallido por el proxy, salir de ``lease`` vuelve (sin el arreglo se cuelga) y la
    pestaña desaparece del navegador. El trabajo corre en un hilo con ``join(timeout)`` para que un cuelgue sea un
    fallo y no una suite parada."""
    from talos.browser import TalosBrowser
    from talos.config import Config

    class Sitio(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            cuerpo = (b"<html><body>ok<img src='https://talos-cuenta.invalid/i.png'><script>"
                      b"fetch('https://talos-cuenta.invalid/x',{mode:'no-cors'}).catch(()=>{});"
                      b"fetch('http://talos-cuenta.invalid/y',{mode:'no-cors'}).catch(()=>{});</script></body></html>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_CONNECT(self):  # noqa: N802
            self.send_response(502)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            try:
                if "127.0.0.1" not in self.path:
                    raise OSError("host que no resuelve")
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(self.path, timeout=5) as r:
                    cuerpo = r.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)
            except Exception:  # noqa: BLE001
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *a):
            pass

    sitio = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sitio)
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    for s in (sitio, proxy):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{sitio.server_address[1]}"
    res: dict = {}
    try:
        with _dos_cuentas(tmp_path) as (ha, _hb), \
                _chrome_con_proxy(f"http://127.0.0.1:{proxy.server_address[1]}") as cdp:
            cfg = Config(cdp_url=cdp, cdp_default_context=True, storage_dir=str(tmp_path / "perfiles"))

            def trabajo():
                try:
                    with TalosBrowser(cfg) as b, b.context("x") as ctx:
                        with ha.lease(ctx, timeout_s=60) as ls:
                            ls.page.goto(base + "/", wait_until="load")
                            ls.page.wait_for_timeout(1000)
                            for dest in ("https://talos-cuenta.invalid/", _URL_FALLIDA):
                                with contextlib.suppress(Exception):
                                    ls.page.goto(dest, timeout=5000)
                            res["url"] = ls.page.url
                        res["soltado"] = True
                except Exception as exc:  # noqa: BLE001
                    res["error"] = repr(exc)

            t = threading.Thread(target=trabajo, daemon=True)
            t.start()
            t.join(90)
            if t.is_alive():
                pytest.fail(f"el préstamo no se soltó en 90 s: la pestaña en chrome-error:// colgó el cierre ({res})")
            assert res.get("url", "").startswith("chrome-error:"), res
            assert res.get("soltado") is True, res
            puerto = cdp.rsplit(":", 1)[1]
            fin = time.monotonic() + 10
            while True:
                with urllib.request.urlopen(f"http://127.0.0.1:{puerto}/json/list", timeout=3) as r:
                    urls = [x["url"] for x in json.load(r) if x["type"] == "page"]
                if not any("talos-cuenta" in u for u in urls) or time.monotonic() > fin:
                    break
                time.sleep(0.3)
            assert not any("talos-cuenta" in u for u in urls), urls
    finally:
        sitio.shutdown()
        proxy.shutdown()
        sitio.server_close()
        proxy.server_close()
