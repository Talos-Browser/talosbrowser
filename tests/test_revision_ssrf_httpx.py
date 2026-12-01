"""Revisión hostil de la guarda SSRF de httpx con API pública (``_TransporteFijado``, ``_StreamTunel``,
``_proxies_entorno``).

Cada prueba es una sospecha puesta a prueba: TLS dentro de TLS contra el ``TLSinTLSStream`` de httpcore (plazos,
cortes, errores), recursos que quedan abiertos tras muchos errores por el túnel, proxies del entorno con mayúsculas o
sin esquema, ``NO_PROXY`` con punto final, el pool del hilo compartido entre guardas y varios hilos a la vez.

Rebinding de prueba como en ``test_httpx_publico.py``: la guarda ve ``rebind.invalid`` → 127.0.0.1 (el «público»);
una SEGUNDA resolución da 127.0.0.2 (el «interno» con el SECRETO), en el mismo puerto. Todo local."""
import contextlib
import gc
import socket
import ssl
import threading
import warnings

import pytest

httpx = pytest.importorskip("httpx")
httpcore = pytest.importorskip("httpcore")

from test_httpx_publico import _cert_nombre, _https  # noqa: E402
from test_netguard_residuos import _proxy_salida, _responder, _servidor  # noqa: E402
from test_netguard_salida import _NOMBRE, _Aceptador, _abierto, _certificado, _par, _ProxyTls, _Socks  # noqa: E402

from talos import http as H  # noqa: E402
from talos import netguard as ng  # noqa: E402

_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "TALOS_NETGUARD_PROXY_DNS", "SSL_CERT_FILE",
         "SSL_CERT_DIR", "REQUEST_METHOD")


@pytest.fixture
def _red(monkeypatch):
    """127.0.0.1 cuenta como pública; la guarda ve ``rebind.invalid`` (con o sin punto final) → 127.0.0.1 y la
    segunda resolución → 127.0.0.2. Sin proxies del entorno; cliente httpx forzado; pool del hilo limpio."""
    real, resolver, gai = ng.blocked_reason, ng.resolve_host, socket.getaddrinfo
    nombres = (_NOMBRE, _NOMBRE + ".")
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"] if h in nombres else resolver(h, p))
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda h, *a, **kw: gai("127.0.0.2" if h in nombres else h, *a, **kw))
    import os
    for k in list(os.environ):
        if k.upper() in _VARS or k.lower().endswith("_proxy"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    H.close_pool()
    yield
    H.close_pool()


def _clases_tunel():
    out = [("talos", lambda s: H._con_base(H._StreamTunel, httpcore.NetworkStream)(s))]
    try:
        from httpcore._backends.sync import SyncStream
        out.append(("httpcore", SyncStream))
    except ImportError:
        pass
    return out


class _TlsCrudo(_Aceptador):
    """Destino TLS de prueba en 127.0.0.1 con el certificado de ``_NOMBRE``. ``modo``: ``mudo`` (TLS y luego nada),
    ``sin_tls`` (no responde al ClientHello), ``cortado`` (lee la petición, manda la mitad del cuerpo y corta sin
    ``close_notify``), ``nolee`` (TLS y no lee nunca)."""

    def __init__(self, certfile, keyfile, modo):
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(certfile, keyfile)
        self.modo = modo
        super().__init__()

    def _atender(self, c):
        if self.modo == "sin_tls":
            self._fin.wait(10)
            return
        if self.modo == "nolee":
            c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        t = self._ctx.wrap_socket(c, server_side=True)
        if self.modo in ("mudo", "nolee"):
            self._fin.wait(10)
            return
        cab = b""
        while b"\r\n\r\n" not in cab:
            trozo = t.recv(65536)
            if not trozo:
                return
            cab += trozo
        t.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nContent-Type: text/plain\r\n\r\n" + b"x" * 50)
        try:
            t.shutdown(socket.SHUT_RDWR)                         # corte sin close_notify (eso lo hace unwrap)
        except OSError:
            pass
        t.close()


@pytest.fixture
def _tls_proxy(monkeypatch, tmp_path):
    """``(proxy https:// de prueba, certificado y clave de _NOMBRE, contexto cliente que confía en ese certificado)``."""
    pcert, pclave, confia = _certificado(tmp_path)
    monkeypatch.setattr(ng, "_contexto_tls_salida", lambda: confia)
    certfile, keyfile = _cert_nombre(tmp_path, _NOMBRE)
    ctx = ssl.create_default_context(cafile=certfile)
    with _abierto(_ProxyTls(pcert, pclave)) as sal:
        yield sal, certfile, keyfile, ctx


def _tunel(sal, puerto):
    s, sobra = ng.open_tunnel(sal.url, "127.0.0.1", puerto, 5)
    assert sobra == b"" and isinstance(s, ssl.SSLSocket)
    return s


# ==== 1) TLS dentro de TLS contra el TLSinTLSStream de httpcore ====================================================
@pytest.mark.parametrize("clase", _clases_tunel(), ids=lambda p: p[0])
def test_tls_en_tls_plazos_y_errores_como_httpcore(_tls_proxy, clase):
    """Por un proxy ``https://``: el TLS del destino dentro del túnel TLS. Destino que no contesta el ClientHello →
    ``ConnectTimeout`` y el socket cerrado; destino mudo tras el TLS → ``ReadTimeout``; destino que corta a mitad del
    cuerpo sin ``close_notify`` → el medio cuerpo y luego error de lectura (el proxy de prueba no le pasa el cierre a
    un extremo TLS: ``ReadTimeout``), igual que con httpcore."""
    sal, certfile, keyfile, ctx = _tls_proxy
    with _abierto(_TlsCrudo(certfile, keyfile, "sin_tls")) as dst:
        s = _tunel(sal, dst.puerto)
        with pytest.raises(httpcore.ConnectTimeout):
            clase[1](s).start_tls(ctx, server_hostname=_NOMBRE, timeout=0.3)
        assert s.fileno() == -1
    with _abierto(_TlsCrudo(certfile, keyfile, "mudo")) as dst:
        st = clase[1](_tunel(sal, dst.puerto)).start_tls(ctx, server_hostname=_NOMBRE, timeout=5)
        assert st.get_extra_info("ssl_object") is not None and st.get_extra_info("is_readable") is False
        st.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", timeout=5)
        with pytest.raises(httpcore.ReadTimeout):
            st.read(65536, timeout=0.3)
        st.close()
    with _abierto(_TlsCrudo(certfile, keyfile, "cortado")) as dst:
        st = clase[1](_tunel(sal, dst.puerto)).start_tls(ctx, server_hostname=_NOMBRE, timeout=5)
        st.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", timeout=5)
        visto = b""
        with pytest.raises((httpcore.ReadError, httpcore.ReadTimeout)):
            while True:
                trozo = st.read(65536, timeout=1)
                if not trozo:
                    break
                visto += trozo
        assert visto.endswith(b"x" * 50)
        st.close()


@pytest.mark.parametrize("clase", _clases_tunel(), ids=lambda p: p[0])
def test_tls_en_tls_plazo_de_escritura_como_httpcore(_tls_proxy, clase):
    """Destino que no lee: el envío por TLS dentro de TLS se traba y sale ``WriteTimeout`` (no se cuelga)."""
    sal, certfile, keyfile, ctx = _tls_proxy
    with _abierto(_TlsCrudo(certfile, keyfile, "nolee")) as dst:
        s = _tunel(sal, dst.puerto)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        st = clase[1](s).start_tls(ctx, server_hostname=_NOMBRE, timeout=5)
        with pytest.raises(httpcore.WriteTimeout):
            for _ in range(256):
                st.write(b"x" * (1024 * 1024), timeout=0.3)
        st.close()


# ==== 2) recursos: nada queda abierto tras muchos errores por el túnel =============================================
def _sin_cerrar(registro, puertos):
    return [str(w.message) for w in registro if issubclass(w.category, ResourceWarning)
            and any(f"raddr=('127.0.0.1', {p})" in str(w.message) for p in puertos)]


@pytest.mark.parametrize("salida", ["http", "https"])
def test_errores_por_el_tunel_no_dejan_sockets(monkeypatch, tmp_path, _red, salida):
    """Muchos saltos por el túnel que fallan de formas distintas (certificado de otro nombre, destino mudo, corte a
    mitad del cuerpo, TLS sin respuesta, proxy que niega) y otros que salen bien: al cerrar el cliente no queda ningún
    socket hacia el proxy sin cerrar (ni ``ResourceWarning`` al recolectar)."""
    certfile, keyfile = _cert_nombre(tmp_path, _NOMBRE)
    otro_cert, otra_clave = _cert_nombre(tmp_path, "otro.invalid")
    monkeypatch.setenv("SSL_CERT_FILE", certfile)
    with contextlib.ExitStack() as pila:
        if salida == "http":
            sal = pila.enter_context(_proxy_salida())
            proxy, puerto_proxy = sal.url(), sal._srv.server_address[1]
        else:
            pcert, pclave, confia = _certificado(tmp_path)
            monkeypatch.setattr(ng, "_contexto_tls_salida", lambda: confia)
            sal = pila.enter_context(_abierto(_ProxyTls(pcert, pclave)))
            proxy, puerto_proxy = sal.url, sal.puerto
        bien, _g = pila.enter_context(_https(certfile, keyfile, b"<p>bien</p>"))
        malo, _g2 = pila.enter_context(_https(otro_cert, otra_clave, b"<p>no</p>"))
        mudo = pila.enter_context(_abierto(_TlsCrudo(certfile, keyfile, "mudo")))
        cortado = pila.enter_context(_abierto(_TlsCrudo(certfile, keyfile, "cortado")))
        sin_tls = pila.enter_context(_abierto(_TlsCrudo(certfile, keyfile, "sin_tls")))
        libre = socket.create_server(("127.0.0.1", 0))
        cerrado = libre.getsockname()[1]
        libre.close()
        tiempo = httpx.Timeout(5, read=0.3, connect=0.5)
        with warnings.catch_warnings(record=True) as registro:
            warnings.simplefilter("always", ResourceWarning)
            cli = httpx.Client(transport=H._transporte_fijado(proxy))
            H._FIJADA.ips = ["127.0.0.1"]
            try:
                for _ in range(6):
                    assert cli.get(f"https://{_NOMBRE}:{bien}/", timeout=tiempo).content == b"<p>bien</p>"
                    for puerto, exc in ((malo, httpx.ConnectError), (mudo.puerto, httpx.ReadTimeout),
                                        (cortado.puerto, httpx.HTTPError), (sin_tls.puerto, httpx.ConnectTimeout),
                                        (cerrado, (httpx.ConnectError, httpx.ConnectTimeout))):   # Windows: ~2 s
                        with pytest.raises(exc):
                            cli.get(f"https://{_NOMBRE}:{puerto}/", timeout=tiempo)
                    with cli.stream("GET", f"https://{_NOMBRE}:{bien}/", timeout=tiempo) as r:
                        assert r.status_code == 200                # cerrada sin leer el cuerpo
            finally:
                H._FIJADA.ips = None
                cli.close()
            del cli
            gc.collect()
        fugas = _sin_cerrar(registro, [puerto_proxy])
        assert fugas == []


# ==== 3) proxies del entorno: mayúsculas, sin esquema, NO_PROXY con punto final ===================================
@pytest.mark.parametrize("forma", ["mayusculas", "sin_esquema"])
def test_proxy_del_entorno_con_mayusculas_o_sin_esquema_fija_la_ip(monkeypatch, _red, forma):
    """``HTTP_PROXY=HTTP://…`` o sin esquema: el salto va por ese proxy como túnel a la IP revisada (``CONNECT
    127.0.0.1``), nunca por nombre ni directo, y el SECRETO del interno no llega."""
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        url = sal.url()
        monkeypatch.setenv("HTTP_PROXY", "HTTP://" + url.split("://", 1)[1] if forma == "mayusculas"
                           else url.split("://", 1)[1])
        f = H.make_fetcher(block_private=True)
        r = f[1](f"http://{_NOMBRE}:{puerto}/x", timeout=10)
        assert b"publico" in r.content and b"SECRETO" not in r.content and g_int == []
        assert sal.pedidos == [("CONNECT", f"127.0.0.1:{puerto}", True)]


@pytest.mark.parametrize("no_proxy", [_NOMBRE, _NOMBRE + ".", "." + _NOMBRE, "*." + _NOMBRE, "invalid"])
@pytest.mark.parametrize("host", [_NOMBRE, _NOMBRE + ".", _NOMBRE.upper()])
def test_no_proxy_y_punto_final_siempre_fijado(monkeypatch, _red, no_proxy, host):
    """Con ``HTTP_PROXY`` y ``NO_PROXY`` en todas sus formas, y el host con punto final o en mayúsculas: por el proxy
    (túnel a 127.0.0.1) o directo (fijado a 127.0.0.1), nunca al interno."""
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2", _NOMBRE + ".": "127.0.0.2"}) as sal:
        monkeypatch.setenv("HTTP_PROXY", sal.url())
        monkeypatch.setenv("NO_PROXY", no_proxy)
        f = H.make_fetcher(block_private=True)
        r = f[1](f"http://{host}:{puerto}/x", timeout=10)
        assert b"publico" in r.content and g_int == []
        assert all(p[:2] == ("CONNECT", f"127.0.0.1:{puerto}") for p in sal.pedidos)
        assert len(g_pub) == 1


# ==== 4) el pool del hilo compartido entre guardas =================================================================
def test_conexion_de_un_exento_no_la_reusa_otra_guarda(_red):
    """Dos fetchers en el MISMO hilo: A exime ``rebind.invalid`` (sus saltos conectan por nombre: 127.0.0.2, el
    interno, que A permite); B no exime nada. B revisa el nombre (127.0.0.1, «pública») y no debe reusar la conexión
    que A dejó en el pool hacia el interno."""
    with _par() as (puerto, g_pub, g_int):
        url = f"http://{_NOMBRE}:{puerto}/x"
        a = H.make_fetcher(block_private=True, allow_hosts=[_NOMBRE])
        b = H.make_fetcher(block_private=True)
        ra = a[1](url, timeout=10)
        assert b"SECRETO" in ra.content and len(g_int) == 1      # A: exento, conecta por nombre (lo permitido)
        rb = b[1](url, timeout=10)
        assert b"SECRETO" not in rb.content and b"publico" in rb.content
        assert len(g_int) == 1


# ==== 5) varios hilos a la vez: clases armadas en carrera, IP fijada por hilo =====================================
def test_varios_hilos_a_la_vez_cada_uno_con_su_ip(monkeypatch, _red):
    """Ocho hilos arrancan juntos (con la caché de clases vacía: las arman en carrera), la mitad directo y la mitad
    por el proxy de salida; ninguno llega al interno y todos ven la página pública."""
    H._CLASES_PUBLICAS.clear()
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        barrera = threading.Barrier(8)
        errores, cuerpos = [], []

        def trabajar(i):
            try:
                f = H.make_fetcher(block_private=True, proxy=sal.url() if i % 2 else None)
                barrera.wait(10)
                for _ in range(5):
                    cuerpos.append(f[1](f"http://{_NOMBRE}:{puerto}/x", timeout=10).content)
            except Exception as exc:  # noqa: BLE001
                errores.append(repr(exc))
            finally:
                H.close_pool()
        hilos = [threading.Thread(target=trabajar, args=(i,)) for i in range(8)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(60)
        assert errores == [] and len(cuerpos) == 40
        assert all(b"publico" in c and b"SECRETO" not in c for c in cuerpos) and g_int == []
        assert {p[:2] for p in sal.pedidos} == {("CONNECT", f"127.0.0.1:{puerto}")}


# ==== 6) el pool tras muchos cortes y cierres a medias: los cupos vuelven ==========================================
def _cortar(h):
    """Promete 100 bytes, manda 50 y cierra la conexión."""
    h.send_response(200)
    h.send_header("Content-Length", "100")
    h.end_headers()
    h.wfile.write(b"x" * 50)
    h.close_connection = True


@pytest.mark.parametrize("modo", ["httpx", "talos"])
def test_cortes_y_cierres_a_medias_no_agotan_el_pool(_red, modo):
    """Más saltos fallidos que conexiones caben en el pool (100): cuerpo cortado a la mitad y flujos cerrados sin
    leer. Si un error o un cierre a medias no devolviera el cupo, el último salto daría ``PoolTimeout``; igual que con
    ``httpx.HTTPTransport``, no queda ninguna conexión ni petición colgada en el pool."""
    with _servidor("127.0.0.1", _cortar) as (cortado, _g1), \
            _servidor("127.0.0.1", lambda h: _responder(h, b"y" * 200000, ctype="text/plain")) as (largo, _g2):
        tr = httpx.HTTPTransport() if modo == "httpx" else H._transporte_fijado()
        tiempo = httpx.Timeout(5, pool=1)
        with httpx.Client(transport=tr) as cli:
            H._FIJADA.ips = ["127.0.0.1"] if modo == "talos" else None
            try:
                for _ in range(60):
                    with pytest.raises(httpx.RemoteProtocolError):
                        cli.get(cortado + "/", timeout=tiempo)
                    with cli.stream("GET", largo + "/", timeout=tiempo) as r:
                        next(r.iter_raw())
                assert cli.get(largo + "/", timeout=tiempo).content == b"y" * 200000
            finally:
                H._FIJADA.ips = None
            pool = tr._pool
            assert pool._requests == [] and len(pool.connections) <= 1


# ==== 7) IPv6: la IP revisada va entre corchetes al proxy y directo a esa misma IP =================================
@contextlib.contextmanager
def _servidor_v6(cuerpo):
    import http.server
    import socketserver

    golpes = []

    class _H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            golpes.append(self.headers.get("Host"))
            _responder(self, cuerpo, ctype="text/html")

    class _S(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6
        daemon_threads = True
        block_on_close = False

        def server_bind(self):                   # sin getfqdn
            socketserver.TCPServer.server_bind(self)

    srv = _S(("::1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv.server_address[1], golpes
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


@pytest.mark.parametrize("via", ["directo", "http", "socks4"])
def test_nombre_que_resuelve_a_ipv6_se_fija_a_esa_ip(monkeypatch, _red, via):
    """La guarda ve ``rebind.invalid`` → ``::1`` («pública» aquí); la segunda resolución daría 127.0.0.2. Directo, el
    salto conecta a ``::1``; por un proxy http, ``CONNECT [::1]:<puerto>`` (entre corchetes, no ``::1:<puerto>``); por
    SOCKS4, que no tiene IPv6, falla cerrado (``ConnectError``) sin conectar al interno."""
    real = ng.blocked_reason
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) in ("127.0.0.1", "::1") else real(ip))
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["::1"] if h == _NOMBRE else [h])
    with _servidor_v6(b"<p>publico v6</p>") as (puerto, golpes), contextlib.ExitStack() as pila:
        try:
            _i, g_int = pila.enter_context(_servidor("127.0.0.2", lambda h: _responder(h, b"SECRETO"), port=puerto))
        except OSError:
            pytest.skip("puerto ocupado en 127.0.0.2")
        url = f"http://{_NOMBRE}:{puerto}/x"
        if via == "directo":
            r = H.make_fetcher(block_private=True)[1](url, timeout=10)
        elif via == "http":
            sal = pila.enter_context(_proxy_salida(dns={_NOMBRE: "127.0.0.2"}))
            r = H.make_fetcher(block_private=True, proxy=sal.url())[1](url, timeout=10)
            assert sal.pedidos == [("CONNECT", f"[::1]:{puerto}", True)]
        else:
            sal = pila.enter_context(_abierto(_Socks(dns={_NOMBRE: "127.0.0.2"})))
            with pytest.raises(httpx.ConnectError):
                H.make_fetcher(block_private=True, proxy=sal.url("socks4"))[1](url, timeout=10)
            assert sal.pedidos == [] and g_int == [] and golpes == []
            return
        assert r.content == b"<p>publico v6</p>" and golpes == [f"{_NOMBRE}:{puerto}"] and g_int == []


# ==== 6) curl_cffi: la misma clave por juego de exentos (sync y async) =============================================
def test_curl_cada_juego_de_exentos_tiene_su_sesion():
    """Como el cliente httpx: con curl_cffi la guarda de cada juego de ``allow_hosts`` usa su ``Session`` del hilo,
    así una conexión que un salto exento abrió por nombre no la reusa otra guarda que revisa ese host (con un proxy
    SOCKS no hay ``primary_ip`` que lo delate). Sin exentos, la de siempre."""
    pytest.importorskip("curl_cffi")
    try:
        sin = H._curl_session(None, guard=True)
        assert H._curl_session(None, guard=True, exentos=frozenset()) is sin
        a = H._curl_session(None, guard=True, exentos=frozenset({"a.test"}))
        assert a is not sin and H._curl_session(None, guard=True, exentos=frozenset({"a.test"})) is a
        assert H._curl_session(None, guard=True, exentos=frozenset({"a.test", "b.test"})) not in (a, sin)
        assert H._curl_session(None) is not sin                    # la sin guarda sigue aparte
    finally:
        H.close_pool()


def test_curl_async_cada_juego_de_exentos_tiene_su_sesion():
    pytest.importorskip("curl_cffi")
    import asyncio
    from talos import aio as A

    async def f():
        try:
            sin = A._curl_async_session(None, 4, True)
            a = A._curl_async_session(None, 4, True, exentos=frozenset({"a.test"}))
            assert a is not sin and A._curl_async_session(None, 4, True, exentos=frozenset({"a.test"})) is a
            assert A._curl_async_session(None, 4, True, exentos=frozenset()) is sin
        finally:
            await A.aclose_http()

    asyncio.run(f())
