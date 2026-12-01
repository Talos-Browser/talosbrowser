"""El ``timeout`` de una petición SIN streaming es un tope TOTAL por salto, con curl_cffi y con httpx (antes, con httpx
era por lectura: un servidor que goteaba un byte cada 0,9 s estiraba la petición sin fin). Servidor local 127.0.0.1."""
import socket
import threading
import time

import pytest

from talos.cookiesession import TalosSession
from talos.http import make_fetcher, make_requester
from talos.sessioncheck import check_http


def _hay(cliente):
    try:
        __import__("curl_cffi" if cliente == "curl_cffi" else "httpx")
        return True
    except ImportError:
        return False


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    if not _hay(request.param):
        pytest.skip(f"sin {request.param}")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    return request.param


class _Srv:
    """Servidor crudo: /drip manda cabeceras y luego un byte cada 0,9 s; /ok responde al instante; /redir -> /drip;
    /hdrs gotea las CABECERAS; el resto acepta y no responde."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.puerto = self.sock.getsockname()[1]
        self.parar = threading.Event()
        threading.Thread(target=self._aceptar, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.puerto}"

    def _aceptar(self):
        self.sock.settimeout(0.2)
        while not self.parar.is_set():
            try:
                c, _ = self.sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._atender, args=(c,), daemon=True).start()

    def _atender(self, c):
        try:
            c.settimeout(5)
            datos = b""
            while b"\r\n\r\n" not in datos:
                datos += c.recv(4096)
            ruta = datos.split(b" ", 2)[1].decode()
            if ruta == "/ok":
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 5\r\nConnection: close\r\n\r\nhola!")
            elif ruta == "/redir":
                c.sendall(b"HTTP/1.1 302 Found\r\nLocation: /drip\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            elif ruta == "/drip":
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 100\r\nConnection: close\r\n\r\n")
                for _ in range(100):
                    if self.parar.is_set():
                        break
                    c.sendall(b"x")
                    time.sleep(0.9)
            elif ruta == "/hdrs":
                for b in b"HTTP/1.1 200 OK\r\nX-A: " + b"a" * 60:
                    if self.parar.is_set():
                        break
                    c.sendall(bytes([b]))
                    time.sleep(0.9)
            else:
                self.parar.wait(8)
        except OSError:
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass

    def cerrar(self):
        self.parar.set()
        self.sock.close()


@pytest.fixture
def srv():
    s = _Srv()
    yield s
    s.cerrar()


def test_pagina_normal_sin_cambios(cliente, srv):
    r = make_fetcher()[1](srv.base + "/ok", timeout=1.0)
    assert r.status_code == 200 and r.text == "hola!"
    assert make_fetcher()[1](srv.base + "/ok", timeout=1.0).text == "hola!"   # el pool sigue sano tras el vigía


@pytest.mark.parametrize("ruta", ["/drip", "/hdrs", "/redir"])
def test_servidor_que_gotea_vence_el_tope_total(cliente, srv, ruta):
    t0 = time.monotonic()
    with pytest.raises(Exception):  # noqa: B017 — el tipo depende del cliente (curl_cffi o httpx)
        make_fetcher()[1](srv.base + ruta, timeout=1.0)
    assert time.monotonic() - t0 < 2.0
    assert make_fetcher()[1](srv.base + "/ok", timeout=1.0).status_code == 200   # el pool no queda envenenado


def test_requester_tambien(cliente, srv):
    t0 = time.monotonic()
    with pytest.raises(Exception):  # noqa: B017 — el tipo depende del cliente (curl_cffi o httpx)
        make_requester()[1]("GET", srv.base + "/drip", timeout=1.0)
    assert time.monotonic() - t0 < 2.0


def test_requester_con_idle_timeout_sin_streaming(cliente, srv):
    # Con idle_timeout el plazo de httpx llega partido por fases (httpx.Timeout); el tope total sale del número.
    _, req = make_requester()
    r = req("GET", srv.base + "/ok", timeout=1.0, idle_timeout=5.0)
    assert r.status_code == 200 and r.text == "hola!"
    t0 = time.monotonic()
    with pytest.raises(Exception):  # noqa: B017 — el tipo depende del cliente (curl_cffi o httpx)
        req("GET", srv.base + "/drip", timeout=1.0, idle_timeout=5.0)
    assert time.monotonic() - t0 < 2.0


def test_sin_timeout_numerico_va_como_antes(cliente, srv):
    assert make_fetcher()[1](srv.base + "/ok", timeout=None).text == "hola!"


def test_check_http_error_si_gotea(cliente, srv):
    info = {}
    t0 = time.monotonic()
    assert check_http(TalosSession([]), srv.base + "/drip", login_when="url:/login", timeout=1.0, detail=info) is None
    assert time.monotonic() - t0 < 2.0
    assert info["reason"] == "error"


def test_close_pool_apaga_el_hilo_de_streaming_de_curl_cffi(srv):
    pytest.importorskip("curl_cffi")
    from talos.http import close_pool
    antes = set(threading.enumerate())       # objetos, no ident: Linux reutiliza el ident de un hilo que terminó
    resultado = {}

    def _trabajo():                      # hilo efímero, como los de un lote: abre un stream y cierra su pool
        _, req = make_requester(stream=True)
        resp = req("GET", srv.base + "/ok", timeout=2.0)
        resp.close()
        resultado["pool"] = [t for t in threading.enumerate() if t not in antes and "ThreadPoolExecutor" in t.name]
        close_pool()

    import os
    viejo = os.environ.get("TALOS_HTTP_CLIENT")
    os.environ["TALOS_HTTP_CLIENT"] = "curl_cffi"
    try:
        t = threading.Thread(target=_trabajo)
        t.start()
        t.join(10)
    finally:
        if viejo is None:
            os.environ.pop("TALOS_HTTP_CLIENT", None)
        else:
            os.environ["TALOS_HTTP_CLIENT"] = viejo
    assert resultado["pool"], "el streaming de curl_cffi debía crear su worker (si no, la prueba no mide nada)"
    fin = time.monotonic() + 3
    while time.monotonic() < fin and any(t.is_alive() for t in resultado["pool"]):
        time.sleep(0.05)
    assert not any(t.is_alive() for t in resultado["pool"])
