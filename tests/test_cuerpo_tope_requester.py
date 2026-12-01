"""El tope de cuerpo y la descompresión estricta llegan al requester (``make_requester`` sin
``stream``: transporte directo aprendido y alerta del pool) y a ``talos.aio.make_async_fetcher``.

Mismo contrato que ``make_fetcher`` (``tests/test_cuerpo_tope_hostil.py``): el cuerpo YA descomprimido pasa el tope →
``BodyTooLargeError``, nunca un cuerpo cortado; ``Content-Encoding`` desconocido o gzip corrupto →
``ContentDecodingError``. Con ``stream=True`` no aplica (lo pone quien consume). Servidores en 127.0.0.1, puerto 0.
Con curl_cffi el gzip truncado también se detecta (Python descomprime, no libcurl)."""
import asyncio
import gzip
import json
import random
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from talos import http as _http
from talos.config import Config

CLIENTES = ["curl_cffi", "httpx"]
MB = 1 << 20
JSON = json.dumps({"r": {"estado": "VIGENTE", "pad": "x" * 6000}}).encode()
_rnd = random.Random(9)
TEXTO = " ".join("".join(_rnd.choice("abcdefghij") for _ in range(_rnd.randint(2, 9))) for _ in range(40000)).encode()
GZ_TEXTO = gzip.compress(TEXTO)
BOMBA = gzip.compress(b"a" * (40 * MB))
BOMBA80 = gzip.compress(b"a" * (80 * MB))         # por encima del tope por defecto (64 MiB)

RUTAS = {
    "/json": (None, JSON),
    "/gz": ("gzip", gzip.compress(JSON)),
    "/bomba": ("gzip", BOMBA),
    "/bomba80": ("gzip", BOMBA80),
    "/trunc": ("gzip", GZ_TEXTO[: len(GZ_TEXTO) // 2]),
    "/corrupto": ("gzip", GZ_TEXTO[:200] + bytes(b ^ 0x5A for b in GZ_TEXTO[200:264]) + GZ_TEXTO[264:]),
    "/foo": ("foo", JSON),
}


@pytest.fixture(scope="module")
def srv():
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _servir(self):
            if self.command == "POST":
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
            ce, cuerpo = RUTAS[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if ce:
                self.send_header("Content-Encoding", ce)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        do_GET = do_POST = _servir  # noqa: N815

        def log_message(self, *a):
            pass

    class S(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *a):              # el cliente cortó a propósito al pasar el tope
            pass
    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()
    s.server_close()


def _req(cliente, monkeypatch, **kw):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    made = _http.make_requester(**kw)
    assert made and made[0] == cliente
    return made[1]


# ---- make_requester (sin stream) -------------------------------------------------------------------------------------
@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("metodo", ["GET", "POST"])
def test_requester_bomba_gzip_da_body_too_large(srv, monkeypatch, cliente, metodo):
    r = _req(cliente, monkeypatch, max_body_bytes=4 * MB)
    with pytest.raises(_http.BodyTooLargeError) as e:
        r(metodo, srv + "/bomba", timeout=30, body=b"{}" if metodo == "POST" else None, content_type="application/json")
    assert e.value.limit == 4 * MB


@pytest.mark.parametrize("cliente", CLIENTES)
def test_requester_por_defecto_corta_la_bomba(srv, monkeypatch, cliente):
    with pytest.raises(_http.BodyTooLargeError) as e:
        _req(cliente, monkeypatch)("GET", srv + "/bomba80", timeout=60)
    assert e.value.limit == 64 * MB


@pytest.mark.parametrize("cliente", CLIENTES)
def test_requester_tope_bajo_el_defecto_y_none_quita_el_tope(srv, monkeypatch, cliente):
    assert len(_req(cliente, monkeypatch)("GET", srv + "/bomba", timeout=30).content) == 40 * MB
    assert len(_req(cliente, monkeypatch, max_body_bytes=None)("GET", srv + "/bomba80", timeout=60).content) == 80 * MB


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/json", "/gz"])
def test_requester_cuerpo_normal_bajo_el_tope_igual_que_antes(srv, monkeypatch, cliente, ruta):
    r = _req(cliente, monkeypatch)
    for metodo in ("GET", "POST"):
        resp = r(metodo, srv + ruta, timeout=10, body=b"{}" if metodo == "POST" else None)
        assert resp.status_code == 200 and resp.content == JSON and json.loads(resp.text)["r"]["estado"] == "VIGENTE"


@pytest.mark.parametrize("cliente", CLIENTES)
def test_requester_tras_cortar_sigue_sirviendo(srv, monkeypatch, cliente):
    r = _req(cliente, monkeypatch, max_body_bytes=len(JSON) - 1)
    for _ in range(2):
        with pytest.raises(_http.BodyTooLargeError):
            r("GET", srv + "/json", timeout=10)
    assert _req(cliente, monkeypatch)("GET", srv + "/json", timeout=10).content == JSON


@pytest.mark.parametrize("cliente", CLIENTES)
def test_requester_gzip_truncado_es_content_decoding_error(srv, monkeypatch, cliente):
    with pytest.raises(_http.ContentDecodingError, match="truncado"):
        _req(cliente, monkeypatch)("GET", srv + "/trunc", timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/corrupto", "/foo"])
@pytest.mark.parametrize("metodo", ["GET", "POST"])
def test_requester_gzip_corrupto_y_encoding_desconocido(srv, monkeypatch, cliente, ruta, metodo):
    with pytest.raises(_http.ContentDecodingError):
        _req(cliente, monkeypatch)(metodo, srv + ruta, timeout=10, body=b"{}" if metodo == "POST" else None)


def test_requester_httpx_sin_modo_estricto_es_lo_de_antes(srv, monkeypatch):
    r = _req("httpx", monkeypatch, strict_decoding=False, max_body_bytes=None)
    assert r("GET", srv + "/foo", timeout=10).content == JSON        # bytes tal cual, sin error


@pytest.mark.parametrize("malo", [0, -1, True, 1.5, "64"])
def test_requester_un_tope_sin_sentido_es_value_error(malo):
    with pytest.raises(ValueError):
        _http.make_requester(max_body_bytes=malo)


@pytest.mark.parametrize("cliente", CLIENTES)
def test_requester_con_stream_no_aplica_el_tope(srv, monkeypatch, cliente):
    r = _req(cliente, monkeypatch, stream=True, max_body_bytes=1024)
    resp = r("GET", srv + "/json", timeout=10)
    try:
        assert b"".join(_http.iter_body(resp)) == JSON                # lo acota quien consume (download, robots...)
    finally:
        _http.close_response(resp)


# ---- Config -> transporte directo / pool -------------------------------------------------------------------------
def _receta():
    from talos.recipe import Field, Recipe, Transport
    return Recipe(name="r", fields=[Field(name="estado", optional=False)],
                  transport=Transport(method="GET", url="URL/json", kind="json", map={"estado": ["r", "estado"]}))


@pytest.mark.parametrize("cliente", CLIENTES)
def test_replay_transport_con_config_tope_y_sin_tope(srv, monkeypatch, cliente):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    from talos.transport import replay_transport
    rec = _receta()
    rec.transport.url = srv + "/json"
    ok = replay_transport(rec, "1", timeout=10)
    assert ok.ok and ok.data == {"estado": "VIGENTE"}
    bajo = replay_transport(rec, "1", timeout=10, **_http.body_options(Config(http_max_body_mb=0.001)))
    assert not bajo.ok and "tope" in bajo.error and bajo.url.endswith("/json")
    rec.transport.url = srv + "/bomba80"
    por_defecto = replay_transport(rec, "1", timeout=60)              # 80 MiB > 64 MiB: sin Config ya hay tope
    assert not por_defecto.ok and "tope" in por_defecto.error
    sin = replay_transport(rec, "1", timeout=60, **_http.body_options(Config(http_max_body_mb=None)))
    assert not sin.ok and "tope" not in sin.error and "json" in sin.error      # llegó entero: falla porque no es JSON
    rec.transport.url = srv + "/foo"
    estricto = replay_transport(rec, "1", timeout=10)
    assert not estricto.ok and estricto.error.startswith("transport:")


def test_el_runner_pasa_el_tope_de_la_config_al_transporte(monkeypatch):
    from talos import transport as TR
    from talos.runner import RecipeRunner
    vistos: list = []
    monkeypatch.setattr(TR, "replay_transport", lambda *a, **k: vistos.append(k) or None)
    for cfg in (Config(), Config(http_max_body_mb=3, http_strict_decoding=False), Config(http_max_body_mb=None)):
        RecipeRunner(SimpleNamespace(config=cfg))._try_transport(_receta(), "1", {})
    assert "max_body_bytes" not in vistos[0] and "strict_decoding" not in vistos[0]       # por defecto: llamada idéntica
    assert vistos[1]["max_body_bytes"] == 3 * MB and vistos[1]["strict_decoding"] is False
    assert vistos[2]["max_body_bytes"] is None


def test_replay_transport_pasa_los_parametros_a_make_requester_solo_si_no_son_los_de_siempre(monkeypatch):
    from talos import transport as TR
    vistos: list = []
    monkeypatch.setattr(TR, "make_requester", lambda *a, **k: vistos.append(k))
    TR.replay_transport(_receta(), "1")
    TR.replay_transport(_receta(), "1", max_body_bytes=None, strict_decoding=False)
    assert "max_body_bytes" not in vistos[0] and "strict_decoding" not in vistos[0]
    assert vistos[1] == {"proxy": None, "max_body_bytes": None, "strict_decoding": False}


def test_el_pool_construye_su_requester_con_el_tope_de_la_config(monkeypatch):
    from talos import http as H
    from talos.pool import RecipeBatchRunner
    vistos: list = []
    monkeypatch.setattr(H, "make_requester", lambda *a, **k: vistos.append(k) or ("x", None))
    for cfg in (Config(), Config(http_max_body_mb=2, http_strict_decoding=False)):
        RecipeBatchRunner(SimpleNamespace(config=cfg))._egress()
    assert vistos[0] == {"proxy": None}
    assert vistos[1] == {"proxy": None, "max_body_bytes": 2 * MB, "strict_decoding": False}


# ---- make_async_fetcher -------------------------------------------------------------------------------------------
def _correr(coro_fn):
    pytest.importorskip("curl_cffi")
    from talos.aio import aclose_http

    async def main():
        try:
            return await coro_fn()
        finally:
            await aclose_http()
    return asyncio.run(main())


def _aget(monkeypatch, **kw):
    pytest.importorskip("curl_cffi")
    from talos.aio import make_async_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    made = make_async_fetcher(**kw)
    if made is None:
        pytest.skip("sin vía async en este curl_cffi")
    return made[1]


def test_async_bomba_gzip_da_body_too_large(srv, monkeypatch):
    aget = _aget(monkeypatch, max_body_bytes=4 * MB)

    async def f():
        with pytest.raises(_http.BodyTooLargeError) as e:
            await aget(srv + "/bomba", timeout=30)
        return e.value.limit
    assert _correr(f) == 4 * MB


def test_async_por_defecto_hay_tope_y_none_lo_quita(srv, monkeypatch):
    por_defecto, sin = _aget(monkeypatch), _aget(monkeypatch, max_body_bytes=None)

    async def f():
        assert len((await por_defecto(srv + "/bomba", timeout=30)).content) == 40 * MB     # cabe en 64 MiB
        with pytest.raises(_http.BodyTooLargeError) as e:
            await por_defecto(srv + "/bomba80", timeout=60)
        assert e.value.limit == 64 * MB
        assert len((await sin(srv + "/bomba80", timeout=60)).content) == 80 * MB
    _correr(f)


def test_async_cuerpo_normal_igual_que_antes_y_sigue_sirviendo_tras_cortar(srv, monkeypatch):
    chico, normal = _aget(monkeypatch, max_body_bytes=len(JSON) - 1), _aget(monkeypatch)

    async def f():
        for _ in range(2):
            with pytest.raises(_http.BodyTooLargeError):
                await chico(srv + "/json", timeout=10)
        for ruta in ("/json", "/gz"):
            r = await normal(srv + ruta, timeout=10)
            assert r.status_code == 200 and r.content == JSON
    _correr(f)


@pytest.mark.parametrize("ruta", ["/corrupto", "/foo"])
def test_async_gzip_corrupto_y_encoding_desconocido(srv, monkeypatch, ruta):
    aget = _aget(monkeypatch)

    async def f():
        with pytest.raises(_http.ContentDecodingError):
            await aget(srv + ruta, timeout=10)
    _correr(f)


def test_async_gzip_truncado_con_curl_es_content_decoding_error(srv, monkeypatch):
    aget = _aget(monkeypatch)

    async def f():
        with pytest.raises(_http.ContentDecodingError):
            await aget(srv + "/trunc", timeout=10)
    _correr(f)


def test_async_sin_modo_estricto_ni_tope_es_lo_de_antes(srv, monkeypatch):
    aget = _aget(monkeypatch, max_body_bytes=None, strict_decoding=False)

    async def f():
        r = await aget(srv + "/bomba", timeout=30)
        assert len(r.content) == 40 * MB
    _correr(f)


def test_async_con_la_guarda_ssrf_tambien_hay_tope(srv, monkeypatch):
    aget = _aget(monkeypatch, max_body_bytes=4 * MB, block_private=True, allow_hosts=["127.0.0.1"])

    async def f():
        with pytest.raises(_http.BodyTooLargeError):
            await aget(srv + "/bomba", timeout=30)
    _correr(f)


@pytest.mark.parametrize("malo", [0, -1, True, 1.5, "64"])
def test_async_un_tope_sin_sentido_es_value_error(malo):
    from talos.aio import make_async_fetcher
    with pytest.raises(ValueError):
        make_async_fetcher(max_body_bytes=malo)


def test_async_acepta_los_kwargs_de_body_options(srv, monkeypatch):
    aget = _aget(monkeypatch, **_http.body_options(Config(http_max_body_mb=0.001)))

    async def f():
        with pytest.raises(_http.BodyTooLargeError) as e:
            await aget(srv + "/json", timeout=10)
        assert e.value.limit == 1048
    _correr(f)
