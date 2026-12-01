"""``Field.frame`` y la huella de los campos de punta a punta con el runner (Chromium real, servidor local sintético):
aprende en el sitio v1, lo halla en el v2 por la huella, el estado aprendido se guarda y se superpone, y ``talos record``
graba el campo de un iframe. Va aparte de ``test_field_fingerprint.py`` porque aquel mantiene una instancia síncrona de
Playwright abierta todo el módulo."""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talos import Talos, learned
from talos.config import Config, Headless
from talos.recipe import Field, Recipe

V1 = """<body><h1>Consulta</h1><table class="ficha">
<tr><th>Estado</th><td id="est" class="estado">VIGENTE</td></tr>
<tr><th>Saldo</th><td id="sal" class="saldo">1.250</td></tr>
<tr><th>Fecha de corte</th><td id="fec" class="fecha">2026-01-05</td></tr></table>
<a id="doc" class="pdf" href="/cert/77">Descargar</a></body>"""
# ids y ETIQUETAS cambiados (las clases se conservan): el selector cacheado muere y el clave-valor no encuentra la etiqueta
V2_TEXTOS = """<body><h1>Consulta</h1><table class="ficha">
<tr><th>Situación jurídica</th><td id="q1" class="estado">SUSPENDIDO</td></tr>
<tr><th>Valor adeudado</th><td id="q2" class="saldo">9.900</td></tr>
<tr><th>Corte</th><td id="q3" class="fecha">2026-02-07</td></tr></table>
<a id="d2" class="pdf" href="/cert/88">Bajar</a></body>"""
# ids y CLASES cambiados (las etiquetas se conservan)
V2_IDS = (V1.replace("VIGENTE", "SUSPENDIDO").replace("1.250", "9.900").replace("2026-01-05", "2026-02-07")
          .replace('id="est" class="estado"', 'id="a1" class="x1"').replace('id="sal" class="saldo"', 'id="a2" class="x2"')
          .replace('id="fec" class="fecha"', 'id="a3" class="x3"').replace('id="doc" class="pdf"', 'id="a4" class="x4"')
          .replace("/cert/77", "/cert/88"))
# todo cambiado (id, clases y etiquetas): la huella no llega al umbral y se abstiene
V3_TODO = """<body><h1>Consulta</h1><table class="ficha">
<tr><th>Situación jurídica</th><td id="q1" class="a">SUSPENDIDO</td></tr>
<tr><th>Valor adeudado</th><td id="q2" class="b">9.900</td></tr>
<tr><th>Corte</th><td id="q3" class="c">2026-02-07</td></tr></table></body>"""
GEMELOS = """<body><section><span class="v">AAA</span></section><section><span class="v">BBB</span></section></body>"""


def _campos():
    return [Field("estado", selector="#est"), Field("saldo", selector="#sal"), Field("fecha", selector="#fec"),
            Field("doc", selector="#doc", attr="href")]


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))


def test_record_de_un_campo_dentro_de_un_iframe_de_punta_a_punta(tmp_path):
    from portales_agente import clasificar, servir
    from talos.record import record
    with servir() as sitio:
        cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "evidencia")

        def guion(page):
            marco = page.frame_locator("#marco")
            marco.locator("#documento").click()
            page.keyboard.type("1001")
            page.keyboard.press("Tab")
            marco.locator("#consultar").click()
            marco.locator(".estado").wait_for()
            marco.locator(".estado").click(modifiers=["Alt"])
            page.wait_for_timeout(600)

        receta = record(sitio.url("iframe"), "g", config=cfg, on_ready=guion)
        assert [f.frame for f in receta.fields] == ["#marco"], [(f.name, f.selector, f.frame) for f in receta.fields]
        for s in receta.steps:
            if s.action == "fill":
                s.value = "{documento}"
        res = Talos(config=cfg, capture_evidence=False).run_recipe(receta, query="1002", params={"documento": "1002"})
        assert res.ok and clasificar(res.data, "iframe", "1002") == "correcto", res.data


# ---------------------------------------------------------------- de punta a punta con el runner y lo aprendido
@pytest.fixture
def sitio():
    estado = {"html": V1.replace("<body>", "<body><form onsubmit='return false'><input id='q'></form>", 1)}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            cuerpo = estado["html"].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    estado["url"] = f"http://127.0.0.1:{srv.server_address[1]}/"
    yield estado
    srv.shutdown()
    srv.server_close()


def _receta(url):
    r = Recipe("ficha", start_url=url, identity="cuenta_a").goto(url)
    for f in _campos():
        r.fields.append(f)
    return r


def _cfg(tmp_path, **kw):
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                  min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=8000, **kw)


def test_runner_aprende_y_luego_halla_por_la_huella_y_la_receta_del_llamador_queda_intacta(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_fingerprint=True))
    receta = _receta(sitio["url"])
    r1 = t.run_recipe(receta, query="1")
    assert r1.ok and r1.data["estado"] == "VIGENTE"
    assert all(f.fingerprint for f in r1.updated_recipe.fields) and not any(f.fingerprint for f in receta.fields)
    sitio["html"] = V2_TEXTOS
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.data == {"estado": "SUSPENDIDO", "saldo": "9.900", "fecha": "2026-02-07", "doc": "/cert/88"}, (r2.error, r2.data)
    assert set(r2.meta["field_rungs"].values()) == {"fingerprint"}
    sitio["html"] = V3_TODO                            # ya no hay ganadora clara: None, no un dato inventado
    r3 = t.run_recipe(r1.updated_recipe, query="1")
    assert not any(r3.data.get(k) for k in ("estado", "saldo", "fecha"))


def test_runner_flag_apagado_no_aprende_ni_halla(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_fingerprint=False))
    r1 = t.run_recipe(_receta(sitio["url"]), query="1")
    assert r1.ok and not any(f.fingerprint for f in r1.updated_recipe.fields)
    assert "fingerprint" not in json.dumps([f.to_dict() for f in r1.updated_recipe.fields])
    sitio["html"] = V2_TEXTOS
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert not any(r2.data.get(k) for k in ("estado", "saldo", "fecha"))


def test_lo_aprendido_guarda_y_superpone_la_huella_de_los_campos(sitio, tmp_path):
    cfg = _cfg(tmp_path, heal_fingerprint=True, learned_state="identity")
    t = Talos(config=cfg)
    receta = _receta(sitio["url"])
    r1 = t.run_recipe(receta, query="1")
    assert r1.ok
    d = learned.store_dir(cfg, "cuenta_a")
    archivos = sorted(d.glob("*.json"))
    assert len(archivos) == 1
    assert "fingerprint" in archivos[0].read_text(encoding="utf-8")
    sitio["html"] = V2_TEXTOS
    # receta NUEVA del archivo (sin huellas): el almacén se las superpone y lo halla por la huella
    r2 = Talos(config=cfg).run_recipe(_receta(sitio["url"]), query="1")
    assert r2.data["estado"] == "SUSPENDIDO" and set(r2.meta["field_rungs"].values()) == {"fingerprint"}, (r2.error, r2.data)


