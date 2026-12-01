"""El egreso HTTP ante un cuerpo de longitud ambigua, con los dos clientes.

Servidor de sockets crudo en 127.0.0.1 (puerto libre): ``http.server`` no deja mandar dos ``Content-Length``."""
from __future__ import annotations

import socket
import threading

import pytest

from talos.http import make_fetcher

CUERPO = ("<html><body>" + "dato-" * 400 + "FIN</body></html>").encode()


def _cabeceras(ruta: str) -> list:
    n = len(CUERPO)
    return {
        "/cl-distintos": [("Content-Length", str(n)), ("Content-Length", str(n - 100))],
        "/cl-lista-distinta": [("Content-Length", f"{n - 100}, {n}")],
        "/cl-iguales": [("Content-Length", str(n)), ("Content-Length", str(n))],
        "/cl-lista-igual": [("Content-Length", f"{n}, {n}")],
        "/cl-uno": [("Content-Length", str(n))],
    }[ruta]


@pytest.fixture
def servidor():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)

    def atender(c):
        try:
            datos = b""
            while b"\r\n\r\n" not in datos:
                t = c.recv(4096)
                if not t:
                    return
                datos += t
            ruta = datos.split(b" ", 2)[1].decode()
            cab = "HTTP/1.1 200 OK\r\n" + "".join(f"{k}: {v}\r\n" for k, v in _cabeceras(ruta))
            c.sendall((cab + "Connection: close\r\n\r\n").encode() + CUERPO)
        except OSError:
            pass
        finally:
            c.close()

    def bucle():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=atender, args=(c,), daemon=True).start()

    threading.Thread(target=bucle, daemon=True).start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}"
    srv.close()


@pytest.fixture(params=["curl_cffi", "httpx"])
def get(request, monkeypatch):
    if request.param == "curl_cffi":
        pytest.importorskip("curl_cffi")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    nombre, fn = make_fetcher()
    assert nombre == request.param
    return fn


@pytest.mark.parametrize("ruta", ["/cl-distintos", "/cl-lista-distinta"])
def test_content_length_en_conflicto_no_entrega_un_cuerpo(servidor, get, ruta):
    """RFC 9112 §6.3: dos longitudes distintas = respuesta inválida. curl_cffi tomaba una y entregaba un 200 con el
    cuerpo cortado (1929 bytes de 2029) como si fuera completo; httpx ya fallaba."""
    with pytest.raises(Exception) as ei:
        r = get(servidor + ruta, "es", 10)
        pytest.fail(f"entregó {r.status_code} con {len(r.content)} de {len(CUERPO)} bytes")
    assert "Content-Length" in str(ei.value) or "content-length" in str(ei.value).lower()


@pytest.mark.parametrize("ruta", ["/cl-uno", "/cl-iguales", "/cl-lista-igual"])
def test_caso_bueno_una_longitud_o_repetida_igual(servidor, get, ruta):
    r = get(servidor + ruta, "es", 10)
    assert r.status_code == 200 and r.content == CUERPO
