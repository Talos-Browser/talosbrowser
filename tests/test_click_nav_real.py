"""Un CLICK con ``nav=True`` espera a que su navegación termine antes del paso siguiente (Chromium REAL, servidor local).

``loc.click()`` de Playwright solo espera las navegaciones que el navegador PIDE mientras dura la acción, y solo hasta
que se confirman (commit), no hasta que el documento nuevo carga. Dos casos en que la extracción leía la página
equivocada: un botón que envía el formulario con JS diferido (la navegación se pide después de que el clic vuelve;
también le pasaba a un ``submit`` normal con la máquina cargada) y una página de destino que llega en dos partes (el
documento ya está confirmado, el dato todavía no). Con ``nav=False`` todo queda como antes."""
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from talos import Talos
from talos.config import Config, Headless
from talos.recipe import Field, Recipe, Step


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return bool(p.chromium.executable_path)
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")

# ?envio=<ms>: el botón no es submit, envía el formulario con setTimeout. ?partido=<ms>: /fin llega en dos partes.
# ?lento=<ms>: el POST tarda en responder.
_LOGIN = """<!doctype html><html><body><form method="post" action="/login?partido=%(partido)s&lento=%(lento)s">
<input id="u" name="u"><button id="entrar" %(boton)s>Entrar</button></form></body></html>"""
_SPA = """<!doctype html><html><body><div id="app"><button id="entrar" type="button"
onclick="document.getElementById('app').innerHTML='<h1 id=estado>VIGENTE</h1>'">Entrar</button></div></body></html>"""


@contextmanager
def _servidor():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _html(self, code, partes, pausa_s=0.0, extra=()):
            cuerpo = b"".join(partes)
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(cuerpo)))
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            for n, parte in enumerate(partes):
                if n:
                    time.sleep(pausa_s)
                self.wfile.write(parte)
                self.wfile.flush()

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/login":
                ms = q.get("envio")
                boton = (f'type="button" onclick="setTimeout(function(){{document.forms[0].submit()}},{ms})"'
                         if ms else 'type="submit"')
                self._html(200, [(_LOGIN % {"partido": q.get("partido", "0"), "lento": q.get("lento", "0"),
                                            "boton": boton}).encode()])
            elif u.path == "/fin":
                ms = int(q.get("partido", "0"))
                self._html(200, [b"<!doctype html><html><body><p>cargando",
                                 b'</p><h1 id="estado">VIGENTE</h1></body></html>'], pausa_s=ms / 1000)
            elif u.path == "/spa":
                self._html(200, [_SPA.encode()])
            else:
                self._html(404, [b"no"])

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            time.sleep(int(q.get("lento", "0")) / 1000)
            self._html(302, [b""], extra=(("Location", f"/fin?partido={q.get('partido', '0')}"),))

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)


def _correr(tmp_path, url: str, *, nav: bool, expect=None, **cfg_kw):
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=15000, **cfg_kw)
    t = Talos(config=cfg)
    t.capture_evidence = False
    r = Recipe(name="clic_nav", start_url=url, identity="clic_nav",
               steps=[Step(action="goto", url=url), Step(action="click", target="Entrar", selector="#entrar", nav=nav,
                                                                   expect=expect)],
               fields=[Field(name="estado", selector="#estado")])
    t0 = time.monotonic()
    res = t.run_recipe(r, "q")
    return res, time.monotonic() - t0


@pytest.mark.parametrize("nav, ms, lento, esperado", [(True, 300, 0, "VIGENTE"), (False, 2500, 0, None),
                                                      (True, 300, 1500, "VIGENTE")])
def test_envio_diferido_por_js(tmp_path, nav, ms, lento, esperado):
    # nav=False: el clic vuelve antes de que el formulario se envíe y se lee la página de inicio de sesión (como antes).
    # lento: la navegación se pide durante la gracia y el POST tarda más de lo que queda de ella. El expect de URL
    # se mira una sola vez al terminar el clic (la lectura por selector, en cambio, espera sola al documento nuevo).
    expect = {"kind": "url", "eq": "/fin"} if nav else None
    with _servidor() as base:
        res, _ = _correr(tmp_path, f"{base}/login?envio={ms}&lento={lento}", nav=nav, expect=expect)
    assert res.ok, res.error
    assert res.data["estado"] == esperado


@pytest.mark.parametrize("nav, ms, esperado", [(True, 800, "VIGENTE"), (False, 2000, None)])
def test_destino_que_llega_en_dos_partes(tmp_path, nav, ms, esperado):
    # nav=False: la navegación ya está confirmada pero el documento nuevo todavía no trae el dato (como antes)
    with _servidor() as base:
        res, _ = _correr(tmp_path, f"{base}/login?partido={ms}", nav=nav)
    assert res.ok, res.error
    assert res.data["estado"] == esperado


def test_spa_sin_navegacion_no_espera_el_timeout(tmp_path):
    # nav=True en un clic que solo cambia el DOM: espera la gracia (~1 s) y sigue; nunca el timeout de navegación
    with _servidor() as base:
        res, dur = _correr(tmp_path, f"{base}/spa", nav=True)
    assert res.ok and res.data["estado"] == "VIGENTE", res.error
    assert dur < 10, dur


def test_con_el_driver_compartido(tmp_path):
    # browser_model="driver": los oyentes y el predicado de la espera pasan por el puente (talos/puente.py)
    from talos import puente as P
    try:
        with _servidor() as base:
            res, _ = _correr(tmp_path, f"{base}/login?envio=300&lento=1500", nav=True,
                             expect={"kind": "url", "eq": "/fin"}, browser_model="driver")
    finally:
        P.shutdown_bridge()
    assert res.ok and res.data["estado"] == "VIGENTE", res.error
