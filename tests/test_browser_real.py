"""Casos 01, 02 y 10 con Chromium REAL (Playwright) y un servidor local en 127.0.0.1 (puerto libre, cookies
sintéticas). Se omiten si no hay Chromium instalado. También dejan MEDIDO lo que el diseño asume de Playwright 1.61:
``route`` desactiva la caché HTTP, una ruta de página con ``continue_()`` esconde la petición a la de contexto, y el
``lockfile`` de un Chromium vivo en Windows no se deja borrar."""
import contextlib
import http.server
import os
import threading
import time
from collections import Counter

import pytest

from talos.browser import ProfileInUseError, TalosBrowser
from talos.config import Config, Headless


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")

_PAGINA = (b'<html><head><link rel="stylesheet" href="/s.css"></head>'
           b'<body><p id="dato">dato</p><img src="/logo.png"></body></html>')


@contextlib.contextmanager
def _servidor():
    hits = Counter()
    vistos = {}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            ruta = self.path.split("?", 1)[0]
            hits[ruta] += 1
            cab = []
            cc = "no-store"
            ct = "text/html; charset=utf-8"
            if ruta == "/poner":
                body = b"puestas"
                cab = [("Set-Cookie", "sesion=s-sint-1; Path=/; HttpOnly"),
                       ("Set-Cookie", "persistente=p-sint-1; Path=/; Max-Age=3600")]
            elif ruta == "/ver":
                vistos["cookie"] = self.headers.get("Cookie", "")
                body = (self.headers.get("Cookie", "") or "(ninguna)").encode()
            elif ruta in ("/pagina", "/popup"):
                body = _PAGINA
            elif ruta == "/abre":
                body = b'<a id="a" href="/popup" target="_blank">popup</a>'
            elif ruta == "/s.css":
                body, ct, cc = b"p{color:red}", "text/css", "max-age=3600"
            elif ruta == "/logo.png":
                body, ct, cc = b"\x89PNG-sintetico", "image/png", "max-age=3600"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            for k, v in cab:
                self.send_header(k, v)
            self.send_header("Content-Type", ct)
            self.send_header("Cache-Control", cc)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", hits, vistos
    finally:
        srv.shutdown()
        srv.server_close()


def _cfg(tmp_path, **kw):
    return Config(headless=Headless.NEW, storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, **kw)


# ---- 01 ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("flag", [True, False])
def test_cookie_de_sesion_al_reabrir(tmp_path, flag):
    with _servidor() as (base, _hits, vistos):
        cfg = _cfg(tmp_path, persist_session_cookies=flag)
        with TalosBrowser(cfg) as nav:
            with nav.context("c01") as ctx:
                ctx.new_page().goto(base + "/poner")
        with TalosBrowser(cfg) as nav:
            with nav.context("c01") as ctx:
                nombres = sorted(c["name"] for c in ctx.cookies())    # ANTES de la primera navegación
                ctx.new_page().goto(base + "/ver")
    if flag:
        assert nombres == ["persistente", "sesion"]
        assert "sesion=s-sint-1" in vistos["cookie"]                  # el servidor la recibe
    else:                                                             # flag apagado = comportamiento de siempre
        assert nombres == ["persistente"]
        assert "sesion" not in vistos["cookie"]
        assert not (tmp_path / "c01" / ".talos_session").exists()


# ---- 02 ----------------------------------------------------------------------------------------------------------
def test_dos_hilos_mismo_perfil(tmp_path):
    with _servidor() as (base, _hits, _v):
        cfg = _cfg(tmp_path)
        listo, termino = threading.Event(), threading.Event()
        res = {}

        def primero():
            with TalosBrowser(cfg) as nav:
                with nav.context("c02") as ctx:
                    p = ctx.new_page()
                    p.goto(base + "/ver")
                    res["candados"] = [n for n in ("SingletonLock", "lockfile")
                                       if os.path.lexists(nav.profile_dir("c02") / n)]
                    if os.name == "nt":                               # premisa de chromium_alive, medida
                        try:
                            (nav.profile_dir("c02") / "lockfile").unlink()
                            res["lockfile_borrable"] = True
                        except PermissionError:
                            res["lockfile_borrable"] = False
                    listo.set()
                    termino.wait(30)
                    p.goto(base + "/ver")
                    res["primero_sigue"] = True

        def segundo():
            listo.wait(60)
            try:
                with TalosBrowser(cfg) as nav:
                    with nav.context("c02"):
                        res["segundo_abrio"] = True
            except ProfileInUseError as exc:
                res["error"] = exc
            finally:
                termino.set()

        hs = [threading.Thread(target=primero), threading.Thread(target=segundo)]
        for h in hs:
            h.start()
        for h in hs:
            h.join(90)
    assert isinstance(res.get("error"), ProfileInUseError) and "segundo_abrio" not in res
    assert res["primero_sigue"] is True
    if os.name == "nt":
        assert res["candados"] == ["lockfile"] and res["lockfile_borrable"] is False


def test_con_espera_el_segundo_entra_cuando_cierra_el_primero(tmp_path):
    cfg = _cfg(tmp_path, identity_wait_s=60)
    listo = threading.Event()
    marcas = {}

    def primero():
        with TalosBrowser(cfg) as nav:
            with nav.context("c02b"):
                listo.set()
                time.sleep(1.0)
            marcas["cerro"] = time.monotonic()

    h = threading.Thread(target=primero)
    h.start()
    listo.wait(60)
    with TalosBrowser(cfg) as nav:
        with nav.context("c02b") as ctx:
            marcas["abrio"] = time.monotonic()
            ctx.new_page()
    h.join(60)
    assert marcas["abrio"] > marcas["cerro"]


# ---- 10 ----------------------------------------------------------------------------------------------------------
def test_block_resources_cubre_pestanas_y_popups_y_cuenta(tmp_path):
    with _servidor() as (base, hits, _v):
        with TalosBrowser(_cfg(tmp_path, block_resources=("image",))) as nav:
            with nav.context("c10") as ctx:
                p = ctx.new_page()
                p.goto(base + "/abre")
                with ctx.expect_page() as info:
                    p.click("#a")
                pop = info.value
                pop.wait_for_load_state("load")
                otra = ctx.new_page()
                otra.goto(base + "/pagina", wait_until="load")
                assert otra.inner_text("#dato") == "dato"
                cuenta = nav.blocked_resources(ctx)
    assert hits["/logo.png"] == 0                                     # ni el popup ni la otra pestaña la pidieron
    assert cuenta == {"image": 2}


def test_block_resources_por_contexto_vacio_desactiva(tmp_path):
    with _servidor() as (base, hits, _v):
        with TalosBrowser(_cfg(tmp_path, block_resources=("image",))) as nav:
            with nav.context("c10b", block_resources=()) as ctx:
                ctx.new_page().goto(base + "/pagina", wait_until="load")
                assert nav.blocked_resources(ctx) == {}
    assert hits["/logo.png"] == 1


def test_route_desactiva_la_cache_http_medido(tmp_path):
    # Medición que respalda el aviso de Config.block_resources: con la ruta, el css cacheable se pide en CADA carga.
    # Mide la caché NATIVA de Chromium, así que la inyectada (encendida por defecto) va apagada.
    resultados = {}
    with _servidor() as (base, hits, _v):
        for etiqueta, tipos in (("sin_ruta", ()), ("con_ruta", ("image",))):
            hits.clear()
            with TalosBrowser(_cfg(tmp_path / etiqueta, block_resources=tipos, resource_cache=None)) as nav:
                with nav.context("cache") as ctx:
                    p = ctx.new_page()
                    for _ in range(3):
                        p.goto(base + "/pagina", wait_until="load")
            resultados[etiqueta] = hits["/s.css"]
    # Con patchright el contexto ya lleva una ruta PROPIA que intercepta todo (inyecta su script): la caché HTTP está
    # apagada también "sin ruta" de Talos (medido), así que el aviso de block_resources no añade nada allí.
    from talos import browser as _B
    sin_ruta = 3 if _B._STEALTH_DRIVER == "patchright" else 1
    assert resultados == {"sin_ruta": sin_ruta, "con_ruta": 3}


def test_cache_inyectada_por_defecto_sirve_las_visitas_siguientes(tmp_path):
    # Por defecto (resource_cache=True, "always") el css cacheable sale de la caché inyectada desde la segunda visita,
    # también con block_resources (cuya ruta deja a Chromium sin su caché HTTP). Entre goto y goto hay un paso: con dos
    # goto seguidos sin nada en medio, el oyente que guarda lee el cuerpo cuando Chromium ya lo soltó (docs/GUIA.md).
    for etiqueta, tipos in (("sin_ruta", ()), ("con_ruta", ("image",))):
        with _servidor() as (base, hits, _v):
            with TalosBrowser(_cfg(tmp_path / etiqueta, block_resources=tipos)) as nav:
                with nav.context("cache") as ctx:
                    p = ctx.new_page()
                    for _ in range(3):
                        p.goto(base + "/pagina", wait_until="load")
                        assert p.inner_text("#dato") == "dato"
            assert hits["/s.css"] == 1, etiqueta


def test_ruta_de_pagina_con_continue_esconde_la_peticion_al_contexto(tmp_path):
    # Por qué el runner, con page_hook, registra el bloqueador también en la página DESPUÉS del hook: un hook que
    # llama continue_() (el WriteGuard lo hacía; hoy usa fallback(), tests/test_testing_writeguard.py).
    with _servidor() as (base, hits, _v):
        with TalosBrowser(_cfg(tmp_path, block_resources=("image",))) as nav:
            with nav.context("prec") as ctx:
                p = ctx.new_page()
                p.route("**/*", lambda r: r.continue_())              # hook de página que va directo a la red
                p.goto(base + "/pagina", wait_until="load")
                pedidas_solo_contexto = hits["/logo.png"]
                p.route("**/*", ctx.talos_resource_blocker)           # lo que hace el runner con page_hook
                p.goto(base + "/pagina?2", wait_until="load")
                pedidas_con_pagina = hits["/logo.png"] - pedidas_solo_contexto
                cuenta = nav.blocked_resources(ctx)
    assert pedidas_solo_contexto == 1 and pedidas_con_pagina == 0
    assert cuenta == {"image": 1}
