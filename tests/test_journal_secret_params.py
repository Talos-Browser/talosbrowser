"""``Config.secret_params`` también tapa el diario y su checkpoint en disco."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import Config, RecipeRunner, Talos
from talos.journal import Journal
from talos.recipe import Recipe

SECRETO = "tok-sintetico-7Qz91"
PAGINA = b"<html><body><input id='tok' type='text' maxlength='3'></body></html>"


@pytest.fixture(scope="module")
def sitio():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(PAGINA)))
            self.end_headers()
            self.wfile.write(PAGINA)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def test_journal_record_tapa_los_secretos():
    j = Journal("r", secretos=[SECRETO])
    j.record(0, "fill", "failed", error=f"expect no se cumplió: value='tok' != '{SECRETO}'",
             url=f"https://e.test/?t={SECRETO}")
    assert SECRETO not in j.to_json()
    assert "censurado" in j.records[0].error


def test_secret_params_no_llega_al_diario_ni_al_checkpoint(sitio, tmp_path):
    # El campo trunca a 3 letras: el expect falla y su mensaje ecoa el valor esperado (el secreto).
    r = Recipe("s", start_url=sitio, params=["token"])
    r.goto().fill("Token", "{token}", selector="#tok",
                  expect={"kind": "value", "sel": "#tok", "eq": "{token}"})
    cfg = Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", min_delay_ms=0, max_delay_ms=0,
                 secret_params=("token",))
    ck = tmp_path / "ck.json"
    res = RecipeRunner(Talos(config=cfg, capture_evidence=False)).run(
        r, "q", params={"token": SECRETO}, checkpoint_path=str(ck))
    assert not res.ok
    assert SECRETO not in (res.error or "")
    assert SECRETO not in res.journal.to_json()
    texto = ck.read_text(encoding="utf-8")
    assert SECRETO not in texto
    assert any(rec["status"] == "failed" for rec in json.loads(texto)["records"])
