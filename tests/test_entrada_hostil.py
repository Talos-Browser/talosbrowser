"""Datos no confiables que entran a Talos (receta ajena, página hostil).

1. Egreso HTTP con un esquema que no es la web. Con curl_cffi (el cliente por defecto) ``make_fetcher``,
   ``make_requester``, ``make_async_fetcher`` y ``download`` sin la guarda SSRF aceptaban cualquier esquema de libcurl:
   ``file:///...`` devolvía el archivo local con ``status_code == 0`` (y ``download`` lo copiaba con ``ok=True``), y
   ``gopher:``/``dict:``/``telnet:`` abrían una conexión TCP a cualquier puerto con bytes elegidos por la URL. httpx ya
   los rechazaba. Ahora el salto de curl solo va a http(s); ``any_scheme=True`` vuelve a lo de antes y la guarda
   (``block_private``) sigue dando su ``BlockedDestinationError``.
2. ``map_site`` recortaba a ``_MAX_BYTES`` DESPUÉS de que el cliente leyera y descomprimiera todo el cuerpo: un
   sitemap con ``Content-Encoding: gzip`` de unos KB inflaba cientos de MB en memoria. Ahora lee en streaming y corta.
"""
from __future__ import annotations

import asyncio
import http.server
import socket
import threading
from contextlib import contextmanager

import pytest

from talos.http import SchemeNotAllowedError, make_fetcher, make_requester

curl_cffi = pytest.importorskip("curl_cffi")

SECRETO = b"SECRETO-LOCAL-f5-71"


@pytest.fixture
def curl(monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")


@pytest.fixture
def secreto(tmp_path):
    p = tmp_path / "secreto.txt"
    p.write_bytes(SECRETO)
    return p


@contextmanager
def _web(cuerpo: bytes = b"<html><body>hola-f5</body></html>"):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


@contextmanager
def _escucha():
    """Un puerto TCP local que anota cada conexión que recibe (lo que mandaría ``gopher:``/``dict:``)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    conexiones: list = []

    def atender():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            c.settimeout(1)
            try:
                conexiones.append(c.recv(200))
            except OSError:
                conexiones.append(b"")
            finally:
                c.close()

    th = threading.Thread(target=atender, daemon=True)
    th.start()
    try:
        yield srv.getsockname()[1], conexiones
    finally:
        srv.close()
        th.join(5)


@pytest.mark.parametrize("via", ["fetcher", "requester"])
def test_curl_no_lee_un_archivo_local_por_file(curl, secreto, via):
    """Antes: ``status_code 0`` y el contenido del archivo local en ``.content``."""
    url = secreto.as_uri()
    if via == "fetcher":
        nombre, get = make_fetcher()
        llamar = lambda: get(url)                                    # noqa: E731
    else:
        nombre, req = make_requester()
        llamar = lambda: req("GET", url)                             # noqa: E731
    assert nombre == "curl_cffi"
    with pytest.raises(SchemeNotAllowedError) as e:
        llamar()
    assert str(secreto) not in str(e.value) and "secreto" not in str(e.value)    # el error no lleva la ruta


@pytest.mark.parametrize("url", ["FILE:///C:/Windows/win.ini", "  file:///etc/passwd", "\tfile:///etc/passwd",
                                 "ftp.example.com/x", "localhost:1/x"])
def test_curl_rechaza_formas_raras_y_sin_esquema(curl, url):
    """Mayúsculas, espacios delante (curl los ignora) y sin esquema (curl adivina ``http``/``ftp``; urllib ya lo
    rechazaba antes con ``ValueError`` al armar la cookie, del que ``SchemeNotAllowedError`` hereda)."""
    _n, get = make_fetcher()
    with pytest.raises(ValueError):
        get(url)


@pytest.mark.parametrize("esquema", ["gopher", "dict", "telnet"])
def test_curl_no_abre_conexiones_de_otros_protocolos(curl, esquema):
    """Antes: curl conectaba al puerto y mandaba lo que dijera la URL (``dict://…/SET x 1`` llegó a mandarse)."""
    with _escucha() as (puerto, conexiones):
        _n, req = make_requester()
        with pytest.raises(SchemeNotAllowedError):
            req("GET", f"{esquema}://127.0.0.1:{puerto}/_SET%20x%201", timeout=3)
        assert conexiones == []


def test_download_no_copia_un_archivo_local(curl, secreto, tmp_path):
    """``download``/``fetch_file`` con un ``href`` de la página: antes ``ok=True`` y una copia del archivo local."""
    from talos.download import download
    dest = tmp_path / "bajadas"
    r = download({}, secreto.as_uri(), dest, timeout=5)
    assert r.ok is False and r.reason == "error" and r.path is None
    assert not dest.exists() or not any(dest.iterdir())


def test_async_tampoco_lee_file(curl, secreto):
    from talos.aio import aclose_http, make_async_fetcher
    par = make_async_fetcher()
    if par is None:
        pytest.skip("esta versión de curl_cffi no admite discard_cookies")

    async def correr():
        try:
            with pytest.raises(SchemeNotAllowedError):
                await par[1](secreto.as_uri())
        finally:
            await aclose_http()
    asyncio.run(correr())


def test_any_scheme_vuelve_a_lo_de_antes(curl, secreto):
    _n, get = make_fetcher(any_scheme=True)
    assert get(secreto.as_uri()).content == SECRETO
    _n, req = make_requester(any_scheme=True)
    assert req("GET", secreto.as_uri()).content == SECRETO


def test_con_la_guarda_el_error_sigue_siendo_el_de_la_guarda(curl, secreto):
    from talos.netguard import BlockedDestinationError
    _n, get = make_fetcher(block_private=True)
    with pytest.raises(BlockedDestinationError):
        get(secreto.as_uri())


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_la_web_sigue_igual(monkeypatch, tmp_path, cliente):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    with _web(b"%PDF-1.4 dato-f5") as base:
        _n, get = make_fetcher()
        assert get(base + "/a").content == b"%PDF-1.4 dato-f5"
        _n, req = make_requester()
        assert req("GET", base.upper().replace("HTTP", "http", 1) + "/b").status_code == 200
        from talos.download import download
        r = download({}, base + "/c.pdf", tmp_path / "d", timeout=5)
        assert r.ok and r.path.read_bytes() == b"%PDF-1.4 dato-f5"


def test_httpx_igual_que_antes(monkeypatch, secreto):
    """httpx ya rechazaba ``file:``; sigue con su propio error (no cambia nada en ese cliente)."""
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    httpx = pytest.importorskip("httpx")
    _n, get = make_fetcher()
    with pytest.raises(httpx.UnsupportedProtocol):
        get(secreto.as_uri())


# ---- 2. map_site: el tope de 50 MB por documento se aplicaba DESPUÉS de leer (y descomprimir) todo ----------------
_CABEZA_SM = b'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'


def _gzip_por_trozos(cabeza: bytes, relleno_mb: int, cola: bytes = b"") -> bytes:
    import zlib
    c = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    partes = [c.compress(cabeza)]
    trozo = b" " * (1 << 20)
    for _ in range(relleno_mb):
        partes.append(c.compress(trozo))
    partes.append(c.compress(cola))
    partes.append(c.flush())
    return b"".join(partes)


@contextmanager
def _sitio_sitemap(cuerpo_gz: bytes):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/sitemap.xml":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(cuerpo_gz)))
            self.end_headers()
            try:
                self.wfile.write(cuerpo_gz)
            except OSError:
                pass                                  # el cliente cortó al pasar el tope

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


@pytest.mark.parametrize("cliente,mb,tope_mb", [("curl_cffi", 256, 64), ("httpx", 512, 400)])
def test_map_site_no_infla_una_bomba_de_content_encoding(monkeypatch, cliente, mb, tope_mb):
    """Antes el pico crecía con la bomba aunque el tope por documento fuera de 1 MB (``tracemalloc``, 2026-10-23):
    curl_cffi 275 MB con 256 MB y 558 MB con 512 MB; httpx 515 MB y 1024 MB, por ~250/500 KB en el cable. Ahora:
    curl_cffi 3 MB; httpx ~257 MB con las dos, porque descomprime cada trozo de red entero antes de entregarlo (queda
    acotado por el trozo, no por el documento)."""
    import tracemalloc

    import talos.sitemap as SM
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    monkeypatch.setattr(SM, "_MAX_BYTES", 1 << 20)
    bomba = _gzip_por_trozos(_CABEZA_SM, mb)
    with _sitio_sitemap(bomba) as base:
        tracemalloc.start()
        try:
            r = SM.map_site(base + "/", strict_robots=False, timeout=30)
            _actual, pico = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert r.entries == []
    assert pico < tope_mb * (1 << 20), f"pico {pico / (1 << 20):.0f} MB"


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_map_site_lee_igual_un_sitemap_normal(monkeypatch, cliente):
    import talos.sitemap as SM
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    srv_cuerpo: dict = {}                         # el <loc> lleva el puerto: el cuerpo se arma tras abrir el servidor

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            cuerpo_ = srv_cuerpo["b"] if self.path == "/sitemap.xml" else b""
            self.send_response(200 if cuerpo_ else 404)
            if cuerpo_:
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(cuerpo_)))
            self.end_headers()
            self.wfile.write(cuerpo_)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        locs = "".join(f"<url><loc>{base}/p/{i}</loc><lastmod>2026-10-0{i + 1}</lastmod></url>" for i in range(3))
        srv_cuerpo["b"] = _gzip_por_trozos(_CABEZA_SM + locs.encode(), 0, b"</urlset>")
        r = SM.map_site(base + "/", strict_robots=False, timeout=15)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)
    assert [e.url for e in r.entries] == [f"{base}/p/{i}" for i in range(3)], r.errors
    assert [e.lastmod for e in r.entries] == ["2026-10-01", "2026-10-02", "2026-10-03"]
