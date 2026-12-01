"""Almacenamiento web en el traspaso, de punta a punta: Chromium real inicia sesión en una SPA sintética (servidor
local en 127.0.0.1, puerto libre) que guarda su JWT en ``localStorage`` (y otro token en ``sessionStorage``) y
llama a una API que exige ``Authorization: Bearer``; después la vía HTTP de Talos (curl_cffi y httpx) usa ese token
con una regla explícita. Un segundo origen en 127.0.0.2 hace de host ajeno.

Cubre: con el traspaso la vía HTTP llega al dato y sin él recibe 401; el token no llega a 127.0.0.2 ni directo ni
tras un 302 (aunque 127.0.0.2 esté en el ``scope``); no aparece en ``repr``, logs, evidencia ni WARC (se busca en los
archivos, descomprimidos); la sesión guardada va cifrada y, cargada, sirve; un token renovado por HTTP vuelve al
navegador (con la página abierta y sin ella, sin pedir nada a la red) y no pisa uno más nuevo del navegador.
Datos sintéticos."""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import itertools
import json
import logging
import os
import socketserver
import threading
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from talos import http as H
from talos.cookiesession import TalosSession

_CLAVE_FIRMA = b"clave-de-firma-sintetica"
_n = itertools.count(1)


def _b64(d: bytes) -> str:
    return base64.urlsafe_b64encode(d).rstrip(b"=").decode()


def _jwt() -> str:
    cab = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    carga = _b64(json.dumps({"sub": "demo", "n": next(_n)}).encode())
    firma = _b64(hmac.new(_CLAVE_FIRMA, f"{cab}.{carga}".encode(), hashlib.sha256).digest())
    return f"{cab}.{carga}.{firma}"


SPA = """<!doctype html><html><head><title>cargando</title></head><body><div id="out"></div><script>
(async () => {
  let auth = localStorage.getItem('auth');
  if (!auth) {
    const r = await fetch('/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                     body: JSON.stringify({user: 'demo', pass: 'clave-sintetica'})});
    const j = await r.json();
    localStorage.setItem('auth', JSON.stringify({access_token: j.access_token, user: 'demo'}));
    sessionStorage.setItem('tab_token', j.tab_token);
    auth = localStorage.getItem('auth');
  }
  const tok = JSON.parse(auth).access_token;
  const d = await fetch('/api/data', {headers: {'Authorization': 'Bearer ' + tok}});
  document.getElementById('out').textContent = d.status + ':' + (await d.text());
  document.title = 'listo';
})();
</script></body></html>"""
DATO = "valor-sintetico-42"


class _HTTPD(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # Sin socket.getfqdn(): la búsqueda inversa de 127.0.0.2 tarda segundos en Windows.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _Servidor:
    """La SPA (``host`` 127.0.0.1) o el eco ajeno (127.0.0.2). Anota cada petición con sus cabeceras."""

    def __init__(self, host: str, otro: "_Servidor | None" = None):
        self.vistas: list = []
        self.validos: set = set()
        self.tabs: set = set()
        self.ultimo_token = None
        self.otro = otro
        srv = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _fin(self, status, cuerpo, tipo="application/json", extra=()):
                data = cuerpo.encode()
                self.send_response(status)
                self.send_header("Content-Type", tipo)
                for k, v in extra:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _bearer(self):
                a = self.headers.get("Authorization") or ""
                return a[7:] if a.startswith("Bearer ") else None

            def _atender(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                ruta = self.path.split("?", 1)[0]
                srv.vistas.append(SimpleNamespace(metodo=self.command, ruta=ruta,
                                                  cab={k.lower(): v for k, v in self.headers.items()}))
                if ruta == "/" and self.command == "GET":
                    return self._fin(200, SPA, "text/html; charset=utf-8")
                if ruta == "/login" and self.command == "POST":
                    t, tab = _jwt(), "TAB-" + _jwt()
                    srv.validos.add(t)
                    srv.tabs.add(tab)
                    return self._fin(200, json.dumps({"access_token": t, "tab_token": tab}))
                if ruta == "/api/data":
                    t = self._bearer()
                    if t in srv.validos:
                        srv.ultimo_token = t
                        return self._fin(200, json.dumps({"dato": DATO}))
                    return self._fin(401, json.dumps({"error": "sin sesión"}))
                if ruta == "/api/tab":
                    ok = self.headers.get("X-Tab-Token") in srv.tabs
                    return self._fin(200 if ok else 401, json.dumps({"tab": ok}))
                if ruta == "/api/refresh" and self.command == "POST":
                    t = self._bearer()
                    if t not in srv.validos:
                        return self._fin(401, "{}")
                    srv.validos.discard(t)                          # el viejo deja de valer
                    nuevo = _jwt()
                    srv.validos.add(nuevo)
                    return self._fin(200, json.dumps({"access_token": nuevo}))
                if ruta == "/redir-b" and srv.otro is not None:
                    return self._fin(302, "", "text/plain", [("Location", srv.otro.base + "/eco")])
                if ruta == "/redir-local":
                    return self._fin(302, "", "text/plain", [("Location", "/api/data")])
                if ruta == "/eco":
                    return self._fin(200, "eco", "text/plain")
                return self._fin(404, "{}")

            do_GET = do_POST = _atender

        self.httpd = _HTTPD((host, 0), _H)
        self.base = f"http://{host}:{self.httpd.server_address[1]}"
        self.hilo = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.hilo.start()

    def de(self, ruta):
        return [v for v in self.vistas if v.ruta == ruta]

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(scope="module")
def navegador():
    try:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
    except Exception:  # noqa: BLE001
        pytest.skip("Playwright no disponible")
    try:
        b = pw.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001
        pw.stop()
        pytest.skip("Chromium de Playwright no disponible")
    yield b
    b.close()
    pw.stop()


@pytest.fixture
def srv():
    b = _Servidor("127.0.0.2")
    a = _Servidor("127.0.0.1", otro=b)
    yield SimpleNamespace(a=a, b=b)
    a.cerrar()
    b.cerrar()


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    pytest.importorskip(request.param)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,127.0.0.2,localhost")
    return request.param


@pytest.fixture
def sesion_spa(navegador, srv):
    """Contexto nuevo con la SPA logueada (el JWT ya está en localStorage y la SPA leyó el dato con él)."""
    ctx = navegador.new_context()
    pg = ctx.new_page()
    pg.goto(srv.a.base + "/")
    pg.wait_for_function("document.title === 'listo'", timeout=30_000)
    assert pg.text_content("#out").startswith("200:")
    token = json.loads(pg.evaluate("localStorage.getItem('auth')"))["access_token"]
    yield SimpleNamespace(ctx=ctx, page=pg, token=token, tab=pg.evaluate("sessionStorage.getItem('tab_token')"))
    ctx.close()


def _req(cliente, sess):
    hecho = H.make_requester("UA-prueba", session=sess)
    assert hecho is not None and hecho[0] == cliente
    return hecho[1]


def _vincular(sess, srv, **kw):
    sess.bind_storage_header(srv.a.base, "auth", json_path="access_token", **kw)


# ---- 1. con el traspaso llega al dato; sin él, 401 ---------------------------------------------------------------
def test_con_traspaso_llega_al_dato_y_sin_el_401(cliente, srv, sesion_spa):
    solo_cookies = TalosSession.from_context(sesion_spa.ctx)
    assert _req(cliente, solo_cookies)("GET", srv.a.base + "/api/data").status_code == 401

    sess = TalosSession.from_context(sesion_spa.ctx, web_storage=True)
    req = _req(cliente, sess)
    assert req("GET", srv.a.base + "/api/data").status_code == 401          # capturar no manda nada
    cands = {(c["key"], c["json_path"], c["kind"]) for c in sess.storage_candidates()}
    assert ("auth", "access_token", "jwt") in cands

    _vincular(sess, srv)
    r = req("GET", srv.a.base + "/api/data")
    assert r.status_code == 200 and json.loads(r.text) == {"dato": DATO}
    assert srv.a.ultimo_token == sesion_spa.token
    assert r.talos.secret_headers == ["authorization"]

    # sessionStorage (de la pestaña abierta) → cabecera propia, valor crudo.
    sess.bind_storage_header(srv.a.base, "tab_token", area="sessionStorage", header="X-Tab-Token", scheme=None)
    assert req("GET", srv.a.base + "/api/tab").status_code == 200


# ---- 2. nunca a otro origen ------------------------------------------------------------------------------------
def test_el_token_no_llega_a_otro_host(cliente, srv, sesion_spa):
    sess = TalosSession.from_context(sesion_spa.ctx, web_storage=True)
    _vincular(sess, srv)
    req = _req(cliente, sess)
    assert req("GET", srv.b.base + "/eco").status_code == 200              # directo a 127.0.0.2: sin token
    assert req("GET", srv.a.base + "/redir-b").status_code == 200          # 302 a 127.0.0.2: sin token
    assert len(srv.b.de("/eco")) == 2
    assert all("authorization" not in v.cab for v in srv.b.de("/eco"))
    assert sesion_spa.token not in repr([v.cab for v in srv.b.vistas])

    # Aunque 127.0.0.2 esté en el ámbito explícito: directo SÍ (lo pidió quien llama), tras el 302 NO.
    sess2 = TalosSession.from_context(sesion_spa.ctx, web_storage=True)
    _vincular(sess2, srv, scope=[srv.b.base])
    req2 = _req(cliente, sess2)
    req2("GET", srv.a.base + "/redir-b")
    assert "authorization" not in srv.b.de("/eco")[-1].cab
    req2("GET", srv.b.base + "/eco")
    assert srv.b.de("/eco")[-1].cab.get("authorization") == "Bearer " + sesion_spa.token

    # Redirección dentro del mismo origen: el token sigue (es lo que haría la SPA).
    r = req("GET", srv.a.base + "/redir-local")
    assert r.status_code == 200 and r.talos.urls[-1] == srv.a.base + "/api/data"


# ---- 3. sin el token en repr, logs, evidencia ni WARC -------------------------------------------------------------
def _sin_secretos_en_archivos(raiz, secretos):
    revisados = 0
    for dirpath, _dirs, archivos in os.walk(raiz):
        for nombre in archivos:
            data = open(os.path.join(dirpath, nombre), "rb").read()
            vistas = [data]
            if nombre.endswith(".gz"):
                vistas.append(gzip.decompress(data))
            for v in vistas:
                for s in secretos:
                    assert s.encode() not in v, nombre
            revisados += 1
    return revisados


def test_sin_token_en_repr_logs_evidencia_ni_warc(cliente, srv, sesion_spa, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    sess = TalosSession.from_context(sesion_spa.ctx, web_storage=True)
    _vincular(sess, srv)
    sess.bind_storage_header(srv.a.base, "tab_token", area="sessionStorage", header="X-Tab-Token", scheme=None)
    req = _req(cliente, sess)
    r = req("GET", srv.a.base + "/api/data")
    r2 = req("GET", srv.a.base + "/api/tab")
    assert r.status_code == 200 and r2.status_code == 200
    secretos = [sesion_spa.token, sesion_spa.tab]

    try:
        import warcio  # noqa: F401
        con_warc = True
    except ImportError:
        con_warc = False
    for i, resp in enumerate((r, r2)):
        ev = H.http_capture(resp.content, tmp_path, f"api{i}", url=srv.a.base + "/api",
                            exchange=resp if con_warc else None)
        if con_warc:
            assert ev.warc_path is not None and ev.warc_path.exists()
            # La cabecera SÍ está en el registro de la petición, censurada (la prueba no pasa en vacío).
            crudo = gzip.decompress(ev.warc_path.read_bytes()).lower()
            nombre = b"authorization" if i == 0 else b"x-tab-token"
            assert nombre + b": [censurado por talos]" in crudo
    assert _sin_secretos_en_archivos(tmp_path, secretos) == (4 if con_warc else 2)

    textos = [repr(sess), repr(vars(sess)), repr(sess._web), repr(sess.storage_bindings), repr(r.talos),
              repr(r2.talos), repr(sess.storage_candidates()), caplog.text]
    for t in textos:
        for s in secretos:
            assert s not in t


# ---- 4. persistencia cifrada --------------------------------------------------------------------------------------
def test_sesion_guardada_cifrada_y_cargada_sirve(cliente, srv, sesion_spa, tmp_path):
    sess = TalosSession.from_context(sesion_spa.ctx, web_storage=True)
    _vincular(sess, srv)
    if os.name == "nt":
        ruta = sess.save(tmp_path / "spa.sesion")
        assert ruta.read_bytes().startswith(b"TSS1D")
        cargada = TalosSession.load(ruta)
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ruta = sess.save(tmp_path / "spa.sesion", allow_plaintext=True)
        cargada = TalosSession.load(ruta, allow_plaintext=True)
    if os.name == "nt":
        _sin_secretos_en_archivos(tmp_path, [sesion_spa.token, sesion_spa.tab, "access_token"])
    r = _req(cliente, cargada)("GET", srv.a.base + "/api/data")
    assert r.status_code == 200 and json.loads(r.text) == {"dato": DATO}


# ---- 5. la renovación vuelve al navegador ------------------------------------------------------------------------
def _renovar(cliente, sess, srv):
    r = _req(cliente, sess)("POST", srv.a.base + "/api/refresh", body="{}", content_type="application/json")
    assert r.status_code == 200
    nuevo = json.loads(r.text)["access_token"]
    sess.set_storage(srv.a.base, "auth", nuevo, json_path="access_token")
    return nuevo


def test_renovacion_por_http_vuelve_al_navegador(cliente, srv, sesion_spa):
    sess = TalosSession.from_context(sesion_spa.ctx, web_storage=True)
    _vincular(sess, srv)
    viejo = sesion_spa.token
    nuevo = _renovar(cliente, sess, srv)
    assert nuevo != viejo and viejo not in srv.a.validos
    assert _req(cliente, sess)("GET", srv.a.base + "/api/data").status_code == 200   # HTTP ya usa el nuevo
    assert srv.a.ultimo_token == nuevo

    # Con la página abierta: se escribe en su localStorage (compare-and-set) y la SPA, al recargar, usa el nuevo.
    assert sess.storage_to_context(sesion_spa.ctx) == {"updated": 1, "unchanged": 0, "conflict": 0, "skipped": 0}
    doc = json.loads(sesion_spa.page.evaluate("localStorage.getItem('auth')"))
    assert doc == {"access_token": nuevo, "user": "demo"}                     # el resto del JSON se conserva
    sesion_spa.page.reload()
    sesion_spa.page.wait_for_function("document.title === 'listo'", timeout=30_000)
    assert sesion_spa.page.text_content("#out").startswith("200:") and srv.a.ultimo_token == nuevo

    # Sin páginas abiertas: página temporal sin red (ninguna petición nueva al servidor) y se cierra.
    sesion_spa.page.close()
    tercero = _renovar(cliente, sess, srv)
    antes = len(srv.a.vistas)
    assert sess.storage_to_context(sesion_spa.ctx)["updated"] == 1
    assert len(srv.a.vistas) == antes and sesion_spa.ctx.pages == []
    pg = sesion_spa.ctx.new_page()
    pg.goto(srv.a.base + "/")
    pg.wait_for_function("document.title === 'listo'", timeout=30_000)
    assert pg.text_content("#out").startswith("200:") and srv.a.ultimo_token == tercero


def test_renovacion_no_pisa_un_token_mas_nuevo_del_navegador(cliente, srv, sesion_spa):
    """Dos escritores: HTTP renueva y, entretanto, el JS de la página escribe otro valor. Gana el navegador."""
    sess = TalosSession.from_context(sesion_spa.ctx, web_storage=True)
    _vincular(sess, srv)
    _renovar(cliente, sess, srv)
    sesion_spa.page.evaluate("localStorage.setItem('auth', JSON.stringify({access_token: 'DEL-NAVEGADOR'}))")
    assert sess.storage_to_context(sesion_spa.ctx)["conflict"] == 1
    assert json.loads(sesion_spa.page.evaluate("localStorage.getItem('auth')")) == {"access_token": "DEL-NAVEGADOR"}
