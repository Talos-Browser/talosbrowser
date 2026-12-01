"""``Config.cdp_url``: Talos se conecta a un Chrome YA abierto (``connect_over_cdp``) en vez de lanzar uno. Un Chromium
propio (perfil temporal, 127.0.0.1, puerto libre) hace de navegador ajeno; Talos se conecta, corre una receta y un
``read``, se desconecta, y el navegador ajeno sigue vivo hasta que la prueba lo cierra (y no queda ningún proceso)."""
import contextlib
import http.server
import json
import logging
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import psutil
import pytest

from talos import Talos
from talos import browser as B
from talos.browser import TalosBrowser, validar_cdp_url
from talos.config import Config
from talos.recipe import Field, Recipe, Step


def _chromium_exe():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
        return exe if exe and Path(exe).exists() else None
    except Exception:  # noqa: BLE001
        return None


_EXE = _chromium_exe()
# Con el puerto CDP recién abierto Chromium aún se inicializa: en Windows ~3 % de las primeras navegaciones salían con
# net::ERR_ABORTED, también con Playwright pelado (sin Talos). Con 2 s de asiento no hubo ninguna en 150 arranques.
ASIENTO_S = 2.0
pytestmark = pytest.mark.skipif(_EXE is None, reason="Chromium de Playwright no disponible")

_HTML = (b"<html><head><title>pagina cdp</title></head><body><p id='dato'>valor-sintetico-42</p>"
         b"<p>texto suficiente para que la lectura no sea vacia, con varias palabras de relleno aqui.</p>"
         b"</body></html>")


@contextlib.contextmanager
def _servidor():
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
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def chrome_ajeno():
    """Chromium propio con ``--remote-debugging-port`` en 127.0.0.1 y perfil temporal. Al salir lo cierra y
    comprueba que no queda ningún proceso suyo."""
    perfil = tempfile.mkdtemp(prefix="talos_cdp_")
    puerto = _puerto_libre()
    proc = subprocess.Popen(
        [_EXE, f"--remote-debugging-port={puerto}", "--remote-debugging-address=127.0.0.1",
         f"--user-data-dir={perfil}", "--headless=new", "--no-first-run", "--no-default-browser-check",
         "--disable-gpu", "about:blank"] + (["--no-sandbox"] if sys.platform.startswith("linux") else []),
        # En Linux el sandbox de Chromium pide espacios de nombres sin privilegio, que un contenedor o Ubuntu 24.04
        # (AppArmor) niegan; Playwright lo quita al lanzar (chromium_sandbox=False por defecto) y aquí se hace igual.
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{puerto}"
    try:
        fin = time.monotonic() + 30
        while time.monotonic() < fin:
            try:
                with urllib.request.urlopen(url + "/json/version", timeout=1) as r:
                    json.load(r)
                break
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    pytest.fail("el Chromium ajeno murió al arrancar")
                time.sleep(0.2)
        else:
            pytest.fail("el Chromium ajeno no abrió el puerto CDP")
        time.sleep(ASIENTO_S)
        yield url, proc
    finally:
        try:
            padre = psutil.Process(proc.pid)
            todos = [padre] + padre.children(recursive=True)
        except psutil.Error:
            todos = []
        for p in todos:
            with contextlib.suppress(psutil.Error):
                p.kill()
        psutil.wait_procs(todos, timeout=10)
        with contextlib.suppress(Exception):
            proc.wait(10)
        # nada del perfil temporal debe quedar vivo
        vivos = []
        for p in psutil.process_iter(["cmdline"]):
            with contextlib.suppress(psutil.Error):
                if any(perfil in (a or "") for a in (p.info["cmdline"] or [])):
                    vivos.append(p.pid)
        shutil.rmtree(perfil, ignore_errors=True)
        assert not vivos, f"quedaron procesos del Chromium ajeno: {vivos}"


def _receta(base: str) -> Recipe:
    return Recipe(name="cdp", start_url=base + "/", identity="cdp",
                  steps=[Step(action="goto", url=base + "/")],
                  fields=[Field(name="dato", selector="#dato")])


def test_validar_cdp_url():
    assert validar_cdp_url("http://127.0.0.1:9222") == "http://127.0.0.1:9222"
    assert validar_cdp_url("http://localhost:9222")
    assert validar_cdp_url("ws://[::1]:9222/devtools/browser/x")
    for malo in ("http://192.0.2.10:9222", "http://ejemplo.invalid:9222", "ws://10.0.0.5:9222/x"):
        with pytest.raises(ValueError, match="remoto"):
            validar_cdp_url(malo)
    assert validar_cdp_url("http://192.0.2.10:9222", allow_remote=True)
    for invalido in ("ftp://127.0.0.1:9222", "127.0.0.1:9222", "http://:9222", "http://127.0.0.1:99999"):
        with pytest.raises(ValueError):
            validar_cdp_url(invalido)


def test_host_remoto_se_rechaza_antes_de_arrancar_nada():
    tb = TalosBrowser(Config(cdp_url="http://192.0.2.10:9222"))
    with pytest.raises(ValueError, match="cdp_allow_remote"):
        tb.start()
    assert tb._pw is None and tb._cdp is None          # ni siquiera arrancó el driver


def test_apagado_por_defecto():
    assert Config().cdp_url is None and Config().cdp_allow_remote is False and Config().cdp_default_context is False
    assert TalosBrowser(Config())._cdp is None


def test_sin_navegador_en_el_puerto_falla_y_no_deja_driver(tmp_path):
    cfg = Config(cdp_url=f"http://127.0.0.1:{_puerto_libre()}", storage_dir=tmp_path / "p", nav_timeout_ms=3000)
    tb = TalosBrowser(cfg)
    with pytest.raises(Exception):  # noqa: B017 — el error exacto es de Playwright
        tb.start()
    assert tb._pw is None and tb._cdp is None


def test_conectar_recipe_read_y_el_chrome_ajeno_sigue_vivo(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    # El logger ``talos`` no propaga al raíz (talos.metrics): sin esto, caplog solo veía la línea si una prueba
    # anterior había dejado la propagación encendida, y la prueba fallaba al correr sola.
    monkeypatch.setattr(logging.getLogger("talos"), "propagate", True)
    with chrome_ajeno() as (cdp, proc), _servidor() as base:
        cfg = Config(cdp_url=cdp, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                     extra_args=["--lang=es"], kill_on_close=True)
        # 1) contexto nuevo (por defecto): una página, el título, y se cierra solo lo que abrió Talos
        with TalosBrowser(cfg) as tb:
            with tb.context("cualquiera") as ctx:
                pg = ctx.new_page()
                pg.goto(base + "/")
                assert pg.title() == "pagina cdp"
            assert tb._cdp is not None
        assert proc.poll() is None, "Talos no debe cerrar el navegador ajeno"
        # 2) receta determinista por la fachada
        t = Talos(config=cfg)
        res = t.run_recipe(_receta(base), "x")
        assert res.ok, res.error
        assert res.data["dato"] == "valor-sintetico-42"
        assert proc.poll() is None
        # 3) read por el navegador (prefer_http=False)
        r = t.read(base + "/", prefer_http=False, evidence=True)
        assert r.ok, r.error
        assert r.metadata.get("path") == "browser"
        assert "texto suficiente" in (r.markdown or "")
        assert r.evidence is not None and r.evidence.sha256
        assert proc.poll() is None
        # el navegador ajeno responde y no quedó ninguna página ni contexto de Talos
        with urllib.request.urlopen(cdp + "/json/list", timeout=5) as rr:
            paginas = [p for p in json.load(rr) if p.get("type") == "page"]
        assert all(p["url"] in ("about:blank", "") for p in paginas), paginas
        # sin ProfileLock ni carpeta de perfil: el perfil no es de Talos
        assert not (tmp_path / "perfiles").exists() or not any((tmp_path / "perfiles").iterdir())
    # 4) el log dice qué opciones no aplican
    linea = " ".join(r.getMessage() for r in caplog.records if "browser_connect_cdp" in r.getMessage())
    assert "extra_args" in linea and "kill_on_close" in linea
    assert proc.poll() is not None                      # lo cerró la prueba, no Talos


def test_contexto_por_defecto_no_se_cierra_y_solo_cierra_sus_paginas(tmp_path):
    with chrome_ajeno() as (cdp, proc), _servidor() as base:
        cfg = Config(cdp_url=cdp, cdp_default_context=True, storage_dir=tmp_path / "p")
        with TalosBrowser(cfg) as tb:
            with tb.context() as ctx:
                n0 = len(ctx.pages)
                pg = ctx.new_page()
                pg.goto(base + "/")
                assert len(ctx.pages) == n0 + 1
            # el mismo contexto (el del navegador ajeno) sigue ahí, sin la página de Talos
            assert len(tb._cdp.contexts) >= 1
            assert len(tb._cdp.contexts[0].pages) == n0
        assert proc.poll() is None


def _en_mundo_principal(pg, js: str):
    """``evaluate`` en el mundo principal de la página: patchright evalúa por defecto en un mundo AISLADO (ve el DOM
    pero no lo que el script de inicio puso en ``document``/``window``); playwright no tiene ese argumento."""
    from talos import browser as _B
    if _B._STEALTH_DRIVER == "patchright":
        return pg.evaluate(js, isolated_context=False)
    return pg.evaluate(js)


def test_contexto_por_defecto_queda_sin_rutas_ni_oyentes_de_talos(tmp_path):
    """Lo que Talos le pone al contexto ajeno (caché, bloqueador, alto por host, script de visibilidad) se quita al
    salir: no se acumula con cada ``context()`` ni sigue atendiendo las pestañas del dueño."""
    from talos.hostgate import HostGate
    with chrome_ajeno() as (cdp, proc), _servidor() as base:
        cfg = Config(cdp_url=cdp, cdp_default_context=True, storage_dir=tmp_path / "p",
                     resource_cache=str(tmp_path / "rc"), block_resources=("image",), host_gate=HostGate())
        with TalosBrowser(cfg) as tb:
            imp = tb._cdp.contexts[0]._impl_obj
            antes = {ev: len(imp.listeners(ev)) for ev in ("page", "response", "requestfinished")}
            propias = None                     # rutas del driver: patchright deja 1 al abrir página; playwright, 0
            for _ in range(3):
                with tb.context() as ctx:
                    pg = ctx.new_page()
                    if propias is None:
                        propias = len(imp._routes) - 2
                        assert propias in (0, 1)
                    assert len(imp._routes) == propias + 2 and len(imp.listeners("requestfinished")) == antes[
                        "requestfinished"] + 1
                    pg.goto(base + "/")
                    assert _en_mundo_principal(pg, "!!Object.getOwnPropertyDescriptor(document, 'hidden')")
            assert len(imp._routes) == propias
            assert {ev: len(imp.listeners(ev)) for ev in antes} == antes
            assert getattr(tb._cdp.contexts[0], "talos_resource_cache", None) is None
            pg = tb._cdp.contexts[0].new_page()                   # una pestaña «del dueño»
            pg.goto(base + "/")
            assert _en_mundo_principal(pg, "Object.getOwnPropertyDescriptor(document, 'hidden')") is None
            pg.close()
        assert proc.poll() is None


def test_ctx_nuevo_no_ve_las_cookies_del_contexto_ajeno(tmp_path):
    with chrome_ajeno() as (cdp, proc), _servidor() as base:
        cfg = Config(cdp_url=cdp)
        with TalosBrowser(cfg) as tb:
            ajeno = tb._cdp.contexts[0]
            ajeno.add_cookies([{"name": "ajena", "value": "x", "url": base + "/"}])
            with tb.context() as ctx:
                assert ctx.cookies(base + "/") == []
            assert [c["name"] for c in ajeno.cookies(base + "/")] == ["ajena"]     # lo ajeno intacto


def test_contexto_por_defecto_por_cdp_no_recibe_la_cache_por_defecto(tmp_path):
    """``resource_cache`` viene encendida, pero por CDP no se pone sola (el perfil no es de Talos):
    Chromium del dueño sigue con su caché; solo se instala si se pide con una ruta."""
    with chrome_ajeno() as (cdp, proc), _servidor() as base:
        cfg = Config(cdp_url=cdp, cdp_default_context=True, storage_dir=tmp_path / "p")
        with TalosBrowser(cfg) as tb:
            imp = tb._cdp.contexts[0]._impl_obj
            with tb.context() as ctx:
                propias = 1 if B._STEALTH_DRIVER == "patchright" else 0     # la de patchright para los init scripts
                assert len(imp._routes) == propias and getattr(ctx, "talos_resource_cache", None) is None
                ctx.new_page().goto(base + "/")
