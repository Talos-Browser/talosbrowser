"""Revisión hostil de la migración del TSC1D (un ``TSC1D`` no abre por defecto; la migración explícita) y de httpx con brotli < 1.2.

Lo que se encontró y queda cubierto aquí:

* ``iter_body`` con httpx (descargas, ``robots.txt``, sitemaps, TSA) dejaba descomprimir a httpx, que infla cada
  trozo de red de UNA vez con cualquier ``brotli`` (también ≥ 1.2): una bomba br de ~200 bytes llegaba entera a la
  memoria antes de que quien lee mirara su tope. Ahora lee crudo y descomprime con la cadena de Talos, por trozos.
  Con estricto, además, un gzip truncado da ``ContentDecodingError`` también en streaming (lo que ``docs/opciones.md``
  ya prometía para los dos clientes).
* Con el brotli viejo, el paso de un byte daba una pieza por byte y la lista del cuerpo pesaba ~120 veces lo
  leído: ahora la salida se junta hasta 64 KiB antes de entregarla (el tope se sigue mirando tras cada pieza).
* En streaming sin estricto, httpx seguía anunciando ``br`` con el brotli viejo.
* ``migrate_v1`` ataba a la carpeta equivocada: con un nombre que Windows confunde (``Cuenta``/``cuenta``), a
  través de un enlace o una unión, o en la carpeta de paso de ``run_concurrent`` (``<carpeta>.tmp-<pid>``). Y
  ``SessionHost.migrate_dpapi_v1`` ataba el almacén de la otra cuenta cuando la carpeta era la de ella.

Servidores en 127.0.0.1 con puerto libre; sin Chromium. Lo de DPAPI se omite fuera de Windows."""
from __future__ import annotations

import gzip
import os
import threading
import tracemalloc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import http as _http
from talos import session_cookies as S

MB = 1 << 20
SECRETO = "cookie-sintetica-r7-NO-DEBE-FILTRARSE-9c2f"
_ENV = "TALOS_DPAPI_REJECT_V1"
solo_windows = pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")


# ==== httpx ======================================================================================================
def _br():
    return pytest.importorskip("brotli")


def _br_ceros(n_mb):
    brotli = _br()
    c = brotli.Compressor(quality=5, lgwin=24)
    bloque = bytes(MB)
    return b"".join([c.process(bloque) for _ in range(n_mb)] + [c.finish()])


HTML = b"<html><body><p>" + b"hola mundo " * 20000 + b"</p></body></html>"


@pytest.fixture
def srv():
    pytest.importorskip("httpx")
    rutas: dict = {}
    vistos: list = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            vistos.append(self.headers.get("Accept-Encoding"))
            cuerpo, codif = rutas[self.path]       # la codificación va aunque no se haya pedido (servidor hostil)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            if codif:
                self.send_header("Content-Encoding", codif)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    class Srv(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, *a):
            pass
    s = Srv(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_address[1]}", rutas, vistos
    s.shutdown()
    s.server_close()


def _requester(monkeypatch, **kw):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    made = _http.make_requester(stream=True, **kw)
    assert made and made[0] == "httpx"
    return made[1]


def _leer_hasta(req, url, corte=None):
    """Lo que entrega ``iter_body`` (como :mod:`talos.download`: corta al pasar ``corte``), la pieza mayor y el pico."""
    tracemalloc.start()
    try:
        resp = req("GET", url, timeout=30)
        piezas, n = [], 0
        try:
            for t in _http.iter_body(resp, 65536):
                piezas.append(len(t))
                n += len(t)
                if corte is not None and n > corte:
                    break
        finally:
            _http.close_response(resp)
        return n, max(piezas or [0]), tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("estricto", [True, False])
def test_iter_body_httpx_no_infla_la_bomba_br_de_un_trozo(srv, monkeypatch, estricto):
    """Antes: pico de 384 MiB por una bomba de 128 MiB en ~120 bytes (httpx la inflaba entera en un trozo), aunque
    quien lee cortaba en 1 MiB. Con cualquier brotli: el de este entorno es ≥ 1.2."""
    base, rutas, _ = srv
    rutas["/bomba"] = (_br_ceros(128), "br")
    n, mayor, pico = _leer_hasta(_requester(monkeypatch, strict_decoding=estricto), base + "/bomba", corte=MB)
    assert n > MB and mayor <= 256 << 10, f"pieza de {mayor / MB:.1f} MiB"    # output_buffer_limit va por bloques
    assert pico <= 24 * MB, f"pico {pico / MB:.0f} MiB (la bomba entera son 128)"


def test_la_descarga_httpx_corta_la_bomba_br_sin_inflarla(srv, monkeypatch, tmp_path):
    from talos.cookiesession import TalosSession
    from talos.download import download
    base, rutas, _ = srv
    rutas["/bomba.bin"] = (_br_ceros(128), "br")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    tracemalloc.start()
    try:
        res = download(TalosSession(), base + "/bomba.bin", tmp_path, max_bytes=MB,
                       accept_types=("application/octet-stream",))
        pico = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert not res.ok and res.reason == "too_large"
    assert pico <= 24 * MB, f"pico {pico / MB:.0f} MiB"


@pytest.mark.parametrize("codif", ["gzip", "br", "zstd", "deflate", None])
@pytest.mark.parametrize("estricto", [True, False])
def test_iter_body_httpx_entrega_igual_un_cuerpo_valido(srv, monkeypatch, codif, estricto):
    import zlib
    base, rutas, _ = srv
    if codif == "br":
        cuerpo = _br().compress(HTML)
    elif codif == "zstd":
        if _http._backend_zstd() is None:
            pytest.skip("sin backend zstd")
        # Aunque httpx no sepa zstd (3.14+ sin zstandard: solo compression.zstd), lo descomprime la cadena de Talos
        nombre, mod = _http._backend_zstd()
        cuerpo = mod.compress(HTML) if nombre == "std" else mod.ZstdCompressor().compress(HTML)
    elif codif == "gzip":
        cuerpo = gzip.compress(HTML)
    elif codif == "deflate":
        cuerpo = zlib.compress(HTML)
    else:
        cuerpo = HTML
    rutas["/x"] = (cuerpo, codif)
    resp = _requester(monkeypatch, strict_decoding=estricto)("GET", base + "/x", timeout=10)
    try:
        assert b"".join(_http.iter_body(resp)) == HTML
    finally:
        _http.close_response(resp)


def test_iter_body_httpx_estricto_no_entrega_un_gzip_truncado(srv, monkeypatch):
    """``docs/opciones.md``: con estricto, un gzip truncado da ``ContentDecodingError`` con los dos clientes, también
    en streaming. Con httpx, ``iter_body`` lo entregaba a medias. Sin estricto, como antes (lo de httpx)."""
    base, rutas, _ = srv
    rutas["/t"] = (gzip.compress(HTML)[:-20], "gzip")         # sin la cola (CRC + largo) ni el final del flujo
    resp = _requester(monkeypatch)("GET", base + "/t", timeout=10)
    try:
        with pytest.raises(_http.ContentDecodingError, match="truncado"):
            b"".join(_http.iter_body(resp))
    finally:
        _http.close_response(resp)
    resp = _requester(monkeypatch, strict_decoding=False)("GET", base + "/t", timeout=10)
    try:
        parcial = b"".join(_http.iter_body(resp))
    finally:
        _http.close_response(resp)
    assert HTML.startswith(parcial) and len(parcial) > len(HTML) // 2


class _BrotliSinLimite:
    """Un ``brotli`` < 1.2 (``process`` sin ``output_buffer_limit``) sobre el real."""
    error = None

    class Decompressor:
        def __init__(self):
            self.d = _br().Decompressor()

        def process(self, data):
            return self.d.process(data)

        def is_finished(self):
            return self.d.is_finished()


@pytest.fixture
def viejo(monkeypatch):
    _BrotliSinLimite.error = _br().error
    monkeypatch.setattr(_http, "_modulo_brotli", lambda: _BrotliSinLimite)
    monkeypatch.setattr(_http, "_AVISO_BROTLI_VIEJO", [False])
    return _BrotliSinLimite


def test_en_streaming_sin_estricto_tampoco_se_anuncia_br_con_brotli_viejo(srv, viejo, monkeypatch):
    base, rutas, vistos = srv
    rutas["/x"] = (HTML, None)
    resp = _requester(monkeypatch, strict_decoding=False)("GET", base + "/x", timeout=10)
    _http.close_response(resp)
    assert vistos[-1] and "br" not in [x.strip() for x in vistos[-1].split(",")]


@pytest.mark.parametrize("propio", [[("ACCEPT-ENCODING", "br")], {"Accept-encoding": "br"}])
def test_el_accept_encoding_propio_en_lista_o_en_otra_capitalizacion_se_respeta(srv, viejo, monkeypatch, propio):
    base, rutas, vistos = srv
    rutas["/x"] = (_br().compress(HTML), "br")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    r = _http.make_requester()[1]("GET", base + "/x", timeout=10, headers=propio)
    assert vistos[-1] == "br" and r.content == HTML


def test_brotli_viejo_junta_la_salida_de_cada_byte(viejo):
    """Antes una pieza por byte de entrada: 1 MiB al azar daba ~10⁶ piezas."""
    cuerpo = _br().compress(os.urandom(MB), quality=1)
    d = _http._DecoBrotli("br", viejo, True)
    piezas = [p for i in range(0, len(cuerpo), 65536) for p in d.decode(cuerpo[i:i + 65536])]
    assert b"".join(piezas) and sum(map(len, piezas)) == MB
    assert len(piezas) <= 2 * (len(cuerpo) // 65536 + 1), f"{len(piezas)} piezas"


def test_brotli_viejo_el_cuerpo_no_pesa_mas_que_lo_leido(srv, viejo, monkeypatch):
    """Medido antes del arreglo: pico de 493 MiB por un br de 4 MiB al azar con tope de 8 MiB."""
    base, rutas, _ = srv
    claro = os.urandom(MB)                  # 1 MiB = 10⁶ pasos de un byte bajo tracemalloc (~6 s sin carga)
    rutas["/azar"] = (_br().compress(claro, quality=1), "br")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    get = _http.make_fetcher(max_body_bytes=8 * MB)[1]
    tracemalloc.start()
    try:
        # El ``timeout`` de ``make_fetcher`` es un tope TOTAL por salto, con el tiempo de decodificar incluido
        # (diseño: ``_request_con_tope``). Con 60 s, una suite en paralelo (CPU repartida) lo agotaba y daba
        # ``httpx.ReadTimeout``: aquí se mide MEMORIA, no el plazo, así que el tope va holgado.
        r = get(base + "/azar", timeout=900)
        pico = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert r.content == claro
    assert pico <= 8 * MB, f"pico {pico / MB:.0f} MiB por un cuerpo de 1"


@pytest.mark.parametrize("codif", ["br, br", "gzip, br", "br, gzip"])
def test_brotli_viejo_codificaciones_anidadas_respetan_el_tope(srv, viejo, monkeypatch, codif):
    """El tope se mira tras cada pieza también con dos capas (la de fuera da ≤ 16 MiB por byte a la de dentro)."""
    brotli = _br()
    base, rutas, _ = srv
    # «a, b»: se aplicó a y después b (RFC 9110 §8.4); lo de dentro se infla a 64 MiB
    cuerpo = {"br, br": lambda: brotli.compress(_br_ceros(64)),
              "gzip, br": lambda: brotli.compress(gzip.compress(bytes(64 * MB))),
              "br, gzip": lambda: gzip.compress(_br_ceros(64))}[codif]()
    rutas["/n"] = (cuerpo, codif)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    get = _http.make_fetcher(max_body_bytes=MB)[1]
    tracemalloc.start()
    try:
        with pytest.raises(_http.BodyTooLargeError):
            get(base + "/n", timeout=60)
        pico = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert pico <= 48 * MB, f"pico {pico / MB:.0f} MiB (lo de dentro son 64)"


# ==== la migración ata solo a la carpeta propia ===================================================================
_ENTROPIA_V1 = b"TalosBrowser/session-cookies/v1"


@pytest.fixture
def _sin_entorno(monkeypatch):
    from talos import seal as SEAL
    monkeypatch.delenv(_ENV, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)


def _a_v1(raw: bytes, *, purpose: str, context: str) -> bytes:
    return b"TSC1D" + S._dpapi(S._unseal(raw, purpose=purpose, context=context), protect=True, entropy=_ENTROPIA_V1)


def _rec():
    return [{"cookie": {"name": "sesion", "value": SECRETO, "domain": "127.0.0.1", "path": "/", "expires": -1,
                        "httpOnly": True, "secure": False, "sameSite": "Lax"}, "seen_at": S._now()}]


def _sesion_v1(prof):
    prof.mkdir(parents=True, exist_ok=True)
    S.write_records(prof, _rec())
    raw = _a_v1((prof / S.SESSION_FILE).read_bytes(), purpose="session-cookies", context=prof.name)
    (prof / S.SESSION_FILE).write_bytes(raw)
    return raw


def _union(enlace, destino):
    """Una unión (junction) de Windows, que no pide privilegios; si no se puede, la prueba se omite."""
    try:
        import _winapi
        _winapi.CreateJunction(str(destino), str(enlace))
    except (ImportError, AttributeError, OSError) as exc:
        pytest.skip(f"no se pudo crear la unión ({type(exc).__name__})")


@solo_windows
def test_migrate_v1_no_ata_con_un_nombre_que_windows_confunde(tmp_path, _sin_entorno):
    """Antes subía ``ValueError`` y la migración de las demás no se hacía (la CLI terminaba con la traza)."""
    base = tmp_path / "perfiles"
    raw = _sesion_v1(base / "cuenta")
    _sesion_v1(base / "luis")
    informe = S.migrate_v1(base, ["Cuenta", "luis"])  # «Cuenta» es otra identidad; Windows la confunde con «cuenta»
    assert informe["Cuenta"].startswith("error: ") and SECRETO not in informe["Cuenta"]
    assert informe["luis"] == "atado"
    assert (base / "cuenta" / S.SESSION_FILE).read_bytes() == raw          # sin tocar: sigue siendo de «cuenta»
    assert S.migrate_v1(base, ["cuenta"]) == {"cuenta": "atado"}
    assert S.read_records(base / "cuenta")[0]["cookie"]["value"] == SECRETO


@solo_windows
def test_migrate_v1_no_ata_a_traves_de_una_union(tmp_path, _sin_entorno):
    """«alias» → «cuenta». El navegador resuelve el enlace (``profile_path``): las dos identidades leen la carpeta
    «cuenta» con ese contexto. Antes ``migrate_v1()`` recorría «alias» primero y ataba la sesión de «cuenta» a «alias»:
    ya no la abría nadie."""
    base = tmp_path / "perfiles"
    _sesion_v1(base / "cuenta")
    _union(base / "alias", base / "cuenta")
    informe = S.migrate_v1(base)
    assert informe["alias"].startswith("error: enlace") and informe["cuenta"] == "atado"
    assert S.read_records(base / "cuenta")[0]["cookie"]["value"] == SECRETO
    with pytest.raises(S.SessionFileError):
        S.read_records(base / "alias")                 # la de «cuenta» no abre como «alias»


@solo_windows
def test_migrate_v1_no_ata_un_archivo_de_sesion_enlazado(tmp_path, _sin_entorno):
    base = tmp_path / "perfiles"
    raw = _sesion_v1(base / "cuenta")
    (base / "otra").mkdir()
    try:
        os.symlink(base / "cuenta" / S.SESSION_FILE, base / "otra" / S.SESSION_FILE)
    except OSError as exc:
        pytest.skip(f"sin permiso para enlaces simbólicos ({type(exc).__name__})")
    informe = S.migrate_v1(base, ["otra"])
    assert informe["otra"].startswith("error: enlace")
    assert (base / "cuenta" / S.SESSION_FILE).read_bytes() == raw
    assert os.path.islink(base / "otra" / S.SESSION_FILE)


@solo_windows
def test_migrate_v1_no_recorre_la_siembra_de_run_concurrent(tmp_path, _sin_entorno):
    base = tmp_path / "perfiles"
    _sesion_v1(base / "ana")
    antes = _sesion_v1(base / "ana#w1.tmp-4242")
    entradas = sorted(p.name for p in (base / "ana#w1.tmp-4242").iterdir())
    assert S.migrate_v1(base) == {"ana": "atado"}
    assert (base / "ana#w1.tmp-4242" / S.SESSION_FILE).read_bytes() == antes
    assert sorted(p.name for p in (base / "ana#w1.tmp-4242").iterdir()) == entradas     # ni un candado dentro


def test_es_enlace(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "f").write_bytes(b"x")
    assert not S._es_enlace(tmp_path / "a") and not S._es_enlace(tmp_path / "f")
    assert not S._es_enlace(tmp_path / "no-existe")
    if os.name == "nt":
        _union(tmp_path / "u", tmp_path / "a")
        assert S._es_enlace(tmp_path / "u") and (tmp_path / "u").is_dir()
    try:
        os.symlink(tmp_path / "f", tmp_path / "l")
    except OSError:
        pytest.skip("sin permiso para enlaces simbólicos")
    assert S._es_enlace(tmp_path / "l")


@solo_windows
def test_el_aviso_del_tsc1d_sale_una_vez_con_hilos_y_sin_rutas(tmp_path, _sin_entorno, monkeypatch, caplog):
    import logging
    monkeypatch.setattr(S, "_V1_AVISADO", False)
    raw = _sesion_v1(tmp_path / "cuenta")
    listos = threading.Barrier(8)
    errores: list = []

    def leer():
        listos.wait()
        try:
            S._unseal(raw, context="cuenta")
        except S.SessionFileError as exc:
            errores.append(str(exc))
    with caplog.at_level(logging.WARNING, logger="talos"):
        hilos = [threading.Thread(target=leer) for _ in range(8)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(30)
    avisos = [r.getMessage() for r in caplog.records if "se rechazó un archivo DPAPI" in r.getMessage()]
    assert len(errores) == 8 and len(avisos) == 1
    assert str(tmp_path) not in avisos[0] and SECRETO not in avisos[0] and str(tmp_path) not in errores[0]


@solo_windows
def test_el_almacen_de_otra_cuenta_que_windows_confunde_no_se_ata(tmp_path, _sin_entorno):
    from talos.account import AccountSnapshot, _AccountStore
    mia = _AccountStore(tmp_path / "Cuenta", "Cuenta")
    mia.transact(lambda cur: AccountSnapshot(records=({"name": "sid", "value": SECRETO, "domain": "127.0.0.1",
                                                        "path": "/", "expires": -1},), rev=3, epoch=1))
    raw = _a_v1(mia.path.read_bytes(), purpose="account", context="Cuenta")
    mia.path.write_bytes(raw)
    otra = _AccountStore(tmp_path / "cuenta", "cuenta")             # misma carpeta en Windows
    estado = otra.migrar_v1()
    assert estado.startswith("error: ") and SECRETO not in estado
    assert mia.path.read_bytes() == raw
    assert mia.migrar_v1() == "atado" and mia.read().rev == 3
