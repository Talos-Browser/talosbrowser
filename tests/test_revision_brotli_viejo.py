"""Revisión hostil de la descompresión con curl_cffi (descomprime Python, no libcurl).

Dos fallos hallados, con su prueba:

- Con un ``brotli`` sin ``output_buffer_limit`` (1.1, el mínimo de ``[fast]`` y el ``python3-brotli`` de Ubuntu)
  la entrada iba en pasos de 1 KiB: una bomba br de 52 bytes daba 64 MiB en UN paso, antes del tope. Antes
  libcurl descomprimía br con escrituras de ≤16 KiB al callback con tope. Ahora, sin ese límite, libcurl sigue
  descomprimiendo (como sin ``brotli``) y se avisa una vez.
- ``strict_decoding=False`` con httpx y un zstd truncado: antes httpx avisaba (``httpx.DecodingError``, «Zstandard data
  is incomplete»); se entregaba el cuerpo a medias.

El resto son casos hostiles revisados que ya se comportaban bien (encadenadas, mayúsculas, cabeceras repetidas, HEAD,
204, 304, chunked cortado, bombas encadenadas, frames zstd raros, estado entre peticiones del mismo hilo o loop).
Servidores locales en 127.0.0.1 con puerto libre."""
import asyncio
import gzip
import threading
import tracemalloc
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import http as _http

CLIENTES = ["curl_cffi", "httpx"]
MB = 1 << 20

brotli = pytest.importorskip("brotli")


def _zstd_backend():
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


def _zs(datos):
    tipo, mod = _zstd_backend()
    if tipo == "std":
        return mod.compress(datos)
    return mod.ZstdCompressor(level=1).compress(datos)


def _br_ceros(n_mb, quality=5):
    c = brotli.Compressor(quality=quality, lgwin=24)
    bloque = bytes(MB)
    return b"".join([c.process(bloque) for _ in range(n_mb)] + [c.finish()])


def _gz_ceros(n_mb):
    c = zlib.compressobj(1, zlib.DEFLATED, 31)
    bloque = bytes(MB)
    return b"".join([c.compress(bloque) for _ in range(n_mb)] + [c.flush()])


def _frame_rle(n_bloques, tam=128 * 1024, byte=b"A"):
    """Un frame zstd hecho a mano: single segment, tamaño de 8 bytes y ``n_bloques`` bloques RLE de ``tam``."""
    cab = b"\x28\xb5\x2f\xfd" + bytes([(3 << 6) | 32]) + (tam * n_bloques).to_bytes(8, "little")
    bloques = b"".join((((tam << 3) | 2 | (i == n_bloques - 1)).to_bytes(3, "little") + byte)
                       for i in range(n_bloques))
    return cab + bloques


SALTO = b"\x5f\x2a\x4d\x18" + (7).to_bytes(4, "little") + b"relleno"
HTML = b"<html><body><p>" + b"hola mundo " * 5000 + b"</p></body></html>"
GRANDE = HTML * 40                                         # ~2 MiB
ZS = _zs(HTML)

RUTAS: dict = {
    "/gz": dict(ce="gzip", cuerpo=gzip.compress(HTML)),
    "/br": dict(ce="br", cuerpo=brotli.compress(HTML)),
    "/zs-trunc": dict(ce="zstd", cuerpo=ZS[: len(ZS) // 2]),
    # dos codificaciones: en una cabecera, en mayúsculas y con espacios, y en dos cabeceras
    "/gz-br": dict(ce=" GZIP ,  Br ", cuerpo=brotli.compress(gzip.compress(HTML))),
    "/gz-br-2cab": dict(ce=["gzip", "br"], cuerpo=brotli.compress(gzip.compress(HTML))),
    "/gz-br-2cab-trunc": dict(ce=["gzip", "br"], cuerpo=brotli.compress(gzip.compress(HTML)[:-9])),
    # sin cuerpo con un Content-Encoding que no casa con nada: no falla
    "/zs-head": dict(ce="zstd", cuerpo=ZS),
    "/204": dict(ce="foo", cuerpo=b"", estado=204, modo="nada"),
    "/304": dict(ce="zstd", cuerpo=b"", estado=304, modo="nada"),
    # chunked: entero y cortado a la mitad (el servidor cierra sin el trozo final)
    "/gz-chunked": dict(ce="gzip", cuerpo=gzip.compress(GRANDE), modo="chunked"),
    "/gz-chunked-cortado": dict(ce="gzip", cuerpo=gzip.compress(GRANDE), modo="chunked-cortado"),
    # zstd con basura entre dos frames
    "/zs-basura-entre": dict(ce="zstd", cuerpo=_zs(HTML[:3000]) + b"\0\0\0\0" + _zs(HTML[3000:])),
}


@pytest.fixture(scope="module")
def srv():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _responder(self, con_cuerpo):
            r = RUTAS[self.path]
            cuerpo, modo = r["cuerpo"], r.get("modo", "cl")
            self.send_response(r.get("estado", 200))
            self.send_header("Content-Type", "text/html; charset=utf-8")
            ces = r.get("ce") or []
            for ce in ([ces] if isinstance(ces, str) else ces):
                self.send_header("Content-Encoding", ce)
            if modo == "cl":
                self.send_header("Content-Length", str(len(cuerpo)))
            elif modo.startswith("chunked"):
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if not con_cuerpo or modo == "nada":
                return
            if modo == "cl":
                self.wfile.write(cuerpo)
                return
            fin = len(cuerpo) // 2 if modo == "chunked-cortado" else len(cuerpo)
            for i in range(0, fin, 4096):
                t = cuerpo[i:min(i + 4096, fin)]
                self.wfile.write(b"%x\r\n" % len(t) + t + b"\r\n")
            if modo == "chunked":
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.wfile.flush()
                self.close_connection = True

        def do_GET(self):  # noqa: N802
            self._responder(True)

        def do_HEAD(self):  # noqa: N802
            self._responder(False)

        def log_message(self, *a):
            pass

    class S(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *a):                      # el cliente cortó a propósito
            pass
    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()
    s.server_close()


def _get(cliente, monkeypatch, **kw):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    made = _http.make_fetcher(**kw)
    assert made and made[0] == cliente
    return made[1]


def _req(cliente, monkeypatch, **kw):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    made = _http.make_requester(**kw)
    assert made and made[0] == cliente
    return made[1]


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


def _pico(fn):
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


# ---- fallo 1: brotli sin output_buffer_limit (< 1.2) con curl ---------------------------------------------------------
class _BrotliSinLimite:
    """Un ``brotli`` < 1.2: ``process`` sin ``output_buffer_limit``. Anota la salida mayor de UN paso."""
    error = brotli.error
    mayor = 0

    class Decompressor:
        def __init__(self):
            self.d = brotli.Decompressor()

        def process(self, data):
            out = self.d.process(data)
            _BrotliSinLimite.mayor = max(_BrotliSinLimite.mayor, len(out))
            return out

        def is_finished(self):
            return self.d.is_finished()


@pytest.fixture
def brotli_viejo(srv, monkeypatch):
    RUTAS["/bomba-br"] = dict(ce="br", cuerpo=_br_ceros(64))          # 52 bytes que dan 64 MiB
    _BrotliSinLimite.mayor = 0
    monkeypatch.setattr(_http, "_modulo_brotli", lambda: _BrotliSinLimite, raising=False)
    monkeypatch.setattr(_http, "_AVISO_CURL_DECODIFICA", [True], raising=False)  # el aviso ya salió (no ensucia el log)
    return srv


def test_curl_con_brotli_sin_limite_la_bomba_no_se_infla_de_un_paso(brotli_viejo, monkeypatch):
    base = brotli_viejo
    get = _get("curl_cffi", monkeypatch, max_body_bytes=MB)
    with pytest.raises(_http.BodyTooLargeError):
        get(base + "/bomba-br", timeout=30)
    assert _BrotliSinLimite.mayor <= 2 * MB, f"un paso dio {_BrotliSinLimite.mayor / MB:.0f} MiB con tope de 1 MiB"
    assert get(base + "/br", timeout=10).content == HTML          # lo legítimo sigue llegando


def test_curl_stream_con_brotli_sin_limite_va_en_pasos_acotados(brotli_viejo, monkeypatch):
    base = brotli_viejo
    resp = _req("curl_cffi", monkeypatch, stream=True)("GET", base + "/bomba-br", timeout=30)
    total = mayor = 0
    try:
        for trozo in _http.iter_body(resp):
            total += len(trozo)
            mayor = max(mayor, len(trozo))
            if total >= 8 * MB:
                break
    finally:
        _http.close_response(resp)
    assert total >= 8 * MB and mayor <= 128 * 1024 and _BrotliSinLimite.mayor <= 2 * MB


def test_async_curl_con_brotli_sin_limite_la_bomba_no_se_infla(brotli_viejo, monkeypatch):
    base = brotli_viejo

    async def f(aget):
        with pytest.raises(_http.BodyTooLargeError):
            await aget(base + "/bomba-br", timeout=30)
    _async(monkeypatch, f, max_body_bytes=MB)
    assert _BrotliSinLimite.mayor <= 2 * MB


def test_brotli_con_limite_si_decodifica_en_python(monkeypatch):
    assert _http._curl_decodifica_en_python(True) is True              # brotli 1.2.1 de los venvs
    monkeypatch.setattr(_http, "_modulo_brotli", lambda: _BrotliSinLimite, raising=False)
    monkeypatch.setattr(_http, "_AVISO_CURL_DECODIFICA", [True])
    assert _http._curl_decodifica_en_python(True) is False


# ---- fallo 2: strict_decoding=False con httpx y zstd truncado ---------------------------------------------------------
def test_httpx_no_estricto_zstd_truncado_da_decoding_error_como_antes(srv, monkeypatch):
    httpx = pytest.importorskip("httpx")
    with pytest.raises(httpx.DecodingError):
        _get("httpx", monkeypatch, strict_decoding=False)(srv + "/zs-trunc", timeout=10)


# ---- descartes comprobados: codificaciones encadenadas, mayúsculas, cabeceras repetidas ---------------------------------
@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/gz-br", "/gz-br-2cab"])
def test_dos_codificaciones_se_deshacen_en_orden(srv, monkeypatch, cliente, ruta):
    assert _get(cliente, monkeypatch)(srv + ruta, timeout=10).content == HTML


@pytest.mark.parametrize("cliente", CLIENTES)
def test_dos_codificaciones_con_la_interior_truncada_no_se_entregan(srv, monkeypatch, cliente):
    with pytest.raises(_http.ContentDecodingError, match="truncado"):
        _get(cliente, monkeypatch)(srv + "/gz-br-2cab-trunc", timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("metodo,ruta,estado", [("HEAD", "/zs-head", 200), ("GET", "/204", 204),
                                                 ("GET", "/304", 304)])
def test_sin_cuerpo_no_falla_por_el_content_encoding(srv, monkeypatch, cliente, metodo, ruta, estado):
    r = _req(cliente, monkeypatch)(metodo, srv + ruta, timeout=10)
    assert r.status_code == estado and r.content == b""


@pytest.mark.parametrize("cliente", CLIENTES)
def test_chunked_entero_llega_y_cortado_nunca_es_un_exito(srv, monkeypatch, cliente):
    get = _get(cliente, monkeypatch)
    assert get(srv + "/gz-chunked", timeout=10).content == GRANDE
    with pytest.raises(Exception):  # noqa: B017 — curl 18 / httpx RemoteProtocolError: el marco, no el gzip
        get(srv + "/gz-chunked-cortado", timeout=10)


def test_stream_chunked_cortado_con_curl_nunca_es_un_exito(srv, monkeypatch):
    resp = _req("curl_cffi", monkeypatch, stream=True)("GET", srv + "/gz-chunked-cortado", timeout=10)
    try:
        with pytest.raises(Exception):  # noqa: B017
            b"".join(_http.iter_body(resp))
    finally:
        _http.close_response(resp)


@pytest.mark.parametrize("cliente", CLIENTES)
def test_zstd_con_basura_entre_frames_es_content_decoding_error(srv, monkeypatch, cliente):
    with pytest.raises(_http.ContentDecodingError):
        _get(cliente, monkeypatch)(srv + "/zs-basura-entre", timeout=10)


# ---- descartes comprobados: bombas encadenadas y frames zstd hostiles ---------------------------------------------------
@pytest.fixture(scope="module")
def bombas_hostiles():
    rle = _frame_rle(512)                                          # 64 MiB en 2 KiB: bloques RLE del máximo
    RUTAS["/bomba-gz-br"] = dict(ce="gzip, br", cuerpo=brotli.compress(_gz_ceros(64), quality=5))
    RUTAS["/bomba-zs-rle"] = dict(ce="zstd", cuerpo=SALTO + rle + SALTO + SALTO + rle)
    return ["/bomba-gz-br", "/bomba-zs-rle"]


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("i", [0, 1])
def test_bombas_hostiles_se_cortan_en_el_tope(srv, monkeypatch, bombas_hostiles, cliente, i):
    get = _get(cliente, monkeypatch, max_body_bytes=4 * MB)

    def pedir():
        with pytest.raises(_http.BodyTooLargeError):
            get(srv + bombas_hostiles[i], timeout=30)
    pico = _pico(pedir)
    assert pico < 4 * MB + 3 * MB, f"pico de {pico / MB:.1f} MiB con un tope de 4 MiB"


@pytest.mark.parametrize("i", [0, 1])
def test_bombas_hostiles_en_stream_van_en_pasos_acotados(srv, monkeypatch, bombas_hostiles, i):
    resp = _req("curl_cffi", monkeypatch, stream=True)("GET", srv + bombas_hostiles[i], timeout=30)
    total = mayor = 0
    try:
        for trozo in _http.iter_body(resp):
            total += len(trozo)
            mayor = max(mayor, len(trozo))
            if total >= 8 * MB:
                break
    finally:
        _http.close_response(resp)
    assert total >= 8 * MB and mayor <= 128 * 1024


def test_zstd_rle_mas_grande_que_un_bloque_es_corrupto():
    dec = _http._DecoZstd("zstd", _http._backend_zstd(), True)
    with pytest.raises(_http.ContentDecodingError):
        list(dec.decode(_frame_rle(2, tam=(1 << 21) - 1)))


# ---- descartes comprobados: estado entre peticiones del mismo hilo y del mismo loop -------------------------------------
def test_un_stream_estricto_abierto_no_contagia_a_la_peticion_no_estricta(srv, monkeypatch):
    abierto = _req("curl_cffi", monkeypatch, stream=True)("GET", srv + "/gz-chunked", timeout=10)
    try:
        r = _get("curl_cffi", monkeypatch, strict_decoding=False)(srv + "/gz", timeout=10)
        assert r.content == HTML                                   # la decodificó libcurl
        assert b"".join(_http.iter_body(abierto)) == GRANDE        # y el stream, Python
    finally:
        _http.close_response(abierto)


def test_async_estricto_y_no_estricto_en_el_mismo_loop_no_se_mezclan(srv, monkeypatch):
    pytest.importorskip("curl_cffi")
    from talos.aio import aclose_http, make_async_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    estricto, laxo = make_async_fetcher(), make_async_fetcher(strict_decoding=False)
    if estricto is None or laxo is None:
        pytest.skip("sin vía async en este curl_cffi")

    async def main():
        try:
            a, b, c = await asyncio.gather(estricto[1](srv + "/gz", timeout=10), laxo[1](srv + "/gz", timeout=10),
                                           estricto[1](srv + "/br", timeout=10))
            with pytest.raises(_http.ContentDecodingError):
                await estricto[1](srv + "/zs-trunc", timeout=10)
            d = await laxo[1](srv + "/br", timeout=10)
            return a.content, b.content, c.content, d.content
        finally:
            await aclose_http()
    assert asyncio.run(main()) == (HTML,) * 4
