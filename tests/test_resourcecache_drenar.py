"""Caché de subrecursos: al cerrar el contexto justo después de ``load`` no se pierde lo que se estaba guardando.

``requestfinished`` corre en su propio greenlet y pide el cuerpo con otra llamada al driver. Si quien usa Talos lee el
dato y sale (``with ... as ctx:`` que termina tras ``load``), ``ctx.close()`` corría a la vez y el cuerpo ya no se
podía leer (``TargetClosedError``): la entrada no se guardaba y la visita siguiente volvía a la red. Medido en Linux
con tres cuentas a la vez: 4 de 10 rondas perdían una entrada (``tests/test_multicuenta.py`` lo vio en la suite).
Ahora el cierre espera, con tope (``DRENAR_S``), a que terminen esos guardados."""
from __future__ import annotations

import http.server
import threading
import time
from collections import Counter

import pytest

from talos import resourcecache as rc


# ---- con dobles ----------------------------------------------------------------------------------------------------
class _Pagina:
    def __init__(self, al_esperar):
        self.al_esperar = al_esperar
        self.esperas = 0

    def is_closed(self):
        return False

    def wait_for_timeout(self, ms):
        self.esperas += 1
        self.al_esperar()


class _Ctx:
    def __init__(self):
        self.pages: list = []
        self.rutas: list = []
        self.oyentes: list = []

    def route(self, patron, fn):
        self.rutas.append((patron, fn))

    def unroute(self, patron, fn):
        self.rutas = [(p, f) for p, f in self.rutas if not (p == patron and f == fn)]

    def on(self, evento, fn):
        self.oyentes.append((evento, fn))

    def remove_listener(self, evento, fn):
        self.oyentes = [(e, f) for e, f in self.oyentes if not (e == evento and f == fn)]

    def oyente(self, evento):
        return next(f for e, f in self.oyentes if e == evento)


class _Req:
    method = "GET"
    resource_type = "script"
    url = "https://sitio.ejemplo/a.js"
    headers: dict = {}


def test_drenar_espera_a_que_termine_lo_pendiente(tmp_path):
    c = rc.ResourceCache(tmp_path, 0, 2**20)
    ctx = _Ctx()
    c.instalar(ctx)
    req = _Req()
    ctx.talos_resource_cache_h[3].add(req)            # la ruta lo mandó a la red; su requestfinished aún no corrió
    terminada = ctx.oyente("requestfinished")
    vistas = []
    pagina = _Pagina(lambda: (vistas.append(1), len(vistas) == 3 and terminada(req)))
    ctx.pages = [pagina]
    assert c.drenar(ctx, plazo_s=5) == 0
    assert pagina.esperas == 3                         # esperó lo justo: hasta que el oyente corrió


def test_drenar_sin_pendientes_no_llama_al_driver(tmp_path):
    c = rc.ResourceCache(tmp_path, 0, 2**20)
    ctx = _Ctx()
    c.instalar(ctx)
    pagina = _Pagina(lambda: None)
    ctx.pages = [pagina]
    assert c.drenar(ctx) == 0 and pagina.esperas == 0
    assert c.drenar(object()) == 0                     # contexto sin la caché: nada


def test_drenar_respeta_el_tope_si_nunca_termina(tmp_path):
    c = rc.ResourceCache(tmp_path, 0, 2**20)
    ctx = _Ctx()
    c.instalar(ctx)
    ctx.talos_resource_cache_h[3].add(_Req())
    ctx.pages = [_Pagina(lambda: time.sleep(0.01))]
    t0 = time.monotonic()
    assert c.drenar(ctx, plazo_s=0.2) == 1
    assert time.monotonic() - t0 < 2


def test_requestfailed_saca_de_pendientes_y_desinstalar_quita_los_tres(tmp_path):
    c = rc.ResourceCache(tmp_path, 0, 2**20)
    ctx = _Ctx()
    c.instalar(ctx)
    req = _Req()
    pend = ctx.talos_resource_cache_h[3]
    pend.add(req)
    ctx.oyente("requestfailed")(req)
    assert not pend
    c.desinstalar(ctx)
    assert ctx.rutas == [] and ctx.oyentes == []
    assert not hasattr(ctx, "talos_resource_cache") and not hasattr(ctx, "talos_resource_cache_h")


def test_un_fallo_al_guardar_igual_saca_de_pendientes(tmp_path):
    c = rc.ResourceCache(tmp_path, 0, 2**20)
    ctx = _Ctx()
    c.instalar(ctx)

    class _ReqRota(_Req):
        def response(self):
            raise RuntimeError("Target page, context or browser has been closed")

    req = _ReqRota()
    pend = ctx.talos_resource_cache_h[3]
    pend.add(req)
    ctx.oyente("requestfinished")(req)
    assert not pend and c.stats["errores"] == 1


# ---- con Chromium --------------------------------------------------------------------------------------------------
_CHROMIUM: list = []


def _requiere_chromium():
    if not _CHROMIUM:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                pw.chromium.launch(headless=True).close()
            _CHROMIUM.append(True)
        except Exception:  # noqa: BLE001
            _CHROMIUM.append(False)
    if not _CHROMIUM[0]:
        pytest.skip("Chromium de Playwright no disponible")


class _Sitio:
    def __init__(self):
        self.hits: Counter = Counter()
        sitio = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                sitio.hits[self.path] += 1
                if self.path.startswith("/a.js"):
                    cuerpo, tipo, cab = b"window.A = 1;", "application/javascript", "public, max-age=600"
                else:
                    cuerpo = b'<html><body><h1>hola</h1><script src="/a.js"></script></body></html>'
                    tipo, cab = "text/html", "no-store"
                self.send_response(200)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(cuerpo)))
                self.send_header("Cache-Control", cab)
                self.end_headers()
                self.wfile.write(cuerpo)

            def log_message(self, *a):
                pass

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def cerrar(self):
        self.srv.shutdown()
        self.srv.server_close()


def _visitar_y_salir(cfg, base):
    from talos.browser import TalosBrowser
    with TalosBrowser(cfg) as nav, nav.context("cuenta_drenar") as ctx:
        page = ctx.new_page()
        page.goto(base + "/")
        page.wait_for_load_state("load")         # leer el dato y salir: el cierre va justo detrás


@pytest.mark.parametrize("drenar,esperado", [(True, 1), (False, 2)])
def test_cerrar_justo_tras_load_guarda_lo_bajado(tmp_path, monkeypatch, drenar, esperado):
    """Con la ventana ensanchada (el oyente hace dos idas al driver más antes de pedir el cuerpo, como bajo carga),
    sin drenar el cierre gana casi siempre y la segunda visita vuelve a pedir ``a.js``; drenando, sale de la caché.
    Lo que se garantiza es lo segundo; el control sin drenar depende de los tiempos (en Linux 3.10, con la CPU llena,
    el guardado ganó una vez en la suite de 106f880): si el cierre no gana, se omite en vez de fallar."""
    _requiere_chromium()
    import warnings

    from talos.config import Config
    original = rc.ResourceCache._guardar_terminada

    def lento(self, req):
        if "/a.js" in req.url:
            req.all_headers()
            req.all_headers()
        original(self, req)

    monkeypatch.setattr(rc.ResourceCache, "_guardar_terminada", lento)
    if not drenar:
        monkeypatch.setattr(rc, "DRENAR_S", 0.0)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cfg = Config(storage_dir=tmp_path / "st", resource_cache_mode="always", min_delay_ms=0, max_delay_ms=0)
    sitio = _Sitio()
    try:
        _visitar_y_salir(cfg, sitio.base)
        _visitar_y_salir(cfg, sitio.base)
    finally:
        sitio.cerrar()
        rc.ResourceCache._registro.clear()
    if not drenar and sitio.hits["/a.js"] == 1:
        pytest.skip("control: esta vez el guardado terminó antes del cierre (la carrera no se dio)")
    assert sitio.hits["/a.js"] == esperado, dict(sitio.hits)
