"""Guarda SSRF con un proxy ``socks5://`` en curl: curl resuelve el destino EN ESTA MÁQUINA y le manda la IP al
proxy. Sin fijar la IP revisada, curl resolvía por segunda vez (rebinding abierto). ``fijada.invalid`` no existe en
ningún DNS: el GET solo llega si curl usa la IP que revisó la guarda. El proxy SOCKS de la prueba anota qué le
pidieron (tipo de dirección y destino) y no resuelve nombres."""
import asyncio
import contextlib
import socket
import threading

import pytest

pytest.importorskip("curl_cffi")

from talos import netguard as ng  # noqa: E402
from tests.test_netguard import _html, _servidor  # noqa: E402


@pytest.fixture
def _publica_127_0_0_1(monkeypatch):
    real = ng.blocked_reason
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])


def _leer(c: socket.socket, n: int) -> bytes:
    b = b""
    while len(b) < n:
        x = c.recv(n - len(b))
        if not x:
            raise ConnectionError("cerrado")
        b += x
    return b


def _tubo(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            x = a.recv(65536)
            if not x:
                break
            b.sendall(x)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            b.shutdown(socket.SHUT_WR)


@contextlib.contextmanager
def _socks5():
    """SOCKS5 sin autenticación en 127.0.0.1 (puerto libre). Solo conecta a IPv4 literales; un nombre (ATYP 3) se
    rechaza con «host inalcanzable». ``pedidos`` = [(atyp, destino, puerto)]."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    pedidos: list = []
    vivos: list = []

    def atender(c: socket.socket) -> None:
        try:
            _ver, n = _leer(c, 2)
            _leer(c, n)
            c.sendall(b"\x05\x00")
            _v, _cmd, _r, atyp = _leer(c, 4)
            if atyp == 1:
                dest = socket.inet_ntoa(_leer(c, 4))
            elif atyp == 3:
                dest = _leer(c, _leer(c, 1)[0]).decode()
            else:
                dest = socket.inet_ntop(socket.AF_INET6, _leer(c, 16))
            puerto = int.from_bytes(_leer(c, 2), "big")
            pedidos.append((atyp, dest, puerto))
            if atyp != 1:
                c.sendall(b"\x05\x04\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            up = socket.create_connection((dest, puerto), timeout=10)
            vivos.append(up)
            c.sendall(b"\x05\x00\x00\x01" + socket.inet_aton(dest) + puerto.to_bytes(2, "big"))
            threading.Thread(target=_tubo, args=(up, c), daemon=True).start()
            _tubo(c, up)
        except (OSError, ConnectionError):
            pass

    def aceptar() -> None:
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            vivos.append(c)
            threading.Thread(target=atender, args=(c,), daemon=True).start()

    threading.Thread(target=aceptar, daemon=True).start()
    try:
        yield f"socks5://127.0.0.1:{srv.getsockname()[1]}", pedidos
    finally:
        srv.close()
        for s in vivos:
            with contextlib.suppress(OSError):
                s.close()


def test_socks5_curl_conecta_a_la_ip_revisada(monkeypatch, _publica_127_0_0_1):
    from talos.http import close_pool, make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>por-socks</p>")) as (base, golpes), _socks5() as (px, pedidos):
        puerto = int(base.rsplit(":", 1)[1])
        try:
            _n, get = make_fetcher(proxy=px, block_private=True)
            r = get(f"http://fijada.invalid:{puerto}/x", timeout=10)
            assert r.status_code == 200 and b"por-socks" in r.content and golpes == ["/x"]
            assert pedidos == [(1, "127.0.0.1", puerto)]          # el proxy recibió la IP revisada, no el nombre
        finally:
            close_pool()


def test_socks5_aio_conecta_a_la_ip_revisada(monkeypatch, _publica_127_0_0_1):
    from talos.aio import aclose_http, make_async_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")     # aio no tiene respaldo httpx
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>por-socks-aio</p>")) as (base, golpes), \
            _socks5() as (px, pedidos):
        puerto = int(base.rsplit(":", 1)[1])

        async def main():
            try:
                _n, get = make_async_fetcher(proxy=px, block_private=True)
                return await get(f"http://fijada.invalid:{puerto}/x", timeout=10)
            finally:
                await aclose_http()
        r = asyncio.run(main())
        assert r.status_code == 200 and b"por-socks-aio" in r.content and golpes == ["/x"]
        assert pedidos == [(1, "127.0.0.1", puerto)]


def test_socks5h_y_http_siguen_sin_fijar():
    from talos.http import _proxy_resuelve_local
    assert _proxy_resuelve_local("socks5://p:1") and _proxy_resuelve_local("SOCKS4://p:1")
    assert not any(_proxy_resuelve_local(p) for p in ("socks5h://p:1", "socks4a://p:1", "http://p:1", None, ""))
