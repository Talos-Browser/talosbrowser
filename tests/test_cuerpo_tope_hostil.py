"""Cuerpos HTTP hostiles en el egreso sin navegador (``talos.http.make_fetcher``).

1. Tope de cuerpo (``max_body_bytes``, ``Config.http_max_body_mb``, 64 MiB por defecto): se corta al LEER, ya
   descomprimido, y pasarlo da ``BodyTooLargeError``; nunca un cuerpo cortado tomado por bueno (RN-02).
2. gzip/deflate truncado (``strict_decoding``, ``Config.http_strict_decoding``): httpx daba un 200 con el cuerpo a
   medias; ahora ``ContentDecodingError``. Con curl_cffi también (ahora: libcurl no descomprime, lo hace Python).
3. ``Content-Encoding`` desconocido: curl_cffi fallaba y httpx entregaba los bytes crudos como texto; ahora los dos
   dan ``ContentDecodingError``. ``identity`` y la ausencia de cabecera siguen igual.
Servidores locales en 127.0.0.1 con puerto libre; cada caso con los dos clientes."""
import gzip
import random
import threading
import tracemalloc
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import http as _http
from talos.config import Config

CLIENTES = ["curl_cffi", "httpx"]
HTML = b"<html><body><p>" + b"hola mundo " * 5000 + b"</p></body></html>"
_rnd = random.Random(7)
TEXTO = " ".join("".join(_rnd.choice("abcdefghij") for _ in range(_rnd.randint(2, 9)))
                 for _ in range(40000)).encode()                # poco comprimible: un gzip largo para cortarlo
GZ = gzip.compress(HTML)
GZ_TEXTO = gzip.compress(TEXTO)
DF = zlib.compress(HTML)
_c = zlib.compressobj(wbits=-15)
DF_CRUDO = _c.compress(HTML) + _c.flush()
MB = 1 << 20


def _corrupto(datos: bytes) -> bytes:
    medio = len(datos) // 2
    return datos[:medio] + bytes(b ^ 0x5A for b in datos[medio:medio + 64]) + datos[medio + 64:]


RUTAS: dict = {
    "/gz": ("gzip", GZ),
    "/gz-trunc": ("gzip", GZ_TEXTO[: len(GZ_TEXTO) // 2]),
    "/gz-sin-cola": ("gzip", GZ[:-8]),
    "/df-trunc": ("deflate", DF[: len(DF) // 2]),
    "/df-crudo-trunc": ("deflate", DF_CRUDO[: len(DF_CRUDO) // 2]),
    "/df": ("deflate", DF),
    "/df-crudo": ("deflate", DF_CRUDO),
    "/gz-corrupto": ("gzip", _corrupto(GZ_TEXTO)),
    "/foo": ("foo", HTML),
    "/br-sin-decoder": ("br", HTML),
    "/identity": ("identity", HTML),
    "/sin": (None, HTML),
    "/x-gzip": ("x-gzip", GZ),
    "/mayus": ("GZIP", GZ),
    "/gz-ceros": ("gzip", GZ + b"\x00\x00\x00\x00"),
    "/gz-2": ("gzip", gzip.compress(HTML[:30000]) + gzip.compress(HTML[30000:])),
    "/gz-2-trunc": ("gzip", gzip.compress(HTML[:30000]) + gzip.compress(TEXTO)[:5000]),
    "/vacio-gz": ("gzip", b""),
    "/chico": (None, b"ok"),
}


@pytest.fixture(scope="module")
def srv():
    extra: dict = {}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            if self.path.startswith("/redir"):
                self.send_response(302)
                self.send_header("Location", "/gz")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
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

        def handle_error(self, *a):              # el cliente cortó a propósito al pasar el tope
            pass
    s = S(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"
    yield base, extra
    s.shutdown()
    s.server_close()


def _get(cliente, monkeypatch, **kw):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    made = _http.make_fetcher(**kw)
    assert made and made[0] == cliente
    return made[1]


# ---- 1. tope de cuerpo ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cliente", CLIENTES)
def test_bomba_gzip_se_corta_al_leer_sin_inflarse_en_memoria(srv, monkeypatch, cliente):
    base, extra = srv
    extra["/bomba40"] = ("gzip", gzip.compress(b"a" * (40 * MB)))
    get = _get(cliente, monkeypatch, max_body_bytes=4 * MB)
    tracemalloc.start()
    try:
        with pytest.raises(_http.BodyTooLargeError) as e:
            get(base + "/bomba40", timeout=30)
        _, pico = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert e.value.limit == 4 * MB and "4 MiB" in str(e.value)
    assert pico < 12 * MB, f"pico de {pico / MB:.1f} MiB con un tope de 4 MiB (sin el arreglo: >40 MiB)"


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/identity", "/gz"])
def test_el_tope_es_inclusivo_y_cuenta_lo_descomprimido(srv, monkeypatch, cliente, ruta):
    base, _ = srv
    assert _get(cliente, monkeypatch, max_body_bytes=len(HTML))(base + ruta, timeout=10).content == HTML
    with pytest.raises(_http.BodyTooLargeError):
        _get(cliente, monkeypatch, max_body_bytes=len(HTML) - 1)(base + ruta, timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
def test_por_defecto_cabe_un_cuerpo_grande_legitimo_y_none_quita_el_tope(srv, monkeypatch, cliente):
    base, extra = srv
    extra["/grande"] = ("gzip", gzip.compress(b"b" * (20 * MB)))
    assert len(_get(cliente, monkeypatch)(base + "/grande", timeout=30).content) == 20 * MB
    assert len(_get(cliente, monkeypatch, max_body_bytes=None)(base + "/grande", timeout=30).content) == 20 * MB


@pytest.mark.parametrize("cliente", CLIENTES)
def test_tras_cortar_un_cuerpo_el_fetcher_sigue_sirviendo(srv, monkeypatch, cliente):
    base, _ = srv
    get = _get(cliente, monkeypatch, max_body_bytes=len(HTML) - 1)
    for _ in range(2):
        with pytest.raises(_http.BodyTooLargeError):
            get(base + "/sin", timeout=10)
    assert get(base + "/chico", timeout=10).content == b"ok"     # misma conexión del pool: se descartó la cortada


@pytest.mark.parametrize("cliente", CLIENTES)
def test_redireccion_y_cuerpo_vacio_con_gzip_siguen_igual(srv, monkeypatch, cliente):
    base, _ = srv
    get = _get(cliente, monkeypatch)
    r = get(base + "/redir", timeout=10)
    assert r.status_code == 200 and r.content == HTML and len(r.talos.urls) == 2
    assert get(base + "/vacio-gz", timeout=10).content == b""


@pytest.mark.parametrize("cliente", CLIENTES)
def test_sin_plazo_numerico_tambien_hay_tope(srv, monkeypatch, cliente):
    base, _ = srv
    with pytest.raises(_http.BodyTooLargeError):
        _get(cliente, monkeypatch, max_body_bytes=1024)(base + "/gz", timeout=None)


@pytest.mark.parametrize("malo", [0, -1, True, 1.5, "64"])
def test_un_tope_sin_sentido_es_value_error(malo):
    with pytest.raises(ValueError):
        _http.make_fetcher(max_body_bytes=malo)


# ---- 2. gzip/deflate truncado ------------------------------------------------------------------------------------
@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/gz-trunc", "/df-trunc", "/df-crudo-trunc"])
def test_un_cuerpo_comprimido_truncado_no_se_entrega_a_medias(srv, monkeypatch, cliente, ruta):
    base, _ = srv
    with pytest.raises(_http.ContentDecodingError, match="truncado"):
        _get(cliente, monkeypatch)(base + ruta, timeout=10)


def test_httpx_un_gzip_sin_su_cola_tampoco_se_da_por_bueno(srv, monkeypatch):
    base, _ = srv
    with pytest.raises(_http.ContentDecodingError):
        _get("httpx", monkeypatch)(base + "/gz-sin-cola", timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
def test_gzip_de_varios_miembros_entero_o_error_nunca_el_primero_solo(srv, monkeypatch, cliente):
    base, _ = srv
    get = _get(cliente, monkeypatch)
    r = get(base + "/gz-2", timeout=10)
    assert r.content == HTML                           # httpx se quedaba con los primeros 30000 bytes
    with pytest.raises(_http.ContentDecodingError):
        get(base + "/gz-2-trunc", timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
def test_un_gzip_corrupto_es_content_decoding_error(srv, monkeypatch, cliente):
    base, _ = srv
    with pytest.raises(_http.ContentDecodingError):
        _get(cliente, monkeypatch)(base + "/gz-corrupto", timeout=10)


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/gz", "/df", "/df-crudo", "/identity", "/sin", "/x-gzip", "/mayus"])
def test_lo_legitimo_se_descomprime_igual(srv, monkeypatch, cliente, ruta):
    base, _ = srv
    r = _get(cliente, monkeypatch)(base + ruta, timeout=10)
    assert r.status_code == 200 and r.content == HTML and r.text == HTML.decode()


def test_httpx_ignora_los_ceros_tras_el_gzip_como_antes(srv, monkeypatch):
    base, _ = srv
    assert _get("httpx", monkeypatch)(base + "/gz-ceros", timeout=10).content == HTML


# ---- 3. Content-Encoding desconocido ---------------------------------------------------------------------------------
@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("ruta", ["/foo", "/br-sin-decoder"])
def test_content_encoding_desconocido_falla_igual_con_los_dos(srv, monkeypatch, cliente, ruta):
    if ruta == "/br-sin-decoder":
        if cliente == "httpx":
            from httpx._decoders import SUPPORTED_DECODERS
            if "br" in SUPPORTED_DECODERS:
                pytest.skip("httpx con brotli instalado: br no es desconocido")
    base, _ = srv
    with pytest.raises(_http.ContentDecodingError):
        _get(cliente, monkeypatch)(base + ruta, timeout=10)


# ---- volver a lo de antes ---------------------------------------------------------------------------------------------
def test_httpx_sin_modo_estricto_es_lo_de_antes(srv, monkeypatch):
    base, _ = srv
    get = _get("httpx", monkeypatch, strict_decoding=False)
    assert get(base + "/foo", timeout=10).content == HTML                    # crudo, como antes
    assert 0 < len(get(base + "/gz-trunc", timeout=10).content) < len(TEXTO)  # a medias, como antes
    assert get(base + "/gz-2", timeout=10).content == HTML[:30000]          # solo el primer miembro, como antes
    assert get(base + "/gz", timeout=10).content == HTML


def test_x_gzip_sin_modo_estricto_httpx_entrega_crudo_y_curl_lo_descomprime(srv, monkeypatch):
    """Lo que dice docs/GUIA.md de ``http_strict_decoding``: con ``False`` httpx deja los bytes de un ``x-gzip`` sin
    descomprimir (como antes) y curl_cffi los descomprime solo; con ``True`` (defecto) los dos entregan el HTML."""
    base, _ = srv
    assert _get("httpx", monkeypatch, strict_decoding=False)(base + "/x-gzip", timeout=10).content == GZ
    assert _get("httpx", monkeypatch, strict_decoding=True)(base + "/x-gzip", timeout=10).content == HTML
    assert _get("curl_cffi", monkeypatch, strict_decoding=False)(base + "/x-gzip", timeout=10).content == HTML


@pytest.mark.parametrize("tope", [None, 64 * MB])
def test_httpx_sin_modo_estricto_con_o_sin_tope_entrega_igual(srv, monkeypatch, tope):
    base, _ = srv
    get = _get("httpx", monkeypatch, strict_decoding=False, max_body_bytes=tope)
    assert get(base + "/df-crudo", timeout=10).content == HTML
    assert len(get(base + "/df-trunc", timeout=10).content) < len(HTML)


def test_curl_sin_modo_estricto_deja_el_error_de_curl(srv, monkeypatch):
    base, _ = srv
    get = _get("curl_cffi", monkeypatch, strict_decoding=False, max_body_bytes=None)
    with pytest.raises(Exception) as e:
        get(base + "/foo", timeout=10)
    assert not isinstance(e.value, _http.ContentDecodingError) and getattr(e.value, "code", None) == 61


# ---- Config ----------------------------------------------------------------------------------------------------------
def test_config_por_defecto_no_cambia_la_llamada_y_lo_otro_se_traduce():
    assert Config().http_max_body_mb == 64 and Config().http_strict_decoding is True
    assert _http.body_options(Config()) == {} and _http.body_options(object()) == {}
    assert _http.body_options(Config(http_max_body_mb=None)) == {"max_body_bytes": None}
    assert _http.body_options(Config(http_max_body_mb=0.5)) == {"max_body_bytes": MB // 2}
    assert _http.body_options(Config(http_strict_decoding=False)) == {"strict_decoding": False}
    from talos.runner import _cuerpo_http
    assert _cuerpo_http(Config(http_max_body_mb=2)) == {"max_body_bytes": 2 * MB}


@pytest.mark.parametrize("malo", [0, -3, True, "64"])
def test_config_rechaza_un_tope_sin_sentido(malo):
    with pytest.raises(ValueError, match="http_max_body_mb"):
        Config(http_max_body_mb=malo)


@pytest.mark.parametrize("cliente", CLIENTES)
@pytest.mark.parametrize("modulo", ["fastpath", "embedded"])
def test_fast_path_y_json_embebido_pasan_el_tope(srv, monkeypatch, cliente, modulo):
    pytest.importorskip(cliente)
    import importlib
    from talos.recipe import Field, Recipe, Step
    mod = importlib.import_module(f"talos.{modulo}")
    base, _ = srv
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    pedidos: list = []
    real = mod.make_fetcher

    def espia(*a, **kw):
        pedidos.append({k: kw[k] for k in ("max_body_bytes", "strict_decoding") if k in kw})
        return real(*a, **kw)
    monkeypatch.setattr(mod, "make_fetcher", espia)
    url = base + "/gz"
    rec = Recipe(name="r", start_url=url, fields=[Field(name="t", selector="p")], steps=[Step(action="goto", url=url)],
                 embedded={"map": {"t": ["ld", "x"]}})
    fn = mod.http_extract if modulo == "fastpath" else mod.embedded_extract
    fn(rec, "")
    res = fn(rec, "", max_body_bytes=1024, strict_decoding=False)
    assert pedidos[0] == {} and pedidos[1] == {"max_body_bytes": 1024, "strict_decoding": False}
    assert res is not None and res.ok is False and "tope" in (res.error or "")


def test_read_usa_body_options_de_la_config(monkeypatch):
    from talos import reader
    vistos: list = []

    def falso(*a, **kw):
        vistos.append(kw)
        return None
    monkeypatch.setattr(reader, "make_fetcher", falso)

    class T:
        config = Config(http_max_body_mb=3, http_strict_decoding=False)
    assert reader._read_http(T(), "http://127.0.0.1:9/", None, ("markdown",), main_content=True,
                             include_links=False, include_images=False, include_tags=None, exclude_tags=None,
                             evidence=False, max_chars=None, timeout=1) is None
    assert vistos and vistos[0]["max_body_bytes"] == 3 * MB and vistos[0]["strict_decoding"] is False
