"""Barrido de secretos: la clave de un proxy (``http://usuario:SECRETO@host:port``) y los valores de cookies y tokens
nunca salen en registros, mensajes de excepción, ``repr``, ``DownloadResult.detail``, ``check_http(detail=)``, conteos
del latido ni resultados (``FastResult.error``). Recorre las rutas con los dos clientes HTTP y tres fallos del proxy
(puerto cerrado, 407, conexión cortada); todo local (127.0.0.1, puerto libre)."""
from __future__ import annotations

import base64
import logging
import socket
import threading
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from _http_ctx import HttpContext

from talos.http import close_pool

SECRETO = "SECRETO"
# También la cabecera Proxy-Authorization (base64 de usuario:clave) y el valor de cookie/token de prueba.
PROHIBIDOS = (SECRETO, base64.b64encode(b"usuario:SECRETO").decode("ascii"))
COOKIE = "valorSECRETOcookie"
TOKEN = "tokSECRETOfirmado"


def _sin_secretos(*cosas) -> None:
    for c in cosas:
        texto = c if isinstance(c, str) else repr(c)
        for p in PROHIBIDOS:
            assert p not in texto, f"se filtra {p!r} en: {texto[:300]}"


def _exc_texto(exc: BaseException) -> str:
    partes = []
    while exc is not None:                          # también la causa y el contexto encadenados
        partes += [type(exc).__name__, str(exc), repr(exc), repr(exc.args)]
        exc = exc.__cause__ or exc.__context__
    return " | ".join(partes)


class _Sitio(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, status, body=b"", ctype="text/html", extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        renov = (("Set-Cookie", "renov=SECRETOrenovado; Path=/"),)
        if self.path.startswith("/archivo"):
            self._send(403, b"<html>freno</html>", extra=renov)
        elif self.path.startswith("/api"):
            self._send(200, b'{"estado": "VIGENTE"}', "application/json", renov)
        elif self.path.startswith("/sso"):
            self._send(200, (f'<html><body onload="document.forms[0].submit()"><form method="post" '
                             f'action="http://127.0.0.1:9/fin"><input type="hidden" name="wresult" '
                             f'value="{TOKEN}"></form></body></html>').encode(), extra=renov)
        else:
            self._send(200, b"<html><p class='dato'>hola</p></html>", extra=renov)


def _proxy(modo: str):
    """Proxy falso: '407' pide autenticación; 'cierra' corta sin responder. Nunca devuelve lo que recibe."""
    ls = socket.socket()
    ls.bind(("127.0.0.1", 0))
    ls.listen(16)

    def run():
        while True:
            try:
                c, _ = ls.accept()
            except OSError:
                return
            try:
                c.settimeout(5)
                c.recv(65536)
                if modo == "407":
                    c.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic\r\n"
                              b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                c.close()
    threading.Thread(target=run, daemon=True).start()
    return ls


@pytest.fixture(scope="module")
def sitio():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Sitio)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(params=["cerrado", "407", "cierra"])
def proxy(request):
    if request.param == "cerrado":
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        puerto = s.getsockname()[1]
        s.close()
        yield f"http://usuario:{SECRETO}@127.0.0.1:{puerto}"
        return
    ls = _proxy(request.param)
    yield f"http://usuario:{SECRETO}@127.0.0.1:{ls.getsockname()[1]}"
    ls.close()


def _sesion():
    from talos.cookiesession import TalosSession
    return TalosSession([{"name": "sid", "value": COOKIE, "domain": "127.0.0.1", "path": "/"}])


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_ninguna_ruta_filtra_la_clave_del_proxy_ni_la_cookie(sitio, proxy, cliente, tmp_path, monkeypatch, caplog):
    from talos.account import AccountError, SessionHost
    from talos.download import download, fetch_file
    from talos.fastpath import http_extract
    from talos.http import make_fetcher, make_requester
    from talos.recipe import Field, Recipe, Transport
    from talos.sessioncheck import check_http, keepalive
    from talos.transport import replay_transport
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    caplog.set_level(logging.DEBUG)
    vistos: list = []
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        try:
            # 1) el cliente crudo: la excepción (o la respuesta 407) no lleva la clave
            for hacer in (lambda: make_fetcher(proxy=proxy)[1](sitio, "es", 3),
                          lambda: make_requester(proxy=proxy, stream=True)[1]("GET", sitio, timeout=3)):
                try:
                    r = hacer()
                    vistos += [r.status_code, dict(r.headers), r.talos]
                    r.close()
                except Exception as exc:  # noqa: BLE001
                    vistos.append(_exc_texto(exc))
            # 2) check_http con su diagnóstico
            info: dict = {}
            vistos += [check_http(_sesion(), sitio, login_when="login", proxy=proxy, timeout=3, detail=info), info]
            # 3) download y fetch_file (egreso heredado del contexto)
            vistos.append(download(_sesion(), sitio + "archivo", tmp_path / "d", proxy=proxy, timeout=3))
            ctx = HttpContext()
            ctx.add_cookies([{"name": "sid", "value": COOKIE, "domain": "127.0.0.1", "path": "/"}])
            ctx.talos_egress = (proxy, False)
            vistos.append(fetch_file(ctx, sitio + "archivo", tmp_path / "f", timeout=3))
            # 4) latido sobre una sesión
            s = _sesion()
            hb = keepalive(s, sitio, login_when="login", every_s=3600, proxy=proxy, timeout=3)
            vistos += [hb.tick(), dict(hb.counts), list(hb.history), repr(s), str(s)]
            hb.stop()
            # 5) la cuenta: repr, comprobación, latido y el error de «no hay navegador»
            host = SessionHost("cuenta-x", storage_dir=tmp_path, check_url=sitio, login_when="login", proxy=proxy,
                               http_timeout_s=3)
            try:
                host.adopt_session([{"name": "sid", "value": COOKIE, "domain": "127.0.0.1", "path": "/"}])
                vistos += [repr(host), host.check(), host.last_check]
                hb2 = host.start_heartbeat(3600)
                vistos += [hb2.tick(), dict(hb2.counts)]
                with pytest.raises(AccountError) as ei:
                    host.ensure_login(None, timeout_s=10)
                vistos.append(_exc_texto(ei.value))
            finally:
                host.close()
            # 6) resultados de las superficies sin navegador (FastResult.error)
            rec = Recipe("x", start_url=sitio)
            rec.goto(sitio).wait("load")
            rec.add_group("g", row_selector=".dato", item_fields=[Field(name="t", selector=".dato")])
            vistos.append(http_extract(rec, proxy=proxy, timeout=3))
            rt = Recipe(name="t", fields=[Field(name="estado", optional=False)],
                        transport=Transport(url=sitio + "api?q={query}", kind="json", map={"estado": ["estado"]}))
            vistos.append(replay_transport(rt, query="1", proxy=proxy, timeout=3))
        finally:
            close_pool()
    _sin_secretos(*vistos)
    _sin_secretos(caplog.text, *[r.getMessage() for r in caplog.records], *[str(w.message) for w in avisos])


def test_sin_proxy_la_cookie_y_lo_renovado_no_salen_en_diagnosticos(sitio, tmp_path, caplog):
    """Con la petición sana (sin proxy): la cookie de la sesión y la que renueva el servidor no aparecen en
    ``detail``, en ``DownloadResult`` ni en los registros (la sesión sí las guarda: es su trabajo)."""
    from talos.account import SessionHost
    from talos.download import download
    from talos.sessioncheck import check_http
    caplog.set_level(logging.DEBUG)
    info: dict = {}
    s = _sesion()
    try:
        r = check_http(s, sitio, login_when="login", timeout=5, detail=info)
        res = download(_sesion(), sitio + "archivo", tmp_path / "d", timeout=5)
        with SessionHost("cuenta-y", storage_dir=tmp_path, check_url=sitio, login_when="login") as host:
            host.adopt_session([{"name": "sid", "value": COOKIE, "domain": "127.0.0.1", "path": "/"}])
            ok = host.check()
            hb = host.start_heartbeat(3600)
            hb.tick()
            vistos = [info, res, repr(host), host.last_check, dict(hb.counts), list(hb.history)]
    finally:
        close_pool()
    assert r is True and info["reason"] == "ok" and ok is True and res.reason == "status"
    assert any(c["value"] == "SECRETOrenovado" for c in s.to_records())     # la sesión sí lo tiene
    _sin_secretos(*vistos, caplog.text)


def test_mensajes_de_egreso_y_de_configuracion_no_llevan_el_proxy(tmp_path, caplog):
    from talos.account import SessionHost
    from talos.config import Config
    from talos.download import download
    from talos.http import EgressError, make_fetcher, redact_url
    from talos.sessioncheck import check_http, keepalive
    caplog.set_level(logging.DEBUG)
    p1 = f"http://usuario:{SECRETO}@127.0.0.1:9"
    textos = []
    for hacer in (lambda: make_fetcher(require_proxy=True),
                  lambda: check_http(_sesion(), "http://127.0.0.1:9/", login_when="x", require_proxy=True),
                  lambda: keepalive(_sesion(), "http://127.0.0.1:9/", login_when="x", every_s=60, require_proxy=True),
                  lambda: SessionHost("c", storage_dir=tmp_path, check_url="http://127.0.0.1:9/", login_when="x",
                                      require_proxy=True)):
        with pytest.raises(EgressError) as ei:
            hacer()
        textos.append(_exc_texto(ei.value))
    textos.append(download(_sesion(), "http://127.0.0.1:9/", tmp_path, require_proxy=True))
    # dos dueños de la misma cuenta con otro egreso: el ValueError no dice cuál
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/", login_when="x")
    h = SessionHost.shared("cuenta-z", proxy=p1, **kw)
    try:
        with pytest.raises(ValueError) as ei:
            SessionHost.shared("cuenta-z", proxy=p1.replace("SECRETO", "otraSECRETO"), **kw)
        textos.append(_exc_texto(ei.value))
    finally:
        h.close()
    cfg = Config(proxy=p1)
    textos += [repr(cfg), str(cfg)]
    assert cfg.proxy == p1                                    # el valor sigue ahí: solo no se imprime
    assert redact_url(p1) == "http://***@127.0.0.1:9"
    assert redact_url("http://127.0.0.1:3128") == "http://127.0.0.1:3128" and redact_url(None) == ""
    assert redact_url("socks5://u:p@h:1/x?y=1") == "socks5://***@h:1/x?y=1"
    # Clave sin %-escape con '/' o '@': nunca sale entera.
    for raro in ("http://u:SEC/RETO@h:8080", "http://u:SEC@RETO@h:8080", "u:SEC/RETO@h:8080"):
        assert "SEC" not in redact_url(raro) and redact_url(raro).endswith("@h:8080"), redact_url(raro)
    _sin_secretos(*textos, caplog.text)


def test_proxypool_registra_y_reporta_sin_credenciales(tmp_path, caplog):
    from talos.proxypool import ProxyEndpoint, ProxyPool
    caplog.set_level(logging.DEBUG)
    p1 = f"http://usuario:{SECRETO}@127.0.0.1:3128"
    p2 = f"http://usuario:{SECRETO}@127.0.0.2:3128"
    ep1 = ProxyEndpoint(p1, trusted=True)
    pool = ProxyPool([ep1, ProxyEndpoint(p2, residential=True)], pins_path=tmp_path / "pins.json")
    assert pool.acquire("id1") is ep1
    pool.report(ep1, systemic=True)
    st = pool.stats()
    pool.rotate("id1")
    assert st["endpoints"] == ["http://***@127.0.0.1:3128"] and st["pins"] == {"id1": "http://***@127.0.0.1:3128"}
    assert ep1.url == p1                                      # el endpoint conserva su URL real
    _sin_secretos(repr(ep1), str(ep1), st, caplog.text)


def test_autopost_form_repr_sin_valores_de_token():
    from talos.httpflow import detect_autopost
    html = (f'<html><body onload="document.forms[0].submit()"><form method="post" action="https://sts/x">'
            f'<input type="hidden" name="wresult" value="{TOKEN}"></form></body></html>')
    form = detect_autopost(html, "https://app/")
    assert form is not None and form.names == ("wresult",) and TOKEN in form.body   # el envío sí lo lleva
    _sin_secretos(repr(form), str(form))


def test_httpx_en_debug_no_escribe_el_valor_de_las_cookies(sitio, monkeypatch, caplog):
    """Con httpx y el registro en DEBUG, httpcore escribía las cabeceras de la respuesta: el ``Set-Cookie`` del sitio
    salía entero en el registro. Queda el nombre de la cabecera; el valor, no. La sesión sí la guarda."""
    pytest.importorskip("httpx")
    from talos.http import make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    caplog.set_level(logging.DEBUG)
    s = _sesion()
    try:
        _n, get = make_fetcher(session=s)
        r = get(sitio + "archivo", timeout=5)
    finally:
        close_pool()
    assert r.status_code == 403 and "receive_response_headers" in caplog.text and "Set-Cookie" in caplog.text
    assert any(c["value"] == "SECRETOrenovado" for c in s.to_records())
    _sin_secretos(caplog.text)


def test_filtro_de_httpcore_tacha_cada_forma_de_la_cabecera():
    from talos.http import _FILTRO_HTTPCORE
    cabeceras = [(b"Set-Cookie", b"a=SECRETO; Path=/"), (b"cookie", b"x='SECRETO'"),
                 (b"Authorization", b"Bearer SECRETO\"'"), (b"proxy-authorization", PROHIBIDOS[1].encode()),
                 (b"Content-Type", b"text/html")]
    for valor in ((b"HTTP/1.1", 200, b"OK", cabeceras), (200, cabeceras)):     # HTTP/1.1 y HTTP/2
        rec = logging.LogRecord("httpcore.http11", logging.DEBUG, __file__, 1,
                                f"receive_response_headers.complete return_value={valor!r}", None, None)
        assert _FILTRO_HTTPCORE.filter(rec) is True
        _sin_secretos(rec.getMessage())
        assert rec.getMessage().count("b'***'") == 4 and "b'text/html'" in rec.getMessage()
