"""El registro INFO de httpx no lleva el ``usuario:clave@`` de la URL.

httpx escribe ``HTTP Request: GET <url> "HTTP/1.1 200 OK"`` con la URL entera en cada petición. Con el registro en INFO
(``logging.basicConfig(level=logging.INFO)``, lo habitual en un servicio), la clave de una URL
``http://usuario:clave@host/`` quedaba en el log; el WARC y la evidencia ya la tachan (``url-userinfo``)."""
from __future__ import annotations

import http.server
import logging
import threading

import pytest

from talos import http as H
from talos.http import make_fetcher


@pytest.fixture
def base():
    class Manejador(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            cuerpo = b"<p>hola</p>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
    srv.daemon_threads = True
    hilo = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    hilo.start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def test_el_log_info_de_httpx_no_lleva_la_clave_de_la_url(base, monkeypatch, caplog):
    pytest.importorskip("httpx")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    caplog.set_level(logging.INFO, logger="httpx")
    nombre, get = make_fetcher()
    assert nombre == "httpx"
    r = get(f"http://usuario:CLAVE-sintetica@127.0.0.1:{base}/p?q=1")
    assert r.status_code == 200
    lineas = [x.getMessage() for x in caplog.records if x.name == "httpx"]
    assert lineas, "httpx no escribió su línea INFO (¿cambió su registro?)"
    assert not any("CLAVE-sintetica" in x for x in lineas)          # sin el arreglo: la URL entera, con la clave
    assert any(f"***@127.0.0.1:{base}/p?q=1" in x for x in lineas)   # el resto de la línea se conserva


def test_el_filtro_solo_toca_las_urls_con_userinfo():
    f = H._FiltroUrlHttpx()
    rec = logging.LogRecord("httpx", logging.INFO, __file__, 1, "HTTP Request: %s %s %s", (
        "GET", "http://127.0.0.1/p?correo=a@b.example", "http://u:clave@127.0.0.1/"), None)
    assert f.filter(rec) is True
    assert rec.args == ("GET", "http://127.0.0.1/p?correo=a@b.example", "http://***@127.0.0.1/")
    sin_args = logging.LogRecord("httpx", logging.INFO, __file__, 1, "mensaje fijo", None, None)
    assert f.filter(sin_args) is True and sin_args.getMessage() == "mensaje fijo"
