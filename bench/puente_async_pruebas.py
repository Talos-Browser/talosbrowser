"""Pruebas del puente async (``bench/puente_async.py``): aislamiento, handlers, predicados, plazos, cuelgues y cierre.

    .venv/Scripts/python.exe -m pytest -p no:cacheprovider -q bench/puente_async_pruebas.py

Chromium real (headless) contra un servidor local 127.0.0.1 con puerto libre. Sin datos reales.
"""
from __future__ import annotations

import http.server
import os
import socketserver
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import puente_async as pa  # noqa: E402
from playwright.sync_api import Error as SyncError  # noqa: E402
from playwright.sync_api import TimeoutError as SyncTimeoutError  # noqa: E402


class _H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.startswith("/lento"):
            time.sleep(2.0)
        if self.path.startswith("/api"):
            body, ct = b'{"ok": 1}', "application/json"
        elif self.path.startswith("/descarga"):
            body, ct = b"a,b\n1,2\n", "text/csv"
        else:
            body = (b"<!doctype html><title>t</title><h1 id=h>hola</h1><a id=pop target=_blank href='/'>p</a>"
                    b"<a id=dl href='/descarga'>d</a>"
                    b"<script>fetch('/api').then(r=>r.json()).then(j=>{window.data=j})</script>")
            ct = "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ct)
        if self.path.startswith("/descarga"):
            self.send_header("Content-Disposition", 'attachment; filename="r.csv"')
        if self.path.startswith("/poner"):
            self.send_header("Set-Cookie", "dura=1; Max-Age=3600; Path=/")
            self.send_header("Set-Cookie", "sesion=1; Path=/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def handle_error(self, *a):
        pass


@pytest.fixture(scope="module")
def base():
    s = _S(("127.0.0.1", 0), _H)
    th = threading.Thread(target=s.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{s.server_address[1]}/"
    s.shutdown()
    s.server_close()


@pytest.fixture(scope="module")
def br():
    b = pa.Puente()
    yield b
    b.close()


def _nav(br, **kw):
    return pa._NavegadorVirtual(br, {"headless": True, **kw})


# ---- aislamiento y persistencia por identidad ----------------------------------------------------------------------
def test_dos_identidades_en_el_mismo_browser_no_comparten_cookies_ni_localstorage(br, base, tmp_path):
    a = br.contexto_identidad(str(tmp_path / "a"), headless=True)
    b = br.contexto_identidad(str(tmp_path / "b"), headless=True)
    try:
        assert len(br._browsers) == 1                                   # el MISMO Chromium
        pa_, pb = a.pages[0], b.pages[0]
        pa_.goto(base + "poner")
        pa_.evaluate("localStorage.setItem('k', 'de-a')")
        pb.goto(base)
        assert sorted(c["name"] for c in a.cookies()) == ["dura", "sesion"]
        assert b.cookies() == []
        assert pb.evaluate("localStorage.getItem('k')") is None
        assert pa_.evaluate("localStorage.getItem('k')") == "de-a"
    finally:
        a.close()
        b.close()


def test_reabrir_la_identidad_conserva_cookie_duradera_y_localstorage_pero_no_la_de_sesion(br, base, tmp_path):
    a = br.contexto_identidad(str(tmp_path / "a"), headless=True)
    a.pages[0].goto(base + "poner")
    a.pages[0].evaluate("localStorage.setItem('k', 'v')")
    a.close()
    assert (tmp_path / "a" / pa.ESTADO).is_file()
    a2 = br.contexto_identidad(str(tmp_path / "a"), headless=True)
    try:
        assert [c["name"] for c in a2.cookies()] == ["dura"]            # paridad: la de sesión no sobrevive
        a2.pages[0].goto(base)
        assert a2.pages[0].evaluate("localStorage.getItem('k')") == "v"
    finally:
        a2.close()


def test_profile_in_use_con_dos_hilos_y_la_misma_identidad(base, tmp_path):
    """La garantía de test_dos_hilos_mismo_perfil sin su premisa de Chromium (el lockfile del perfil no existe en el
    modelo compartido): el ProfileLock de Talos sigue siendo lo que impide dos dueños de la identidad."""
    from talos import Config
    from talos.browser import ProfileInUseError, TalosBrowser
    from talos.config import Headless
    orig = pa.instalar()
    try:
        cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0)
        listo, termino, res = threading.Event(), threading.Event(), {}

        def primero():
            with TalosBrowser(cfg) as nav, nav.context("c02") as ctx:
                ctx.pages[0].goto(base)
                listo.set()
                termino.wait(30)
                ctx.pages[0].goto(base)
                res["primero_sigue"] = True

        def segundo():
            listo.wait(30)
            try:
                with TalosBrowser(cfg) as nav, nav.context("c02"):
                    res["segundo_abrio"] = True
            except ProfileInUseError as exc:
                res["error"] = exc
            finally:
                termino.set()

        hs = [threading.Thread(target=primero), threading.Thread(target=segundo)]
        for h in hs:
            h.start()
        for h in hs:
            h.join(60)
        assert isinstance(res.get("error"), ProfileInUseError) and "segundo_abrio" not in res
        assert res.get("primero_sigue") is True
    finally:
        pa.desinstalar(orig)
        pa.cerrar_global()


# ---- handlers --------------------------------------------------------------------------------------------------------
def _orden_console(br, n=150) -> int:
    """Veces (de n) que el handler de 'console' NO había corrido aún cuando volvió el evaluate que lo provoca."""
    nav = _nav(br)
    try:
        page = nav.new_page()
        vistos = []
        page.on("console", lambda m: vistos.append(1))
        tarde = 0
        for _ in range(n):
            antes = len(vistos)
            page.evaluate("console.log('x')")
            tarde += len(vistos) == antes
        return tarde
    finally:
        nav.close()


def test_modo_dueno_el_handler_corre_antes_de_que_vuelva_la_llamada(br):
    assert _orden_console(br) == 0                                       # como la API sync


def test_modo_executor_pierde_ese_orden_y_se_mide():
    b = pa.Puente(handlers="executor")
    try:
        tarde = _orden_console(b)
        print(f"\nexecutor: el handler llegó tarde {tarde} de 150 veces")
        assert b.stats["handlers_executor"] >= 150
    finally:
        b.close()


def test_route_handler_llama_a_route_y_unroute_con_el_mismo_handler(br, base):
    nav = _nav(br)
    try:
        page = nav.new_page()
        vistos = []

        def h(route, request):
            vistos.append(request.url)
            route.fulfill(status=200, content_type="text/html", body="<h1 id=h>falso</h1>")
        page.route("**/falso", h)
        page.goto(base + "falso")
        assert page.text_content("#h") == "falso" and len(vistos) == 1
        page.unroute("**/falso", h)
        page.goto(base + "falso")                                       # ahora va al servidor real
        assert page.text_content("#h") == "hola" and len(vistos) == 1
    finally:
        nav.close()


def test_remove_listener_con_metodo_ligado(br):
    class Tap:
        def __init__(self):
            self.n = 0

        def on(self, m):
            self.n += 1
    nav = _nav(br)
    try:
        page = nav.new_page()
        t = Tap()
        page.on("console", t.on)
        page.evaluate("console.log(1)")
        page.remove_listener("console", t.on)                          # otro objeto método: mismo wrapper cacheado
        page.evaluate("console.log(2)")
        assert t.n == 1
    finally:
        nav.close()


def test_expect_download_y_popup(br, base, tmp_path):
    nav = _nav(br)
    try:
        ctx = nav.new_context(accept_downloads=True)
        page = ctx.new_page()
        page.goto(base)
        sugerido = {}
        page.on("download", lambda d: sugerido.setdefault("n", d.suggested_filename))
        with page.expect_download() as info:
            page.click("#dl")
        d = info.value
        assert sugerido.get("n") == "r.csv"                             # el handler corrió antes que info.value
        d.save_as(str(tmp_path / "r.csv"))
        assert (tmp_path / "r.csv").read_bytes() == b"a,b\n1,2\n"
        with page.expect_popup() as pinfo:
            page.click("#pop")
        assert pinfo.value.url == base and pinfo.value in ctx.pages
    finally:
        nav.close()


# ---- predicados --------------------------------------------------------------------------------------------------------
def test_predicado_que_lee_propiedades_funciona(br, base):
    nav = _nav(br)
    try:
        page = nav.new_page()
        with page.expect_response(lambda r: "/api" in r.url and r.status == 200) as info:
            page.goto(base)
        assert info.value.json() == {"ok": 1}
    finally:
        nav.close()


def test_predicado_que_llama_a_algo_asincrono_lanza_en_vez_de_colgar(br, base):
    nav = _nav(br)
    try:
        page = nav.new_page()
        t0 = time.perf_counter()
        # El Waiter de Playwright re-envuelve la excepción del predicado en su Error (mismo mensaje).
        with pytest.raises((RuntimeError, SyncError), match="deadlock"):
            with page.expect_response(lambda r: r.text() is not None, timeout=10_000):
                page.goto(base)
        assert time.perf_counter() - t0 < 8
        assert page.evaluate("1+1") == 2                                 # el loop sigue sano
    finally:
        nav.close()


# ---- errores y plazos --------------------------------------------------------------------------------------------------
def test_las_excepciones_son_las_de_la_api_sync(br):
    nav = _nav(br)
    try:
        page = nav.new_page()
        with pytest.raises(SyncTimeoutError):
            page.locator("#nada").click(timeout=200)
        with pytest.raises(SyncError):
            page.evaluate("throw new Error('x')")
    finally:
        nav.close()


def test_plazo_de_seguridad_cancela_la_tarea_y_la_pagina_sigue_usable():
    b = pa.Puente(call_timeout_s=1.0)
    try:
        nav = _nav(b)
        page = nav.new_page()
        t0 = time.perf_counter()
        with pytest.raises(SyncTimeoutError, match="puente"):
            page.evaluate("new Promise(() => {})")
        assert 0.9 < time.perf_counter() - t0 < 4
        assert page.evaluate("2+2") == 4
        nav.close()
    finally:
        b.close()


# ---- cuelgues: nada bloquea el loop ------------------------------------------------------------------------------------
def _latencia_ms(page, n=30) -> float:
    t0 = time.perf_counter()
    for _ in range(n):
        page.evaluate("1")
    return (time.perf_counter() - t0) / n * 1000


def test_worker_colgado_en_una_llamada_o_en_python_no_frena_a_los_demas(br):
    nav = _nav(br)
    try:
        p1, p2 = nav.new_page(), nav.new_page()
        base_ms = _latencia_ms(p2)
        parar = threading.Event()
        hs = [threading.Thread(target=lambda: _trag(p1.evaluate, "new Promise(() => {})"), daemon=True),
              threading.Thread(target=lambda: parar.wait(30), daemon=True)]     # colgado en Python
        for h in hs:
            h.start()
        time.sleep(0.3)
        con_ms = _latencia_ms(p2)
        parar.set()
        print(f"\nlatencia evaluate: sola {base_ms:.2f} ms, con un worker colgado {con_ms:.2f} ms")
        assert con_ms < max(10 * base_ms, 50)
    finally:
        nav.close()                                                     # cierra p1 → la llamada colgada revienta


def _trag(fn, *a, **k):
    try:
        fn(*a, **k)
    except Exception:  # noqa: BLE001
        pass


@pytest.mark.parametrize("modo", ["dueno", "executor"])
def test_route_handler_que_bloquea_no_frena_otras_paginas_ni_el_loop(base, modo):
    b = pa.Puente(handlers=modo)
    try:
        nav = _nav(b)
        p1, p2 = nav.new_page(), nav.new_page()

        def worker1():                                   # como en Talos: el hilo que usa p1 registra SU handler
            p1.route("**/api*", lambda route: (time.sleep(3), route.continue_()))
            _trag(p1.goto, base)
            _trag(p1.wait_for_function, "window.data !== undefined", timeout=8000)
        h = threading.Thread(target=worker1, daemon=True)
        h.start()
        time.sleep(0.5)
        t0 = time.perf_counter()
        p2.goto(base)
        p2.wait_for_function("window.data !== undefined", timeout=5000)
        dt = time.perf_counter() - t0
        h.join(10)
        print(f"\n{modo}: p2 cargó en {dt:.2f} s con el handler de p1 bloqueado 3 s; lag máx {b.stats['lag_max_ms']:.0f} ms")
        assert dt < 2.5 and b.stats["lag_max_ms"] < 1000
        nav.close()
    finally:
        b.close()


def test_predicado_que_bloquea_si_frena_el_loop_y_el_monitor_lo_ve(br, base):
    """Límite documentado: un predicado corre EN el loop; si bloquea, bloquea a todos."""
    nav = _nav(br)
    try:
        page = nav.new_page()
        br.stats["lag_max_ms"] = 0.0
        with page.expect_response(lambda r: time.sleep(0.6) or True):
            page.goto(base)
        time.sleep(0.2)
        assert br.stats["lag_max_ms"] > 400
    finally:
        nav.close()


# ---- cierre ordenado ---------------------------------------------------------------------------------------------------
def _hijos():
    return [p for p in psutil.Process().children(recursive=True)
            if any(k in (p.name() or "").lower() for k in ("chrom", "node", "headless"))]


def test_cierre_con_una_llamada_en_vuelo_no_cuelga_y_no_deja_procesos():
    antes = len(_hijos())
    b = pa.Puente()
    nav = _nav(b)
    page = nav.new_page()
    res = {}

    def colgada():
        try:
            page.evaluate("new Promise(() => {})")
        except Exception as exc:  # noqa: BLE001
            res["exc"] = exc
    h = threading.Thread(target=colgada)
    h.start()
    time.sleep(0.3)
    t0 = time.perf_counter()
    b.close()
    h.join(10)
    assert not h.is_alive() and isinstance(res.get("exc"), SyncError)
    assert time.perf_counter() - t0 < 20
    with pytest.raises(SyncError, match="cerrado"):
        page.evaluate("1")
    time.sleep(1.0)
    assert len(_hijos()) <= antes


def test_llamar_desde_el_hilo_del_loop_no_cuelga(br):
    """Guarda de deadlock: un callback que el loop ejecuta y llama a algo asíncrono recibe RuntimeError."""
    nav = _nav(br)
    try:
        page = nav.new_page()
        r = {}

        def en_loop():
            try:
                page.evaluate("1")
            except RuntimeError as exc:
                r["e"] = exc
            return page.url                                              # lo síncrono sí funciona en línea
        assert br.call(en_loop) == "about:blank"
        assert "deadlock" in str(r["e"])
    finally:
        nav.close()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider", "-s"]))
    os._exit(0)
