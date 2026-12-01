"""``Config.host_gate`` con Chromium REAL y el runner de recetas contra un servidor local (127.0.0.1, puerto libre).

La página pide su dato por XHR (``/api/datos``) y muestra lo que llegue, también el cuerpo de un 403. Sin alto, la
corrida sale ``ok`` con "bloqueado" como dato (el problema del caso 07). Con alto: la corrida sale bloqueada y no ok
(RN-02), la siguiente espera el alto ANTES de navegar (el servidor no recibe nada durante el alto) y reanuda con una
sola prueba; un 403 de una imagen (adorno) frena pero no invalida el dato."""
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import Talos
from talos.config import Config, Headless
from talos.hostgate import HostGate
from talos.recipe import Field, Recipe, Step


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return bool(p.chromium.executable_path)
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")

_PAGINA = """<!doctype html><html><body><h1>item</h1><img src="/logo.png"><span id="v"></span>
<script>fetch('/api/datos?q=%s').then(function(r){return r.text()}).then(function(t){
document.getElementById('v').textContent=t})</script></body></html>"""


@contextmanager
def _servidor(estado):
    log = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            log.append((time.time(), self.path))
            if self.path.startswith("/api/datos"):
                q = self.path.rsplit("=", 1)[-1]
                code, cuerpo = (403, b"bloqueado") if estado["api"] == 403 else (200, f"DATO-{q}".encode())
                tipo = "text/plain"
            elif self.path == "/logo.png":
                code, cuerpo, tipo = estado["logo"], b"\x89PNG", "image/png"
            elif self.path.startswith("/item/"):
                code, cuerpo, tipo = 200, (_PAGINA % self.path.rsplit("/", 1)[-1]).encode(), "text/html"
            else:
                code, cuerpo, tipo = 404, b"", "text/plain"
            self.send_response(code)
            self.send_header("Content-Type", tipo)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", log
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)


def _talos(tmp_path, gate):
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=15000, host_gate=gate)
    t = Talos(config=cfg)
    t.capture_evidence = False
    return t


def _receta(base):
    return Recipe(name="freno", start_url=base + "/item/{query}", identity="freno",
                  steps=[Step(action="goto", url=base + "/item/{query}"),
                         Step(action="wait", wait_for="#v:not(:empty)")],
                  fields=[Field(name="v", selector="#v")])


def test_chromium_real_alto_apagado_es_identico_y_el_403_sale_como_dato(tmp_path):
    estado = {"api": 403, "logo": 200}
    with _servidor(estado) as (base, _):
        r = _talos(tmp_path, False).run_recipe(_receta(base), "q1")
    assert r.ok and r.data["v"] == "bloqueado"            # el problema que el alto corrige (comportamiento previo)
    assert r.blocked is None and r.retry_after_s is None and "host_gate" not in r.meta


def test_chromium_real_freno_de_datos_bloquea_la_corrida_y_la_siguiente_espera_el_alto(tmp_path):
    # alto de 6 s: entre el freno y el primer goto de la corrida 2 pasan ~2,5 s (cerrar la 1, abrir Chromium); con
    # 2 s la corrida 2 llegaba tarde con la máquina cargada (waits=0) y con 4 s esperaba solo 1,2–1,6 s
    gate = HostGate(base_s=6.0, jitter_s=0.0, forbidden="always", poll_s=0.05)
    estado = {"api": 403, "logo": 200}
    with _servidor(estado) as (base, log):
        t = _talos(tmp_path, gate)
        r1 = t.run_recipe(_receta(base), "q1")
        assert not r1.ok and r1.blocked and r1.blocked["data_resource"] is True, (r1.ok, r1.blocked, r1.error)
        assert r1.blocked["status"] == 403 and r1.blocked["group"] == "127.0.0.1"
        assert "frenado por el servidor" in r1.error and r1.retry_after_s is not None
        hasta = r1.blocked["until"]
        n1 = len(log)
        estado["api"] = 200                                # el servidor ya atendería: igual se espera el alto
        t0 = time.monotonic()
        r2 = t.run_recipe(_receta(base), "q2")
        dur2 = time.monotonic() - t0
    primera_r2 = log[n1][0]
    print(f"\n[hostgate real] corrida 1 bloqueada; corrida 2 esperó el alto: primera petición "
          f"{primera_r2 - hasta:+.3f} s respecto del fin del alto, {dur2:.1f} s, stats {gate.stats}")
    assert primera_r2 >= hasta - 0.05                      # nada salió hacia el grupo durante el alto
    assert r2.ok and r2.data["v"] == "DATO-q2" and r2.blocked is None, (r2.error, r2.blocked)
    assert gate.stats["probes"] >= 1 and gate.stats["waits"] >= 1


def test_chromium_real_403_de_adorno_frena_pero_no_invalida_el_dato(tmp_path):
    gate = HostGate(base_s=1.0, jitter_s=0.0, forbidden="always")
    estado = {"api": 200, "logo": 403}
    with _servidor(estado) as (base, _):
        r = _talos(tmp_path, gate).run_recipe(_receta(base), "q3")
    assert r.ok and r.data["v"] == "DATO-q3", (r.error, r.blocked)
    assert r.blocked is not None and r.blocked["data_resource"] is False and r.blocked["status"] == 403
