"""Con curl_cffi, la descompresión es de Python y no de libcurl (``strict_decoding``, el defecto).

Antes libcurl descomprimía por dentro y no avisaba de un gzip/deflate truncado (5 ``xfail``) ni leía un gzip
de varios miembros. Ahora ``HTTP_CONTENT_DECODING=0`` (el ``Accept-Encoding`` del impersonate no cambia) y Talos
decodifica con la misma cadena que el camino de httpx: gzip, deflate, br (``brotli``/``brotlicffi``) y zstd
(``compression.zstd`` en 3.14+, si no ``zstandard``), por trozos y con el tope sobre lo descomprimido.

Servidores locales en 127.0.0.1 con puerto libre. Cada caso, con los dos clientes cuando aplica."""
import asyncio
import gzip
import logging
import random
import sys
import threading
import tracemalloc
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import http as _http

CLIENTES = ["curl_cffi", "httpx"]
MB = 1 << 20

brotli = pytest.importorskip("brotli")


def _backend():
    """Lo mismo que ``_http._backend_zstd`` (aquí aparte: la prueba debe poder cargarse con el código de antes)."""
    try:
        from compression import zstd
        return "std", zstd
    except Exception:  # noqa: BLE001
        pass
    try:
        import zstandard
        return "zstandard", zstandard
    except Exception:  # noqa: BLE001
        return None


if _backend() is None:                                  # pragma: no cover — los venvs de prueba traen uno
    pytest.skip("sin zstd (zstandard o compression.zstd)", allow_module_level=True)


def _zs_flujo(trozos, checksum=False):
    """zstd de un flujo de trozos (sin tenerlos juntos), con el backend que haya."""
    tipo, mod = _backend()
    if tipo == "std":
        c = mod.ZstdCompressor(options={mod.CompressionParameter.checksum_flag: 1} if checksum else None)
        partes = [c.compress(t) for t in trozos]
        partes.append(c.flush())
    else:
        c = mod.ZstdCompressor(level=1, write_checksum=checksum).compressobj()
        partes = [c.compress(t) for t in trozos]
        partes.append(c.flush())
    return b"".join(partes)


def _zs(datos, checksum=False):
    return _zs_flujo([datos], checksum)


def _br_flujo(trozos):
    c = brotli.Compressor(quality=1, lgwin=24)
    partes = [c.process(t) for t in trozos]
    partes.append(c.finish())
    return b"".join(partes)


def _gz_flujo(trozos):
    c = zlib.compressobj(1, zlib.DEFLATED, 31)
    partes = [c.compress(t) for t in trozos]
    partes.append(c.flush())
    return b"".join(partes)


def _ceros(n_mb):
    bloque = bytes(MB)
    return (bloque for _ in range(n_mb))


_rnd = random.Random(11)
HTML = b"<html><body><p>" + b"hola mundo " * 5000 + b"</p></body></html>"
TEXTO = " ".join("".join(_rnd.choice("abcdefghij") for _ in range(_rnd.randint(2, 9)))
                for _ in range(40000)).encode()
GRANDE = (TEXTO + b"\n") * 12                       # ~2 MB: varios bloques zstd de 128 KiB


def _corrupto(datos: bytes) -> bytes:
    medio = len(datos) // 2
    return datos[:medio] + bytes(b ^ 0x5A for b in datos[medio:medio + 64]) + datos[medio + 64:]


BR = brotli.compress(TEXTO)
ZS = _zs(TEXTO)
RUTAS: dict = {
    "/gz": ("gzip", gzip.compress(HTML)),
    "/gz-trunc": ("gzip", gzip.compress(TEXTO)[: len(gzip.compress(TEXTO)) // 2]),
    "/br": ("br", brotli.compress(HTML)),
    "/br-trunc": ("br", BR[: len(BR) // 2]),
    "/br-basura": ("br", HTML),                         # no es brotli
    "/zs": ("zstd", _zs(HTML)),
    "/zs-trunc": ("zstd", ZS[: len(ZS) // 2]),
    "/zs-sin-cola": ("zstd", ZS[:-1]),
    "/zs-basura": ("zstd", HTML),                       # no es zstd
    "/zs-2frames": ("zstd", _zs(HTML[:30000]) + _zs(HTML[30000:])),
    "/zs-2frames-trunc": ("zstd", _zs(HTML[:30000]) + ZS[:2000]),
    "/grande-gz": ("gzip", gzip.compress(GRANDE)),
    "/grande-br": ("br", brotli.compress(GRANDE, quality=4)),
    "/grande-zs": ("zstd", _zs(GRANDE)),
    "/vacio-br": ("br", b""),
    "/vacio-zs": ("zstd", b""),
    "/identidad-grande": (None, GRANDE),
}


@pytest.fixture(scope="module")
def srv():
    extra: dict = {}
    vistos: list = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            vistos.append(self.headers.get("Accept-Encoding"))
            ce, cuerpo = RUTAS.get(self.path) or extra[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if ce:
                self.send_header("Content-Encoding", ce)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    class S(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *a):                      # el cliente cortó a propósito al pasar el tope
            pass
    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}", extra, vistos
    s.shutdown()
    s.server_close()


def _get(cliente, monkeypatch, **kw):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    made = _http.make_fetcher(**kw)
    assert made and made[0] == cliente
    return made[1]


def _stream(monkeypatch, **kw):
    pytest.importorskip("curl_cffi")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    made = _http.make_requester(stream=True, **kw)
    assert made and made[0] == "curl_cffi"
    return made[1]


# ---- br y zstd: bien, truncado y corrupto, con los dos clientes ------------------------------------------------------
@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/br", "/zs", "/zs-2frames"])
def test_br_y_zstd_legitimos_se_descomprimen(srv, monkeypatch, cliente, ruta):
    base, _, _ = srv
    r = _get(cliente, monkeypatch)(base + ruta, timeout=10)
    assert r.status_code == 200 and r.content == HTML and r.text == HTML.decode()


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/grande-gz", "/grande-br", "/grande-zs"])
def test_un_cuerpo_grande_de_varios_bloques_llega_entero(srv, monkeypatch, cliente, ruta):
    base, _, _ = srv
    assert _get(cliente, monkeypatch)(base + ruta, timeout=20).content == GRANDE


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/gz-trunc", "/br-trunc", "/zs-trunc", "/zs-sin-cola", "/zs-2frames-trunc"])
def test_truncado_en_gzip_br_y_zstd_no_se_entrega_a_medias(srv, monkeypatch, cliente, ruta):
    base, _, _ = srv
    with pytest.raises(_http.ContentDecodingError, match="truncado"):
        _get(cliente, monkeypatch)(base + ruta, timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/br-basura", "/zs-basura"])
def test_br_y_zstd_corruptos_son_content_decoding_error(srv, monkeypatch, cliente, ruta):
    base, _, _ = srv
    with pytest.raises(_http.ContentDecodingError):
        _get(cliente, monkeypatch)(base + ruta, timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/vacio-br", "/vacio-zs"])
def test_cuerpo_vacio_con_content_encoding_no_falla(srv, monkeypatch, cliente, ruta):
    base, _, _ = srv
    assert _get(cliente, monkeypatch)(base + ruta, timeout=10).content == b""


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/br", "/zs", "/grande-zs"])
def test_el_tope_cuenta_lo_descomprimido_en_br_y_zstd(srv, monkeypatch, cliente, ruta):
    base, _, _ = srv
    n = len(HTML) if ruta != "/grande-zs" else len(GRANDE)
    assert len(_get(cliente, monkeypatch, max_body_bytes=n)(base + ruta, timeout=10).content) == n
    with pytest.raises(_http.BodyTooLargeError):
        _get(cliente, monkeypatch, max_body_bytes=n - 1)(base + ruta, timeout=10)


# ---- bombas: gzip, br y zstd de 1 GiB con curl (y con httpx) ------------------------------------------------------------
@pytest.fixture(scope="module")
def bombas():
    return {"gzip": _gz_flujo(_ceros(256)), "br": _br_flujo(_ceros(1024)), "zstd": _zs_flujo(_ceros(1024))}


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("cod", ["gzip", "br", "zstd"])
def test_bomba_se_corta_en_el_tope_sin_inflarse_en_memoria(srv, monkeypatch, bombas, cliente, cod):
    base, extra, _ = srv
    extra["/bomba-" + cod] = (cod, bombas[cod])
    get = _get(cliente, monkeypatch, max_body_bytes=4 * MB)
    tracemalloc.start()
    try:
        with pytest.raises(_http.BodyTooLargeError) as e:
            get(base + "/bomba-" + cod, timeout=60)
        _, pico = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert e.value.limit == 4 * MB
    # el tope + un paso (≤ 128 KiB) + los comprimidos (la bomba br pesa ~190 KB, la gzip de 256 MiB ~1,2 MB)
    assert pico < 4 * MB + 3 * MB, f"pico de {pico / MB:.1f} MiB con un tope de 4 MiB"


@pytest.mark.parametrize("cod", ["gzip", "br", "zstd"])
def test_bomba_con_curl_y_tope_chico_retiene_poco_mas_que_el_tope(srv, monkeypatch, bombas, cod):
    base, extra, _ = srv
    extra["/bomba-" + cod] = (cod, bombas[cod])
    tope = 512 * 1024
    get = _get("curl_cffi", monkeypatch, max_body_bytes=tope)
    tracemalloc.start()
    try:
        with pytest.raises(_http.BodyTooLargeError):
            get(base + "/bomba-" + cod, timeout=60)
        _, pico = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    comprimido = len(bombas[cod]) + (len(bombas[cod]) >> 6) + (64 << 10)   # lo que junta el callback (tope + holgura)
    assert pico < tope + 128 * 1024 + comprimido + 512 * 1024, f"pico de {pico / 1024:.0f} KiB"


def test_un_cuerpo_sin_comprimir_que_pasa_el_tope_tambien_se_corta(srv, monkeypatch):
    base, _, _ = srv
    with pytest.raises(_http.BodyTooLargeError) as e:
        _get("curl_cffi", monkeypatch, max_body_bytes=MB)(base + "/identidad-grande", timeout=10)
    assert e.value.limit == MB


# ---- streaming con curl ----------------------------------------------------------------------------------------------
def _leer(resp):
    try:
        return b"".join(_http.iter_body(resp))
    finally:
        _http.close_response(resp)


@pytest.mark.parametrize("ruta", ["/gz-trunc", "/br-trunc", "/zs-trunc"])
def test_stream_con_curl_y_cuerpo_truncado_da_error(srv, monkeypatch, ruta):
    base, _, _ = srv
    resp = _stream(monkeypatch)("GET", base + ruta, timeout=10)
    with pytest.raises(_http.ContentDecodingError, match="truncado"):
        _leer(resp)


@pytest.mark.parametrize("ruta", ["/gz", "/br", "/zs", "/zs-2frames"])
def test_stream_con_curl_entrega_el_cuerpo_descomprimido(srv, monkeypatch, ruta):
    base, _, _ = srv
    resp = _stream(monkeypatch)("GET", base + ruta, timeout=10)
    assert _leer(resp) == HTML                          # nunca los bytes comprimidos como si fueran el cuerpo


def test_stream_con_curl_sin_content_encoding_igual_que_antes(srv, monkeypatch):
    base, _, _ = srv
    assert _leer(_stream(monkeypatch)("GET", base + "/identidad-grande", timeout=10)) == GRANDE


@pytest.mark.parametrize("cod", ["gzip", "br", "zstd"])
def test_stream_con_curl_de_una_bomba_va_en_pasos_acotados(srv, monkeypatch, bombas, cod):
    base, extra, _ = srv
    extra["/bomba-" + cod] = (cod, bombas[cod])
    resp = _stream(monkeypatch)("GET", base + "/bomba-" + cod, timeout=60)
    total = mayor = 0
    try:
        for trozo in _http.iter_body(resp):
            total += len(trozo)
            mayor = max(mayor, len(trozo))
            if total >= 8 * MB:                          # el consumidor se planta: no se infló todo antes
                break
    finally:
        _http.close_response(resp)
    assert total >= 8 * MB and mayor <= 128 * 1024


def test_stream_con_curl_y_encoding_desconocido_falla_al_llegar_el_cuerpo(srv, monkeypatch):
    base, extra, _ = srv
    extra["/foo"] = ("foo", HTML)
    resp = _stream(monkeypatch)("GET", base + "/foo", timeout=10)
    with pytest.raises(_http.ContentDecodingError):
        _leer(resp)


# ---- el Accept-Encoding sale igual ---------------------------------------------------------------------------------
def test_el_accept_encoding_con_curl_es_el_mismo_con_y_sin_decodificar_en_python(srv, monkeypatch):
    base, _, vistos = srv
    from curl_cffi import requests as creq
    sin = creq.Session(impersonate="chrome")
    n = len(vistos)
    sin.request("GET", base + "/gz")                    # curl_cffi a secas, libcurl decodifica
    de_curl = vistos[n]
    _get("curl_cffi", monkeypatch)(base + "/gz", timeout=10)                       # decodifica Python
    _get("curl_cffi", monkeypatch, strict_decoding=False)(base + "/gz", timeout=10)  # decodifica libcurl
    assert vistos[n + 1] == vistos[n + 2] == de_curl
    assert "br" in de_curl and "zstd" in de_curl and "gzip" in de_curl


# ---- sin decodificador: curl sigue como hoy, con un aviso ----------------------------------------------------------------
def _sin(monkeypatch, *nombres):
    for n in nombres:
        monkeypatch.setitem(sys.modules, n, None)       # «import n» falla con ImportError
    if "compression.zstd" in nombres and "compression" in sys.modules:
        # ``from compression import zstd`` mira primero el atributo del paquete, ya puesto por un import anterior
        monkeypatch.delattr(sys.modules["compression"], "zstd", raising=False)


def test_sin_brotli_curl_sigue_como_hoy_y_avisa_una_vez(srv, monkeypatch, caplog):
    base, _, _ = srv
    _sin(monkeypatch, "brotli", "brotlicffi")
    monkeypatch.setattr(_http, "_AVISO_CURL_DECODIFICA", [False])
    get = _get("curl_cffi", monkeypatch)
    with caplog.at_level(logging.WARNING, logger="talos.http"):
        assert get(base + "/gz", timeout=10).content == HTML              # libcurl decodifica
        assert get(base + "/gz", timeout=10).content == HTML
        assert 0 < len(get(base + "/gz-trunc", timeout=10).content) < len(TEXTO)   # el truncado no se detecta (hoy)
    avisos = [r for r in caplog.records if "NO se detecta" in r.getMessage()]
    assert len(avisos) == 1
    opts = getattr(_http._curl_session(None), "curl_options", None) or {}
    from curl_cffi.const import CurlOpt
    assert CurlOpt.HTTP_CONTENT_DECODING not in opts


def test_sin_zstd_curl_sigue_como_hoy(srv, monkeypatch):
    base, _, _ = srv
    _sin(monkeypatch, "zstandard", "compression.zstd")
    monkeypatch.setattr(_http, "_AVISO_CURL_DECODIFICA", [True])
    assert _http._curl_decodifica_en_python(True) is False
    assert 0 < len(_get("curl_cffi", monkeypatch)(base + "/gz-trunc", timeout=10).content) < len(TEXTO)


@pytest.mark.parametrize("ruta", ["/br", "/zs"])
def test_httpx_sin_la_biblioteca_dice_encoding_desconocido(srv, monkeypatch, ruta):
    base, _, _ = srv
    _sin(monkeypatch, "brotli", "brotlicffi", "zstandard", "compression.zstd")
    with pytest.raises(_http.ContentDecodingError, match="desconocido"):
        _get("httpx", monkeypatch)(base + ruta, timeout=10)


def test_con_las_bibliotecas_curl_apaga_la_decodificacion_de_libcurl(srv, monkeypatch):
    base, _, _ = srv
    assert _http._curl_decodifica_en_python(True) is True
    assert _http._curl_decodifica_en_python(False) is False
    get = _get("curl_cffi", monkeypatch)
    visto = []
    real = _http._decodificacion_curl
    monkeypatch.setattr(_http, "_decodificacion_curl", lambda s, py: (visto.append(py), real(s, py))[1])
    get(base + "/gz", timeout=10)
    assert visto == [True, False]                       # se apaga para la petición y se devuelve después
    from curl_cffi.const import CurlOpt
    assert CurlOpt.HTTP_CONTENT_DECODING not in (_http._curl_session(None).curl_options or {})


# ---- strict_decoding=False: lo de hoy (libcurl decodifica) ----------------------------------------------------------
def test_sin_modo_estricto_libcurl_decodifica_como_antes(srv, monkeypatch):
    base, extra, _ = srv
    get = _get("curl_cffi", monkeypatch, strict_decoding=False)
    visto = []
    real = _http._decodificacion_curl
    monkeypatch.setattr(_http, "_decodificacion_curl", lambda s, py: (visto.append(py), real(s, py))[1])
    assert get(base + "/gz", timeout=10).content == HTML
    assert get(base + "/br", timeout=10).content == HTML
    assert get(base + "/zs", timeout=10).content == HTML
    assert 0 < len(get(base + "/gz-trunc", timeout=10).content) < len(TEXTO)    # el truncado pasa, como antes
    assert visto == []                                  # nunca se tocó la decodificación de libcurl


# ---- los decodificadores, sueltos ---------------------------------------------------------------------------------------
def _empujar(dec, datos, paso):
    salida = []
    for i in range(0, len(datos), paso):
        salida.extend(dec.decode(datos[i:i + paso]))
    salida.extend(dec.flush())
    return salida


@pytest.mark.parametrize("paso", [1, 7, 1000, 1 << 30])
def test_zstd_por_trozos_da_lo_mismo_con_cualquier_corte(paso):
    dec = _http._DecoZstd("zstd", _http._backend_zstd(), True)
    datos = _zs(GRANDE[:300000] if paso == 1 else GRANDE)
    salida = _empujar(dec, datos, paso)
    assert b"".join(salida) == (GRANDE[:300000] if paso == 1 else GRANDE)
    assert max(map(len, salida)) <= 128 * 1024


@pytest.mark.parametrize("paso", [1, 13, 4096, 1 << 30])
def test_brotli_por_trozos_da_lo_mismo_con_cualquier_corte(paso):
    dec = _http._DecoBrotli("br", brotli, True)
    datos = brotli.compress(GRANDE[:200000] if paso == 1 else GRANDE, quality=4)
    salida = _empujar(dec, datos, paso)
    assert b"".join(salida) == (GRANDE[:200000] if paso == 1 else GRANDE)
    assert max(map(len, salida)) <= 2 * _http._PIEZA_DECODIFICADA   # el tope de brotli es blando


def test_brotli_con_una_biblioteca_sin_output_buffer_limit_va_en_pasos_chicos():
    class Vieja:
        error = brotli.error

        class Decompressor:
            def __init__(self):
                self.d = brotli.Decompressor()

            def process(self, data):                     # sin output_buffer_limit
                return self.d.process(data)

            def is_finished(self):
                return self.d.is_finished()
    dec = _http._DecoBrotli("br", Vieja, True)
    assert b"".join(_empujar(dec, brotli.compress(HTML), 5000)) == HTML
    assert dec.limite is False
    with pytest.raises(_http.ContentDecodingError, match="truncado"):
        _empujar(_http._DecoBrotli("br", Vieja, True), brotli.compress(TEXTO)[:100], 50)


def test_zstd_con_suma_de_control_y_frames_de_salto():
    salto = b"\x50\x2a\x4d\x18" + (5).to_bytes(4, "little") + b"hola!"
    datos = salto + _zs(HTML[:30000], checksum=True) + salto + _zs(HTML[30000:], checksum=True)
    for paso in (1, 3, 100, 1 << 30):
        dec = _http._DecoZstd("zstd", _http._backend_zstd(), True)
        assert b"".join(_empujar(dec, datos, paso)) == HTML
    with pytest.raises(_http.ContentDecodingError, match="truncado"):
        _empujar(_http._DecoZstd("zstd", _http._backend_zstd(), True), datos[:-2], 1000)


def test_los_tramos_de_zstd_cubren_la_entrada_y_traen_un_bloque_cada_uno():
    datos = _zs(GRANDE)
    p = _http._PasosZstd()
    tramos = list(p.tramos(datos))
    assert b"".join(tramos) == datos and len(tramos) >= GRANDE.__len__() // (128 * 1024)
    # y partida en trozos de cualquier tamaño, los mismos bytes en el mismo orden
    p = _http._PasosZstd()
    de_a_poco = [t for i in range(0, len(datos), 977) for t in p.tramos(datos[i:i + 977])]
    assert b"".join(de_a_poco) == datos


def test_zstd_no_estricto_da_httpx_decoding_error_si_esta_truncado_o_corrupto():
    httpx = pytest.importorskip("httpx")
    dec = _http._DecoZstd("zstd", _http._backend_zstd(), False)
    with pytest.raises(httpx.DecodingError):              # como el ZStandardDecoder de httpx (r1)
        _empujar(dec, ZS[: len(ZS) // 2], 4096)
    with pytest.raises(httpx.DecodingError):
        _empujar(_http._DecoZstd("zstd", _http._backend_zstd(), False), HTML, 4096)


# ---- make_async_fetcher (curl_cffi async): lo mismo ----------------------------------------------------------------
def _async(monkeypatch, coro_fn, **kw):
    pytest.importorskip("curl_cffi")
    from talos.aio import aclose_http, make_async_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    made = make_async_fetcher(**kw)
    if made is None:
        pytest.skip("sin vía async en este curl_cffi")

    async def main():
        try:
            return await coro_fn(made[1])
        finally:
            await aclose_http()
    return asyncio.run(main())


@pytest.mark.parametrize("ruta", ["/br-trunc", "/zs-trunc", "/gz-trunc"])
def test_async_truncado_en_br_zstd_y_gzip(srv, monkeypatch, ruta):
    base, _, _ = srv

    async def f(aget):
        with pytest.raises(_http.ContentDecodingError, match="truncado"):
            await aget(base + ruta, timeout=10)
    _async(monkeypatch, f)


@pytest.mark.parametrize("ruta", ["/br", "/zs", "/zs-2frames", "/grande-zs"])
def test_async_br_y_zstd_legitimos(srv, monkeypatch, ruta):
    base, _, _ = srv

    async def f(aget):
        return (await aget(base + ruta, timeout=10)).content
    assert _async(monkeypatch, f) == (GRANDE if ruta == "/grande-zs" else HTML)


@pytest.mark.parametrize("cod", ["br", "zstd"])
def test_async_bomba_br_y_zstd_da_body_too_large(srv, monkeypatch, bombas, cod):
    base, extra, _ = srv
    extra["/bomba-" + cod] = (cod, bombas[cod])

    async def f(aget):
        with pytest.raises(_http.BodyTooLargeError):
            await aget(base + "/bomba-" + cod, timeout=60)
    _async(monkeypatch, f, max_body_bytes=4 * MB)


def test_async_sin_modo_estricto_libcurl_decodifica(srv, monkeypatch):
    base, _, _ = srv

    async def f(aget):
        return (await aget(base + "/gz-trunc", timeout=10)).content
    assert 0 < len(_async(monkeypatch, f, strict_decoding=False)) < len(TEXTO)
