"""Proxy MITM local para el WARC CRUDO de la vía del navegador (opt-in: ``Config.evidence_warc`` y
``Config.evidence_warc_raw``).

Chromium no expone los bytes que viajan: el WARC del navegador de :mod:`talos.warc` es una reconstrucción desde
Playwright. En el modo crudo, el navegador de ESE contexto sale por :class:`MitmProxy` (127.0.0.1, puerto libre,
credencial aleatoria de la instancia), que termina el TLS del navegador con un certificado propio y abre otro hasta el
servidor; así ve cada petición y respuesta HTTP/1.1 tal como viajan dentro del TLS y las entrega a los registradores
suscritos (:class:`talos.warc.RawSink`, uno por página con ``NavRecorder``), que las escriben marcadas
``Talos-Capture: raw``. Sin registradores no junta nada: solo releva.

Garantías (cada una con su prueba en ``tests/test_warc_crudo.py``):

- **CA efímera por proxy** (un proxy por contexto, o sea por lanzamiento de Chromium): ECDSA P-256 generada en RAM con
  ``cryptography``; su clave privada se descarta tras firmar la única hoja. La clave de la hoja solo está en claro en
  RAM: OpenSSL la lee cifrada (PKCS#8 con una clave aleatoria que no sale del proceso) desde un ``memfd`` en Linux o,
  donde no hay, desde un archivo temporal que se borra en el acto. Chromium la acepta SOLO por
  ``--ignore-certificate-errors-spki-list=<SPKI de la CA>`` en SU línea de comandos (requiere ``--user-data-dir``, que
  el perfil persistente ya pasa): nada va al almacén del sistema ni al perfil, y otro Chromium no la acepta.
- **Valida el certificado real del servidor** (y el nombre) con el almacén de Python/OpenSSL (``SSL_CERT_FILE`` lo
  cambia; si está vacío, ``certifi``). Si no valida, le presenta al navegador un certificado autofirmado que no está
  en la lista: Chromium falla con ``net::ERR_CERT_AUTHORITY_INVALID`` como fallaría sin el proxy, no sale ninguna
  petición y el motivo real queda en :attr:`MitmProxy.errors` y en el log. Con ``ignore_https_errors=True`` en el
  contexto hace lo mismo que el navegador (no valida) y el registro lo dice (``WARC-Talos-TLS-Verified: false``).
- **Guarda SSRF** (``Config.block_private_networks``): revisa cada destino como :class:`talos.netguard.GuardProxy`
  (:meth:`NetGuard.check_host`: todas las IP del DNS, conecta a la revisada sin segunda resolución; ``403`` al
  ``CONNECT`` de un destino bloqueado) y **encadena** a ``Config.proxy`` (``http://``, ``https://``, SOCKS) con
  :func:`talos.netguard.open_tunnel`, a la IP revisada, igual que ``GuardProxy``. El HTTP plano por un proxy
  ``http(s)://`` que resuelve el nombre va en forma absoluta, una petición por conexión.
- La credencial ``Proxy-Authorization`` del navegador nunca se reenvía ni se graba; la del proxy de salida va
  censurada (``Proxy-Authorization`` es cabecera secreta en :mod:`talos.warc`).

Límites (medidos; ver docs/GUIA.md):

- Solo HTTP/1.1: el proxy ofrece ``http/1.1`` por ALPN al navegador y al servidor. Un servidor con HTTP/2 recibe
  HTTP/1.1 (sin el proxy, Chromium negocia ``h2``); uno que solo hable HTTP/2 falla. HTTP/3 no aplica (con proxy,
  Chromium no usa QUIC).
- El TLS hacia el servidor es el de Python (OpenSSL), no el de Chromium: huella TLS (JA3/JA4) distinta, sin
  completar cadenas por AIA (una cadena incompleta que Chromium aceptaría, aquí falla) y sin revocación.
- WebSocket: se graban la petición de handshake y el ``101``; los mensajes pasan sin grabarse.
- Las respuestas informativas ``1xx`` (``100``, ``103``) se reenvían y no se graban.
- Lo que Talos sirve sin red (la caché de recursos, ``route.fulfill``) no pasa por aquí.
- Con ``cdp_url`` no se puede (el navegador ya está lanzado sin el switch): :class:`talos.browser.TalosBrowser` lo
  rechaza."""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import select
import socket
import socketserver
import ssl
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, List, Optional, Tuple
from urllib.parse import urlsplit

from . import netguard as ng
from .errors import TalosError
from .warc import RawExchange

log = logging.getLogger("talos.mitm")

_407 = (b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"talos-mitm\"\r\n"
        b"Content-Length: 0\r\nConnection: close\r\n\r\n")
_CAB_MAX = 256 * 1024              # cabeza de una petición o respuesta
_LINEA_MAX = 16 * 1024             # línea de tamaño de un trozo chunked (con sus extensiones) o de un trailer
_MARGEN_TAPADO = 4096              # cuerpo de petición: bytes de más para tapar un secreto que cae en el corte
_HOJA = "talos-mitm.invalid"
_SALTO_PROXY = (b"proxy-authorization", b"proxy-connection")


class MitmError(TalosError, RuntimeError):
    """El proxy MITM no pudo abrir la conexión segura con el servidor (``host``, ``reason``)."""

    def __init__(self, host: str, reason: str):
        self.host, self.reason = host, reason
        super().__init__(f"evidence_warc_raw: {host}: {reason}")


class _Malformado(ValueError):
    """Un mensaje HTTP que el proxy no puede delimitar sin ambigüedad: se corta la conexión."""


# ---- certificados ----------------------------------------------------------------------------------------------
def _cargar_cadena(ctx: ssl.SSLContext, cadena_pem: bytes, clave: Any) -> str:
    """Carga en ``ctx`` la cadena y la clave SIN que la clave toque el disco en claro: va cifrada (PKCS#8 con una
    clave aleatoria que solo vive en este proceso) y por un ``memfd`` en Linux; donde no hay ``memfd``, por un archivo
    temporal (carpeta privada) que se borra al terminar de cargar. Devuelve ``"memfd"`` o ``"archivo"``."""
    from cryptography.hazmat.primitives import serialization
    contraseña = secrets.token_bytes(32)
    clave_pem = clave.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.BestAvailableEncryption(contraseña))
    memfd = getattr(os, "memfd_create", None)
    if memfd is not None and os.path.isdir("/proc/self/fd"):
        fds: List[int] = []
        try:
            rutas = []
            for datos in (cadena_pem, clave_pem):
                fd = memfd("talos-mitm", getattr(os, "MFD_CLOEXEC", 0))
                fds.append(fd)
                vista = memoryview(datos)
                while vista:
                    vista = vista[os.write(fd, vista):]
                rutas.append(f"/proc/self/fd/{fd}")
            ctx.load_cert_chain(rutas[0], rutas[1], password=contraseña)
            return "memfd"
        except OSError:
            pass                                       # /proc sin montar u otro fallo: la vía del archivo
        finally:
            for fd in fds:
                os.close(fd)
    carpeta = tempfile.mkdtemp(prefix="talos-mitm-")   # 0700 en POSIX; en Windows, dentro del TEMP del usuario
    rutas = [os.path.join(carpeta, "cadena.pem"), os.path.join(carpeta, "clave.pem")]
    try:
        for ruta, datos in zip(rutas, (cadena_pem, clave_pem)):
            fd = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(datos)
        ctx.load_cert_chain(rutas[0], rutas[1], password=contraseña)
        return "archivo"
    finally:
        for ruta in rutas:
            try:
                os.remove(ruta)
            except OSError:
                pass
        try:
            os.rmdir(carpeta)
        except OSError:
            pass


def _contexto_navegador(cadena_pem: bytes, clave: Any) -> Tuple[ssl.SSLContext, str]:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_alpn_protocols(["http/1.1"])
    via = _cargar_cadena(ctx, cadena_pem, clave)
    return ctx, via


class _Certificados:
    """CA efímera + la hoja con la que el proxy habla con el navegador + un certificado de RECHAZO (autofirmado, fuera
    de la lista de Chromium) para cuando el del servidor no valida. La clave de la CA se descarta al firmar."""

    def __init__(self):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        ahora = datetime.now(timezone.utc)
        desde, hasta = ahora - timedelta(hours=1), ahora + timedelta(days=30)

        def _nombre(cn):
            return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

        def _uso(**si):
            campos = dict(digital_signature=False, content_commitment=False, key_encipherment=False,
                          data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
                          encipher_only=False, decipher_only=False)
            campos.update(si)
            return x509.KeyUsage(**campos)

        ca_clave = ec.generate_private_key(ec.SECP256R1())
        ca_nombre = _nombre("TalosBrowser CA efimera (proxy MITM local)")
        ca = (x509.CertificateBuilder().subject_name(ca_nombre).issuer_name(ca_nombre)
              .public_key(ca_clave.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(desde).not_valid_after(hasta)
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
              .add_extension(_uso(key_cert_sign=True, crl_sign=True), True)
              .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_clave.public_key()), False)
              .sign(ca_clave, hashes.SHA256()))
        hoja_clave = ec.generate_private_key(ec.SECP256R1())
        hoja = (x509.CertificateBuilder().subject_name(_nombre(_HOJA)).issuer_name(ca_nombre)
                .public_key(hoja_clave.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(desde).not_valid_after(hasta)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                .add_extension(_uso(digital_signature=True), True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(_HOJA)]), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_clave.public_key()), False)
                .sign(ca_clave, hashes.SHA256()))
        del ca_clave                                   # la CA no firma nada más: su clave no se guarda
        rechazo_clave = ec.generate_private_key(ec.SECP256R1())
        rechazo = (x509.CertificateBuilder().subject_name(_nombre("talos-mitm-rechazo.invalid"))
                   .issuer_name(_nombre("talos-mitm-rechazo.invalid")).public_key(rechazo_clave.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(desde).not_valid_after(hasta)
                   .sign(rechazo_clave, hashes.SHA256()))
        spki = ca.public_key().public_bytes(serialization.Encoding.DER,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
        self.spki = base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")
        self.ca_pem = ca.public_bytes(serialization.Encoding.PEM)
        pem = serialization.Encoding.PEM
        self.contexto, self.via_clave = _contexto_navegador(hoja.public_bytes(pem) + self.ca_pem, hoja_clave)
        self.rechazo, _ = _contexto_navegador(rechazo.public_bytes(pem), rechazo_clave)


def _contexto_tls_servidor(verificar: bool = True) -> ssl.SSLContext:
    """Contexto TLS del proxy hacia el servidor: verifica certificado y nombre (almacén del sistema de OpenSSL;
    ``certifi`` si está vacío), ALPN ``http/1.1``. ``verificar=False`` solo con ``ignore_https_errors``. Se puede
    sustituir en pruebas."""
    ctx = ssl.create_default_context()
    if verificar and not ctx.cert_store_stats().get("x509_ca"):
        try:                                           # contenedor sin almacén cargado: las raíces de Mozilla
            import certifi
            ctx.load_verify_locations(certifi.where())
        except Exception:  # noqa: BLE001 — sin certifi, OpenSSL con lo que tenga (capath perezoso)
            pass
    if not verificar:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


# ---- TLS sobre TLS (proxy de salida https://) ------------------------------------------------------------------
class _TlsSobreTls:
    """TLS hasta el servidor sobre un transporte que ya es TLS (el túnel de un proxy ``https://``), con
    ``ssl.SSLObject`` y ``MemoryBIO``. Expone lo que usa el relevo (``recv``, ``sendall``, ``pending``, ``fileno``…)."""

    def __init__(self, transporte: Any, ctx: ssl.SSLContext, server_hostname: str):
        self._t = transporte
        self._in, self._out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self._obj = ctx.wrap_bio(self._in, self._out, server_hostname=server_hostname)
        self._hacer(self._obj.do_handshake)

    def _vaciar(self) -> None:
        datos = self._out.read()
        if datos:
            self._t.sendall(datos)

    def _hacer(self, fn: Callable, *args):
        while True:
            try:
                r = fn(*args)
                self._vaciar()
                return r
            except ssl.SSLWantReadError:
                self._vaciar()
                datos = self._t.recv(65536)
                if datos:
                    self._in.write(datos)
                else:
                    self._in.write_eof()

    def recv(self, n: int) -> bytes:
        try:
            return self._hacer(self._obj.read, n)
        except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
            return b""

    def sendall(self, datos: bytes) -> None:
        vista = memoryview(datos)
        while vista:
            vista = vista[self._hacer(self._obj.write, vista):]

    def pending(self) -> int:
        afuera = self._t.pending() if isinstance(self._t, ssl.SSLSocket) else 0
        return self._obj.pending() or self._in.pending or afuera

    def fileno(self) -> int:
        return self._t.fileno()

    def settimeout(self, t: Optional[float]) -> None:
        self._t.settimeout(t)

    def shutdown(self, how: int) -> None:
        self._t.shutdown(how)

    def close(self) -> None:
        self._t.close()

    def version(self):
        return self._obj.version()

    def cipher(self):
        return self._obj.cipher()

    def getpeercert(self, binary_form: bool = False):
        return self._obj.getpeercert(binary_form)


# ---- lectura y delimitación HTTP/1.1 -----------------------------------------------------------------------------
class _Lector:
    """Lectura con búfer sobre un socket (o :class:`_TlsSobreTls`). ``antes_de_leer`` (opcional) se llama antes de
    cada lectura que puede bloquear: el relevo vacía ahí lo pendiente hacia el otro lado."""

    def __init__(self, s: Any, inicial: bytes = b""):
        self.s = s
        self.buf = bytearray(inicial)
        self.antes_de_leer: Optional[Callable[[], None]] = None

    def _llenar(self) -> bool:
        if self.antes_de_leer is not None:
            self.antes_de_leer()
        datos = self.s.recv(65536)
        if not datos:
            return False
        self.buf += datos
        return True

    def cabeza(self, maximo: int = _CAB_MAX) -> Optional[bytes]:
        """Hasta la línea vacía (incluida); ``None`` si se cerró sin mandar nada."""
        desde = 0
        while True:
            i, j = self.buf.find(b"\r\n\r\n", desde), self.buf.find(b"\n\n", desde)
            fins = [x for x in ((i, 4), (j, 2)) if x[0] >= 0]
            if fins:
                k, n = min(fins)
                out = bytes(self.buf[:k + n])
                del self.buf[:k + n]
                return out
            if len(self.buf) > maximo:
                raise _Malformado("cabecera demasiado larga")
            desde = max(0, len(self.buf) - 3)
            if not self._llenar():
                if not self.buf:
                    return None
                raise _Malformado("conexión cerrada a mitad de la cabecera")

    def linea(self, maximo: int = _LINEA_MAX) -> bytes:
        while True:
            i = self.buf.find(b"\n")
            if i >= 0:
                out = bytes(self.buf[:i + 1])
                del self.buf[:i + 1]
                return out
            if len(self.buf) > maximo:
                raise _Malformado("línea demasiado larga")
            if not self._llenar():
                raise _Malformado("conexión cerrada a mitad de una línea")

    def hasta(self, n: int) -> bytes:
        """Hasta ``n`` bytes (al menos uno), o ``b""`` si se cerró."""
        if not self.buf and not self._llenar():
            return b""
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


def _cabeceras(cabeza: bytes) -> Tuple[str, List[Tuple[str, str]]]:
    lineas = cabeza.decode("latin-1").replace("\r\n", "\n").split("\n")
    out: List[Tuple[str, str]] = []
    for ln in lineas[1:]:
        if not ln:
            continue
        if ln[:1] in (" ", "\t"):
            if not out:
                raise _Malformado("continuación sin cabecera")
            out[-1] = (out[-1][0], out[-1][1] + " " + ln.strip())
            continue
        nombre, sep, valor = ln.partition(":")
        if not sep or not nombre.strip() or nombre != nombre.strip():
            raise _Malformado("cabecera ilegible")
        out.append((nombre, valor.strip()))
    return lineas[0], out


def _valores(cab: List[Tuple[str, str]], nombre: str) -> List[str]:
    return [v for k, v in cab if k.lower() == nombre]


def _largo(cab: List[Tuple[str, str]]) -> Optional[int]:
    vals = {x.strip() for v in _valores(cab, "content-length") for x in v.split(",")}
    if not vals:
        return None
    if len(vals) != 1 or not (next(iter(vals)).isascii() and next(iter(vals)).isdigit()):
        raise _Malformado("Content-Length ambiguo")
    return int(next(iter(vals)))


def _es_chunked(cab: List[Tuple[str, str]]) -> Optional[bool]:
    """``None`` sin ``Transfer-Encoding``; ``True`` si la última codificación es ``chunked``."""
    te = _valores(cab, "transfer-encoding")
    if not te:
        return None
    codigos = [c.strip().lower() for c in ",".join(te).split(",") if c.strip()]
    return bool(codigos) and codigos[-1] == "chunked"


def _marco_peticion(cab: List[Tuple[str, str]]):
    chunked = _es_chunked(cab)
    if chunked is not None:
        if not chunked or _valores(cab, "content-length"):
            raise _Malformado("Transfer-Encoding de petición ambiguo")
        return "chunked"
    return _largo(cab) or 0


def _marco_respuesta(metodo: str, estado: int, cab: List[Tuple[str, str]]):
    if metodo == "HEAD" or 100 <= estado < 200 or estado in (204, 304):
        return 0
    chunked = _es_chunked(cab)
    if chunked is not None:
        return "chunked" if chunked else "cierre"
    n = _largo(cab)
    return "cierre" if n is None else n


def _conexion(cab: List[Tuple[str, str]]) -> set:
    return {t.strip().lower() for v in _valores(cab, "connection") for t in v.split(",")}


class _Cuerpo:
    """Lo que se guarda de un cuerpo (hasta ``tope``) y cuánto viajó; con ``sha`` también el sha256 de TODO."""
    __slots__ = ("tope", "datos", "total", "sha")

    def __init__(self, tope: int, sha: bool = False):
        self.tope, self.datos, self.total = tope, bytearray(), 0
        self.sha = hashlib.sha256() if sha else None

    def add(self, pieza: bytes) -> None:
        self.total += len(pieza)
        if self.sha is not None:
            self.sha.update(pieza)
        falta = self.tope - len(self.datos)
        if falta > 0:
            self.datos += pieza[:falta]


class _Salida:
    """Lo que va hacia el otro extremo, juntado y enviado antes de cada lectura que puede bloquear."""

    def __init__(self, s: Any):
        self.s, self.buf = s, bytearray()

    def add(self, datos: bytes) -> None:
        self.buf += datos
        if len(self.buf) >= 65536:
            self.vaciar()

    def vaciar(self) -> None:
        if self.buf:
            datos = bytes(self.buf)
            self.buf.clear()
            self.s.sendall(datos)


def _relevar_cuerpo(lector: _Lector, salida: _Salida, marco, cuerpo: Optional[_Cuerpo],
                    antes_del_final: Optional[Callable[[], None]] = None) -> bool:
    """Copia el cuerpo delimitado por ``marco`` (bytes, ``"chunked"`` o ``"cierre"``) tal cual, guardándolo en
    ``cuerpo``. ``antes_del_final`` corre ANTES de que salga el último byte (el registro existe antes de que el
    navegador tenga la respuesta completa). ``False`` si la conexión se cortó antes del final. Ante un mensaje que no
    se puede delimitar (:class:`_Malformado`) no se vacía lo pendiente: la conexión se corta."""
    lector.antes_de_leer = salida.vaciar
    try:
        completo = _copiar_cuerpo(lector, salida, marco, cuerpo, antes_del_final)
    finally:
        lector.antes_de_leer = None
    salida.vaciar()
    return completo


def _copiar_cuerpo(lector: _Lector, salida: _Salida, marco, cuerpo: Optional[_Cuerpo],
                   antes_del_final: Optional[Callable[[], None]]) -> bool:
    def _pasar(pieza: bytes, final: bool = False) -> None:
        if cuerpo is not None:
            cuerpo.add(pieza)
        if final and antes_del_final is not None:
            antes_del_final()
        salida.add(pieza)

    if marco == "cierre":
        while True:
            pieza = lector.hasta(65536)
            if not pieza:
                if antes_del_final is not None:
                    antes_del_final()
                return True
            _pasar(pieza)
    if marco == "chunked":
        while True:
            ln = lector.linea()
            tamaño_txt = ln.split(b";", 1)[0].strip()
            if not tamaño_txt or any(c not in b"0123456789abcdefABCDEF" for c in tamaño_txt):
                raise _Malformado("tamaño de trozo ilegible")      # ni signo, ni espacios, ni «0x»
            tamaño = int(tamaño_txt, 16)
            if tamaño == 0:
                _pasar(ln)
                while True:                             # trailers hasta la línea vacía
                    t = lector.linea()
                    if t in (b"\r\n", b"\n"):
                        _pasar(t, final=True)
                        return True
                    _pasar(t)
            _pasar(ln)
            falta = tamaño + 2                          # datos + CRLF
            while falta > 0:
                pieza = lector.hasta(min(falta, 65536))
                if not pieza:
                    return False
                falta -= len(pieza)
                _pasar(pieza)
    falta = int(marco)
    if falta == 0:
        if antes_del_final is not None:
            antes_del_final()
        return True
    while falta > 0:
        pieza = lector.hasta(min(falta, 65536))
        if not pieza:
            return False
        falta -= len(pieza)
        _pasar(pieza, final=falta == 0)
    return True


def _pendiente(s: Any) -> int:
    try:
        return int(s.pending()) if hasattr(s, "pending") else 0
    except Exception:  # noqa: BLE001
        return 0


def _bombear(a: Any, b: Any, idle: float) -> None:
    """Copia en los dos sentidos con un solo hilo (WebSocket tras el ``101``): un socket TLS no se lee y escribe desde
    dos hilos a la vez. Termina si un lado cierra, ante un error o tras ``idle`` s sin datos."""
    otro = {id(a): b, id(b): a}
    while True:
        listos = [s for s in (a, b) if _pendiente(s)]
        if not listos:
            listos = select.select([a, b], [], [], idle)[0]
            if not listos:
                return
        for s in listos:
            try:
                datos = s.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                continue
            except OSError:
                return
            if not datos:
                return
            try:
                otro[id(s)].sendall(datos)
            except OSError:
                return


def _cerrar(*socks: Any) -> None:
    for s in socks:
        if s is not None:
            try:
                s.close()
            except OSError:
                pass


def _autoridad(esquema: str, host: str, puerto: int) -> str:
    h = ng.normalize_host(host)
    h = f"[{h}]" if ":" in h else h
    defecto = {"https": 443, "http": 80}[esquema]
    return f"{esquema}://{h}" + ("" if puerto == defecto else f":{puerto}")


# ---- el proxy ----------------------------------------------------------------------------------------------------
class MitmProxy:
    """Proxy MITM local (``127.0.0.1``, puerto libre) por el que sale UN navegador en el modo crudo. ``CONNECT``
    (TLS o texto plano dentro del túnel, p. ej. ``ws://``) y peticiones en forma absoluta (``http://``).

    ``guard``: la :class:`~talos.netguard.NetGuard` del navegador (``Config.block_private_networks``) o ``None``.
    ``upstream``: ``Config.proxy`` (ver :func:`~talos.netguard.upstream_supported`; otro esquema → ``ValueError``).
    ``verify``: validar el certificado del servidor (``False`` solo si el contexto pidió ``ignore_https_errors``).
    Siempre exige su credencial aleatoria (:attr:`credentials`; ``407`` sin ella): otro proceso del equipo no puede
    salir por él ni meter tráfico en la evidencia."""

    es_mitm_talos = True        # NavRecorder.install solo se suscribe a esto (no a un doble de pruebas)

    def __init__(self, guard: Optional[ng.NetGuard] = None, *, upstream: Optional[str] = None, verify: bool = True,
                 connect_timeout: float = 15.0, idle_timeout: float = 120.0):
        if upstream and not ng.upstream_supported(upstream):
            raise ValueError("evidence_warc_raw: el proxy local solo encadena a un proxy http://, https:// o "
                             "socks4/4a/5/5h (Config.proxy)")
        self.guard = guard
        self._upstream = str(upstream) if upstream else None
        u = urlsplit(self._upstream) if self._upstream else None
        self._upstream_http = bool(u and u.scheme.lower() == "http")    # forma absoluta: como GuardProxy, solo http://
        self.verify = bool(verify)
        self._ctx_salida = _contexto_tls_servidor(self.verify)
        self._certs = _Certificados()
        self.credentials = ("talos", secrets.token_urlsafe(24))
        self._esperado = ("Basic " + base64.b64encode(":".join(self.credentials).encode()).decode()).encode()
        self._connect_timeout, self._idle = float(connect_timeout), float(idle_timeout)
        self.errors: List[Tuple[str, str]] = []
        self._sinks: List[Any] = []
        self._abiertos: set = set()
        self._mu = threading.Lock()
        self._antesala = ng._Antesala()
        dueño = self

        class _H(socketserver.BaseRequestHandler):
            def handle(self):  # noqa: D401
                dueño._atender(self.request)

        class _S(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = False

        self._srv = _S(("127.0.0.1", 0), _H)
        self._hilo: Optional[threading.Thread] = None

    # -- API ---------------------------------------------------------------------------------------------------
    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    @property
    def spki(self) -> str:
        """SHA-256 (base64) de la clave pública de la CA efímera, la que Chromium acepta por la línea de comandos."""
        return self._certs.spki

    def chromium_args(self) -> List[str]:
        return [f"--ignore-certificate-errors-spki-list={self._certs.spki}"]

    def playwright_proxy(self) -> dict:
        """Config de proxy de Playwright: todo por este proxy, también loopback (``<-loopback>``)."""
        return {"server": self.url, "bypass": "<-loopback>", "username": self.credentials[0],
                "password": self.credentials[1]}

    def subscribe(self, sink: Any) -> None:
        with self._mu:
            if sink not in self._sinks:
                self._sinks.append(sink)

    def unsubscribe(self, sink: Any) -> None:
        with self._mu:
            if sink in self._sinks:
                self._sinks.remove(sink)

    def last_error(self) -> Optional[MitmError]:
        with self._mu:
            return MitmError(*self.errors[-1]) if self.errors else None

    def start(self) -> "MitmProxy":
        if self._hilo is None:
            self._hilo = threading.Thread(target=self._srv.serve_forever, name="talos-mitm-proxy", daemon=True)
            self._hilo.start()
        return self

    def close(self) -> None:
        if self._hilo is not None:
            self._srv.shutdown()
            self._hilo.join(5)
            self._hilo = None
        self._srv.server_close()
        with self._mu:
            abiertos, self._abiertos = list(self._abiertos), set()
            self._sinks = []
        for s in abiertos:                              # conexiones que el navegador dejó colgadas: shutdown despierta
            try:                                        # al hilo bloqueado en recv (en Linux, close solo no)
                s.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError):
                pass
        _cerrar(*abiertos)

    def __enter__(self) -> "MitmProxy":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    # -- internos ----------------------------------------------------------------------------------------------
    def _anotar(self, *socks: Any) -> None:
        with self._mu:
            self._abiertos.update(s for s in socks if s is not None)

    def _soltar(self, *socks: Any) -> None:
        with self._mu:
            for s in socks:
                self._abiertos.discard(s)
        _cerrar(*socks)

    def _error(self, host: str, motivo: str) -> None:
        with self._mu:
            self.errors.append((host, motivo))
            del self.errors[:-50]
        log.warning("evidence_warc_raw: conexión segura con %s rechazada: %s", host, motivo)

    def _registradores(self) -> Tuple[List[Any], int]:
        """(registradores, tope de lo que se junta por cuerpo; 0 = no juntar cuerpos)."""
        with self._mu:
            sinks = list(self._sinks)
        if not sinks:
            return [], 0
        quieren = [s for s in sinks if s.wants()]
        tope = max((int(getattr(s, "body_max", 0)) for s in quieren), default=0)
        return sinks, (tope + _MARGEN_TAPADO if quieren else 0)

    def _entregar(self, sinks: List[Any], ex: RawExchange) -> None:
        for s in sinks:
            try:
                s.add(ex)
            except Exception as exc:  # noqa: BLE001 — un registrador roto no corta la navegación
                log.warning("evidence_warc_raw: registrador falló (%s)", type(exc).__name__)

    def _autorizado(self, cab: List[Tuple[str, str]]) -> bool:
        for v in _valores(cab, "proxy-authorization"):
            return hmac.compare_digest(v.strip().encode("latin-1"), self._esperado)
        return False

    def _abrir(self, host: str, puerto: int, plano: bool) -> Tuple[Any, bytes, Optional[str], bool]:
        """``(socket, bytes ya llegados, IP, forma_absoluta)`` hasta ``host:puerto`` con la misma política que
        :class:`~talos.netguard.GuardProxy`: la guarda revisa (``BlockedDestinationError``), se conecta a la IP
        revisada o se pide el túnel al proxy de salida hasta ella. ``forma_absoluta``: HTTP plano por un proxy
        ``http(s)://`` que resuelve el nombre (el socket va al proxy). ``OSError`` si no conecta."""
        ips: Optional[List[str]] = None
        if self.guard is not None:
            ips = self.guard.check_host(host, puerto)
            if ips is None and self._upstream is None:          # exento sin salida: el DNS del operador
                try:
                    ips = ng.resolve_host(ng.normalize_host(host), puerto)
                except ng.BlockedDestinationError as exc:        # no resuelve: 502 como GuardProxy, no 403
                    raise OSError(exc.reason) from None
        if self._upstream is not None:
            por_nombre = not ips or (self.guard is not None and self.guard.proxy_dns)
            if plano and por_nombre and self._upstream_http:
                u = urlsplit(self._upstream)
                s = socket.create_connection((u.hostname, u.port or ng._PUERTO_SALIDA["http"]),
                                             timeout=self._connect_timeout)
                s.settimeout(self._idle)
                return s, b"", None, True
            negado: Optional[BaseException] = None
            for destino in ([host] if por_nombre else ips):
                try:
                    s, sobra = ng.open_tunnel(self._upstream, destino, puerto, self._connect_timeout)
                    s.settimeout(self._idle)
                    ip = ng.parse_ip(destino)
                    return s, sobra, (str(ip) if ip is not None else None), False
                except ng.ProxyTunnelError as exc:
                    negado = exc                                 # otra IP revisada puede servir
                except (OSError, ValueError) as exc:
                    negado = exc
                    break                                        # el proxy no responde: otra IP no cambia nada
            if isinstance(negado, ng.ProxyTunnelError):
                log.warning("evidence_warc_raw: el proxy de salida negó el túnel (%s)%s", negado, "" if por_nombre
                            else f"; si no admite CONNECT a una IP, {ng.PROXY_DNS_ENV}=1 le deja resolver el nombre")
            raise OSError(f"el proxy de salida no abrió el túnel ({type(negado).__name__})")
        if ips is None:                                          # sin guarda ni salida: por nombre, como Chromium
            s = socket.create_connection((ng.normalize_host(host), puerto), timeout=self._connect_timeout)
        else:
            s = ng._conectar(ips, puerto, self._connect_timeout)
        s.settimeout(self._idle)
        try:
            ip = str(s.getpeername()[0]).split("%", 1)[0]
        except OSError:
            ip = None
        return s, b"", ip, False

    def _tls_servidor(self, up: Any, nombre: str) -> Any:
        if isinstance(up, ssl.SSLSocket):                        # proxy de salida https://: TLS dentro de TLS
            return _TlsSobreTls(up, self._ctx_salida, nombre)
        return self._ctx_salida.wrap_socket(up, server_hostname=nombre)

    def _atender(self, cli: socket.socket) -> None:
        cli.settimeout(min(self._idle, self._antesala.plazo))    # antes de la credencial: cupo y plazo cortos
        self._antesala.entrar(cli)
        self._anotar(cli)
        tomados: List[Any] = [cli]
        try:
            lector = _Lector(cli)
            cabeza = lector.cabeza()
            self._antesala.salir(cli)
            cli.settimeout(self._idle)
            if cabeza is None:
                return
            primera, cab = _cabeceras(cabeza)
            partes = primera.split(" ")
            if len(partes) != 3:
                cli.sendall(ng._400)
                return
            metodo, destino, version = partes
            if not self._autorizado(cab):
                cli.sendall(_407)
                return
            if metodo.upper() != "CONNECT":
                self._atender_plano(cli, lector, cabeza, tomados)
                return
            host, _, puerto = destino.rpartition(":")
            if not host or not (puerto.isascii() and puerto.isdigit() and 0 < int(puerto) < 65536):
                cli.sendall(ng._400)
                return
            port = int(puerto)
            try:
                up, sobra, ip, _abs = self._abrir(host, port, plano=False)
            except ng.BlockedDestinationError:
                cli.sendall(ng._403)
                return
            except (OSError, ValueError):
                cli.sendall(ng._502)
                return
            tomados.append(up)
            self._anotar(up)
            cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            if lector.buf:                                       # nada debe llegar antes del 200
                return
            primero = cli.recv(1, socket.MSG_PEEK)
            if not primero:
                return
            nombre = ng.normalize_host(host)
            if primero[:1] != b"\x16":                            # texto plano dentro del túnel (ws://, http://)
                self._relevar(cli, up, _Lector(cli), _Lector(up, sobra), _autoridad("http", host, port), ip, None)
                return
            if sobra:
                return
            try:
                up_tls = self._tls_servidor(up, nombre)
            except (ssl.SSLError, ssl.CertificateError, OSError) as exc:
                motivo = getattr(exc, "verify_message", None) or getattr(exc, "reason", None) or type(exc).__name__
                self._error(nombre, str(motivo))
                try:                                             # el navegador ve un certificado que no acepta
                    tomados.append(self._certs.rechazo.wrap_socket(cli, server_side=True))
                except (ssl.SSLError, OSError):
                    pass
                return
            tomados.append(up_tls)
            self._anotar(up_tls)
            try:
                cli_tls = self._certs.contexto.wrap_socket(cli, server_side=True)
            except (ssl.SSLError, OSError):
                return
            tomados.append(cli_tls)
            self._anotar(cli_tls)
            tls = {"version": up_tls.version(), "cipher": (up_tls.cipher() or ("",))[0], "verified": self.verify}
            try:
                der = up_tls.getpeercert(binary_form=True)
                tls["cert_sha256"] = hashlib.sha256(der).hexdigest() if der else ""
            except (ValueError, ssl.SSLError):
                pass
            self._relevar(cli_tls, up_tls, _Lector(cli_tls), _Lector(up_tls), _autoridad("https", host, port), ip, tls)
        except (OSError, ValueError):                            # incluye _Malformado y ssl.SSLError
            pass
        finally:
            self._antesala.salir(cli)
            self._soltar(*tomados)

    def _relevar(self, cli: Any, up: Any, l_cli: _Lector, l_up: _Lector, origen: str, ip: Optional[str],
                 tls: Optional[dict]) -> None:
        """Peticiones y respuestas HTTP/1.1 en orden por un túnel (keep-alive incluido), tal cual."""
        while True:
            cabeza = l_cli.cabeza()
            if cabeza is None:
                return
            primera, cab = _cabeceras(cabeza)
            partes = primera.split(" ")
            if len(partes) != 3 or not partes[2].startswith("HTTP/1."):
                raise _Malformado("línea de petición ilegible")
            objetivo = partes[1] if partes[1].startswith("/") else "/"
            seguir = self._intercambio(cli, up, l_cli, l_up, cabeza, primera, cab, origen + objetivo, ip, tls)
            if not seguir:
                return

    def _intercambio(self, cli: Any, up: Any, l_cli: _Lector, l_up: _Lector, cabeza: bytes, primera: str,
                     cab: List[Tuple[str, str]], url: str, ip: Optional[str], tls: Optional[dict],
                     cabeza_enviada: Optional[bytes] = None) -> bool:
        """Un intercambio: reenvía la petición (``cabeza_enviada`` si se reescribió) y su cuerpo, después la
        respuesta, y lo entrega a los registradores antes del último byte. ``True`` si la conexión sigue."""
        metodo = primera.split(" ", 1)[0].upper()
        sinks, tope = self._registradores()
        inicio = datetime.now(timezone.utc)
        enviada = cabeza if cabeza_enviada is None else cabeza_enviada
        cuerpo_req = _Cuerpo(tope) if tope else None
        hacia_up = _Salida(up)
        hacia_up.add(enviada)
        marco = _marco_peticion(cab)
        if not _relevar_cuerpo(l_cli, hacia_up, marco, cuerpo_req):
            return False
        while True:                                               # 1xx informativas: se reenvían, no se graban
            rcab_bytes = l_up.cabeza()
            if rcab_bytes is None:
                return False
            estado_linea, rcab = _cabeceras(rcab_bytes)
            partes = estado_linea.split(" ", 2)
            if (len(partes) < 2 or not partes[0].startswith("HTTP/1.") or len(partes[1]) != 3
                    or not (partes[1].isascii() and partes[1].isdigit())):
                raise _Malformado("línea de estado ilegible")
            estado = int(partes[1])
            if 100 <= estado < 200 and estado != 101:
                cli.sendall(rcab_bytes)
                continue
            break
        ex = None
        if sinks:
            ex = RawExchange(url=url, method=metodo, request_head=enviada,
                             request_body=bytes(cuerpo_req.datos) if cuerpo_req else b"",
                             request_body_len=cuerpo_req.total if cuerpo_req else 0, response_head=rcab_bytes,
                             status=estado, ip=ip, started_at=inicio, tls=tls)
            if cuerpo_req is None and marco not in (0, "chunked"):
                ex.request_body_len = int(marco)
        hacia_cli = _Salida(cli)
        if estado == 101:                                        # WebSocket (u otro Upgrade): handshake y túnel
            if ex is not None:
                ex.websocket = True
                ex.warnings.append("websocket: se graba el handshake; los mensajes no se graban")
                self._entregar(sinks, ex)
            hacia_cli.add(rcab_bytes)
            hacia_cli.vaciar()
            for s, lector in ((cli, l_up), (up, l_cli)):         # lo que ya estaba en los búferes
                if lector.buf:
                    s.sendall(bytes(lector.buf))
                    lector.buf.clear()
            _bombear(cli, up, self._idle)
            return False
        rmarco = _marco_respuesta(metodo, estado, rcab)
        cuerpo_resp = _Cuerpo(tope, sha=True) if (ex is not None and tope) else (
            _Cuerpo(0, sha=True) if ex is not None else None)

        def _final() -> None:
            if ex is not None:
                ex.response_body = bytes(cuerpo_resp.datos)
                ex.response_body_len = cuerpo_resp.total
                ex.response_full_sha256 = cuerpo_resp.sha.hexdigest()
                self._entregar(sinks, ex)

        hacia_cli.add(rcab_bytes)
        completo = _relevar_cuerpo(l_up, hacia_cli, rmarco, cuerpo_resp, _final)
        if not completo:
            if ex is not None:
                ex.complete = False
                _final()
            return False
        cierra = ("close" in _conexion(cab) or "close" in _conexion(rcab) or rmarco == "cierre"
                  or (partes[0] == "HTTP/1.0" and "keep-alive" not in _conexion(rcab))
                  or (_es_chunked(rcab) is not None and _valores(rcab, "content-length")))
        return not cierra

    def _atender_plano(self, cli: socket.socket, lector: _Lector, cabeza: bytes, tomados: List[Any]) -> None:
        """HTTP plano en forma absoluta (``GET http://host/ruta``): una conexión de salida por petición (cada una
        puede ir a otro host), sin las cabeceras del proxy local."""
        while True:
            primera, cab = _cabeceras(cabeza)
            metodo, destino, version = primera.split(" ")
            u = urlsplit(destino)
            if u.scheme.lower() != "http" or not u.hostname or not version.startswith("HTTP/1."):
                cli.sendall(ng._400)
                return
            puerto = u.port or 80
            try:
                up, sobra, ip, absoluta = self._abrir(u.hostname, puerto, plano=True)
            except ng.BlockedDestinationError:
                return                                           # sin respuesta: un 403 parecería del sitio
            except (OSError, ValueError):
                cli.sendall(ng._502)
                return
            tomados.append(up)
            self._anotar(up)
            ruta = (u.path or "/") + (("?" + u.query) if u.query else "")
            if absoluta:
                objetivo = f"http://{ng._canonico(u.hostname)}" + (f":{u.port}" if u.port else "") + ruta
                extra = [ln.encode("latin-1") for ln in ng._auth_basic(self._upstream)]
            else:
                objetivo, extra = ruta, []
            lineas = cabeza.split(b"\n")
            fin = b"\r" if lineas[0].endswith(b"\r") else b""
            nuevas = [f"{metodo} {objetivo} {version}".encode("latin-1") + fin]
            for ln in lineas[1:]:
                if ln.split(b":", 1)[0].strip().lower() not in _SALTO_PROXY:
                    nuevas.append(ln)
            enviada = b"\n".join(nuevas)
            if extra:                                            # antes de la línea vacía del final
                cuerpo_cab, cola = enviada.rstrip(b"\r\n"), enviada[len(enviada.rstrip(b"\r\n")):]
                enviada = cuerpo_cab + b"".join(b"\r\n" + e for e in extra) + cola
            seguir = self._intercambio(cli, up, lector, _Lector(up, sobra), cabeza, primera, cab,
                                       _autoridad("http", u.hostname, puerto) + ruta, ip, None,
                                       cabeza_enviada=enviada)
            self._soltar(up)
            tomados.remove(up)
            if not seguir:
                return
            cabeza = lector.cabeza()                             # la conexión ya se autenticó en su primera petición
            if cabeza is None:
                return
