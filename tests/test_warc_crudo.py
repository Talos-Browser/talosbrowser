"""WARC CRUDO de la vía del navegador (``Config.evidence_warc_raw``): el proxy MITM local (:mod:`talos.mitm`) y el
registrador (:class:`talos.warc.RawSink`).

Primero el proxy solo, con un cliente Python y servidores TLS locales que anotan los bytes exactos que reciben y
mandan (127.0.0.1, puerto libre): bytes del WARC == bytes del servidor, el certificado inválido del servidor falla,
censura, topes, guarda SSRF y proxy de salida, el orden registro→último byte. Después Chromium real."""
import base64
import contextlib
import datetime
import gzip
import hashlib
import ipaddress
import os
import socket
import ssl
import threading
import time
from pathlib import Path

import pytest

import talos.mitm as mitm_mod
import talos.netguard as ng
from talos.mitm import MitmProxy
from talos.netguard import NetGuard
from talos.warc import REDACTED, RawExchanges, RawSink

_CENT = "CENTINELA-t15-" + os.urandom(6).hex()


# ---- PKI de prueba ---------------------------------------------------------------------------------------------
class _Pki:
    """CA de prueba y certificados de servidor firmados por ella (o autofirmados)."""

    def __init__(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        self._x509, self._hashes, self._ser, self._ec, self._oid = x509, hashes, serialization, ec, NameOID
        ahora = datetime.datetime.now(datetime.timezone.utc)
        self._desde, self._hasta = ahora - datetime.timedelta(minutes=5), ahora + datetime.timedelta(days=1)
        self.clave = ec.generate_private_key(ec.SECP256R1())
        nombre = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "CA de prueba t15")])
        self.ca = (x509.CertificateBuilder().subject_name(nombre).issuer_name(nombre)
                   .public_key(self.clave.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(self._desde).not_valid_after(self._hasta)
                   .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
                   # KeyUsage, SKI y AKI: desde 3.13 ``create_default_context`` verifica con VERIFY_X509_STRICT
                   .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False,
                                                key_encipherment=False, data_encipherment=False, key_agreement=False,
                                                key_cert_sign=True, crl_sign=True, encipher_only=False,
                                                decipher_only=False), True)
                   .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.clave.public_key()), False)
                   .sign(self.clave, hashes.SHA256()))
        self.ca_pem = self.ca.public_bytes(serialization.Encoding.PEM)

    def servidor(self, d: Path, nombres=("127.0.0.1", "sitio.test"), *, propio=True, alpn=None):
        """``(contexto TLS de servidor, DER del certificado)``. ``propio=False``: autofirmado (no lo firma la CA)."""
        x509, ser = self._x509, self._ser
        clave = self._ec.generate_private_key(self._ec.SECP256R1())
        sujeto = x509.Name([x509.NameAttribute(self._oid.COMMON_NAME, nombres[0])])
        san = []
        for n in nombres:
            try:
                san.append(x509.IPAddress(ipaddress.ip_address(n)))
            except ValueError:
                san.append(x509.DNSName(n))
        cert = (x509.CertificateBuilder().subject_name(sujeto)
                .issuer_name(self.ca.subject if propio else sujeto).public_key(clave.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(self._desde)
                .not_valid_after(self._hasta).add_extension(x509.SubjectAlternativeName(san), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                    (self.clave if propio else clave).public_key()), False)
                .sign(self.clave if propio else clave, self._hashes.SHA256()))
        d.mkdir(parents=True, exist_ok=True)
        cf, kf = d / f"srv-{os.urandom(4).hex()}.pem", d / f"srv-{os.urandom(4).hex()}.key"
        cf.write_bytes(cert.public_bytes(ser.Encoding.PEM))
        kf.write_bytes(clave.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cf), str(kf))
        if alpn:
            ctx.set_alpn_protocols(list(alpn))
        return ctx, cert.public_bytes(ser.Encoding.DER)


@pytest.fixture
def pki(monkeypatch):
    """La CA de prueba, y el proxy MITM confía en ella ADEMÁS del almacén real (la verificación es la de siempre)."""
    p = _Pki()
    real = mitm_mod._contexto_tls_servidor

    def con_ca(verificar=True):
        ctx = real(verificar)
        if verificar:
            ctx.load_verify_locations(cadata=p.ca_pem.decode("ascii"))
        return ctx
    monkeypatch.setattr(mitm_mod, "_contexto_tls_servidor", con_ca)
    return p


# ---- servidor que anota los bytes ------------------------------------------------------------------------------
def _leer_peticion(s, buf: bytearray):
    """``(cabeza, cuerpo)`` de una petición con ``Content-Length`` (o sin cuerpo); ``None`` si se cerró."""
    while b"\r\n\r\n" not in buf:
        d = s.recv(65536)
        if not d:
            return None
        buf += d
    i = buf.index(b"\r\n\r\n") + 4
    cabeza = bytes(buf[:i])
    del buf[:i]
    n = 0
    for ln in cabeza.split(b"\r\n")[1:]:
        if ln.lower().startswith(b"content-length:"):
            n = int(ln.split(b":", 1)[1])
    while len(buf) < n:
        d = s.recv(65536)
        if not d:
            break
        buf += d
    cuerpo = bytes(buf[:n])
    del buf[:n]
    return cabeza, cuerpo


class _Servidor:
    """Servidor de prueba (TLS con ``ctx`` o texto plano) en 127.0.0.1:0. ``responder(cabeza, cuerpo)`` devuelve los
    bytes EXACTOS de la respuesta (``None`` = cerrar). Anota lo recibido, lo enviado, el ALPN y los fallos de TLS."""

    def __init__(self, responder, ctx=None, ws=False, host="127.0.0.1"):
        self.responder, self.ctx, self.ws = responder, ctx, ws
        self.recibido, self.enviado, self.alpn, self.fallos_tls = [], [], [], []
        self.sock = socket.create_server((host, 0))
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self._fin = threading.Event()
        self._hilo = threading.Thread(target=self._bucle, daemon=True)
        self._hilo.start()

    def _bucle(self):
        while not self._fin.is_set():
            try:
                c, _ = self.sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._atender, args=(c,), daemon=True).start()

    def _atender(self, c):
        c.settimeout(15)
        try:
            if self.ctx is not None:
                try:
                    c = self.ctx.wrap_socket(c, server_side=True)
                except (ssl.SSLError, OSError) as exc:
                    self.fallos_tls.append(type(exc).__name__)
                    return
                self.alpn.append(c.selected_alpn_protocol())
            buf = bytearray()
            while True:
                pet = _leer_peticion(c, buf)
                if pet is None:
                    return
                self.recibido.append(pet)
                if self.ws and b"upgrade: websocket" in pet[0].lower():
                    self._eco_ws(c, pet[0], buf)
                    return
                resp = self.responder(*pet)
                if resp is None:
                    return
                c.sendall(resp)
                self.enviado.append(resp)
                if b"connection: close" in pet[0].lower() or b"connection: close" in resp.split(b"\r\n\r\n")[0].lower():
                    return
                if resp[:8].upper() == b"HTTP/1.0":   # sin keep-alive el cierre marca el fin (si no, plazo contra plazo)
                    return
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                c.close()

    def _eco_ws(self, c, cabeza, buf):
        clave = [ln.split(b":", 1)[1].strip() for ln in cabeza.split(b"\r\n") if ln.lower().startswith(b"sec-websocket-key:")][0]
        acepta = base64.b64encode(hashlib.sha1(clave + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        resp = (b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                b"Sec-WebSocket-Accept: " + acepta + b"\r\n\r\n")
        c.sendall(resp)
        self.enviado.append(resp)
        while True:                                   # eco de marcos de texto cortos (enmascarados, < 126 bytes)
            while len(buf) < 2:
                d = c.recv(65536)
                if not d:
                    return
                buf += d
            op, n = buf[0] & 0x0F, buf[1] & 0x7F
            while len(buf) < 6 + n:
                d = c.recv(65536)
                if not d:
                    return
                buf += d
            masc, datos = bytes(buf[2:6]), bytes(buf[6:6 + n])
            del buf[:6 + n]
            texto = bytes(b ^ masc[i % 4] for i, b in enumerate(datos))
            if op == 8:
                return
            c.sendall(bytes([0x81, len(texto) + 4]) + b"eco:" + texto)

    def close(self):
        self._fin.set()
        self._hilo.join(5)
        self.sock.close()


@contextlib.contextmanager
def _abierto(x):
    try:
        yield x
    finally:
        x.close()


def _http(estado=200, cuerpo=b"", cab=(), razon=b"OK"):
    lineas = [b"HTTP/1.1 %d %s" % (estado, razon)] + [k + b": " + v for k, v in cab]
    if not any(k.lower() in (b"content-length", b"transfer-encoding") for k, _ in cab):
        lineas.append(b"Content-Length: %d" % len(cuerpo))
    return b"\r\n".join(lineas) + b"\r\n\r\n" + cuerpo


def _token(m: MitmProxy) -> bytes:
    return b"Proxy-Authorization: Basic " + base64.b64encode(":".join(m.credentials).encode()) + b"\r\n"


def _leer_todo(s, timeout=15) -> bytes:
    s.settimeout(timeout)
    out = b""
    while True:
        try:
            d = s.recv(65536)
        except (OSError, ssl.SSLError):
            break
        if not d:
            break
        out += d
    return out


def _tunel(m: MitmProxy, host: str, port: int, *, auth=True, tls=True):
    """Socket del cliente ya dentro del túnel (TLS con la hoja del proxy si ``tls``) o ``(None, respuesta)``."""
    s = socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=15)
    s.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n".encode() + (_token(m) if auth else b"")
              + b"\r\n")
    r = b""
    while b"\r\n\r\n" not in r:
        d = s.recv(65536)
        if not d:
            break
        r += d
    if not r.startswith(b"HTTP/1.1 200"):
        s.close()
        return None, r
    if tls:
        ctx = ssl.create_default_context(cadata=m._certs.ca_pem.decode("ascii"))
        s = ctx.wrap_socket(s, server_hostname="talos-mitm.invalid")
    return s, r


def _pedir(m: MitmProxy, host: str, port: int, peticion: bytes, **kw) -> bytes:
    s, r = _tunel(m, host, port, **kw)
    if s is None:
        return r
    with s:
        s.sendall(peticion)
        return _leer_todo(s)


@pytest.fixture
def avisos():
    """Los mensajes de ``talos.mitm`` (con un handler propio: el logger de Talos puede no propagar)."""
    import logging
    textos = []

    class _H(logging.Handler):
        def emit(self, record):
            textos.append(record.getMessage())
    h, lg = _H(logging.DEBUG), logging.getLogger("talos.mitm")
    lg.addHandler(h)
    yield textos
    lg.removeHandler(h)


@pytest.fixture
def proxy():
    abiertos = []

    def hacer(**kw):
        m = MitmProxy(**kw).start()
        abiertos.append(m)
        return m
    yield hacer
    for m in abiertos:
        m.close()


def _warc(tmp_path, crudos, nombre="c.warc.gz"):
    pytest.importorskip("warcio")
    from talos.warc import write_raw_exchanges
    return write_raw_exchanges(tmp_path / nombre, crudos)


def _registros(path, crudo=True):
    """[(tipo, cabeceras WARC, bloque crudo)], verificando los digests con warcio (``check_digests='raise'``)."""
    from warcio.archiveiterator import ArchiveIterator
    with open(path, "rb") as fh:                       # pasada 1: digests (cabeza HTTP parseada, como un lector)
        for r in ArchiveIterator(fh, check_digests="raise"):
            r.content_stream().read()
    out = []
    with open(path, "rb") as fh:
        for r in ArchiveIterator(fh, no_record_parse=crudo):
            out.append((r.rec_type, dict(r.rec_headers.headers), r.raw_stream.read()))
    return out


# ==== CA efímera y clave ========================================================================================
def test_ca_efimera_por_proxy_y_spki(proxy):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    a, b = proxy(), proxy()
    ca = x509.load_pem_x509_certificate(a._certs.ca_pem)
    spki = ca.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    assert a.spki == base64.b64encode(hashlib.sha256(spki).digest()).decode()
    assert a.spki != b.spki                                    # una CA por proxy (por contexto)
    assert a.chromium_args() == [f"--ignore-certificate-errors-spki-list={a.spki}"]
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.path_length == 0
    vence = ca.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc)
    assert vence <= datetime.timedelta(days=31)
    pw = a.playwright_proxy()
    assert pw["server"] == a.url and pw["bypass"] == "<-loopback>" and (pw["username"], pw["password"]) == a.credentials
    assert a.url.startswith("http://127.0.0.1:") and a.credentials != b.credentials
    assert not hasattr(a._certs, "ca_clave")                   # la clave de la CA no se guarda


def test_la_clave_de_la_hoja_no_toca_el_disco_en_claro(tmp_path, monkeypatch):
    """Sin ``memfd`` (Windows, o forzado): archivo temporal con la clave CIFRADA, borrado al cargar."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    monkeypatch.delattr(os, "memfd_create", raising=False)
    carpeta = tmp_path / "tmp"
    carpeta.mkdir()

    def mkdtemp(prefix=""):
        d = carpeta / (prefix + "x")
        d.mkdir()
        return str(d)
    monkeypatch.setattr(mitm_mod.tempfile, "mkdtemp", mkdtemp)
    vistos = []

    class _Ctx:
        def load_cert_chain(self, certfile, keyfile, password=None):
            vistos.append((Path(certfile).read_bytes(), Path(keyfile).read_bytes(), password))
            real.load_cert_chain(certfile, keyfile, password=password)
    real = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    clave = ec.generate_private_key(ec.SECP256R1())
    n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "t")])
    ahora = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(clave.public_key())
            .serial_number(1).not_valid_before(ahora).not_valid_after(ahora + datetime.timedelta(days=1))
            .sign(clave, hashes.SHA256()))
    via = mitm_mod._cargar_cadena(_Ctx(), cert.public_bytes(serialization.Encoding.PEM), clave)
    assert via == "archivo"
    (_cad, clave, contraseña), = vistos
    assert b"ENCRYPTED PRIVATE KEY" in clave and b"BEGIN PRIVATE KEY" not in clave
    assert isinstance(contraseña, bytes) and len(contraseña) == 32
    assert list(carpeta.rglob("*")) == []                       # ni la carpeta queda


@pytest.mark.skipif(not hasattr(os, "memfd_create"), reason="memfd solo en Linux")
def test_en_linux_la_clave_va_por_memfd():
    assert MitmProxy()._certs.via_clave == "memfd"


# ==== credencial ================================================================================================
def test_sin_su_credencial_el_proxy_responde_407(proxy, pki, tmp_path):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, b"ok"), ctx)) as srv:
        m = proxy()
        assert _tunel(m, "127.0.0.1", srv.port, auth=False)[1].startswith(b"HTTP/1.1 407")
        malo = MitmProxy()                                     # la credencial de OTRA instancia
        s = socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=10)
        s.sendall(f"CONNECT 127.0.0.1:{srv.port} HTTP/1.1\r\n".encode() + _token(malo) + b"\r\n")
        assert _leer_todo(s).startswith(b"HTTP/1.1 407")
        s.close()
        s = socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=10)
        s.sendall(f"GET http://127.0.0.1:{srv.port}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        assert _leer_todo(s).startswith(b"HTTP/1.1 407")
        s.close()
        assert srv.recibido == []


# ==== bytes crudos ==============================================================================================
def _trozos(datos: bytes, n: int) -> bytes:
    out = b""
    for i in range(0, len(datos), n):
        p = datos[i:i + n]
        out += b"%x;ext=1\r\n" % len(p) + p + b"\r\n"
    return out + b"0\r\nX-Trailer: fin\r\n\r\n"


def test_los_bytes_del_warc_son_los_que_mando_el_servidor(proxy, pki, tmp_path):
    pytest.importorskip("warcio")
    html = b"<html><body>" + b"dato crudo " * 500 + b"</body></html>"
    gz = gzip.compress(html)

    def responder(cab, cuerpo):
        if cab.startswith(b"POST"):
            return _http(201, b'{"ok":true}', [(b"content-type", b"application/json"), (b"X-Raro", b"  dos  espacios")],
                         razon=b"Created")
        return _http(200, _trozos(gz, 700), [(b"Content-Type", b"text/html"), (b"Content-Encoding", b"gzip"),
                                             (b"Transfer-Encoding", b"chunked"), (b"Connection", b"close")])
    ctx, der = pki.servidor(tmp_path)
    with _abierto(_Servidor(responder, ctx)) as srv:
        m = proxy()
        sink = RawSink()
        m.subscribe(sink)
        s, _ = _tunel(m, "127.0.0.1", srv.port)
        with s:                                                # dos peticiones por el mismo túnel (keep-alive)
            s.sendall(b"POST /api?x=1 HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                      b"Content-Length: 9\r\n\r\n{\"a\": 1}\n")
            s.sendall(b"GET /pagina HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept-Encoding: gzip\r\n\r\n")
            visto = _leer_todo(s)
    assert visto == srv.enviado[0] + srv.enviado[1]             # el navegador recibe lo mismo que mandó el servidor
    crudos = sink.snapshot()
    assert [e.method for e in crudos] == ["POST", "GET"]
    for ex, (rcab, rcuerpo), enviado in zip(crudos, srv.recibido, srv.enviado):
        assert ex.request_head + ex.request_body == rcab + rcuerpo
        assert ex.response_head + ex.response_body == enviado
        assert ex.ip == "127.0.0.1" and ex.complete and not ex.response_truncated
        assert ex.tls["verified"] is True and ex.tls["cert_sha256"] == hashlib.sha256(der).hexdigest()
    assert crudos[1].url == f"https://127.0.0.1:{srv.port}/pagina"
    assert crudos[1].response_full_sha256 == hashlib.sha256(_trozos(gz, 700)).hexdigest()
    crudos.documento = crudos[1].url
    info = _warc(tmp_path, crudos)
    regs = _registros(info.path)
    assert regs[0][0] == "warcinfo" and regs[0][1]["Talos-Capture"] == "raw"
    resp = [r for r in regs if r[0] == "response"]
    req = [r for r in regs if r[0] == "request"]
    assert [r[2] for r in resp] == srv.enviado                 # bloque del WARC == bytes del servidor
    assert [r[2] for r in req] == [a + b for a, b in srv.recibido]
    for _t, cab, _b in resp + req:
        assert cab["Talos-Capture"] == "raw" and cab["WARC-IP-Address"] == "127.0.0.1"
        assert cab["WARC-Talos-TLS-Verified"] == "true" and cab["WARC-Talos-TLS-Cert-SHA256"] == hashlib.sha256(der).hexdigest()
        assert "WARC-Cipher-Suite" in cab
    assert resp[1][1].get("Talos-Main-Document") == "true" and "Talos-Main-Document" not in resp[0][1]
    assert info.payload_sha256 == hashlib.sha256(_trozos(gz, 700)).hexdigest()
    with open(info.path, "rb") as fh:                          # un lector WARC normal saca la página (dechunk + gunzip)
        from warcio.archiveiterator import ArchiveIterator
        cuerpos = [r.content_stream().read() for r in ArchiveIterator(fh) if r.rec_type == "response"]
    assert cuerpos[1] == html


def test_respuesta_hasta_el_cierre_y_cabeza_con_lf(proxy, pki, tmp_path):
    cuerpo = b"sin largo declarado " * 100
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: b"HTTP/1.0 200 OK\nContent-Type: text/plain\n\n" + cuerpo, ctx)) as srv:
        m = proxy()
        sink = RawSink()
        m.subscribe(sink)
        visto = _pedir(m, "127.0.0.1", srv.port, b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
    assert visto == srv.enviado[0]
    ex, = sink.snapshot()
    assert ex.response_head + ex.response_body == srv.enviado[0] and ex.complete


# ==== el certificado del servidor ==============================================================================
@pytest.mark.parametrize("caso", ["autofirmado", "otro_nombre"])
def test_un_certificado_invalido_del_servidor_falla(proxy, pki, tmp_path, caso, avisos):
    if caso == "autofirmado":
        ctx, _ = pki.servidor(tmp_path, propio=False)
    else:
        ctx, _ = pki.servidor(tmp_path, nombres=("otro.test",))
    with _abierto(_Servidor(lambda c, b: _http(200, b"no debe llegar"), ctx)) as srv:
        m = proxy()
        sink = RawSink()
        m.subscribe(sink)
        with pytest.raises(ssl.SSLCertVerificationError):        # el cliente ve el certificado de rechazo
            _pedir(m, "127.0.0.1", srv.port, b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
        deadline = time.time() + 5
        while not m.errors and time.time() < deadline:
            time.sleep(0.05)
    assert srv.recibido == []                                   # ninguna petición llegó al servidor
    assert sink.snapshot() == []
    host, motivo = m.errors[-1]
    assert host == "127.0.0.1" and motivo
    assert m.last_error().host == "127.0.0.1"
    assert any("rechazada" in a for a in avisos)


def test_con_ignore_https_errors_no_valida_y_lo_dice(proxy, pki, tmp_path):
    ctx, _ = pki.servidor(tmp_path, propio=False)
    with _abierto(_Servidor(lambda c, b: _http(200, b"ok"), ctx)) as srv:
        m = proxy(verify=False)
        sink = RawSink()
        m.subscribe(sink)
        assert _pedir(m, "127.0.0.1", srv.port, b"GET / HTTP/1.1\r\nHost: a\r\nConnection: close\r\n\r\n").endswith(b"ok")
    ex, = sink.snapshot()
    assert ex.tls["verified"] is False


def test_el_contexto_hacia_el_servidor_verifica_por_defecto():
    c = mitm_mod._contexto_tls_servidor()
    assert c.verify_mode == ssl.CERT_REQUIRED and c.check_hostname
    n = mitm_mod._contexto_tls_servidor(False)
    assert n.verify_mode == ssl.CERT_NONE and not n.check_hostname


# ==== censura ===================================================================================================
def test_censura_cabeceras_secretas_y_secret_params(proxy, pki, tmp_path):
    pytest.importorskip("warcio")
    sec = _CENT + "-param"

    def responder(cab, cuerpo):
        return _http(302, b"", [(b"Set-Cookie", _CENT.encode() + b"-sc=1; Path=/"),
                                (b"set-cookie", b"otra=" + _CENT.encode() + b"-sc2;\r\n  HttpOnly"),
                                (b"Location", b"/fin?t=" + sec.encode()), (b"X-Auth-Token", b"propia-del-sitio"),
                                (b"Connection", b"close")], razon=b"Found")
    ctx, _ = pki.servidor(tmp_path)
    pet = (b"POST /login HTTP/1.1\r\nHost: a\r\nCookie: sid=" + _CENT.encode() + b"-ck\r\n"
           b"Authorization: Bearer " + _CENT.encode() + b"-auth\r\nContent-Length: %d\r\n\r\n")
    cuerpo = b"u=demo&p=" + sec.encode()
    with _abierto(_Servidor(responder, ctx)) as srv:
        m = proxy()
        censor, abierto = RawSink(secrets=[sec]), RawSink(include_secrets=True)
        m.subscribe(censor)
        m.subscribe(abierto)
        _pedir(m, "127.0.0.1", srv.port, pet % len(cuerpo) + cuerpo)
    assert _CENT.encode() in srv.recibido[0][0]                # el servidor sí recibió todo
    info = _warc(tmp_path, censor.snapshot())
    plano = gzip.decompress(info.path.read_bytes())
    assert _CENT.encode() not in plano
    assert plano.count(REDACTED.encode()) >= 6 and b"propia-del-sitio" in plano
    assert sorted(info.redacted) == ["authorization", "cookie", "secret_params", "set-cookie"]
    ex = abierto.snapshot()[0]                                  # evidence_warc_secrets: se conservan
    assert (_CENT + "-ck").encode() in ex.request_head and (_CENT + "-sc2").encode() in ex.response_head


def test_la_credencial_del_proxy_de_salida_nunca_va_al_warc():
    from talos.warc import RawExchange
    for incluir in (False, True):
        s = RawSink(include_secrets=incluir)
        s.add(RawExchange(url="http://a/", method="GET", request_head=(
            b"GET http://a/ HTTP/1.1\r\nHost: a\r\nProxy-Authorization: Basic " + _CENT.encode() + b"\r\n\r\n"),
            response_head=b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", status=200))
        ex, = s.snapshot()
        assert _CENT.encode() not in ex.request_head and "proxy-authorization" in ex.redacted


# ==== topes =====================================================================================================
def test_topes_de_numero_cuerpo_y_total(proxy, pki, tmp_path):
    pytest.importorskip("warcio")
    grande = os.urandom(300_000)
    resp = _http(200, grande)
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: resp, ctx)) as srv:
        m = proxy()
        sink = RawSink(max_n=3, body_max=100_000, total_max=150_000)
        m.subscribe(sink)
        s, _ = _tunel(m, "127.0.0.1", srv.port)
        with s:
            for i in range(5):
                s.sendall(b"GET /%d HTTP/1.1\r\nHost: a\r\n\r\n" % i)
                buf = b""
                while len(buf) < len(resp):
                    d = s.recv(65536)
                    assert d, "el proxy cortó"
                    buf += d
                assert buf == resp
    crudos = sink.snapshot()
    assert len(crudos) == 3 and crudos.omitidos == 2
    assert len(crudos[0].response_body) == 100_000 and crudos[0].response_truncated
    assert crudos[0].response_body_len == len(grande)
    assert crudos[0].response_full_sha256 == hashlib.sha256(grande).hexdigest()
    assert crudos[1].response_body == b"" and any("tope total" in a for a in crudos[1].warnings)
    regs = _registros(_warc(tmp_path, crudos).path)
    r0 = [c for t, c, _ in regs if t == "response"][0]
    assert r0["WARC-Truncated"] == "length" and r0["WARC-Talos-Original-Length"] == str(len(grande))
    assert r0["WARC-Talos-Full-Payload-Digest"] == "sha256:" + hashlib.sha256(grande).hexdigest()


def test_sin_registradores_no_junta_cuerpos(proxy, pki, tmp_path, monkeypatch):
    juntados = []
    real = mitm_mod._Cuerpo.add

    def espia(self, pieza):
        juntados.append(len(pieza))
        real(self, pieza)
    monkeypatch.setattr(mitm_mod._Cuerpo, "add", espia)
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, b"x" * 5000, [(b"Connection", b"close")]), ctx)) as srv:
        m = proxy()
        assert _pedir(m, "127.0.0.1", srv.port, b"GET / HTTP/1.1\r\nHost: a\r\n\r\n").endswith(b"x" * 5000)
    assert juntados == []


# ==== concurrencia ==============================================================================================
def test_el_registro_existe_antes_de_que_llegue_el_ultimo_byte(proxy, pki, tmp_path):
    """Carrera «el navegador ya tiene la respuesta y el registrador todavía no»: si el último byte saliera antes de
    entregar el registro, la evidencia podría capturarse sin él. Un registrador lento lo haría visible."""
    class _Lento(RawSink):
        def add(self, ex):
            time.sleep(0.3)
            super().add(ex)
    for marco in ("largo", "chunked", "cierre"):
        if marco == "largo":
            resp = _http(200, b"y" * 1000)
        elif marco == "chunked":
            resp = _http(200, _trozos(b"y" * 1000, 300), [(b"Transfer-Encoding", b"chunked")])
        else:
            resp = b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"y" * 1000
        ctx, _ = pki.servidor(tmp_path / marco)
        with _abierto(_Servidor(lambda c, b, _r=resp: _r, ctx)) as srv:
            m = proxy()
            sink = _Lento()
            m.subscribe(sink)
            s, _ = _tunel(m, "127.0.0.1", srv.port)
            with s:
                s.sendall(b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
                buf = b""
                while marco == "cierre" or len(buf) < len(resp):    # sin largo: completa recién con el cierre
                    d = s.recv(65536)
                    if not d:
                        break
                    buf += d
                assert buf == resp
                assert len(sink.snapshot()) == 1, marco             # ya estaba al llegar el último byte


def test_muchas_conexiones_a_la_vez_un_registrador(proxy, pki, tmp_path):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, c.split(b" ")[1] * 50, [(b"Connection", b"close")]), ctx)) as srv:
        m = proxy()
        sink = RawSink(max_n=10)
        m.subscribe(sink)
        vistos = []

        def uno(i):
            vistos.append(_pedir(m, "127.0.0.1", srv.port, b"GET /c%02d HTTP/1.1\r\nHost: a\r\n\r\n" % i))
        hilos = [threading.Thread(target=uno, args=(i,)) for i in range(16)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(30)
    crudos = sink.snapshot()
    assert len(vistos) == 16 and all(v.startswith(b"HTTP/1.1 200") for v in vistos)
    assert len(crudos) == 10 and crudos.omitidos == 6
    for ex in crudos:                                          # cada registro con SU respuesta (sin mezclas)
        ruta = ex.request_head.split(b" ")[1]
        assert ex.response_body == ruta * 50


def test_close_corta_las_conexiones_colgadas(proxy, pki, tmp_path):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: time.sleep(20), ctx)) as srv:    # no responde en 20 s
        m = MitmProxy().start()
        s, _ = _tunel(m, "127.0.0.1", srv.port)
        s.sendall(b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
        time.sleep(0.2)
        t0 = time.time()
        m.close()
        assert _leer_todo(s, timeout=10) == b"" and time.time() - t0 < 8
        s.close()
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=2).close()


# ==== guarda SSRF y proxy de salida =============================================================================
def test_la_guarda_niega_internas_con_403(proxy, pki, tmp_path):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, b"interna"), ctx)) as srv:
        g = NetGuard()
        m = proxy(guard=g)
        assert _tunel(m, "127.0.0.1", srv.port)[1].startswith(b"HTTP/1.1 403")
        s = socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=10)
        s.sendall(f"GET http://127.0.0.1:{srv.port}/ HTTP/1.1\r\nHost: x\r\n".encode() + _token(m) + b"\r\n")
        assert _leer_todo(s) == b""                            # HTTP plano: se corta, sin un 403 que parezca del sitio
        s.close()
        assert srv.recibido == [] and g.blocked and g.blocked[-1][0] == "127.0.0.1"


@pytest.fixture
def publicas(monkeypatch):
    """La guarda trata 127.0.0.1 como pública y ``sitio.test`` resuelve (una vez por consulta) a 127.0.0.1."""
    real = ng.blocked_reason
    consultas = []
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))

    def resolver(host, port=None):
        consultas.append(host)
        if host == "sitio.test":
            return ["127.0.0.1"] if len(consultas) == 1 else ["10.0.0.1"]     # rebinding en la 2.ª consulta
        raise ng.BlockedDestinationError(host, "no resuelve")
    monkeypatch.setattr(ng, "resolve_host", resolver)
    return consultas


def test_la_guarda_fija_la_ip_revisada(proxy, pki, tmp_path, publicas):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, b"publica", [(b"Connection", b"close")]), ctx)) as srv:
        m = proxy(guard=NetGuard())
        sink = RawSink()
        m.subscribe(sink)
        assert _pedir(m, "sitio.test", srv.port, b"GET / HTTP/1.1\r\nHost: sitio.test\r\n\r\n").endswith(b"publica")
    assert publicas == ["sitio.test"]                          # una sola resolución: el rebinding no entra
    ex, = sink.snapshot()
    assert ex.ip == "127.0.0.1" and ex.url == f"https://sitio.test:{srv.port}/" and ex.tls["verified"]


@pytest.mark.parametrize("con_guarda", [True, False])
def test_encadena_al_proxy_de_salida(proxy, pki, tmp_path, monkeypatch, con_guarda):
    from test_netguard_residuos import _ProxySalida
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None)
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"] if h == "sitio.test" else [])
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, b"via-salida", [(b"Connection", b"close")]), ctx)) as srv, \
            _abierto(_Servidor(lambda c, b: _http(200, b"plano-salida", [(b"Connection", b"close")]))) as plano, \
            _abierto(_ProxySalida(dns={"sitio.test": "127.0.0.1"})) as salida:
        m = proxy(guard=NetGuard() if con_guarda else None, upstream=salida.url())
        sink = RawSink(include_secrets=True)
        m.subscribe(sink)
        assert _pedir(m, "sitio.test", srv.port, b"GET / HTTP/1.1\r\nHost: sitio.test\r\n\r\n").endswith(b"via-salida")
        s = socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=10)
        s.sendall(f"GET http://sitio.test:{plano.port}/p HTTP/1.1\r\nHost: sitio.test:{plano.port}\r\n".encode()
                  + _token(m) + b"Connection: close\r\n\r\n")
        assert _leer_todo(s).endswith(b"plano-salida")
        s.close()
    if con_guarda:                                             # túnel hasta la IP REVISADA, también el HTTP plano
        assert salida.pedidos == [("CONNECT", f"127.0.0.1:{srv.port}", True), ("CONNECT", f"127.0.0.1:{plano.port}", True)]
    else:                                                      # sin guarda: el nombre, como Chromium con ese proxy
        assert salida.pedidos == [("CONNECT", f"sitio.test:{srv.port}", True),
                                  ("GET", f"http://sitio.test:{plano.port}/p", True)]
    t, p = sink.snapshot()
    assert t.ip == ("127.0.0.1" if con_guarda else None) and t.tls["verified"]
    assert p.url == f"http://sitio.test:{plano.port}/p" and p.ip == t.ip
    assert m.credentials[1].encode() not in p.request_head     # la credencial del navegador no viaja ni se graba
    cred_salida = base64.b64encode(b"usuario-prueba:clave-prueba")
    assert cred_salida not in p.request_head                   # la del proxy de salida, tampoco (aun con secretos)
    if con_guarda:
        assert p.request_head.startswith(b"GET /p HTTP/1.1\r\n") and b"proxy-authorization" not in p.request_head.lower()
    else:
        assert p.request_head.startswith(f"GET http://sitio.test:{plano.port}/p HTTP/1.1\r\n".encode())
        assert b"Proxy-Authorization: " + REDACTED.encode() in p.request_head and "proxy-authorization" in p.redacted


@pytest.mark.parametrize("con_guarda", [True, False])
def test_proxy_de_salida_https_tls_dentro_de_tls(proxy, pki, tmp_path, monkeypatch, con_guarda):
    """``Config.proxy=https://``: el túnel hasta el proxy ya es TLS y el del servidor va dentro (``_TlsSobreTls``):
    respuesta grande con keep-alive, WebSocket y HTTP plano, byte a byte."""
    from test_netguard_salida import _certificado, _ProxyTls
    certfile, keyfile, confia = _certificado(tmp_path)
    monkeypatch.setattr(ng, "_contexto_tls_salida", lambda: confia)
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None)
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"] if h == "sitio.test" else [])
    grande = os.urandom(300_000)
    ctx, der = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, grande), ctx, ws=True)) as srv, \
            _abierto(_Servidor(lambda c, b: _http(200, b"plano", [(b"Connection", b"close")]))) as plano, \
            _abierto(_ProxyTls(certfile, keyfile, dns={"sitio.test": "127.0.0.1"})) as pt:
        m = proxy(guard=NetGuard() if con_guarda else None, upstream=pt.url)
        sink = RawSink()
        m.subscribe(sink)
        s, _ = _tunel(m, "sitio.test", srv.port)
        with s:
            esperado = _http(200, grande)
            for i in range(2):
                s.sendall(b"GET /g%d HTTP/1.1\r\nHost: sitio.test\r\n\r\n" % i)
                buf = b""
                while len(buf) < len(esperado):
                    d = s.recv(65536)
                    assert d
                    buf += d
                assert buf == esperado
            s.sendall(b"GET /ws HTTP/1.1\r\nHost: sitio.test\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += s.recv(65536)
            masc = b"\x05\x06\x07\x08"
            s.sendall(bytes([0x81, 0x80 | 3]) + masc + bytes(b ^ masc[i % 4] for i, b in enumerate(b"tls")))
            eco = buf.split(b"\r\n\r\n", 1)[1]
            while len(eco) < 9:
                eco += s.recv(65536)
            assert eco == bytes([0x81, 7]) + b"eco:tls"
        s = socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=10)
        s.sendall(f"GET http://sitio.test:{plano.port}/p HTTP/1.1\r\nHost: sitio.test:{plano.port}\r\n".encode()
                  + _token(m) + b"\r\n")
        assert _leer_todo(s).endswith(b"plano")
        s.close()
    destino = "127.0.0.1" if con_guarda else "sitio.test"       # con la guarda, la IP revisada
    assert pt.pedidos == [("CONNECT", f"{destino}:{srv.port}"), ("CONNECT", f"{destino}:{plano.port}")]
    g0, g1, ws, p = sink.snapshot()
    for ex, enviado in ((g0, srv.enviado[0]), (g1, srv.enviado[1])):
        assert ex.response_head + ex.response_body == enviado and ex.tls["verified"]
        assert ex.tls["cert_sha256"] == hashlib.sha256(der).hexdigest()
    assert ws.websocket and ws.status == 101 and p.request_head.startswith(b"GET /p HTTP/1.1\r\n")


def test_proxy_de_salida_socks5_con_guarda(proxy, pki, tmp_path, monkeypatch):
    """``Config.proxy=socks5://`` con la guarda: el SOCKS recibe la IP revisada (ATYP 1), no el nombre."""
    from test_netguard_socks import _socks5
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None)
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"] if h == "sitio.test" else [])
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, b"via-socks", [(b"Connection", b"close")]), ctx)) as srv, \
            _socks5() as (url, pedidos):
        m = proxy(guard=NetGuard(), upstream=url)
        sink = RawSink()
        m.subscribe(sink)
        assert _pedir(m, "sitio.test", srv.port, b"GET / HTTP/1.1\r\nHost: sitio.test\r\n\r\n").endswith(b"via-socks")
    assert pedidos == [(1, "127.0.0.1", srv.port)]
    (ex,) = sink.snapshot()
    assert ex.response_head + ex.response_body == srv.enviado[0] and ex.ip == "127.0.0.1" and ex.tls["verified"]


def test_proxy_de_salida_no_admitido():
    with pytest.raises(ValueError):
        MitmProxy(upstream="ftp://h:21")


# ==== WebSocket, 1xx, mensajes ambiguos, HTTP plano ============================================================
def test_websocket_graba_el_handshake_y_deja_pasar_los_mensajes(proxy, pki, tmp_path):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(None, ctx, ws=True)) as srv:
        m = proxy()
        sink = RawSink()
        m.subscribe(sink)
        s, _ = _tunel(m, "127.0.0.1", srv.port)
        with s:
            s.sendall(b"GET /ws HTTP/1.1\r\nHost: a\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
            buf = b""
            while b"\r\n\r\n" not in buf:
                buf += s.recv(65536)
            assert buf.startswith(b"HTTP/1.1 101")
            masc = b"\x01\x02\x03\x04"
            s.sendall(bytes([0x81, 0x80 | 4]) + masc + bytes(b ^ masc[i % 4] for i, b in enumerate(b"hola")))
            eco = buf.split(b"\r\n\r\n", 1)[1]
            while len(eco) < 10:
                eco += s.recv(65536)
            assert eco == bytes([0x81, 8]) + b"eco:hola"
    ex, = sink.snapshot()
    assert ex.websocket and ex.status == 101 and ex.response_head == srv.enviado[0]
    assert any("websocket" in a for a in ex.warnings)


def test_1xx_se_reenvia_y_no_se_graba(proxy, pki, tmp_path):
    temprana = b"HTTP/1.1 103 Early Hints\r\nLink: </a.css>; rel=preload\r\n\r\n"
    final = _http(200, b"ok", [(b"Connection", b"close")])
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: temprana + final, ctx)) as srv:
        m = proxy()
        sink = RawSink()
        m.subscribe(sink)
        assert _pedir(m, "127.0.0.1", srv.port, b"GET / HTTP/1.1\r\nHost: a\r\n\r\n") == temprana + final
    ex, = sink.snapshot()
    assert ex.status == 200 and ex.response_head + ex.response_body == final


@pytest.mark.parametrize("resp", [
    b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Length: 6\r\n\r\nhola!!",
    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nhola\r\n0\r\n\r\n",
])
def test_respuesta_ambigua_corta_la_conexion(proxy, pki, tmp_path, resp):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: resp, ctx)) as srv:
        m = proxy()
        sink = RawSink()
        m.subscribe(sink)
        visto = _pedir(m, "127.0.0.1", srv.port, b"GET / HTTP/1.1\r\nHost: a\r\n\r\n")
    assert visto == b"" and sink.snapshot() == []              # ni al navegador ni a la evidencia: se corta


def test_peticion_con_te_y_cl_se_corta(proxy, pki, tmp_path):
    ctx, _ = pki.servidor(tmp_path)
    with _abierto(_Servidor(lambda c, b: _http(200, b"ok"), ctx)) as srv:
        m = proxy()
        visto = _pedir(m, "127.0.0.1", srv.port, b"POST / HTTP/1.1\r\nHost: a\r\nTransfer-Encoding: chunked\r\n"
                       b"Content-Length: 4\r\n\r\n0\r\n\r\n")
    assert visto == b"" and srv.recibido == []


def test_http_plano_en_forma_absoluta(proxy, tmp_path):
    with _abierto(_Servidor(lambda c, b: _http(200, b"plano", [(b"Connection", b"close")]))) as srv:
        m = proxy()
        sink = RawSink(include_secrets=True)
        m.subscribe(sink)
        s = socket.create_connection(("127.0.0.1", int(m.url.rsplit(":", 1)[1])), timeout=10)
        s.sendall(f"GET http://127.0.0.1:{srv.port}/x?a=1 HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n".encode()
                  + _token(m) + b"Proxy-Connection: keep-alive\r\n\r\n")
        assert _leer_todo(s).endswith(b"plano")
        s.close()
    cab, _ = srv.recibido[0]
    assert cab.startswith(b"GET /x?a=1 HTTP/1.1\r\n") and b"proxy-" not in cab.lower()
    ex, = sink.snapshot()
    assert ex.request_head == cab and ex.url == f"http://127.0.0.1:{srv.port}/x?a=1" and ex.tls is None
    assert ex.ip == "127.0.0.1"


def test_texto_plano_dentro_del_tunel(proxy, tmp_path):
    """``ws://`` (y ``http://`` por CONNECT): el túnel lleva texto plano y se graba igual, sin TLS."""
    with _abierto(_Servidor(lambda c, b: _http(200, b"tunel-plano", [(b"Connection", b"close")]))) as srv:
        m = proxy()
        sink = RawSink()
        m.subscribe(sink)
        assert _pedir(m, "127.0.0.1", srv.port, b"GET / HTTP/1.1\r\nHost: a\r\n\r\n", tls=False).endswith(b"tunel-plano")
    ex, = sink.snapshot()
    assert ex.url == f"http://127.0.0.1:{srv.port}/" and ex.tls is None


# ==== flag apagado / cableado en TalosBrowser ===================================================================
class _Alto(Exception):
    pass


def _lanzamiento(tmp_path, monkeypatch, **kw):
    from talos.browser import TalosBrowser
    from talos.config import Config
    visto = {}

    def lanzar(self, identity, prof, lanzar):
        visto.update(lanzar)
        raise _Alto()
    monkeypatch.setattr(TalosBrowser, "_lanzar_con_perfil_libre", lanzar)
    cfg = Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", **kw)
    b = TalosBrowser(cfg)
    with pytest.raises(_Alto):
        with b._open_context("default", b.profile_dir("default"), service_workers="allow",
                             ignore_https_errors=False, blk_types=()):
            pass
    b.stop()
    return visto


def test_flag_apagado_lanzamiento_identico(tmp_path, monkeypatch):
    base = _lanzamiento(tmp_path / "a", monkeypatch)
    solo = _lanzamiento(tmp_path / "b", monkeypatch, evidence_warc_raw=True)          # sin evidence_warc: nada
    warc = _lanzamiento(tmp_path / "c", monkeypatch, evidence_warc=True)
    assert base == solo == warc
    assert not any("spki" in a for a in base["args"])


def test_flag_encendido_sale_por_el_mitm_y_lo_cierra_si_falla_el_lanzamiento(tmp_path, monkeypatch):
    for kw in ({}, {"block_private_networks": True}, {"proxy": "http://u:p@127.0.0.1:9"}):
        v = _lanzamiento(tmp_path / str(len(kw)), monkeypatch, evidence_warc=True, evidence_warc_raw=True, **kw)
        spki = [a for a in v["args"] if a.startswith("--ignore-certificate-errors-spki-list=")]
        assert len(spki) == 1
        assert v["proxy"]["bypass"] == "<-loopback>" and v["proxy"]["username"] == "talos"
        with pytest.raises(OSError):                       # el lanzamiento falló: el MITM ya está cerrado
            socket.create_connection(("127.0.0.1", int(v["proxy"]["server"].rsplit(":", 1)[1])), timeout=2).close()
        if kw.get("block_private_networks"):
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in v["args"]


def test_cdp_con_modo_crudo_falla_cerrado(tmp_path):
    from talos.browser import TalosBrowser
    from talos.config import Config
    b = TalosBrowser(Config(storage_dir=tmp_path / "p", evidence_warc=True, evidence_warc_raw=True))
    b._cdp = object()
    with pytest.raises(RuntimeError, match="evidence_warc_raw"):
        with b._open_context_cdp(service_workers="allow", ignore_https_errors=False, blk_types=(), trace_label=None,
                                 identity="default"):
            pass
    b._cdp = None


def test_navrecorder_usa_el_mitm_del_contexto_y_suelta_al_cerrar_la_pagina():
    from talos.warc import NavRecorder, RawExchange

    class _Ctx:
        pass

    class _Pag:
        def __init__(self, ctx):
            self.context, self.h = ctx, {}

        def on(self, ev, fn):
            self.h.setdefault(ev, []).append(fn)
    ctx = _Ctx()
    m = ctx.talos_mitm = MitmProxy()
    try:
        pg = _Pag(ctx)
        rec = NavRecorder(secrets=[_CENT]).install(pg)
        assert m._sinks == [rec._crudo]
        rec._crudo.add(RawExchange(url=f"https://a/?t={_CENT}", method="GET",
                                   request_head=f"GET /?t={_CENT} HTTP/1.1\r\n\r\n".encode(),
                                   response_head=b"HTTP/1.1 204 No Content\r\n\r\n", status=204))
        out = rec.exchanges()
        assert isinstance(out, RawExchanges) and len(out) == 1 and _CENT not in out[0].url
        assert _CENT.encode() not in out[0].request_head and out[0].redacted == ["secret_params"]
        for fn in pg.h["close"]:
            fn(pg)
        assert m._sinks == [] and len(rec.exchanges()) == 1        # suelta, y lo juntado queda
    finally:
        m.close()
    sin = NavRecorder().install(_Pag(_Ctx()))                    # sin MITM: el WARC reconstruido de siempre
    assert sin._crudo is None and not isinstance(sin.exchanges(), RawExchanges)


def test_raw_exchanges_vacio_no_escribe():
    pytest.importorskip("warcio")
    from talos.warc import write_raw_exchanges
    with pytest.raises(ValueError):
        write_raw_exchanges("x.warc.gz", RawExchanges())


# ==== Chromium real =============================================================================================
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


_CHROMIUM = _chromium_ok()
chromium = pytest.mark.skipif(not _CHROMIUM, reason="Chromium de Playwright no disponible")

_PAGINA = (b"<!doctype html><html><head><title>crudo</title><link rel='stylesheet' href='/e.css'></head><body>"
           b"<h1 id='t'>Pagina cruda de prueba</h1><p>" + b"Texto de relleno para la lectura. " * 20 + b"</p>"
           b"<script>fetch('/api').then(r=>r.text()).then(t=>{document.getElementById('t').dataset.api=t})</script>"
           b"</body></html>")


def _sitio(cab, cuerpo):
    ruta = cab.split(b" ")[1]
    if ruta.startswith(b"/e.css"):
        return _http(200, b"h1{color:#123}", [(b"Content-Type", b"text/css")])
    if ruta.startswith(b"/api"):
        return _http(200, b'{"dato":1}', [(b"Content-Type", b"application/json")])
    if ruta.startswith(b"/favicon"):
        return _http(404, b"", razon=b"Not Found")
    return _http(200, _trozos(gzip.compress(_PAGINA), 512), [(b"Content-Type", b"text/html; charset=utf-8"),
                                                             (b"Content-Encoding", b"gzip"),
                                                             (b"Transfer-Encoding", b"chunked")])


def _cfg(tmp_path, **kw):
    from talos.config import Config, Headless
    return Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                  provenance_ledger=tmp_path / "procedencia.jsonl", min_delay_ms=0, max_delay_ms=0, **kw)


@chromium
def test_navegador_warc_crudo_coincide_con_lo_enviado(pki, tmp_path, monkeypatch):
    pytest.importorskip("warcio")
    from talos import Talos
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    ctx, der = pki.servidor(tmp_path)
    with _abierto(_Servidor(_sitio, ctx)) as srv:
        url = f"https://127.0.0.1:{srv.port}/pagina"
        r = Talos(config=_cfg(tmp_path, evidence_warc=True, evidence_warc_raw=True)).read(
            url, prefer_http=False, evidence=True)
    assert r.ok, r.error
    ev = r.evidence
    regs = _registros(ev.warc_path)
    assert regs[0][1]["Talos-Capture"] == "raw"
    resp = {c["WARC-Target-URI"]: (c, b) for t, c, b in regs if t == "response"}
    principal = resp[url]
    assert principal[0].get("Talos-Main-Document") == "true" and principal[0]["WARC-IP-Address"] == "127.0.0.1"
    # Chromium puede pedir algo por su cuenta mientras tanto (medido una vez en Linux 3.11:
    # https://www.google.com/async/folae…) y el WARC crudo lo graba también, porque es tráfico del navegador: lo byte a
    # byte se compara solo con lo de la máquina de pruebas.
    base = f"https://127.0.0.1:{srv.port}/"
    enviados = set(srv.enviado)
    for u, (c, bloque) in resp.items():                        # TODO lo grabado es byte a byte lo que mandó el servidor
        if not u.startswith(base):
            continue
        assert bloque in enviados, c["WARC-Target-URI"]
        assert c["Talos-Capture"] == "raw" and c["WARC-Talos-TLS-Cert-SHA256"] == hashlib.sha256(der).hexdigest()
    assert f"https://127.0.0.1:{srv.port}/e.css" in resp and f"https://127.0.0.1:{srv.port}/api" in resp
    recibidos = {a + b for a, b in srv.recibido}
    for t, c, bloque in regs:
        if t == "request" and c.get("WARC-Target-URI", "").startswith(base):
            assert bloque in recibidos


@chromium
def test_navegador_certificado_invalido_falla_y_no_sale_nada(pki, tmp_path, monkeypatch, avisos):
    pytest.importorskip("warcio")
    from talos import Talos
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    ctx, _ = pki.servidor(tmp_path, propio=False)
    with _abierto(_Servidor(_sitio, ctx)) as srv:
        r = Talos(config=_cfg(tmp_path, evidence_warc=True, evidence_warc_raw=True)).read(
            f"https://127.0.0.1:{srv.port}/", prefer_http=False, evidence=True)
    assert not r.ok
    assert "ERR_CERT" in (r.error or ""), r.error
    assert srv.recibido == []
    # OpenSSL 3 dice «self-signed»; el 1.1.1 de Python 3.10 en Windows, «self signed»
    assert any("rechazada" in a and ("self-signed" in a or "self signed" in a) for a in avisos), avisos


@chromium
def test_navegador_http2_baja_a_http11_y_sin_proxy_negocia_h2(pki, tmp_path, monkeypatch):
    """Medición: un servidor que ofrece ``h2`` y ``http/1.1`` por ALPN. Por el MITM, Chromium y el servidor hablan
    HTTP/1.1 (lo que se graba); sin el MITM, Chromium elige ``h2``."""
    pytest.importorskip("warcio")
    from playwright.sync_api import sync_playwright
    from talos import Talos
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    ctx, _ = pki.servidor(tmp_path, alpn=("h2", "http/1.1"))
    with _abierto(_Servidor(lambda c, b: _http(200, _PAGINA, [(b"Content-Type", b"text/html")]), ctx)) as srv:
        r = Talos(config=_cfg(tmp_path, evidence_warc=True, evidence_warc_raw=True)).read(
            f"https://127.0.0.1:{srv.port}/", prefer_http=False, evidence=True)
        assert r.ok and set(srv.alpn) == {"http/1.1"}, (r.error, srv.alpn)
        srv.alpn.clear()
        with sync_playwright() as pw:
            b = pw.chromium.launch(headless=True)
            try:
                pg = b.new_page(ignore_https_errors=True)
                with contextlib.suppress(Exception):           # el servidor de prueba no sabe hablar h2
                    pg.goto(f"https://127.0.0.1:{srv.port}/", timeout=8000)
            finally:
                b.close()
        assert "h2" in srv.alpn, srv.alpn


@chromium
def test_navegador_websocket_y_http_plano(pki, tmp_path, monkeypatch):
    """Chromium real: un ``wss://`` (handshake grabado, mensajes pasan) y un ``http://`` plano por el MITM."""
    pytest.importorskip("warcio")
    from talos.browser import TalosBrowser
    from talos.warc import NavRecorder, write_raw_exchanges
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    ctx, _ = pki.servidor(tmp_path)
    pagina = _http(200, b"<html><body><p id='w'>...</p></body></html>", [(b"Content-Type", b"text/html")])
    with _abierto(_Servidor(lambda c, b: pagina, ctx, ws=True)) as wss, \
            _abierto(_Servidor(lambda c, b: pagina)) as plano:
        cfg = _cfg(tmp_path, evidence_warc=True, evidence_warc_raw=True)
        with TalosBrowser(cfg) as b, b.context() as c:
            pg = c.new_page()
            rec = NavRecorder().install(pg)
            pg.goto(f"https://127.0.0.1:{wss.port}/")
            eco = pg.evaluate("""(u) => new Promise((ok, no) => { const w = new WebSocket(u);
                w.onopen = () => w.send('hola'); w.onmessage = e => { ok(e.data); w.close(); };
                w.onerror = () => no('ws error'); setTimeout(() => no('ws tiempo'), 8000); })""",
                              f"wss://127.0.0.1:{wss.port}/ws")
            pg.goto(f"http://127.0.0.1:{plano.port}/plano")
            crudos = rec.exchanges()
            mitm = c.talos_mitm
        assert eco == "eco:hola"
    urls = [e.url for e in crudos]
    assert f"http://127.0.0.1:{plano.port}/plano" in urls
    ws, = [e for e in crudos if e.websocket]
    assert ws.status == 101 and ws.url == f"https://127.0.0.1:{wss.port}/ws"
    assert ws.response_head in wss.enviado
    info = write_raw_exchanges(tmp_path / "ws.warc.gz", crudos)
    regs = _registros(info.path)
    assert any(c.get("Talos-Resource-Type") == "websocket" for t, c, _ in regs)
    with pytest.raises(OSError):                               # al cerrar el contexto se cerró su MITM
        socket.create_connection(("127.0.0.1", int(mitm.url.rsplit(":", 1)[1])), timeout=2).close()


@chromium
def test_navegador_guarda_bloquea_la_redireccion_a_una_interna(pki, tmp_path, monkeypatch):
    """Con ``block_private_networks`` el MITM revisa cada destino (la ruta de Playwright no ve los saltos de una
    redirección): la «pública» (127.0.0.1) redirige a una interna (127.0.0.2) y la interna no recibe nada."""
    pytest.importorskip("warcio")
    from talos import Talos
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    real = ng.blocked_reason
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))
    ctx_int, _ = pki.servidor(tmp_path / "i", nombres=("127.0.0.2",))
    ctx_pub, _ = pki.servidor(tmp_path / "p")
    with _abierto(_Servidor(lambda c, b: _http(200, b"<html><body>SECRETO INTERNO</body></html>"), ctx_int,
                            host="127.0.0.2")) as interna:
        salto = f"https://127.0.0.2:{interna.port}/x".encode()
        with _abierto(_Servidor(lambda c, b: _http(302, b"", [(b"Location", salto)], razon=b"Found"), ctx_pub)) as pub:
            r = Talos(config=_cfg(tmp_path, evidence_warc=True, evidence_warc_raw=True,
                                  block_private_networks=True)).read(f"https://127.0.0.1:{pub.port}/",
                                                                     prefer_http=False, evidence=True)
            assert pub.recibido                                # la pública sí
    assert interna.recibido == [] and interna.fallos_tls == []  # a la interna no llegó ni el TLS
    assert not r.ok and "SECRETO INTERNO" not in (r.raw_html or "") + (r.markdown or ""), r.error


@chromium
@pytest.mark.parametrize("con_guarda", [False, True])
def test_navegador_receta_de_acceso_sin_secretos_en_el_warc_crudo(pki, tmp_path, monkeypatch, con_guarda):
    """El centinela de ``test_secretos`` sobre HTTPS por el MITM: contraseña (``secret_params``), cookies de sesión
    y renovadas solo aparecen censuradas; la query y la cabecera propia del sitio, como en el WARC reconstruido."""
    pytest.importorskip("warcio")
    import test_secretos as ts
    from http.server import ThreadingHTTPServer
    from talos import RecipeRunner, Talos
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    if con_guarda:
        real = ng.blocked_reason
        monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))
    ctx, _ = pki.servidor(tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ts._Sitio)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        base = f"https://127.0.0.1:{srv.server_address[1]}"
        cfg = _cfg(tmp_path, evidence_warc=True, evidence_warc_raw=True, secret_params=("p",),
                   block_private_networks=con_guarda)
        rr = RecipeRunner(Talos(config=cfg))
        ok = rr.run(ts._receta(base, escribe=False), "q", params={"u": "demo", "p": ts.PWD})
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)
    assert ok.ok and ok.data.get("estado") == "VIGENTE", ok.error
    warcs = list(cfg.evidence_dir.glob("*.warc.gz"))
    assert warcs, "sin WARC: la prueba no miró nada"
    regs = _registros(warcs[0])
    assert all(c.get("Talos-Capture") == "raw" for t, c, _ in regs)
    assert any(t == "request" and bl.startswith(b"POST /login") for t, _c, bl in regs)
    hits = ts._archivos_con_centinela(cfg.evidence_dir)
    ts._afirmar_sin_fugas(hits, ts.POR_DISENO)
    planos = b"".join(gzip.decompress(w.read_bytes()) for w in warcs)
    assert ts.CK.encode() not in planos and ts.PWD.encode() not in planos and REDACTED.encode() in planos
