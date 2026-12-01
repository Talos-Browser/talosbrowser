"""Los proxys locales (``GuardProxy`` y ``MitmProxy``) no dejan que un proceso sin la credencial
los llene de hilos con sockets mudos.

Los dos atienden con un hilo por conexión y leían la primera cabecera (antes de mirar la credencial) con el plazo de
inactividad, 120 s que cada byte reinicia: 200 sockets que no mandan nada eran 200 hilos durante dos minutos, sin
tope (en Docker cuentan contra ``--pids-limit``; sin hilos, el resto del proceso deja de poder lanzar los suyos).
Ahora esperan cabecera como mucho ``_CABEZA_CUPO`` conexiones (al pasarlo se corta la más vieja: la del navegador
manda su cabecera enseguida) y cada una tiene ``_CABEZA_PLAZO_S`` s. El navegador con su credencial sigue igual."""
from __future__ import annotations

import base64
import contextlib
import http.server
import socket
import threading
import time

import pytest

from talos import netguard as ng

N_MUDOS = 200
CUPO = 16
PLAZO = 0.6


def _auth(cred) -> str:
    return "Basic " + base64.b64encode(":".join(cred).encode()).decode()


@contextlib.contextmanager
def _destino():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            b = b"hola-destino"
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        yield s.server_address[1]
    finally:
        s.shutdown()
        s.server_close()


def _connect(proxy_url: str, puerto_destino: int, cred) -> bytes:
    host, port = proxy_url.rsplit("//", 1)[1].split(":")
    with socket.create_connection((host, int(port)), timeout=10) as s:
        s.sendall(f"CONNECT 127.0.0.1:{puerto_destino} HTTP/1.1\r\nHost: 127.0.0.1:{puerto_destino}\r\n"
                  f"Proxy-Authorization: {_auth(cred)}\r\n\r\n".encode())
        r = s.recv(4096)
        if not r.startswith(b"HTTP/1.1 200"):
            return r
        s.sendall(f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{puerto_destino}\r\nConnection: close\r\n\r\n".encode())
        datos = b""
        while True:
            t = s.recv(65536)
            if not t:
                return r + datos
            datos += t


def _mudos(proxy_url: str, n: int):
    host, port = proxy_url.rsplit("//", 1)[1].split(":")
    socks = []
    for _ in range(n):
        socks.append(socket.create_connection((host, int(port)), timeout=10))
    return socks


def _hilos_tras(base: int, espera: float) -> int:
    time.sleep(espera)
    return threading.active_count() - base


def _proxys():
    def guard():
        return ng.GuardProxy(ng.NetGuard(allow_hosts=["127.0.0.1"]), auth=True)

    def mitm():
        pytest.importorskip("cryptography")
        from talos.mitm import MitmProxy
        return MitmProxy(None)
    return [pytest.param(guard, id="GuardProxy"), pytest.param(mitm, id="MitmProxy")]


@pytest.fixture
def plazos(monkeypatch):
    monkeypatch.setattr(ng, "_CABEZA_CUPO", CUPO, raising=False)
    monkeypatch.setattr(ng, "_CABEZA_PLAZO_S", PLAZO, raising=False)


@pytest.mark.parametrize("hacer", _proxys())
def test_sockets_mudos_sin_credencial_no_acumulan_hilos(hacer, plazos, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    proxy = hacer().start()
    base = threading.active_count()
    socks = []
    try:
        with _destino() as puerto:
            socks = _mudos(proxy.url, N_MUDOS)
            pico = _hilos_tras(base, 0.4)
            # caso bueno, en plena inundación: el navegador con su credencial pasa y recibe el destino
            r = _connect(proxy.url, puerto, proxy.credentials)
            assert r.startswith(b"HTTP/1.1 200") and r.endswith(b"hola-destino"), r[:200]
            despues = _hilos_tras(base, PLAZO + 1.5)
    finally:
        for s in socks:
            s.close()
        proxy.close()
    # sin el tope: un hilo por socket mudo (200) durante el plazo de inactividad (120 s)
    assert pico <= CUPO + 8, f"{pico} hilos con {N_MUDOS} sockets mudos"
    assert despues <= 4, f"{despues} hilos siguen vivos pasado el plazo de la cabecera"


@pytest.mark.parametrize("hacer", _proxys())
def test_sin_inundacion_el_proxy_sigue_igual(hacer, monkeypatch):
    """Con los valores por defecto (sin tocar el cupo ni el plazo): credencial buena pasa, sin ella 407."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    proxy = hacer().start()
    try:
        with _destino() as puerto:
            r = _connect(proxy.url, puerto, proxy.credentials)
            assert r.startswith(b"HTTP/1.1 200") and r.endswith(b"hola-destino")
            assert _connect(proxy.url, puerto, ("talos", "mala")).startswith(b"HTTP/1.1 407")
    finally:
        proxy.close()


def test_la_antesala_corta_la_mas_vieja_y_las_vencidas():
    a = ng._Antesala()
    a.cupo, a.plazo = 2, 10.0
    pares = [socket.socketpair() for _ in range(3)]
    try:
        for x, _ in pares:
            a.entrar(x)
        # la primera (la más vieja) se cortó: su par lee fin de flujo
        pares[0][1].settimeout(2)
        assert pares[0][1].recv(10) == b""
        a.salir(pares[1][0])
        a.plazo = 0.0
        time.sleep(0.05)               # time.monotonic() en Windows va de a ~15,6 ms
        y, z = socket.socketpair()
        pares.append((y, z))
        a.entrar(y)                    # la que quedaba ya venció: también se corta
        pares[2][1].settimeout(2)
        assert pares[2][1].recv(10) == b""
    finally:
        for x, z in pares:
            x.close()
            z.close()
