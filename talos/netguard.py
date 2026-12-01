"""Guarda contra SSRF (opt-in: ``Config.block_private_networks``): Talos no sale hacia redes internas.

Un agente engañado (prompt injection) que controla una URL puede pedir ``http://127.0.0.1:<puerto>``, la red interna
o ``169.254.169.254`` (metadatos de la nube). Con la guarda encendida esos destinos fallan con
:class:`BlockedDestinationError` (``ok=False`` y un error claro en ``read``), nunca con contenido.

Qué se bloquea (IPv4 e IPv6): loopback, privadas (RFC 1918), link-local, CGNAT ``100.64/10``, reservadas y de
documentación, multicast, no especificadas (``0.0.0.0``, ``::``), ULA ``fc00::/7``, site-local, IPv4 mapeada o
compatible en IPv6, 6to4, Teredo y NAT64 hacia una IPv4 bloqueada; además ``localhost`` y ``*.localhost`` y todo lo
que ``ipaddress`` no considere global. El host se normaliza como lo hace un navegador (NFKC, puntos ideográficos,
punto final, corchetes, zona IPv6) y se leen las formas raras de IPv4 (``2130706433``, ``0x7f.1``, ``0177.0.0.1``,
``127.1``). Un host con ``%XX`` se bloquea: curl y el navegador lo decodifican (``%31%32%37.0.0.2`` es 127.0.0.2) y
``urlsplit`` no. Un nombre se resuelve y se revisan TODAS sus IP; si no resuelve, se bloquea (fail-closed: la guarda no
deja pasar lo que no puede verificar).

Dónde se aplica (cada salto): las redirecciones y autoenvíos de :func:`talos.httpflow.send` (``make_fetcher``/
``make_requester(block_private=True)``), el fast-path, ``read`` y el navegador. En el camino HTTP la conexión va a
la IP que se revisó, así que un rebinding de DNS entre la revisión y la conexión no cambia el destino: sin proxy
(o con ``socks5``/``socks4``, que resuelven aquí) curl con ``CURLOPT_RESOLVE`` y httpx con un backend de red propio;
con un proxy de salida que resolvería el nombre (``http://``, ``https://``, ``socks5h``, ``socks4a``, también el del
entorno) el túnel se le pide a esa IP (``CONNECT <ip>:<puerto>`` o SOCKS con la IP: curl ``CURLOPT_CONNECT_TO``,
httpx y el proxy local con :func:`open_tunnel`) con ``Host``/SNI = el nombre, y el HTTP plano va también por ese
túnel. Sin proxy, curl (sync y aio) comprueba ``primary_ip`` tras conectar: otra IP, sin contenido. En el navegador
hay dos capas: una ruta de contexto que aborta lo bloqueado (error claro, también ``file://``) y un proxy local
(:class:`GuardProxy`) por el que sale TODO el tráfico del navegador, porque la ruta de Playwright no ve los saltos
de una redirección (medido, 1.61) ni el DNS que hace Chromium; el proxy resuelve una vez, revisa y conecta a esa IP.
Con ``Config.proxy`` (``http://``, ``https://`` o SOCKS) ese proxy local encadena al de salida (con su
autenticación), hasta la IP revisada, y nunca sale directo. Chromium arranca con
``--webrtc-ip-handling-policy=disable_non_proxied_udp``: WebRTC no manda UDP y solo sale por el proxy (TCP, revisado).
También en :mod:`talos.download` (``download(block_private=True)``; ``fetch_file`` la hereda del contexto) y en
``talos.aio.make_async_fetcher(block_private=True)``, donde la IP revisada se fija POR TAREA aunque las corrutinas
compartan la ``AsyncSession``.

Residuos (documentados): con ``TALOS_NETGUARD_PROXY_DNS=1`` (para un proxy de salida que no admite ``CONNECT`` a una
IP, o que lo niega al puerto 80 del HTTP plano, como Squid con su ``deny CONNECT !SSL_ports`` de fábrica) el proxy
recibe el NOMBRE y un rebinding en su DNS vuelve a estar abierto; un host de ``private_network_allow`` queda exento
por nombre (su DNS es de confianza del operador; con proxy lo resuelve el proxy); con ``cdp_url`` Talos no lanza el
navegador, así que WebRTC depende de cómo se lanzó (lo avisa el log), y ``cdp_default_context`` con la guarda es un
error (ese contexto ya tiene su proxy); un esquema de proxy que el proxy local no encadena deja el navegador solo con
la ruta (con aviso)."""
from __future__ import annotations

import base64
import hmac
import ipaddress
import logging
import os
import re
import secrets
import select
import socket
import socketserver
import ssl
import threading
import time
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from .errors import TalosError

log = logging.getLogger("talos.netguard")

class BlockedDestinationError(TalosError, RuntimeError):
    """El destino es una red interna (o no se pudo verificar) y ``block_private_networks`` está encendido."""

    def __init__(self, host: str, reason: str):
        self.host = host
        self.reason = reason
        super().__init__(f"destino bloqueado por block_private_networks: {host} ({reason})")


_V4 = [(ipaddress.ip_network(n), m) for n, m in (
    ("0.0.0.0/8", "no especificada / «esta red»"), ("10.0.0.0/8", "privada"), ("100.64.0.0/10", "CGNAT"),
    ("127.0.0.0/8", "loopback"), ("169.254.0.0/16", "link-local (metadatos de nube)"), ("172.16.0.0/12", "privada"),
    ("192.0.0.0/24", "reservada IETF"), ("192.0.2.0/24", "documentación"), ("192.88.99.0/24", "relay 6to4"),
    ("192.168.0.0/16", "privada"), ("198.18.0.0/15", "pruebas de rendimiento"), ("198.51.100.0/24", "documentación"),
    ("203.0.113.0/24", "documentación"), ("224.0.0.0/4", "multicast"), ("240.0.0.0/4", "reservada"))]
_V6 = [(ipaddress.ip_network(n), m) for n, m in (
    ("::/128", "no especificada"), ("::1/128", "loopback"), ("::ffff:0:0/96", "IPv4 mapeada en IPv6"),
    ("::/96", "IPv4 compatible en IPv6"), ("100::/64", "descarte"), ("64:ff9b:1::/48", "NAT64 local"),
    ("2001::/32", "Teredo"), ("2001:db8::/32", "documentación"), ("2002::/16", "6to4"), ("fc00::/7", "ULA"),
    ("fe80::/10", "link-local"), ("fec0::/10", "site-local"), ("ff00::/8", "multicast"))]
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_PUNTOS = str.maketrans({"。": ".", "．": ".", "｡": "."})   # separadores de etiqueta de IDNA


def normalize_host(host: str) -> str:
    """El host como lo ve un navegador: NFKC, puntos ideográficos → ``.``, minúsculas, sin corchetes, sin zona IPv6
    ni punto final."""
    h = unicodedata.normalize("NFKC", str(host or "")).translate(_PUNTOS).strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if "%" in h and ":" in h:                       # fe80::1%eth0 → la zona no cambia la clase de la dirección
        h = h.split("%", 1)[0]
    return h.rstrip(".")


def _parte_v4(p: str) -> Optional[int]:
    if p[:2] in ("0x", "0X"):
        digs = p[2:]
        if digs == "":
            return 0
        return int(digs, 16) if all(c in "0123456789abcdefABCDEF" for c in digs) else None
    if not p.isascii() or not p.isdigit():
        return None
    return int(p, 8) if (len(p) > 1 and p[0] == "0" and all(c in "01234567" for c in p)) else (
        None if (len(p) > 1 and p[0] == "0") else int(p, 10))


def parse_ipv4_loose(host: str) -> Optional[ipaddress.IPv4Address]:
    """IPv4 con el parser de URL de WHATWG (el de Chromium): 1 a 4 partes en decimal, octal (``0`` delante) o hex
    (``0x``); la última llena los bytes que faltan (``127.1`` = ``127.0.0.1``, ``2130706433`` = ``127.0.0.1``).
    ``None`` si no es una IPv4 en ninguna de esas formas."""
    partes = host.split(".")
    if len(partes) > 1 and partes[-1] == "":
        partes = partes[:-1]
    if not partes or len(partes) > 4 or any(p == "" for p in partes):
        return None
    nums = [_parte_v4(p) for p in partes]
    if any(n is None for n in nums):
        return None
    if any(n > 255 for n in nums[:-1]) or nums[-1] >= 256 ** (5 - len(nums)):
        return None
    valor = nums[-1]
    for i, n in enumerate(nums[:-1]):
        valor += n << (8 * (3 - i))
    return ipaddress.IPv4Address(valor)


def parse_ip(host: str):
    """La IP literal de ``host`` (cualquiera de sus formas) o ``None`` si es un nombre."""
    h = normalize_host(host)
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    return None if ":" in h else parse_ipv4_loose(h)


def blocked_reason(ip) -> Optional[str]:
    """Por qué ``ip`` es un destino interno, o ``None`` si es pública."""
    if isinstance(ip, str):
        ip = ipaddress.ip_address(ip.split("%", 1)[0])
    if ip.version == 6:
        if ip in _NAT64:
            interna = blocked_reason(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
            if interna:
                return f"NAT64 hacia {interna}"
        for red, motivo in _V6:
            if ip in red:
                return motivo
    else:
        for red, motivo in _V4:
            if ip in red:
                return motivo
    if ip.is_multicast:
        return "multicast"
    if not ip.is_global:
        return "no global (reservada)"
    return None


def resolve_host(host: str, port: Optional[int] = None) -> List[str]:
    """Todas las IP (sin repetir, en el orden del resolvedor) de ``host``. ``BlockedDestinationError`` si no
    resuelve. Se puede sustituir en pruebas."""
    try:
        infos = socket.getaddrinfo(host, port or 0, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise BlockedDestinationError(host, f"no se pudo resolver ({type(exc).__name__})") from None
    out: List[str] = []
    for *_x, sockaddr in infos:
        ip = str(sockaddr[0]).split("%", 1)[0]
        if ip not in out:
            out.append(ip)
    if not out:
        raise BlockedDestinationError(host, "no se pudo resolver (sin direcciones)")
    return out


_PUERTOS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


PROXY_DNS_ENV = "TALOS_NETGUARD_PROXY_DNS"


def proxy_dns_from_env() -> bool:
    """``TALOS_NETGUARD_PROXY_DNS=1``: con un proxy de salida, que ÉL resuelva el nombre (ver :class:`NetGuard`)."""
    return os.environ.get(PROXY_DNS_ENV, "").strip().lower() in ("1", "true", "yes", "si", "sí", "on")


_HOST_PUERTO = re.compile(r"(?:\[([^\[\]]+)\]|([^:\[\]]+)):(\d{1,5})")


def _host_puerto(entrada: str) -> Optional[Tuple[str, int]]:
    """``(host canónico, puerto)`` de una entrada ``host:puerto`` de ``allow_hosts`` (IPv6 entre corchetes:
    ``[::1]:8080``), o ``None`` si es un host sin puerto (exento en todos sus puertos, como siempre)."""
    m = _HOST_PUERTO.fullmatch(entrada)
    return (_canonico(m.group(1) or m.group(2)), int(m.group(3))) if m else None


class NetGuard:
    """Revisa destinos. ``allow_hosts`` (nombres exactos, normalizados) quedan exentos: los fija el operador. Una
    entrada ``host:puerto`` (``127.0.0.1:8080``, ``[::1]:8080``) exime SOLO ese puerto: los demás servicios de esa IP
    siguen pasando por la guarda.
    ``blocked`` guarda los últimos bloqueos ``(host, motivo)`` para dar un error claro.

    ``proxy_dns`` (por defecto el de ``TALOS_NETGUARD_PROXY_DNS``, apagado): con un proxy de salida, el destino va al
    proxy como la IP revisada (``CONNECT <ip>:<puerto>``, SOCKS con la IP) y el nombre solo viaja en el SNI y en
    ``Host``. Encendido, el proxy recibe el NOMBRE y lo resuelve con su DNS (el comportamiento anterior: un rebinding
    ahí queda abierto); es para un proxy que niega ``CONNECT`` a una IP o fuera del 443."""

    def __init__(self, allow_hosts: Iterable[str] = (), proxy_dns: Optional[bool] = None):
        self.allow_hosts = frozenset(normalize_host(h) for h in (allow_hosts or ()) if h)
        self._allow_puertos = frozenset(x for x in map(_host_puerto, self.allow_hosts) if x)
        self.proxy_dns = proxy_dns_from_env() if proxy_dns is None else bool(proxy_dns)
        self.blocked: List[Tuple[str, str]] = []
        self._mu = threading.Lock()

    def _bloquear(self, host: str, reason: str) -> BlockedDestinationError:
        with self._mu:
            self.blocked.append((host, reason))
            del self.blocked[:-50]
        log.warning("destino bloqueado (block_private_networks): %s (%s)", host, reason)
        return BlockedDestinationError(host, reason)

    def check_host(self, host: str, port: Optional[int] = None) -> Optional[List[str]]:
        """Las IP revisadas a las que conectar (para fijarlas), ``None`` si el host está exento.
        ``BlockedDestinationError`` si alguna IP es interna o el host no resuelve."""
        h = normalize_host(host)
        if not h:
            raise self._bloquear("(vacío)", "host vacío")
        if "%" in h:          # curl y el navegador DECODIFICAN el %XX del host y urlsplit no: leerían otro host
            raise self._bloquear(h, "host con %-codificación (el cliente lo decodifica en otro host)" if "%" in str(host)
                                 else "host IDN sin forma ASCII válida (NFKC da '%')")
        if h in self.allow_hosts or (port and (_canonico(h), int(port)) in self._allow_puertos):
            return None
        if h == "localhost" or h.endswith(".localhost"):
            raise self._bloquear(h, "localhost")
        ip = parse_ip(h)
        if ip is not None:
            motivo = blocked_reason(ip)
            if motivo:
                raise self._bloquear(h, motivo)
            return [str(ip)]
        try:
            ips = resolve_host(h, port)
        except BlockedDestinationError as exc:
            raise self._bloquear(h, exc.reason) from None
        for x in ips:
            motivo = blocked_reason(x)
            if motivo:
                raise self._bloquear(h, f"resuelve a {x}: {motivo}")
        return ips

    def check_url(self, url: str) -> Optional[List[str]]:
        """Revisa el host de una URL http(s)/ws(s). Otro esquema → ``BlockedDestinationError`` (``file:``, ``ftp:``…:
        con la guarda encendida Talos solo sale por la red a destinos verificados). Una autoridad ambigua (``\\``,
        espacios o controles, más de una ``@``) también se bloquea: ahí ``urllib``, curl, httpx y Chromium pueden leer
        hosts distintos (``http://127.0.0.2\\@ejemplo.com/`` es 127.0.0.2 para el navegador y ejemplo.com para
        ``urllib``)."""
        texto = str(url)
        autoridad = re.split(r"[/?#]", texto.split("://", 1)[1], maxsplit=1)[0] if "://" in texto else ""
        if re.search(r"[\\\s\x00-\x1f\x7f]", autoridad) or autoridad.count("@") > 1:
            raise self._bloquear("(url ambigua)", "autoridad ambigua: barra invertida, espacios o varias @")
        try:
            u = urlsplit(str(url))
            esquema = u.scheme.lower()
            host, port = u.hostname, u.port
        except ValueError:
            raise self._bloquear("(url inválida)", "url inválida") from None
        if esquema not in _PUERTOS:
            raise self._bloquear(esquema or "(sin esquema)", "esquema no permitido")
        if not host:
            raise self._bloquear("(sin host)", "url sin host")
        return self.check_host(host, port or _PUERTOS[esquema])

    def last_error(self) -> Optional[BlockedDestinationError]:
        with self._mu:
            return BlockedDestinationError(*self.blocked[-1]) if self.blocked else None


# ---- navegador: ruta de contexto ------------------------------------------------------------------------------
_SIN_RED = ("data", "blob", "about", "chrome-extension", "devtools")


class RouteGuard:
    """Handler de ``ctx.route("**/*", ...)``: aborta las peticiones a destinos bloqueados (documento y subrecursos)
    y deja seguir el resto con ``fallback()`` (compone con ``block_resources``). Se registra DESPUÉS de las otras
    rutas del contexto, así corre primero."""

    def __init__(self, guard: NetGuard):
        self.guard = guard

    def __call__(self, route, request=None) -> None:
        url = (request or route.request).url
        esquema = url.split(":", 1)[0].lower()
        if esquema not in _SIN_RED:
            try:
                self.guard.check_url(url)
            except BlockedDestinationError:
                route.abort("blockedbyclient")
                return
        route.fallback()


# ---- navegador: proxy local de salida ---------------------------------------------------------------------------
_403 = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_400 = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_502 = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_407 = (b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"talos-guard\"\r\n"
        b"Content-Length: 0\r\nConnection: close\r\n\r\n")
_SALTO = {"proxy-connection", "proxy-authorization", "connection", "keep-alive"}


def _conectar(ips: List[str], port: int, timeout: float) -> socket.socket:
    ultimo: Optional[BaseException] = None
    for ip in ips:
        try:
            return socket.create_connection((ip, port), timeout=timeout)
        except OSError as exc:
            ultimo = exc
    raise ultimo or OSError("sin direcciones")


_PUERTO_SALIDA = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080, "socks4": 1080, "socks4a": 1080}


def upstream_supported(proxy_url: Optional[str]) -> bool:
    """¿Se puede abrir un túnel por este proxy de salida (:func:`open_tunnel`, :class:`GuardProxy`)? ``http://``,
    ``https://`` (TLS hasta el proxy) y ``socks4``/``socks4a``/``socks5``/``socks5h``, con o sin ``user:pass``."""
    try:
        u = urlsplit(str(proxy_url or ""))
        return u.scheme.lower() in _PUERTO_SALIDA and bool(u.hostname) and (u.port is None or u.port > 0)
    except ValueError:
        return False


def _canonico(host: str) -> str:
    """El host como se revisó, para pasarlo al proxy de salida: el proxy no debe poder leer otro (``0x5db8d70e`` o
    dígitos de ancho completo son la IP que se revisó, no un nombre que su DNS resuelva a otra cosa)."""
    h = normalize_host(host)
    ip = parse_ip(h)
    if ip is None:
        return h
    return f"[{ip}]" if ip.version == 6 else str(ip)


class ProxyTunnelError(TalosError, OSError):
    """El proxy de salida negó el túnel (``status``: el estado HTTP o el código SOCKS) o respondió algo ilegible."""

    def __init__(self, mensaje: str, status=None):
        super().__init__(mensaje)
        self.status = status


def _contexto_tls_salida() -> ssl.SSLContext:
    """Contexto TLS hasta un proxy ``https://``: verifica su certificado y su nombre. Se puede sustituir en pruebas."""
    return ssl.create_default_context()


def _leer_exacto(s: socket.socket, n: int) -> bytes:
    datos = b""
    while len(datos) < n:
        trozo = s.recv(n - len(datos))
        if not trozo:
            raise ProxyTunnelError("el proxy de salida cerró la conexión")
        datos += trozo
    return datos


def _connect_http(s: socket.socket, destino: str, auth: List[str]) -> bytes:
    """``CONNECT destino`` (con su ``Proxy-Authorization``); devuelve los bytes que llegaron tras la cabecera."""
    pedido = "\r\n".join([f"CONNECT {destino} HTTP/1.1", f"Host: {destino}", *auth]) + "\r\n\r\n"
    s.sendall(pedido.encode("latin-1"))
    cab = b""
    while b"\r\n\r\n" not in cab:
        trozo = s.recv(65536)
        if not trozo or len(cab) > 65536:
            raise ProxyTunnelError("respuesta incompleta del proxy de salida")
        cab += trozo
    cabeza, sobra = cab.split(b"\r\n\r\n", 1)
    estado = cabeza.split(b"\r\n", 1)[0].split(b" ")
    if len(estado) < 2 or estado[1][:1] != b"2":
        codigo = estado[1].decode("latin-1", "replace")[:3] if len(estado) > 1 else "?"
        raise ProxyTunnelError(f"el proxy de salida negó el túnel (estado {codigo})", codigo)
    return sobra


def _ip_para_socks(host: str, port: int, remoto: bool, solo_v4: bool):
    """La IP a pedirle al proxy SOCKS, o ``None`` si va el nombre (``socks5h``/``socks4a`` con un nombre: un exento o
    ``proxy_dns``). Con ``socks5``/``socks4`` y un nombre, lo resuelve este equipo (como lo haría el cliente)."""
    ip = parse_ip(host)
    if ip is not None or remoto:
        return ip
    try:
        ips = resolve_host(normalize_host(host), port)
    except BlockedDestinationError as exc:
        raise ProxyTunnelError(f"no se pudo resolver el destino para el proxy SOCKS ({exc.reason})") from None
    if solo_v4:
        ips = [x for x in ips if ":" not in x]
        if not ips:
            raise ProxyTunnelError("SOCKS4 sin dirección IPv4 para el destino")
    return ipaddress.ip_address(ips[0])


def _nombre_socks(host: str) -> bytes:
    try:
        nombre = normalize_host(host).encode("idna")
    except UnicodeError:
        raise ProxyTunnelError("nombre sin forma ASCII válida para el proxy SOCKS") from None
    if not nombre or len(nombre) > 255:
        raise ProxyTunnelError("nombre inválido para el proxy SOCKS")
    return nombre


def _socks5(s: socket.socket, host: str, port: int, u, remoto: bool) -> None:
    usuario = unquote(u.username) if u.username else None
    metodos = b"\x00\x02" if usuario is not None else b"\x00"
    s.sendall(b"\x05" + bytes([len(metodos)]) + metodos)
    version, metodo = _leer_exacto(s, 2)
    if version != 5:
        raise ProxyTunnelError("el proxy SOCKS5 respondió con otra versión")
    if metodo == 2 and usuario is not None:                  # RFC 1929
        bu, bc = usuario.encode("utf-8"), unquote(u.password or "").encode("utf-8")
        if len(bu) > 255 or len(bc) > 255:
            raise ProxyTunnelError("usuario o clave SOCKS5 de más de 255 bytes")
        s.sendall(b"\x01" + bytes([len(bu)]) + bu + bytes([len(bc)]) + bc)
        if _leer_exacto(s, 2)[1] != 0:
            raise ProxyTunnelError("el proxy SOCKS5 rechazó la credencial", "auth")
    elif metodo != 0:
        raise ProxyTunnelError("el proxy SOCKS5 no aceptó ningún método de autenticación", "auth")
    ip = _ip_para_socks(host, port, remoto, solo_v4=False)
    if ip is None:
        nombre = _nombre_socks(host)
        direccion = b"\x03" + bytes([len(nombre)]) + nombre
    else:
        direccion = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed
    s.sendall(b"\x05\x01\x00" + direccion + port.to_bytes(2, "big"))
    _v, rep, _r, atyp = _leer_exacto(s, 4)
    if rep != 0:
        raise ProxyTunnelError(f"el proxy SOCKS5 negó el destino (código {rep})", rep)
    largo = {1: 4, 4: 16}.get(atyp)
    if largo is None:
        if atyp != 3:
            raise ProxyTunnelError("respuesta SOCKS5 ilegible")
        largo = _leer_exacto(s, 1)[0]
    _leer_exacto(s, largo + 2)                               # dirección y puerto con los que salió el proxy


def _socks4(s: socket.socket, host: str, port: int, u, remoto: bool) -> None:
    usuario = unquote(u.username or "").encode("utf-8")
    ip = _ip_para_socks(host, port, remoto, solo_v4=True)
    if ip is None:
        pedido = b"\x04\x01" + port.to_bytes(2, "big") + b"\x00\x00\x00\x01" + usuario + b"\x00" + _nombre_socks(host) + b"\x00"
    elif ip.version != 4:
        raise ProxyTunnelError("SOCKS4 no admite IPv6")
    else:
        pedido = b"\x04\x01" + port.to_bytes(2, "big") + ip.packed + usuario + b"\x00"
    s.sendall(pedido)
    codigo = _leer_exacto(s, 8)[1]
    if codigo != 0x5A:
        raise ProxyTunnelError(f"el proxy SOCKS4 negó el destino (código {codigo})", codigo)


def _auth_basic(proxy_url: str) -> List[str]:
    u = urlsplit(proxy_url)
    if not (u.username or u.password):
        return []
    par = f"{unquote(u.username or '')}:{unquote(u.password or '')}".encode("utf-8")
    return ["Proxy-Authorization: Basic " + base64.b64encode(par).decode("ascii")]


def open_tunnel(proxy_url: str, host: str, port: int, timeout: float = 15.0) -> Tuple[socket.socket, bytes]:
    """``(socket, bytes ya llegados)``: un túnel hasta ``host:port`` a través del proxy de salida ``proxy_url``.

    ``host`` es lo que recibe el proxy: la IP revisada (o, para un exento o con ``proxy_dns``, el nombre). ``http://``
    y ``https://``: ``CONNECT`` con ``Proxy-Authorization: Basic`` si la URL trae ``user:pass``; con ``https://`` el
    tramo hasta el proxy va por TLS (se verifica su certificado) y el socket devuelto es TLS. SOCKS5: sin autenticación
    o usuario/clave (RFC 1929), con la IP como dirección IPv4/IPv6 (un nombre solo con ``socks5h``; con ``socks5`` lo
    resuelve este equipo). SOCKS4: solo IPv4 (``socks4a`` admite un nombre). :class:`ProxyTunnelError` si el proxy
    niega; ``OSError`` si no conecta. El proxy de salida lo fija el operador: no pasa por la guarda."""
    u = urlsplit(proxy_url)
    esquema = u.scheme.lower()
    if esquema not in _PUERTO_SALIDA or not u.hostname:
        raise ValueError("proxy de salida no admitido")
    s = socket.create_connection((u.hostname, u.port or _PUERTO_SALIDA[esquema]), timeout=timeout)
    try:
        if esquema == "https":
            s = _contexto_tls_salida().wrap_socket(s, server_hostname=u.hostname)
        if esquema in ("http", "https"):
            return s, _connect_http(s, f"{_canonico(host)}:{port}", _auth_basic(proxy_url))
        if esquema.startswith("socks5"):
            _socks5(s, host, port, u, remoto=esquema == "socks5h")
        else:
            _socks4(s, host, port, u, remoto=esquema == "socks4a")
        return s, b""
    except BaseException:
        s.close()
        raise


def _bombear(a: socket.socket, b: socket.socket, idle: float) -> None:
    """Copia en los dos sentidos con UN solo hilo (``select``): para un extremo TLS (proxy ``https://``), que no se
    debe leer y escribir desde dos hilos a la vez. Termina cuando los dos sentidos cerraron, ante un error o tras
    ``idle`` s sin datos. A un extremo TLS no se le hace medio cierre (cerraría también su lectura)."""
    otro = {a: b, b: a}
    abiertos = [a, b]
    while abiertos:
        listos = [s for s in abiertos if isinstance(s, ssl.SSLSocket) and s.pending()]
        if not listos:
            listos = select.select(abiertos, [], [], idle)[0]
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
                abiertos.remove(s)
                if not isinstance(otro[s], ssl.SSLSocket):
                    try:
                        otro[s].shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                continue
            try:
                otro[s].sendall(datos)
            except OSError:
                return


def _tubo(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            datos = a.recv(65536)
            if not datos:
                break
            b.sendall(datos)
    except OSError:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _copiar(a: socket.socket, b: socket.socket, n: int) -> None:
    """Copia EXACTAMENTE ``n`` bytes de ``a`` a ``b`` (el resto del cuerpo declarado) y no lee más: lo que el cliente
    mande después (otra petición por la misma conexión) no llega al proxy de salida. Sin medio cierre: un proxy
    (p. ej. Squid con ``half_closed_clients off``) lo tomaría como abandono."""
    try:
        while n > 0:
            datos = a.recv(min(65536, n))
            if not datos:
                break
            b.sendall(datos)
            n -= len(datos)
    except OSError:
        pass


def _largo_cuerpo(cabeceras: List[str]) -> Optional[int]:
    """Bytes del cuerpo según ``Content-Length`` (0 sin cuerpo), o ``None`` si no se puede saber dónde termina
    (``Transfer-Encoding``, un ``Content-Length`` repetido o inválido)."""
    largos = []
    for ln in cabeceras:
        nombre, _, valor = ln.partition(":")
        nombre = nombre.strip().lower()
        if nombre == "transfer-encoding":
            return None
        if nombre == "content-length":
            largos.append(valor.strip())
    if not largos:
        return 0
    if len(set(largos)) != 1 or not largos[0].isdigit():
        return None
    return int(largos[0])


_CABEZA_PLAZO_S = 30.0  # sin la primera cabecera en este tiempo (antes de mirar la credencial) se corta
_CABEZA_CUPO = 128      # conexiones esperando su primera cabecera; al pasarlo se corta la más vieja


class _Antesala:
    """Conexiones de un proxy local (:class:`GuardProxy`, :class:`talos.mitm.MitmProxy`) que aún no mandaron su
    primera cabecera, la que trae la credencial. Cada conexión es un hilo y esa cabecera se leía con el plazo de
    inactividad (120 s, que cada byte reinicia): un proceso local SIN la credencial abría cientos de sockets mudos y
    cada uno retenía un hilo, sin tope. Ahora esperan como mucho :attr:`cupo` (al pasarlo se corta la más vieja; el
    navegador manda su cabecera enseguida, así que la suya es la más nueva) y cada una tiene :attr:`plazo` s entre
    trozo y trozo (``settimeout``); la que pasa el plazo en total se corta cuando llega otra."""

    def __init__(self) -> None:
        self.plazo = float(_CABEZA_PLAZO_S)
        self.cupo = max(1, int(_CABEZA_CUPO))
        self._mu = threading.Lock()
        self._en: Dict[Any, float] = {}                  # orden de llegada (los dict lo conservan)

    def entrar(self, s: Any) -> None:
        ahora = time.monotonic()
        fuera = []
        with self._mu:
            self._en[s] = ahora
            for viejo, t in list(self._en.items()):
                if len(self._en) > self.cupo or ahora - t > self.plazo:
                    del self._en[viejo]
                    fuera.append(viejo)
                else:
                    break
        for v in fuera:                                  # despierta al hilo bloqueado en recv: en Linux lo hace
            try:                                         # shutdown, en Windows close (medido; como MitmProxy.close)
                v.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError):
                pass
            try:
                v.close()
            except OSError:
                pass

    def salir(self, s: Any) -> None:
        with self._mu:
            self._en.pop(s, None)


class GuardProxy:
    """Proxy HTTP local (``127.0.0.1``, puerto libre) por el que sale el navegador con la guarda encendida.
    ``CONNECT host:puerto`` y peticiones en forma absoluta: revisa el destino con :class:`NetGuard` (todas las IP del
    DNS), conecta a la IP revisada (sin segunda resolución: cierra el rebinding) y hace de tubo, sin descifrar TLS.
    Un destino bloqueado recibe ``403`` y queda en ``guard.blocked``. Solo escucha en loopback y solo reenvía a
    destinos públicos.

    ``upstream`` (``Config.proxy``: ``http://``, ``https://``, ``socks4``/``socks4a``/``socks5``/``socks5h``; ver
    :func:`upstream_supported`): tras revisar el destino con el DNS local, NUNCA conecta directo: abre el túnel por el
    proxy de salida (:func:`open_tunnel`, con su autenticación) hasta la IP REVISADA (``CONNECT <ip>:<puerto>``, SOCKS
    con la IP; si niega una, prueba la siguiente), así que el DNS del proxy no interviene y un rebinding ahí no cambia
    el destino. El HTTP plano va también por ese túnel, en forma de origen, como sin proxy. Con ``guard.proxy_dns``
    (o para un exento de ``allow_hosts``) el proxy recibe el NOMBRE y lo resuelve él (lo de antes); con un ``http://``
    así el HTTP plano va en forma absoluta y solo se reenvía la primera petición de cada conexión y su cuerpo declarado
    (lo que venga detrás podría ir a otro host sin revisar; un cuerpo ``chunked`` da ``400``).

    ``auth`` (por defecto, solo con ``upstream``): exige una credencial aleatoria de la instancia (:attr:`credentials`,
    la que se le da al navegador; ``407`` sin ella). Con ``upstream``, sin ella otro proceso de la máquina podría salir
    por el proxy autenticado del operador; sin ``upstream`` (``TalosBrowser`` la pide igual), podría usar este proxy
    para salir con la identidad de red de este proceso (p. ej., saltar una regla de firewall por programa) o llegar a
    los hosts de ``allow_hosts``. La cabecera ``Proxy-Authorization`` nunca se reenvía al destino."""

    def __init__(self, guard: NetGuard, *, connect_timeout: float = 15.0, idle_timeout: float = 120.0,
                 upstream: Optional[str] = None, auth: Optional[bool] = None):
        self.guard = guard
        self._salida: Optional[Tuple[str, int]] = None
        self._upstream: Optional[str] = None
        self._auth_salida: List[str] = []
        self._esperado: Optional[bytes] = None
        self.credentials: Optional[Tuple[str, str]] = None
        if upstream:
            if not upstream_supported(upstream):
                raise ValueError("GuardProxy solo encadena a un proxy http://, https:// o socks4/4a/5/5h")
            u = urlsplit(upstream)
            self._upstream = str(upstream)
            self._salida = (u.hostname, u.port or _PUERTO_SALIDA[u.scheme.lower()])
            self._auth_salida = _auth_basic(upstream) if u.scheme.lower() == "http" else []
        if auth if auth is not None else bool(upstream):
            self.credentials = ("talos", secrets.token_urlsafe(24))
            self._esperado = ("Basic " + base64.b64encode(":".join(self.credentials).encode()).decode()).encode()
        dueño = self

        class _H(socketserver.BaseRequestHandler):
            def handle(self):  # noqa: D401
                dueño._atender(self.request)

        class _S(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = False

        self._connect_timeout = float(connect_timeout)
        self._idle = float(idle_timeout)
        self._antesala = _Antesala()
        self._srv = _S(("127.0.0.1", 0), _H)
        self._hilo: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    def start(self) -> "GuardProxy":
        if self._hilo is None:
            self._hilo = threading.Thread(target=self._srv.serve_forever, name="talos-netguard-proxy", daemon=True)
            self._hilo.start()
        return self

    def close(self) -> None:
        if self._hilo is not None:
            self._srv.shutdown()
            self._hilo.join(5)
            self._hilo = None
        self._srv.server_close()

    def _atender(self, cli: socket.socket) -> None:
        cli.settimeout(min(self._idle, self._antesala.plazo))
        self._antesala.entrar(cli)
        up: Optional[socket.socket] = None
        faltan: Optional[int] = None                 # HTTP plano por el proxy de salida: bytes de cuerpo por copiar
        try:
            cab = b""
            while b"\r\n\r\n" not in cab:
                trozo = cli.recv(65536)
                if not trozo:
                    return
                cab += trozo
                if len(cab) > 65536:
                    cli.sendall(_400)
                    return
            self._antesala.salir(cli)
            cli.settimeout(self._idle)
            cabeza, resto = cab.split(b"\r\n\r\n", 1)
            lineas = cabeza.decode("latin-1").split("\r\n")
            partes = lineas[0].split(" ")
            if len(partes) != 3:
                cli.sendall(_400)
                return
            metodo, destino, version = partes
            if self._esperado is not None and not self._autorizado(lineas[1:]):
                cli.sendall(_407)                    # con credencial: solo el navegador de esta instancia
                return
            if metodo.upper() == "CONNECT":
                host, _, puerto = destino.rpartition(":")
                # fuera de 1..65535 se niega: en Windows getaddrinfo envuelve el puerto (99999 -> 34463)
                if not host or not (puerto.isascii() and puerto.isdigit() and 0 < int(puerto) < 65536):
                    cli.sendall(_400)
                    return
                ips = self._revisar(cli, host, int(puerto))
                if ips is None:
                    return
                sobra = b""
                if self._salida is None:
                    up = self._abrir(cli, host, ips, int(puerto))
                else:
                    up, sobra = self._tunel_salida(cli, host, ips, int(puerto))
                if up is None:
                    return
                cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n" + sobra)
                if resto:
                    up.sendall(resto)
            else:
                u = urlsplit(destino)
                if u.scheme.lower() != "http" or not u.hostname:
                    cli.sendall(_400)
                    return
                puerto = u.port or 80
                ips = self._revisar(cli, u.hostname, puerto, responder=False)
                if ips is None:
                    return
                ruta = (u.path or "/") + (("?" + u.query) if u.query else "")
                otras = [ln for ln in lineas[1:] if ln and ln.split(":", 1)[0].strip().lower() not in _SALTO]
                absoluta_por_nombre = (self._salida is not None and self._upstream.lower().startswith("http:")
                                       and (not ips or self.guard.proxy_dns))
                if not absoluta_por_nombre:          # directo, o por el túnel del proxy de salida hasta la IP revisada
                    nueva = "\r\n".join([f"{metodo} {ruta} {version}", *otras, "Connection: close"]) + "\r\n\r\n"
                    datos = nueva.encode("latin-1") + resto
                    if self._salida is None:
                        up = self._abrir(cli, u.hostname, ips, puerto)
                    else:
                        up, sobra = self._tunel_salida(cli, u.hostname, ips, puerto)
                        if up is not None and sobra:
                            cli.sendall(sobra)
                else:                                # forma absoluta al proxy de salida, con el host revisado
                    largo = _largo_cuerpo(otras)     # solo ESTA petición: lo que siga (keep-alive o encadenado) puede
                    if largo is None:                # ir a otro host y el proxy de salida lo resolvería sin revisar
                        cli.sendall(_400)
                        return
                    absoluta = f"http://{_canonico(u.hostname)}" + (f":{u.port}" if u.port else "") + ruta
                    nueva = "\r\n".join([f"{metodo} {absoluta} {version}", *otras, *self._auth_salida,
                                          "Connection: close"]) + "\r\n\r\n"
                    datos = nueva.encode("latin-1") + resto[:largo]
                    faltan = largo - len(resto[:largo])
                    up = self._abrir_salida(cli)
                if up is None:
                    return
                up.sendall(datos)
            up.settimeout(self._idle)
            if isinstance(up, ssl.SSLSocket):         # proxy https://: un solo hilo para el socket TLS
                _bombear(cli, up, self._idle)
                return
            ida = (threading.Thread(target=_tubo, args=(cli, up), daemon=True) if faltan is None else
                   threading.Thread(target=_copiar, args=(cli, up, faltan), daemon=True))
            ida.start()
            _tubo(up, cli)
            ida.join(self._idle)
        except (OSError, ValueError):                # ValueError: puerto inválido en la URL pedida
            pass
        finally:
            self._antesala.salir(cli)
            for s in (up, cli):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def _revisar(self, cli: socket.socket, host: str, port: int, responder: bool = True) -> Optional[List[str]]:
        """IP a las que conectar, o ``None`` si se negó. En HTTP plano (``responder=False``) se corta sin respuesta:
        un 403 del proxy el navegador lo tomaría como la respuesta del sitio (una página vacía «exitosa»); cortar da
        ``ERR_EMPTY_RESPONSE`` y la lectura falla. En ``CONNECT`` el 403 da ``ERR_TUNNEL_CONNECTION_FAILED``."""
        try:
            ips = self.guard.check_host(host, port)
        except BlockedDestinationError:
            if responder:
                cli.sendall(_403)
            return None
        if ips is None and self._salida is not None:     # exento con proxy de salida: lo resuelve el proxy
            return []
        if ips is None:                              # exento (allow_hosts): el DNS del operador manda
            try:
                ips = resolve_host(normalize_host(host), port)
            except BlockedDestinationError:
                cli.sendall(_502)
                return None
        return ips

    def _abrir(self, cli: socket.socket, host: str, ips: List[str], port: int) -> Optional[socket.socket]:
        try:
            return _conectar(ips, port, self._connect_timeout)
        except OSError:
            cli.sendall(_502)
            return None

    def _autorizado(self, cabeceras: List[str]) -> bool:
        for ln in cabeceras:
            nombre, _, valor = ln.partition(":")
            if nombre.strip().lower() == "proxy-authorization":
                return hmac.compare_digest(valor.strip().encode("latin-1"), self._esperado or b"")
        return False

    def _abrir_salida(self, cli: socket.socket) -> Optional[socket.socket]:
        """Conexión al proxy de salida (lo fija el operador en ``Config.proxy``: no pasa por la guarda)."""
        try:
            return socket.create_connection(self._salida, timeout=self._connect_timeout)
        except OSError:
            cli.sendall(_502)
            return None

    def _tunel_salida(self, cli: socket.socket, host: str, ips: List[str],
                      port: int) -> Tuple[Optional[socket.socket], bytes]:
        """Túnel por el proxy de salida hasta la IP revisada (una tras otra si el proxy niega), o hasta el NOMBRE para
        un exento (``ips`` vacío) o con ``guard.proxy_dns``. ``(socket, bytes ya llegados del túnel)`` o
        ``(None, b"")`` tras responder ``502`` (el proxy negó, p. ej. ``407`` por credenciales, o no responde)."""
        por_nombre = not ips or self.guard.proxy_dns
        negado: Optional[ProxyTunnelError] = None
        for destino in ([host] if por_nombre else ips):
            try:
                return open_tunnel(self._upstream, destino, port, self._connect_timeout)
            except ProxyTunnelError as exc:
                negado = exc                         # otra IP revisada puede servir (el proxy no llega a esta)
            except (OSError, ValueError):
                break                                # el proxy de salida no responde: otra IP no cambia nada
        if negado is not None:
            log.warning("el proxy de salida negó el túnel (%s)%s", negado, "" if por_nombre else
                        f"; si no admite CONNECT a una IP, {PROXY_DNS_ENV}=1 le deja resolver el nombre (sin la "
                        f"protección contra rebinding en su DNS)")
        cli.sendall(_502)
        return None, b""
