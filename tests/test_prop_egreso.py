"""Propiedades (hypothesis) del egreso HTTP y la red (hypothesis): guarda SSRF, cuerpos comprimidos, redirecciones,
autoenvío y ``Retry-After``. No son casos a mano: cada prueba enuncia una garantía y deja que hypothesis busque la
entrada que la rompe. Lo que se halló queda como ``@example`` (falla sin su arreglo).

Todo es local: servidores en 127.0.0.1 y 127.0.0.2 con el MISMO puerto libre (lo que llegue a 127.0.0.2 es el
«servicio interno» que un agente engañado querría leer). En las pruebas de punta a punta, la guarda trata solo a
127.0.0.1 como pública y todo nombre «resuelve» a 127.0.0.1: si un cliente resolviera un nombre por su cuenta, fallaría
con un error de DNS, y eso es justo lo que la guarda promete que no pasa (la conexión va a la IP revisada)."""
import contextlib
import gzip
import http.server
import ipaddress
import socket
import threading
import zlib
from email.utils import format_datetime
from datetime import datetime, timezone

import pytest

pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, assume, example, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from talos import netguard as ng  # noqa: E402
from talos.netguard import BlockedDestinationError, NetGuard, blocked_reason, parse_ip  # noqa: E402

# Las de punta a punta abren conexiones reales: menos ejemplos con el perfil de la suite, muchos con «hondo».
_N_E2E = 25 if settings.default.max_examples <= 100 else 400
_E2E = settings(max_examples=_N_E2E, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])


# ---- generadores ------------------------------------------------------------------------------------------------
_ANCHO = str.maketrans("0123456789abcdefxABCDEFX", "０１２３４５６７８９ａｂｃｄｅｆｘＡＢＣＤＥＦＸ")
_REDES_V4 = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.0.0.0/24",
    "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4", "1.0.0.0/8", "8.8.8.0/24", "93.184.0.0/16")]


def _en_red(red):
    return st.integers(int(red.network_address), int(red.broadcast_address))


_V4_INT = st.one_of(st.integers(0, 2 ** 32 - 1), st.sampled_from(_REDES_V4).flatmap(_en_red))


@st.composite
def _ipv4_escrita(draw, valor=None):
    """``(ip, texto)``: una IPv4 escrita como la acepta el parser de URL de WHATWG (el de Chromium; curl y
    ``getaddrinfo`` leen igual estas formas): 1 a 4 partes en decimal, octal (``0`` delante) o hex (``0x``), la última
    llenando los bytes que faltan, punto final, dígitos de ancho completo y puntos ideográficos."""
    v = draw(_V4_INT) if valor is None else valor
    n = draw(st.integers(1, 4))
    b = v.to_bytes(4, "big")
    partes = list(b[:n - 1]) + [int.from_bytes(b[n - 1:], "big")]
    textos = []
    for x in partes:
        base = draw(st.sampled_from(("dec", "oct", "hex")))
        if base == "dec":
            t = str(x)
        elif base == "oct":
            t = "0" * draw(st.integers(1, 3)) + (format(x, "o") if x else "")
        else:
            dig = format(x, "x")
            dig = dig.upper() if draw(st.booleans()) else dig
            t = draw(st.sampled_from(("0x", "0X"))) + "0" * draw(st.integers(0, 2)) + (
                dig if (x or draw(st.booleans())) else "")
        textos.append(t)
    s = textos[0]
    for t in textos[1:]:
        s += draw(st.sampled_from((".", ".", ".", "。", "．", "｡"))) + t
    if draw(st.integers(0, 3)) == 0:
        s += "."
    if draw(st.integers(0, 4)) == 0:
        s = s.translate(_ANCHO)
    return ipaddress.IPv4Address(v), s


def _v6_de_v4(prefijo: int, v4: int) -> ipaddress.IPv6Address:
    return ipaddress.IPv6Address(prefijo | v4)


_V6 = st.one_of(
    st.integers(0, 2 ** 128 - 1).map(ipaddress.IPv6Address),
    _V4_INT.map(lambda v: _v6_de_v4(0xFFFF << 32, v)),                         # IPv4 mapeada
    _V4_INT.map(lambda v: _v6_de_v4(0, v)),                                    # IPv4 compatible
    _V4_INT.map(lambda v: _v6_de_v4(0x64FF9B << 96, v)),                       # NAT64
    st.tuples(_V4_INT, st.integers(0, 2 ** 80 - 1)).map(                       # 6to4
        lambda t: ipaddress.IPv6Address((0x2002 << 112) | (t[0] << 80) | t[1])),
    st.integers(0, 2 ** 96 - 1).map(lambda v: ipaddress.IPv6Address((0x20010000 << 96) | v)),   # Teredo
    st.integers(0, 2 ** 118 - 1).map(lambda v: ipaddress.IPv6Address((0xFE80 << 112) | v)),     # link-local
    st.integers(0, 2 ** 121 - 1).map(lambda v: ipaddress.IPv6Address((0xFC << 120) | v)),       # ULA
    st.integers(0, 2 ** 125 - 1).map(lambda v: ipaddress.IPv6Address((0x2 << 125) | v)),        # global 2000::/3
    st.sampled_from([ipaddress.IPv6Address(x) for x in ("::", "::1", "ff02::1", "fec0::1", "2001:db8::1")]))


@st.composite
def _ipv6_escrita(draw):
    """``(ip, texto)``: una IPv6 comprimida o expandida, mayúsculas, los últimos 32 bits como IPv4 con puntos, entre
    corchetes o no, con zona (``%eth0``)."""
    ip = draw(_V6)
    forma = draw(st.sampled_from(("comp", "expl", "punto")))
    if forma == "comp":
        s = ip.compressed
    elif forma == "expl":
        s = ip.exploded
    else:
        # Los seis grupos altos a mano: ``exploded`` ya escribe con puntos la IPv4 mapeada en 3.13+ y en 3.10.22
        # (en 3.12.7 no), y cortarlo por «:» perdía un grupo.
        alto = ":".join(f"{(int(ip) >> (112 - 16 * i)) & 0xFFFF:04x}" for i in range(6))
        s = f"{alto}:{ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)}"
    if draw(st.booleans()):
        s = s.upper()
    if draw(st.integers(0, 3)) == 0:
        s += "%" + draw(st.sampled_from(("eth0", "1", "lo", "25x")))
    if draw(st.booleans()):
        s = f"[{s}]"
    return ip, s


def _numerica_del_sistema(texto: str):
    """La IP que ``getaddrinfo`` lee en ``texto`` como literal (sin DNS), o ``None``."""
    try:
        infos = socket.getaddrinfo(texto, 80, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except (OSError, UnicodeError, ValueError):
        return None
    return {ipaddress.ip_address(str(i[4][0]).split("%", 1)[0]) for i in infos}


# ---- 1. netguard: formas de escribir una IP ---------------------------------------------------------------------
@given(_ipv4_escrita())
@example((ipaddress.IPv4Address("127.0.0.1"), "0x7f.1"))
@example((ipaddress.IPv4Address("8.0.0.1"), "010.0.0.1"))
def test_ipv4_en_cualquier_forma_se_lee_como_el_navegador_y_el_sistema(par):
    """Garantía (docstring de ``talos.netguard``): «se leen las formas raras de IPv4» como el parser de URL de WHATWG,
    y lo que no es global se bloquea. Oráculos: ``ipaddress`` (la IP que se escribió) y ``getaddrinfo`` del sistema,
    que es quien conecta con httpx: si el sistema lee la forma como literal, debe leer la MISMA IP que la guarda."""
    ip, texto = par
    assert parse_ip(texto) == ip
    del_sistema = _numerica_del_sistema(texto)
    assert del_sistema is None or del_sistema == {ip}, (texto, del_sistema)
    motivo = blocked_reason(ip)
    if not ip.is_global:
        assert motivo, ip                                  # lo que ipaddress no da por global, la guarda lo bloquea
    if motivo:
        with pytest.raises(BlockedDestinationError):
            NetGuard().check_host(texto, 80)
    else:
        assert NetGuard().check_host(texto, 80) == [str(ip)]


@given(_ipv6_escrita())
@example((ipaddress.IPv6Address("::ffff:127.0.0.1"), "[::FFFF:7F00:1]"))
@example((ipaddress.IPv6Address("64:ff9b::a00:1"), "64:ff9b::10.0.0.1%eth0"))
@example((ipaddress.IPv6Address("::ffff:0.0.0.0"), "0000:0000:0000:0000:0000:ffff:0.0.0.0"))
def test_ipv6_en_cualquier_forma_y_la_ipv4_que_lleva_dentro(par):
    """Garantía (docstring de ``talos.netguard``): IPv6 interna bloqueada, también la IPv4 mapeada o compatible, 6to4,
    Teredo y NAT64 hacia una IPv4 bloqueada; corchetes, mayúsculas y zona no cambian la clase de la dirección."""
    ip, texto = par
    assert parse_ip(texto) == ip
    motivo = blocked_reason(ip)
    if not ip.is_global:
        assert motivo, ip
    v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if (int(ip) >> 32) in (0, 0xFFFF) or (int(ip) >> 32) == (0x64FF9B << 64):
        if blocked_reason(v4):
            assert motivo, (ip, v4)                        # la IPv4 que lleva dentro es interna
    if motivo:
        with pytest.raises(BlockedDestinationError):
            NetGuard().check_host(texto, 80)
    else:
        assert NetGuard().check_host(texto, 80) == [str(ip)]


@given(par=st.one_of(_ipv4_escrita(valor=0x7F000001), st.sampled_from([(None, "[::1]"), (None, "::1"),
                                                                       (None, "[0:0::1]")])),
       puerto=st.integers(1, 65535), otro=st.integers(1, 65535), ceros=st.integers(0, 2))
def test_exento_por_puerto_exime_solo_ese_puerto_escriba_como_se_escriba_la_ip(par, puerto, otro, ceros):
    """Garantía (docstring de ``NetGuard``): una entrada ``host:puerto`` de ``allow_hosts`` exime SOLO ese puerto; los
    demás servicios de esa IP siguen pasando por la guarda, se escriba como se escriba la IP o el puerto."""
    _ip, texto = par
    v6 = ":" in texto
    g = NetGuard(allow_hosts=["[::1]:%d" % puerto if v6 else "127.0.0.1:%d" % puerto])
    assert g.check_host(texto, puerto) is None
    hurl = texto if (not v6 or texto.startswith("[")) else f"[{texto}]"
    assert g.check_url(f"http://{hurl}:{'0' * ceros}{puerto}/x") is None
    if otro != puerto:
        with pytest.raises(BlockedDestinationError):
            g.check_host(texto, otro)
        with pytest.raises(BlockedDestinationError):
            g.check_url(f"http://{hurl}:{otro}/x")


# ---- 2. netguard: el host como lo lee el cliente (%-codificación) ------------------------------------------------
@st.composite
def _pct(draw, texto: str):
    """``texto`` con algunos caracteres ASCII escritos como ``%XX`` (como curl y WHATWG los decodifican)."""
    out = []
    for c in texto:
        if c.isascii() and draw(st.integers(0, 2)) == 0:
            hx = f"{ord(c):02x}"
            out.append("%" + (hx.upper() if draw(st.booleans()) else hx))
        else:
            out.append(c)
    return "".join(out)


_HOSTS_BASE = st.one_of(
    _ipv4_escrita(valor=0x7F000002).map(lambda p: p[1]),
    st.sampled_from(("127.0.0.2", "10.0.0.1", "169.254.169.254", "localhost", "a.localhost", "fijada.invalid",
                     "ejemplo.com")))


@given(_HOSTS_BASE.flatmap(_pct).filter(lambda h: "%" in h))
@example("%31%32%37.0.0.2")
@example("fij%61da.invalid")
@example("localhos%74")
def test_host_con_porcentaje_nunca_pasa(host):
    """Garantía: la guarda entiende el host como el cliente que lo abre. curl (``urldecode_host``) y el navegador
    (WHATWG) DECODIFICAN el ``%XX`` del host y ``urlsplit`` no: ``http://%31%32%37.0.0.2/`` era para la guarda un
    nombre (que su DNS podía «resolver» a una IP pública) y para curl la IP 127.0.0.2, sin la entrada ``RESOLVE``
    (con un proxy SOCKS5 se leía el servicio interno). Aunque el DNS «resuelva» ese nombre, se bloquea."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ng, "resolve_host", lambda h, p=None: ["93.184.216.34"])
        with pytest.raises(BlockedDestinationError):
            NetGuard().check_url(f"http://{host}:8080/x")
        with pytest.raises(BlockedDestinationError):
            NetGuard().check_url(f"https://u:p@{host}/x")


# ---- 3. netguard de punta a punta: servidores locales y clientes reales -----------------------------------------
_SECRETO = b"SECRETO-INTERNO-42"


@contextlib.contextmanager
def _par_de_servidores(manejar_pub, manejar_int):
    """127.0.0.1:X («pública») y 127.0.0.2:X («interna») con el MISMO puerto: así cualquier conexión a 127.0.0.2,
    escriba como se escriba el host, cae en el interno y se cuenta."""
    def clase(manejar):
        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                manejar(self)
        return H
    ultimo = None
    for _ in range(20):
        pub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), clase(manejar_pub))
        try:
            interno = http.server.ThreadingHTTPServer(("127.0.0.2", pub.server_address[1]), clase(manejar_int))
            break
        except OSError as exc:
            ultimo = exc
            pub.server_close()
    else:
        pytest.skip(f"no hay un puerto libre en 127.0.0.1 y 127.0.0.2 a la vez ({ultimo})")
    hilos = [threading.Thread(target=s.serve_forever, daemon=True) for s in (pub, interno)]
    for h in hilos:
        h.start()
    try:
        yield pub.server_address[1]
    finally:
        for s in (pub, interno):
            s.shutdown()
            s.server_close()


def _responder(h, cuerpo: bytes, status=200, extra=()):
    h.send_response(status)
    h.send_header("Content-Type", "text/html; charset=utf-8")
    h.send_header("Content-Length", str(len(cuerpo)))
    for k, v in extra:
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(cuerpo)


@pytest.fixture(scope="module")
def _mundo():
    from test_netguard_socks import _socks5
    estado = {"loc": "/", "internos": [], "publicos": []}

    def pub(h):
        estado["publicos"].append((h.path, h.headers.get("Cookie"), h.headers.get("Authorization")))
        if h.path.startswith("/set"):
            _responder(h, b"", 302, [("Set-Cookie", "sa=SECRETO-A; Path=/"), ("Location", estado["loc"])])
        else:
            _responder(h, b"<p>publico</p>")

    def interno(h):
        estado["internos"].append((h.path, h.headers.get("Cookie"), h.headers.get("Authorization")))
        _responder(h, b"<p>" + _SECRETO + b"</p>")

    with _par_de_servidores(pub, interno) as puerto, _socks5() as (socks, _pedidos):
        estado["puerto"], estado["socks"] = puerto, socks
        yield estado
    from talos.http import close_pool
    close_pool()


@contextlib.contextmanager
def _guarda_de_prueba():
    """127.0.0.1 es «pública»; todo nombre «resuelve» a 127.0.0.1."""
    real = ng.blocked_reason
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))
        mp.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])
        yield mp


_RESOLVIO_SOLO = ("could not resolve", "getaddrinfo", "name or service not known", "nodename nor servname",
                  "no address associated", "temporary failure in name resolution")


@st.composite
def _url_hostil(draw):
    """``(tipo, host, url)``: el host apunta al interno (127.0.0.2), a la pública (127.0.0.1) o es un nombre, escrito
    de cualquier forma (formas de IPv4, ancho completo, punto final, mayúsculas, ``%XX``), con o sin userinfo."""
    tipo = draw(st.sampled_from(("interna", "publica", "nombre")))
    if tipo == "interna":
        host = draw(st.one_of(_ipv4_escrita(valor=0x7F000002).map(lambda p: p[1]),
                              st.sampled_from(("[::ffff:127.0.0.2]", "[::ffff:7f00:2]", "[::127.0.0.2]"))))
    elif tipo == "publica":
        host = draw(_ipv4_escrita(valor=0x7F000001)).__getitem__(1)
    else:
        host = draw(st.sampled_from(("fijada.invalid", "FIJADA.Invalid", "a-b.fijada.invalid", "fijada.invalid.",
                                     "ｆｉｊａｄａ.invalid", "fijada。invalid", "faß.invalid", "fijadá.invalid.",
                                     "ｆｉｊａｄａ.invalid。", "Ⅻ.fijada.invalid")))
    if not host.startswith("["):
        host = draw(_pct(host)) if draw(st.booleans()) else host
    usuario = draw(st.sampled_from(("", "", "u@", "u:p@", "127.0.0.1@", "x%40y@")))
    return tipo, host, usuario


def _pedir_con_guarda(cliente: str, proxy, url: str):
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TALOS_HTTP_CLIENT", "curl_cffi" if cliente == "aio" else cliente)
        if cliente == "aio":                                    # talos.aio: curl_cffi async, la IP fijada por tarea
            import asyncio

            from talos.aio import aclose_http, make_async_fetcher

            async def principal():
                try:
                    _n, get = make_async_fetcher(proxy=proxy, block_private=True)
                    return await get(url, timeout=5)
                finally:
                    await aclose_http()
            return asyncio.run(principal())
        from talos.http import make_fetcher
        _n, get = make_fetcher(proxy=proxy, block_private=True)
        return get(url, timeout=5)


@pytest.mark.parametrize("cliente,por_socks", [("curl_cffi", False), ("curl_cffi", True), ("httpx", False),
                                               ("aio", False), ("aio", True)])
@_E2E
@given(caso=_url_hostil(), ruta=st.sampled_from(("/x", "/", "/a?b=1", "/%2e%2e/x")))
@example(caso=("interna", "%31%32%37.0.0.2", ""), ruta="/x")
@example(caso=("publica", "127.0.0.1.", ""), ruta="/x")
@example(caso=("nombre", "fij%61da.invalid", ""), ruta="/x")
@example(caso=("nombre", "faß.invalid", ""), ruta="/x")
@example(caso=("publica", "２１３０７０６４３３.", ""), ruta="/x")
def test_ssrf_el_interno_nunca_recibe_nada_y_el_cliente_no_resuelve_solo(_mundo, cliente, por_socks, caso, ruta):
    """Garantías (docstring de ``talos.netguard``): con la guarda, un destino interno «falla, nunca con contenido»,
    y «la conexión va a la IP que se revisó» (sin proxy, con SOCKS5 que resuelve aquí). Se mide en el servidor: el
    interno (127.0.0.2) no recibe NINGUNA petición, escriba como se escriba el host; y el cliente nunca resuelve el
    nombre por su cuenta (en este mundo, eso es un error de DNS; en el real, un rebinding o un DNS que miente)."""
    pytest.importorskip("curl_cffi" if cliente == "aio" else cliente)
    tipo, host, usuario = caso
    proxy = _mundo["socks"] if por_socks else None
    url = f"http://{usuario}{host}:{_mundo['puerto']}{ruta}"
    antes = len(_mundo["internos"])
    with _guarda_de_prueba():
        try:
            r = _pedir_con_guarda(cliente, proxy, url)
        except BlockedDestinationError:
            r = None
        except Exception as exc:  # noqa: BLE001 — el cliente rechazó la URL o la conexión: vale, salvo un DNS propio
            texto = str(exc).lower()
            assert not any(m in texto for m in _RESOLVIO_SOLO), (url, exc)
            r = None
    assert len(_mundo["internos"]) == antes, (url, _mundo["internos"][antes:])
    if r is not None:
        assert _SECRETO not in r.content and r.status_code == 200 and b"publico" in r.content, url
        assert tipo != "interna", url


# ---- 4. cuerpos comprimidos por trozos (ruta httpx: _cuerpo_httpx) -----------------------------------------------
class _Resp:
    """Lo que ``_cuerpo_httpx`` usa de una respuesta httpx abierta: cabeceras y ``iter_raw``."""

    def __init__(self, codificacion: str, trozos):
        import httpx
        self.headers = httpx.Headers({"content-encoding": codificacion} if codificacion else {})
        self._trozos = trozos

    def iter_raw(self):
        yield from self._trozos


def _comprimir(dato: bytes, cod: str) -> bytes:
    if cod in ("gzip", "x-gzip"):
        return gzip.compress(dato, mtime=0)
    if cod == "deflate":                                       # zlib (RFC 1950), lo que manda la norma
        return zlib.compress(dato)
    if cod == "deflate-crudo":                                 # deflate sin cabecera: lo que mandan muchos servidores
        c = zlib.compressobj(wbits=-15)
        return c.compress(dato) + c.flush()
    raise AssertionError(cod)


def _trocear(b: bytes, cortes) -> list:
    out, i = [], 0
    for c in sorted({c for c in cortes if 0 < c < len(b)}):
        out.append(b[i:c])
        i = c
    out.append(b[i:])
    return [x for x in out if x]


_DATO = st.one_of(st.binary(max_size=3000), st.tuples(st.binary(min_size=1, max_size=40), st.integers(1, 3000)).map(
    lambda t: (t[0] * t[1])[:120_000]))
_CADENA = st.lists(st.sampled_from(("gzip", "x-gzip", "deflate", "deflate-crudo")), min_size=1, max_size=2)


def _codificado(dato: bytes, cadena):
    for cod in cadena:
        dato = _comprimir(dato, cod)
    cabecera = ", ".join("deflate" if c == "deflate-crudo" else c for c in cadena)
    return dato, cabecera


@given(dato=_DATO, cadena=_CADENA, cortes=st.lists(st.integers(0, 4000), max_size=12), estricto=st.booleans())
@example(dato=b"hola mundo " * 10, cadena=["deflate-crudo"], cortes=[1], estricto=True)
@example(dato=b"hola mundo " * 10, cadena=["deflate-crudo"], cortes=[1], estricto=False)
def test_cuerpo_por_trozos_da_exactamente_el_original(dato, cadena, cortes, estricto):
    """Garantía (docstring de ``_cuerpo_httpx``): el cuerpo se descomprime POR TROZOS y el resultado no
    depende de cómo llegue partido. ``deflate`` acepta zlib o deflate crudo, como httpx: con el primer trozo de UN
    byte, el crudo fallaba («incorrect header check»: el primer intento de zlib no veía la cabecera entera y la vuelta
    al crudo ya no se probaba)."""
    from talos.http import _cuerpo_httpx
    assume(estricto or "x-gzip" not in cadena)          # no estricto = lo de httpx: x-gzip queda crudo (a propósito)
    comp, cab = _codificado(dato, cadena)
    assert _cuerpo_httpx(_Resp(cab, _trocear(comp, cortes)), None, estricto) == dato


@given(dato=_DATO, cadena=_CADENA, corte=st.floats(0, 1, exclude_max=True), cortes=st.lists(st.integers(0, 4000),
                                                                                              max_size=8))
@example(dato=b"x" * 50, cadena=["deflate-crudo"], corte=0.01, cortes=[])
def test_cuerpo_cortado_nunca_se_entrega_en_estricto(dato, cadena, corte, cortes):
    """Garantía (RN-02, ``ContentDecodingError``): con ``strict_decoding`` un cuerpo comprimido cortado (cualquier
    prefijo propio y no vacío del flujo, partido como sea) no se entrega a medias."""
    from talos.http import ContentDecodingError, _cuerpo_httpx
    comp, cab = _codificado(dato, cadena)
    n = max(1, int(len(comp) * corte))
    with pytest.raises(ContentDecodingError):
        _cuerpo_httpx(_Resp(cab, _trocear(comp[:n], cortes)), None, True)


@given(dato=_DATO, cadena=st.one_of(st.just([]), _CADENA), tope=st.integers(1, 130_000),
       cortes=st.lists(st.integers(0, 4000), max_size=8), estricto=st.booleans())
def test_tope_de_cuerpo_sea_cual_sea_el_troceo(dato, cadena, tope, cortes, estricto):
    """Garantía (``max_body_bytes``, ``BodyTooLargeError``): el tope mira el cuerpo YA descomprimido. Por encima, el
    error, sea cual sea el troceo (y nunca un cuerpo cortado); igual o por debajo, el cuerpo entero."""
    from talos.http import BodyTooLargeError, _cuerpo_httpx
    assume(estricto or "x-gzip" not in cadena)
    comp, cab = _codificado(dato, cadena) if cadena else (dato, "")
    resp = _Resp(cab, _trocear(comp, cortes))
    if len(dato) > tope:
        with pytest.raises(BodyTooLargeError):
            _cuerpo_httpx(resp, tope, estricto)
    else:
        assert _cuerpo_httpx(resp, tope, estricto) == dato


# ---- 5. Retry-After y la clasificación del freno ----------------------------------------------------------------
_FECHA = st.builds(
    lambda dia, d, mes, a, hh, mm, ss, zona: f"{dia}, {d:02d} {mes} {a} {hh:02d}:{mm:02d}:{ss:02d} {zona}",
    st.sampled_from(("Mon", "Tue", "Sun", "Xyz")), st.integers(0, 40),
    st.sampled_from(("Jan", "Feb", "Dec", "Foo")), st.integers(0, 99999), st.integers(0, 30), st.integers(0, 70),
    st.integers(0, 70), st.sampled_from(("GMT", "UTC", "+0000", "-2359", "+9999", "-9999", "EST", "", "+2400")))
_VALOR_RA = st.one_of(st.text(max_size=40), st.integers(-10, 10 ** 30).map(str), _FECHA,
                      st.from_regex(r"\A\s*\d{1,5000}\s*\Z"), st.sampled_from(("", " ", "nan", "inf", "-1", "1e3",
                                                                                  "１２０", "0x10", "+5", "5.5")))


@given(valor=_VALOR_RA, ahora=st.one_of(st.none(), st.floats(allow_nan=False, allow_infinity=False,
                                                                 min_value=-1e12, max_value=1e12)),
       tope=st.one_of(st.none(), st.floats(0, 1e6)))
def test_retry_after_es_un_numero_no_negativo_o_none(valor, ahora, tope):
    """Garantía (docstring de ``parse_retry_after``, RFC 9110 §10.2.3): segundos o fecha HTTP → número ≥ 0 (acotado
    por ``cap``); fecha pasada → 0; ilegible → ``None``. Nunca una excepción, nunca ``nan``."""
    from talos.httpflow import parse_retry_after
    r = parse_retry_after(valor, now=ahora, cap=tope)
    if r is not None:
        assert isinstance(r, float) and r == r and r >= 0.0, (valor, r)
        if tope is not None:
            assert r <= tope


@given(n=st.integers(0, 10 ** 7), blancos=st.sampled_from(("", " ", "\t", "  ")))
def test_retry_after_en_segundos_es_exacto(n, blancos):
    from talos.httpflow import parse_retry_after
    assert parse_retry_after(f"{blancos}{n}{blancos}", cap=None) == float(n)
    assert parse_retry_after(str(n)) == min(float(n), 600.0)


@given(cuando=st.datetimes(min_value=datetime(1971, 1, 1), max_value=datetime(9999, 12, 31)),
       ahora=st.floats(0, 4e10))
def test_retry_after_en_fecha_http_es_la_diferencia(cuando, ahora):
    from talos.httpflow import parse_retry_after
    fecha = format_datetime(cuando.replace(tzinfo=timezone.utc, microsecond=0), usegmt=True)
    esperado = max(0.0, cuando.replace(tzinfo=timezone.utc, microsecond=0).timestamp() - ahora)
    assert parse_retry_after(fecha, now=ahora, cap=None) == pytest.approx(esperado, abs=1e-3)


class _RespFalsa:
    def __init__(self, status, headers, text=""):
        self.status_code, self.headers, self.text, self.content = status, headers, text, text.encode("utf-8", "replace")


@given(status=st.integers(0, 999), ra=st.one_of(st.none(), _VALOR_RA), cuerpo=st.text(max_size=200))
def test_clasificar_el_freno_nunca_lanza(status, ra, cuerpo):
    """Garantía: ``classify_failure``/``retry_after_of`` devuelven ``(transitorio, espera)`` con espera ``None`` o
    ≥ 0, para cualquier respuesta."""
    from talos.httpflow import classify_failure, retry_after_of
    resp = _RespFalsa(status, {} if ra is None else {"Retry-After": ra}, cuerpo)
    transitorio, espera = classify_failure(resp)
    assert isinstance(transitorio, bool) and (espera is None or espera >= 0)
    r = retry_after_of(resp)
    assert r is None or r >= 0


# ---- 6. httpflow: redirecciones, cookies entre hosts y autoenvío ------------------------------------------------
_TROZO_URL = st.sampled_from(("http://", "HTTP://", "//", "http:/", "http:", "\\\\", "/\\", "http:\\\\", "https://",
                               "", "/", "./", "../", "?", "#", "@", ":", "[", "]", "[::1]", "%2f", "%40", "\t", " ",
                               "127.0.0.2", "127.0.0.1", "0x7f.2", "127.2", "2130706434", "%31%32%37.0.0.2",
                               "127.0.0.1@", "127.0.0.2@", "u:p@", ":{p}", ":0{p}", "/x", "x", "\\", "javascript:",
                               "data:,", "file:///", "http://[x", "ｈｔｔｐ://"))
_LOCATION = st.lists(_TROZO_URL, min_size=1, max_size=6).map("".join)


@given(loc=_LOCATION, estado=st.sampled_from((301, 302, 303, 307, 308)))
@example(loc="http://[x/", estado=302)
def test_redireccion_con_location_cualquiera_nunca_lanza(loc, estado):
    """Garantía (docstring de ``httpflow``): un 3xx sin destino seguible «se entrega tal cual». Un ``Location``
    ilegible (``http://[x/``: ``urljoin`` lanza ``ValueError``) no debe tumbar la petición: se entrega el 3xx."""
    from talos.httpflow import RedirectLoopError, send
    pedidos = []

    def uno(metodo, url, headers, body, timeout):
        pedidos.append(url)
        if len(pedidos) == 1:
            return _RespFalsa(estado, {"Location": loc.replace("{p}", "8080")})
        return _RespFalsa(200, {"Content-Type": "text/html"}, "<p>fin</p>")
    try:
        r = send(uno, None, "GET", "http://127.0.0.1:8080/inicio")
    except RedirectLoopError:
        return
    assert r.status_code in (200, estado)


_HTML_TROZO = st.sampled_from((
    "<form method=post action='{a}'>", "<form method=POST>", "</form>", "<input type=hidden name=SAMLResponse "
    "value='v'>", "<input type=hidden name=x value=1>", "<input name=visible>", "<body onload='document.forms[0]."
    "submit()'>", "<script>document.forms[0].submit()</script>", "<base href='{a}'>", "<select>", "<textarea>",
    "<!--", "-->", "<![CDATA[", "<", ">", "&#", "&amp;", "\x00", "<input type=hidden name='' value=>", "<form>"))
_ACCION = st.sampled_from(("http://[x", "http://[::1", "https://idp.ejemplo.com/acs", "/acs", "", "javascript:x",
                           "http://a:99999/", "//otro.ejemplo.com/", "\\\\x", "http://a]b/", "ｈｔｔｐ://x/", "%zz"))


@given(trozos=st.lists(st.tuples(_HTML_TROZO, _ACCION), max_size=12), base=st.one_of(_ACCION, st.text(max_size=20)),
       ruido=st.text(max_size=60))
@example(trozos=[("<form method=post action='{a}'>", "http://[x"),
                 ("<input type=hidden name=SAMLResponse value='v'>", ""), ("</form>", "")],
         base="https://sp.ejemplo.com/", ruido="")
@example(trozos=[("<base href='{a}'>", "http://[::1"), ("<form method=post action='{a}'>", "/acs"),
                 ("<input type=hidden name=SAMLResponse value='v'>", ""), ("</form>", "")],
         base="https://sp.ejemplo.com/", ruido="")
def test_autoenvio_nunca_lanza_ante_html_cualquiera(trozos, base, ruido):
    """Garantía (docstring de ``detect_autopost`` y de ``send``): el detector de autoenvío lee HTML cualquiera sin
    lanzar; con ``follow_autopost`` apagado SOLO informa. Un ``action`` o un ``<base>`` ilegible (``http://[x``) hacía
    que ``urljoin`` lanzara ``ValueError``, y con él toda la petición (también con el flag apagado)."""
    from talos.httpflow import RedirectLoopError, detect_autopost, send
    html = ruido + "".join(t.replace("{a}", a) for t, a in trozos)
    f = detect_autopost(html, base)
    assert f is None or isinstance(f.action, str)
    for seguir in (False, True):
        def uno(metodo, url, headers, body, timeout):
            return _RespFalsa(200, {"Content-Type": "text/html"}, html)
        try:
            r = send(uno, None, "GET", "https://sp.ejemplo.com/inicio", follow_autopost=seguir)
        except RedirectLoopError:
            continue
        assert r.status_code == 200


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
@_E2E
@given(loc=_LOCATION)
@example(loc="http://127.0.0.1@127.0.0.2:{p}/x")
@example(loc="//127.0.0.2:{p}/x")
@example(loc="http://0x7f.2:{p}/")
def test_redireccion_nunca_lleva_cookies_ni_credenciales_a_otro_host(_mundo, cliente, loc):
    """Garantía (docs/GUIA.md, ``TalosSession``; docstring de ``httpflow``): lo que fija un host se manda solo al host al
    que aplica, también tras una redirección, y las credenciales (``Authorization``, ``Cookie`` explícita) jamás van a
    otro origen. Se mide en el servidor: 127.0.0.2 nunca recibe la cookie de 127.0.0.1 ni su ``Authorization``, sea
    cual sea el ``Location`` (relativo, sin esquema, con userinfo, barras invertidas, formas de IPv4, ``%XX``)."""
    pytest.importorskip(cliente)
    from talos.http import make_requester
    _mundo["loc"] = loc.replace("{p}", str(_mundo["puerto"]))
    antes = len(_mundo["internos"])
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TALOS_HTTP_CLIENT", cliente)
        _n, req = make_requester()
        try:
            req("GET", f"http://127.0.0.1:{_mundo['puerto']}/set", timeout=5,
                headers={"Authorization": "Bearer TOKEN-A", "Cookie": "ck=EXPLICITA-A"})
        except Exception:  # noqa: BLE001 — un salto que el cliente rechaza no importa aquí: importa a quién llegó qué
            pass
    for _ruta, cookie, auth in _mundo["internos"][antes:]:
        assert "SECRETO-A" not in (cookie or "") and "EXPLICITA-A" not in (cookie or ""), (loc, cookie)
        assert "TOKEN-A" not in (auth or ""), (loc, auth)     # el userinfo del propio Location sí puede ir (Basic)


def test_el_mundo_de_punta_a_punta_mide_algo(_mundo):
    """Control de las de punta a punta: sin la guarda, una URL al interno SÍ llega (si no, «el interno no recibió
    nada» no probaría nada); y sin cambiar de host, la cookie de 127.0.0.1 vuelve a 127.0.0.1."""
    from talos.http import make_fetcher, make_requester
    antes = len(_mundo["internos"])
    _n, get = make_fetcher()
    assert _SECRETO in get(f"http://127.0.0.2:{_mundo['puerto']}/control", timeout=5).content
    assert len(_mundo["internos"]) == antes + 1
    _mundo["loc"] = "/despues"
    _n, req = make_requester()
    p0 = len(_mundo["publicos"])
    req("GET", f"http://127.0.0.1:{_mundo['puerto']}/set", timeout=5)
    assert any("SECRETO-A" in (c or "") for _r, c, _a in _mundo["publicos"][p0:]), _mundo["publicos"][p0:]
