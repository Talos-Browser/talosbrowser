"""Seam ÚNICO de egreso HTTP (transversal): TODO fetch sin-navegador pasa por aquí.

Por qué existe (fuga de IP): antes cada superficie HTTP (el fast-path, y las nuevas ``read``/``map``/``crawl``/caché)
construía su propio cliente y llamaba a ``curl_cffi``/``httpx`` **sin pasar el proxy** → egresaba por la IP CRUDA
de la máquina, saltándose ``config.proxy`` que sí honra el navegador (``browser.py``). En un portal eso
**delata la IP institucional**. Centralizar el egreso en un solo lugar garantiza que el proxy (o el pool), el
throttling y la evidencia se apliquen UNIFORMEMENTE — y que "sin egreso disponible" sea **FAIL-CLOSED** (nunca
caer a la IP directa a escondidas: es justo la fuga que abrimos si lo dejamos silencioso).

Prefiere ``curl_cffi`` con ``impersonate='chrome'`` (TLS/JA3/HTTP2 de un Chrome real); respaldo ``httpx``. Ambos
proxy-aware. Sin el extra ``[fast]`` no hay cliente → ``make_fetcher`` devuelve ``None`` (el caller decide).

**Elegir el cliente:** la variable de entorno ``TALOS_HTTP_CLIENT`` lo FUERZA (se lee al crear cada fetcher):
``TALOS_HTTP_CLIENT=httpx`` o ``TALOS_HTTP_CLIENT=curl_cffi``. Forzado y no instalado → ``None`` (no se cae al otro
a escondidas). Vacía o ausente → el orden de siempre (curl_cffi y, si falta, httpx). Otro valor → aviso y orden
de siempre.

**Sesión (cookies) y redirecciones:** cada fetcher/requester tiene su PROPIA :class:`~talos.cookiesession.
TalosSession` (o la que pase quien llama con ``session=``), no un jar compartido por hilo. Talos arma la cabecera
``Cookie`` de cada salto, procesa ``Set-Cookie`` y sigue las redirecciones con su propio bucle
(:mod:`talos.httpflow`); al cliente solo se le pide un salto sin cookies, así httpx y curl_cffi se comportan igual.
El POOLING de conexiones se conserva (un cliente por hilo y proxy), y ahora se toma el del hilo que LLAMA.
"""
from __future__ import annotations

import logging
import hashlib
import os
import queue as _queue
import re
import socket
import ssl
import threading
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Tuple
from urllib.parse import urlsplit

from .cookiesession import (TalosSession, _particion_aplica, apply_records_to_context, cookie_from_record,
                            egress_tag, inert_cookiejar, records_from_context)
from .httpflow import MAX_REDIRECTS, send
from .result import Evidence
from .errors import TalosError
from .netguard import NetGuard, normalize_host, parse_ip

_DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")


class EgressError(TalosError, RuntimeError):
    """Egreso HTTP requerido pero sin proxy disponible → fail-closed. NUNCA se cae a la IP directa a escondidas."""


def redact_url(url: Optional[str]) -> str:
    """La URL (de un proxy, típicamente) SIN credenciales, para registros, ``repr`` y estadísticas:
    ``http://usuario:clave@host:3128`` → ``http://***@host:3128``. Nunca lanza; ``None``/'' → ''. Si no parece una
    URL con ``@`` se devuelve tal cual (no hay credenciales que quitar)."""
    s = str(url or "")
    esquema, sep, resto = s.partition("://")
    if not sep:
        esquema, resto = "", s
    if "@" not in resto:
        return s
    # Se corta en la ÚLTIMA '@' de toda la URL, no solo de la autoridad: una clave sin %-escape puede llevar '/' o
    # '@' y partir antes por '/' la dejaría entera. Tachar de más (una '@' en el camino) no hace daño en un registro.
    return f"{esquema}{sep}***@{resto.rsplit('@', 1)[1]}"


def proxies_for(proxy_url: Optional[str]) -> Optional[dict]:
    """Dict de proxies para ``curl_cffi``/``httpx`` desde una URL única (``'http://user:pass@host:port'``).

    El proxy se ALCANZA por http incluso para destinos https (túnel CONNECT) → el mismo valor va en ambas claves.
    ``None``/'' → ``None`` (sin proxy)."""
    if not proxy_url:
        return None
    return {"http": proxy_url, "https": proxy_url}


# Sesiones/clientes PERSISTENTES por hilo (pooling de conexiones). Sin esto, cada fast-path/transport abría una
# conexión NUEVA (handshake TLS completo) por llamada — medido: ~65 ms vs ~22 ms reusando conexión; tanto que un
# navegador CALIENTE (que reusa su conexión) le ganaba en red real. Thread-local: cada hilo (p.ej. de
# ParallelBatch) tiene su propia sesión → se reusa la conexión entre consultas SIN compartir estado no-thread-safe.
_pool = threading.local()


def _curl_session(proxy: Optional[str], guard: bool = False, exentos: Iterable[str] = ()):
    """``curl_cffi.Session`` persistente para ESTE hilo y este proxy (keep-alive + TLS amortizado, impersonate
    Chrome). Lanza ImportError si no está el extra ``[fast]`` → el caller cae a httpx.

    Se REUSA la conexión (amortiza TLS) pero el COOKIE JAR del cliente NO es la sesión: las peticiones van con
    ``discard_cookies=True`` (no guarda lo que llega) y el jar se limpia en cada obtención (defensa en profundidad).
    La sesión vive en la :class:`~talos.cookiesession.TalosSession` de cada llamador; un JSESSIONID de la consulta
    N-1 nunca se reenvía en la N ni se correlacionan dos identidades por el mismo proxy. Limpiar el jar NO cierra
    la conexión → el pooling se conserva."""
    from curl_cffi import requests as _creq
    cache = _pool.__dict__.setdefault("curl", {})
    clave = ("guard|" if guard else "") + (proxy or "")     # la guarda (CURLOPT_RESOLVE) usa SU sesión: la de
    clave += "".join("\n" + h for h in sorted(exentos))      # siempre no hereda ninguna IP fijada, y cada juego de
    sess = cache.get(clave)                                 # exentos tiene la suya (como en httpx)
    if sess is None:
        try:                                                 # tiempos por fase (ver _tiempos_curl)
            from curl_cffi.const import CurlInfo as _CI
            infos = [_CI.NAMELOOKUP_TIME, _CI.CONNECT_TIME, _CI.APPCONNECT_TIME, _CI.STARTTRANSFER_TIME, _CI.TOTAL_TIME,
                     _CI.NUM_CONNECTS]
            sess = _creq.Session(impersonate="chrome", curl_infos=infos)
        except Exception:  # noqa: BLE001 — una curl_cffi sin curl_infos: sin tiempos por fase, todo lo demás igual
            sess = _creq.Session(impersonate="chrome")
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}     # sin fuga: el proxy se aplica en la sesión
        cache[clave] = sess
    try:
        sess.cookies.clear()                                 # aislamiento de sesión entre consultas/identidades
    except Exception as _exc:  # noqa: BLE001
        logging.getLogger("talos.http").warning("no se pudieron limpiar las cookies de la sesión curl (aislamiento entre consultas) (%s)", type(_exc).__name__)
        pass
    return sess


# httpcore, con el registro en DEBUG, escribe las cabeceras de cada respuesta como texto
# (``receive_response_headers.complete return_value=(..., [(b'Set-Cookie', b'sid=...'), ...])``): el valor de las
# cabeceras con secretos se tacha antes de que el registro salga del logger. El nombre de la cabecera queda.
_CABECERA_SECRETA_LOG = re.compile(
    r"""\((b(['"])(?:set-cookie|cookie|authorization|proxy-authorization)\2), b(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")\)""",
    re.IGNORECASE)
_LOGGERS_HTTPCORE = ("httpcore.http11", "httpcore.http2", "httpcore.proxy", "httpcore.socks", "httpcore.connection")


class _FiltroTrazaHttpcore(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "b" in record.msg:
            record.msg = _CABECERA_SECRETA_LOG.sub(r"(\1, b'***')", record.msg)
        return True


_FILTRO_HTTPCORE = _FiltroTrazaHttpcore()


def _url_con_userinfo(arg: Any) -> bool:
    info = getattr(arg, "userinfo", None)                    # httpx.URL
    if info is not None:
        return bool(info)
    if isinstance(arg, str) and "://" in arg:
        from urllib.parse import urlsplit
        try:
            return "@" in urlsplit(arg).netloc
        except ValueError:
            return False
    return False


class _FiltroUrlHttpx(logging.Filter):
    """httpx, con el registro en INFO, escribe ``HTTP Request: GET <url> ...`` con la URL entera: el ``usuario:clave@``
    de la URL es un secreto como ``Authorization`` (el WARC también lo tapa) y se tacha antes de que el registro salga."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and any(_url_con_userinfo(a) for a in args):
            record.args = tuple(redact_url(str(a)) if _url_con_userinfo(a) else a for a in args)
        return True


_FILTRO_URL_HTTPX = _FiltroUrlHttpx()


def _censurar_trazas_httpcore() -> None:
    """Pone el filtro en los loggers de httpcore (un filtro de logger no pasa a sus hijos: va en cada uno) y el de la
    URL en el de httpx."""
    for nombre in _LOGGERS_HTTPCORE:
        lg = logging.getLogger(nombre)
        if _FILTRO_HTTPCORE not in lg.filters:
            lg.addFilter(_FILTRO_HTTPCORE)
    lg = logging.getLogger("httpx")
    if _FILTRO_URL_HTTPX not in lg.filters:
        lg.addFilter(_FILTRO_URL_HTTPX)


def _clave_httpx(proxy: Optional[str], guard: Any = False, exentos: Iterable[str] = ()) -> str:
    """Clave del cliente httpx en el pool del hilo: ``guard`` es ``False``, ``True`` (IP revisada fijada, también por el
    túnel del proxy) o ``"dns"`` (guarda con ``proxy_dns``: el proxy resuelve el nombre, como antes). ``exentos`` (los
    ``allow_hosts`` de la guarda): cada juego tiene su cliente y su pool, porque un salto exento conecta por nombre, a
    una IP sin revisar, y otra guarda que sí revisa ese host no debe reusar esa conexión (``tests/test_revision_ssrf_httpx.py``)."""
    clave = {False: "", True: "guard|", "dns": "guard-dns|"}.get(guard, "guard|") + (proxy or "")
    return clave + "".join("\n" + h for h in sorted(exentos))


def _httpx_client(proxy: Optional[str], guard: Any = False, exentos: Iterable[str] = ()):
    """``httpx.Client`` persistente para ESTE hilo y este proxy (respaldo cuando no hay curl_cffi). Su cookie jar es
    INERTE (no guarda ni manda nada: la sesión es la :class:`~talos.cookiesession.TalosSession` de cada llamador) y
    además se limpia en cada obtención. Las redirecciones las sigue Talos (``follow_redirects=False`` por salto).
    ``guard`` como en :func:`_clave_httpx`: con ``True`` y proxy, httpx no habla con el proxy; lo hace el backend de
    red (:class:`_BackendFijado`), que abre el túnel hasta la IP revisada y le entrega a httpx un socket ya conectado."""
    import httpx
    _censurar_trazas_httpcore()
    cache = _pool.__dict__.setdefault("httpx", {})
    clave = _clave_httpx(proxy, guard, exentos)
    cli = cache.get(clave)
    if cli is None:
        if guard and not proxy:                              # guarda sin proxy: conecta a la IP revisada
            cli = httpx.Client(follow_redirects=False, cookies=inert_cookiejar(), transport=_transporte_fijado(),
                               mounts=_mounts_entorno(fijar=guard is True))
        elif guard is True:                                  # guarda con proxy: túnel propio hasta la IP revisada
            cli = httpx.Client(follow_redirects=False, cookies=inert_cookiejar(), transport=_transporte_fijado(proxy))
        else:
            try:                                             # httpx >=0.28: proxy=str
                cli = httpx.Client(follow_redirects=False, proxy=proxy or None, cookies=inert_cookiejar())
            except TypeError:                                # httpx <0.28: proxies=dict
                cli = httpx.Client(follow_redirects=False, proxies=proxies_for(proxy), cookies=inert_cookiejar())
        cache[clave] = cli
    try:
        cli.cookies.clear()                                  # aislamiento de sesión entre consultas/identidades
    except Exception as _exc:  # noqa: BLE001
        logging.getLogger("talos.http").warning("no se pudieron limpiar las cookies del cliente httpx (aislamiento entre consultas) (%s)", type(_exc).__name__)
        pass
    return cli


_FIJADA = threading.local()        # IP revisadas del salto httpx en curso (las lee el backend de red del hilo)
_CLASES_PUBLICAS: dict = {}


def _con_base(cls: type, base: type) -> type:
    """``cls`` con ``base`` (una clase pública de httpx o httpcore, que se importan perezosos) como madre. Se arma una
    vez por par; si dos hilos la arman a la vez, queda una de las dos, iguales."""
    sub = _CLASES_PUBLICAS.get((cls, base))
    if sub is None:
        sub = _CLASES_PUBLICAS[(cls, base)] = type(cls.__name__, (cls, base), {"__module__": __name__})
    return sub


def _mapa_httpcore() -> dict:
    """Excepciones de httpcore → las de httpx, con clases públicas y en el mismo orden que ``httpx.HTTPTransport``:
    quien llama ve las mismas clases (``tests/test_httpx_publico.py`` lo compara con el mapa de httpx)."""
    import httpcore
    import httpx
    return {httpcore.TimeoutException: httpx.TimeoutException, httpcore.ConnectTimeout: httpx.ConnectTimeout,
            httpcore.ReadTimeout: httpx.ReadTimeout, httpcore.WriteTimeout: httpx.WriteTimeout,
            httpcore.PoolTimeout: httpx.PoolTimeout, httpcore.NetworkError: httpx.NetworkError,
            httpcore.ConnectError: httpx.ConnectError, httpcore.ReadError: httpx.ReadError,
            httpcore.WriteError: httpx.WriteError, httpcore.ProxyError: httpx.ProxyError,
            httpcore.UnsupportedProtocol: httpx.UnsupportedProtocol, httpcore.ProtocolError: httpx.ProtocolError,
            httpcore.LocalProtocolError: httpx.LocalProtocolError,
            httpcore.RemoteProtocolError: httpx.RemoteProtocolError}


def _a_httpx(exc: BaseException) -> Optional[BaseException]:
    """La excepción de httpx para una de httpcore (la más específica, con el mismo mensaje), o ``None`` si no es de
    httpcore (sube tal cual, como en httpx)."""
    destino = None
    for de, a in _mapa_httpcore().items():
        if isinstance(exc, de) and (destino is None or issubclass(a, destino)):
            destino = a
    return None if destino is None else destino(str(exc))


class _FlujoRespuesta:
    """``httpx.SyncByteStream`` sobre el cuerpo que entrega httpcore: un error al leer sale como el de httpx y
    ``close`` devuelve la conexión al pool."""

    def __init__(self, flujo: Any):
        self._flujo = flujo

    def __iter__(self):
        try:
            for parte in self._flujo:
                yield parte
        except Exception as exc:
            nueva = _a_httpx(exc)
            if nueva is None:
                raise
            raise nueva from exc

    def close(self) -> None:
        cerrar = getattr(self._flujo, "close", None)
        if cerrar is not None:
            cerrar()


class _TransporteFijado:
    """``httpx.BaseTransport`` sobre un ``httpcore.ConnectionPool`` que conecta con :class:`_BackendFijado`, solo con
    API pública. Hace lo que ``httpx.HTTPTransport.handle_request`` para este uso (la petición a httpcore; la respuesta
    con su flujo y sus extensiones; las excepciones de httpcore como las de httpx) y con sus valores por defecto:
    ``verify=True`` con ``SSL_CERT_FILE``/``SSL_CERT_DIR`` del entorno, solo HTTP/1.1, 100 conexiones, 20 en reposo
    hasta 5 s y sin reintentos."""

    def __init__(self, backend: Any):
        import httpcore
        import httpx
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=True), max_connections=100,
            max_keepalive_connections=20, keepalive_expiry=5.0, http1=True, http2=False, retries=0,
            network_backend=backend)

    def handle_request(self, request: Any) -> Any:
        import httpcore
        import httpx
        u = request.url
        req = httpcore.Request(method=request.method,
                               url=httpcore.URL(scheme=u.raw_scheme, host=u.raw_host, port=u.port, target=u.raw_path),
                               headers=request.headers.raw, content=request.stream, extensions=request.extensions)
        try:
            resp = self._pool.handle_request(req)
        except Exception as exc:
            nueva = _a_httpx(exc)
            if nueva is None:
                raise
            raise nueva from exc
        return httpx.Response(status_code=resp.status, headers=resp.headers,
                              stream=_con_base(_FlujoRespuesta, httpx.SyncByteStream)(resp.stream),
                              extensions=resp.extensions)

    def close(self) -> None:
        self._pool.close()


def _socket_legible(sock: socket.socket) -> bool:
    """¿Se puede leer de ``sock`` sin esperar? httpcore lo pregunta (``is_readable``) a una conexión en reposo antes de
    reusarla: legible = el servidor la cerró. Sin descriptor, legible (como httpcore)."""
    import select
    fd = sock.fileno()
    if fd < 0:
        return True
    if os.name == "nt" or getattr(select, "poll", None) is None:
        return bool(select.select([fd], [], [], 0)[0])
    p = select.poll()
    p.register(fd, select.POLLIN)
    return bool(p.poll(0))


class _StreamTunel:
    """``httpcore.NetworkStream`` sobre el socket del túnel (:func:`talos.netguard.open_tunnel`) con los mismos plazos y
    errores que el ``SyncStream`` de httpcore: ``ReadTimeout``/``ReadError`` al leer, ``WriteTimeout``/``WriteError``
    al escribir y ``ConnectTimeout``/``ConnectError`` en el TLS, que httpcore pide con el NOMBRE del host (SNI y
    certificado). Si el tramo hasta el proxy ya es TLS (``https://``), el del destino va dentro: ``SSLObject`` sobre
    memoria (TLS dentro de TLS)."""

    _REGISTRO = 16384                                        # tope de un registro TLS (RFC 8449)

    def __init__(self, sock: socket.socket, tls: Any = None):
        self._sock = sock
        self._tls = tls                                      # (SSLObject, entrada, salida) del TLS interno, o None

    def _io(self, fn: Callable, *args: Any) -> Any:
        """Una operación del TLS interno: lo que deja en ``salida`` va al socket y, si pide leer, se lee un registro."""
        _obj, entrada, salida = self._tls
        while True:
            pide = None
            try:
                ret = fn(*args)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError) as exc:
                pide = exc.errno
            self._sock.sendall(salida.read())
            if pide == ssl.SSL_ERROR_WANT_READ:
                datos = self._sock.recv(self._REGISTRO)
                if datos:
                    entrada.write(datos)
                else:
                    entrada.write_eof()
            if pide is None:
                return ret

    def read(self, max_bytes: int, timeout: Optional[float] = None) -> bytes:
        import httpcore
        try:
            self._sock.settimeout(timeout)
            return self._sock.recv(max_bytes) if self._tls is None else self._io(self._tls[0].read, max_bytes)
        except OSError as exc:                               # socket.timeout también es OSError: va primero
            raise (httpcore.ReadTimeout if isinstance(exc, socket.timeout) else httpcore.ReadError)(exc) from exc

    def write(self, buffer: bytes, timeout: Optional[float] = None) -> None:
        import httpcore
        try:
            while buffer:
                self._sock.settimeout(timeout)
                n = self._sock.send(buffer) if self._tls is None else self._io(self._tls[0].write, buffer)
                buffer = buffer[n:]
        except OSError as exc:
            raise (httpcore.WriteTimeout if isinstance(exc, socket.timeout) else httpcore.WriteError)(exc) from exc

    def close(self) -> None:
        self._sock.close()

    def start_tls(self, ssl_context: ssl.SSLContext, server_hostname: Optional[str] = None,
                  timeout: Optional[float] = None) -> Any:
        import httpcore
        if self._tls is not None:                            # TLS dentro de TLS dentro de TLS: no (como httpcore)
            raise NotImplementedError()
        try:
            self._sock.settimeout(timeout)
            if isinstance(self._sock, ssl.SSLSocket):        # proxy https://: el TLS del destino va dentro
                entrada, salida = ssl.MemoryBIO(), ssl.MemoryBIO()
                obj = ssl_context.wrap_bio(entrada, salida, server_hostname=server_hostname)
                nuevo = type(self)(self._sock, (obj, entrada, salida))
                nuevo._io(obj.do_handshake)
                return nuevo
            return type(self)(ssl_context.wrap_socket(self._sock, server_hostname=server_hostname))
        except Exception as exc:
            self.close()
            if isinstance(exc, OSError):
                raise (httpcore.ConnectTimeout if isinstance(exc, socket.timeout) else httpcore.ConnectError)(
                    exc) from exc
            raise

    def get_extra_info(self, info: str) -> Any:
        if info == "ssl_object":
            if self._tls is not None:
                return self._tls[0]
            return self._sock if isinstance(self._sock, ssl.SSLSocket) else None
        if info == "client_addr":
            return self._sock.getsockname()
        if info == "server_addr":
            return self._sock.getpeername()
        if info == "socket":
            return self._sock
        if info == "is_readable":
            return _socket_legible(self._sock)
        return None


class _BackendFijado:
    """Backend de red de httpcore que conecta a las IP que la guarda revisó para ESTE salto (``_FIJADA.ips``), no a
    lo que devuelva una segunda resolución de DNS (rebinding). Sin IP fijadas (host literal o exento) conecta como
    siempre. El TLS sigue validando el nombre del host (``server_hostname`` lo pone httpcore aparte).

    Con ``tunel`` (un proxy de salida) no conecta al destino: abre el túnel por ese proxy hasta la IP revisada
    (:func:`talos.netguard.open_tunnel`; si niega una, la siguiente) y httpcore habla por él como si fuera directo:
    TLS con el nombre (SNI y certificado) y la petición en forma de origen con ``Host`` = nombre, también en HTTP
    plano. Sin IP fijadas (host literal o exento), el proxy recibe el host tal cual."""

    def __init__(self, base: Any, tunel: Optional[str] = None):
        self._base = base
        self._tunel = tunel

    def _por_tunel(self, host, port, ips, timeout):
        import httpcore

        from .netguard import ProxyTunnelError, open_tunnel
        negado: Optional[BaseException] = None
        for destino in (ips or [host]):
            try:
                s, sobra = open_tunnel(self._tunel, destino, port, timeout)
            except ProxyTunnelError as exc:
                negado = exc                                 # otra IP revisada puede servir
                continue
            except socket.timeout as exc:
                raise httpcore.ConnectTimeout(str(exc)) from exc
            except OSError as exc:
                raise httpcore.ConnectError(f"no se pudo conectar al proxy de salida ({type(exc).__name__})") from exc
            if sobra:                                    # el destino habló antes que el cliente: no es HTTP
                s.close()
                raise httpcore.ConnectError("datos inesperados del proxy de salida tras el CONNECT")
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return _con_base(_StreamTunel, httpcore.NetworkStream)(s)
        raise httpcore.ConnectError(f"el proxy de salida negó el túnel a la IP revisada: {negado}")

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        ips = getattr(_FIJADA, "ips", None)
        if self._tunel:
            return self._por_tunel(host, port, ips, timeout)
        if not ips:
            return self._base.connect_tcp(host, port, timeout=timeout, local_address=local_address,
                                          socket_options=socket_options)
        ultimo: Optional[BaseException] = None
        for ip in ips:
            try:
                return self._base.connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                              socket_options=socket_options)
            except Exception as exc:  # noqa: BLE001 — probar la siguiente IP revisada
                ultimo = exc
        raise ultimo  # type: ignore[misc]

    def __getattr__(self, nombre):
        return getattr(self._base, nombre)


def _transporte_fijado(tunel: Optional[str] = None):
    """Transporte httpx (:class:`_TransporteFijado`) cuyo pool conecta con :class:`_BackendFijado` (con ``tunel``, por
    ese proxy de salida). Solo API pública de httpx y httpcore 1.x: si falta algo, el error sube al crear el cliente
    (fail-closed: el cliente no se ofrece, nunca una conexión sin fijar)."""
    import httpcore
    import httpx
    if tunel:
        from .netguard import upstream_supported
        if not upstream_supported(tunel):
            raise RuntimeError("proxy de salida no admitido por la guarda (http, https, socks4/4a/5/5h)")
    return _con_base(_TransporteFijado, httpx.BaseTransport)(_BackendFijado(httpcore.SyncBackend(), tunel))


def _es_ip(texto: str, version: int) -> bool:
    import ipaddress
    try:
        (ipaddress.IPv4Address if version == 4 else ipaddress.IPv6Address)(texto.split("/")[0])
    except Exception:  # noqa: BLE001
        return False
    return True


def _proxies_entorno() -> dict:
    """Los proxies del entorno como los arma httpx 0.27/0.28 para montarlos (``{patrón: url o None}``), sin su API
    privada: ``urllib.request.getproxies()`` (en Windows y macOS, sin variables, la configuración del sistema), las
    claves ``http``/``https``/``all`` (sin esquema, ``http://``) y cada entrada de ``no_proxy``: ``*`` anula todo; una
    URL va tal cual; una IPv4 (o red), ``all://<ip>``; una IPv6, ``all://[<ip>]``; ``localhost``, ``all://localhost``;
    un nombre, ``all://*<nombre>`` (él y sus subdominios; con ``.`` delante, solo los subdominios). El patrón (host,
    comodín, puerto) lo casa httpx con sus ``mounts``. ``tests/test_httpx_publico.py`` lo compara con httpx."""
    import urllib.request
    info = urllib.request.getproxies()
    montajes: dict = {}
    for esquema in ("http", "https", "all"):
        if info.get(esquema):
            url = info[esquema]
            montajes[f"{esquema}://"] = url if "://" in url else f"http://{url}"
    for host in (h.strip() for h in info.get("no", "").split(",")):
        if host == "*":
            return {}
        if not host:
            continue
        if "://" in host:
            montajes[host] = None
        elif _es_ip(host, 4):
            montajes[f"all://{host}"] = None
        elif _es_ip(host, 6):
            montajes[f"all://[{host}]"] = None
        elif host.lower() == "localhost":
            montajes[f"all://{host}"] = None
        else:
            montajes[f"all://*{host}"] = None
    return montajes


def _mounts_entorno(fijar: bool = False) -> dict:
    """Los proxies del ENTORNO (``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY``, con ``NO_PROXY``) montados como lo hace
    httpx cuando no se le da ``transport``: con el transporte fijado de la guarda httpx deja de leerlos y el salto
    saldría DIRECTO, por la IP de la máquina, donde sin la guarda iba por el proxy del entorno. Lo que ``NO_PROXY``
    exime va al transporte fijado (``None``). Con ``fijar`` cada proxy del entorno va por el túnel hasta la IP revisada
    (:func:`_transporte_fijado`); sin él (``proxy_dns``), por nombre. Si el entorno no se puede leer, el error sube
    (fail-closed: el cliente no se ofrece)."""
    import httpx
    return {patron: (None if url is None else (_transporte_fijado(url) if fijar else httpx.HTTPTransport(proxy=url)))
            for patron, url in _proxies_entorno().items()}


def _proxy_resuelve_local(proxy: Optional[str]) -> bool:
    """¿Con este proxy curl resuelve el destino EN ESTA MÁQUINA? ``socks5://`` y ``socks4://`` sí: curl resuelve y le
    manda la IP al proxy (``socks5h``/``socks4a`` le mandan el nombre). Ahí el salto se fija a la IP revisada igual que
    sin proxy; si no, curl resolvía por segunda vez (rebinding abierto) y no era el proxy quien resolvía."""
    return bool(proxy) and str(proxy).split("://", 1)[0].lower() in ("socks5", "socks4")


def _proxy_entorno(url: str) -> Optional[str]:
    """El proxy del ENTORNO para ``url`` (``http_proxy``/``https_proxy``/``all_proxy``, menos lo que exime
    ``no_proxy``), como lo leería libcurl, o ``None``. Ante la duda (entorno ilegible) se supone que hay proxy: así el
    salto también se fija por el túnel, que sin proxy es una conexión a la IP revisada. Lo mismo cuando solo está
    ``HTTP_PROXY`` en mayúsculas fuera de Windows: ``urllib`` lo lee y libcurl no (para ``http://``), así que curl va
    directo, fijado a la IP revisada por ``CONNECT_TO`` (``tests/test_netguard_salida.py``)."""
    import urllib.request
    from urllib.parse import urlsplit
    try:
        entorno = urllib.request.getproxies_environment()
        u = urlsplit(url)
        proxy = entorno.get(u.scheme.lower()) or entorno.get("all")
        if not proxy or urllib.request.proxy_bypass_environment(u.hostname or "", entorno):
            return None
        return proxy if "://" in proxy else "http://" + proxy
    except Exception:  # noqa: BLE001
        return "http://(entorno)"


def _plan_guarda(guard: NetGuard, url: str, proxy: Optional[str]):
    """Cómo fijar un salto curl con la guarda: ``(fija, tunel, directo)``. ``fija`` = ``(host, puerto, ips)`` revisado
    (:func:`_revisar_salto`) o ``None``; ``tunel`` = ``"http"`` (proxy http/https, también del entorno: ``CONNECT`` a
    la IP revisada con ``CURLOPT_CONNECT_TO``, también para HTTP plano), ``"socks"`` (``socks5h``/``socks4a``: la IP
    revisada como destino) o ``None``; ``directo`` = sin ningún proxy (se comprueba ``primary_ip`` tras conectar). Con
    ``guard.proxy_dns`` y un proxy que resuelve, el proxy recibe el nombre (lo de antes)."""
    efectivo = proxy or _proxy_entorno(url)
    esquema = str(efectivo).split("://", 1)[0].lower() if efectivo else ""
    if not efectivo:
        return _revisar_salto(guard, url, None), None, True
    if _proxy_resuelve_local(efectivo):                  # curl resuelve aquí: CURLOPT_RESOLVE basta
        return _revisar_salto(guard, url, None), None, False
    if guard.proxy_dns:
        return _revisar_salto(guard, url, efectivo), None, False
    return _revisar_salto(guard, url, None), ("socks" if esquema in ("socks5h", "socks4a") else "http"), False


def _lista_curl(entradas) -> Any:
    """``struct curl_slist*`` para ``CURLOPT_CONNECT_TO`` (curl_cffi solo arma las de cabeceras y ``RESOLVE``). La
    libera el GC: quien la pone la tiene viva hasta que termina la petición (libcurl guarda el puntero y la lee al
    conectar; curl_cffi hace ``reset`` del handle tras cada petición)."""
    from curl_cffi._wrapper import ffi, lib
    lista = ffi.NULL
    for e in entradas:
        nueva = lib.curl_slist_append(lista, e.encode("ascii"))
        if nueva == ffi.NULL:
            if lista != ffi.NULL:
                lib.curl_slist_free_all(lista)
            raise MemoryError("curl_slist_append")
        lista = nueva
    return ffi.gc(lista, lib.curl_slist_free_all)


def _opciones_fijar(fija, tunel: Optional[str]) -> dict:
    """Las opciones de curl que fijan el salto: ``RESOLVE`` a las IP revisadas y, por un proxy que resolvería el
    nombre, ``CONNECT_TO`` a la IP revisada (IPv4 primero: un proxy suele tenerla) con el túnel también para HTTP
    plano. El nombre sigue en la URL: SNI, certificado y ``Host``. Si curl_cffi no deja armar la lista,
    ``BlockedDestinationError`` (fail-closed: nunca un salto por el proxy sin fijar)."""
    from curl_cffi.const import CurlOpt
    host, port, ips = fija
    opts: dict = {CurlOpt.RESOLVE: [f"{host}:{port}:" + ",".join(f"[{i}]" if ":" in i else i for i in ips)]}
    if tunel:
        ip = next((i for i in ips if ":" not in i), ips[0])
        try:
            opts[CurlOpt.CONNECT_TO] = _lista_curl([f"{host}:{port}:{f'[{ip}]' if ':' in ip else ip}:{port}"])
        except Exception as exc:  # noqa: BLE001
            from .netguard import BlockedDestinationError
            raise BlockedDestinationError(host, f"no se pudo fijar la IP revisada en el proxy ({type(exc).__name__})")
        if tunel == "http":
            opts[CurlOpt.HTTPPROXYTUNNEL] = 1
    return opts


def _ip_es_revisada(ip: str, revisadas) -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(str(ip).split("%", 1)[0]) in {ipaddress.ip_address(x) for x in revisadas}
    except ValueError:                               # sin primary_ip (o ilegible): no se puede verificar → no
        return False


def _revisar_salto(guard: Optional[NetGuard], url: str, proxy: Optional[str]):
    """Con guarda: revisa el destino del salto (``BlockedDestinationError`` si es interno) y devuelve
    ``(host, puerto, ips)`` para fijar la conexión, o ``None`` si no hay que fijar (sin guarda, con proxy —el proxy
    resuelve: residuo documentado—, host literal o exento)."""
    if guard is None:
        return None
    ips = guard.check_url(url)
    if proxy or not ips:
        return None
    from urllib.parse import urlsplit
    u = urlsplit(url)
    literal = parse_ip(u.hostname or "")
    if literal is not None and (literal.version == 6 or str(literal) == (u.hostname or "")):
        return None                                  # literal canónico: el cliente conecta a esa misma IP
    # Una IPv4 en otra forma (``127.0.0.1.``, ancho completo) también se fija: curl lee ``1.2.3.4.`` como NOMBRE y lo
    # resolvía por su cuenta (sin entrada RESOLVE ni comprobación de ``primary_ip``), y httpx igual con getaddrinfo.
    host = u.hostname or ""
    if not host.isascii():
        # curl pasa el host no ASCII (ancho completo, IDN, punto ideográfico) a ASCII ANTES de mirar CURLOPT_RESOLVE:
        # una entrada con la forma cruda no casaría y curl resolvería por su cuenta (rebinding abierto). Se fija la
        # forma ASCII del nombre que se revisó (``getaddrinfo`` lo codifica igual) y el salto curl la usa en la URL.
        try:
            host = normalize_host(host).encode("idna").decode("ascii")
        except UnicodeError:
            host = ""
        if not re.fullmatch(r"[a-z0-9_.-]+", host):     # NFKC puede dar '/', '@', ':'… que partirían la URL
            raise guard._bloquear(normalize_host(u.hostname or ""), "host IDN sin forma ASCII válida")
    return (host, u.port or (443 if u.scheme.lower() == "https" else 80), ips)


def _hostname(url: str) -> str:
    from urllib.parse import urlsplit
    return urlsplit(url).hostname or ""


def _con_host(url: str, host: str) -> str:
    """``url`` con el host cambiado por ``host`` (esquema, usuario, puerto, ruta, query y fragmento intactos). Solo
    para una URL que :meth:`NetGuard.check_url` ya aceptó (autoridad sin ambigüedad: a lo sumo una ``@``)."""
    from urllib.parse import urlsplit
    esquema, _sep, resto = url.partition("://")
    corte = re.search(r"[/?#]", resto)
    autoridad, cola = (resto[:corte.start()], resto[corte.start():]) if corte else (resto, "")
    usuario, arroba, _hp = autoridad.rpartition("@")
    puerto = urlsplit(url).port
    return f"{esquema}://{usuario}{arroba}{host}{'' if puerto is None else ':' + str(puerto)}{cola}"


def _fijar_curl(sess: Any, fija, tunel: Optional[str] = None) -> None:
    """Opciones de la sesión guardada que fijan el salto (:func:`_opciones_fijar`), o se quitan sin ``fija``. La
    sesión es del hilo: la lista de ``CONNECT_TO`` vive en ``curl_options`` hasta el salto siguiente."""
    from curl_cffi.const import CurlOpt
    opts = dict(getattr(sess, "curl_options", None) or {})
    for op in (CurlOpt.RESOLVE, CurlOpt.CONNECT_TO, CurlOpt.HTTPPROXYTUNNEL):
        opts.pop(op, None)
    if fija:
        opts.update(_opciones_fijar(fija, tunel))
    sess.curl_options = opts


def _decodificacion_curl(sess: Any, python: bool) -> None:
    """Apaga (``python``) o devuelve la decodificación de ``Content-Encoding`` de libcurl en esta sesión (del hilo)."""
    from curl_cffi.const import CurlOpt
    opts = dict(getattr(sess, "curl_options", None) or {})
    if python:
        opts[CurlOpt.HTTP_CONTENT_DECODING] = 0
    else:
        opts.pop(CurlOpt.HTTP_CONTENT_DECODING, None)
    sess.curl_options = opts


def close_pool() -> None:
    """Cierra y descarta los clientes HTTP cacheados en el hilo ACTUAL (curl_cffi.Session / httpx.Client) y libera
    sus sockets de forma DETERMINISTA, en vez de depender del GC. Un servidor de larga vida que corre muchos lotes
    (hilos de trabajo efímeros) debería llamarlo al terminar el trabajo de cada hilo para no acumular descriptores
    (sockets en CLOSE_WAIT / ResourceWarning de httpx). No-op si el hilo no abrió clientes."""
    for name in ("curl", "httpx"):
        cache = _pool.__dict__.get(name) or {}
        for cli in list(cache.values()):
            try:
                cli.close()
            except Exception:  # noqa: BLE001
                pass
            # curl_cffi (0.15) crea un ThreadPoolExecutor por Session al hacer streaming y su close() NO lo apaga: el
            # worker (inactivo, no daemon) viviría hasta el fin del proceso. Se apaga sin esperar (si aún transfiere,
            # termina su trabajo y sale).
            ex = getattr(cli, "_executor", None)
            if ex is not None:
                try:
                    ex.shutdown(wait=False)
                except Exception:  # noqa: BLE001
                    pass
        _pool.__dict__[name] = {}


def cookies_from_context(ctx: Any, *, url: Optional[str] = None) -> list:
    """Cookies de un contexto de navegador COMO REGISTROS — el TRASPASO DE SESIÓN. El navegador hace lo caro y lo
    que solo él puede (login, captcha, federación WS-Fed/SAML, challenges) y de ahí sale la sesión; con estas
    cookies el cliente HTTP pide las MISMAS páginas sin navegador. Medido en un portal .NET real: la misma página
    4,9 s → 0,9 s, y un PDF de 12,4 MB en 0,28 s.

    Cada registro conserva TODO lo que da Playwright (``name``, ``value``, ``domain``, ``path``, ``expires``,
    ``httpOnly``, ``secure``, ``sameSite`` y ``partitionKey`` si viene) y el ``domain`` TAL CUAL: con punto inicial
    es una cookie de dominio; sin punto, de host. Así una sesión guardada vuelve al navegador idéntica
    (:func:`cookies_to_context`) y quien solo lee ``name``/``value``/``domain``/``path`` sigue funcionando.

    ⚠️ **Se conserva el ``domain`` de cada cookie, y eso NO es un detalle.** Un login FEDERADO reparte la
    sesión entre el proveedor de identidad y la aplicación (p.ej. ``FedAuth``/``FedAuth1`` en el sitio y las
    del STS en otro host). Si se aplanan a ``{nombre: valor}``, el cliente manda TODAS a TODOS los hosts y
    el servidor responde 500 — medido. Con el ámbito correcto, la misma petición devuelve 200.

    ``url`` opcional filtra por dominio. **Úsalo con cuidado**: en un flujo federado deja fuera las cookies
    del proveedor de identidad y rompe la renovación silenciosa del token. Por eso el default es NO filtrar.

    Devuelve ``[]`` ante cualquier problema (contexto cerrado, driver sin ``cookies()``): el caller degrada
    al navegador, nunca revienta. Genérico: no sabe de ningún portal en concreto. Para el cliente HTTP de Talos
    pásalos tal cual (``make_fetcher(cookies=registros)``) o usa :meth:`TalosSession.from_context`."""
    return records_from_context(ctx, url=url)


def _url_de_particion(pk: Any, registro: dict, url: Optional[str]) -> str:
    """URL contra la que se juzga una cookie particionada: la de ``url`` si se pasó; si no, el dominio de la cookie con
    el esquema de su partición (un sitio ``http`` tiene partición ``http://…``), o ``https`` si la partición no lo dice."""
    if url:
        return str(url)
    try:
        esquema = urlsplit(str(pk)).scheme.lower()
    except ValueError:
        esquema = ""
    return f"{esquema if esquema in ('http', 'https') else 'https'}://" + str(registro.get("domain") or "").lstrip(".") + "/"


def jar_from_context(ctx: Any, *, url: Optional[str] = None):
    """``httpx.Cookies`` con el ÁMBITO de cada cookie como en el navegador, o ``None`` sin httpx.

    Dominio con punto → cookie de dominio; sin punto → cookie de HOST (solo viaja a ese host). Una particionada
    (CHIPS) de la partición de OTRO sitio no entra: un pedido directo no la lleva y este jar no sabe de particiones.
    Sirve a un cliente
    httpx propio y también al de Talos (``make_fetcher(cookies=jar)``, con httpx o con curl_cffi). Para el ida y
    vuelta con el navegador prefiere :class:`~talos.cookiesession.TalosSession`."""
    try:
        import httpx
    except Exception:  # noqa: BLE001 — sin httpx el caller usará TalosSession, el dict plano o el navegador
        return None
    jar = httpx.Cookies()
    for r in records_from_context(ctx, url=url):
        pk = r.get("partitionKey")
        if pk is not None and not _particion_aplica(pk, r.get("_crHasCrossSiteAncestor"),
                                                    _url_de_particion(pk, r, url)):
            continue        # CHIPS: partición de otro sitio de nivel superior; un jar sin particiones la mandaría
        c = cookie_from_record(r)
        if c is not None:
            jar.jar.set_cookie(c)
    return jar


def cookies_planas(registros: list) -> dict:
    """``{nombre: valor}`` desde los registros de :func:`cookies_from_context`.

    Sirve en sitios de UN SOLO dominio; en un login FEDERADO pierde datos (gana el último valor y todos los hosts
    reciben el mismo). Por eso AVISA (``UserWarning``) cuando un mismo nombre aparece en dominios o rutas distintos.
    Prefiere pasar los registros o una :class:`~talos.cookiesession.TalosSession` al cliente de Talos."""
    out: dict = {}
    ambitos: dict = {}
    for c in registros or []:
        try:
            nombre, valor = c["name"], c["value"]
            ambito = (str(c.get("domain") or "").lower(), c.get("path") or "/")
        except Exception:  # noqa: BLE001
            continue
        out[nombre] = valor
        ambitos.setdefault(nombre, set()).add(ambito)
    repetidas = sorted(n for n, a in ambitos.items() if len(a) > 1)
    if repetidas:
        warnings.warn(f"cookies_planas: {', '.join(repetidas)} aparece en varios dominios o rutas; al aplanar se "
                      "pierde el ámbito y todos los hosts reciben el mismo valor (usa TalosSession o los registros)",
                      UserWarning, stacklevel=2)
    return out


def cookies_to_context(ctx: Any, sesion_o_registros: Any, *, now: Optional[float] = None) -> dict:
    """Devuelve al NAVEGADOR lo que cambió por HTTP (el camino de vuelta del traspaso).

    - Con una :class:`~talos.cookiesession.TalosSession`: aplica SOLO lo que el servidor cambió en ella (cookies
      nuevas o renovadas y los BORRADOS por ``Max-Age=0``/``Expires`` pasado) y los da por entregados.
    - Con registros (formato de :func:`cookies_from_context`), un ``CookieJar`` o un ``httpx.Cookies``: aplica los
      que difieren de lo que el navegador ya tiene; un registro con ``deleted=True`` o vencido se borra.

    En los dos casos conserva ``httpOnly``/``secure``/``sameSite``/``partitionKey`` de la cookie que reemplaza.
    Devuelve ``{"added", "updated", "deleted", "unchanged"}``. Un ``dict`` plano no tiene ámbito → ``TypeError``."""
    x = sesion_o_registros
    if isinstance(x, TalosSession):
        return x.to_context(ctx)
    if isinstance(x, dict):
        raise TypeError("cookies_to_context: un dict plano no tiene dominio ni ruta; pasa registros o TalosSession")
    if isinstance(x, (list, tuple)):
        regs = [r for r in x if isinstance(r, dict)]
    else:
        regs = TalosSession(x).to_records()             # CookieJar / httpx.Cookies
    return apply_records_to_context(ctx, regs, now=now)


# ---- cliente: cuál, y UN salto sin cookies ni redirecciones -------------------------------------------------
_CLIENTES = ("curl_cffi", "httpx")
_curl_discard: Optional[bool] = None


def _clientes() -> Tuple[str, ...]:
    """Orden de clientes a probar; ``TALOS_HTTP_CLIENT`` lo fuerza (ver docstring del módulo)."""
    forzado = (os.environ.get("TALOS_HTTP_CLIENT") or "").strip().lower()
    if not forzado:
        return _CLIENTES
    if forzado == "httpx":
        return ("httpx",)
    if forzado in ("curl_cffi", "curl-cffi", "curl"):
        return ("curl_cffi",)
    warnings.warn(f"TALOS_HTTP_CLIENT={forzado!r} no es 'httpx' ni 'curl_cffi': se usa el orden por defecto",
                  RuntimeWarning, stacklevel=3)
    return _CLIENTES


def _curl_admite_discard() -> bool:
    """¿Esta versión de curl_cffi acepta ``discard_cookies``? (se mira la firma una vez: reintentar una petición
    ante un ``TypeError`` podría DUPLICAR un POST)."""
    global _curl_discard
    if _curl_discard is None:
        try:
            import inspect

            from curl_cffi.requests import Session
            _curl_discard = "discard_cookies" in inspect.signature(Session.request).parameters
        except Exception:  # noqa: BLE001
            _curl_discard = False
    return _curl_discard


class IdleTimeout(TalosError, TimeoutError):
    """Pasó ``idle_timeout`` segundos sin recibir bytes del cuerpo (igual en curl_cffi y en httpx)."""


class _Plazo(float):
    """El ``timeout`` de siempre (un ``float``: conexión) con el plazo de INACTIVIDAD pegado (``.idle``). Viaja por
    ``send``/``one`` sin tocar sus firmas; sin ``.idle`` nada cambia."""
    idle: Optional[float] = None


def _plazo(timeout: float, idle_timeout: Optional[float]) -> float:
    if not idle_timeout:
        return timeout
    p = _Plazo(timeout)
    p.idle = float(idle_timeout)
    return p


_VERSIONES_CURL = {1: "HTTP/1.0", 2: "HTTP/1.1", 3: "HTTP/2", 30: "HTTP/3"}   # CURL_HTTP_VERSION_* negociada


def _tiempos_curl(resp: Any) -> Any:
    """Deja en ``resp._talos_timing`` los tiempos por fase (ms) que curl midió. curl los da acumulados desde el inicio
    del salto: dns = NAMELOOKUP; connect = CONNECT - NAMELOOKUP; tls = APPCONNECT - CONNECT (``None`` en http plano,
    donde curl da 0); ttfb = STARTTRANSFER; total = TOTAL. Con la conexión reusada curl da 0 y las fases son 0.0.
    Además la versión HTTP (``CURLINFO_HTTP_VERSION``) y si se reusó la conexión (``NUM_CONNECTS`` = 0)."""
    try:
        infos = getattr(resp, "infos", None) or {}
        v = {str(getattr(k, "name", k)).upper(): x for k, x in infos.items()}
        if not v:
            return resp
        dns, con, app = v.get("NAMELOOKUP_TIME"), v.get("CONNECT_TIME"), v.get("APPCONNECT_TIME")
        st, tot = v.get("STARTTRANSFER_TIME"), v.get("TOTAL_TIME")

        def ms(x):
            return None if x is None else round(float(x) * 1000.0, 3)
        https = str(getattr(resp, "url", "")).lower().startswith("https")
        resp._talos_timing = {
            "dns_ms": ms(dns),
            "connect_ms": None if con is None else ms(max(0.0, con - (dns or 0.0))),
            "tls_ms": ms(max(0.0, app - (con or 0.0))) if (https and app is not None) else None,
            "ttfb_ms": ms(st), "total_ms": ms(tot),
            "http_version": _VERSIONES_CURL.get(getattr(resp, "http_version", None)),
            "reused": None if v.get("NUM_CONNECTS") is None else int(v["NUM_CONNECTS"]) == 0}
    except Exception:  # noqa: BLE001 — sin tiempos (None), nunca un fallo de la petición
        pass
    return resp


class SchemeNotAllowedError(TalosError, ValueError):
    """El egreso HTTP solo va a ``http``/``https``. El curl de curl_cffi habla además ``file:`` (lee el disco local),
    ``gopher:``, ``dict:``, ``telnet:``, ``ftp:``, ``ldap:``, ``smtp:``… (bytes arbitrarios a cualquier puerto TCP);
    httpx ya los rechazaba. ``any_scheme=True`` en :func:`make_fetcher`/:func:`make_requester` vuelve a lo de antes."""


_ESQUEMA_EGRESO = re.compile(r"[\x00-\x20]*([A-Za-z][A-Za-z0-9+.\-]*):")


def _exigir_web(url: Any) -> None:
    """``SchemeNotAllowedError`` si ``url`` no es http(s) (o no trae esquema: curl adivinaría ``http``/``ftp``). El
    mensaje no lleva la URL: puede ser una ruta local."""
    m = _ESQUEMA_EGRESO.match(str(url or ""))
    esquema = m.group(1).lower() if m else ""
    if esquema not in ("http", "https"):
        raise SchemeNotAllowedError(f"el egreso HTTP solo va a http y https, no a {esquema or '(sin esquema)'}:")


class ResponseFramingError(TalosError, RuntimeError):
    """La respuesta trae dos ``Content-Length`` distintos: su cuerpo es ambiguo y no se entrega (RFC 9112 §6.3; httpx y
    Chromium también la rechazan). curl_cffi tomaba uno y daba un 200 con el cuerpo cortado como si fuera completo."""


def _exigir_longitud_unica(resp: Any) -> None:
    try:
        valores = resp.headers.get_list("content-length")
    except Exception:  # noqa: BLE001 — cabeceras sin get_list (un doble de prueba): nada que mirar
        return
    if len({v.strip() for x in valores or () for v in str(x).split(",")}) > 1:
        close_response(resp)
        raise ResponseFramingError("respuesta con dos Content-Length distintos: no se entrega")


HTTP_MAX_BODY_MB = 64                     # tope por defecto (Config.http_max_body_mb), en MiB
MAX_BODY_BYTES = HTTP_MAX_BODY_MB << 20   # el mismo, en bytes (make_fetcher(max_body_bytes=))


class BodyTooLargeError(TalosError, RuntimeError):
    """El cuerpo de la respuesta, YA descomprimido, pasa ``max_body_bytes`` (:func:`make_fetcher`,
    ``Config.http_max_body_mb``). Se corta al leer, sin tenerlo entero en memoria, y no se entrega un cuerpo cortado
    (RN-02). ``limit`` es el tope en bytes."""

    def __init__(self, limit: int):
        self.limit = int(limit)
        super().__init__(f"el cuerpo de la respuesta pasa el tope de {self.limit / 1048576:g} MiB "
                         "(max_body_bytes / Config.http_max_body_mb); no se entrega cortado")


class ContentDecodingError(TalosError, RuntimeError):
    """La respuesta no se pudo descomprimir entera: un ``Content-Encoding`` que el cliente no conoce, o un cuerpo
    comprimido truncado o corrupto. No se entrega (RN-02): ni los bytes crudos como si fueran el texto ni un cuerpo a
    medias. ``strict_decoding=False`` (``Config.http_strict_decoding``) vuelve a lo de antes."""


def _validar_tope_cuerpo(tope: Any) -> Optional[int]:
    if tope is None:
        return None
    if isinstance(tope, bool) or not isinstance(tope, int) or tope <= 0:
        raise ValueError(f"max_body_bytes debe ser un entero > 0 o None (es {tope!r})")
    return tope


def body_options(cfg: Any) -> dict:
    """Los kwargs de ``Config.http_max_body_mb`` y ``Config.http_strict_decoding`` para :func:`make_fetcher`. Vacío
    con los valores por defecto: la llamada queda idéntica (y un doble de prueba sin esos argumentos sigue sirviendo)."""
    out: dict = {}
    mb = getattr(cfg, "http_max_body_mb", HTTP_MAX_BODY_MB)
    if mb != HTTP_MAX_BODY_MB:
        out["max_body_bytes"] = None if mb is None else max(1, int(mb * 1048576))
    if not getattr(cfg, "http_strict_decoding", True):
        out["strict_decoding"] = False
    return out


class _CuerpoAcotado:
    """``content_callback`` de curl_cffi: junta el cuerpo YA descomprimido (curl lo entrega en trozos de ≤16 KiB) y,
    al pasar ``tope``, devuelve ``CURL_WRITEFUNC_ERROR``: curl aborta la transferencia (código 23) y el salto lo
    vuelve :class:`BodyTooLargeError`. En memoria nunca hay más que ``tope`` más un trozo (una lista de trozos: un
    ``BytesIO`` que crece copia y llegaba al doble del tope).

    Con la decodificación de libcurl apagada (:func:`_curl_decodifica_en_python`) lo que llega es el cuerpo CRUDO
    (comprimido): el callback no conoce las cabeceras, así que junta hasta ``tope + holgura`` (un comprimido
    incompresible pasa de ``tope`` por unos bytes) y la descompresión, con el tope exacto, es después
    (:func:`_contenido_curl_python`). ``tope=None`` = sin tope."""
    __slots__ = ("tope", "cap", "trozos", "n", "excedido")

    def __init__(self, tope: Optional[int], holgura: int = 0):
        self.tope = None if tope is None else int(tope)
        self.cap = None if tope is None else self.tope + int(holgura)
        self.trozos: list = []
        self.n = 0
        self.excedido = False

    def valor(self) -> bytes:
        datos, self.trozos = b"".join(self.trozos), []
        return datos

    def __call__(self, trozo: bytes) -> int:
        self.n += len(trozo)
        if self.cap is not None and self.n > self.cap:
            self.excedido = True
            try:
                from curl_cffi.curl import CURL_WRITEFUNC_ERROR
            except Exception:  # noqa: BLE001 — el valor de libcurl (curl.h)
                CURL_WRITEFUNC_ERROR = 0xFFFFFFFF
            return CURL_WRITEFUNC_ERROR
        self.trozos.append(trozo)
        return len(trozo)


def _error_de_cuerpo_curl(exc: BaseException, acotado: Optional[_CuerpoAcotado],
                          estricto: bool) -> Optional[BaseException]:
    """El error propio que corresponde a un fallo de curl leyendo el cuerpo, o ``None`` (el fallo sube tal cual).
    Con el ``content_callback`` de Talos puesto, un 23 que no pidió el tope viene de la cadena de decodificadores de
    curl (gzip, br o zstd corruptos); el 61 es un ``Content-Encoding`` que curl no conoce."""
    if acotado is not None and acotado.excedido:
        return BodyTooLargeError(acotado.tope)
    code = getattr(exc, "code", None)
    if estricto and isinstance(code, int) and (code == 61 or (code == 23 and acotado is not None)):
        return ContentDecodingError(f"curl no pudo descomprimir la respuesta (código {int(code)})")
    return None


_PIEZA_DECODIFICADA = 64 << 10   # salida máxima por paso al descomprimir gzip/deflate (zlib max_length)
_ENTRADA_DELEGADA = 1             # br con una biblioteca sin output_buffer_limit: entrada por paso (1 byte)
_GZIP_WBITS = 31                 # zlib.MAX_WBITS | 16: con cabecera y cola gzip


class _DecoZlib:
    """gzip o deflate POR TROZOS, con la salida acotada en cada paso (``max_length``): una bomba no se infla de golpe.

    Estricto (por defecto): el flujo debe terminar (``eof``); si no, :class:`ContentDecodingError` (truncado). Un gzip
    de varios miembros (RFC 1952 §2.2) se lee entero; httpx se quedaba con el primero. Lo que sigue al último miembro
    y no empieza como uno (basura, ceros de relleno) se ignora, como antes. ``deflate`` acepta zlib o deflate crudo,
    como httpx. No estricto: lo de httpx (un solo miembro, un flujo cortado se entrega)."""

    def __init__(self, nombre: str, gzip: bool, estricto: bool):
        import zlib
        self._zlib = zlib
        self.nombre, self.gzip, self.estricto = nombre, gzip, estricto
        self.d = zlib.decompressobj(_GZIP_WBITS if gzip else zlib.MAX_WBITS)
        self.primero = not gzip          # deflate: si el primer paso falla, se prueba deflate crudo
        self.visto = False
        self.completos = 0               # miembros gzip terminados
        self.cabeza = b""                # primeros bytes del miembro en curso (tras uno completo)
        self.basura = False
        self.espera = b""                # deflate: el primer byte suelto, hasta ver la cabecera zlib entera (2)

    def _error(self, exc: Exception) -> Exception:
        if self.estricto:
            return ContentDecodingError(f"cuerpo {self.nombre} corrupto ({exc})")
        import httpx
        return httpx.DecodingError(str(exc))

    def decode(self, data: bytes):
        if self.primero and data:
            # Con UN byte zlib no ve la cabecera ni se queja: el primer intento «pasaba» y la vuelta al deflate crudo
            # ya no se probaba (el resultado dependía de cómo llegara partido el cuerpo).
            data, self.espera = self.espera + data, b""
            if len(data) < 2:
                self.espera, self.visto = data, True
                return
        while data and not self.basura:
            self.visto = True
            if self.d.eof:                           # terminó un miembro (o el flujo deflate)
                self.completos += 1
                if not (self.gzip and self.estricto):
                    self.basura = True               # lo de httpx: lo que sigue al primer flujo no se lee
                    return
                self.d = self._zlib.decompressobj(_GZIP_WBITS)
                self.cabeza = b""
            if self.completos and len(self.cabeza) < 2:
                self.cabeza += data[:2 - len(self.cabeza)]
                if not b"\x1f\x8b".startswith(self.cabeza):
                    self.basura = True               # no empieza como un miembro gzip: cola ignorada, como antes
                    return
            try:
                out = self.d.decompress(data, _PIEZA_DECODIFICADA)
            except self._zlib.error as exc:
                if self.primero:                     # deflate sin cabecera zlib (crudo), como httpx
                    self.primero = False
                    self.d = self._zlib.decompressobj(-self._zlib.MAX_WBITS)
                    continue
                raise self._error(exc) from None
            self.primero = False
            data = self.d.unused_data if self.d.eof else self.d.unconsumed_tail
            if out:
                yield out

    def flush(self):
        previo = b""
        if self.espera:                              # todo el cuerpo deflate fue un byte (nunca da salida)
            espera, self.espera, self.primero = self.espera, b"", False
            try:
                previo = self.d.decompress(espera)
            except self._zlib.error as exc:
                raise self._error(exc) from None
        if self.basura or not self.visto:
            return ()
        try:
            out = previo + self.d.flush()
        except self._zlib.error as exc:
            raise self._error(exc) from None
        if self.estricto and not self.d.eof:
            raise ContentDecodingError(f"cuerpo {self.nombre} truncado: el flujo comprimido no termina; "
                                       "no se entrega a medias")
        return (out,) if out else ()


def _modulo_brotli():
    """``brotli`` (Google) o ``brotlicffi``, el que importe; ``None`` si ninguno (extra ``[fast]``)."""
    import importlib
    for nombre in ("brotli", "brotlicffi"):
        try:
            return importlib.import_module(nombre)
        except Exception:  # noqa: BLE001 — no instalado (o una rueda rota)
            continue
    return None


def _backend_zstd():
    """``("std", compression.zstd)`` en Python 3.14+, si no ``("zstandard", zstandard)``; ``None`` si ninguno."""
    try:
        from compression import zstd as modulo
        return "std", modulo
    except Exception:  # noqa: BLE001 — Python < 3.14, o 3.14 compilado sin zstd
        pass
    try:
        import zstandard as modulo
        return "zstandard", modulo
    except Exception:  # noqa: BLE001
        return None


class _DecoBrotli:
    """``br`` POR TROZOS con ``brotli``/``brotlicffi``, la salida acotada en cada paso (``output_buffer_limit``: una
    bomba no se infla de golpe). Con una biblioteca que no lo acepta (brotli < 1.2) la entrada va de a UN byte y el
    tope se mira tras cada paso: medido con bombas reales de 64 y 256 MiB (54 y 211 bytes), un byte da como máximo
    16 MiB (``MLEN`` de un meta-bloque, el tope del formato), no los 64 MiB de antes con pasos de 1 KiB. Por eso los
    clientes httpx de Talos no anuncian ``br`` en ese caso (:func:`_sin_br_si_no_acota`); esto cubre al servidor que
    lo manda igual. Estricto: un flujo que no termina → :class:`ContentDecodingError` (truncado)."""

    def __init__(self, nombre: str, modulo: Any, estricto: bool):
        self.nombre, self.mod, self.estricto = nombre, modulo, estricto
        self.d = modulo.Decompressor()
        self.visto = False
        self.limite = True

    def _error(self, exc: Exception) -> Exception:
        if self.estricto:
            return ContentDecodingError(f"cuerpo {self.nombre} corrupto ({exc})")
        import httpx
        return httpx.DecodingError(str(exc))

    def decode(self, data: bytes):
        if not data:
            return
        self.visto = True
        d = self.d
        try:
            if self.limite:
                try:
                    out = d.process(data, output_buffer_limit=_PIEZA_DECODIFICADA)
                except TypeError:                    # sin ``output_buffer_limit``: nada se consumió
                    self.limite = False
                    _avisa_brotli_viejo()
                else:
                    while out:                       # con el tope alcanzado, lo que falta sale con entrada vacía
                        yield out
                        out = d.process(b"", output_buffer_limit=_PIEZA_DECODIFICADA)
                    return
            # La salida chica de cada byte se junta hasta _PIEZA_DECODIFICADA antes de entregarla: de a un byte salían
            # millones de piezas de 1–20 bytes y la lista del cuerpo pesaba ~120 veces lo leído (medido: 493 MiB de
            # pico por un br de 4 MiB al azar). Una salida grande sale tal cual, sin copiarla. El tope se sigue
            # mirando tras cada pieza: como mucho una pieza (≤ 16 MiB, un paso) por encima.
            junto = bytearray()
            for i in range(0, len(data), _ENTRADA_DELEGADA):
                out = d.process(data[i:i + _ENTRADA_DELEGADA])
                if not out:
                    continue
                if len(out) >= _PIEZA_DECODIFICADA:
                    if junto:
                        yield bytes(junto)
                        junto = bytearray()
                    yield out
                    continue
                junto += out
                if len(junto) >= _PIEZA_DECODIFICADA:
                    yield bytes(junto)
                    junto = bytearray()
            if junto:
                yield bytes(junto)
        except self.mod.error as exc:
            raise self._error(exc) from None

    def flush(self):
        if self.estricto and self.visto:
            fin = getattr(self.d, "is_finished", None)
            if callable(fin) and not fin():
                raise ContentDecodingError(f"cuerpo {self.nombre} truncado: el flujo comprimido no termina; "
                                           "no se entrega a medias")
        return ()


class _PasosZstd:
    """Parte la entrada zstd en tramos con A LO SUMO UN bloque de salida cada uno (≤ 128 KiB).

    ``zstandard`` descomprime todo lo que se le da de una vez (no tiene ``max_length``): una bomba de 1 GB cabe en
    ~40 KB de entrada. Aquí se lee la estructura del frame (RFC 8878: cabecera, bloques con 3 bytes de cabecera, suma
    opcional, frames de salto) solo para cortar la entrada al final de cada bloque; los bytes llegan a ``zstandard``
    en el mismo orden, así que un error de lectura aquí solo cambia el tamaño de los tramos, no el resultado."""

    def __init__(self):
        self.fase = "magia"
        self.cab = bytearray()
        self.falta = 0
        self.resto = 0
        self.suma = False
        self.ultimo = False

    def _tras_cuerpo(self) -> bool:
        """Termina un cuerpo (bloque, suma o frame de salto); ¿hay que cortar el tramo aquí?"""
        if self.fase == "cuerpo" and not self.ultimo:
            self.fase = "bloque"
            return True
        if self.fase == "cuerpo" and self.suma:
            self.fase, self.falta = "cola", 4
            return False
        self.fase = "magia"
        return True

    def tramos(self, data: bytes):
        i, ini, fin = 0, 0, len(data)
        necesito = {"magia": 4, "desc": 1, "bloque": 3, "tam": 4}
        while i < fin:
            f = self.fase
            if f == "libre":
                break
            if f in ("cuerpo", "cola", "salto"):
                k = min(self.falta, fin - i)
                i += k
                self.falta -= k
                if self.falta == 0 and self._tras_cuerpo():
                    yield data[ini:i]
                    ini = i
                continue
            n = self.resto if f == "resto" else necesito[f]
            k = min(n - len(self.cab), fin - i)
            self.cab += data[i:i + k]
            i += k
            if len(self.cab) < n:
                break
            cab, self.cab = bytes(self.cab), bytearray()
            if f == "magia":
                if cab == b"\x28\xb5\x2f\xfd":
                    self.fase = "desc"
                elif cab[0] & 0xF0 == 0x50 and cab[1:] == b"\x2a\x4d\x18":
                    self.fase = "tam"                # frame de salto: 4 bytes de tamaño y esa cantidad de bytes
                else:
                    self.fase = "libre"              # no es zstd: zstandard dirá el error
            elif f == "desc":
                d = cab[0]
                fcs = d >> 6
                self.suma = bool(d & 4)
                self.resto = ((0 if d & 32 else 1) + (0, 1, 2, 4)[d & 3]
                              + ((1 if d & 32 else 0) if fcs == 0 else (2, 4, 8)[fcs - 1]))
                self.fase = "resto" if self.resto else "bloque"
            elif f == "resto":
                self.fase = "bloque"
            elif f == "tam":
                self.fase, self.falta = "salto", int.from_bytes(cab, "little")
                if self.falta == 0 and self._tras_cuerpo():
                    yield data[ini:i]
                    ini = i
            else:                                    # bloque
                h = int.from_bytes(cab, "little")
                tipo = (h >> 1) & 3
                self.ultimo = bool(h & 1)
                if tipo == 3:                        # reservado: zstandard dirá el error
                    self.fase = "libre"
                    continue
                self.fase, self.falta = "cuerpo", (1 if tipo == 1 else h >> 3)
                if self.falta == 0 and self._tras_cuerpo():
                    yield data[ini:i]
                    ini = i
        if ini < fin:
            yield data[ini:]


class _DecoZstd:
    """``zstd`` POR TROZOS con la salida acotada en cada paso. Python 3.14+: ``compression.zstd`` con ``max_length``.
    Antes: ``zstandard`` con la entrada cortada por bloques (:class:`_PasosZstd`). Varios frames seguidos se leen
    enteros. Estricto: un frame sin terminar → :class:`ContentDecodingError` (truncado)."""

    def __init__(self, nombre: str, backend: Tuple[str, Any], estricto: bool):
        self.nombre, self.estricto = nombre, estricto
        self.tipo, self.mod = backend
        self.pasos = _PasosZstd() if self.tipo == "zstandard" else None
        self.visto = False
        self.d = self._nuevo()

    def _nuevo(self):
        d = self.mod.ZstdDecompressor()
        return d if self.tipo == "std" else d.decompressobj()

    def _error(self, exc: Exception) -> Exception:
        if self.estricto:
            return ContentDecodingError(f"cuerpo {self.nombre} corrupto ({exc})")
        import httpx
        return httpx.DecodingError(str(exc))

    def _paso_std(self, data: bytes):
        if self.d.eof:
            self.d = self._nuevo()
        while True:
            out = self.d.decompress(data, _PIEZA_DECODIFICADA)
            if out:
                yield out
            if self.d.eof:
                data = self.d.unused_data            # lo que sigue al frame: otro frame
                if not data:
                    return
                self.d = self._nuevo()
            elif self.d.needs_input:
                return
            else:
                data = b""                           # salida aún pendiente: seguir sin entrada nueva

    def _paso_zstandard(self, data: bytes):
        while data:
            if self.d.eof:
                self.d = self._nuevo()
            out = self.d.decompress(data)
            data = self.d.unused_data if self.d.eof else b""
            if out:
                yield out

    def decode(self, data: bytes):
        if not data:
            return
        self.visto = True
        try:
            if self.pasos is None:
                yield from self._paso_std(data)
            else:
                for tramo in self.pasos.tramos(data):
                    yield from self._paso_zstandard(tramo)
        except self.mod.ZstdError as exc:
            raise self._error(exc) from None

    def flush(self):
        if self.visto and not self.d.eof:
            if not self.estricto:                    # lo de antes: el ZStandardDecoder de httpx también avisaba
                import httpx
                raise httpx.DecodingError("Zstandard data is incomplete")
            raise ContentDecodingError(f"cuerpo {self.nombre} truncado: el flujo comprimido no termina; "
                                       "no se entrega a medias")
        return ()


def _decodificador_br_zstd(nombre: str, estricto: bool):
    """El decodificador de ``br`` o ``zstd`` si su biblioteca está instalada; si no, ``None``."""
    if nombre == "br":
        modulo = _modulo_brotli()
        return None if modulo is None else _DecoBrotli(nombre, modulo, estricto)
    backend = _backend_zstd()
    return None if backend is None else _DecoZstd(nombre, backend, estricto)


_AVISO_CURL_DECODIFICA = [False]
_AVISO_BROTLI_VIEJO = [False]
_BROTLI_ACOTA: dict = {}


_AVISO_MU = threading.Lock()


def _avisa_brotli_viejo() -> None:
    """Avisa UNA vez en el log de un ``brotli`` que no acota la salida por paso (también con varios hilos a la vez)."""
    with _AVISO_MU:
        if _AVISO_BROTLI_VIEJO[0]:
            return
        _AVISO_BROTLI_VIEJO[0] = True
    logging.getLogger("talos.http").warning(
        "brotli sin output_buffer_limit (< 1.2): no se anuncia br y, si el servidor lo manda, se lee de a un byte; "
        "instala brotli>=1.2 (extra [fast])")


def _sin_br_si_no_acota(headers: Any, acotar: bool) -> Any:
    """Las cabeceras del salto httpx con ``Accept-Encoding`` sin ``br`` cuando Talos lee con tope o en estricto
    (``acotar``) y el ``brotli`` instalado no acota la salida por paso (< 1.2): una bomba br no se pide. httpx anuncia
    ``br`` solo si importa brotli, y el cliente es del pool del hilo, así que se fija aquí, por petición: ``gzip,
    deflate`` más ``zstd`` si hay backend. Respeta el ``Accept-Encoding`` del usuario. Sin ``brotli``, o con uno que
    acota, devuelve ``headers`` tal cual."""
    if not acotar:
        return headers
    br = _modulo_brotli()
    if br is None or _brotli_acota_la_salida(br):
        return headers
    _avisa_brotli_viejo()
    if any(str(k).lower() == "accept-encoding" for k in (headers or {})):
        return headers
    nuevo = dict(headers or {})
    nuevo["Accept-Encoding"] = "gzip, deflate" + (", zstd" if _backend_zstd() is not None else "")
    return nuevo


def _brotli_acota_la_salida(modulo: Any) -> bool:
    """¿El ``Decompressor`` de ``modulo`` acepta ``output_buffer_limit`` (brotli ≥ 1.2)? Sin él la entrada va de a un
    byte (:class:`_DecoBrotli`) y un paso puede dar hasta 16 MiB (un meta-bloque) antes de mirar el tope."""
    ok = _BROTLI_ACOTA.get(modulo)
    if ok is None:
        try:
            modulo.Decompressor().process(b"", output_buffer_limit=1)
            ok = True
        except TypeError:
            ok = False
        except Exception:  # noqa: BLE001 — aceptó el argumento (y se quejó de otra cosa)
            ok = True
        _BROTLI_ACOTA[modulo] = ok
    return ok


def _curl_decodifica_en_python(estricto: bool) -> bool:
    """¿Se apaga la decodificación de libcurl para hacerla en Python? Solo con ``strict_decoding`` y con los cuatro
    decodificadores que curl anuncia (gzip y deflate son de la biblioteca estándar; si faltan ``brotli`` o ``zstd``,
    no). Sin ellos libcurl decodifica como antes y un gzip/deflate truncado no se detecta: se avisa una vez. Un
    ``brotli`` que no acota la salida por paso (< 1.2, :func:`_brotli_acota_la_salida`) cuenta como ausente: libcurl
    escribe de a ≤16 KiB y el tope se mira en cada trozo."""
    if not estricto:
        return False
    br = _modulo_brotli()
    if br is not None and _brotli_acota_la_salida(br) and _backend_zstd() is not None:
        return True
    if not _AVISO_CURL_DECODIFICA[0]:
        _AVISO_CURL_DECODIFICA[0] = True
        logging.getLogger("talos.http").warning(
            "curl_cffi: faltan brotli >= 1.2 o zstandard (extra [fast]); libcurl descomprime por dentro y un cuerpo "
            "gzip/deflate truncado NO se detecta")
    return False


class _Cadena:
    """La cadena de decodificadores de una respuesta, para empujar el cuerpo crudo trozo a trozo (``empujar``) y
    cerrar (``terminar``). Un ``Content-Encoding`` desconocido (estricto) sube al llegar el primer byte, no antes:
    una respuesta sin cuerpo (HEAD, 204, 304) no falla por su cabecera."""
    __slots__ = ("decs", "error")

    def __init__(self, headers: Any, estricto: bool):
        self.error = None
        try:
            self.decs = _decodificadores(headers, estricto)
        except ContentDecodingError as exc:
            self.decs, self.error = [], exc

    def __bool__(self) -> bool:
        return bool(self.decs) or self.error is not None

    def empujar(self, crudo: bytes):
        if self.error is not None:
            raise self.error
        trozos: Iterable[bytes] = (crudo,)
        for dec in self.decs:
            trozos = _por(dec, trozos)
        return trozos

    def terminar(self):
        for i, dec in enumerate(self.decs):
            resto: Iterable[bytes] = dec.flush()
            for siguiente in self.decs[i + 1:]:
                resto = _por(siguiente, resto)
            yield from resto


def _contenido_curl_python(resp: Any, acotado: _CuerpoAcotado, estricto: bool) -> bytes:
    """El cuerpo de una respuesta de curl_cffi que llegó CRUDA al ``content_callback`` (decodificación de libcurl
    apagada), descomprimido POR TROZOS con el tope exacto sobre lo descomprimido (:class:`BodyTooLargeError`)."""
    tope = acotado.tope
    if acotado.n == 0:
        return b""
    cadena = _Cadena(resp.headers, estricto)
    if not cadena:                                   # sin Content-Encoding (o identity): el cuerpo es lo recibido
        if tope is not None and acotado.n > tope:
            raise BodyTooLargeError(tope)
        return acotado.valor()
    crudos, acotado.trozos = acotado.trozos, []
    crudos.reverse()
    piezas: list = []
    n = 0

    def juntar(trozos):
        nonlocal n
        for p in trozos:
            n += len(p)
            if tope is not None and n > tope:
                raise BodyTooLargeError(tope)
            piezas.append(p)

    while crudos:
        juntar(cadena.empujar(crudos.pop()))
    juntar(cadena.terminar())
    return b"".join(piezas)


def _descomprimir_flujo(cadena: _Cadena, crudos: Iterable[bytes]):
    """Los trozos de un cuerpo en streaming (``iter_body``) ya descomprimidos; el truncado se avisa al final."""
    for crudo in crudos:
        yield from cadena.empujar(crudo)
    yield from cadena.terminar()


def _decodificadores(headers: Any, estricto: bool) -> list:
    """La cadena para deshacer ``Content-Encoding`` (la última codificación aplicada va primero). Estricto: una que
    no se conoce → :class:`ContentDecodingError`; si no, se salta como hacía httpx (y los bytes quedan crudos)."""
    try:
        valores = headers.get_list("content-encoding", split_commas=True)
    except TypeError:
        valores = [v for x in headers.get_list("content-encoding") for v in str(x).split(",")]
    cadena: list = []
    for v in valores:
        v = str(v).strip().lower()
        if v in ("", "identity") or (estricto and v == "none"):        # "none": el alias de identity de curl
            continue
        if v == "gzip" or (estricto and v == "x-gzip"):
            cadena.append(_DecoZlib(v, True, estricto))
        elif v == "deflate":
            cadena.append(_DecoZlib(v, False, estricto))
        else:
            dec = _decodificador_br_zstd(v, estricto) if v in ("br", "zstd") else None
            if dec is not None:
                cadena.append(dec)
            elif estricto:
                raise ContentDecodingError(f"Content-Encoding desconocido para este cliente: {v[:40]!r}; no se "
                                           "entregan los bytes crudos como si fueran el cuerpo")
    return list(reversed(cadena))


def _por(dec: Any, trozos: Iterable[bytes]):
    for t in trozos:
        yield from dec.decode(t)


def _cuerpo_httpx(resp: Any, tope: Optional[int], estricto: bool) -> bytes:
    """El cuerpo de una respuesta httpx abierta (``stream=True``), descomprimido POR TROZOS y con tope: se corta al
    LEER (:class:`BodyTooLargeError`), nunca con todo en memoria. Un ``Content-Encoding`` desconocido (estricto) sube
    con el primer byte, como con curl_cffi (:class:`_Cadena`): un 204, un 304 o un HEAD no fallan por su cabecera."""
    cadena = _Cadena(resp.headers, estricto)
    piezas: list = []
    n = 0

    def juntar(trozos):
        nonlocal n
        for p in trozos:
            n += len(p)
            if tope is not None and n > tope:
                raise BodyTooLargeError(tope)
            piezas.append(p)

    for crudo in resp.iter_raw():
        if crudo:
            juntar(cadena.empujar(crudo))
    juntar(cadena.terminar())
    return b"".join(piezas)


def _leer_respuesta_httpx(resp: Any, tope: Optional[int] = None, estricto: bool = False) -> None:
    """Lee el cuerpo de ``resp`` (abierta con ``stream=True``). Sin tope ni modo estricto, ``resp.read()`` como
    siempre. Si falla, cierra la respuesta y marca el error: ya llegaron cabeceras, el reintento no aplica."""
    try:
        if tope is None and not estricto:
            resp.read()
        else:
            resp._content = _cuerpo_httpx(resp, tope, estricto)
    except BaseException as exc:
        close_response(resp)
        try:
            exc._talos_tras_bytes = True
        except Exception:  # noqa: BLE001
            pass
        raise


def _salto_curl(proxy: Optional[str], stream: bool = False, guard: Optional[NetGuard] = None,
                any_scheme: bool = False, max_body: Optional[int] = None, strict: bool = False) -> Callable:
    """Un salto por curl_cffi: ``allow_redirects=False`` y sin cookies del cliente. La ``Session`` pooled es la del
    hilo que LLAMA (una ``Session`` de curl no se comparte entre hilos). Sin guarda ni ``any_scheme``, solo
    http(s) (:func:`_exigir_web`); con la guarda, ``check_url`` ya rechaza el resto con su propio error.

    Con ``guard`` el salto se revisa y se fija (:func:`_plan_guarda`): sin proxy (o con ``socks5``/``socks4``) a la IP
    revisada con ``RESOLVE``; por un proxy que resolvería el nombre, con ``CONNECT_TO`` a esa IP. Sin proxy, tras la
    respuesta se comprueba que la conexión fue a una IP revisada (``primary_ip``); si no, se cierra y sube
    ``BlockedDestinationError`` sin entregar el contenido (fail-closed si curl dejara de usar la entrada)."""
    def one(method, url, headers, body, timeout):
        if guard is None and not any_scheme:
            _exigir_web(url)
        fija = tunel = None
        directo = False
        sess = _curl_session(proxy) if guard is None else _curl_session(proxy, guard=True, exentos=guard.allow_hosts)
        if guard is not None:
            fija, tunel, directo = _plan_guarda(guard, url, proxy)
            _fijar_curl(sess, fija, tunel)
            if fija and fija[0] != _hostname(url):
                url = _con_host(url, fija[0])        # host no ASCII: curl recibe el nombre fijado, sin convertirlo

        def entregar(resp):                          # sin proxy: solo si la conexión fue a una IP revisada
            _exigir_longitud_unica(resp)
            if not (fija and directo) or _ip_es_revisada(getattr(resp, "primary_ip", ""), fija[2]):
                return resp
            close_response(resp)
            raise guard._bloquear(fija[0], "la conexión no fue a la IP revisada")
        kw = dict(headers=headers, timeout=timeout, allow_redirects=False)
        if stream:                                   # opt-in: el cuerpo NO se lee; quien llama lo consume con iter_body
            kw["stream"] = True
            idle = getattr(timeout, "idle", None)
            if idle:                                 # (conexión, idle): en streaming curl_cffi lo vuelve CONNECTTIMEOUT
                kw["timeout"] = (float(timeout), float(idle))   # + low-speed de ceil(suma) s: respaldo grueso; el
                                                     # plazo preciso lo pone iter_body (cola con plazo)
        if body is not None:
            kw["data"] = body
        # Con ``strict_decoding`` y los decodificadores a mano, libcurl NO descomprime (``HTTP_CONTENT_DECODING=0``; el
        # ``Accept-Encoding`` del impersonate no cambia): lo hace Python, que sí avisa de un cuerpo truncado.
        py = _curl_decodifica_en_python(strict)
        acotado = None
        if not stream and (py or max_body is not None):   # el cuerpo va a un buffer con tope, no al de curl_cffi
            holgura = (max_body >> 6) + (64 << 10) if (py and max_body is not None) else 0
            acotado = kw["content_callback"] = _CuerpoAcotado(max_body, holgura)

        def pedir(**extra):
            if py:
                _decodificacion_curl(sess, True)
            try:
                with _cola_acotada_desde_el_inicio(stream):
                    resp = _tiempos_curl(sess.request(method, url, **extra, **kw))
            except Exception as exc:  # noqa: BLE001
                propio = _error_de_cuerpo_curl(exc, acotado, strict)
                if propio is None:
                    raise
                raise propio from (None if isinstance(propio, BodyTooLargeError) else exc)
            finally:
                if py:
                    _decodificacion_curl(sess, False)   # la sesión es del hilo: lo siguiente no hereda el apagado
            if py:
                try:
                    if stream:
                        cadena = _Cadena(resp.headers, strict)
                        if cadena:
                            resp._talos_cadena = cadena
                    else:
                        resp.content = _contenido_curl_python(resp, acotado, strict)
                except BaseException:
                    close_response(resp)
                    raise
            elif acotado is not None:
                resp.content = acotado.valor()
            return entregar(_acotar_cola(resp) if stream else resp)
        if _curl_admite_discard():
            return pedir(discard_cookies=True)
        try:
            return pedir()
        finally:
            try:
                sess.cookies.clear()
            except Exception as _exc:  # noqa: BLE001
                logging.getLogger("talos.http").warning("no se pudieron limpiar las cookies tras la petición (%s)", type(_exc).__name__)
                pass
    return _con_reintento(one)


_COLA_MAX_TROZOS = 128   # ≈2 MiB en vuelo por respuesta en streaming (trozos de curl de ≤16 KiB)


_COLA_SIN_DUENO_S = 10.0  # cola llena y la respuesta aún sin entregar (request() falló a medias): deja de frenar
_COLA_HILO = threading.local()
_COLA_MU = threading.Lock()


class _ColaAcotada(_queue.Queue):
    """La cola de ``stream=True`` de curl_cffi con tope DESDE EL PRIMER TROZO. curl_cffi marca la respuesta lista al
    llegar el primer trozo del cuerpo y su hilo sigue escribiendo mientras ``request()`` vuelve: acotar después
    (:func:`_acotar_cola` sobre una cola normal) dejaba pasar lo que llegaba en ese hueco (422 trozos, ≈6,6 MiB, con
    la máquina cargada). ``quit_now`` (el consumidor cerró) lo pone :func:`_acotar_cola` al entregar la respuesta."""

    def __init__(self, maxsize: int = 0):
        super().__init__(maxsize)
        self.talos_max_trozos = _COLA_MAX_TROZOS
        self.talos_quit = None

    def put_nowait(self, item):
        if isinstance(item, (bytes, bytearray)):
            fin = time.monotonic() + _COLA_SIN_DUENO_S
            with self.not_full:                      # q.get() avisa a not_full en cada lectura
                while self._qsize() >= self.talos_max_trozos:
                    quit_now = self.talos_quit
                    if quit_now is not None and quit_now.is_set():
                        break
                    if quit_now is None and time.monotonic() >= fin:
                        break                        # nadie tomó la respuesta: no bloquear al hilo de curl para siempre
                    self.not_full.wait(0.05)
        return super().put_nowait(item)


class _ModuloColaCurl:
    """Lo que ve ``curl_cffi.requests.session`` como su módulo ``queue``: el de siempre, salvo ``Queue``, que en el
    hilo donde Talos pide un stream (:func:`_cola_acotada_desde_el_inicio`) es :class:`_ColaAcotada`. En otro hilo,
    o para otro código que use curl_cffi en el mismo proceso, nada cambia."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, nombre):
        return getattr(self._real, nombre)

    @property
    def Queue(self):  # noqa: N802 — el nombre del módulo queue
        return _ColaAcotada if getattr(_COLA_HILO, "activa", False) else self._real.Queue


def _instalar_cola_curl() -> bool:
    try:
        from curl_cffi.requests import session as _ses
    except Exception:  # noqa: BLE001
        return False
    with _COLA_MU:
        actual = getattr(_ses, "queue", None)
        if isinstance(actual, _ModuloColaCurl):
            return True
        if actual is not _queue or not hasattr(_ses.Session, "request"):
            return False                             # otra versión de curl_cffi: queda _acotar_cola (después)
        _ses.queue = _ModuloColaCurl(_queue)
        return True


class _cola_acotada_desde_el_inicio:  # noqa: N801 — se usa como gestor de contexto
    def __init__(self, stream: bool):
        self._on = bool(stream) and _instalar_cola_curl()

    def __enter__(self):
        if self._on:
            _COLA_HILO.activa = True
        return self

    def __exit__(self, *exc):
        if self._on:
            _COLA_HILO.activa = False
        return False


def _acotar_cola(resp: Any, max_trozos: int = _COLA_MAX_TROZOS) -> Any:
    """Frena al hilo de curl cuando el consumidor se atrasa. La cola de ``stream=True`` de curl_cffi no tiene tope
    (``queue.Queue()`` + ``put_nowait``): si el consumidor (hash + disco) va más lento que la red, el cuerpo entero se
    acumula en RAM (561 MB en 1 GiB). Se sustituye su ``put_nowait`` por uno que espera mientras haya ``max_trozos``
    en cola: bloquea el callback de escritura de curl, el socket deja de leerse y TCP frena al servidor. Lo observable
    (bytes, orden, errores, cierre) no cambia. Si la API interna de curl_cffi cambia, no hace nada (queda como antes).
    Con :class:`_ColaAcotada` (lo normal) la cola ya venía acotada desde el primer trozo: aquí solo recibe ``quit_now``."""
    try:
        q, quit_now = resp.queue, resp.quit_now
        if q is None or quit_now is None:
            return resp
        if isinstance(q, _ColaAcotada):
            q.talos_max_trozos, q.talos_quit = max_trozos, quit_now
            with q.not_full:
                q.not_full.notify_all()
            return resp
        original = q.put_nowait

        def put_acotado(item):
            if isinstance(item, (bytes, bytearray)):
                with q.not_full:                     # q.get() avisa a not_full en cada lectura
                    while q._qsize() >= max_trozos and not quit_now.is_set():
                        q.not_full.wait(0.05)
            return original(item)

        q.put_nowait = put_acotado
    except Exception:  # noqa: BLE001
        pass
    return resp


# Reintento transparente ante una conexión cerrada por el servidor (keep-alive agotado: hypercorn cierra h2 hacia la
# petición ~1000; nginx `keepalive_requests`). Un navegador reabre la conexión sin que el usuario lo note. Solo
# métodos idempotentes SIN cuerpo (GET/HEAD) y UNA vez; un POST nunca. Poner en False restaura el comportamiento
# anterior (el error sube tal cual).
_REINTENTO_CONEXION = True
_CURL_CONEXION = frozenset({7, 16, 52, 55, 56})   # no conectó / h2 / respuesta vacía / fallo de envío / de recepción


def _fallo_de_conexion(exc: BaseException) -> bool:
    """¿``exc`` es un fallo de CONEXIÓN antes de recibir bytes de respuesta? (libcurl 7/16/52/55/56 o httpx
    ``RemoteProtocolError``/``ConnectError``)."""
    if getattr(exc, "_talos_tras_bytes", False):
        return False
    code = getattr(exc, "code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return int(code) in _CURL_CONEXION
    try:
        import httpx
    except Exception:  # noqa: BLE001
        return False
    return isinstance(exc, (httpx.RemoteProtocolError, httpx.ConnectError))


def _con_reintento(one: Callable) -> Callable:
    """Envuelve un salto: ante un fallo de conexión en un GET/HEAD sin cuerpo repite el salto UNA vez, con una
    conexión nueva (la fallida ya se descartó del pool) y solo con el tiempo que quedaba del ``timeout`` del salto
    (el tope total no se estira)."""
    def hop(method, url, headers, body, timeout):
        t0 = time.monotonic()
        try:
            return one(method, url, headers, body, timeout)
        except Exception as exc:  # noqa: BLE001
            if (not _REINTENTO_CONEXION or body is not None or str(method).upper() not in ("GET", "HEAD")
                    or not _fallo_de_conexion(exc)):
                raise
            try:
                tope = float(timeout)
            except (TypeError, ValueError):
                tope = 0.0
            nuevo = timeout
            if tope > 0:
                resto = tope - (time.monotonic() - t0)
                if resto < 0.05:
                    raise
                nuevo = _plazo(resto, getattr(timeout, "idle", None))
            return one(method, url, headers, body, nuevo)
    return hop


class _TrazaHttpx:
    """Tiempos de un salto httpx. ``extensions["trace"]`` (httpcore) da connect (TCP) y TLS; el resto se mide alrededor:
    ``ttfb_ms`` = hasta que ``send`` devuelve las cabeceras; ``total_ms`` = hasta tener el cuerpo. httpx no separa el
    DNS del connect (``dns_ms`` = ``None``). Sin eventos de connect = conexión reusada (0.0); ``reused`` solo se
    afirma si llegó algún evento de la traza. Un objeto por petición, un solo hilo, sin locks; el callback hace una
    comparación y una marca por evento."""
    __slots__ = ("t0", "t1", "c0", "c1", "s0", "s1", "ev")

    def __init__(self):
        self.t0 = time.perf_counter()
        self.t1 = self.c0 = self.c1 = self.s0 = self.s1 = None
        self.ev = False

    def __call__(self, evento, info):
        self.ev = True
        if evento.startswith("connection."):
            ahora = time.perf_counter()
            if evento == "connection.connect_tcp.started":
                self.c0 = ahora
            elif evento == "connection.connect_tcp.complete":
                self.c1 = ahora
            elif evento == "connection.start_tls.started":
                self.s0 = ahora
            elif evento == "connection.start_tls.complete":
                self.s1 = ahora

    def cabeceras(self) -> None:
        self.t1 = time.perf_counter()

    def aplicar(self, resp: Any, https: bool) -> Any:
        try:
            fin = time.perf_counter()

            def ms(a, b):
                return round((b - a) * 1000.0, 3)
            resp._talos_timing = {
                "dns_ms": None,
                "connect_ms": ms(self.c0, self.c1) if (self.c0 and self.c1) else 0.0,
                "tls_ms": (ms(self.s0, self.s1) if (self.s0 and self.s1) else 0.0) if https else None,
                "ttfb_ms": None if self.t1 is None else ms(self.t0, self.t1),
                "total_ms": ms(self.t0, fin),
                "http_version": getattr(resp, "http_version", None) or None,
                "reused": (self.c0 is None) if self.ev else None}
        except Exception:  # noqa: BLE001
            pass
        return resp


def _salto_httpx(proxy: Optional[str], stream: bool = False, guard: Optional[NetGuard] = None,
                 max_body: Optional[int] = None, strict: bool = False) -> Callable:
    """Un salto por httpx: ``follow_redirects=False``; el jar del cliente es inerte (ver :func:`_httpx_client`).
    Con ``guard`` el salto se revisa y conecta a la IP revisada (:class:`_BackendFijado`), directo o por el túnel del
    proxy de salida (del argumento o del entorno); con ``guard.proxy_dns`` el proxy recibe el nombre (lo de antes)."""
    modo = False if guard is None else ("dns" if guard.proxy_dns else True)
    exentos = () if guard is None else tuple(guard.allow_hosts)

    def one(method, url, headers, body, timeout):
        cli = _httpx_client(proxy) if guard is None else _httpx_client(proxy, guard=modo, exentos=exentos)
        headers = _sin_br_si_no_acota(headers, max_body is not None or strict or stream)   # stream: tope de quien lee
        content = None
        if body is not None:
            content = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        tope = timeout                               # tope total del salto: el número, antes de partirlo por fases
        idle = getattr(timeout, "idle", None)
        if idle:                                     # conexión = timeout; cada lectura = idle
            import httpx
            timeout = httpx.Timeout(float(timeout), read=float(idle))
        if stream:                                   # opt-in: respuesta abierta, sin leer el cuerpo (iter_body)
            tz = _TrazaHttpx()
            req = cli.build_request(method, url, headers=headers, content=content, timeout=timeout,
                                    extensions={"trace": tz})
            resp = cli.send(req, stream=True, follow_redirects=False)
            tz.cabeceras()
            # httpx descomprime cada trozo de red de UNA vez (sin tope por paso, con cualquier brotli): una bomba br
            # de 203 bytes se inflaba a 256 MiB antes de que quien lee mirara su tope. iter_body lee crudo y
            # descomprime con la cadena de Talos, por trozos; estricto o no, como en el resto de esta vía.
            cadena = _Cadena(resp.headers, strict)
            if cadena:
                resp._talos_cadena = cadena
            return tz.aplicar(resp, url.lower().startswith("https"))
        return _request_con_tope(cli, clave, method, url, headers, content, timeout, tope,
                                 max_body=max_body, estricto=strict)

    clave = proxy if guard is None else _clave_httpx(proxy, modo, exentos)    # la del cliente en el pool del hilo

    def guardado(method, url, headers, body, timeout):
        fija = _revisar_salto(guard, url, proxy if modo == "dns" else None)
        _FIJADA.ips = fija[2] if fija else None
        try:
            return one(method, url, headers, body, timeout)
        finally:
            _FIJADA.ips = None
    return _con_reintento(one if guard is None else guardado)


def _request_con_tope(cli, proxy, method, url, headers, content, timeout, tope=None, max_body=None, estricto=False):
    """Petición httpx SIN streaming con un tope TOTAL por salto (``float(timeout)`` s), como ``timeout`` de curl_cffi.

    El ``timeout`` de httpx es por fase y por lectura: un servidor que manda un byte cada 0,9 s con ``timeout=1`` la
    estiraba sin fin. Un vigía (``threading.Timer``) cierra el cliente al vencer el tope, lo que destraba la lectura
    bloqueada (también en las cabeceras); entonces se lanza ``httpx.ReadTimeout`` y el cliente se descarta del pool
    del hilo (el siguiente salto abre otro). El tope vale por SALTO, igual que en curl_cffi (cada redirección es
    otra petición con su propio tope). Si la respuesta llega antes, el vigía se cancela y nada cambia.

    ``tope`` es el número de segundos; ``timeout`` puede venir ya partido por fases (``httpx.Timeout`` con
    ``idle_timeout``). Sin un tope numérico (``None``) la petición va como antes, sin vigía.

    ``max_body``/``estricto`` (los de :func:`make_fetcher`): el cuerpo se lee y descomprime por trozos con tope
    (:func:`_cuerpo_httpx`); sin ellos, ``resp.read()`` como siempre."""
    import httpx
    try:
        tope = float(timeout if tope is None else tope)
    except (TypeError, ValueError):
        tope = 0.0
    tz = _TrazaHttpx()
    https = url.lower().startswith("https")
    if tope <= 0:
        if max_body is None and not estricto:
            resp = cli.request(method, url, headers=headers, content=content, timeout=timeout,
                               follow_redirects=False, extensions={"trace": tz})
            return tz.aplicar(resp, https)  # sin streaming no hay marca de cabeceras: ttfb queda None
        req = cli.build_request(method, url, headers=headers, content=content, timeout=timeout,
                                extensions={"trace": tz})
        resp = cli.send(req, stream=True, follow_redirects=False)
        tz.cabeceras()
        _leer_respuesta_httpx(resp, max_body, estricto)
        return tz.aplicar(resp, https)
    cerrojo = threading.Lock()
    estado = {"vencio": False, "hecho": False}

    def _vence():
        with cerrojo:
            if estado["hecho"]:
                return
            estado["vencio"] = True
        try:
            cli.close()
        except Exception:  # noqa: BLE001
            pass

    vigia = threading.Timer(tope, _vence)
    vigia.daemon = True
    vigia.start()
    try:
        req = cli.build_request(method, url, headers=headers, content=content, timeout=timeout,
                                extensions={"trace": tz})
        resp = cli.send(req, stream=True, follow_redirects=False)
        tz.cabeceras()
        _leer_respuesta_httpx(resp, max_body, estricto)   # si falla: cierra y marca (el reintento no aplica)
        return tz.aplicar(resp, https)
    except Exception:  # noqa: BLE001 — si venció el tope, el error real es el cierre que provocamos
        if estado["vencio"]:
            raise httpx.ReadTimeout("tope total de la petición") from None
        raise
    finally:
        with cerrojo:
            estado["hecho"] = True
        vigia.cancel()
        if estado["vencio"]:                         # el cliente quedó cerrado: fuera del pool del hilo
            cache = _pool.__dict__.get("httpx") or {}
            if cache.get(proxy or "") is cli:
                cache.pop(proxy or "", None)


def iter_body(resp: Any, chunk_size: int = 65536, idle_timeout: Optional[float] = None):
    """Trozos del cuerpo de una respuesta EN STREAMING (``make_requester(stream=True)``), igual para curl_cffi y
    httpx (ya descomprimidos). Cerrar con :func:`close_response`.

    ``idle_timeout`` (opt-in; ``None`` = idéntico a antes): si pasan tantos segundos sin llegar un trozo, lanza
    :class:`IdleTimeout`. En curl_cffi se espera en su cola con plazo (preciso); en httpx es el plazo de lectura que
    ``make_requester(...)(idle_timeout=)`` ya le puso al cliente."""
    it = getattr(resp, "iter_content", None)
    if callable(it):                                 # curl_cffi
        crudos = _curl_con_plazo(resp, it, float(idle_timeout)) if idle_timeout else it()   # ignora chunk_size
        cadena = getattr(resp, "_talos_cadena", None)    # libcurl no descomprimió: el cuerpo llega crudo
        yield from _descomprimir_flujo(cadena, crudos) if isinstance(cadena, _Cadena) else crudos
    else:                                            # httpx
        cadena = getattr(resp, "_talos_cadena", None)    # _salto_httpx: crudo + la cadena de Talos (por trozos)
        trozos = (_descomprimir_flujo(cadena, resp.iter_raw(chunk_size)) if isinstance(cadena, _Cadena)
                  else resp.iter_bytes(chunk_size))
        if idle_timeout:
            import httpx
            try:
                yield from trozos
            except httpx.ReadTimeout as exc:
                raise IdleTimeout("idle_timeout") from exc
        else:
            yield from trozos


def _curl_con_plazo(resp: Any, iter_content: Callable, idle: float):
    """Lee la cola interna de curl_cffi con plazo por trozo. Si esa API interna cambia, cae a ``iter_content`` (que
    conserva el respaldo low-speed de curl: aborta, pero con menos precisión)."""
    import queue as _queue
    try:
        from curl_cffi.requests.models import STREAM_END
        q = resp.queue
        fin = resp._finalize_stream
        assert q is not None
    except Exception:  # noqa: BLE001
        yield from iter_content()
        return
    while True:
        try:
            chunk = q.get(timeout=idle)
        except _queue.Empty:
            raise IdleTimeout("idle_timeout") from None
        if isinstance(chunk, Exception):             # curl_cffi deja ahí su RequestException
            fin()
            raise chunk
        if chunk is STREAM_END:
            break
        yield chunk
    fin()


def close_response(resp: Any) -> None:
    """Cierra (y libera la conexión de) una respuesta, sin lanzar nunca."""
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass


def _guarda_heredada(sess: Any, block_private: bool, allow_hosts: Iterable[str]) -> Tuple[bool, Tuple[str, ...]]:
    """La guarda pedida más la de la sesión (``talos_netguard``: nació de un contexto con
    ``Config.block_private_networks``). Heredar solo puede ENCENDERLA, nunca apagarla."""
    exentos = tuple(allow_hosts or ())
    heredada = getattr(sess, "talos_netguard", None)
    if heredada is None:
        return bool(block_private), exentos
    return True, exentos + tuple(sorted(getattr(heredada, "allow_hosts", ()) or ()))


def _proxy_dns_de(sess: Any, proxy_dns: Optional[bool]) -> Optional[bool]:
    """``proxy_dns`` para la guarda: lo pedido, o encendido si la guarda heredada de la sesión lo trae
    (``Config.block_private_proxy_dns``); ``None`` = lo que diga ``TALOS_NETGUARD_PROXY_DNS``. Solo puede encenderlo."""
    if proxy_dns:
        return True
    return True if getattr(getattr(sess, "talos_netguard", None), "proxy_dns", False) is True else proxy_dns


def _disponible(cliente: str, proxy: Optional[str], guard: Any = False) -> bool:
    try:
        fab = _curl_session if cliente == "curl_cffi" else _httpx_client
        if not guard:
            fab(proxy)
        else:                                        # curl: una sesión de guarda; httpx: el modo (``_clave_httpx``)
            fab(proxy, True if cliente == "curl_cffi" or not isinstance(guard, NetGuard) else
                ("dns" if guard.proxy_dns else True))
        return True
    except Exception:  # noqa: BLE001 — sin ese cliente (falta el extra [fast]) → probar el siguiente
        return False


def _sesion(cookies: Any, session: Optional[TalosSession]) -> TalosSession:
    """La sesión del fetcher: la de quien llama (``session=`` o ``cookies=<TalosSession>``, COMPARTIDA a propósito),
    o una NUEVA y privada con copia de ``cookies`` (dict, ``httpx.Cookies``, ``CookieJar`` o registros)."""
    if session is not None:
        if cookies is not None:
            raise ValueError("pasa cookies= o session=, no los dos")
        if not isinstance(session, TalosSession):
            raise TypeError("session= debe ser una TalosSession (para otras formas usa cookies=)")
        return session
    return TalosSession.coerce(cookies)


def _abrir_cache(http_cache: Any, max_bytes: Optional[int], max_entry: Optional[int]):
    """:class:`~talos.httpcache.HttpCache` de la carpeta pedida, o ``None`` (apagada)."""
    if http_cache is None or http_cache is False or http_cache == "":
        return None
    from . import httpcache
    if isinstance(http_cache, httpcache.HttpCache):          # ya armada (p. ej. con Config.seal_key)
        return http_cache
    carpeta = httpcache.resolver_carpeta(http_cache)
    return httpcache.HttpCache(carpeta, max_bytes=max_bytes or httpcache.MAX_BYTES,
                               max_entry_bytes=max_entry or httpcache.MAX_ENTRY_BYTES)


def _con_cache(base: Callable, sess: TalosSession, cache: Any, ua: str, via: str = "") -> Callable:
    """Envuelve el ``get`` con el GET condicional (:mod:`talos.httpcache`). Ver ahí las reglas de clave y de qué se
    guarda. Un ``304`` sin entrada válida repite el GET SIN validadores (nunca es éxito)."""
    import json
    from urllib.parse import urlsplit
    from . import httpcache as hc
    from .httpflow import _cabeceras_almacen, header, set_cookies
    log = logging.getLogger("talos.http")

    def _get(url, lang="en-US,en;q=0.9", timeout=15.0):
        if urlsplit(url).scheme not in ("http", "https"):
            return base(url, lang, timeout)
        try:
            ck = sess.cookie_header(url, explicit=True)
        except Exception:  # noqa: BLE001 — sin saber quién pide no hay clave: sin caché (nunca «anon» por error)
            return base(url, lang, timeout)
        almacen = _cabeceras_almacen(sess, url)
        ident = hc.huella_identidad(ck, json.dumps(almacen, sort_keys=True) if almacen else None)
        clave = hc.clave_de(url, ident, ua, lang, via)
        pedido = {"accept-language": lang, "user-agent": ua}
        meta = cache.buscar(clave)
        habia = meta is not None
        extra = None
        if meta is not None:
            nombres = list((meta.get("vary") or {}).keys())
            if hc.valores_vary(nombres, pedido, ident) != (meta.get("vary") or {}):
                meta = None                               # otra variante (Vary): no se manda ningún validador
        if meta is not None:
            extra = {}
            if meta.get("etag"):
                extra["If-None-Match"] = meta["etag"]
            if meta.get("last_modified"):
                extra["If-Modified-Since"] = meta["last_modified"]
        resp = base(url, lang, timeout, _extra=extra) if extra else base(url, lang, timeout)
        if extra and getattr(resp, "status_code", None) == 304:
            traza = getattr(resp, "talos", None)
            saltos = list(getattr(traza, "urls", None) or [url])
            cuerpo = cache.cuerpo(clave, meta) if len(saltos) == 1 else None
            if cuerpo is not None:
                return hc.RespRevalidada(url, cuerpo, meta.get("headers") or {}, meta["sha256"], traza)
            cache.borrar(clave)                           # 304 sin entrada válida: no es éxito → GET limpio
            resp = base(url, lang, timeout)
        try:
            if not _guardar(resp, url, clave, ident, pedido) and habia and getattr(resp, "status_code", None) == 200:
                cache.borrar(clave)                       # el sitio ya no deja guardarla: la vieja tampoco se ofrece
        except Exception as exc:  # noqa: BLE001 — la caché nunca rompe la lectura
            log.debug("caché HTTP: no se guardó (%s)", type(exc).__name__)
        return resp

    def _guardar(resp, url, clave, ident, pedido) -> bool:
        if getattr(resp, "status_code", None) != 200:
            return False
        traza = getattr(resp, "talos", None)
        if len(getattr(traza, "urls", None) or [url]) != 1 or set_cookies(resp):
            return False
        etag, lm = header(resp, "etag"), header(resp, "last-modified")
        nombres = hc.nombres_vary(resp)
        if (not etag and not lm) or nombres is None or hc._no_store(resp):
            return False
        cuerpo = getattr(resp, "content", None)
        if not isinstance(cuerpo, (bytes, bytearray)):
            return False
        hdrs = {str(k): str(v) for k, v in resp.headers.items()}
        return cache.guardar(clave, url=url, cuerpo=bytes(cuerpo), headers=hdrs, etag=etag, last_modified=lm,
                             vary=hc.valores_vary(nombres, pedido, ident), sellar=(ident != "anon"))

    return _get


def make_fetcher(user_agent: str = _DEFAULT_UA, *,
                 proxy: Optional[str] = None,
                 cookies: Any = None,
                 session: Optional[TalosSession] = None,
                 follow_autopost: bool = False,
                 autopost_hosts: Iterable[str] = (),
                 max_redirects: int = MAX_REDIRECTS,
                 require_proxy: bool = False,
                 block_private: bool = False,
                 allow_hosts: Iterable[str] = (),
                 proxy_dns: Optional[bool] = None,
                 http_cache: Any = None,
                 http_cache_max_bytes: Optional[int] = None,
                 http_cache_max_entry_bytes: Optional[int] = None,
                 any_scheme: bool = False,
                 max_body_bytes: Optional[int] = MAX_BODY_BYTES,
                 strict_decoding: bool = True) -> Optional[Tuple[str, Callable]]:
    """``(nombre, get)`` del cliente HTTP **proxy-aware** con POOLING de conexiones, o ``None`` si no hay cliente.

    ``get(url, lang, timeout)`` → respuesta NATIVA del último salto con ``.status_code``/``.headers``/``.text``/
    ``.content``/``.url`` y ``.talos`` (:class:`~talos.httpflow.FetchTrace`). Reusa la conexión entre consultas
    (cliente persistente por hilo y proxy). Si se da ``proxy`` se APLICA (fuga de IP). Prefiere ``curl_cffi``
    (fingerprint de Chrome real); respaldo ``httpx``; ``TALOS_HTTP_CLIENT`` lo fuerza.

    Sesión: ``cookies`` acepta ``dict`` plano, ``httpx.Cookies``, ``http.cookiejar.CookieJar``, registros de
    :func:`cookies_from_context` o una :class:`~talos.cookiesession.TalosSession`; ``session=`` pasa la de quien
    llama. Cada fetcher tiene SU sesión (``get.session``), independiente de los demás del mismo hilo: guarda lo que
    el servidor fija o renueva y lo manda solo al host al que aplica, también tras una redirección. Un ``dict`` plano
    no tiene ámbito: va a cada host que se pide explícitamente, no al de una redirección a otro host, y una cookie
    del servidor con el mismo nombre lo reemplaza.

    ``follow_autopost`` (apagado = idéntico a antes): sigue el formulario auto-enviado de una renovación SSO
    (WS-Fed/SAML) solo hacia hosts de la cadena o de ``autopost_hosts``; ver :mod:`talos.httpflow`.

    Egreso (:func:`egress_for`): sin ``proxy=``, el de la sesión si nació de un contexto de
    :class:`~talos.browser.TalosBrowser` o de una cuenta (``session.talos_egress``); ``require_proxy`` (del llamador
    o de la sesión) sin proxy → :class:`EgressError` ANTES de construir ningún cliente.

    ``block_private`` (apagado = idéntico a antes): guarda SSRF de :mod:`talos.netguard` en CADA salto (también las
    redirecciones y autoenvíos): un destino interno → :class:`~talos.netguard.BlockedDestinationError` sin conectar;
    sin proxy, la conexión va a la IP revisada (rebinding cerrado). ``allow_hosts`` quedan exentos (``get.guard``).
    Una sesión que nació de un contexto con la guarda (``session.talos_netguard``) la enciende aunque no se pida.
    ``proxy_dns`` (``None`` = ``TALOS_NETGUARD_PROXY_DNS``; ``True`` gana): con un proxy de salida, que él resuelva el
    nombre (``Config.block_private_proxy_dns``; ver :class:`~talos.netguard.NetGuard`). La sesión heredada lo trae.

    ``http_cache`` (apagado = idéntico a antes; una carpeta): GET condicional con ``ETag``/``Last-Modified``
    (:mod:`talos.httpcache`). Un ``304`` reusa el cuerpo guardado y la respuesta trae ``revalidated=True`` y
    ``body_sha256``. La clave incluye la identidad (cookies de la sesión): una cuenta nunca recibe lo de otra.
    ``http_cache_max_bytes``/``http_cache_max_entry_bytes`` acotan la carpeta y cada entrada. Admite también una
    :class:`~talos.httpcache.HttpCache` ya armada (así llega ``Config.seal_key``; sus topes son los suyos).

    Solo ``http``/``https`` (otro esquema → :class:`SchemeNotAllowedError` sin abrir nada): con curl_cffi un
    ``file:///...`` leía el disco local y ``gopher:``/``dict:`` mandaban bytes a cualquier puerto; httpx ya los
    rechazaba. ``any_scheme=True`` deja a curl como antes.

    ``max_body_bytes`` (por defecto 64 MiB, ``Config.http_max_body_mb``; ``None`` = sin tope): el cuerpo de cada
    salto, YA descomprimido, se corta al LEER al pasar el tope (curl_cffi con un ``content_callback``; httpx
    descomprimiendo por trozos) y sube :class:`BodyTooLargeError`: una bomba gzip de 40 KB no llega a inflarse en
    memoria y nunca se entrega un cuerpo cortado. ``strict_decoding`` (por defecto, ``Config.http_strict_decoding``):
    un ``Content-Encoding`` desconocido o un gzip/deflate truncado dan :class:`ContentDecodingError` (httpx entregaba
    los bytes crudos como texto o el cuerpo a medias). Con curl_cffi también: libcurl no descomprime
    (``HTTP_CONTENT_DECODING=0``, el ``Accept-Encoding`` no cambia) y lo hace Python (gzip, deflate, br, zstd), por
    trozos; sin ``brotli`` (o con uno < 1.2) o ``zstandard`` curl sigue como antes y el truncado no se detecta (el log
    avisa una vez).
    ``max_body_bytes=None, strict_decoding=False`` = lo de antes (libcurl descomprime)."""
    max_body_bytes = _validar_tope_cuerpo(max_body_bytes)
    sess = _sesion(cookies, session)
    proxy = egress_for(proxy, sess, require_proxy=require_proxy)
    block_private, allow_hosts = _guarda_heredada(sess, block_private, allow_hosts)
    guard = NetGuard(allow_hosts, proxy_dns=_proxy_dns_de(sess, proxy_dns)) if block_private else None
    ua_override = user_agent if (user_agent and user_agent != _DEFAULT_UA) else None
    flujo = dict(max_redirects=max_redirects, follow_autopost=bool(follow_autopost),
                 autopost_hosts=tuple(autopost_hosts or ()))
    cache = _abrir_cache(http_cache, http_cache_max_bytes, http_cache_max_entry_bytes)
    cuerpo = dict(max_body=max_body_bytes, strict=bool(strict_decoding))
    for cliente in _clientes():
        if not (_disponible(cliente, proxy) if guard is None else _disponible(cliente, proxy, guard)):
            continue
        if cliente == "curl_cffi":
            one = _salto_curl(proxy, guard=guard, any_scheme=any_scheme, **cuerpo)

            def _get(url, lang="en-US,en;q=0.9", timeout=15.0, _extra=None):
                hdrs = {"Accept-Language": lang}
                # impersonate='chrome' pone su PROPIA UA de Chrome (coherente con el JA3). Una UA EXPLÍCITA distinta
                # de la default (p.ej. la de un bot para que robots.txt case con la UA presentada) se honra encima.
                if ua_override:
                    hdrs["User-Agent"] = ua_override
                if _extra:
                    hdrs.update(_extra)
                return send(one, sess, "GET", url, headers=hdrs, timeout=timeout, **flujo)
        else:
            one = _salto_httpx(proxy, guard=guard, **cuerpo)

            def _get(url, lang="en-US,en;q=0.9", timeout=15.0, _extra=None):
                hdrs = {"User-Agent": user_agent, "Accept-Language": lang,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
                if _extra:
                    hdrs.update(_extra)
                return send(one, sess, "GET", url, headers=hdrs, timeout=timeout, **flujo)
        if cache is not None:
            from .httpcache import via_de
            _get = _con_cache(_get, sess, cache, ua_override or user_agent, via_de(cliente, proxy))
        _get.session = sess
        _get.guard = guard
        return (cliente, _get)
    return None


def make_requester(user_agent: str = _DEFAULT_UA, *,
                   proxy: Optional[str] = None,
                   cookies: Any = None,
                   session: Optional[TalosSession] = None,
                   follow_autopost: bool = False,
                   autopost_hosts: Iterable[str] = (),
                   max_redirects: int = MAX_REDIRECTS,
                   stream: bool = False,
                   require_proxy: bool = False,
                   block_private: bool = False,
                   allow_hosts: Iterable[str] = (),
                   proxy_dns: Optional[bool] = None,
                   any_scheme: bool = False,
                   max_body_bytes: Optional[int] = MAX_BODY_BYTES,
                   strict_decoding: bool = True) -> Optional[Tuple[str, Callable]]:
    """``(nombre, request)`` del cliente HTTP **proxy-aware** para métodos arbitrarios (GET/POST), o ``None``.

    Hermano de :func:`make_fetcher` para el TRANSPORTE DIRECTO aprendido (:mod:`talos.transport`), que puede
    reejecutar un ``POST`` de API además de un ``GET``. Pasa por el MISMO egreso proxy-aware + impersonation de
    Chrome (punto único de egreso): NO se construye un cliente propio en otro lado, o se reabre la fuga de la IP directa. Misma
    sesión y mismas redirecciones que :func:`make_fetcher` (``request.session``).

    ``request(method, url, *, lang, timeout, headers=None, body=None, content_type=None)`` → respuesta con
    ``.status_code``/``.headers``/``.text``/``.content`` (y ``.talos``). ``body`` va como cuerpo crudo (ya
    urlencodeado o JSON, según ``content_type``). ``Authorization`` no viaja a otro origen en una redirección.

    ``stream`` (apagado = idéntico a antes): la respuesta final llega ABIERTA y sin leer el cuerpo; se consume con
    :func:`iter_body` y se cierra con :func:`close_response` (las intermedias las cierra el propio bucle). Es la base
    de :mod:`talos.download`, que corta al pasar el tope sin tener el archivo entero en memoria.

    Egreso como :func:`make_fetcher` (``proxy=`` explícito, si no el de la sesión; ``require_proxy`` fail-closed).
    ``block_private``/``allow_hosts`` y ``any_scheme`` (solo http/https salvo que se pida) como en :func:`make_fetcher`.

    ``max_body_bytes`` (por defecto 64 MiB, ``Config.http_max_body_mb``; ``None`` = sin tope) y ``strict_decoding``
    (``Config.http_strict_decoding``) como en :func:`make_fetcher`: el cuerpo YA descomprimido pasa el tope →
    :class:`BodyTooLargeError`, nunca un cuerpo cortado; un gzip corrupto o un ``Content-Encoding`` desconocido →
    :class:`ContentDecodingError`. Con ``stream=True`` el tope NO aplica (la respuesta llega abierta y lo pone quien la
    consume, p. ej. :mod:`talos.download`), pero con curl_cffi y ``strict_decoding`` :func:`iter_body` entrega el cuerpo
    ya descomprimido por Python y avisa del truncado al final. Con httpx, :func:`iter_body` descomprime siempre con la
    cadena de Talos, por trozos (httpx inflaba cada trozo de red de una vez), y con ``strict_decoding`` también avisa
    del truncado."""
    max_body_bytes = _validar_tope_cuerpo(max_body_bytes)
    sess = _sesion(cookies, session)
    proxy = egress_for(proxy, sess, require_proxy=require_proxy)
    block_private, allow_hosts = _guarda_heredada(sess, block_private, allow_hosts)
    guard = NetGuard(allow_hosts, proxy_dns=_proxy_dns_de(sess, proxy_dns)) if block_private else None
    ua_override = user_agent if (user_agent and user_agent != _DEFAULT_UA) else None
    flujo = dict(max_redirects=max_redirects, follow_autopost=bool(follow_autopost),
                 autopost_hosts=tuple(autopost_hosts or ()))
    if stream:
        flujo["release"] = close_response
        cuerpo = dict(strict=True) if strict_decoding else {}   # sin tope (lo pone quien consume), pero curl no entrega crudo
    else:
        cuerpo = dict(max_body=max_body_bytes, strict=bool(strict_decoding))
    for cliente in _clientes():
        if not (_disponible(cliente, proxy) if guard is None else _disponible(cliente, proxy, guard)):
            continue
        if cliente == "curl_cffi":
            one = _salto_curl(proxy, stream, guard=guard, any_scheme=any_scheme, **cuerpo)

            def _req(method, url, *, lang="en-US,en;q=0.9", timeout=15.0, headers=None, body=None,
                     content_type=None, idle_timeout=None):
                hdrs = {"Accept-Language": lang}
                if ua_override:                              # honrar UA explícita sobre la del impersonate
                    hdrs["User-Agent"] = ua_override
                if content_type:
                    hdrs["Content-Type"] = content_type
                if headers:
                    hdrs.update(headers)
                return send(one, sess, method, url, headers=hdrs, body=body, timeout=_plazo(timeout, idle_timeout), **flujo)
        else:
            one = _salto_httpx(proxy, stream, guard=guard, **cuerpo)

            def _req(method, url, *, lang="en-US,en;q=0.9", timeout=15.0, headers=None, body=None,
                     content_type=None, idle_timeout=None):
                hdrs = {"User-Agent": user_agent, "Accept-Language": lang}
                if content_type:
                    hdrs["Content-Type"] = content_type
                if headers:
                    hdrs.update(headers)
                return send(one, sess, method, url, headers=hdrs, body=body, timeout=_plazo(timeout, idle_timeout), **flujo)
        _req.session = sess
        _req.guard = guard
        return (cliente, _req)
    return None


def resolve_egress(proxy: Optional[str], *, require_proxy: bool = False) -> Optional[str]:
    """Resuelve el proxy a usar en el egreso, aplicando la polaridad fail-closed.

    - ``require_proxy=True`` y sin ``proxy`` → :class:`EgressError` (el operador exige que TODO salga por la IP
      institucional/pool; sin ella NO se sale por la IP directa). ``require_proxy=False`` → ``proxy`` tal cual
      (posiblemente ``None`` = egreso directo, comportamiento por defecto retrocompatible)."""
    if require_proxy and not proxy:
        raise EgressError("egreso requerido (require_proxy) pero sin proxy disponible → fail-closed (no IP directa)")
    return proxy


def egress_for(proxy: Optional[str] = None, carrier: Any = None, *, require_proxy: bool = False) -> Optional[str]:
    """Proxy efectivo de una petición que nace de ``carrier`` (un contexto abierto por
    :class:`~talos.browser.TalosBrowser`, una :class:`~talos.cookiesession.TalosSession` que nació de uno o de una
    cuenta, o ``None``). Un ``proxy`` explícito MANDA; si no, el del portador (``carrier.talos_egress``). Si el
    llamador O el portador exigen proxy y no hay ninguno → :class:`EgressError` (fail-closed: no IP directa).
    Sin marca y sin ``require_proxy`` devuelve ``proxy`` tal cual (comportamiento de siempre)."""
    eg = egress_tag(getattr(carrier, "talos_egress", None)) if carrier is not None else None
    p_eg, req_eg = eg if eg is not None else (None, False)
    return resolve_egress(proxy or p_eg, require_proxy=bool(require_proxy or req_eg))


def http_capture(data: bytes, evidence_dir: "str | Path", label: str, *, url: str = "", suffix: str = ".html",
                 exchange: Any = None, warc_secrets: bool = False) -> Evidence:
    """Evidencia para un estado SIN navegador (fast-path/GET/PDF): sha256 de los BYTES exactos + volcado a disco.

    Gemelo headless de :func:`talos.evidence.capture` (que exige un ``Page`` para screenshot/content). Un veredicto
    de cambio (change-tracking) apoyado en un estado headless DEBE anclar en este hash — un ``same``/``changed`` sin
    hash es inadmisible (RN-07). ``screenshot_path=None`` (no hay navegador que fotografiar).

    ``exchange`` (opt-in; ``None`` = idéntico a antes): una :class:`talos.warc.HttpExchange` o la respuesta nativa
    del cliente; además se escribe ``<base>.warc.gz`` con la petición y la respuesta (:func:`attach_warc`).
    ``warc_secrets`` conserva en él los valores de Cookie/Set-Cookie/Authorization (censurados por defecto). Sin el
    extra ``[warc]`` → :class:`talos.warc.WarcUnavailableError` ANTES de escribir nada."""
    if exchange is not None:
        from .warc import require as _require_warc
        _require_warc()
    d = Path(evidence_dir)
    d.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc)
    stamp = ts.strftime("%Y%m%dT%H%M%SZ")
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)
    # Como en ``evidence.capture``: el sello es de SEGUNDOS y dos capturas con la misma etiqueta en el mismo segundo
    # se pisaban (el sha256 de la primera dejaba de ser el de su archivo). Creación exclusiva; si existe, ``_1``, ``_2``…
    n = 0
    while True:
        path = (d / (f"{safe}_{stamp}" + (f"_{n}" if n else ""))).with_suffix(suffix)
        try:
            with open(path, "xb") as fh:
                fh.write(data)
            break
        except FileExistsError:
            n += 1
    sha = hashlib.sha256(data).hexdigest()
    ev = Evidence(screenshot_path=None, html_path=path, sha256=sha, url=url or None,
                  captured_at=ts.isoformat())
    if exchange is not None:
        attach_warc(ev, exchange, data, include_secrets=warc_secrets)
    return ev


def attach_warc(evidence: Evidence, exchange: Any, body: bytes, *, include_secrets: bool = False,
                secrets: Iterable[str] = ()) -> Evidence:
    """Escribe junto a la evidencia (``<base>.warc.gz``) el WARC/1.1 de ``exchange`` con ``body`` como cuerpo de la
    respuesta, y anota ``evidence.warc_path``/``warc_sha256`` (que :func:`talos.provenance.seal_evidence` sella en
    la cadena). ``exchange``: :class:`talos.warc.HttpExchange` o una respuesta nativa de curl_cffi/httpx. Lanza si
    no se pudo (sin ``[warc]``, intercambio irreconocible, disco); la evidencia ya escrita no se toca.

    ``secrets`` (valores de ``Config.secret_params``, ver :func:`talos.secretos.de_config`): se tapan en la URL, los
    saltos, las cabeceras y el cuerpo de la PETICIÓN. El cuerpo de la respuesta es el dato sellado: no se toca."""
    from .warc import HttpExchange, exchange_from_response, write_exchange
    exch = exchange if isinstance(exchange, HttpExchange) else exchange_from_response(exchange)
    if exch is None:
        raise ValueError("intercambio HTTP irreconocible: no se puede escribir el WARC")
    secrets = list(secrets or ())
    if secrets:
        import dataclasses

        from .secretos import tapar
        exch = dataclasses.replace(exch, url=tapar(exch.url, secrets), hops=tapar(list(exch.hops), secrets),
                                   request_headers=tapar(list(exch.request_headers), secrets),
                                   request_body=tapar(bytes(exch.request_body or b""), secrets),
                                   response_headers=tapar(list(exch.response_headers), secrets))
    base = Path(evidence.html_path) if evidence.html_path else None
    if base is None:
        raise ValueError("la evidencia no tiene archivo junto al cual escribir el WARC")
    cap = None
    if evidence.captured_at:
        try:
            cap = datetime.fromisoformat(evidence.captured_at)
        except ValueError:
            cap = None
    info = write_exchange(base.with_suffix(".warc.gz"), exch, body, include_secrets=include_secrets,
                          captured_at=cap)
    evidence.warc_path, evidence.warc_sha256 = info.path, info.sha256
    return evidence
