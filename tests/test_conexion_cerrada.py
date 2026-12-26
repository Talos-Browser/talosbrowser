"""Conexión cerrada por el servidor: un GET/HEAD se reintenta UNA vez con una conexión nueva (curl_cffi 7/16/52/55/56 y
httpx ``RemoteProtocolError``/``ConnectError``); un POST (o cualquier cosa con cuerpo) nunca. Servidor crudo local en
127.0.0.1 con puerto libre. Además: la descarga con curl_cffi frena al hilo de curl cuando el consumidor se atrasa
(cola acotada)."""
import socket
import threading
import time

import pytest

import talos.http as th
from talos.http import make_fetcher, make_requester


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
    """Keep-alive. ``cierra(n_conexion, n_peticion_en_la_conexion, metodo)`` decide si, tras leer la petición, cierra
    el socket SIN responder (lo que ve el cliente como conexión cerrada por el servidor)."""

    def __init__(self, cierra):
        self.cierra = cierra
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.puerto = self.sock.getsockname()[1]
        self.parar = threading.Event()
        self.conexiones = 0
        self.peticiones = []                         # (n_conexion, metodo)
        self.lock = threading.Lock()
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
            with self.lock:
                self.conexiones += 1
                n = self.conexiones
            threading.Thread(target=self._atender, args=(c, n), daemon=True).start()

    def _atender(self, c, n):
        try:
            c.settimeout(5)
            buf = b""
            k = 0
            while not self.parar.is_set():
                while b"\r\n\r\n" not in buf:
                    d = c.recv(4096)
                    if not d:
                        return
                    buf += d
                cab, _, buf = buf.partition(b"\r\n\r\n")
                metodo = cab.split(b" ", 1)[0].decode()
                largo = 0
                for ln in cab.split(b"\r\n")[1:]:
                    if ln.lower().startswith(b"content-length:"):
                        largo = int(ln.split(b":", 1)[1])
                while len(buf) < largo:
                    buf += c.recv(4096)
                buf = buf[largo:]
                k += 1
                with self.lock:
                    self.peticiones.append((n, metodo))
                if self.cierra(n, k, metodo):
                    return
                if metodo == "HEAD":
                    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n")
                else:
                    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 5\r\n\r\nhola!")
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
    creados = []

    def hacer(cierra):
        s = _Srv(cierra)
        creados.append(s)
        return s
    yield hacer
    for s in creados:
        s.cerrar()


def test_get_se_reintenta_una_vez_con_conexion_nueva(cliente, srv):
    s = srv(lambda n, k, m: n == 1)                  # la 1ª conexión muere sin responder
    nombre, get = make_fetcher()
    r = get(s.base + "/x", timeout=5)
    assert r.status_code == 200 and r.content == b"hola!"
    assert s.conexiones == 2                         # el reintento fue por una conexión NUEVA
    assert [m for _, m in s.peticiones] == ["GET", "GET"]


def test_sin_el_reintento_el_mismo_caso_falla(cliente, srv, monkeypatch):
    monkeypatch.setattr(th, "_REINTENTO_CONEXION", False)
    s = srv(lambda n, k, m: n == 1)
    nombre, get = make_fetcher()
    with pytest.raises(Exception):  # noqa: B017 — el tipo depende del cliente (curl_cffi o httpx)
        get(s.base + "/x", timeout=5)
    assert s.conexiones == 1


def test_head_se_reintenta(cliente, srv):
    s = srv(lambda n, k, m: n == 1)
    nombre, req = make_requester()
    r = req("HEAD", s.base + "/x", timeout=5)
    assert r.status_code == 200
    assert s.conexiones == 2


def test_post_nunca_se_reintenta(cliente, srv):
    s = srv(lambda n, k, m: m == "POST")             # todo POST se cierra sin responder
    nombre, req = make_requester()
    with pytest.raises(Exception):  # noqa: B017 — el tipo depende del cliente (curl_cffi o httpx)
        req("POST", s.base + "/x", timeout=5, body="a=1", content_type="application/x-www-form-urlencoded")
    assert [m for _, m in s.peticiones] == ["POST"]  # una sola vez en el cable


def test_get_con_cuerpo_no_se_reintenta(cliente, srv):
    s = srv(lambda n, k, m: True)
    nombre, req = make_requester()
    with pytest.raises(Exception):  # noqa: B017 — el tipo depende del cliente (curl_cffi o httpx)
        req("GET", s.base + "/x", timeout=5, body="a=1")
    assert len(s.peticiones) == 1


def test_un_solo_reintento_y_respeta_el_tope(cliente, srv):
    s = srv(lambda n, k, m: True)                    # siempre cierra
    nombre, get = make_fetcher()
    t0 = time.monotonic()
    with pytest.raises(Exception):  # noqa: B017 — el tipo depende del cliente (curl_cffi o httpx)
        get(s.base + "/x", timeout=3)
    assert time.monotonic() - t0 < 3.5
    assert len(s.peticiones) == 2                    # original + UN reintento, no más


def test_lote_largo_contra_un_servidor_que_cierra_cada_n_peticiones(cliente, srv):
    s = srv(lambda n, k, m: k == 4)                  # la 4ª petición de cada conexión se corta
    nombre, get = make_fetcher()
    for _ in range(25):
        assert get(s.base + "/x", timeout=5).status_code == 200


def test_la_cola_acotada_solo_en_el_hilo_del_stream_de_talos():
    """Fuera de una petición en streaming de Talos, curl_cffi recibe su ``queue.Queue`` de siempre."""
    if not _hay("curl_cffi"):
        pytest.skip("sin curl_cffi")
    import queue

    from curl_cffi.requests import session as ses
    if not hasattr(ses, "queue"):
        assert not th._instalar_cola_curl()
        pytest.skip("este curl_cffi ya no usa queue.Queue en streaming: frena él solo (lo mide la prueba siguiente)")
    assert th._instalar_cola_curl()
    assert ses.queue.Queue is queue.Queue and ses.queue.Empty is queue.Empty
    vistos = []
    with th._cola_acotada_desde_el_inicio(True):
        vistos.append(ses.queue.Queue)
        hilo = threading.Thread(target=lambda: vistos.append(ses.queue.Queue))
        hilo.start()
        hilo.join()
    with th._cola_acotada_desde_el_inicio(False):
        vistos.append(ses.queue.Queue)
    assert vistos == [th._ColaAcotada, queue.Queue, queue.Queue]
    q = th._ColaAcotada()
    q.talos_max_trozos = 2
    th._COLA_SIN_DUENO_S, antes = 0.2, th._COLA_SIN_DUENO_S
    try:
        t0 = time.monotonic()
        for _ in range(3):                          # sin dueño (request() falló a medias): frena y luego deja pasar
            q.put_nowait(b"x")
        assert q.qsize() == 3 and time.monotonic() - t0 >= 0.15
    finally:
        th._COLA_SIN_DUENO_S = antes


def test_cola_de_streaming_curl_acotada(monkeypatch):
    """Con curl_cffi, un consumidor lento NO acumula el cuerpo en RAM: la cola queda en el tope y el servidor se frena."""
    if not _hay("curl_cffi"):
        pytest.skip("sin curl_cffi")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    total = 48 * 1024 * 1024
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(2)
    puerto = sock.getsockname()[1]
    enviado = {"n": 0}

    def servir():
        c, _ = sock.accept()
        c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: %d\r\n\r\n" % total)
        trozo = b"x" * 65536
        try:
            while enviado["n"] < total:
                c.sendall(trozo)
                enviado["n"] += len(trozo)
        except OSError:
            pass
        finally:
            c.close()

    threading.Thread(target=servir, daemon=True).start()
    nombre, req = make_requester(stream=True)
    resp = req("GET", f"http://127.0.0.1:{puerto}/big", timeout=30)
    try:
        it = th.iter_body(resp)
        primero = next(it)
        assert primero
        time.sleep(1.5)                              # consumidor parado: curl debería frenarse
        cola = getattr(resp, "queue", None)          # curl_cffi reciente ya no la tiene: vale la contrapresión de abajo
        assert cola is None or cola.qsize() <= th._COLA_MAX_TROZOS + 2
        assert enviado["n"] < total // 2             # el servidor no pudo volcar todo (hay contrapresión)
        recibido = len(primero)
        for c in it:
            recibido += len(c)
        assert recibido == total                     # mismos bytes, sin pérdida
    finally:
        th.close_response(resp)
        sock.close()
