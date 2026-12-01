"""``AsyncTalos`` con Chromium REAL contra un servidor local (127.0.0.1, puerto libre).

El dato lo escribe un ``<script>`` de la página: solo un navegador lo ve (la vía HTTP sin navegador no corre JS), así
que un ``RunResult`` con el dato prueba que Chromium corrió. Antes y después se cuentan hilos y procesos hijos
(Chromium y el driver node): tras ``aclose`` no debe quedar nada vivo, con ``reuse_driver`` apagado y encendido.
"""
import asyncio
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import Talos
from talos.aio import AsyncTalos
from talos.config import Config, Headless
from talos.recipe import Field, Recipe, Step

psutil = pytest.importorskip("psutil")


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return bool(p.chromium.executable_path)
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")

_PAGINA = """<!doctype html><html><body><h1>item</h1><span id="v"></span>
<script>setTimeout(function(){document.getElementById('v').textContent='VAL-%s'}, 50)</script></body></html>"""


@contextmanager
def _servidor():
    vistos = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = self.path.rsplit("/", 1)[-1]
            vistos.append(q)
            cuerpo = (_PAGINA % q).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", vistos
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)


def _hijos() -> set:
    try:
        return {p.pid for p in psutil.Process().children(recursive=True) if p.is_running()}
    except Exception:  # noqa: BLE001
        return set()


def _esperar_sin_hijos_nuevos(antes: set, plazo: float = 15.0) -> set:
    fin = time.monotonic() + plazo
    while time.monotonic() < fin:
        nuevos = _hijos() - antes
        if not nuevos:
            return set()
        time.sleep(0.2)
    return _hijos() - antes


@pytest.mark.parametrize("reuse_driver", [False, True])
def test_chromium_real_cuatro_items_orden_perfiles_y_nada_vivo_al_cerrar(tmp_path, reuse_driver):
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=15000,
                 reuse_driver=reuse_driver)

    def make_talos():
        t = Talos(config=cfg)
        t.capture_evidence = False
        return t

    hilos_antes = threading.active_count()
    hijos_antes = _hijos()
    with _servidor() as (base, vistos):
        receta = Recipe(name="aio", start_url=base + "/item/{query}", identity="aio",
                        steps=[Step(action="goto", url=base + "/item/{query}"),
                               Step(action="wait", wait_for="#v:not(:empty)")],
                        fields=[Field(name="v", selector="#v")])
        qs = ["a1", "b2", "c3", "d4"]

        async def main():
            async with AsyncTalos(make_talos, max_workers=2, item_budget_s=90) as at:
                out = [r async for r in at.run_many(receta, qs)]
                uno = await at.run_recipe(receta, "e5")
                return out, uno, at
        t0 = time.monotonic()
        out, uno, at = asyncio.run(main())
        dur = time.monotonic() - t0
    assert [r.query for r in out] == qs
    for r in out + [uno]:
        assert r.ok, (r.query, r.error)
        assert r.data["v"] == f"VAL-{r.query}", r.data               # lo escribió el JS: corrió Chromium
    assert len(at.threads) == 2 and all(not h.is_alive() for h in at.threads)
    perfiles = sorted(p.name for p in (tmp_path / "perfiles").iterdir() if p.is_dir())
    assert "aio" in perfiles and "aio#w1" in perfiles                  # un perfil por hilo
    assert not _esperar_sin_hijos_nuevos(hijos_antes), "quedó un Chromium o un driver vivo"
    fin = time.monotonic() + 5
    while threading.active_count() > hilos_antes and time.monotonic() < fin:
        time.sleep(0.05)
    assert threading.active_count() <= hilos_antes, [t.name for t in threading.enumerate()]
    print(f"\n[aio real reuse_driver={reuse_driver}] 5 items, 2 hilos: {dur:.1f}s")


def test_con_browser_model_driver_tras_aclose_solo_queda_el_driver_del_proceso(tmp_path):
    # El driver de browser_model="driver" es de TODO el proceso (talos.puente): aclose no lo cierra (otros
    # TalosBrowser/AsyncTalos del proceso lo usan). Tras aclose no queda ningún Chromium, solo ese node; tras
    # shutdown_bridge() no queda nada.
    from talos import puente as P
    P.shutdown_bridge()
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=15000, browser_model="driver")

    def make_talos():
        t = Talos(config=cfg)
        t.capture_evidence = False
        return t
    hilos_antes = threading.active_count()
    hijos_antes = _hijos()
    try:
        with _servidor() as (base, _vistos):
            receta = Recipe(name="aio", start_url=base + "/item/{query}", identity="aio",
                            steps=[Step(action="goto", url=base + "/item/{query}"),
                                   Step(action="wait", wait_for="#v:not(:empty)")],
                            fields=[Field(name="v", selector="#v")])

            async def main():
                async with AsyncTalos(make_talos, max_workers=2, item_budget_s=90) as at:
                    return [r async for r in at.run_many(receta, ["a1", "b2"])]
            out = asyncio.run(main())
        assert all(r.ok and r.data["v"] == f"VAL-{r.query}" for r in out), [(r.query, r.error) for r in out]
        fin = time.monotonic() + 15
        while _hijos() - hijos_antes - {P.get_bridge().driver_pid()} and time.monotonic() < fin:
            time.sleep(0.2)
        assert _hijos() - hijos_antes == {P.get_bridge().driver_pid()}       # sin Chromium: solo el node
    finally:
        P.shutdown_bridge()
    assert not _esperar_sin_hijos_nuevos(hijos_antes), "quedó un Chromium o un driver vivo"
    fin = time.monotonic() + 5
    while threading.active_count() > hilos_antes and time.monotonic() < fin:
        time.sleep(0.05)
    assert threading.active_count() <= hilos_antes, [t.name for t in threading.enumerate()]


def test_chromium_real_lecturas_concurrentes_por_navegador_con_perfiles_distintos(tmp_path):
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=15000)
    hijos_antes = _hijos()
    with _servidor() as (base, _):
        async def main():
            async with AsyncTalos(lambda: Talos(config=cfg), max_workers=3) as at:
                return await asyncio.gather(*(at.read(f"{base}/item/r{i}", prefer_http=False,
                                                      wait_for="#v:not(:empty)") for i in range(3)))
        out = asyncio.run(main())
    for i, r in enumerate(out):
        assert r.ok, r.error
        assert f"VAL-r{i}" in (r.markdown or ""), r.markdown
    perfiles = sorted(p.name for p in (tmp_path / "perfiles").iterdir() if p.is_dir())
    assert "default" in perfiles and len([p for p in perfiles if p.startswith("default")]) >= 2
    assert not _esperar_sin_hijos_nuevos(hijos_antes), "quedó un Chromium o un driver vivo"


def test_chromium_real_cancelar_en_vuelo_con_tope_no_deja_chromium(tmp_path):
    """Un ítem en vuelo cancelado sigue en su hilo hasta el tope de la receta (``item_budget_s``): el watchdog del
    runner mata SU Chromium y el hilo queda libre; al cerrar no queda nada."""
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=60000)
    hijos_antes = _hijos()
    with _servidor() as (base, _):
        receta = Recipe(name="cuelga", start_url=base + "/item/{query}", identity="cuelga",
                        steps=[Step(action="goto", url=base + "/item/{query}"),
                               Step(action="wait", wait_for="#nunca-existe")],
                        fields=[Field(name="v", selector="#v")])

        async def main():
            at = AsyncTalos(lambda: Talos(config=cfg), max_workers=1, item_budget_s=6)
            t = asyncio.ensure_future(at.run_recipe(receta, "x"))
            await asyncio.sleep(3)
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
            t0 = time.monotonic()
            await at.aclose()                                        # espera al ítem en vuelo, acotado por el tope
            return time.monotonic() - t0, at
        espera, at = asyncio.run(main())
    assert espera < 45, espera
    assert all(not h.is_alive() for h in at.threads)
    assert not _esperar_sin_hijos_nuevos(hijos_antes), "quedó un Chromium o un driver vivo"
