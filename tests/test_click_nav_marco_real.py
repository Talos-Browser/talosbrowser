"""Un CLICK DENTRO de un iframe que lo hace navegar espera el documento nuevo del iframe (Chromium REAL, servidor local).

``click()`` de Playwright no espera la navegación de un iframe: con un servidor que tardaba en responder, la escalera
leía el documento viejo del iframe y el dato quedaba en None (lo halló el banco del agente, ``bench/agente_receta.py``,
portal ``iframe``: 2 de 30 corridas con la máquina cargada; con 0,8 s de retraso en el servidor, 8 de 8).
``Config.wait_frame_navigation=False`` deja el comportamiento de antes."""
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

_PORTAL = ('<!doctype html><html><body><h1>Portal</h1><iframe id="marco" src="/marco?lento=%s&modo=%s"></iframe>'
           '</body></html>')
_FORM = ('<form method="get" action="/marco"><input type="hidden" name="lento" value="%(lento)s">'
         '<input type="hidden" name="modo" value="%(modo)s"><input id="documento" name="documento">'
         '<button id="consultar" type="submit">Consultar</button></form>')
_SPA = ("<input id=\"documento\"><button id=\"consultar\" type=\"button\" onclick=\"document.getElementById('r')"
        ".innerHTML='Estado: <b class=estado>VIGENTE</b>'\">Consultar</button><p id=\"r\"></p>")


@contextmanager
def _servidor():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _html(self, cuerpo: str):
            b = cuerpo.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            lento, modo = q.get("lento", "0"), q.get("modo", "form")
            if u.path == "/":
                self._html(_PORTAL % (lento, modo))
            elif u.path == "/marco":
                if modo == "spa":
                    self._html(f"<!doctype html><html><body>{_SPA}</body></html>")
                    return
                res = ""
                if q.get("documento"):
                    time.sleep(int(lento) / 1000)                 # el servidor tarda en responder la consulta
                    res = '<p>Estado: <b class="estado">VIGENTE</b></p>'
                self._html("<!doctype html><html><body>" + _FORM % {"lento": lento, "modo": modo} + res
                           + "</body></html>")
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
    cfg_kw.setdefault("nav_timeout_ms", 15000)
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, **cfg_kw)
    t = Talos(config=cfg)
    t.capture_evidence = False
    r = Recipe(name="clic_marco", start_url=url, identity="clic_marco",
               steps=[Step(action="goto", url=url),
                      Step(action="fill", target="Documento", selector="#documento", value="1001", frame="#marco"),
                      Step(action="click", target="Consultar", selector="#consultar", frame="#marco")],
               fields=[Field(name="estado", selector="b.estado", frame="#marco")])
    t0 = time.monotonic()
    res = t.run_recipe(r, "q")
    return res, time.monotonic() - t0


@pytest.mark.parametrize("espera, esperado", [(True, "VIGENTE"), (False, None)])
def test_iframe_con_servidor_lento(tmp_path, espera, esperado):
    # False: la escalera lee el iframe antes de que llegue su documento nuevo (como antes; RN-02: None, no inventado)
    with _servidor() as base:
        res, _ = _correr(tmp_path, f"{base}/?lento=1500", wait_frame_navigation=espera)
    assert res.ok, res.error
    assert res.data["estado"] == esperado


def test_clic_en_un_iframe_que_no_navega_no_espera_el_timeout(tmp_path):
    # el iframe solo cambia su DOM: espera la gracia corta y sigue. Lo que se vigila es no esperar el timeout de
    # navegación entero: con uno de 60 s, el tope de 30 deja sitio al arranque de Chromium con la máquina cargada
    # (con 15 s y un tope de 10, Linux 3.11 con cuatro suites a la vez tardó 12 s sin esperarlo)
    with _servidor() as base:
        res, dur = _correr(tmp_path, f"{base}/?modo=spa", nav_timeout_ms=60000)
    assert res.ok and res.data["estado"] == "VIGENTE", res.error
    assert dur < 30, dur


def test_iframe_lento_con_el_driver_compartido(tmp_path):
    # browser_model="driver": los oyentes, el iframe del paso y la espera pasan por el puente (talos/puente.py)
    from talos import puente as P
    try:
        with _servidor() as base:
            res, _ = _correr(tmp_path, f"{base}/?lento=1500", browser_model="driver")
    finally:
        P.shutdown_bridge()
    assert res.ok and res.data["estado"] == "VIGENTE", res.error


class _Guion:
    """Modelo guionizado del agente indexado: llena el campo, pulsa «Consultar» y dice que llegó con la cita."""

    def __init__(self):
        self.llamadas = 0

    @staticmethod
    def _n(content: str, rol: str, fragmento: str = "") -> int:
        import re
        for m in re.finditer(r"^\[(\d+)\] (.+)$", content, re.M):
            if m.group(2).startswith(rol) and fragmento in m.group(2):
                return int(m.group(1))
        raise AssertionError(f"no hay [{rol} {fragmento}] en el prompt:\n{content}")

    def extract(self, content, schema, instruction=None):
        from talos.agent import IndexedDecision
        self.llamadas += 1
        if self.llamadas == 1:
            return IndexedDecision(thought="t", action="fill", index=self._n(content, "campo"), value="1001")
        if self.llamadas == 2:
            return IndexedDecision(thought="t", action="click", index=self._n(content, "botón", "Consultar"))
        return IndexedDecision(thought="t", action="arrived", answer="VIGENTE", quote="Estado: VIGENTE")


@pytest.mark.parametrize("espera, esperado", [(True, "VIGENTE"), (False, None)])
def test_agente_indexado_espera_el_iframe_con_servidor_lento(espera, esperado):
    # El agente explorador tenía la misma carrera que la reproducción: tras el clic DENTRO del iframe la observación
    # siguiente leía el documento viejo y la cita no estaba (respuesta None). Con la espera, la cita se verifica.
    from playwright.sync_api import sync_playwright

    from talos.agent import _drive
    with _servidor() as base, sync_playwright() as pw:
        b = pw.chromium.launch()
        try:
            page = b.new_page()
            page.goto(f"{base}/?lento=1500")
            page.frame_locator("#marco").locator("#consultar").wait_for()
            transcript, outcome = [], {}
            _, note, _ = _drive(page, _Guion(), "estado del documento", params={}, allow_mutation=False, max_steps=6,
                                transcript=transcript, indexed=True, outcome=outcome, wait_frames=espera)
        finally:
            b.close()
    assert note == "arrived"
    assert outcome["answer"] == esperado
