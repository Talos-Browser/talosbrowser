"""La sesión de una cuenta viaja entre navegador y HTTP (``TalosSession`` + ``httpflow``).

Hallazgos cubiertos (cada prueba falla con el código de ``integracion-tt`` y pasa con el arreglo):

  * una URL con ``usuario:clave@host`` dejaba la cookie con el dominio ``usuario:clave@host`` (la clave dentro de los
    registros y de lo que vuelve al navegador) y no volvía a ``host``;
  * un host IDN (``ñandú.test``) no casaba con las cookies del navegador, que las guarda en punycode;
  * ``Expires`` anterior a 1970 no borraba la cookie (quedaba de sesión) y ``01-Jan-70`` valía 2070;
  * ``Domain=0.0.1`` en un host IP (``10.0.0.1``) lo aceptaba y la cookie viajaba a ``20.0.0.1``.

Las de red corren con LOS DOS clientes (``curl_cffi`` y ``httpx``, forzados con ``TALOS_HTTP_CLIENT``) contra un servidor
local en 127.0.0.1 con puerto libre. Valores inventados.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import http as H
from talos.cookiesession import TalosSession


class _Srv:
    def __init__(self):
        self.vistas: list = []
        srv = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # noqa: D401
                pass

            def do_GET(self):
                srv.vistas.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                cabs = []
                if self.path == "/login":
                    cabs = [("Set-Cookie", "sid=abc; Path=/"), ("Set-Cookie", "otra=uno; Path=/")]
                elif self.path == "/borra70":
                    cabs = [("Set-Cookie", "sid=; Path=/; Expires=Thu, 01-Jan-70 00:00:01 GMT")]
                elif self.path == "/borra1969":
                    cabs = [("Set-Cookie", "otra=; Path=/; Expires=Wed, 31-Dec-1969 23:59:59 GMT")]
                elif self.path == "/borra1900":
                    cabs = [("Set-Cookie", "sid=; Path=/; Expires=Mon, 01-Jan-1900 00:00:00 GMT")]
                cuerpo = b"ok"
                self.send_response(200)
                for k, v in cabs:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.httpd.daemon_threads = True
        self.puerto = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, ruta: str, userinfo: str = "") -> str:
        return f"http://{userinfo}127.0.0.1:{self.puerto}{ruta}"

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def srv():
    s = _Srv()
    yield s
    s.cerrar()


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    pytest.importorskip("curl_cffi" if request.param == "curl_cffi" else "httpx")
    return request.param


def _fetcher(**kw):
    r = H.make_fetcher(**kw)
    assert r is not None
    return r[1]


def _cookies_de(vista) -> str:
    return vista[1].get("cookie", "")


# ---- usuario:clave@ en la URL ------------------------------------------------------------------------------
def test_url_con_credenciales_no_las_mete_en_el_dominio_de_la_cookie(srv, cliente):
    get = _fetcher()
    get(srv.url("/login", "usuario:clave123@"), timeout=5)
    regs = get.session.to_records()
    assert {r["name"] for r in regs} == {"sid", "otra"}
    assert {r["domain"] for r in regs} == {"127.0.0.1"}
    assert "clave123" not in repr(regs) and "clave123" not in repr(get.session.changes())


def test_url_con_credenciales_la_cookie_vuelve_con_y_sin_ellas(srv, cliente):
    get = _fetcher()
    get(srv.url("/login", "usuario:clave123@"), timeout=5)
    get(srv.url("/eco", "usuario:clave123@"), timeout=5)         # la misma URL con credenciales
    get(srv.url("/eco"), timeout=5)                              # y la misma sesión sin ellas
    assert "sid=abc" in _cookies_de(srv.vistas[1])
    assert "sid=abc" in _cookies_de(srv.vistas[2])


def test_cookie_del_navegador_llega_a_una_url_con_credenciales(srv, cliente):
    ses = TalosSession([{"name": "sid", "value": "del-navegador", "domain": "127.0.0.1", "path": "/", "expires": -1}])
    get = _fetcher(session=ses)
    get(srv.url("/eco", "u:p@"), timeout=5)
    assert "sid=del-navegador" in _cookies_de(srv.vistas[0])


@pytest.mark.parametrize("url", ["https://u:p@a.test/x", "https://u:p@a.test:8443/x", "https://a.test:/x",
                                 "https://A.TEST:443/x"])
def test_cookie_se_guarda_para_el_host_sin_credenciales_ni_puerto(url):
    s = TalosSession()
    assert s.extract(url, ["a=1; Path=/"]) is True
    assert [(r["name"], r["domain"]) for r in s.to_records()] == [("a", "a.test")]
    assert s.cookie_header("https://a.test/") == "a=1"


# ---- IDN ---------------------------------------------------------------------------------------------------
def test_cookie_del_navegador_en_punycode_aplica_al_host_unicode():
    s = TalosSession([{"name": "z", "value": "1", "domain": "xn--and-6ma2c.test", "path": "/", "expires": -1}])
    assert s.cookie_header("https://ñandú.test/") == "z=1"
    assert s.cookie_header("https://xn--and-6ma2c.test/") == "z=1"
    assert s.cookie_header("https://otro.test/") is None


def test_set_cookie_de_host_idn_se_guarda_en_punycode():
    s = TalosSession()
    s.extract("https://ñandú.test/", ["a=1; Path=/"])
    assert [r["domain"] for r in s.to_records()] == ["xn--and-6ma2c.test"]
    assert s.cookie_header("https://xn--and-6ma2c.test/") == "a=1"


# ---- Expires -----------------------------------------------------------------------------------------------
def test_expires_con_anio_de_dos_cifras_70_borra_por_http(srv, cliente):
    get = _fetcher()
    get(srv.url("/login"), timeout=5)
    assert get.session.get("sid") == "abc"
    get(srv.url("/borra70"), timeout=5)
    assert get.session.get("sid") is None
    get(srv.url("/eco"), timeout=5)
    assert "sid" not in _cookies_de(srv.vistas[-1])
    assert "otra=uno" in _cookies_de(srv.vistas[-1])                 # la otra sigue
    borrados = [r for r in get.session.changes() if r.get("deleted")]
    assert [r["name"] for r in borrados] == ["sid"]                  # y el navegador se entera del borrado


@pytest.mark.parametrize("ruta,nombre", [("/borra1969", "otra"), ("/borra1900", "sid")])
def test_expires_anterior_a_1970_borra_por_http(srv, cliente, ruta, nombre):
    get = _fetcher()
    get(srv.url("/login"), timeout=5)
    get(srv.url(ruta), timeout=5)
    assert get.session.get(nombre) is None
    get(srv.url("/eco"), timeout=5)
    assert nombre + "=" not in _cookies_de(srv.vistas[-1])


def test_expires_futuro_conserva_su_fecha_y_el_de_dos_cifras_vale_2049():
    s = TalosSession()
    s.extract("https://a.test/", ["a=1; Path=/; Expires=Fri, 01 Jan 2100 00:00:00 GMT",
                                  "b=2; Path=/; Expires=Fri, 01-Jan-49 00:00:00 GMT",
                                  "c=3; Path=/; Expires=Sat, 31-Dec-99 23:59:59 GMT",
                                  "d=4; Path=/; Expires=sin-fecha"])
    por_nombre = {r["name"]: r["expires"] for r in s.to_records()}
    assert por_nombre["a"] == 4102444800
    assert por_nombre["b"] == 2493072000                              # 2049-01-01, no 1949
    assert "c" not in por_nombre                                      # 1999: vencida
    assert por_nombre["d"] == -1                                      # ilegible: de sesión, como en un navegador


def test_max_age_manda_sobre_un_expires_anterior_a_1970():
    s = TalosSession()
    s.extract("https://a.test/", ["a=1; Path=/; Max-Age=3600; Expires=Wed, 31-Dec-1969 23:59:59 GMT"])
    assert s.cookie_header("https://a.test/") == "a=1"


# ---- Domain= en un host IP -----------------------------------------------------------------------------------
def test_domain_parcial_en_host_ip_no_viaja_a_otras_ip():
    s = TalosSession()
    assert s.extract("http://10.0.0.1/", ["a=1; Domain=0.0.1; Path=/"]) is False
    assert s.cookie_header("http://20.0.0.1/") is None
    assert s.cookie_header("http://10.0.0.1/") is None


def test_domain_igual_a_la_ip_sigue_valiendo():
    s = TalosSession()
    assert s.extract("http://127.0.0.1:8000/", ["a=1; Domain=127.0.0.1; Path=/"]) is True
    assert s.cookie_header("http://127.0.0.1:9000/") == "a=1"
    assert s.cookie_header("http://127.0.0.2/") is None


def test_domain_normal_de_nombre_sigue_igual():
    s = TalosSession()
    s.extract("https://sub.a.test/", ["a=1; Domain=a.test; Path=/"])
    assert s.cookie_header("https://otro.a.test/") == "a=1"
    assert s.cookie_header("https://b.test/") is None


# ---- lo que no se puede entregar al navegador no frena el resto --------------------------------------------------
class _CtxQueRechaza:
    """Doble de ``BrowserContext``: ``add_cookies`` rechaza como Chromium (vencimiento pasado del año 9999 o ruta sin '/')."""

    def __init__(self):
        self.puestas: list = []

    def cookies(self):
        return []

    def add_cookies(self, lista):
        for c in lista:
            if c.get("expires", -1) > 253402300799 or not str(c.get("path", "/")).startswith("/"):
                raise RuntimeError("BrowserContext.add_cookies: Cookie should have a valid expires/path")
        self.puestas.extend(lista)


def test_max_age_absurdo_se_acota_y_llega_al_navegador():
    s = TalosSession()
    s.extract("https://a.test/", ["g=2; Max-Age=99999999999999; Path=/", "ok=3; Path=/"])
    ctx = _CtxQueRechaza()
    resumen = s.to_context(ctx)
    assert resumen == {"added": 2, "updated": 0, "deleted": 0, "unchanged": 0}
    assert {c["name"] for c in ctx.puestas} == {"g", "ok"}
    assert max(c["expires"] for c in ctx.puestas if "expires" in c) <= 253402300799
    assert s.renewed is False                                   # se dio por entregado


def test_path_sin_barra_inicial_usa_la_ruta_por_defecto():
    s = TalosSession()
    s.extract("https://a.test/dir/x", ["p=1; Path=dir", "q=2; Path=/otra"])
    por_nombre = {r["name"]: r["path"] for r in s.to_records()}
    assert por_nombre == {"p": "/dir", "q": "/otra"}
    assert s.cookie_header("https://a.test/dir/y") == "p=1"


def test_una_cookie_que_el_navegador_rechaza_no_deja_sin_entregar_a_las_demas():
    from talos.cookiesession import apply_records_to_context
    ctx = _CtxQueRechaza()
    regs = [{"name": "mala", "value": "1", "domain": "a.test", "path": "dir", "expires": -1},
            {"name": "buena", "value": "2", "domain": "a.test", "path": "/", "expires": -1}]
    resumen = apply_records_to_context(ctx, regs)
    assert [c["name"] for c in ctx.puestas] == ["buena"]
    assert resumen == {"added": 2, "updated": 0, "deleted": 0, "unchanged": 0, "rejected": 1}


def test_contexto_cerrado_sigue_subiendo_el_error():
    from talos.cookiesession import apply_records_to_context

    class _Cerrado:
        def cookies(self):
            return []

        def add_cookies(self, lista):
            raise RuntimeError("Target page, context or browser has been closed")

    regs = [{"name": "a", "value": "1", "domain": "a.test", "path": "/"},
            {"name": "b", "value": "2", "domain": "a.test", "path": "/"}]
    with pytest.raises(RuntimeError):
        apply_records_to_context(_Cerrado(), regs)


def test_entrega_sin_rechazos_no_agrega_la_clave_rejected():
    from talos.cookiesession import apply_records_to_context
    ctx = _CtxQueRechaza()
    r = apply_records_to_context(ctx, [{"name": "a", "value": "1", "domain": "a.test", "path": "/"}])
    assert r == {"added": 1, "updated": 0, "deleted": 0, "unchanged": 0}


def test_chromium_real_acepta_lo_acotado():
    sync = pytest.importorskip("playwright.sync_api")
    try:
        pw = sync.sync_playwright().start()
        nav = pw.chromium.launch()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"sin Chromium ({type(exc).__name__})")
    try:
        ctx = nav.new_context()
        s = TalosSession()
        s.extract("https://a.test/dir/x", ["p=1; Path=dir", "g=2; Max-Age=99999999999999; Path=/", "ok=3; Path=/"])
        s.to_context(ctx)
        assert {c["name"] for c in ctx.cookies()} == {"p", "g", "ok"}
        assert s.renewed is False
    finally:
        nav.close()
        pw.stop()


def test_livesession_no_guarda_las_cookies_propias_del_sitio(tmp_path):
    """``LiveSession`` hereda ``talos_site_cookies`` del contexto: ``save()`` no escribe en el perfil la cookie de
    ``Config.site_cookies`` (la de la sesión sí)."""
    from talos.livesession import LiveSession
    from tests.test_livesession import FakeCtx
    ctx = FakeCtx([dict(name="waf", value="propia"), dict(name="sid", value="s1")])
    ctx.talos_site_cookies = frozenset({("waf", "127.0.0.1", "/")})
    live = LiveSession(ctx)
    ruta = tmp_path / "s.bin"
    live.save(ruta, allow_plaintext=True)
    leida = TalosSession.load(ruta, allow_plaintext=True)
    assert {r["name"] for r in leida.to_records()} == {"sid"}
