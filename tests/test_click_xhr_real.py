"""Un CLICK que dispara un fetch espera su respuesta antes de leer (Chromium REAL, servidor local).

``click()`` de Playwright no espera las peticiones que el clic dispara: en una SPA la escalera leía el DOM antes de que
llegara la respuesta y el dato quedaba en None. Lo halló el banco del agente (``bench/agente_receta.py``, portal
``spa``): las recetas de qwen no traían un ``wait`` explícito y daban 0 de 3; las de mimo, con ``wait networkidle``,
pasaban. ``Config.wait_click_xhr=False`` deja el comportamiento de antes."""
import json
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

# modo=uno: un fetch; modo=dos: un fetch que trae un turno y otro que trae el dato; modo=nada: el clic solo pinta
_SPA = """<!doctype html><html><body><input id="doc"><button id="go" type="button">Consultar</button><div id="res"></div>
<script>
const q = new URLSearchParams(location.search), lento = q.get('lento') || '0', modo = q.get('modo') || 'uno';
const pinta = e => { document.getElementById('res').innerHTML = '<p>Estado: <b class="estado">' + e + '</b></p>'; };
document.getElementById('go').onclick = () => {
  const d = document.getElementById('doc').value;
  if (modo === 'nada') { pinta('LOCAL'); return; }
  setTimeout(() => {
    fetch('/api?lento=' + lento + '&doc=' + d).then(r => r.json()).then(j => {
      if (modo === 'dos') return fetch('/api?lento=' + lento + '&turno=' + j.turno).then(r => r.json()).then(k => pinta(k.estado));
      pinta(j.estado);
    });
  }, 300);   // como el portal spa del banco: un debounce antes del fetch
};
</script></body></html>"""


@contextmanager
def _servidor():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _enviar(self, cuerpo: str, tipo: str):
            b = cuerpo.encode()
            self.send_response(200)
            self.send_header("Content-Type", tipo)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if u.path == "/":
                self._enviar(_SPA, "text/html; charset=utf-8")
            elif u.path == "/api":
                time.sleep(int(q.get("lento", "0")) / 1000)     # el servidor tarda en responder la consulta
                self._enviar(json.dumps({"estado": "VIGENTE", "turno": "t1"}), "application/json")
            else:
                self.send_error(404)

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


def _correr(tmp_path, url: str, **cfg_kw):
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=15000, **cfg_kw)
    t = Talos(config=cfg)
    t.capture_evidence = False
    r = Recipe(name="clic_xhr", start_url=url, identity="clic_xhr",
               steps=[Step(action="goto", url=url),
                      Step(action="fill", target="Documento", selector="#doc", value="1001"),
                      Step(action="click", target="Consultar", selector="#go")],
               fields=[Field(name="estado", selector="b.estado")])
    t0 = time.monotonic()
    res = t.run_recipe(r, "q")
    return res, time.monotonic() - t0


@pytest.mark.parametrize("espera, esperado", [(True, "VIGENTE"), (False, None)])
def test_fetch_lento_tras_el_clic(tmp_path, espera, esperado):
    # False: la escalera lee antes de que llegue la respuesta (como antes; RN-02: None, no inventado)
    with _servidor() as base:
        res, _ = _correr(tmp_path, f"{base}/?lento=1500", wait_click_xhr=espera)
    assert res.ok, res.error
    assert res.data["estado"] == esperado


def test_dos_fetch_encadenados(tmp_path):
    with _servidor() as base:
        res, _ = _correr(tmp_path, f"{base}/?lento=600&modo=dos")
    assert res.ok and res.data["estado"] == "VIGENTE", (res.data, res.error)


def test_clic_sin_peticion_no_espera_el_tope(tmp_path):
    with _servidor() as base:
        res, dur = _correr(tmp_path, f"{base}/?modo=nada")
    assert res.ok and res.data["estado"] == "LOCAL", res.error
    assert dur < 10, dur
