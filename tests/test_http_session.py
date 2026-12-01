"""Contrato de la sesión HTTP propia (``TalosSession`` + bucle de saltos de ``talos.httpflow``).

Cada prueba de red corre con LOS DOS clientes (``curl_cffi`` y ``httpx``, forzados con ``TALOS_HTTP_CLIENT``)
contra servidores locales en 127.0.0.1 y 127.0.0.2 con puerto libre. Sin datos reales: valores inventados.

Riesgos que cubre: cookie que viaja a un host al que no aplica, sesión compartida entre fetchers del mismo hilo
(caso 04), renovación que no reemplaza la cookie vieja (caso 04), cookie de igual nombre en dos hosts (caso 03),
borrado que no vuelve al navegador, atributos perdidos en el traspaso (caso 06), autoenvío SSO hacia un host ajeno
o degradando a http (caso 05), ``Authorization`` reenviado a otro origen, y el freno 403/429 con ``Retry-After``
(caso 07).
"""
from __future__ import annotations

import logging
import socketserver
import threading
import time
import warnings
from email.utils import formatdate
from http.cookiejar import Cookie, CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from talos import http as H
from talos.cookiesession import TalosSession, apply_records_to_context
from talos.httpflow import (RedirectLoopError, classify_failure, detect_autopost, parse_retry_after, send)

TOKEN = "TOKEN-SECRETO-123"          # valor que JAMÁS debe aparecer en el log


# ---- servidores locales -------------------------------------------------------------------------------------
def _r(status=200, body="", headers=()):
    return status, list(headers), body


class _HTTPD(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # Sin socket.getfqdn(): la búsqueda inversa de 127.0.0.2 tarda segundos en Windows.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _Servidor:
    """Servidor HTTP/1.1 en ``host`` con puerto libre. ``rutas[path] = fn(vista) -> (status, cabeceras, cuerpo)``.
    Cada petición queda en ``vistas`` (método, ruta, query, cabeceras, cookies tal como llegaron, cuerpo)."""

    def __init__(self, host: str):
        self.rutas: dict = {}
        self.vistas: list = []
        srv = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # noqa: D401 — silencio
                pass

            def _atender(self):
                n = int(self.headers.get("Content-Length") or 0)
                cuerpo = self.rfile.read(n).decode("utf-8") if n else ""
                p = urlsplit(self.path)
                vista = SimpleNamespace(metodo=self.command, ruta=p.path, query=parse_qs(p.query),
                                        cab={k.lower(): v for k, v in self.headers.items()},
                                        cookies=list(self.headers.get_all("Cookie") or []), cuerpo=cuerpo,
                                        host=srv.host)
                srv.vistas.append(vista)
                fn = srv.rutas.get(p.path)
                status, cabs, body = fn(vista) if fn else _r(404, "no existe")
                data = body.encode("utf-8")
                self.send_response(status)
                for k, v in cabs:
                    self.send_header(k, v)
                if not any(k.lower() == "content-type" for k, _ in cabs):
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = _atender

        self.host = host
        self.httpd = _HTTPD((host, 0), _H)
        self.port = self.httpd.server_address[1]
        self.base = f"http://{host}:{self.port}"
        self.hilo = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02},
                                     daemon=True)
        self.hilo.start()

    def url(self, ruta: str) -> str:
        return self.base + ruta

    def de(self, ruta: str) -> list:
        return [v for v in self.vistas if v.ruta == ruta]

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def srv():
    a, b = _Servidor("127.0.0.1"), _Servidor("127.0.0.2")
    yield SimpleNamespace(a=a, b=b)
    a.cerrar()
    b.cerrar()


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    pytest.importorskip(request.param)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,127.0.0.2,localhost")
    return request.param


def _fetcher(cliente, **kw):
    hecho = H.make_fetcher("UA-prueba", **kw)
    assert hecho is not None and hecho[0] == cliente          # el cliente forzado es el que se usa
    return hecho[1]


def _requester(cliente, **kw):
    hecho = H.make_requester("UA-prueba", **kw)
    assert hecho is not None and hecho[0] == cliente
    return hecho[1]


def _eco_cookies(v):
    return _r(200, "|".join(v.cookies) or "-")


class _Ctx:
    """Contexto de navegador falso con la API de Playwright que usa Talos (cookies/add_cookies/clear_cookies)."""

    def __init__(self, registros):
        self.registros = [dict(r) for r in registros]
        self.agregadas: list = []
        self.borradas: list = []

    def cookies(self, urls=None):
        return [dict(r) for r in self.registros]

    def add_cookies(self, cookies):
        self.agregadas.extend(dict(c) for c in cookies)

    def clear_cookies(self, **filtro):
        self.borradas.append(filtro)


# ---- redirección con sesión ---------------------------------------------------------------------------------
def test_redireccion_302_lleva_la_cookie_recien_fijada(cliente, srv):
    srv.a.rutas["/login"] = lambda v: _r(302, headers=[("Set-Cookie", "SID=abc; Path=/; HttpOnly"),
                                                        ("Location", "panel")])          # Location RELATIVA
    srv.a.rutas["/panel"] = lambda v: _r(200, "PANEL") if v.cookies == ["SID=abc"] else _r(401, "fuera")
    get = _fetcher(cliente)
    resp = get(srv.a.url("/login"))
    assert resp.status_code == 200 and resp.text == "PANEL"
    assert resp.talos.redirects == 1 and resp.talos.urls[-1] == srv.a.url("/panel")
    assert resp.talos.renewed is True
    assert get.session.get("SID") == "abc"


@pytest.mark.parametrize("codigo,metodo,lleva_cuerpo", [
    (301, "GET", False), (302, "GET", False), (303, "GET", False), (307, "POST", True), (308, "POST", True)])
def test_redireccion_semantica_del_metodo(cliente, srv, codigo, metodo, lleva_cuerpo):
    srv.a.rutas["/r"] = lambda v: _r(codigo, headers=[("Location", "/eco")])
    srv.a.rutas["/eco"] = lambda v: _r(200, f"{v.metodo}:{v.cuerpo}")
    req = _requester(cliente)
    resp = req("POST", srv.a.url("/r"), body="a=1", content_type="application/x-www-form-urlencoded")
    assert resp.text == (f"{metodo}:a=1" if lleva_cuerpo else f"{metodo}:")
    eco = srv.a.de("/eco")[-1]
    assert ("content-type" in eco.cab) is lleva_cuerpo           # al pasar a GET no quedan cabeceras de cuerpo


def test_bucle_de_redirecciones_tiene_tope(cliente, srv):
    srv.a.rutas["/bucle"] = lambda v: _r(302, headers=[("Location", "/bucle")])
    get = _fetcher(cliente, max_redirects=3)
    with pytest.raises(RedirectLoopError):
        get(srv.a.url("/bucle"))
    assert len(srv.a.de("/bucle")) == 4                          # la petición + 3 saltos, ni uno más


def test_3xx_sin_location_se_entrega_tal_cual(cliente, srv):
    srv.a.rutas["/raro"] = lambda v: _r(302, "sin destino")
    resp = _fetcher(cliente)(srv.a.url("/raro"))
    assert resp.status_code == 302 and resp.talos.redirects == 0


# ---- renovación (caso 04) -----------------------------------------------------------------------------------
def test_renovacion_reemplaza_la_cookie_del_dict_plano(cliente, srv):
    def renueva(v):
        if v.cookies == ["SID=vieja"]:
            return _r(302, headers=[("Set-Cookie", "SID=renovada; Path=/"), ("Location", "/eco")])
        return _r(401, "cookie inesperada")
    srv.a.rutas["/renueva"] = renueva
    srv.a.rutas["/eco"] = _eco_cookies
    get = _fetcher(cliente, cookies={"SID": "vieja"})
    assert get(srv.a.url("/renueva")).text == "SID=renovada"        # SOLO la nueva, una vez
    assert get(srv.a.url("/eco")).text == "SID=renovada"            # y sigue así en la siguiente petición
    cambios = get.session.changes()
    assert [(c["name"], c["value"], c["domain"]) for c in cambios] == [("SID", "renovada", "127.0.0.1")]


def test_dos_fetchers_del_mismo_hilo_no_comparten_cookies(cliente, srv):
    # Causa raíz del caso 04: el jar por hilo del cliente reutilizado mezclaba las sesiones de dos llamadores.
    srv.a.rutas["/login"] = lambda v: _r(200, "ok", [("Set-Cookie", f"SID={v.query['u'][0]}; Path=/")])
    srv.a.rutas["/eco"] = _eco_cookies
    f1, f2 = _fetcher(cliente), _fetcher(cliente)
    f1(srv.a.url("/login?u=uno"))
    assert f2(srv.a.url("/eco")).text == "-"                      # f2 no ve la sesión de f1
    f2(srv.a.url("/login?u=dos"))
    assert f1(srv.a.url("/eco")).text == "SID=uno"
    assert f2(srv.a.url("/eco")).text == "SID=dos"
    assert _fetcher(cliente)(srv.a.url("/eco")).text == "-"        # un fetcher nuevo arranca vacío


def test_fetchers_en_hilos_paralelos_quedan_aislados(cliente, srv):
    srv.a.rutas["/login"] = lambda v: _r(200, "ok", [("Set-Cookie", f"SID={v.query['u'][0]}; Path=/")])
    srv.a.rutas["/eco"] = _eco_cookies
    vistos, errores = {}, []

    def trabajo(i):
        try:
            get = _fetcher(cliente)
            for _ in range(5):
                get(srv.a.url(f"/login?u=h{i}"))
                vistos.setdefault(i, set()).add(get(srv.a.url("/eco")).text)
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)

    hilos = [threading.Thread(target=trabajo, args=(i,)) for i in range(6)]
    [h.start() for h in hilos]
    [h.join(30) for h in hilos]
    assert not errores
    assert vistos == {i: {f"SID=h{i}"} for i in range(6)}


def test_una_sesion_compartida_entre_hilos_no_pierde_cookies(cliente, srv):
    # Carrera: dos respuestas que fijan cookies mientras otra petición arma su cabecera Cookie (iterar el jar
    # mientras otro hilo lo modifica). El candado de TalosSession la serializa.
    srv.a.rutas["/fija"] = lambda v: _r(200, "ok", [("Set-Cookie", f"C{v.query['n'][0]}=1; Path=/")])
    sess = TalosSession()
    errores = []

    def trabajo(i):
        try:
            get = _fetcher(cliente, session=sess)
            for j in range(10):
                get(srv.a.url(f"/fija?n={i}_{j % 2}"))
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)

    hilos = [threading.Thread(target=trabajo, args=(i,)) for i in range(4)]
    [h.start() for h in hilos]
    [h.join(30) for h in hilos]
    assert not errores
    assert sorted(c.name for c in sess) == sorted(f"C{i}_{k}" for i in range(4) for k in range(2))


# ---- misma cookie en dos hosts (caso 03) --------------------------------------------------------------------
def test_misma_cookie_en_dos_hosts_cada_una_a_su_host(cliente, srv):
    regs = [{"name": "SID", "value": "uno", "domain": "127.0.0.1", "path": "/"},
            {"name": "SID", "value": "dos", "domain": "127.0.0.2", "path": "/"}]
    srv.a.rutas["/salta"] = lambda v: _r(302, headers=[("Location", srv.b.url("/eco"))])
    srv.a.rutas["/eco"] = _eco_cookies
    srv.b.rutas["/eco"] = _eco_cookies
    get = _fetcher(cliente, cookies=regs)
    assert get(srv.a.url("/eco")).text == "SID=uno"
    assert get(srv.b.url("/eco")).text == "SID=dos"
    assert get(srv.a.url("/salta")).text == "SID=dos"               # tras el salto, la del host destino
    assert srv.a.de("/salta")[-1].cookies == ["SID=uno"]


def test_httpx_cookies_con_nombre_repetido_se_aceptan():
    httpx = pytest.importorskip("httpx")
    jar = httpx.Cookies()
    jar.set("SID", "uno", domain="a.example", path="/")
    jar.set("SID", "dos", domain="b.example", path="/")
    sess = TalosSession(jar)
    assert sess.get("SID", "a.example") == "uno" and sess.get("SID", "b.example") == "dos"
    assert sess.cookie_header("https://b.example/x") == "SID=dos"


def test_dict_plano_no_viaja_a_otro_host_tras_redireccion(cliente, srv):
    srv.a.rutas["/salta"] = lambda v: _r(302, headers=[("Location", srv.b.url("/eco"))])
    srv.b.rutas["/eco"] = _eco_cookies
    get = _fetcher(cliente, cookies={"SID": "solo-para-a"})
    assert get(srv.a.url("/salta")).text == "-"
    assert srv.a.de("/salta")[-1].cookies == ["SID=solo-para-a"]


def test_cookie_de_host_no_va_a_subdominio_y_la_de_dominio_si():
    sess = TalosSession([{"name": "H", "value": "1", "domain": "portal.example", "path": "/"},
                         {"name": "D", "value": "2", "domain": ".portal.example", "path": "/"},
                         {"name": "S", "value": "3", "domain": "portal.example", "path": "/", "secure": True}])
    assert sess.cookie_header("https://www.portal.example/") == "D=2"
    assert sorted(sess.cookie_header("https://portal.example/").split("; ")) == ["D=2", "H=1", "S=3"]
    assert sorted(sess.cookie_header("http://portal.example/").split("; ")) == ["D=2", "H=1"]   # Secure no va por http
    assert sess.cookie_header("https://otro.example/") is None


# ---- borrado ------------------------------------------------------------------------------------------------
def test_borrado_max_age_0_deja_de_enviarse_y_vuelve_al_navegador(cliente, srv):
    srv.a.rutas["/salir"] = lambda v: _r(200, "adios", [("Set-Cookie", "SID=; Max-Age=0; Path=/")])
    srv.a.rutas["/eco"] = _eco_cookies
    ctx = _Ctx([{"name": "SID", "value": "x", "domain": "127.0.0.1", "path": "/", "expires": -1,
                 "httpOnly": True, "secure": False, "sameSite": "Lax"}])
    sess = TalosSession.from_context(ctx)
    get = _fetcher(cliente, session=sess)
    assert get(srv.a.url("/eco")).text == "SID=x"
    resp = get(srv.a.url("/salir"))
    assert resp.talos.renewed is True
    assert get(srv.a.url("/eco")).text == "-"
    [cambio] = sess.changes()
    assert cambio["name"] == "SID" and cambio["deleted"] is True and cambio["value"] == ""
    resumen = sess.to_context(ctx)
    # Se borra con la misma cookie vencida (como Playwright 1.61), nunca con clear_cookies: en 1.50–1.60 vacía el jar.
    assert resumen["deleted"] == 1 and ctx.borradas == []
    [vencida] = ctx.agregadas
    assert (vencida["name"], vencida["value"], vencida["domain"], vencida["path"], vencida["expires"]) ==         ("SID", "", "127.0.0.1", "/", 1)
    assert vencida["httpOnly"] is True                                # las marcas de la que borra
    assert sess.changes() == []                                       # entregado: no se repite


def test_un_host_no_borra_ni_pisa_cookies_de_otro():
    sess = TalosSession([{"name": "SID", "value": "x", "domain": "127.0.0.1", "path": "/"},
                         {"name": "SSO", "value": "y", "domain": ".portal.example", "path": "/"}])
    assert sess.extract("http://127.0.0.2/", ["SID=; Domain=127.0.0.1; Max-Age=0", "SID=malo; Domain=127.0.0.1"]) \
        is False
    assert sess.extract("https://evil.example/", ["SSO=; Domain=portal.example; Max-Age=0; Path=/"]) is False
    assert sess.get("SID", "127.0.0.1") == "x" and sess.get("SSO", "portal.example") == "y"
    assert sess.changes() == []
    # El mismo borrado desde un host del dominio SÍ vale.
    assert sess.extract("https://www.portal.example/", ["SSO=; Domain=portal.example; Max-Age=0; Path=/"]) is True
    assert sess.get("SSO") is None


def test_borrar_y_volver_a_fijar_en_la_misma_respuesta_vale_lo_ultimo():
    sess = TalosSession([{"name": "SID", "value": "x", "domain": "a.example", "path": "/"}])
    sess.extract("https://a.example/", ["SID=; Max-Age=0; Path=/", "SID=nueva; Path=/"])
    assert sess.get("SID") == "nueva"
    assert [(c["value"], c.get("deleted")) for c in sess.changes()] == [("nueva", None)]
    otra = TalosSession([{"name": "SID", "value": "x", "domain": "a.example", "path": "/"}])
    otra.extract("https://a.example/", ["SID=nueva; Path=/", "SID=; Max-Age=0; Path=/"])     # al revés: borrada
    assert otra.get("SID") is None
    assert [(c["value"], c.get("deleted")) for c in otra.changes()] == [("", True)]


@pytest.mark.parametrize("set_cookie,url", [
    ("SID=renovada; Domain=a.example; Path=/", "https://www.a.example/"),      # ámbito de dominio
    ("SID=renovada; Path=/app", "https://www.a.example/app/x"),               # ámbito de ruta
])
def test_cookie_del_servidor_con_otro_ambito_gana_al_dict_plano(set_cookie, url):
    # Si la del dict plano siguiera en el jar, el servidor recibiría "SID=renovada; SID=vieja" (caso 04).
    sess = TalosSession({"SID": "vieja"})
    assert sess.cookie_header("https://www.a.example/app/x") == "SID=vieja"
    assert sess.extract(url, [set_cookie]) is True
    assert sess.cookie_header("https://www.a.example/app/x") == "SID=renovada"
    assert sess.cookie_header("https://www.a.example/app/x") == "SID=renovada"   # no se re-materializa


def test_prefijos_host_y_secure():
    sess = TalosSession()
    sess.extract("http://a.example/", ["__Host-x=1; Path=/", "__Secure-y=1; Path=/"])    # sin Secure ni https
    sess.extract("https://a.example/", ["__Host-z=1; Secure; Path=/; Domain=a.example"])  # __Host- con Domain
    assert len(sess) == 0
    sess.extract("https://a.example/", ["__Host-ok=1; Secure; Path=/", "__Secure-ok=1; Secure; Path=/"])
    assert sorted(c.name for c in sess) == ["__Host-ok", "__Secure-ok"]


# ---- atributos conservados (caso 06) ------------------------------------------------------------------------
_FED = {"name": "FedAuth", "value": "v1", "domain": ".portal.example", "path": "/", "expires": 1_900_000_000.5,
        "httpOnly": True, "secure": True, "sameSite": "None", "partitionKey": "https://portal.example"}


def test_cookies_from_context_conserva_todo_tal_cual():
    ctx = _Ctx([_FED])
    [r] = H.cookies_from_context(ctx)
    assert r == _FED                                                  # dominio con punto, marcas, partitionKey
    jar = H.jar_from_context(ctx)
    assert jar.get("FedAuth", domain=".portal.example") == "v1"


def test_renovacion_vuelve_al_navegador_con_las_marcas_de_la_original():
    ctx = _Ctx([_FED, {"name": "OTRA", "value": "z", "domain": "a.example", "path": "/", "expires": -1,
                       "httpOnly": False, "secure": False, "sameSite": "Lax"}])
    sess = TalosSession.from_context(ctx)
    # La renovación del servidor NO trae HttpOnly ni SameSite: el navegador no debe perderlos.
    assert sess.extract("https://www.portal.example/", ["FedAuth=v2; Domain=portal.example; Path=/; Secure"])
    resumen = H.cookies_to_context(ctx, sess)
    assert resumen["updated"] == 1 and resumen["deleted"] == 0
    [c] = ctx.agregadas                                               # SOLO lo cambiado (OTRA no se toca)
    assert c["name"] == "FedAuth" and c["value"] == "v2" and c["domain"] == ".portal.example"
    assert c["httpOnly"] is True and c["secure"] is True and c["sameSite"] == "None"
    assert c["partitionKey"] == "https://portal.example"


def test_ida_y_vuelta_navegador_http_navegador(cliente, srv):
    srv.a.rutas["/api"] = lambda v: _r(200, "{}", [("Set-Cookie", "SID=s2; Path=/; HttpOnly"),
                                                    ("Content-Type", "application/json")])
    ctx = _Ctx([{"name": "SID", "value": "s1", "domain": "127.0.0.1", "path": "/", "expires": -1,
                 "httpOnly": True, "secure": False, "sameSite": "Strict"},
                {"name": "B", "value": "b1", "domain": "127.0.0.2", "path": "/", "expires": -1,
                 "httpOnly": False, "secure": False, "sameSite": "Lax"}])
    req = _requester(cliente, session=TalosSession.from_context(ctx))
    resp = req("GET", srv.a.url("/api"))
    assert srv.a.de("/api")[-1].cookies == ["SID=s1"]                 # B (otro host) no viajó
    assert resp.talos.renewed is True
    resumen = H.cookies_to_context(ctx, req.session)
    assert resumen["updated"] == 1
    assert [(c["name"], c["value"], c["domain"], c["sameSite"], c["httpOnly"]) for c in ctx.agregadas] == \
        [("SID", "s2", "127.0.0.1", "Strict", True)]
    assert H.cookies_to_context(ctx, req.session)["updated"] == 0     # ya entregado


def test_cookies_to_context_con_registros_aplica_solo_diferencias():
    ctx = _Ctx([{"name": "A", "value": "1", "domain": "a.example", "path": "/", "expires": -1,
                 "httpOnly": False, "secure": False, "sameSite": "Lax"}])
    resumen = apply_records_to_context(ctx, [{"name": "A", "value": "1", "domain": "a.example", "path": "/"},
                                             {"name": "N", "value": "2", "domain": "a.example", "path": "/"}])
    assert resumen == {"added": 1, "updated": 0, "deleted": 0, "unchanged": 1}
    assert [c["name"] for c in ctx.agregadas] == ["N"]
    with pytest.raises(TypeError):
        H.cookies_to_context(ctx, {"A": "1"})                         # un dict plano no tiene ámbito


def test_cookies_planas_avisa_si_un_nombre_esta_en_dos_dominios():
    regs = [{"name": "SID", "value": "1", "domain": "a.example", "path": "/"},
            {"name": "SID", "value": "2", "domain": "b.example", "path": "/"}]
    with pytest.warns(UserWarning, match="SID"):
        H.cookies_planas(regs)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        H.cookies_planas(regs[:1])                                    # sin repetidos: sin aviso


def test_cookies_acepta_cookiejar_y_lista_de_cookie():
    jar = CookieJar()
    jar.set_cookie(Cookie(0, "J", "1", None, False, "a.example", False, False, "/", True, False, None, True, None,
                          None, {}))
    assert TalosSession(jar).cookie_header("http://a.example/") == "J=1"
    assert TalosSession(list(jar)).cookie_header("http://a.example/") == "J=1"
    with pytest.raises(TypeError):
        TalosSession(42)


def test_cookies_y_session_a_la_vez_es_un_error():
    with pytest.raises(ValueError):
        H.make_fetcher(cookies={"a": "1"}, session=TalosSession())
    with pytest.raises(TypeError):
        H.make_fetcher(session={"a": "1"})


# ---- autoenvío SSO (caso 05) --------------------------------------------------------------------------------
def _form_sso(accion: str) -> str:
    return (f'<html><body onload="document.forms[0].submit()"><form method="POST" action="{accion}">'
            f'<input type="hidden" name="wa" value="wsignin1.0"><input type="hidden" name="wresult" value="{TOKEN}">'
            f'<noscript><input type="submit" value="Continuar"></noscript></form></body></html>')


def _acs(v):
    if parse_qs(v.cuerpo).get("wresult") == [TOKEN]:
        return _r(302, headers=[("Set-Cookie", "FedAuth=ok; Path=/"), ("Location", "/panel")])
    return _r(400, "sin token")


def _panel(v):
    return _r(200, "PANEL") if "FedAuth=ok" in "; ".join(v.cookies) else _r(401, "fuera")


def test_autoenvio_permitido_llega_al_panel_sin_registrar_el_token(cliente, srv, caplog):
    srv.a.rutas["/sso"] = lambda v: _r(200, _form_sso("/acs"))
    srv.a.rutas["/acs"] = _acs
    srv.a.rutas["/panel"] = _panel
    caplog.set_level(logging.DEBUG)
    resp = _fetcher(cliente, follow_autopost=True)(srv.a.url("/sso"))
    assert resp.text == "PANEL"
    [hop] = resp.talos.autopost
    assert hop.followed is True and hop.fields == ("wa", "wresult") and hop.host == "127.0.0.1"
    assert resp.talos.autopost_pending is None
    assert srv.a.de("/acs")[-1].metodo == "POST"
    assert TOKEN not in caplog.text and "wresult" in caplog.text     # se registran NOMBRES, nunca valores


def test_autoenvio_apagado_por_defecto(cliente, srv):
    srv.a.rutas["/sso"] = lambda v: _r(200, _form_sso("/acs"))
    srv.a.rutas["/acs"] = _acs
    resp = _fetcher(cliente)(srv.a.url("/sso"))
    assert "<form" in resp.text and resp.talos.autopost == [] and srv.a.de("/acs") == []
    assert resp.talos.autopost_pending == "follow_autopost apagado"      # solo informa: no sigue nada


def test_autoenvio_apagado_pagina_normal_no_marca_pendiente(cliente, srv):
    srv.a.rutas["/hola"] = lambda v: _r(200, "<html><body>hola</body></html>")
    resp = _fetcher(cliente)(srv.a.url("/hola"))
    assert resp.talos.autopost_pending is None


def test_autoenvio_a_host_no_visto_se_niega_y_lo_dice(cliente, srv, caplog):
    srv.a.rutas["/sso"] = lambda v: _r(200, _form_sso(srv.b.url("/acs")))
    srv.b.rutas["/acs"] = _acs
    caplog.set_level(logging.DEBUG)
    resp = _fetcher(cliente, follow_autopost=True)(srv.a.url("/sso"))
    assert resp.status_code == 200 and "<form" in resp.text
    [hop] = resp.talos.autopost
    assert hop.followed is False and "host fuera" in hop.reason and hop.host == "127.0.0.2"
    assert resp.talos.autopost_pending == hop.reason                 # RN-02: quien llama sabe que no se siguió
    assert srv.b.vistas == []                                         # el token NO salió hacia 127.0.0.2
    assert TOKEN not in caplog.text


def test_autoenvio_a_host_permitido_explicitamente(cliente, srv):
    srv.a.rutas["/sso"] = lambda v: _r(200, _form_sso(srv.b.url("/acs")))
    srv.b.rutas["/acs"] = _acs
    srv.b.rutas["/panel"] = _panel
    resp = _fetcher(cliente, follow_autopost=True, autopost_hosts=["127.0.0.2"])(srv.a.url("/sso"))
    assert resp.text == "PANEL" and resp.talos.autopost[0].followed is True
    assert srv.b.de("/acs")[-1].cab.get("origin") == srv.a.base


def test_autoenvio_a_host_ya_visto_en_la_cadena(cliente, srv):
    # a → (302) b → a muestra el formulario hacia b: b ya está en la cadena, se sigue sin lista explícita.
    srv.a.rutas["/inicio"] = lambda v: _r(302, headers=[("Location", srv.b.url("/idp"))])
    srv.b.rutas["/idp"] = lambda v: _r(302, headers=[("Location", srv.a.url("/sso"))])
    srv.a.rutas["/sso"] = lambda v: _r(200, _form_sso(srv.b.url("/acs")))
    srv.b.rutas["/acs"] = _acs
    srv.b.rutas["/panel"] = _panel
    resp = _fetcher(cliente, follow_autopost=True)(srv.a.url("/inicio"))
    assert resp.text == "PANEL"


class _RespFalsa:
    def __init__(self, status=200, text="", headers=None, url=""):
        self.status_code, self.text, self.url = status, text, url
        self.headers = dict(headers or {"content-type": "text/html"})


def test_autoenvio_que_degrada_https_a_http_se_niega():
    pedidas = []

    def one(metodo, url, cab, cuerpo, timeout):
        pedidas.append((metodo, url))
        return _RespFalsa(200, _form_sso("http://idp.example/acs"), url=url)

    resp = send(one, TalosSession(), "GET", "https://idp.example/sso", follow_autopost=True,
                autopost_hosts=["idp.example"])
    assert pedidas == [("GET", "https://idp.example/sso")]           # el POST por http jamás salió
    assert resp.talos.autopost[0].followed is False and "https→http" in resp.talos.autopost_pending


def test_detect_autopost_exige_formulario_oculto_y_senal():
    base = "https://a.example/x"
    assert detect_autopost(_form_sso("/acs"), base).action == "https://a.example/acs"
    # campo visible (pide datos a una persona) → no es autoenvío
    assert detect_autopost('<form method="post" action="/l"><input name="wresult" type="hidden" value="1">'
                           '<input name="usuario"></form>', base) is None
    # sin señal de envío automático ni campos SSO → no
    assert detect_autopost('<form method="post" action="/l"><input type="hidden" name="x" value="1"></form>',
                           base) is None
    # script que envía + <base href>
    html = ('<head><base href="https://b.example/sub/"></head><form method="post" action="acs">'
            '<input type="hidden" name="x" value="1"></form><script>document.forms[0].submit();</script>')
    assert detect_autopost(html, base).action == "https://b.example/sub/acs"


# ---- credenciales en saltos ---------------------------------------------------------------------------------
def test_authorization_y_cookie_explicita_no_viajan_a_otro_origen(cliente, srv):
    srv.a.rutas["/mismo"] = lambda v: _r(302, headers=[("Location", "/eco")])
    srv.a.rutas["/fuera"] = lambda v: _r(302, headers=[("Location", srv.b.url("/eco"))])
    srv.a.rutas["/eco"] = lambda v: _r(200, v.cab.get("authorization", "-"))
    srv.b.rutas["/eco"] = lambda v: _r(200, v.cab.get("authorization", "-") + "|" + ("|".join(v.cookies) or "-"))
    req = _requester(cliente)
    cab = {"Authorization": "Bearer t0k", "Cookie": "manual=1"}
    assert req("GET", srv.a.url("/mismo"), headers=cab).text == "Bearer t0k"     # mismo origen: se conserva
    assert req("GET", srv.a.url("/fuera"), headers=cab).text == "-|-"            # otro origen: fuera las dos
    assert srv.a.de("/fuera")[-1].cab.get("authorization") == "Bearer t0k"


# ---- Retry-After y clasificación del freno (caso 07) --------------------------------------------------------
def test_parse_retry_after_segundos_fecha_tope_e_ilegible():
    ahora = 1_800_000_000.0
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after(" 0 ") == 0.0
    assert parse_retry_after(formatdate(ahora + 90, usegmt=True), now=ahora) == 90.0
    assert parse_retry_after(formatdate(ahora - 90, usegmt=True), now=ahora) == 0.0      # fecha pasada
    assert parse_retry_after("86400") == 600.0                                           # acotado
    assert parse_retry_after("86400", cap=None) == 86400.0
    for malo in (None, "", "-5", "1.5", "pronto", "١٢"):
        assert parse_retry_after(malo) is None


def test_classify_failure():
    def r(status, body="", ra=None):
        return _RespFalsa(status, body, {"retry-after": ra} if ra else {"content-type": "text/html"})
    assert classify_failure(r(403)) == (False, None)                                     # 403 a secas: permanente
    assert classify_failure(r(403, ra="5")) == (True, 5.0)
    assert classify_failure(r(403, "<title>Attention Required! | Cloudflare</title>")) == (True, None)
    assert classify_failure(r(403, "bloqueo propio"), waf_signatures=("bloqueo propio",)) == (True, None)
    assert classify_failure(r(429, ra="7")) == (True, 7.0)
    assert classify_failure(r(503)) == (True, None)
    assert classify_failure(r(404, ra="5")) == (False, None)                             # Retry-After solo 403/429/503


def test_retry_after_llega_al_resultado_del_transporte(cliente, srv):
    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport
    srv.a.rutas["/api"] = lambda v: {
        "waf": _r(403, "<html>The request is blocked.</html>"),
        "ra": _r(403, "freno", [("Retry-After", "4")]),
        "fecha": _r(503, "", [("Retry-After", formatdate(time.time() + 30, usegmt=True))]),
        "seco": _r(403, "prohibido"),
    }[v.query["q"][0]]
    recipe = Recipe(name="r", fields=[Field(name="estado", optional=False)],
                    transport=Transport(method="GET", url=srv.a.url("/api?q={query}"), kind="json",
                                        map={"estado": ["estado"]}))
    waf = replay_transport(recipe, query="waf")
    assert waf.status == 403 and waf.transient is True and waf.retry_after_s is None
    ra = replay_transport(recipe, query="ra")
    assert ra.transient is True and ra.retry_after_s == 4.0
    fecha = replay_transport(recipe, query="fecha")
    assert fecha.transient is True and 20.0 <= fecha.retry_after_s <= 31.0
    seco = replay_transport(recipe, query="seco")
    assert seco.transient is False and seco.retry_after_s is None


def test_retry_after_llega_al_resultado_del_fast_path(cliente, srv):
    pytest.importorskip("selectolax")
    from talos.fastpath import http_extract
    from talos.recipe import Recipe
    srv.a.rutas["/buscar"] = lambda v: _r(429, "despacio", [("Retry-After", "9")])
    r = Recipe("r", start_url=srv.a.url("/buscar?q={query}"), params=["query"])
    r.goto(srv.a.url("/buscar?q={query}")).wait("load")
    r.add_field("titulo", selector="h1")
    res = http_extract(r, query="x")
    assert res.ok is False and res.status == 429 and res.transient is True and res.retry_after_s == 9.0


# ---- elección del cliente -----------------------------------------------------------------------------------
def test_talos_http_client_fuerza_el_cliente(monkeypatch):
    for nombre in ("httpx", "curl_cffi"):
        pytest.importorskip(nombre)
        monkeypatch.setenv("TALOS_HTTP_CLIENT", nombre)
        assert H.make_fetcher()[0] == nombre and H.make_requester()[0] == nombre
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "otro")
    with pytest.warns(RuntimeWarning, match="TALOS_HTTP_CLIENT"):
        assert H.make_fetcher()[0] == "curl_cffi"                                        # orden por defecto


def test_talos_http_client_forzado_y_no_instalado_no_cae_al_otro(monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    monkeypatch.setattr(H, "_disponible", lambda cliente, proxy: cliente != "httpx")
    assert H.make_fetcher() is None and H.make_requester() is None
