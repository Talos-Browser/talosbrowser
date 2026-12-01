"""Con Chromium real: una página de error del servidor no es un dato (servidor local, 127.0.0.1)."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import Talos
from talos.config import Config, Headless
from talos.recipe import Field, Recipe


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@pytest.fixture
def sitio():
    estados = {"/ok": 200, "/e500": 500, "/e503": 503, "/e403": 403, "/e404": 404, "/reto": 503}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            st = estados.get(self.path.split("?")[0], 404)
            if self.path.startswith("/reto"):     # el desafío de un WAF: 503 con un enlace que lleva al dato
                cuerpo = b"<html><body><h1>Un momento</h1><a id='seguir' href='/ok'>Continuar</a></body></html>"
            else:
                cuerpo = (f"<html><body><h1>{'Registro 123' if st == 200 else 'Error del servidor'}</h1>"
                          "</body></html>").encode()
            self.send_response(st)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _correr(tmp_path, url, *, receta=None, **cfg):
    # nav_timeout_ms el de defecto (30 s): con 8 s, en Linux 3.13 con la máquina saturada el goto venció; el error
    # («Timeout … navigating to …/e503») pasaba por «503» y faltaba http_status. Las pruebas miden «HTTP 503».
    c = Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
               min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=30_000, **cfg)
    r = receta or Recipe("consulta", start_url=url, identity="cuenta_a").goto(url)
    r.fields.append(Field("titulo", selector="h1", optional=False))
    return Talos(config=c).run_recipe(r, "123")


@pytest.mark.parametrize("ruta,status", [("/e500", 500), ("/e503", 503), ("/e403", 403)])
def test_pagina_de_error_del_servidor_no_es_exito(sitio, tmp_path, ruta, status):
    res = _correr(tmp_path, sitio + ruta)
    assert res.ok is False and f"HTTP {status}" in (res.error or ""), res.error
    assert res.meta.get("http_status") == status


def test_pagina_200_sigue_siendo_exito(sitio, tmp_path):
    res = _correr(tmp_path, sitio + "/ok")
    assert res.ok is True and res.data == {"titulo": "Registro 123"}


def test_404_sigue_como_antes(sitio, tmp_path):
    """Un 404 puede ser el «no existe» legítimo del portal: no se trata como fallo del servidor."""
    res = _correr(tmp_path, sitio + "/e404")
    assert res.ok is True and res.data == {"titulo": "Error del servidor"}      # el comportamiento previo, sin cambios


def test_apagado_es_como_antes(sitio, tmp_path):
    res = _correr(tmp_path, sitio + "/e500", fail_on_http_error=False)
    assert res.ok is True and res.data == {"titulo": "Error del servidor"}


def test_receta_con_freno_declarado_pasa_el_desafio_y_lee_el_dato(sitio, tmp_path):
    """Con ``blocked_when`` (o login, captcha o relevo) declarado, el 503 del desafío no corta el goto: la receta lo
    pasa y el documento final (200) es el que cuenta."""
    r = Recipe("consulta", start_url=sitio + "/reto", identity="cuenta_a", blocked_when=".bloqueado")
    r.goto(sitio + "/reto").click("Continuar", selector="#seguir").wait("h1")
    res = _correr(tmp_path, sitio + "/reto", receta=r)
    assert res.ok is True and res.data == {"titulo": "Registro 123"}, res.error
    assert "http_status" not in res.meta


def test_receta_con_freno_declarado_que_se_queda_en_el_error_no_es_exito(sitio, tmp_path):
    r = Recipe("consulta", start_url=sitio + "/e503", identity="cuenta_a", blocked_when=".bloqueado")
    r.goto(sitio + "/e503")
    res = _correr(tmp_path, sitio + "/e503", receta=r)
    assert res.ok is False and "HTTP 503" in (res.error or ""), res.error
    assert res.meta.get("http_status") == 503
