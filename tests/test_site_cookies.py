"""``Config.site_cookies``: una cookie propia que Talos manda SOLO a tu sitio (navegador y HTTP) y nunca guarda.

Montaje: el sitio A en 127.0.0.1 y un tercero B en 127.0.0.2, con puerto libre y datos sintéticos. A recibe la cookie
al navegar y en su XHR; B nunca, ni por una redirección desde A, ni por una imagen o un fetch que la página de A le
pida. Al cerrar el contexto la cookie no queda en el perfil: al reabrir sin la opción (también con
``persist_session_cookies`` o ``browser_model="shared"``) no se manda, aunque el sitio la haya renovado.
"""
from __future__ import annotations

import contextlib
import http.server
import threading
import warnings
from pathlib import Path

import pytest

from talos.config import Config, ConfigWarning, Headless
from talos.sitecookies import normalize

VALOR = "S3CR3T-paso-7f2c"          # sintético
NOMBRE = "talos_paso"


# ---- validación ----------------------------------------------------------------------------------------------
def test_apagado_por_defecto():
    assert Config().site_cookies == []


def test_forma_url_y_forma_domain():
    c = normalize([{"name": NOMBRE, "value": VALOR, "url": "https://Mi-Sitio.test/algo/x"},
                   {"name": "otra", "value": VALOR, "domain": ".mi-sitio.test"},
                   {"name": "tres", "value": VALOR, "domain": "admin.mi-sitio.test", "path": "/panel",
                    "httpOnly": False, "sameSite": "Strict"}])
    assert c[0] == {"name": NOMBRE, "value": VALOR, "domain": "mi-sitio.test", "path": "/", "httpOnly": True,
                    "secure": True, "sameSite": "Lax"}
    assert c[1]["domain"] == ".mi-sitio.test" and c[1]["secure"] is True and c[1]["path"] == "/"
    assert c[2]["path"] == "/panel" and c[2]["httpOnly"] is False and c[2]["sameSite"] == "Strict"
    assert normalize([{"name": "a", "value": VALOR, "url": "http://127.0.0.1:8000/"}])[0]["secure"] is False
    assert normalize([{"name": "a", "value": VALOR, "domain": ".bücher.test"}])[0]["domain"] == ".xn--bcher-kva.test"


@pytest.mark.parametrize("malo", [
    "talos_paso=x",
    {"name": NOMBRE, "value": VALOR, "url": "https://a.test/"},                    # un dict suelto, no una lista
    [{"name": NOMBRE, "value": VALOR}],                                            # sin url ni domain
    [{"name": NOMBRE, "value": VALOR, "url": "https://a.test/", "domain": "a.test"}],
    [{"name": NOMBRE, "value": VALOR, "url": "https://a.test/", "expires": 2_000_000_000}],
    [{"name": NOMBRE, "value": VALOR, "url": "ftp://a.test/"}],
    [{"name": NOMBRE, "value": VALOR + ";x", "url": "https://a.test/"}],
    [{"name": NOMBRE, "value": VALOR + "\n", "url": "https://a.test/"}],
    [{"name": NOMBRE, "value": "", "url": "https://a.test/"}],
    [{"name": "con espacio", "value": VALOR, "url": "https://a.test/"}],
    [{"name": NOMBRE, "value": VALOR, "domain": "https://a.test"}],
    [{"name": NOMBRE, "value": VALOR, "domain": "a.test:443"}],
    [{"name": NOMBRE, "value": VALOR, "url": "http://[::1]:8000/"}],
    [{"name": NOMBRE, "value": VALOR, "url": "https://a.test/", "path": "panel"}],
    [{"name": NOMBRE, "value": VALOR, "url": "https://a.test/", "secure": "true"}],
    [{"name": NOMBRE, "value": VALOR, "url": "https://a.test/", "sameSite": "lax"}],
    [{"name": NOMBRE, "value": VALOR, "url": "http://a.test/", "sameSite": "None"}],
    [{"name": NOMBRE, "value": VALOR, "url": "https://a.test/"}, {"name": NOMBRE, "value": "x", "domain": "a.test"}],
])
def test_mal_formada_es_value_error_sin_el_valor(malo):
    with pytest.raises(ValueError) as e:
        Config(site_cookies=malo)
    assert VALOR not in str(e.value)


@pytest.mark.parametrize("dominio", [".com", ".example", ".co.uk", ".web", "..com"])
def test_domain_sufijo_publico_o_de_una_etiqueta_se_rechaza(dominio):
    """Con punto delante la cookie va a los subdominios: con «.com» iría a TODOS los sitios .com, no a «ese host»
    (hallado en f8 con hypothesis). El mismo criterio que TalosSession aplica a un Domain= de la red."""
    with pytest.raises(ValueError, match="sufijo público") as e:
        Config(site_cookies=[{"name": NOMBRE, "value": VALOR, "domain": dominio}])
    assert VALOR not in str(e.value)


def test_domain_de_un_sitio_o_de_loopback_sigue_valiendo():
    for dominio in (".mi-sitio.com", ".a.example", ".localhost", "com", "web"):
        assert normalize([{"name": NOMBRE, "value": VALOR, "domain": dominio}])[0]["domain"] == dominio


def test_el_valor_no_sale_en_el_repr():
    cfg = Config(site_cookies=[{"name": NOMBRE, "value": VALOR, "url": "https://mi-sitio.test/"}])
    assert VALOR not in repr(cfg) and "site_cookies" not in repr(cfg)


def test_http_fuera_de_loopback_avisa_y_en_loopback_no():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        Config(site_cookies=[{"name": NOMBRE, "value": VALOR, "url": "http://127.0.0.1:8000/"},
                             {"name": "b", "value": VALOR, "url": "http://localhost:8000/"},
                             {"name": "c", "value": VALOR, "url": "https://mi-sitio.test/"}])
    assert not [x for x in w if issubclass(x.category, ConfigWarning)]
    with pytest.warns(ConfigWarning, match="viaja en claro"):
        Config(site_cookies=[{"name": NOMBRE, "value": VALOR, "url": "http://mi-sitio.test/"}])
    with pytest.raises(ValueError, match="viaja en claro"):
        Config(strict_config=True, site_cookies=[{"name": NOMBRE, "value": VALOR, "domain": "mi-sitio.test",
                                                  "secure": False}])


# ---- servidores ----------------------------------------------------------------------------------------------
@contextlib.contextmanager
def _servidor(host, manejar):
    """``(base, vistas)``: ``vistas`` = ``[(ruta, cabecera Cookie)]`` de cada petición."""
    vistas: list = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            vistas.append((self.path, self.headers.get("Cookie") or ""))
            manejar(self)

    srv = http.server.ThreadingHTTPServer((host, 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://{host}:{srv.server_address[1]}", vistas
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _resp(h, cuerpo: bytes, status=200, ctype="text/html; charset=utf-8", extra=()):
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(cuerpo)))
    for k, v in extra:
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(cuerpo)


_ARTICULO = ("<html><head><title>Nota</title></head><body><article><h1>Nota sintetica</h1>"
             + "<p>Parrafo de relleno con texto suficiente para que la lectura por HTTP lo acepte como contenido.</p>" * 8
             + "</article></body></html>").encode()


@contextlib.contextmanager
def _sitios():
    """A (127.0.0.1) y B (127.0.0.2). La portada de A pide a B una imagen y un fetch, y a sí misma un XHR."""
    def manejar_b(h):
        if h.path.split("?")[0] == "/fin":
            _resp(h, _ARTICULO)
        else:
            _resp(h, b'{"ok": 1}', ctype="application/json")
    with _servidor("127.0.0.2", manejar_b) as (b, vistas_b):
        def manejar_a(h):
            ruta = h.path.split("?")[0]
            if ruta == "/salta":
                _resp(h, b"", 302, extra=[("Location", b + "/fin")])
            elif ruta == "/articulo":
                _resp(h, _ARTICULO)
            elif ruta == "/renueva":                    # el sitio renueva la cookie como persistente
                _resp(h, b"<p>renovada</p>", extra=[("Set-Cookie", f"{NOMBRE}=renovada; Max-Age=3600; Path=/")])
            elif ruta == "/api":
                _resp(h, b'{"sku": "SKU-1", "nombre": "Producto sintetico"}', ctype="application/json")
            elif ruta == "/ld":
                _resp(h, b'<html><head><script type="application/ld+json">{"sku": "SKU-1"}</script></head>'
                         b'<body><p id="sku">SKU-1</p></body></html>')
            else:
                _resp(h, (f"<html><body><h1>Portada</h1><p id='sku'>SKU-1</p><p id='x'></p><img src='{b}/img.png'>"
                          f"<script>fetch('/xhr').then(r=>r.text()).then(t=>document.getElementById('x').textContent=t);"
                          f"fetch('{b}/api',{{credentials:'include'}}).catch(()=>0)</script></body></html>").encode())
        with _servidor("127.0.0.1", manejar_a) as (a, vistas_a):
            yield a, vistas_a, b, vistas_b


def _con_cookie(vistas) -> list:
    return [ruta for ruta, cookie in vistas if NOMBRE in cookie]


# ---- navegador (Chromium real) --------------------------------------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


_CHROMIUM = _chromium_ok()
sin_chromium = pytest.mark.skipif(not _CHROMIUM, reason="Chromium de Playwright no disponible")


def _cfg(tmp_path, a=None, **kw):
    propias = [{"name": NOMBRE, "value": VALOR, "url": a + "/"}] if a else []
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                  min_delay_ms=0, max_delay_ms=0, nav_timeout_ms=10_000, site_cookies=propias, **kw)


def _visitar(pg, url):
    pg.goto(url)
    with contextlib.suppress(Exception):
        pg.wait_for_load_state("networkidle", timeout=5000)


def _no_la_guardan_la_cuenta_ni_la_sesion(ctx, tmp_path):
    """Lo que ``SessionHost`` lee del contexto para guardarlo en la cuenta no la trae; ``TalosSession.from_context``
    la lleva en memoria (el HTTP de esa sesión también pasa) pero ``save`` no la escribe."""
    from talos.account import _leer_contexto
    from talos.cookiesession import TalosSession
    assert ctx.talos_site_cookies
    assert NOMBRE not in {r["name"] for r in _leer_contexto(ctx)}
    sesion = TalosSession.from_context(ctx)
    assert NOMBRE in {r["name"] for r in sesion.to_records()}
    ruta = sesion.save(tmp_path / "sesion.bin", allow_plaintext=True)
    assert NOMBRE not in {r["name"] for r in TalosSession.load(ruta, allow_plaintext=True).to_records()}


@sin_chromium
@pytest.mark.parametrize("modelo", ["persistent", "shared"])
@pytest.mark.parametrize("renovar", [False, True])
def test_solo_el_sitio_la_recibe_y_no_queda_en_el_perfil(tmp_path, modelo, renovar):
    """Sin renovar, la cookie sigue siendo de sesión al cerrar (la guardaría ``persist_session_cookies``); renovada
    con ``Max-Age`` es persistente (la guardaría el perfil de Chromium o el estado de ``shared``)."""
    from talos.browser import TalosBrowser
    with _sitios() as (a, vistas_a, b, vistas_b):
        with TalosBrowser(_cfg(tmp_path, a, browser_model=modelo, persist_session_cookies=True)) as tb:
            with tb.context("cuenta_a") as ctx:
                pg = ctx.new_page()
                _visitar(pg, a + "/")
                _visitar(pg, a + "/salta")                              # redirección de A a B
                if renovar:
                    _visitar(pg, a + "/renueva")                        # el sitio la renueva como persistente
                assert NOMBRE in {c["name"] for c in ctx.cookies()}
                _no_la_guardan_la_cuenta_ni_la_sesion(ctx, tmp_path)
        assert {"/", "/xhr", "/salta"} <= set(_con_cookie(vistas_a))
        assert {"/img.png", "/api", "/fin"} <= {ruta for ruta, _c in vistas_b}  # B sí recibió esas peticiones…
        assert _con_cookie(vistas_b) == []                                    # …pero nunca la cookie

        vistas_a.clear()
        with TalosBrowser(_cfg(tmp_path, None, browser_model=modelo, persist_session_cookies=True)) as tb:
            with tb.context("cuenta_a") as ctx:
                assert NOMBRE not in {c["name"] for c in ctx.cookies()}
                _visitar(ctx.new_page(), a + "/")
        assert vistas_a and _con_cookie(vistas_a) == []


@sin_chromium
def test_apagado_el_contexto_no_recibe_nada(tmp_path):
    from talos.browser import TalosBrowser
    with _sitios() as (a, vistas_a, _b, vistas_b):
        with TalosBrowser(_cfg(tmp_path)) as tb:
            with tb.context("cuenta_a") as ctx:
                _visitar(ctx.new_page(), a + "/")
                assert ctx.cookies() == []
    assert vistas_a and _con_cookie(vistas_a) == [] and _con_cookie(vistas_b) == []


@sin_chromium
def test_contexto_ajeno_por_cdp_queda_como_estaba(tmp_path):
    """``cdp_default_context``: el Chrome es del dueño. Talos pone la cookie mientras trabaja y al soltarlo devuelve
    la que el dueño ya tenía con esa misma clave."""
    from test_browser_cdp import chrome_ajeno

    from talos.browser import TalosBrowser
    with _sitios() as (a, vistas_a, _b, vistas_b), chrome_ajeno() as (cdp, _proc):
        cfg = Config(cdp_url=cdp, cdp_default_context=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e",
                     site_cookies=[{"name": NOMBRE, "value": VALOR, "url": a + "/"}])
        with TalosBrowser(cfg) as tb:
            dueno = tb._cdp.contexts[0]
            dueno.add_cookies([{"name": NOMBRE, "value": "del-dueno", "url": a + "/"}])
            with tb.context() as ctx:
                _visitar(ctx.new_page(), a + "/")
            quedan = [c for c in dueno.cookies() if c["name"] == NOMBRE]
            assert [c["value"] for c in quedan] == ["del-dueno"]
    assert VALOR in " ".join(c for _r, c in vistas_a) and _con_cookie(vistas_b) == []


# ---- vías HTTP sin navegador -----------------------------------------------------------------------------------
def test_read_por_http_la_manda_al_sitio_y_no_tras_redirigir(tmp_path):
    from talos import Talos
    with _sitios() as (a, vistas_a, _b, vistas_b):
        t = Talos(config=_cfg(tmp_path, a))
        for url in (a + "/articulo", a + "/salta"):
            r = t.read(url, prefer_http=True)
            assert r.ok and r.meta.get("path") == "http", r.meta
    assert _con_cookie(vistas_a) == ["/articulo", "/salta"]
    assert [r for r, _c in vistas_b] == ["/fin"] and _con_cookie(vistas_b) == []


def test_read_por_http_apagado_no_manda_nada(tmp_path):
    from talos import Talos
    with _sitios() as (a, vistas_a, _b, _vb):
        r = Talos(config=_cfg(tmp_path)).read(a + "/articulo", prefer_http=True)
        assert r.ok and r.meta.get("path") == "http", r.meta
    assert vistas_a == [("/articulo", "")]


def _runner(tmp_path, a, **kw):
    from talos import Talos
    from talos.runner import RecipeRunner
    return RecipeRunner(Talos(config=_cfg(tmp_path, a, prefer_http=True, **kw)))


def test_fast_path_del_runner(tmp_path):
    from talos.recipe import Field, Recipe
    with _sitios() as (a, vistas_a, _b, vistas_b):
        r = Recipe(name="f", start_url=a + "/", fields=[Field(name="sku", selector="#sku", optional=False)]).goto(a + "/")
        res = _runner(tmp_path, a)._try_fast_path(r, "", {})
        assert res is not None and res.data["sku"] == "SKU-1"
        r2 = Recipe(name="f", start_url=a + "/salta",
                    fields=[Field(name="sku", selector="#sku", optional=False)]).goto(a + "/salta")
        _runner(tmp_path, a)._try_fast_path(r2, "", {})
        _runner(tmp_path, None)._try_fast_path(r, "", {})
    assert _con_cookie(vistas_a) == ["/", "/salta"]               # la tercera, apagada, sin cookie
    assert _con_cookie(vistas_b) == []


def test_json_embebido_del_runner(tmp_path):
    from talos.recipe import Field, Recipe
    with _sitios() as (a, vistas_a, _b, _vb):
        r = Recipe(name="e", start_url=a + "/ld", fields=[Field(name="sku", selector="#sku", optional=False)],
                   embedded={"map": {"sku": ["ld:0", "sku"]}}).goto(a + "/ld")
        res = _runner(tmp_path, a, embedded_json=True)._try_embedded(r, "", {})
        assert res is not None and res.data["sku"] == "SKU-1"
        _runner(tmp_path, None, embedded_json=True)._try_embedded(r, "", {})
    assert _con_cookie(vistas_a) == ["/ld"]


def test_transporte_aprendido_del_runner(tmp_path):
    from talos.recipe import Field, Recipe, Transport
    with _sitios() as (a, vistas_a, _b, _vb):
        r = Recipe(name="t", start_url=a + "/", fields=[Field(name="sku", selector="#sku")],
                   transport=Transport(url=a + "/api?q={query}", kind="json", map={"sku": ["sku"]}))
        res = _runner(tmp_path, a)._try_transport(r, "x", {})
        assert res is not None and res.data["sku"] == "SKU-1"
        _runner(tmp_path, None)._try_transport(r, "x", {})
    assert [ruta.split("?")[0] for ruta in _con_cookie(vistas_a)] == ["/api"]
