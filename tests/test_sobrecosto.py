"""Sobrecostos de Talos hallados con ``bench/perfil.py`` (driver compartido y ``confirm_wait``). Todo opt-in tiene
su prueba con el flag apagado (= comportamiento idéntico). Doble de navegador sin Chromium, salvo las pruebas marcadas «real» (servidor local en 127.0.0.1 y cookies sintéticas)."""
import contextlib
import http.server
import threading

import pytest

import talos.browser as B
from talos.account import SessionHost
from talos.browser import TalosBrowser, shutdown_shared_driver
from talos.config import Config, Headless

LW = "url:/login"


# ---- Config.reuse_driver ---------------------------------------------------------------------------------------
class _PW:
    def __init__(self, cuenta):
        self.cuenta = cuenta
        cuenta["iniciados"] += 1

    def start(self):
        return self

    def stop(self):
        self.cuenta["detenidos"] += 1


@pytest.fixture()
def pw_falso(monkeypatch):
    cuenta = {"iniciados": 0, "detenidos": 0}
    monkeypatch.setattr(B, "sync_playwright", lambda: _PW(cuenta))
    shutdown_shared_driver()
    yield cuenta
    shutdown_shared_driver()


def test_reuse_driver_apagado_lanza_y_detiene_un_driver_por_start(pw_falso):
    for _ in range(3):
        b = TalosBrowser(Config()).start()
        b.stop()
        assert b._pw is None
    assert pw_falso == {"iniciados": 3, "detenidos": 3}


def test_reuse_driver_encendido_lanza_un_solo_driver_y_stop_no_lo_detiene(pw_falso):
    cfg = Config(reuse_driver=True)
    for _ in range(3):
        b = TalosBrowser(cfg).start()
        assert b._pw is not None
        b.stop()
        assert b._pw is None
    assert pw_falso == {"iniciados": 1, "detenidos": 0}
    shutdown_shared_driver()
    assert pw_falso["detenidos"] == 1
    shutdown_shared_driver()                       # idempotente
    assert pw_falso["detenidos"] == 1
    TalosBrowser(cfg).start().stop()               # tras detenerlo, el próximo start lanza otro
    assert pw_falso["iniciados"] == 2


def test_reuse_driver_stop_doble_no_rompe_ni_detiene_el_driver(pw_falso):
    b = TalosBrowser(Config(reuse_driver=True)).start()
    b.stop()
    b.stop()                                       # idempotente
    assert pw_falso["detenidos"] == 0 and b._pw is None


def test_reuse_driver_es_por_hilo(pw_falso):
    cfg = Config(reuse_driver=True)
    TalosBrowser(cfg).start().stop()

    def otro():
        TalosBrowser(cfg).start().stop()
        shutdown_shared_driver()
    h = threading.Thread(target=otro)
    h.start()
    h.join(10)
    assert pw_falso["iniciados"] == 2              # el otro hilo no hereda el driver del primero
    assert pw_falso["detenidos"] == 1              # y detuvo el SUYO, no el del hilo principal


def test_parallelbatch_detiene_el_driver_compartido_de_cada_worker(pw_falso):
    # Con reuse_driver cada hilo worker guarda su driver en un thread-local: al terminar el lote quedaban vivos
    # (un node de ~92 MB por worker, docs/DISENO.md). El lote debe detenerlos en su propio hilo.
    from talos.concurrent import ParallelBatch
    from talos.recipe import Recipe
    from talos.runner import RunResult
    cfg = Config(reuse_driver=True)

    class _Talos:
        config = cfg

        def run_recipe(self, recipe, query="", **kw):
            TalosBrowser(cfg).start().stop()       # como el runner: un navegador por corrida sobre el driver del hilo
            return RunResult(recipe.name, query, ok=True)

    out = ParallelBatch(lambda: _Talos(), max_workers=3).run(Recipe("lote"), [f"q{i}" for i in range(9)])
    assert all(r.ok for r in out)
    assert 1 <= pw_falso["iniciados"] <= 3         # uno por hilo que trabajó
    assert pw_falso["detenidos"] == pw_falso["iniciados"]


# ---- confirm_wait ----------------------------------------------------------------------------------------------
class _Pagina:
    def __init__(self):
        self.esperas = []
        self.url = "http://127.0.0.1/panel"

    def goto(self, url, **k):
        self.url = url

    def wait_for_load_state(self, estado, **k):
        self.esperas.append(estado)

    def content(self):
        return "<html>panel</html>"


def _host_confirm(tmp_path, **kw):
    return SessionHost("c", storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW, **kw)


def test_confirm_wait_por_defecto_espera_networkidle(tmp_path):
    h, p = _host_confirm(tmp_path), _Pagina()
    assert h.confirm_wait == "networkidle"
    assert h._confirm(p) is True
    assert p.esperas == ["networkidle"]


def test_confirm_wait_load_no_espera_a_la_red_quieta(tmp_path):
    h, p = _host_confirm(tmp_path, confirm_wait="load"), _Pagina()
    assert h._confirm(p) is True
    assert p.esperas == []


def test_confirm_wait_invalido_se_rechaza(tmp_path):
    with pytest.raises(ValueError):
        _host_confirm(tmp_path, confirm_wait="nunca")


@contextlib.contextmanager
def servidor_ctx(cfg, tmp_path):
    with _servidor_html() as base:
        with TalosBrowser(cfg) as b:
            with b.context("sobrecosto") as ctx:
                yield base, ctx.new_page()


_HTML = (b"<html><body><label for='q'>Consulta</label><input id='q' name='q' type='text' placeholder='n'>"
         b"<p id='estado'>  VIGENTE  </p><p id='oculto' style='display:none'>secreto</p>"
         b"<p id='invisible' style='visibility:hidden'>nada</p><a id='enlace' href='/x'>ir</a>"
         b"<button id='b'>Consultar</button></body></html>")


@contextlib.contextmanager
def _servidor_html():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(_HTML)))
            self.end_headers()
            self.wfile.write(_HTML)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


real = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@real
def test_reuse_driver_real_dos_navegadores_seguidos_comparten_el_driver(tmp_path):
    cfg = Config(storage_dir=tmp_path / "pf", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                 reuse_driver=True)
    shutdown_shared_driver()
    try:
        with _servidor_html() as base:
            drivers = []
            for i in range(2):
                with TalosBrowser(cfg) as b:
                    drivers.append(id(b._pw))
                    with b.context(f"drv{i}") as ctx:
                        p = ctx.new_page()
                        p.goto(base + "/")
                        assert p.inner_text("#estado").strip() == "VIGENTE"
            assert drivers[0] == drivers[1]
    finally:
        shutdown_shared_driver()


@real
def test_reuse_driver_real_driver_caido_se_relanza(tmp_path):
    # Si el proceso node del driver compartido muere, el siguiente navegador del hilo lanza otro en vez de fallar.
    cfg = Config(storage_dir=tmp_path / "pf", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                 reuse_driver=True)
    shutdown_shared_driver()
    try:
        with _servidor_html() as base:
            with TalosBrowser(cfg) as b:
                with b.context("caido0") as ctx:
                    ctx.new_page().goto(base + "/")
                viejo = b._pw
            from talos import _pwint
            _pwint.transporte(viejo)._proc.kill()                    # node muere con el driver suelto
            with TalosBrowser(cfg) as b:
                with b.context("caido1") as ctx:
                    p = ctx.new_page()
                    p.goto(base + "/")
                    assert p.inner_text("#estado").strip() == "VIGENTE"
                assert b._pw is not viejo
    finally:
        shutdown_shared_driver()


def test_reuse_driver_descarta_solo_el_driver_muerto(pw_falso):
    import types
    b = TalosBrowser(Config(reuse_driver=True)).start()
    compartido = b._pw
    b.stop()
    assert B._driver_compartido() is compartido and pw_falso["detenidos"] == 0   # sin señal de cierre: se reusa
    compartido._impl_obj = types.SimpleNamespace(_connection=types.SimpleNamespace(_closed_error=RuntimeError("x")))
    nuevo = B._driver_compartido()                                               # conexión cerrada: otro driver
    assert nuevo is not compartido and pw_falso["iniciados"] == 2 and pw_falso["detenidos"] == 1
