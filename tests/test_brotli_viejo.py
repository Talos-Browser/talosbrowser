"""httpx con un brotli < 1.2 no pide br y, si el servidor lo manda igual, lo lee de a un byte.

Antes, con ``brotli`` sin ``output_buffer_limit`` instalado aparte (el extra ``[fast]`` pide >= 1.2), ``_DecoBrotli``
daba la entrada en pasos de 1 KiB: una bomba br de 54 bytes daba 64 MiB en UN paso, antes de mirar el tope. Ahora
(1) los clientes httpx de Talos no anuncian ``br`` si leen con tope o en estricto, (2) si llega igual, la entrada va de
a un byte (medido: como máximo 16 MiB por paso, el ``MLEN`` máximo de un meta-bloque) y (3) se avisa una vez.

El brotli viejo se simula con un envoltorio del real cuyo ``process`` no acepta ``output_buffer_limit``.
Servidores locales en 127.0.0.1 con puerto libre."""
import asyncio
import logging
import threading
import tracemalloc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import http as _http

MB = 1 << 20
brotli = pytest.importorskip("brotli")
pytest.importorskip("httpx")

HTML = b"<html><body><p>" + b"hola mundo " * 5000 + b"</p></body></html>"


def _br_ceros(n_mb):
    c = brotli.Compressor(quality=5, lgwin=24)
    bloque = bytes(MB)
    return b"".join([c.process(bloque) for _ in range(n_mb)] + [c.finish()])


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
def srv():
    rutas = {"/bomba-br": _br_ceros(64), "/br": brotli.compress(HTML)}   # la bomba: 64 MiB en ~50 bytes
    vistos: list = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            vistos.append(self.headers.get("Accept-Encoding"))
            cuerpo = rutas[self.path]            # br aunque el cliente no lo haya pedido (servidor hostil)
            self.send_response(200)
            self.send_header("Content-Encoding", "br")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    class S(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *a):
            pass
    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}", vistos
    s.shutdown()
    s.server_close()


@pytest.fixture
def viejo(monkeypatch):
    _BrotliSinLimite.mayor = 0
    monkeypatch.setattr(_http, "_modulo_brotli", lambda: _BrotliSinLimite, raising=False)
    monkeypatch.setattr(_http, "_AVISO_BROTLI_VIEJO", [False], raising=False)
    return _BrotliSinLimite


def _get(monkeypatch, **kw):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    made = _http.make_fetcher(**kw)
    assert made and made[0] == "httpx"
    return made[1]


# ---- el Accept-Encoding que sale --------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw", [dict(), dict(max_body_bytes=MB, strict_decoding=False),
                                dict(max_body_bytes=None, strict_decoding=True)])
def test_con_brotli_viejo_no_se_anuncia_br(srv, viejo, monkeypatch, kw):
    base, vistos = srv
    r = _get(monkeypatch, **kw)(base + "/br", timeout=10)
    assert r.status_code == 200
    ae = vistos[-1]
    assert ae and "br" not in [x.strip() for x in ae.split(",")] and "gzip" in ae


def test_sin_tope_ni_estricto_httpx_hace_lo_de_siempre(srv, viejo, monkeypatch):
    base, vistos = srv
    _get(monkeypatch, max_body_bytes=None, strict_decoding=False)(base + "/br", timeout=10)
    assert "br" in vistos[-1]                            # httpx lo anuncia solo si importa brotli: sin cambios


def test_con_brotli_nuevo_sigue_anunciando_br(srv, monkeypatch):
    base, vistos = srv
    assert _http._brotli_acota_la_salida(brotli)
    r = _get(monkeypatch)(base + "/br", timeout=10)
    assert r.content == HTML and "br" in [x.strip() for x in vistos[-1].split(",")]


def test_el_accept_encoding_del_usuario_se_respeta(srv, viejo, monkeypatch):
    base, vistos = srv
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    made = _http.make_requester()
    assert made and made[0] == "httpx"
    made[1]("GET", base + "/br", timeout=10, headers={"accept-encoding": "br"})
    assert vistos[-1] == "br"


def test_el_ayudante_puro(viejo):
    h = _http._sin_br_si_no_acota({"X": "1"}, True)
    assert h["X"] == "1" and "br" not in h["Accept-Encoding"]
    mio = {"Accept-Encoding": "br"}
    assert _http._sin_br_si_no_acota(mio, True) is mio
    assert _http._sin_br_si_no_acota({}, False) == {}
    assert _http._sin_br_si_no_acota(None, False) is None


# ---- la bomba que llega sin pedirla -----------------------------------------------------------------------------------
def test_bomba_br_no_pedida_queda_bajo_el_tope_mas_un_paso_medido(srv, viejo, monkeypatch):
    base, _ = srv
    get = _get(monkeypatch, max_body_bytes=MB)
    with pytest.raises(_http.BodyTooLargeError):
        get(base + "/bomba-br", timeout=30)
    assert viejo.mayor <= 16 * MB, f"un paso dio {viejo.mayor / MB:.0f} MiB"     # MLEN máximo; antes: 64 MiB

    tracemalloc.start()
    try:
        with pytest.raises(_http.BodyTooLargeError):
            get(base + "/bomba-br", timeout=30)
        pico = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert pico <= 40 * MB, f"pico {pico / MB:.0f} MiB (la bomba entera son 64)"


def test_un_cuerpo_br_normal_se_lee_igual_de_a_un_byte(srv, viejo, monkeypatch):
    base, _ = srv
    assert _get(monkeypatch)(base + "/br", timeout=10).content == HTML


def test_el_decodificador_da_un_byte_por_paso():
    assert _http._ENTRADA_DELEGADA == 1


# ---- el aviso, una sola vez ---------------------------------------------------------------------------------------------
def test_el_aviso_sale_una_sola_vez(srv, viejo, monkeypatch, caplog):
    base, _ = srv
    get = _get(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="talos.http"):
        for _ in range(3):
            get(base + "/br", timeout=10)
        d = _http._DecoBrotli("br", viejo, True)
        list(d.decode(brotli.compress(HTML)))
    avisos = [r for r in caplog.records if "brotli>=1.2" in r.getMessage()]
    assert len(avisos) == 1


# ---- aio: solo curl_cffi (no hay respaldo httpx async); su camino ya decodifica en Python o deja a libcurl ----------------
def test_async_con_brotli_viejo_la_bomba_no_se_infla(srv, viejo, monkeypatch):
    pytest.importorskip("curl_cffi")
    from talos.aio import aclose_http, make_async_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    made = make_async_fetcher(max_body_bytes=MB)
    if made is None:
        pytest.skip("sin vía async en este curl_cffi")
    base, _ = srv

    async def main():
        try:
            with pytest.raises(_http.BodyTooLargeError):
                await made[1](base + "/bomba-br", timeout=30)
        finally:
            await aclose_http()
    asyncio.run(main())
    assert viejo.mayor <= 16 * MB
