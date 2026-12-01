"""Descargas con la sesión del navegador (caso 11): ``talos.download`` y el streaming de ``talos.http``.

Servidor local en 127.0.0.1 (puerto libre), cookies y archivos sintéticos. Las pruebas de red corren con LOS DOS
clientes (curl_cffi y httpx, forzados con ``TALOS_HTTP_CLIENT``). ``page_download``/``capture_request`` se prueban con
dobles y, si hay Chromium, también con el navegador real."""
from __future__ import annotations

import contextlib
import hashlib
import http.server
import json
import os
import re
import socketserver
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from talos import http as H
from talos.cookiesession import TalosSession
from talos.download import (CapturedRequest, DownloadResult, capture_request, choose_filename, download, fetch_file,
                            page_download, parse_content_disposition, sanitize_filename)

PDF = b"%PDF-1.4\n" + b"contenido sintetico\n" * 50 + b"%%EOF\n"
SHA = hashlib.sha256(PDF).hexdigest()


# ---- servidor ------------------------------------------------------------------------------------------------
class _HTTPD(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Srv:
    """``rutas[path] = fn(vista, handler) -> (status, cabeceras, bytes)`` o ``None`` si fn escribió la respuesta."""

    def __init__(self):
        self.rutas: dict = {}
        self.vistas: list = []
        srv = self

        class _H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _atender(self):
                n = int(self.headers.get("Content-Length") or 0)
                cuerpo = self.rfile.read(n).decode("utf-8") if n else ""
                p = urlsplit(self.path)
                v = SimpleNamespace(metodo=self.command, ruta=p.path, query=parse_qs(p.query), cuerpo=cuerpo,
                                    cookie=self.headers.get("Cookie", ""), cab=dict(self.headers.items()))
                srv.vistas.append(v)
                fn = srv.rutas.get(p.path)
                r = fn(v, self) if fn else (404, [], b"no existe")
                if r is None:
                    return
                status, cabs, data = r
                self.send_response(status)
                for k, val in cabs:
                    self.send_header(k, val)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _atender

        self.httpd = _HTTPD(("127.0.0.1", 0), _H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def url(self, ruta):
        return self.base + ruta

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _pdf(extra=()):
    return 200, [("Content-Type", "application/pdf"), *extra], PDF


@pytest.fixture
def srv():
    s = Srv()
    yield s
    s.cerrar()


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    pytest.importorskip(request.param)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    return request.param


def _sesion(**cookies):
    s = TalosSession()
    s.update({"sid": "S-SINT-1", **cookies})
    return s


def _vacia(d: Path) -> bool:
    return not any(d.iterdir())


def _hasta_suelto(p: Path, timeout: float = 30.0) -> None:
    """Espera a que nadie tenga abierto ``p`` sin compartir el borrado (en Windows renombrarlo pide acceso DELETE).
    Con la máquina cargada (Windows 3.14 con cuatro suites a la vez) el ``.part`` de un hijo ya matado y esperado
    siguió ahí tras la descarga siguiente, la que debía barrerlo: lo más probable es que su handle, o el de un
    antivirus que lo escanea al cerrarse, siguiera abierto un rato (el barrido lo deja «para otro día»). Sin carga no
    se reprodujo (60 de 60). En Linux renombrar no choca con nadie y vuelve al primer intento."""
    tmp = p.with_name(p.name + ".suelto")
    fin = time.monotonic() + timeout
    for origen, destino in ((p, tmp), (tmp, p)):                      # ida y vuelta: queda con su nombre
        while True:
            try:
                os.replace(origen, destino)
                break
            except PermissionError:
                assert time.monotonic() < fin, f"{p.name} sigue abierto por otro"
                time.sleep(0.1)


# ---- 1. archivo con sesión -----------------------------------------------------------------------------------
def test_archivo_con_sesion(cliente, srv, tmp_path):
    def doc(v, h):
        if "sid=S-SINT-1" not in v.cookie:
            return 200, [("Content-Type", "text/html")], b"<html>inicie sesion</html>"
        return _pdf([("Content-Disposition", 'attachment; filename="informe.pdf"')])
    srv.rutas["/doc"] = doc
    r = download(_sesion(), srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert r.ok and bool(r) and r.reason is None
    assert r.filename == "informe.pdf" and r.path == tmp_path / "informe.pdf"
    assert r.path.read_bytes() == PDF and r.size == len(PDF) and r.sha256 == SHA
    assert r.content_type == "application/pdf" and r.status == 200 and r.final_url.endswith("/doc")
    assert [p.name for p in tmp_path.iterdir()] == ["informe.pdf"]          # ningún temporal


def test_sin_sesion_el_servidor_manda_login_y_no_se_guarda(cliente, srv, tmp_path):
    srv.rutas["/doc"] = lambda v, h: (_pdf() if "sid=" in v.cookie else
                                      (200, [("Content-Type", "text/html")], b"<html>login</html>"))
    r = download(TalosSession(), srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert not r and r.reason == "html" and _vacia(tmp_path)


# ---- 2. redirección a login ----------------------------------------------------------------------------------
def test_redireccion_a_login(cliente, srv, tmp_path):
    srv.rutas["/doc"] = lambda v, h: (302, [("Location", "/Account/Login?next=/doc")], b"")
    srv.rutas["/Account/Login"] = lambda v, h: (200, [("Content-Type", "text/html")], b"<html>form</html>")
    r = download(_sesion(), srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15, login_when="/account/login")
    assert not r and r.reason == "login" and r.final_url.endswith("login?next=/doc".replace("login", "Login")) \
        and _vacia(tmp_path)
    # sin login_when igual se abstiene: es una página, no un archivo
    r2 = download(_sesion(), srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert not r2 and r2.reason == "html" and _vacia(tmp_path)


@pytest.mark.parametrize("criterio", ["Inicie sesión", re.compile(r"inicie\s+sesi", re.I),
                                      lambda url, texto: "<form id=\"login\"" in texto])
def test_login_por_contenido(cliente, srv, tmp_path, criterio):
    cuerpo = '<html><form id="login">Inicie sesión</form></html>'.encode()
    srv.rutas["/doc"] = lambda v, h: (200, [("Content-Type", "application/pdf")], cuerpo)   # miente el tipo
    r = download(_sesion(), srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15, login_when=criterio)
    assert not r and r.reason == "login" and _vacia(tmp_path)


def test_redireccion_buena_sigue_con_la_sesion(cliente, srv, tmp_path):
    srv.rutas["/a"] = lambda v, h: (302, [("Location", "/b")], b"")
    srv.rutas["/b"] = lambda v, h: _pdf() if "sid=S-SINT-1" in v.cookie else (403, [], b"no")
    r = download(_sesion(), srv.url("/a"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert r.ok and r.final_url.endswith("/b") and r.filename == "b.pdf"


# ---- 3-5. no es un archivo -----------------------------------------------------------------------------------
def test_html_con_200(cliente, srv, tmp_path):
    srv.rutas["/doc.pdf"] = lambda v, h: (200, [("Content-Type", "text/html; charset=utf-8")],
                                          b"<!DOCTYPE html><html><body>Error</body></html>")
    r = download(_sesion(), srv.url("/doc.pdf"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert not r and r.reason == "html" and r.status == 200 and _vacia(tmp_path)


def test_pdf_falso(cliente, srv, tmp_path):
    srv.rutas["/a.pdf"] = lambda v, h: (200, [("Content-Type", "application/pdf")], b"esto no es un pdf")
    srv.rutas["/b.pdf"] = lambda v, h: (200, [("Content-Type", "application/pdf")],
                                        b"  <html><body>Error</body></html>")
    srv.rutas["/c.bin"] = lambda v, h: (200, [("Content-Type", "application/octet-stream")],
                                        b"<html><body>Error</body></html>")
    a = download(_sesion(), srv.url("/a.pdf"), tmp_path, max_bytes=1 << 20, timeout=15)
    b = download(_sesion(), srv.url("/b.pdf"), tmp_path, max_bytes=1 << 20, timeout=15)
    c = download(_sesion(), srv.url("/c.bin"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert (a.reason, b.reason, c.reason) == ("type", "html", "html") and _vacia(tmp_path)


def test_tipo_no_aceptado(cliente, srv, tmp_path):
    srv.rutas["/x"] = lambda v, h: (200, [("Content-Type", "video/mp4")], b"\x00\x00\x00 ftypmp42")
    r = download(_sesion(), srv.url("/x"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert not r and r.reason == "type" and _vacia(tmp_path)
    ok = download(_sesion(), srv.url("/x"), tmp_path, max_bytes=1 << 20, timeout=15, accept_types=("video/*",))
    assert ok.ok


def test_vacio(cliente, srv, tmp_path):
    srv.rutas["/v"] = lambda v, h: (200, [("Content-Type", "application/pdf")], b"")
    r = download(_sesion(), srv.url("/v"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert not r and r.reason == "empty" and _vacia(tmp_path)


# ---- 6. frenos -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status,cuerpo,reason,espera", [
    (403, b"<html>The request is blocked.</html>", "throttled", 7.0),
    (403, b"x", "throttled", 7.0),            # con Retry-After
    (429, b"slow down", "throttled", 7.0),
    (503, b"", "throttled", 7.0),
])
def test_frenos_con_retry_after(cliente, srv, tmp_path, status, cuerpo, reason, espera):
    srv.rutas["/f"] = lambda v, h: (status, [("Retry-After", "7")], cuerpo)
    r = download(_sesion(), srv.url("/f"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert not r and r.reason == reason and r.retry_after_s == espera and r.status == status and _vacia(tmp_path)


def test_403_de_waf_sin_retry_after_es_freno_y_403_pelado_es_status(cliente, srv, tmp_path):
    srv.rutas["/waf"] = lambda v, h: (403, [], b"<html>The request is blocked.</html>")
    srv.rutas["/prohibido"] = lambda v, h: (403, [], b"sin permiso")
    srv.rutas["/nada"] = lambda v, h: (404, [], b"no")
    a = download(_sesion(), srv.url("/waf"), tmp_path, max_bytes=1 << 20, timeout=15)
    b = download(_sesion(), srv.url("/prohibido"), tmp_path, max_bytes=1 << 20, timeout=15)
    c = download(_sesion(), srv.url("/nada"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert (a.reason, a.retry_after_s) == ("throttled", None)
    assert (b.reason, c.reason) == ("status", "status") and _vacia(tmp_path)


def test_error_de_red_no_lanza(cliente, tmp_path):
    r = download(_sesion(), "http://127.0.0.1:9/nada", tmp_path, max_bytes=1 << 20, timeout=3)
    assert isinstance(r, DownloadResult) and not r and r.reason == "error" and _vacia(tmp_path)


# ---- nombres -------------------------------------------------------------------------------------------------
def test_filename_star_con_tildes(cliente, srv, tmp_path):
    cd = "attachment; filename=\"informe.pdf\"; filename*=UTF-8''Informe%20Gesti%C3%B3n%20a%C3%B1o%202025.pdf"
    srv.rutas["/d"] = lambda v, h: _pdf([("Content-Disposition", cd)])
    r = download(_sesion(), srv.url("/d"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert r.ok and r.filename == "Informe Gestión año 2025.pdf" and r.path.exists()


@pytest.mark.parametrize("cd,esperado", [
    ('attachment; filename="a b.pdf"', "a b.pdf"),
    ("attachment; filename=plano.pdf", "plano.pdf"),
    ("attachment; filename=\"con;punto.pdf\"", "con;punto.pdf"),
    ('attachment; filename="di\\"ce.pdf"', 'di"ce.pdf'),
    ("attachment; filename*=UTF-8''%E2%82%AC%20tasa.pdf", "€ tasa.pdf"),
    ("attachment; filename*=iso-8859-1''A%F1o.pdf", "Año.pdf"),
    ("attachment; filename=\"fallback.pdf\"; filename*=UTF-8''real.pdf", "real.pdf"),
    ("attachment; filename*=utf-8'es'caf%C3%A9.pdf", "café.pdf"),
    ("attachment", None),
    (None, None),
])
def test_content_disposition(cd, esperado):
    assert parse_content_disposition(cd) == esperado


def test_content_disposition_utf8_crudo_decodificado_como_latin1():
    crudo = "informe-año.pdf".encode("utf-8").decode("latin-1")
    assert parse_content_disposition(f'attachment; filename="{crudo}"') == "informe-año.pdf"


@pytest.mark.parametrize("hostil,esperado", [
    ("../../etc/passwd", "passwd"),
    ("..\\..\\Windows\\win.ini", "win.ini"),
    ("/abs/ruta/x.pdf", "x.pdf"),
    ("C:\\Users\\x\\y.pdf", "y.pdf"),
    ("..", "descarga"),
    ("...", "descarga"),
    ("", "descarga"),
    ("CON.pdf", "_CON.pdf"),
    ("nul", "_nul"),
    ("com1.txt", "_com1.txt"),
    ("LPT9", "_LPT9"),
    ("a<b>c:d|e?f*g.pdf", "a_b_c_d_e_f_g.pdf"),
    ('com"illa.pdf', "com_illa.pdf"),
    ("informe.pdf. . ", "informe.pdf"),
    ("tab\tnl\n.pdf", "tab_nl_.pdf"),
    ("NUL.tar.gz", "_NUL.tar.gz"),
])
def test_sanitize_filename(hostil, esperado):
    assert sanitize_filename(hostil) == esperado


def test_sanitize_largo_acotado_conserva_extension():
    n = sanitize_filename("x" * 600 + ".pdf")
    assert len(n) <= 150 and n.endswith(".pdf")
    assert len(sanitize_filename("é" * 600)) <= 150


def test_nombre_hostil_por_http_queda_dentro_de_la_carpeta(cliente, srv, tmp_path):
    destino = tmp_path / "bajadas"
    srv.rutas["/h"] = lambda v, h: _pdf([("Content-Disposition", 'attachment; filename="../../fuera.pdf"')])
    srv.rutas["/n"] = lambda v, h: _pdf([("Content-Disposition", 'attachment; filename="CON.pdf"')])
    a = download(_sesion(), srv.url("/h"), destino, max_bytes=1 << 20, timeout=15)
    b = download(_sesion(), srv.url("/n"), destino, max_bytes=1 << 20, timeout=15)
    assert a.path.parent == destino and a.filename == "fuera.pdf" and not (tmp_path / "fuera.pdf").exists()
    assert b.filename == "_CON.pdf" and sorted(os.listdir(destino)) == ["_CON.pdf", "fuera.pdf"]


def test_nombre_desde_la_url_y_por_tipo(cliente, srv, tmp_path):
    srv.rutas["/files/Acta%20n%C2%BA1.pdf"] = lambda v, h: _pdf()
    srv.rutas["/files/sin-extension"] = lambda v, h: _pdf()
    a = download(_sesion(), srv.url("/files/Acta%20n%C2%BA1.pdf"), tmp_path, max_bytes=1 << 20, timeout=15)
    b = download(_sesion(), srv.url("/files/sin-extension"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert a.filename == "Acta nº1.pdf" and b.filename == "sin-extension.pdf"


def test_colision_agrega_sufijo_y_overwrite_pisa(cliente, srv, tmp_path):
    srv.rutas["/d"] = lambda v, h: _pdf([("Content-Disposition", 'attachment; filename="r.pdf"')])
    n = [download(_sesion(), srv.url("/d"), tmp_path, max_bytes=1 << 20, timeout=15).filename for _ in range(3)]
    assert n == ["r.pdf", "r (1).pdf", "r (2).pdf"]
    (tmp_path / "r.pdf").write_bytes(b"viejo")
    r = download(_sesion(), srv.url("/d"), tmp_path, max_bytes=1 << 20, timeout=15, overwrite=True)
    assert r.filename == "r.pdf" and (tmp_path / "r.pdf").read_bytes() == PDF
    assert sorted(os.listdir(tmp_path)) == ["r (1).pdf", "r (2).pdf", "r.pdf"]


# ---- tope de tamaño y streaming ------------------------------------------------------------------------------
def test_mas_grande_que_el_tope_por_content_length(cliente, srv, tmp_path):
    grande = PDF + b"0" * 200_000
    srv.rutas["/g"] = lambda v, h: (200, [("Content-Type", "application/pdf")], grande)
    r = download(_sesion(), srv.url("/g"), tmp_path, max_bytes=100_000, timeout=15)
    assert not r and r.reason == "too_large" and _vacia(tmp_path)
    assert download(_sesion(), srv.url("/g"), tmp_path, max_bytes=len(grande), timeout=15).ok     # justo en el tope


def test_mas_grande_que_el_tope_en_streaming_corta_sin_leerlo_todo(cliente, srv, tmp_path):
    """Sin Content-Length (cuerpo hasta cerrar): se corta al pasar el tope y el servidor no alcanza a enviar todo."""
    total = 120 * 1024 * 1024
    enviado = {"n": 0}

    def sin_largo(v, h):
        h.send_response(200)
        h.send_header("Content-Type", "application/pdf")
        h.send_header("Connection", "close")
        h.end_headers()
        h.close_connection = True
        trozo = b"%PDF-" + b"x" * (64 * 1024 - 5)
        try:
            while enviado["n"] < total:
                h.wfile.write(trozo)
                enviado["n"] += len(trozo)
        except OSError:
            pass
        return None
    srv.rutas["/inf"] = sin_largo
    r = download(_sesion(), srv.url("/inf"), tmp_path, max_bytes=1 << 20, timeout=30)
    assert not r and r.reason == "too_large" and _vacia(tmp_path)
    assert enviado["n"] < total // 2                      # el cliente dejó de leer: no se bajó (ni guardó) todo


def test_descarga_grande_dentro_del_tope_es_correcta(cliente, srv, tmp_path):
    grande = PDF + os.urandom(3_000_000)
    srv.rutas["/g"] = lambda v, h: (200, [("Content-Type", "application/pdf")], grande)
    r = download(_sesion(), srv.url("/g"), tmp_path, max_bytes=4_000_000, timeout=30)
    assert r.ok and r.size == len(grande) and r.sha256 == hashlib.sha256(grande).hexdigest()


def test_post_con_cuerpo(cliente, srv, tmp_path):
    srv.rutas["/p"] = lambda v, h: _pdf() if v.cuerpo == "id=7&id=8" else (400, [], b"mal")
    r = download(_sesion(), srv.url("/p"), tmp_path, max_bytes=1 << 20, timeout=15, method="POST", body="id=7&id=8",
                 content_type="application/x-www-form-urlencoded")
    assert r.ok


# ---- sesión renovada durante la descarga ---------------------------------------------------------------------
class _Ctx:
    def __init__(self, registros, pages=()):
        self.registros = [dict(r) for r in registros]
        self.agregadas: list = []
        self.pages = list(pages)

    def cookies(self, urls=None):
        return [dict(r) for r in self.registros]

    def add_cookies(self, cookies):
        self.agregadas.extend(dict(c) for c in cookies)

    def clear_cookies(self, **filtro):
        pass


def _reg(nombre, valor):
    return {"name": nombre, "value": valor, "domain": "127.0.0.1", "path": "/", "expires": -1, "httpOnly": True,
            "secure": False, "sameSite": "Lax"}


def test_sesion_renovada_durante_la_descarga_vuelve_al_contexto(cliente, srv, tmp_path):
    srv.rutas["/doc"] = lambda v, h: _pdf([("Set-Cookie", "sid=S-SINT-2; Path=/; HttpOnly")]) \
        if "sid=S-SINT-1" in v.cookie else (401, [], b"")
    ctx = _Ctx([_reg("sid", "S-SINT-1")])
    r = fetch_file(ctx, srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert r.ok and r.renewed and r.via == "http"
    assert [(c["name"], c["value"]) for c in ctx.agregadas] == [("sid", "S-SINT-2")]
    assert ctx.agregadas[0]["httpOnly"] is True                       # conserva los atributos de la original


def test_download_con_sesion_compartida_deja_lo_renovado_en_ella(cliente, srv, tmp_path):
    srv.rutas["/doc"] = lambda v, h: _pdf([("Set-Cookie", "sid=S-SINT-9; Path=/")])
    sess = _sesion()
    assert download(sess, srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15).renewed
    assert sess.get("sid") == "S-SINT-9" and sess.renewed


# ---- page_download y la escalera ----------------------------------------------------------------------------
class _FakeDownload:
    def __init__(self, nombre, datos, url="http://127.0.0.1/x", fallo=None):
        self.suggested_filename, self._datos, self.url, self._fallo = nombre, datos, url, fallo
        self.borrado = False

    def failure(self):
        return self._fallo

    def save_as(self, ruta):
        Path(ruta).write_bytes(self._datos)

    def delete(self):
        self.borrado = True


class _Info:
    def __init__(self):
        self.value = None


class _FakePageDl:
    def __init__(self, descarga=None, lanza=None):
        self.descarga, self.lanza = descarga, lanza
        self.clics: list = []
        self.timeouts: list = []

    @contextmanager
    def expect_download(self, timeout=None):
        self.timeouts.append(timeout)
        info = _Info()
        yield info
        if self.lanza:
            raise self.lanza
        info.value = self.descarga

    def click(self, selector):
        self.clics.append(selector)


def test_page_download_con_selector(tmp_path):
    d = _FakeDownload("Informe año.pdf", PDF)
    pg = _FakePageDl(d)
    r = page_download(pg, "a#bajar", tmp_path, max_bytes=1 << 20, timeout=5)
    assert r.ok and r.via == "browser" and r.filename == "Informe año.pdf" and r.sha256 == SHA and r.size == len(PDF)
    assert pg.clics == ["a#bajar"] and pg.timeouts == [5000] and d.borrado
    assert [p.name for p in tmp_path.iterdir()] == ["Informe año.pdf"]


def test_page_download_con_callable_y_colision(tmp_path):
    pg = _FakePageDl(_FakeDownload("r.pdf", PDF))
    llamadas = []
    a = page_download(pg, lambda p: llamadas.append(p), tmp_path, max_bytes=1 << 20)
    b = page_download(pg, lambda p: llamadas.append(p), tmp_path, max_bytes=1 << 20)
    assert (a.filename, b.filename) == ("r.pdf", "r (1).pdf") and llamadas == [pg, pg]


@pytest.mark.parametrize("nombre,datos,reason,limite", [
    ("x.pdf", b"", "empty", 1 << 20),
    ("x.pdf", b"<html><body>error</body></html>", "html", 1 << 20),
    ("x.pdf", b"no soy pdf", "type", 1 << 20),
    ("x.pdf", PDF, "too_large", 100),
])
def test_page_download_se_abstiene(tmp_path, nombre, datos, reason, limite):
    r = page_download(_FakePageDl(_FakeDownload(nombre, datos)), "a", tmp_path, max_bytes=limite)
    assert not r and r.reason == reason and _vacia(tmp_path)


def test_page_download_sin_descarga_o_con_fallo(tmp_path):
    r1 = page_download(_FakePageDl(lanza=TimeoutError("sin descarga")), "a", tmp_path, max_bytes=1 << 20)
    r2 = page_download(_FakePageDl(_FakeDownload("x.pdf", PDF, fallo="canceled")), "a", tmp_path, max_bytes=1 << 20)
    assert (r1.reason, r2.reason) == ("error", "error") and _vacia(tmp_path)


def test_fetch_file_cae_al_navegador_si_http_se_abstiene(cliente, srv, tmp_path):
    srv.rutas["/doc"] = lambda v, h: (302, [("Location", "/login")], b"")
    srv.rutas["/login"] = lambda v, h: (200, [("Content-Type", "text/html")], b"<html>login</html>")
    pg = _FakePageDl(_FakeDownload("desde-navegador.pdf", PDF))
    ctx = _Ctx([_reg("sid", "viejo")], pages=[pg])
    r = fetch_file(ctx, srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15, login_when="/login",
                   page_action="a.bajar")
    assert r.ok and r.via == "browser" and r.filename == "desde-navegador.pdf" and pg.clics == ["a.bajar"]


def test_fetch_file_sin_page_action_devuelve_la_abstencion(cliente, srv, tmp_path):
    srv.rutas["/doc"] = lambda v, h: (200, [("Content-Type", "text/html")], b"<html></html>")
    r = fetch_file(_Ctx([_reg("sid", "x")]), srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15)
    assert not r and r.reason == "html" and r.via == "http"


def test_fetch_file_throttled_no_cae_al_navegador(cliente, srv, tmp_path):
    srv.rutas["/doc"] = lambda v, h: (429, [("Retry-After", "30")], b"")
    pg = _FakePageDl(_FakeDownload("x.pdf", PDF))
    r = fetch_file(_Ctx([_reg("sid", "x")], pages=[pg]), srv.url("/doc"), tmp_path, max_bytes=1 << 20, timeout=15,
                   page_action="a")
    assert not r and r.reason == "throttled" and r.retry_after_s == 30.0 and pg.clics == []


def test_fetch_file_status_y_too_large_tampoco_caen(cliente, srv, tmp_path):
    srv.rutas["/g"] = lambda v, h: (200, [("Content-Type", "application/pdf")], PDF)
    pg = _FakePageDl(_FakeDownload("x.pdf", PDF))
    r = fetch_file(_Ctx([_reg("sid", "x")], pages=[pg]), srv.url("/g"), tmp_path, max_bytes=10, timeout=15,
                   page_action="a")
    assert r.reason == "too_large" and pg.clics == []


# ---- capture_request y replay -------------------------------------------------------------------------------
class _FakeReq:
    def __init__(self, method, url, headers, post_data=None):
        self.method, self.url, self.headers, self.post_data = method, url, headers, post_data


class _FakePageOn:
    def __init__(self):
        self.handlers: dict = {}

    def on(self, evento, fn):
        self.handlers.setdefault(evento, []).append(fn)

    def remove_listener(self, evento, fn):
        self.handlers[evento].remove(fn)

    def emite(self, req):
        for fn in list(self.handlers.get("request", [])):
            fn(req)


def test_capture_request_filtra_y_quita_cookie():
    pg = _FakePageOn()
    tap = capture_request(pg, lambda c: c.method == "POST" and "/grilla" in c.url)
    pg.emite(_FakeReq("GET", "http://127.0.0.1/grilla", {"accept": "*/*"}))
    pg.emite(_FakeReq("POST", "http://127.0.0.1/otra", {}, "a=1"))
    pg.emite(_FakeReq("POST", "http://127.0.0.1/grilla", {"Cookie": "sid=SECRETO", "Content-Type": "x-www-form-urlencoded",
                                                          "X-Requested-With": "XMLHttpRequest"}, "a=1&a=2"))
    assert len(tap.captured) == 1 and tap.last is tap.first
    c = tap.last
    assert c.method == "POST" and c.body == "a=1&a=2" and "Cookie" not in c.headers and "SECRETO" not in str(c)
    assert c.headers["X-Requested-With"] == "XMLHttpRequest"
    tap.close()
    assert pg.handlers["request"] == []


def test_capture_request_sin_page_on_no_rompe():
    tap = capture_request(object(), "x")
    assert tap.captured == []


def test_capture_request_por_subcadena_y_regex_y_tope():
    pg = _FakePageOn()
    t1, t2 = capture_request(pg, "/grilla"), capture_request(pg, re.compile(r"/g\w+$"), max_captures=1)
    for i in range(3):
        pg.emite(_FakeReq("POST", "http://h/grilla", {}, f"i={i}"))
    assert len(t1.captured) == 3 and len(t2.captured) == 1


def _eco(srv_):
    srv_.rutas["/grilla"] = lambda v, h: (200, [("Content-Type", "text/plain")],
                                          json.dumps({"m": v.metodo, "q": v.query, "b": v.cuerpo,
                                                      "ct": v.cab.get("Content-Type", ""),
                                                      "xr": v.cab.get("X-Requested-With", ""),
                                                      "ck": v.cookie, "ua": v.cab.get("User-Agent", "")}).encode())


def _req(requester, cap, **ov):
    return json.loads(cap.replay(requester, ov or None, timeout=15).text)


def test_replay_form_urlencoded_cambia_solo_lo_pedido(cliente, srv):
    _eco(srv)
    cap = CapturedRequest("POST", srv.url("/grilla"),
                          {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                           "X-Requested-With": "XMLHttpRequest", "Cookie": "no", "Host": "x",
                           "Content-Length": "9", "User-Agent": "UA-NAVEGADOR"},
                          "clave=AbC%2B%3D&pagina=1&tag=a&tag=b&vacio=&texto=hola+mundo")
    sess = _sesion()
    _, request = H.make_requester(session=sess)
    sin = _req(request, cap)
    assert sin["b"] == "clave=AbC%2B%3D&pagina=1&tag=a&tag=b&vacio=&texto=hola+mundo" and sin["m"] == "POST"
    assert sin["ct"].startswith("application/x-www-form-urlencoded") and sin["xr"] == "XMLHttpRequest"
    assert sin["ck"] == "sid=S-SINT-1" and sin["ua"] != "UA-NAVEGADOR"      # cookie de la sesión; UA del egreso
    con = _req(request, cap, pagina=7)
    assert con["b"] == "clave=AbC%2B%3D&pagina=7&tag=a&tag=b&vacio=&texto=hola+mundo"     # orden y repetidos intactos
    rep = _req(request, cap, tag=["x", "y"], texto="ñandú & café")
    assert rep["b"] == "clave=AbC%2B%3D&pagina=1&tag=x&tag=y&vacio=&texto=%C3%B1and%C3%BA+%26+caf%C3%A9"
    todos = _req(request, cap, tag="z")
    assert "tag=z&tag=z" in todos["b"]
    mas = _req(request, cap, tag=["1", "2", "3"])
    assert mas["b"].count("tag=") == 3
    menos = _req(request, cap, tag=["solo"])
    assert menos["b"].count("tag=") == 1 and "tag=solo" in menos["b"]


def test_replay_json_y_ruta_anidada(cliente, srv):
    _eco(srv)
    cap = CapturedRequest("POST", srv.url("/grilla"), {"Content-Type": "application/json"},
                          '{"clave":"K","filtro":{"pagina":1,"items":[1,2]},"orden":"asc"}')
    _, request = H.make_requester(session=_sesion())
    r = _req(request, cap, **{"filtro.pagina": 5, "filtro.items.1": 9})
    assert json.loads(r["b"]) == {"clave": "K", "filtro": {"pagina": 5, "items": [1, 9]}, "orden": "asc"}
    assert list(json.loads(r["b"])) == ["clave", "filtro", "orden"]
    r2 = _req(request, cap, orden="desc")
    assert json.loads(r2["b"])["orden"] == "desc" and r2["ct"].startswith("application/json")


def test_replay_get_cambia_la_query(cliente, srv):
    _eco(srv)
    cap = CapturedRequest("GET", srv.url("/grilla") + "?clave=K&p=1&p=2", {})
    _, request = H.make_requester(session=_sesion())
    r = _req(request, cap, p="9")
    assert r["q"] == {"clave": ["K"], "p": ["9", "9"]}


def test_replay_campo_inexistente_falla_fuerte_o_se_agrega(cliente, srv):
    _eco(srv)
    cap = CapturedRequest("POST", srv.url("/grilla"), {"Content-Type": "application/x-www-form-urlencoded"}, "a=1")
    _, request = H.make_requester(session=_sesion())
    with pytest.raises(KeyError):
        cap.replay(request, {"pagina": 2})
    assert json.loads(cap.replay(request, {"pagina": 2}, strict=False).text)["b"] == "a=1&pagina=2"


def test_replay_cuerpo_no_soportado():
    cap = CapturedRequest("POST", "http://h/x", {"Content-Type": "multipart/form-data; boundary=zz"}, "--zz--")
    with pytest.raises(ValueError):
        cap.replay(lambda *a, **k: None, {"a": 1})


# ---- el streaming de http.py es opt-in: sin stream, el cuerpo llega leído como siempre -------------------------
def test_make_requester_sin_stream_sigue_leyendo_el_cuerpo(cliente, srv):
    srv.rutas["/doc"] = lambda v, h: _pdf()
    _, request = H.make_requester(session=_sesion())
    r = request("GET", srv.url("/doc"), timeout=15)
    assert r.content == PDF


def test_make_requester_stream_entrega_trozos_y_cierra_los_saltos_intermedios(cliente, srv):
    srv.rutas["/a"] = lambda v, h: (302, [("Location", "/doc")], b"")
    srv.rutas["/doc"] = lambda v, h: _pdf()
    _, request = H.make_requester(session=_sesion(), stream=True)
    r = request("GET", srv.url("/a"), timeout=15)
    try:
        assert r.status_code == 200 and r.talos.redirects == 1
        assert b"".join(H.iter_body(r, 1000)) == PDF
    finally:
        H.close_response(r)


# ---- Chromium real (se omite si no hay) ----------------------------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="module")
def hay_chromium():
    if not _chromium_ok():
        pytest.skip("Chromium de Playwright no disponible")


@contextlib.contextmanager
def _portal():
    visto = {"posts": []}

    class P(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _fin(self, status, tipo, cuerpo, extra=()):
            self.send_response(status)
            self.send_header("Content-Type", tipo)
            for k, v in extra:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def do_GET(self):  # noqa: N802
            ruta = urlsplit(self.path).path
            if ruta == "/inicio":
                self._fin(200, "text/html; charset=utf-8",
                          b'<html><body><a id="bajar" href="/archivo">Descargar</a>'
                          b'<form method="post" action="/grilla"><input type="hidden" name="vs" value="VS-SINT">'
                          b'<input type="hidden" name="pag" value="1"><input type="hidden" name="t" value="a">'
                          b'<input type="hidden" name="t" value="b"><button id="ir" type="submit">ir</button>'
                          b'</form></body></html>', [("Set-Cookie", "sid=S-REAL-1; Path=/")])
            elif ruta == "/archivo":
                self._fin(200, "application/pdf", PDF,
                          [("Content-Disposition", "attachment; filename*=UTF-8''Gesti%C3%B3n.pdf")])
            else:
                self._fin(404, "text/plain", b"no")

        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            cuerpo = self.rfile.read(n).decode()
            visto["posts"].append((cuerpo, self.headers.get("Cookie", "")))
            self._fin(200, "text/html; charset=utf-8", f"<html><body>pagina {cuerpo}</body></html>".encode())

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), P)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{s.server_address[1]}", visto
    finally:
        s.shutdown()
        s.server_close()


def test_chromium_real_page_download_capture_y_replay(hay_chromium, tmp_path, monkeypatch):
    from talos.browser import TalosBrowser
    from talos.config import Config, Headless
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", min_delay_ms=0, max_delay_ms=0)
    with _portal() as (base, visto):
        with TalosBrowser(cfg) as nav:
            with nav.context("c11") as ctx:
                pg = ctx.new_page()
                pg.goto(base + "/inicio")
                tap = capture_request(pg, lambda c: c.method == "POST" and c.url.endswith("/grilla"))
                pg.click("#ir")
                pg.wait_for_load_state()
                cap = tap.last
                assert cap is not None and cap.body == "vs=VS-SINT&pag=1&t=a&t=b"
                assert not any(k.lower() == "cookie" for k in cap.headers)
                # replay por HTTP con la sesión del navegador: solo cambia la página
                sess = TalosSession.from_context(ctx)
                _, request = H.make_requester(session=sess)
                resp = cap.replay(request, {"pag": 2})
                assert "vs=VS-SINT&pag=2&t=a&t=b" in resp.text
                assert visto["posts"][-1] == ("vs=VS-SINT&pag=2&t=a&t=b", "sid=S-REAL-1")
                # descarga por el navegador y por HTTP: mismo resultado
                pg.goto(base + "/inicio")                     # el POST dejó la página en la grilla
                nav_dl = page_download(pg, "#bajar", tmp_path / "nav", max_bytes=1 << 20, timeout=20)
                http_dl = fetch_file(ctx, base + "/archivo", tmp_path / "http", max_bytes=1 << 20, timeout=20)
    assert nav_dl.ok and nav_dl.via in ("browser", "browser-http") and nav_dl.filename == "Gestión.pdf" and nav_dl.sha256 == SHA
    assert http_dl.ok and http_dl.via == "http" and http_dl.filename == "Gestión.pdf" and http_dl.sha256 == SHA


# ---- plazo por inactividad (idle_timeout) -----------------------------------------------------------------------
_TROZO = 64 * 1024


def _lento(srv, ruta, n, pausa, *, parar_en=None, soltar=None):
    """Ruta que entrega ``n`` trozos de 64 KB (PDF al inicio) con ``pausa`` s entre ellos; si ``parar_en`` es un
    índice, se queda MUDA ahí hasta que ``soltar`` (Event) se active. Devuelve el cuerpo completo esperado."""
    cuerpo = PDF + b"\0" * (n * _TROZO - len(PDF))

    def fn(v, h):
        h.send_response(200)
        h.send_header("Content-Type", "application/pdf")
        h.send_header("Content-Length", str(len(cuerpo)))
        h.end_headers()
        try:
            for i in range(n):
                h.wfile.write(cuerpo[i * _TROZO:(i + 1) * _TROZO])
                h.wfile.flush()
                if parar_en is not None and i == parar_en:
                    soltar.wait(20)
                    return
                time.sleep(pausa)
        except OSError:
            pass
    srv.rutas[ruta] = fn
    return cuerpo


def test_idle_timeout_el_archivo_lento_pero_vivo_se_completa(cliente, srv, tmp_path):
    cuerpo = _lento(srv, "/lento", 14, 0.15)                # ~2 s en total, más que el plazo de conexión (1 s)
    t = time.monotonic()
    r = download(_sesion(), srv.url("/lento"), tmp_path, timeout=1.0, idle_timeout=0.8)
    assert r.ok and r.size == len(cuerpo) and r.sha256 == hashlib.sha256(cuerpo).hexdigest()
    assert time.monotonic() - t > 1.0                        # superó el `timeout`: ya no cubre la transferencia


def test_idle_timeout_servidor_que_se_detiene_a_mitad_aborta_sin_parciales(cliente, srv, tmp_path):
    soltar = threading.Event()
    _lento(srv, "/mudo", 10, 0.05, parar_en=4, soltar=soltar)
    t = time.monotonic()
    try:
        r = download(_sesion(), srv.url("/mudo"), tmp_path, timeout=5.0, idle_timeout=0.7)
    finally:
        soltar.set()
    assert not r.ok and r.reason == "error" and "idle_timeout" in r.detail
    assert r.path is None and r.size == 0 and _vacia(tmp_path)    # ni archivo parcial ni temporal
    assert time.monotonic() - t < 4.0                        # cortó por inactividad, no esperó al servidor


def test_idle_timeout_apagado_no_cambia_nada(cliente, srv, tmp_path, monkeypatch):
    import talos.download as D
    cuerpo = _lento(srv, "/lento", 4, 0.05)
    vistos = []
    orig = D.make_requester

    def espia(*a, **k):
        nombre, req = orig(*a, **k)

        def r2(*aa, **kk):
            vistos.append(kk)
            return req(*aa, **kk)
        return nombre, r2
    monkeypatch.setattr(D, "make_requester", espia)
    r = download(_sesion(), srv.url("/lento"), tmp_path, timeout=5.0)
    assert r.ok and r.size == len(cuerpo)
    assert vistos and all("idle_timeout" not in k for k in vistos)    # el cliente recibe lo mismo que antes
    assert not isinstance(vistos[0]["timeout"], H._Plazo)


def test_idle_timeout_fetch_file_lo_propaga(cliente, srv, tmp_path):
    soltar = threading.Event()
    _lento(srv, "/mudo", 10, 0.05, parar_en=3, soltar=soltar)
    try:
        r = fetch_file(_Ctx([_reg("sid", "x")]), srv.url("/mudo"), tmp_path, timeout=5.0, idle_timeout=0.7)
    finally:
        soltar.set()
    assert not r.ok and r.reason == "error" and "idle_timeout" in r.detail and _vacia(tmp_path)


# ---- tope total (total_timeout) ---------------------------------------------------------------------------------
def test_total_timeout_corta_durante_la_lectura_en_los_dos_clientes(cliente, srv, tmp_path):
    _lento(srv, "/gotas", 6, 0.5)                            # ~3 s en total, trozo a trozo
    t = time.monotonic()
    r = download(_sesion(), srv.url("/gotas"), tmp_path, total_timeout=1)
    dt = time.monotonic() - t
    assert not r.ok and r.reason == "error" and r.detail == "total_timeout"
    assert r.path is None and r.size == 0 and _vacia(tmp_path)    # ni archivo parcial ni temporal
    assert dt < 2.0                                          # poco después de 1 s, no al terminar de leer


def test_total_timeout_apagado_descarga_completa(cliente, srv, tmp_path):
    cuerpo = _lento(srv, "/gotas", 4, 0.1)
    r = download(_sesion(), srv.url("/gotas"), tmp_path)
    assert r.ok and r.sha256 == hashlib.sha256(cuerpo).hexdigest()


def test_part_huerfano_de_una_descarga_cuyo_proceso_murio_lo_barre_la_siguiente(srv, tmp_path):
    # Un proceso muere a mitad de una descarga (el servidor se detiene tras 256 KiB de 10 MB): su .talos-dl-*.part
    # quedaba en la carpeta para siempre. Ahora la siguiente descarga a esa carpeta borra los que llevan más de 1 h
    # sin tocarse; uno reciente (otra descarga en curso) no se toca.
    import subprocess
    import sys
    from talos import download as D
    seguir = threading.Event()
    escrito = threading.Event()

    def colgada(_v, h):
        h.send_response(200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Length", str(10_000_000))
        h.end_headers()
        h.wfile.write(b"\0" * 262_144)
        h.wfile.flush()
        escrito.set()
        seguir.wait(60)
    srv.rutas["/colgada"] = colgada
    srv.rutas["/doc.pdf"] = lambda v, h: _pdf()
    raiz = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(raiz) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    dest = tmp_path / "dl"
    dest.mkdir()
    p = subprocess.Popen([sys.executable, str(raiz / "tests" / "_huerfano_child.py"), "download",
                          srv.url("/colgada"), str(dest)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, env=env, cwd=str(raiz))
    try:
        # el servidor ya mandó 256 KiB: el hijo está a mitad de la descarga (el tamaño del .part no sirve de señal: sobre
        # NFS otro proceso lo ve en 0 mucho después de escrito, por la caché de atributos del cliente)
        assert escrito.wait(60), p.stderr.read()[:500] if p.poll() is not None else "el servidor no recibió al hijo"
        fin = time.monotonic() + 60
        while time.monotonic() < fin and not list(dest.glob(".talos-dl-*.part")):
            assert p.poll() is None, p.stderr.read()[:500]
            time.sleep(0.1)
        time.sleep(0.5)                                                 # que el hijo reciba y escriba lo que llegó
    finally:
        p.kill()
        p.wait(30)
        seguir.set()
    partes = list(dest.glob(".talos-dl-*.part"))
    assert len(partes) == 1                                           # el huérfano: a mitad de escritura
    _hasta_suelto(partes[0])
    viejo = time.time() - 2 * 3600
    os.utime(partes[0], (viejo, viejo))
    reciente = dest / ".talos-dl-otra.part"
    reciente.write_bytes(b"z")
    getattr(D, "_BARRIDOS", {}).clear()                                # otra prueba pudo barrer ya esta carpeta
    r = download(_sesion(), srv.url("/doc.pdf"), dest)
    assert r.ok, (r.reason, r.detail)
    assert not partes[0].exists() and reciente.exists()
