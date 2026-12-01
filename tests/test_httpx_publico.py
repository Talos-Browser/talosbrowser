"""httpx sin internos privados: la guarda SSRF fija la IP revisada con la API pública de httpx y httpcore.

Antes, el transporte de la guarda cambiaba ``httpx.HTTPTransport()._pool._network_backend``, el túnel por el proxy de
salida usaba ``httpcore._backends.sync.SyncStream`` y los proxies del entorno salían de
``httpx._utils.get_environment_proxies``. Si httpx cambiaba eso, todo fallaba cerrado y Talos se quedaba sin cliente
httpx. Ahora: transporte propio (``httpx.BaseTransport`` sobre ``httpcore.ConnectionPool(network_backend=...)``),
stream propio para el túnel (``httpcore.NetworkStream``) y lectura propia del entorno. Aquí se compara cada pieza con
la de httpx (en las pruebas sí se usa lo privado) y, con esas piezas privadas rotas, se comprueba que sigue habiendo
cliente y que la IP sigue fijada.

Rebinding de prueba: la guarda revisa ``rebind.invalid`` → 127.0.0.1 (el «público»); una SEGUNDA resolución
(``socket.getaddrinfo``, la que haría httpcore por su cuenta) da 127.0.0.2, el «interno» con el SECRETO, en el mismo
puerto. Todo local: 127.0.0.x con puerto libre."""
import contextlib
import gzip
import http.server
import socket
import ssl
import threading

import pytest

httpx = pytest.importorskip("httpx")
httpcore = pytest.importorskip("httpcore")

from test_netguard_residuos import _proxy_salida, _responder, _servidor  # noqa: E402
from test_netguard_salida import _NOMBRE, _Aceptador, _abierto, _certificado, _par, _ProxyTls  # noqa: E402

from talos import http as H  # noqa: E402
from talos import netguard as ng  # noqa: E402
from talos.httpflow import _en_memoria  # noqa: E402


@pytest.fixture
def _red(monkeypatch):
    """127.0.0.1 cuenta como pública; la guarda ve ``rebind.invalid`` → 127.0.0.1 y la segunda resolución → 127.0.0.2.
    Sin proxies del entorno; cliente httpx forzado; pool del hilo limpio antes y después."""
    real, resolver, gai = ng.blocked_reason, ng.resolve_host, socket.getaddrinfo
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"] if h == _NOMBRE else resolver(h, p))
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda h, *a, **kw: gai("127.0.0.2" if h == _NOMBRE else h, *a, **kw))
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "TALOS_NETGUARD_PROXY_DNS", "SSL_CERT_FILE",
                "SSL_CERT_DIR"):
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(var.lower(), raising=False)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    H.close_pool()
    yield
    H.close_pool()


def _get(url, **kw):
    H.close_pool()
    f = H.make_fetcher(**kw)
    assert f is not None, "sin cliente httpx (la guarda no pudo armar su transporte)"
    try:
        return f[1](url, timeout=10)
    finally:
        H.close_pool()


# ==== 1) las piezas propias contra las de httpx ====================================================================
def test_mapa_de_excepciones_como_el_de_httpx():
    """Las mismas clases, en el mismo orden, y la misma elección de la más específica (y el mismo mensaje) que
    ``httpx.HTTPTransport``. Una excepción que no es de httpcore no se toca."""
    default = pytest.importorskip("httpx._transports.default")
    cargar = getattr(default, "_load_httpcore_exceptions", None)          # 0.28; en 0.27, el dict ya armado
    mapa = cargar() if cargar is not None else getattr(default, "HTTPCORE_EXC_MAP", None)
    mapear = getattr(default, "map_httpcore_exceptions", None)
    if not mapa or mapear is None:
        pytest.skip("esta versión de httpx no tiene el mapa privado con el que comparar")
    assert list(H._mapa_httpcore().items()) == list(mapa.items())

    class _Propia(httpcore.ReadTimeout):
        pass
    for cls in [*H._mapa_httpcore(), _Propia]:
        exc = cls("mensaje de prueba")
        with pytest.raises(httpx.HTTPError) as esperado:
            with mapear():
                raise exc
        nueva = H._a_httpx(exc)
        assert type(nueva) is type(esperado.value) and str(nueva) == str(esperado.value), cls
    assert H._a_httpx(ValueError("otra")) is None


def _cert_nombre(d, nombre):
    """Certificado autofirmado para el NOMBRE ``nombre`` (SAN DNS), y su archivo (para ``SSL_CERT_FILE``)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    clave = ec.generate_private_key(ec.SECP256R1())
    sujeto = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, nombre)])
    ahora = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(sujeto).issuer_name(sujeto).public_key(clave.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(ahora - datetime.timedelta(minutes=5))
            .not_valid_after(ahora + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(nombre)]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(clave.public_key()), False)
            .sign(clave, hashes.SHA256()))
    certfile, keyfile = d / f"{nombre}.pem", d / f"{nombre}.key"
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(clave.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    return str(certfile), str(keyfile)


def test_valores_por_defecto_como_httpx_HTTPTransport(monkeypatch, tmp_path):
    """Mismo pool que ``httpx.HTTPTransport()`` (límites, HTTP/1.1, reintentos) y mismo TLS: verifica certificado y
    nombre y, con ``SSL_CERT_FILE`` en el entorno (``trust_env``), confía en ese archivo y no en certifi."""
    for var in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(var, raising=False)
    nuestro, ref = H._transporte_fijado(), httpx.HTTPTransport()
    assert isinstance(nuestro, httpx.BaseTransport)
    for attr in ("_max_connections", "_max_keepalive_connections", "_keepalive_expiry", "_http1", "_http2",
                 "_retries", "_local_address", "_uds", "_socket_options", "_proxy"):
        assert getattr(nuestro._pool, attr) == getattr(ref._pool, attr), attr
    for attr in ("verify_mode", "check_hostname", "minimum_version", "options", "verify_flags"):
        assert getattr(nuestro._pool._ssl_context, attr) == getattr(ref._pool._ssl_context, attr), attr
    assert len(nuestro._pool._ssl_context.get_ca_certs()) == len(ref._pool._ssl_context.get_ca_certs()) > 10
    certfile, _k = _cert_nombre(tmp_path, "entorno.invalid")
    monkeypatch.setenv("SSL_CERT_FILE", certfile)
    nuestro, ref = H._transporte_fijado(), httpx.HTTPTransport()
    cas = nuestro._pool._ssl_context.get_ca_certs()
    assert cas == ref._pool._ssl_context.get_ca_certs() and len(cas) == 1
    assert cas[0]["subject"] == ((("commonName", "entorno.invalid"),),)


_ENTORNOS = [
    {},
    {"HTTP_PROXY": "http://127.0.0.1:3128"},
    {"HTTPS_PROXY": "127.0.0.1:3128"},                                   # sin esquema: http://
    {"ALL_PROXY": "socks5://127.0.0.1:1080"},
    {"http_proxy": "http://a.invalid:1", "https_proxy": "https://b.invalid:2", "all_proxy": "socks5h://c.invalid:3"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "example.com"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": ".example.com"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "*"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "a.example,*,b.example"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "*.example.com"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "127.0.0.1,10.0.0.0/8,192.168.0.0/16"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "::1,fe80::/10,[::1]"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "localhost,LOCALHOST,LocalHost"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "Example.COM,WWW.Sitio.ORG"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "example.com:8080,127.0.0.1:8080,[::1]:8080,localhost:3000"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": "http://interno.example,https://otro.example:8443"},
    {"HTTP_PROXY": "http://p.invalid:1", "NO_PROXY": " a.example , ,b.example,, "},
    {"HTTP_PROXY": "http://p.invalid:1", "no_proxy": "minusculas.example"},
    {"https_proxy": "http://p.invalid:1", "NO_PROXY": "MAYUSCULAS.example", "no_proxy": "minusculas.example"},
    {"NO_PROXY": "solo-no-proxy.example"},
]


@pytest.mark.parametrize("entorno", _ENTORNOS, ids=lambda e: ";".join(f"{k}={v}" for k, v in e.items()) or "vacio")
def test_proxies_del_entorno_como_httpx(monkeypatch, entorno):
    """Los mismos montajes (patrón → proxy o ``None``) que ``httpx._utils.get_environment_proxies`` para dominios,
    comodines, IP y redes, ``*``, puertos, URL, espacios y mayúsculas/minúsculas (en el nombre de la variable y en el
    host). Mismo dict = mismo enrutado: el patrón lo casa httpx con sus ``mounts``."""
    utils = pytest.importorskip("httpx._utils")
    referencia = getattr(utils, "get_environment_proxies", None)
    if referencia is None:
        pytest.skip("esta versión de httpx no tiene get_environment_proxies con el que comparar")
    import os
    for k in list(os.environ):
        if k.lower().endswith("_proxy") or k == "REQUEST_METHOD":
            monkeypatch.delenv(k, raising=False)
    for k, v in entorno.items():
        monkeypatch.setenv(k, v)
    assert H._proxies_entorno() == referencia()


# ==== 2) ablación: lo privado roto, la guarda sigue ================================================================
class _SinPool(httpx.BaseTransport):
    """Un ``httpx.HTTPTransport`` de otra versión: sin ``_pool`` ni ``_network_backend`` (el de antes no tenía dónde
    poner su backend y no había cliente). Si alguien lo usara para un salto, falla a la vista."""

    def __init__(self, *a, **kw):
        pass

    def handle_request(self, request):
        raise AssertionError("se usó httpx.HTTPTransport en un salto de la guarda")


def test_ablacion_httpx_sin_pool_hay_cliente_y_la_ip_sigue_fijada(monkeypatch, _red):
    with _par() as (puerto, g_pub, g_int):
        url = f"http://{_NOMBRE}:{puerto}/x"
        r = _get(url)                                        # control: sin guarda, la 2.ª resolución lleva al interno
        assert b"SECRETO-INTERNO-42" in r.content and len(g_int) == 1
        monkeypatch.setattr(httpx, "HTTPTransport", _SinPool)
        r = _get(url, block_private=True)
        assert r.status_code == 200 and b"publico" in r.content and b"SECRETO" not in r.content
        assert len(g_int) == 1 and g_pub == [(f"{_NOMBRE}:{puerto}", "/x")]


def test_ablacion_sin_get_environment_proxies_respeta_el_entorno_y_fija(monkeypatch, _red):
    """Sin ``httpx._utils.get_environment_proxies`` y con ``HTTP_PROXY``: antes no había cliente (fail-closed); ahora
    el salto va por ese proxy como túnel a la IP revisada, y lo que exime ``NO_PROXY`` va directo, también fijado."""
    import httpx._utils as utils
    monkeypatch.delattr(utils, "get_environment_proxies", raising=False)
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        monkeypatch.setenv("HTTP_PROXY", sal.url())
        url = f"http://{_NOMBRE}:{puerto}/x"
        r = _get(url, block_private=True)
        assert b"publico" in r.content and sal.pedidos == [("CONNECT", f"127.0.0.1:{puerto}", True)] and g_int == []
        monkeypatch.setenv("NO_PROXY", _NOMBRE)
        r = _get(url, block_private=True)
        assert b"publico" in r.content and len(sal.pedidos) == 1 and g_int == [] and len(g_pub) == 2


@pytest.mark.parametrize("esquema", ["http", "socks5", "socks4"])
def test_tunel_sin_SyncStream_de_httpcore(monkeypatch, _red, esquema):
    """El túnel ya no construye el ``SyncStream`` privado de httpcore: con él roto, el salto por el proxy de salida
    sigue yendo a la IP revisada (``CONNECT``/SOCKS con 127.0.0.1)."""
    import httpcore._backends.sync as sync

    from test_netguard_salida import _Socks

    class _Roto:
        def __init__(self, *a, **kw):
            raise AssertionError("se usó httpcore._backends.sync.SyncStream en el túnel")
    with _par() as (puerto, g_pub, g_int), contextlib.ExitStack() as pila:
        if esquema == "http":
            sal = pila.enter_context(_proxy_salida(dns={_NOMBRE: "127.0.0.2"}))
            proxy, pedido = sal.url(), ("CONNECT", f"127.0.0.1:{puerto}", True)
        else:
            sal = pila.enter_context(_abierto(_Socks(dns={_NOMBRE: "127.0.0.2"})))
            proxy, pedido = sal.url(esquema), ("5/1" if esquema == "socks5" else "4", f"127.0.0.1:{puerto}")
        monkeypatch.setattr(sync, "SyncStream", _Roto)
        r = _get(f"http://{_NOMBRE}:{puerto}/x", block_private=True, proxy=proxy)
        assert b"publico" in r.content and sal.pedidos == [pedido] and g_int == []


# ==== 3) TLS por el túnel: SNI y certificado del NOMBRE (también TLS dentro de TLS) ================================
@contextlib.contextmanager
def _https(certfile, keyfile, cuerpo):
    """Servidor HTTPS en 127.0.0.1 (puerto libre) con ese certificado; anota el ``Host`` de cada GET."""
    golpes = []
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile, keyfile)

    class _H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            golpes.append(self.headers.get("Host"))
            _responder(self, cuerpo, ctype="text/html")

    class _S(http.server.ThreadingHTTPServer):
        daemon_threads = True
        block_on_close = False

        def get_request(self):
            c, a = self.socket.accept()
            c.settimeout(10)
            return ctx.wrap_socket(c, server_side=True), a

    srv = _S(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv.server_address[1], golpes
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


@pytest.mark.parametrize("salida", ["http", "https"])
def test_https_por_el_tunel_valida_el_nombre(monkeypatch, tmp_path, _red, salida):
    """HTTPS por el proxy de salida con la guarda: ``CONNECT`` a la IP revisada y, dentro, el TLS con el NOMBRE (SNI
    y certificado). Con ``https://`` el tramo hasta el proxy ya es TLS: el del destino va dentro (TLS dentro de TLS).
    Un certificado de otro nombre falla con ``httpx.ConnectError``, como con httpx sin la guarda."""
    certfile, keyfile = _cert_nombre(tmp_path, _NOMBRE)
    otro_cert, otra_clave = _cert_nombre(tmp_path, "otro.invalid")
    monkeypatch.setenv("SSL_CERT_FILE", certfile)
    with contextlib.ExitStack() as pila:
        if salida == "http":
            sal = pila.enter_context(_proxy_salida(dns={_NOMBRE: "127.0.0.2"}))
            proxy = sal.url()
        else:
            pcert, pclave, confia = _certificado(tmp_path)
            monkeypatch.setattr(ng, "_contexto_tls_salida", lambda: confia)
            sal = pila.enter_context(_abierto(_ProxyTls(pcert, pclave, dns={_NOMBRE: "127.0.0.2"})))
            proxy = sal.url
        puerto, golpes = pila.enter_context(_https(certfile, keyfile, b"<p>publico por TLS</p>"))
        H.close_pool()
        f = H.make_fetcher(block_private=True, proxy=proxy)
        assert f is not None
        for _ in range(3):
            r = f[1](f"https://{_NOMBRE}:{puerto}/", timeout=10)
            assert r.status_code == 200 and b"publico por TLS" in r.content
        H.close_pool()
        assert golpes == [f"{_NOMBRE}:{puerto}"] * 3
        assert [p[:2] for p in sal.pedidos] == [("CONNECT", f"127.0.0.1:{puerto}")]     # un solo túnel para las 3
        malo, _g = pila.enter_context(_https(otro_cert, otra_clave, b"<p>no</p>"))
        with pytest.raises(httpx.ConnectError):
            _get(f"https://{_NOMBRE}:{malo}/", block_private=True, proxy=proxy)
        assert _g == []


# ==== 4) el stream del túnel contra el SyncStream de httpcore =====================================================
def _clases_stream():
    out = [("talos", lambda s: H._con_base(H._StreamTunel, httpcore.NetworkStream)(s))]
    try:
        from httpcore._backends.sync import SyncStream
        out.append(("httpcore", SyncStream))
    except ImportError:
        pass
    return out


@pytest.fixture(params=_clases_stream(), ids=lambda p: p[0])
def _stream(request):
    """``(stream, par)`` sobre un ``socketpair``: el stream propio y, para comparar, el ``SyncStream`` de httpcore."""
    a, b = socket.socketpair()
    a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)  # búferes chicos: sin esto Windows acepta >64 MB
    b.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
    st = request.param[1](a)
    yield st, b
    for s in (a, b):
        s.close()


def test_stream_lee_escribe_y_dice_si_es_legible(_stream):
    st, par = _stream
    assert isinstance(st, httpcore.NetworkStream)
    assert st.get_extra_info("socket") is not None and st.get_extra_info("ssl_object") is None
    assert st.get_extra_info("is_readable") is False
    par.sendall(b"hola")
    assert st.get_extra_info("is_readable") is True and st.read(10, timeout=5) == b"hola"
    st.write(b"adios", timeout=5)
    assert par.recv(10) == b"adios"
    st.write(b"", timeout=5)
    par.shutdown(socket.SHUT_WR)                             # el otro lado cerró: legible (no se reusa) y b"" al leer
    assert st.get_extra_info("is_readable") is True and st.read(10, timeout=5) == b""


def test_stream_plazos_y_errores_como_httpcore(_stream):
    st, par = _stream
    with pytest.raises(httpcore.ReadTimeout):
        st.read(10, timeout=0.2)
    with pytest.raises(httpcore.WriteTimeout):               # nadie lee del otro lado: el búfer se llena
        for _ in range(512):                                 # de a 1 MB (Windows acepta entero un envío enorme)
            st.write(b"x" * (1024 * 1024), timeout=0.2)
    st.close()
    with pytest.raises(httpcore.ReadError):
        st.read(10, timeout=1)
    with pytest.raises(httpcore.WriteError):
        st.write(b"x", timeout=1)


def test_stream_start_tls_plazo_y_error_como_httpcore(_stream):
    st, par = _stream
    ctx = ssl.create_default_context()
    with pytest.raises(httpcore.ConnectTimeout):             # el otro lado no responde al ClientHello
        st.start_tls(ctx, server_hostname="nombre.invalid", timeout=0.2)
    a2, b2 = socket.socketpair()
    try:
        cls = type(st)
        st2 = cls(a2)
        b2.close()                                           # el otro lado cortó: error de conexión, socket cerrado
        with pytest.raises(httpcore.ConnectError):
            st2.start_tls(ctx, server_hostname="nombre.invalid", timeout=5)
        assert a2.fileno() == -1
    finally:
        a2.close()


# ==== 5) el transporte: extensiones, flujo que se cierra, clases de error =========================================
def _cliente(modo, proxy=None):
    if modo == "httpx":
        return httpx.Client(proxy=proxy, trust_env=False)
    return httpx.Client(transport=H._transporte_fijado(proxy))


@pytest.mark.parametrize("modo", ["httpx", "talos"])
def test_transporte_entrega_extensiones_y_devuelve_la_conexion(_red, modo):
    """Como ``httpx.HTTPTransport``: la respuesta trae sus extensiones (versión, ``network_stream``); leída entera, la
    conexión vuelve al pool y se reusa; cerrada a medias, se descarta. Dos conexiones para cuatro peticiones."""
    with _servidor("127.0.0.1", lambda h: _responder(h, b"x" * 50000, ctype="text/plain")) as (base, golpes):
        eventos = []
        traza = {"trace": lambda e, i: eventos.append(e)}
        with _cliente(modo) as cli:
            for _ in range(2):
                with cli.stream("GET", base + "/s", extensions=traza) as r:
                    assert r.status_code == 200 and r.http_version == "HTTP/1.1"
                    assert "network_stream" in r.extensions and isinstance(r.stream, httpx.SyncByteStream)
                    assert r.read() == b"x" * 50000
            with cli.stream("GET", base + "/m", extensions=traza) as r:
                assert len(next(r.iter_raw())) > 0              # un trozo y se cierra sin leer el resto
            assert cli.get(base + "/c", extensions=traza).content == b"x" * 50000
        assert len(golpes) == 4 and eventos.count("connection.connect_tcp.complete") == 2


class _Mudo(_Aceptador):
    """Acepta y no responde nunca (hasta que se cierra)."""

    def _atender(self, c):
        self._fin.wait(10)


@pytest.mark.parametrize("modo", ["httpx", "talos"])
def test_errores_como_los_de_httpx(_red, modo):
    """Las mismas clases de httpx que con ``httpx.HTTPTransport``: nadie escucha → ``ConnectError``; nadie responde →
    ``ReadTimeout`` (directo y, con el transporte de la guarda, también por el túnel)."""
    libre = socket.create_server(("127.0.0.1", 0))
    cerrado = libre.getsockname()[1]
    libre.close()
    with _cliente(modo) as cli, pytest.raises(httpx.ConnectError):
        cli.get(f"http://127.0.0.1:{cerrado}/")
    with _abierto(_Mudo()) as mudo, _proxy_salida() as sal:
        with _cliente(modo) as cli, pytest.raises(httpx.ReadTimeout):
            cli.get(f"http://127.0.0.1:{mudo.puerto}/", timeout=httpx.Timeout(5, read=0.3))
        if modo == "talos":
            with _cliente(modo, sal.url()) as cli, pytest.raises(httpx.ReadTimeout):
                cli.get(f"http://127.0.0.1:{mudo.puerto}/", timeout=httpx.Timeout(5, read=0.3))
            assert sal.pedidos == [("CONNECT", f"127.0.0.1:{mudo.puerto}", True)]


# ==== 6) el cuerpo en ``Response._content``: contrato con httpx ===================================================
def test_contrato_content_de_httpx(_red):
    """``_leer_respuesta_httpx`` (con tope o estricto) deja el cuerpo ya descomprimido en ``Response._content``:
    httpx no tiene una forma pública de ponerlo sin volver a descomprimir. Si httpx cambia eso, esto falla claro.
    ``httpflow._en_memoria`` ya no lo mira: pregunta por ``content`` (``ResponseNotRead`` = flujo sin leer)."""
    cuerpo = b"<p>" + b"comprimido " * 500 + b"</p>"
    with _servidor("127.0.0.1", lambda h: _responder(h, gzip.compress(cuerpo), ctype="text/html",
                                                      extra=[("Content-Encoding", "gzip")])) as (base, _g):
        with httpx.Client(trust_env=False) as cli:
            r = cli.send(cli.build_request("GET", base + "/"), stream=True)
            assert not hasattr(r, "_content"), "httpx guarda el cuerpo sin leer en otro sitio: revisar _en_memoria"
            assert _en_memoria(r) is False
            with pytest.raises(httpx.ResponseNotRead):
                _ = r.content
            H._leer_respuesta_httpx(r, tope=10 ** 6)
            assert r.content == cuerpo and r.text == cuerpo.decode(), \
                "httpx ya no lee el cuerpo de Response._content: revisar _leer_respuesta_httpx"
            assert _en_memoria(r) is True
            r2 = cli.get(base + "/")
            assert r2.content == cuerpo and _en_memoria(r2) is True
