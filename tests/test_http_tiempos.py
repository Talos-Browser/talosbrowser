"""Tiempos por salto en ``resp.talos`` (FetchTrace.timings), con servidor local y con los dos clientes HTTP."""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos.http import make_fetcher
from talos.httpflow import FetchTrace, HopTiming, send


class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/r":
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/lento":
            time.sleep(0.15)
        cuerpo = b"hola"
        self.send_response(200)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_tiempos_por_salto(monkeypatch, base, cliente):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    f = make_fetcher()
    if f is None:
        pytest.skip(f"{cliente} no instalado")
    nombre, get = f
    assert nombre == cliente
    r = get(base + "/r")
    tr = r.talos
    assert len(tr.timings) == len(tr.urls) == 2
    for t in tr.timings:
        assert isinstance(t, HopTiming)
        assert t.total_ms is not None and t.total_ms >= 0
        assert t.ttfb_ms is not None and 0 <= t.ttfb_ms <= t.total_ms + 1
        assert t.connect_ms is not None and t.connect_ms >= 0
        assert t.tls_ms is None                       # http plano: no hay TLS
    assert tr.timing is tr.timings[-1]
    # curl mide el DNS; httpx no lo separa: queda None, no inventado
    assert (tr.timings[0].dns_ms is None) == (cliente == "httpx")


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_el_servidor_lento_se_ve_en_ttfb(monkeypatch, base, cliente):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    f = make_fetcher()
    if f is None:
        pytest.skip(f"{cliente} no instalado")
    r = f[1](base + "/lento")
    assert r.talos.timing.ttfb_ms >= 120
    assert r.talos.timing.total_ms >= r.talos.timing.ttfb_ms


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_version_http_y_conexion_reusada(monkeypatch, cliente):
    """Servidor propio (puerto nuevo): el primer salto abre la conexión y el segundo (tras el 302) la reusa."""
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    f = make_fetcher()
    if f is None:
        pytest.skip(f"{cliente} no instalado")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        tr = f[1](f"http://127.0.0.1:{srv.server_address[1]}/r").talos
    finally:
        srv.shutdown()
        srv.server_close()
    assert [t.http_version for t in tr.timings] == ["HTTP/1.1", "HTTP/1.1"]
    assert [t.reused for t in tr.timings] == [False, True]


def test_doble_sin_tiempos_solo_tiene_el_total():
    class R:
        status_code = 200
        headers = {}
        text = ""
        content = b""

    r = send(lambda *a: R(), None, "GET", "http://x.test/", timeout=1)
    t = r.talos.timing
    assert t.total_ms is not None
    assert (t.dns_ms, t.connect_ms, t.tls_ms, t.ttfb_ms) == (None, None, None, None)
    assert (t.http_version, t.reused) == (None, None)            # no medido: None, no inventado


def test_fetchtrace_vacia_no_tiene_timing():
    assert FetchTrace().timing is None
