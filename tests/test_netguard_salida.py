"""Guarda SSRF (``Config.block_private_networks``) con proxy de salida y WebRTC: los residuos que quedaban abiertos.

* Con ``Config.proxy`` el proxy resolvía el NOMBRE con su DNS: un rebinding ahí (o un split-horizon) llevaba a una
  interna aunque la guarda hubiera revisado una IP pública. Ahora el túnel se pide a la IP REVISADA
  (``CONNECT <ip>:<puerto>``, SOCKS con la IP) con ``Host``/SNI = el nombre, también el HTTP plano: curl_cffi (sync y
  aio), httpx y el proxy local del navegador (``GuardProxy``, que además encadena a SOCKS y ``https://``).
  ``TALOS_NETGUARD_PROXY_DNS=1`` (proxy que no admite CONNECT a una IP) le devuelve el nombre al proxy.
* El curl SÍNCRONO no comprobaba ``primary_ip`` (el aio sí): si curl conectara a otra IP, entregaba el contenido.
* WebRTC mandaba UDP (STUN, comprobaciones ICE) a cualquier IP, por fuera del proxy y de la ruta.

Todo local: servidores y proxies de prueba en 127.0.0.x con puerto libre. Un «público» en 127.0.0.1 y un «interno»
(SECRETO) en 127.0.0.2 escuchan en el MISMO puerto: el nombre ``rebind.invalid`` lleva a uno u otro según quién lo
resuelva (el DNS local dice 127.0.0.1; el del proxy, 127.0.0.2). Los proxies de prueba solo conectan a 127.0.0.0/8."""
import contextlib
import os
import socket
import ssl
import struct
import threading

import pytest
from test_netguard_residuos import (_CLIENTES, _chromium_ok, _correr, _pedir, _proxy_salida, _responder, _servidor,
                                    _token)

from talos import netguard as ng
from talos.netguard import BlockedDestinationError, NetGuard

_SECRETO = b"<html><body><p>SECRETO-INTERNO-42 con texto de relleno para la lectura.</p></body></html>"
_PUBLICO = b"<html><body><p>publico: texto de relleno suficiente para que la lectura no quede vacia.</p></body></html>"
_NOMBRE = "rebind.invalid"


@pytest.fixture
def _publicas(monkeypatch):
    """127.0.0.1 y 127.0.0.3 cuentan como públicas; ``rebind.invalid`` resuelve (DNS local) a 127.0.0.1."""
    real, resolver = ng.blocked_reason, ng.resolve_host
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) in ("127.0.0.1", "127.0.0.3") else real(ip))
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"] if h == _NOMBRE else resolver(h, p))
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "TALOS_NETGUARD_PROXY_DNS"):
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv(var.lower(), raising=False)     # fuera de Windows son otras variables


@contextlib.contextmanager
def _par():
    """``(puerto, golpes del público, golpes del interno)``: 127.0.0.1 y 127.0.0.2 en el mismo puerto."""
    for _ in range(20):
        with contextlib.ExitStack() as pila:
            interno, g_int = pila.enter_context(_servidor("127.0.0.2", lambda h: _responder(h, _SECRETO, ctype="text/html")))
            puerto = int(interno.rsplit(":", 1)[1])
            try:
                _pub, g_pub = pila.enter_context(
                    _servidor("127.0.0.1", lambda h: _responder(h, _PUBLICO, ctype="text/html"), port=puerto))
            except OSError:
                continue                                      # ese puerto está ocupado en 127.0.0.1: otro
            yield puerto, g_pub, g_int
            return
    raise RuntimeError("sin un puerto libre a la vez en 127.0.0.1 y 127.0.0.2")


def _leer(c, n):
    datos = b""
    while len(datos) < n:
        trozo = c.recv(n - len(datos))
        if not trozo:
            raise OSError("cerrado")
        datos += trozo
    return datos


def _hasta_nul(c):
    datos = b""
    while True:
        b = _leer(c, 1)
        if b == b"\0":
            return datos
        datos += b


class _Aceptador:
    """Servidor TCP de prueba en 127.0.0.1 (puerto libre); cada conexión va a ``self._atender`` en su hilo."""

    def __init__(self):
        self._srv = socket.create_server(("127.0.0.1", 0))
        self._srv.settimeout(0.2)
        self.puerto = self._srv.getsockname()[1]
        self._fin = threading.Event()
        self._th = threading.Thread(target=self._bucle, daemon=True)
        self._th.start()

    def _bucle(self):
        while not self._fin.is_set():
            try:
                c, _a = self._srv.accept()
            except OSError:
                continue
            threading.Thread(target=self._envuelto, args=(c,), daemon=True).start()

    def _envuelto(self, c):
        c.settimeout(10)
        try:
            self._atender(c)
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self._fin.set()
        self._th.join(5)
        self._srv.close()


def _conectar_local(dns, host, port):
    ip = dns.get(host, host.strip("[]"))
    if not ip.startswith("127."):                             # nada de la prueba sale de la máquina
        return None
    try:
        return socket.create_connection((ip, port), timeout=10)
    except OSError:
        return None


def _tubos(c, up):
    ida = threading.Thread(target=ng._tubo, args=(c, up), daemon=True)
    ida.start()
    ng._tubo(up, c)
    ida.join(10)
    up.close()


class _Socks(_Aceptador):
    """Proxy SOCKS4/4a/5 de prueba. Anota ``(versión/ATYP, destino pedido)`` y la credencial; resuelve los nombres con
    SU tabla ``dns`` (el DNS del proxy). Con ``usuario`` exige usuario/clave (RFC 1929) en SOCKS5."""

    def __init__(self, dns=None, usuario=None, clave=None):
        self.dns, self.usuario, self.clave = dict(dns or {}), usuario, clave
        self.pedidos, self.credenciales = [], []
        super().__init__()

    def url(self, esquema="socks5"):
        cred = f"{self.usuario}:{self.clave}@" if self.usuario else ""
        return f"{esquema}://{cred}127.0.0.1:{self.puerto}"

    def _atender(self, c):
        version = _leer(c, 1)[0]
        if version == 5:
            metodos = _leer(c, _leer(c, 1)[0])
            if self.usuario:
                if 2 not in metodos:
                    c.sendall(b"\x05\xff")
                    return
                c.sendall(b"\x05\x02")
                _leer(c, 1)
                usuario = _leer(c, _leer(c, 1)[0]).decode()
                clave = _leer(c, _leer(c, 1)[0]).decode()
                self.credenciales.append((usuario, clave))
                ok = (usuario, clave) == (self.usuario, self.clave)
                c.sendall(b"\x01" + (b"\x00" if ok else b"\x01"))
                if not ok:
                    return
            else:
                c.sendall(b"\x05\x00")
            _v, _cmd, _r, atyp = _leer(c, 4)
            if atyp == 1:
                host = socket.inet_ntoa(_leer(c, 4))
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _leer(c, 16))
            else:
                host = _leer(c, _leer(c, 1)[0]).decode()
            port = struct.unpack("!H", _leer(c, 2))[0]
            self.pedidos.append((f"5/{atyp}", f"{host}:{port}"))
            up = _conectar_local(self.dns, host, port)
            c.sendall((b"\x05\x00" if up else b"\x05\x05") + b"\x00\x01" + bytes(6))
        elif version == 4:
            _cmd = _leer(c, 1)
            port = struct.unpack("!H", _leer(c, 2))[0]
            ip = _leer(c, 4)
            self.credenciales.append(_hasta_nul(c).decode())
            if ip[:3] == b"\0\0\0" and ip[3]:
                tipo, host = "4a", _hasta_nul(c).decode()
            else:
                tipo, host = "4", socket.inet_ntoa(ip)
            self.pedidos.append((tipo, f"{host}:{port}"))
            up = _conectar_local(self.dns, host, port)
            c.sendall((b"\x00\x5a" if up else b"\x00\x5b") + bytes(6))
        else:
            return
        if up is not None:
            _tubos(c, up)


class _ProxyTls(_Aceptador):
    """Proxy ``https://`` de prueba (TLS con un certificado propio para 127.0.0.1): dentro, solo ``CONNECT``; anota
    ``(método, destino)`` y resuelve los nombres con su tabla ``dns``. Un hilo para el socket TLS (``ng._bombear``)."""

    def __init__(self, certfile, keyfile, dns=None):
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(certfile, keyfile)
        self.dns, self.pedidos = dict(dns or {}), []
        super().__init__()

    @property
    def url(self):
        return f"https://127.0.0.1:{self.puerto}"

    def _atender(self, c):
        t = self._ctx.wrap_socket(c, server_side=True)
        cab = b""
        while b"\r\n\r\n" not in cab:
            trozo = t.recv(65536)
            if not trozo:
                return
            cab += trozo
        metodo, destino, _v = cab.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        self.pedidos.append((metodo, destino))
        host, _, puerto = destino.rpartition(":")
        up = _conectar_local(self.dns, host, int(puerto)) if metodo == "CONNECT" else None
        if up is None:
            t.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            return
        t.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        ng._bombear(t, up, 10)
        up.close()


class _Sni(_Aceptador):
    """Lee el ClientHello de TLS que le llega y anota el SNI; luego corta (el TLS falla, solo importa qué pidió)."""

    def __init__(self):
        self.snis = []
        super().__init__()

    def _atender(self, c):
        tipo, _ver, largo = struct.unpack("!BHH", _leer(c, 5))
        hola = _leer(c, largo)
        if tipo != 0x16 or hola[0] != 1:
            return
        i = 4 + 2 + 32
        i += 1 + hola[i]                                      # session_id
        i += 2 + struct.unpack("!H", hola[i:i + 2])[0]        # cipher_suites
        i += 1 + hola[i]                                      # compression_methods
        fin = i + 2 + struct.unpack("!H", hola[i:i + 2])[0]
        i += 2
        while i + 4 <= fin:
            ext, n = struct.unpack("!HH", hola[i:i + 4])
            if ext == 0:                                      # server_name
                ln = struct.unpack("!H", hola[i + 7:i + 9])[0]
                self.snis.append(hola[i + 9:i + 9 + ln].decode())
                return
            i += 4 + n
        self.snis.append(None)


@contextlib.contextmanager
def _abierto(obj):
    try:
        yield obj
    finally:
        obj.close()


def _certificado(d):
    """Certificado propio (autofirmado, para la IP 127.0.0.1) y el contexto cliente que confía en él."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    clave = ec.generate_private_key(ec.SECP256R1())
    nombre = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "proxy-de-prueba")])
    ahora = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(nombre).issuer_name(nombre).public_key(clave.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(ahora - datetime.timedelta(minutes=5))
            .not_valid_after(ahora + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(clave.public_key()), False)
            .sign(clave, hashes.SHA256()))
    certfile, keyfile = d / "proxy.pem", d / "proxy.key"
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(clave.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()))
    return str(certfile), str(keyfile), ssl.create_default_context(cafile=str(certfile))


def _clientes_con_aio():
    out = list(_CLIENTES)
    if "curl_cffi" in out:
        out.append("aio")
    return out


def _pedir_con(cliente, monkeypatch, url, **kw):
    """Un GET con ``make_fetcher`` (``curl_cffi``/``httpx``) o ``make_async_fetcher`` (``aio``), pool limpio."""
    if cliente == "aio":
        if os.environ.get("TALOS_HTTP_CLIENT", "").strip().lower() == "httpx":
            pytest.skip("con TALOS_HTTP_CLIENT=httpx no hay vía async: make_async_fetcher da None (sin respaldo httpx)")
        from talos.aio import make_async_fetcher
        _n, aget = make_async_fetcher(**kw)
        return _correr(aget(url, timeout=10))
    from talos.http import close_pool, make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    close_pool()
    try:
        _n, get = make_fetcher(**kw)
        return get(url, timeout=10)
    finally:
        close_pool()


# ==== 1) proxy http:// de salida: CONNECT a la IP revisada ===========================================================
@pytest.mark.parametrize("cliente", _clientes_con_aio())
def test_por_proxy_http_el_tunel_va_a_la_ip_revisada(monkeypatch, _publicas, cliente):
    """Control (sin la guarda): el proxy recibe el nombre y su DNS lleva al interno. Con la guarda: ``CONNECT
    127.0.0.1:puerto`` (la IP revisada) también para el HTTP plano, ``Host`` = el nombre, y el contenido es el público.
    Con ``TALOS_NETGUARD_PROXY_DNS=1`` el proxy vuelve a recibir el nombre (para uno que no admite CONNECT a una IP)."""
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        url = f"http://{_NOMBRE}:{puerto}/x"
        r = _pedir_con(cliente, monkeypatch, url, proxy=sal.url())
        assert b"SECRETO-INTERNO-42" in r.content and sal.pedidos == [("GET", url, True)] and len(g_int) == 1
        r = _pedir_con(cliente, monkeypatch, url, proxy=sal.url(), block_private=True)
        assert r.status_code == 200 and b"publico" in r.content and b"SECRETO" not in r.content
        assert sal.pedidos[1:] == [("CONNECT", f"127.0.0.1:{puerto}", True)]
        assert g_pub == [(f"{_NOMBRE}:{puerto}", "/x")] and len(g_int) == 1
        monkeypatch.setenv(ng.PROXY_DNS_ENV, "1")
        r = _pedir_con(cliente, monkeypatch, url, proxy=sal.url(), block_private=True)
        assert b"SECRETO-INTERNO-42" in r.content and sal.pedidos[-1] == ("GET", url, True) and len(g_int) == 2


@pytest.mark.parametrize("cliente", _clientes_con_aio())
def test_https_por_proxy_http_connect_a_la_ip_y_sni_con_el_nombre(monkeypatch, _publicas, cliente):
    """HTTPS por el proxy: el CONNECT va a la IP revisada y el TLS de dentro lleva el NOMBRE (SNI; el certificado se
    valida contra él). El servidor de prueba solo lee el ClientHello y corta: la petición falla, sin contenido."""
    with _abierto(_Sni()) as sni, _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        with pytest.raises(Exception):  # noqa: B017 — el TLS se corta a propósito tras el ClientHello
            _pedir_con(cliente, monkeypatch, f"https://{_NOMBRE}:{sni.puerto}/", proxy=sal.url(), block_private=True)
        assert sal.pedidos and set(sal.pedidos) == {("CONNECT", f"127.0.0.1:{sni.puerto}", True)}
        assert sni.snis and set(sni.snis) == {_NOMBRE}


def test_curl_con_proxy_del_entorno_y_guarda_pide_el_tunel_a_la_ip(monkeypatch, _publicas):
    """``http_proxy`` del entorno lo usa libcurl aunque Talos no le pase proxy: con la guarda, el salto iba por ese
    proxy con el NOMBRE (rebinding en su DNS). Ahora ``CONNECT`` a la IP revisada; ``NO_PROXY`` va directo, fijado.
    En minúsculas: fuera de Windows libcurl no lee ``HTTP_PROXY`` para ``http://`` (prueba siguiente)."""
    pytest.importorskip("curl_cffi")
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        # en minúscula: libcurl en POSIX ignora ``HTTP_PROXY`` (httpoxy) y solo lee ``http_proxy``; en Windows el
        # entorno no distingue mayúsculas y da igual
        monkeypatch.setenv("http_proxy", sal.url())
        url = f"http://{_NOMBRE}:{puerto}/x"
        r = _pedir_con("curl_cffi", monkeypatch, url, block_private=True)
        assert b"publico" in r.content and sal.pedidos == [("CONNECT", f"127.0.0.1:{puerto}", True)] and g_int == []
        monkeypatch.setenv("NO_PROXY", _NOMBRE)
        r = _pedir_con("curl_cffi", monkeypatch, url, block_private=True)
        assert b"publico" in r.content and len(sal.pedidos) == 1 and len(g_pub) == 2 and g_int == []


@pytest.mark.skipif(os.name == "nt", reason="en Windows el entorno no distingue mayúsculas: HTTP_PROXY = http_proxy")
def test_curl_fuera_de_windows_no_usa_HTTP_PROXY_en_mayusculas_y_sale_fijado(monkeypatch, _publicas):
    """libcurl no lee ``HTTP_PROXY`` para ``http://`` (defensa contra «httpoxy»: solo ``http_proxy``), y Talos sí lo
    ve (``urllib`` lee las dos). Con la guarda, el salto se fija con ``CONNECT_TO`` a la IP revisada: sin proxy, eso
    es ir directo a ella, sin pasar por el DNS de nadie."""
    pytest.importorskip("curl_cffi")
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        monkeypatch.setenv("HTTP_PROXY", sal.url())
        r = _pedir_con("curl_cffi", monkeypatch, f"http://{_NOMBRE}:{puerto}/x", block_private=True)
        assert b"publico" in r.content and sal.pedidos == [] and len(g_pub) == 1 and g_int == []


def test_proxy_dns_del_entorno(monkeypatch):
    """``TALOS_NETGUARD_PROXY_DNS`` apagado por defecto; el argumento explícito manda sobre el entorno."""
    monkeypatch.delenv("TALOS_NETGUARD_PROXY_DNS", raising=False)
    assert NetGuard().proxy_dns is False and NetGuard(proxy_dns=True).proxy_dns is True
    for si in ("1", "true", "SÍ", " on "):
        monkeypatch.setenv("TALOS_NETGUARD_PROXY_DNS", si)
        assert NetGuard().proxy_dns is True, si
    for no in ("0", "", "no", "off", "2"):
        monkeypatch.setenv("TALOS_NETGUARD_PROXY_DNS", no)
        assert NetGuard().proxy_dns is False, no
    monkeypatch.setenv("TALOS_NETGUARD_PROXY_DNS", "1")
    assert NetGuard(proxy_dns=False).proxy_dns is False


# ==== 2) SOCKS de salida =============================================================================================
@pytest.mark.parametrize("cliente", _clientes_con_aio())
def test_socks5h_con_guarda_pide_la_ip_revisada(monkeypatch, _publicas, cliente):
    """``socks5h://`` resuelve en el proxy: con la guarda se le pide la IP revisada, no el nombre. Control (curl, sin
    la guarda): el proxy recibe el nombre y su DNS lleva al interno. httpx sin la guarda necesita ``socksio`` (no es
    de Talos): sin control; con la guarda Talos abre el túnel SOCKS él mismo."""
    with _par() as (puerto, g_pub, g_int), _abierto(_Socks(dns={_NOMBRE: "127.0.0.2"})) as sx:
        url = f"http://{_NOMBRE}:{puerto}/s"
        if cliente != "httpx":
            r = _pedir_con(cliente, monkeypatch, url, proxy=sx.url("socks5h"))
            assert b"SECRETO-INTERNO-42" in r.content and sx.pedidos == [("5/3", f"{_NOMBRE}:{puerto}")]
            sx.pedidos.clear()
        r = _pedir_con(cliente, monkeypatch, url, proxy=sx.url("socks5h"), block_private=True)
        assert b"publico" in r.content and b"SECRETO" not in r.content
        assert [d for _t, d in sx.pedidos] == [f"127.0.0.1:{puerto}"] and g_pub == [(f"{_NOMBRE}:{puerto}", "/s")]


@pytest.mark.parametrize("esquema,tipo", [("socks5", "5/1"), ("socks5h", "5/1"), ("socks4", "4"), ("socks4a", "4")])
def test_guard_proxy_encadena_a_socks_con_la_ip_revisada(_publicas, esquema, tipo):
    """El proxy local del navegador encadena a SOCKS (antes: solo la ruta). CONNECT y HTTP plano llegan por el SOCKS
    a la IP revisada (dirección IPv4, nunca el nombre), con la credencial del operador; el interno no recibe nada."""
    with _par() as (puerto, g_pub, g_int), \
            _abierto(_Socks(dns={_NOMBRE: "127.0.0.2"}, usuario="usuario-prueba", clave="clave-prueba")) as sx:
        gp = ng.GuardProxy(NetGuard(), upstream=sx.url(esquema)).start()
        try:
            hp = f"{_NOMBRE}:{puerto}"
            pedido = f"GET /t HTTP/1.1\r\nHost: {hp}\r\nConnection: close\r\n\r\n".encode()
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"publico" in r and b"SECRETO" not in r
            r = _pedir(gp.url, f"GET http://{hp}/p HTTP/1.1\r\nHost: {hp}\r\n{_token(gp)}\r\n".encode())
            assert b"publico" in r and b"SECRETO" not in r
            assert sx.pedidos == [(tipo, f"127.0.0.1:{puerto}")] * 2 and g_int == []
            assert g_pub == [(hp, "/t"), (hp, "/p")]
            esperada = ("usuario-prueba", "clave-prueba") if tipo.startswith("5") else "usuario-prueba"
            assert sx.credenciales == [esperada] * 2
        finally:
            gp.close()


# ==== 3) proxy https:// de salida ====================================================================================
def test_proxy_https_de_salida_guard_proxy_y_httpx(monkeypatch, tmp_path, _publicas):
    """``https://`` como proxy: el tramo hasta él va por TLS (se verifica su certificado) y dentro el CONNECT es a la
    IP revisada. Lo encadena el proxy local del navegador (antes: solo la ruta) y lo usa httpx. Sin confiar en su
    certificado no hay túnel (502), nunca texto plano."""
    certfile, keyfile, confia = _certificado(tmp_path)
    with _par() as (puerto, g_pub, g_int), _abierto(_ProxyTls(certfile, keyfile, dns={_NOMBRE: "127.0.0.2"})) as pt:
        hp = f"{_NOMBRE}:{puerto}"
        pedido = f"GET /t HTTP/1.1\r\nHost: {hp}\r\nConnection: close\r\n\r\n".encode()
        monkeypatch.setattr(ng, "_contexto_tls_salida", ssl.create_default_context)       # no confía: 502
        gp = ng.GuardProxy(NetGuard(), upstream=pt.url).start()
        try:
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert r.startswith(b"HTTP/1.1 502") and pt.pedidos == [] and g_pub == []
            monkeypatch.setattr(ng, "_contexto_tls_salida", lambda: confia)
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"publico" in r and b"SECRETO" not in r
            r = _pedir(gp.url, f"GET http://{hp}/p HTTP/1.1\r\nHost: {hp}\r\n{_token(gp)}\r\n".encode())
            assert b"publico" in r and pt.pedidos == [("CONNECT", f"127.0.0.1:{puerto}")] * 2
        finally:
            gp.close()
        if "httpx" in _CLIENTES:
            r = _pedir_con("httpx", monkeypatch, f"http://{hp}/h", proxy=pt.url, block_private=True)
            assert b"publico" in r.content and pt.pedidos[-1] == ("CONNECT", f"127.0.0.1:{puerto}")
        assert [p for _h, p in g_pub] == ["/t", "/p"] + (["/h"] if "httpx" in _CLIENTES else []) and g_int == []


def test_curl_por_proxy_https_pide_el_tunel_a_la_ip(monkeypatch, tmp_path, _publicas):
    """curl con ``https://`` como proxy: el CONNECT (dentro del TLS hasta el proxy) va a la IP revisada. curl valida
    el certificado del proxy con su propio almacén; solo en esta prueba se le dice que no lo valide (el de prueba es
    autofirmado): lo que se mide es a quién pide el túnel."""
    pytest.importorskip("curl_cffi")
    from curl_cffi.const import CurlOpt

    import talos.http as th
    real = th._opciones_fijar

    def sin_verificar_el_proxy(fija, tunel=None):
        return {**real(fija, tunel), CurlOpt.PROXY_SSL_VERIFYPEER: 0, CurlOpt.PROXY_SSL_VERIFYHOST: 0}
    monkeypatch.setattr(th, "_opciones_fijar", sin_verificar_el_proxy)
    certfile, keyfile, _confia = _certificado(tmp_path)
    with _par() as (puerto, g_pub, g_int), _abierto(_ProxyTls(certfile, keyfile, dns={_NOMBRE: "127.0.0.2"})) as pt:
        r = _pedir_con("curl_cffi", monkeypatch, f"http://{_NOMBRE}:{puerto}/c", proxy=pt.url, block_private=True)
        assert b"publico" in r.content and pt.pedidos == [("CONNECT", f"127.0.0.1:{puerto}")]
        assert g_pub == [(f"{_NOMBRE}:{puerto}", "/c")] and g_int == []


# ==== 4) curl síncrono: primary_ip ===================================================================================
def test_curl_sync_sin_ip_revisada_no_entrega_el_contenido(monkeypatch, _publicas):
    """Fail-closed, como el aio: si curl conectara a otra IP que la revisada (una curl_cffi que dejara de leer la
    opción, o la leyera distinto), la respuesta se cierra y sube ``BlockedDestinationError``. Antes el curl síncrono
    no lo comprobaba y entregaba lo que viniera de esa otra IP."""
    pytest.importorskip("curl_cffi")
    import talos.http as th
    real = th._fijar_curl

    def desviada(sess, fija, *a):                            # curl sale a 127.0.0.2; la guarda revisó 127.0.0.1
        return real(sess, (fija[0], fija[1], ["127.0.0.2"]) if fija else fija, *a)
    with _par() as (puerto, g_pub, g_int):
        url = f"http://{_NOMBRE}:{puerto}/x"
        assert b"publico" in _pedir_con("curl_cffi", monkeypatch, url, block_private=True).content
        monkeypatch.setattr(th, "_fijar_curl", desviada)
        with pytest.raises(BlockedDestinationError, match="IP revisada"):
            _pedir_con("curl_cffi", monkeypatch, url, block_private=True)
        assert len(g_pub) == 1 and len(g_int) == 1               # llegó a pedir, pero el contenido no se entregó


# ==== 5) navegador ===================================================================================================
def test_guarda_red_encadena_a_socks_y_https(tmp_path):
    from talos.browser import TalosBrowser
    from talos.config import Config
    for proxy in ("socks5://usuario-prueba:clave-prueba@127.0.0.1:9", "https://127.0.0.1:9"):
        b = TalosBrowser(Config(block_private_networks=True, proxy=proxy, storage_dir=tmp_path / "p"))
        try:
            guard, pw = b._guarda_red()
            assert guard is not None and pw["server"] == b._guard_proxy.url and pw["bypass"] == "<-loopback>"
            assert b._guard_proxy._salida == ("127.0.0.1", 9) and "clave-prueba" not in str(pw)
        finally:
            b.stop()


def test_cdp_default_context_con_guarda_falla_cerrado(tmp_path):
    """El contexto por defecto de un navegador ajeno ya tiene su proxy: no saldría por el proxy local de la guarda.
    Antes quedaba solo la ruta (no ve los saltos de una redirección); ahora es un error claro, sin tocar el contexto."""
    from talos.browser import TalosBrowser
    from talos.config import Config

    class _Ctx:
        def __getattr__(self, nombre):
            raise AssertionError(f"no se debe tocar el contexto ajeno ({nombre})")

    class _Navegador:
        contexts = [_Ctx()]

    b = TalosBrowser(Config(block_private_networks=True, cdp_url="http://127.0.0.1:9", cdp_default_context=True,
                            storage_dir=tmp_path / "p"))
    b._cdp = _Navegador()
    try:
        with pytest.raises(RuntimeError, match="cdp_default_context"):
            with b._open_context_cdp(service_workers="allow", ignore_https_errors=False, blk_types=(),
                                     trace_label=None, identity="default"):
                pass
    finally:
        b._cdp = None
        b.stop()


_JS_WEBRTC = """async (cfg) => {
  const out = {cands: []};
  const pc1 = new RTCPeerConnection({iceServers: [{urls: `stun:127.0.0.2:${cfg.udp}`},
    {urls: `turn:127.0.0.2:${cfg.tcp}?transport=tcp`, username: 'u', credential: 'p'}]});
  const pc2 = new RTCPeerConnection();
  pc1.createDataChannel('x');
  const fin = new Promise(r => { pc1.onicecandidate = e => { if (e.candidate) out.cands.push(e.candidate.candidate);
    else r(); }; setTimeout(r, 6000); });
  const oferta = await pc1.createOffer(); await pc1.setLocalDescription(oferta);
  await pc2.setRemoteDescription(oferta);
  const resp = await pc2.createAnswer(); await pc2.setLocalDescription(resp);
  await pc1.setRemoteDescription(resp);
  await pc1.addIceCandidate({candidate: `candidate:1 1 udp 2122260223 127.0.0.2 ${cfg.udp} typ host`,
    sdpMid: '0', sdpMLineIndex: 0});
  await fin;
  await new Promise(r => setTimeout(r, 2500));
  return out;
}"""


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_webrtc_con_la_guarda_no_llega_a_redes_internas(tmp_path, _publicas):
    """Chromium real. La página (pública) arma una RTCPeerConnection con STUN y TURN/TCP en 127.0.0.2 y un candidato
    remoto falso en 127.0.0.2 (las comprobaciones ICE van por UDP a esa IP). Sin la guarda llegan datagramas UDP y la
    conexión TURN a 127.0.0.2. Con la guarda (aunque ``extra_args`` pida la política ``default``: la de la guarda va al
    final y gana) no sale ningún candidato ni ningún paquete: WebRTC solo puede ir por el proxy, que revisa."""
    from talos.browser import TalosBrowser
    from talos.config import Config
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.2", 0))
    udp.settimeout(0.2)
    tcp = socket.create_server(("127.0.0.2", 0))
    tcp.settimeout(0.2)
    datagramas, conexiones, fin = [], [], threading.Event()

    def oir():
        while not fin.is_set():
            with contextlib.suppress(OSError):
                datagramas.append(udp.recvfrom(4096)[1])

    def aceptar():
        while not fin.is_set():
            with contextlib.suppress(OSError):
                c, a = tcp.accept()
                conexiones.append(a)
                c.close()
    hilos = [threading.Thread(target=f, daemon=True) for f in (oir, aceptar)]
    for h in hilos:
        h.start()
    medido = {}
    try:
        with _servidor("127.0.0.1", lambda h: _responder(h, _PUBLICO, ctype="text/html")) as (base, _g):
            for nombre, kw in (("apagada", {}), ("guarda", {"block_private_networks": True,
                                                           "extra_args": ["--webrtc-ip-handling-policy=default"]})):
                datagramas.clear()
                conexiones.clear()
                cfg = Config(storage_dir=tmp_path / nombre / "p", evidence_dir=tmp_path / nombre / "e", **kw)
                with TalosBrowser(cfg) as b, b.context() as ctx:
                    pg = ctx.new_page()
                    pg.goto(base + "/")
                    r = pg.evaluate(_JS_WEBRTC, {"udp": udp.getsockname()[1], "tcp": tcp.getsockname()[1]})
                medido[nombre] = (len(r["cands"]), len(datagramas), len(conexiones))
    finally:
        fin.set()
        for h in hilos:
            h.join(5)
        udp.close()
        tcp.close()
    candidatos, n_udp, n_tcp = medido["apagada"]
    assert candidatos >= 1 and n_udp >= 1, medido                  # control: sin la guarda WebRTC llega a 127.0.0.2
    assert medido["guarda"] == (0, 0, 0), medido


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_navegador_con_socks5_de_salida_y_guarda(tmp_path, _publicas):
    """Chromium real con ``Config.proxy=socks5://`` y la guarda: antes solo la ruta (la redirección a una interna
    entregaba su contenido). Ahora sale por el proxy local de la guarda, encadenado al SOCKS con la IP revisada."""
    from talos import Talos
    from talos.config import Config
    with _par() as (puerto, g_pub, g_int), _abierto(_Socks()) as sx:
        def manejar(h):
            if h.path == "/salta":
                _responder(h, b"", 302, "text/html", [("Location", f"http://127.0.0.2:{puerto}/x")])
            else:
                _responder(h, _PUBLICO, ctype="text/html")
        with _servidor("127.0.0.3", manejar) as (base, _g):
            t = Talos(config=Config(block_private_networks=True, proxy=sx.url(), storage_dir=tmp_path / "p",
                                    evidence_dir=tmp_path / "e"))
            r = t.read(base + "/salta", prefer_http=False)
            assert r.ok is False and "127.0.0.2" in (r.error or "") and not r.markdown and g_int == []
            r = t.read(base + "/", prefer_http=False)
            assert r.ok and "publico" in r.markdown and g_int == []
            assert ("5/1", base.split("//")[1]) in sx.pedidos             # por el SOCKS, con la IP
            assert not any(d.startswith("127.0.0.2") for _t, d in sx.pedidos)
