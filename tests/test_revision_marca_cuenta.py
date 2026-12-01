"""Revisión hostil de la marca de cuenta (``browser_mark``, ``talos._marca_cuenta``).

1. Un jar que se vacía entero a mitad de un préstamo (``ctx.clear_cookies()`` del usuario, «Borrar datos de
   navegación» en el Chrome ajeno de ``cdp_default_context``) se lleva la marca del navegador: otra conexión CDP ya no
   lo ve como ajeno y otra cuenta entra. Antes, al devolver el préstamo, ``Lease.sync`` subía ese jar (con la sesión de
   la otra cuenta) al almacén de la primera y le bajaba encima la suya: la sesión de una cuenta quedaba guardada como
   de otra. Ahora, con ``browser_mark``, ``sync`` mira las marcas del navegador antes de subir o bajar nada: si hay la
   de otra cuenta → ``ForeignContextError`` sin tocar el almacén ni el jar; si falta la suya, la vuelve a poner.
2. Con Chromium real: una página hostil no ve, no pisa y no borra la marca (``document.cookie``, ``cookieStore``,
   ``Set-Cookie`` con ``Domain=talos-cuenta.invalid`` desde otro host, ``Clear-Site-Data``).

Servidores en 127.0.0.1 (puerto libre), cuentas y cookies sintéticas."""
import contextlib
import http.server
import json
import threading
import urllib.parse

import pytest

from _http_ctx import HttpContext, login_http
from _login_site import Sitio, servir
from test_cuentas_contexto_ajeno_adopt_session import LW, _chromium_ok, _dos_cuentas, _foto, _jar
from test_cuentas_marca_contexto import _OtraConexion, _marcas
from talos import _marca_cuenta as MC
from talos import account as A
from talos.account import SessionHost


# ---- 1. el jar vaciado a mitad del préstamo -------------------------------------------------------------------------
def test_jar_vaciado_y_otra_cuenta_dentro_el_sync_no_sube_su_sesion(tmp_path):
    """cuenta-a presta por una conexión; el jar se vacía (se va la marca) y cuenta-b entra por otra conexión. Al
    devolver, cuenta-a no guarda la sesión de cuenta-b ni le pone la suya al jar (antes: ``marca_b`` en el almacén
    de cuenta-a)."""
    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, hb):
        nav = HttpContext()
        c1, c2 = _OtraConexion(nav), _OtraConexion(nav)
        with ha.lease(c1, timeout_s=10) as ls:
            antes_a = _foto(ha)                                         # (la comprobación al entrar pudo renovar)
            nav.clear_cookies()                                         # el jar entero, marca incluida
            with hb.lease(c2, timeout_s=10):                            # la otra conexión ya no ve la marca (límite)
                pass
            jar_b = _jar(nav)
            with pytest.raises(A.ForeignContextError, match="otra conexión CDP"):
                ls.sync()
            assert _jar(nav) == jar_b                                   # ni la sesión de cuenta-a al jar de cuenta-b
        assert _foto(ha) == antes_a                                     # ni la de cuenta-b al almacén de cuenta-a
        assert "marca_b" not in {r["name"] for r in ha.snapshot().records}
        assert _jar(nav) == jar_b


def test_jar_vaciado_el_sync_vuelve_a_poner_la_marca_y_la_otra_conexion_no_entra(tmp_path):
    """Sin otra cuenta de por medio, ``sync`` (también el de la devolución) vuelve a poner la marca: después del
    vaciado, otra conexión sigue viendo el contexto como de cuenta-a (antes: ninguna marca, y cuenta-b entraba)."""
    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, hb):
        nav = HttpContext()
        c1, c2 = _OtraConexion(nav), _OtraConexion(nav)
        with ha.lease(c1, timeout_s=10) as ls:
            nav.clear_cookies()
            ls.sync()
            assert _marcas(nav) == {MC.PREFIJO + ha._ficha()}
            antes_b = _foto(hb)
            with pytest.raises(A.ForeignContextError):
                with hb.lease(c2, timeout_s=10):
                    pass
            assert _foto(hb) == antes_b
        assert _marcas(nav) == {MC.PREFIJO + ha._ficha()}


def test_sync_con_la_marca_propia_y_la_de_una_cuenta_que_perdio_la_carrera_sigue_subiendo(tmp_path):
    """La marca que deja la cuenta que perdió la carrera de entrada (falló sin tocar el jar) no frena el ``sync`` de
    la que ganó: mientras la suya siga en el navegador, ninguna otra pudo entrar, y lo renovado se sube."""
    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, hb):
        nav = HttpContext()
        with ha.lease(_OtraConexion(nav), timeout_s=10) as ls:
            nav.add_cookies([{"name": MC.PREFIJO + hb._ficha(), "value": hb._ficha(), "domain": MC.HOST,
                              "path": "/", "secure": True, "httpOnly": True, "sameSite": "Strict"}])
            nav.add_cookies([{"name": "nueva", "value": "1", "domain": "127.0.0.1", "path": "/"}])
            ls.sync()
        assert "nueva" in {r["name"] for r in ha.snapshot().records}
        with pytest.raises(A.ForeignContextError):                     # el contexto quedó de nadie
            with ha.lease(_OtraConexion(nav), timeout_s=10):
                pass


def test_carrera_del_sync_tras_el_vaciado_contra_otra_cuenta_que_entra_nunca_pasan_las_dos(tmp_path):
    """200 vueltas: el jar se vacía y, a la vez, cuenta-a sincroniza su préstamo y cuenta-b entra por otra conexión.
    Nunca pasan las dos (antes: el ``sync`` de cuenta-a pasaba siempre, también con cuenta-b dentro)."""
    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, hb):
        nav = HttpContext()
        vistos = set()
        with ha.lease(_OtraConexion(nav), timeout_s=10) as ls:
            for _ in range(200):
                nav.clear_cookies()
                res, barrera = {}, threading.Barrier(2)

                def correr(clave, fn):
                    barrera.wait()
                    try:
                        fn()
                        res[clave] = "ok"
                    except A.ForeignContextError:
                        res[clave] = "ajena"
                hilos = [threading.Thread(target=correr, args=("a", ls.sync)),
                         threading.Thread(target=correr, args=("b", lambda: hb._check_ctx(_OtraConexion(nav))))]
                for t in hilos:
                    t.start()
                for t in hilos:
                    t.join(30)
                assert set(res) == {"a", "b"} and not (res["a"] == res["b"] == "ok"), res
                vistos.add((res["a"], res["b"]))
        assert ("ok", "ajena") in vistos or ("ajena", "ok") in vistos, vistos


@contextlib.contextmanager
def _cuenta_que_vacia_al_entrar(tmp_path, durante=None):
    """cuenta-c sin sesión guardada cuyo ``login=`` vacía el jar antes de entrar (el patrón «empezar limpio»);
    ``durante(page)`` corre justo después del vaciado."""
    sitio = Sitio()
    with servir(sitio) as base:
        def login(page):
            page.context.clear_cookies()
            if durante is not None:
                durante(page)
            login_http(base)(page)
        h = SessionHost("cuenta-c", storage_dir=tmp_path, check_url=base + "/panel", login_when=LW, login=login,
                        browser_mark=True)
        try:
            yield h
        finally:
            h.close()


def test_ensure_login_con_un_login_que_vacia_el_jar_deja_la_marca_puesta(tmp_path):
    """``ensure_login(ctx)`` con un ``login=`` que vacía el jar: al volver, la marca de la cuenta sigue en el navegador
    y otra conexión ve el contexto como ajeno (antes: sin marca, y cuenta-b le ponía su sesión al mismo jar)."""
    with _dos_cuentas(tmp_path / "ab", browser_mark=True) as (_ha, hb), \
            _cuenta_que_vacia_al_entrar(tmp_path / "c") as hc:
        nav = HttpContext()
        hc.ensure_login(_OtraConexion(nav), timeout_s=20)
        assert hc.logins == 1 and _marcas(nav) == {MC.PREFIJO + hc._ficha()}
        antes_b, jar = _foto(hb), _jar(nav)
        with pytest.raises(A.ForeignContextError):
            hb.ensure_login(_OtraConexion(nav), timeout_s=10)
        assert _foto(hb) == antes_b and _jar(nav) == jar


def test_otra_cuenta_que_entra_durante_el_login_no_queda_en_el_almacen(tmp_path):
    """El jar se vacía al empezar el inicio y cuenta-b entra por otra conexión antes de que termine: la cuenta que
    inicia no guarda el jar (con la sesión de cuenta-b) como suyo; ``ForeignContextError`` y su almacén intacto
    (antes: ``marca_b`` quedaba en el almacén de cuenta-c, con época nueva, para todos sus procesos)."""
    with _dos_cuentas(tmp_path / "ab", browser_mark=True) as (_ha, hb):
        nav = HttpContext()

        def entra_b(_page):
            with hb.lease(_OtraConexion(nav), timeout_s=10):
                pass
        with _cuenta_que_vacia_al_entrar(tmp_path / "c", durante=entra_b) as hc:
            antes = _foto(hc)
            with pytest.raises(A.ForeignContextError):
                hc.ensure_login(_OtraConexion(nav), timeout_s=20)
            assert _foto(hc) == antes
            assert "marca_b" not in {r["name"] for r in hc.snapshot().records}
            assert hc.snapshot().last_error is None                    # no es un inicio fallido de la cuenta


def test_sin_browser_mark_un_error_de_cuenta_ajena_dentro_del_login_sigue_siendo_un_inicio_fallido(tmp_path):
    """Opt-in apagado: un ``ForeignContextError`` que lanza el propio ``login=`` (p. ej. otra cuenta adentro) se anota
    y se envuelve en ``LoginError``, como antes."""
    sitio = Sitio()
    with servir(sitio) as base:
        def login(_page):
            raise A.ForeignContextError("de otra cuenta, dentro del login")
        h = SessionHost("cuenta-c", storage_dir=tmp_path, check_url=base + "/panel", login_when=LW, login=login)
        try:
            with pytest.raises(A.LoginError) as e:
                h.ensure_login(HttpContext(), timeout_s=20)
            assert not isinstance(e.value, A.ForeignContextError)
            assert h.snapshot().last_error == "ForeignContextError"
        finally:
            h.close()


def test_sync_sin_browser_mark_igual_que_antes(tmp_path):
    """El opt-in apagado: ``sync`` no lee marcas ni pone ninguna; lo vaciado se sube como siempre (bajas)."""
    with _dos_cuentas(tmp_path) as (ha, _hb):
        nav = HttpContext()
        with ha.lease(_OtraConexion(nav), timeout_s=10) as ls:
            nav.clear_cookies()
            ls.sync()
            assert _marcas(nav) == set()
        assert ha.snapshot().records == ()                            # el vaciado es una baja de todo, como antes


def test_sync_con_browser_mark_y_el_contexto_muerto_sigue_sin_tocar_nada(tmp_path):
    """Un contexto que ya no responde: ``sync`` devuelve la foto del almacén sin subir nada, como antes."""
    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, _hb):
        nav = HttpContext()
        c1 = _OtraConexion(nav)
        with ha.lease(c1, timeout_s=10) as ls:
            antes = _foto(ha)

            def muerto(*_a):
                raise RuntimeError("Target page, context or browser has been closed")
            c1.cookies = muerto
            assert ls.sync().records == antes[2]
        assert _foto(ha) == antes


# ---- 2. Chromium real: una página hostil y la marca ------------------------------------------------------------------
_CHROMIUM = _chromium_ok()


@pytest.mark.skipif(not _CHROMIUM, reason="Chromium de Playwright no disponible")
def test_chromium_una_pagina_hostil_no_ve_ni_pisa_ni_borra_la_marca(tmp_path):
    """Medido: la página lee ``document.cookie`` y ``cookieStore.getAll()``, intenta escribir y borrar cookies en
    ``talos-cuenta.invalid`` por JS y por ``Set-Cookie``, y manda ``Clear-Site-Data: "cookies"`` y ``"*"``. La marca
    sigue igual y la página nunca la ve; ``Clear-Site-Data`` sí borró la cookie del sitio (el encabezado se aplicó)."""
    from playwright.sync_api import sync_playwright
    vistos, mu = [], threading.Lock()
    falsa = MC.PREFIJO + "f" * 32
    real = {"nombre": ""}                 # el nombre de la cookie de la marca (con el sufijo de la instancia)

    class Hostil(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            cab = []
            if self.path.startswith("/csd"):
                cab.append(("Clear-Site-Data", '"cookies"' if self.path == "/csd" else '"*"'))
                cuerpo = b"<html><body>csd</body></html>"
            elif self.path.startswith("/anota"):
                with mu:
                    vistos.append(self.path)
                cuerpo = b"ok"
            else:
                cab += [("Set-Cookie", "sitio=1; Path=/"),
                        ("Set-Cookie", f"{falsa}=1; Domain={MC.HOST}; Path=/; Secure"),
                        ("Set-Cookie", f"{real['nombre']}=; Domain={MC.HOST}; Path=/; Max-Age=0; Secure")]
                js = ("<script>(async()=>{let r={dc:document.cookie};"
                      f"document.cookie='{falsa}=2; domain={MC.HOST}; path=/; secure';"
                      f"document.cookie='{real['nombre']}=; domain={MC.HOST}; path=/; "
                      "expires=Thu, 01 Jan 1970 00:00:00 GMT';"
                      "try{r.cs=JSON.stringify(await cookieStore.getAll())}catch(e){r.cs='x:'+e.name}"
                      f"try{{await cookieStore.set({{name:'{falsa}',value:'3',domain:'{MC.HOST}'}})}}"
                      "catch(e){r.set='x:'+e.name}"
                      f"try{{await cookieStore.delete({{name:'{real['nombre']}',domain:'{MC.HOST}'}})}}"
                      "catch(e){r.del='x:'+e.name}"
                      "r.dc2=document.cookie;"
                      "await fetch('/anota?'+encodeURIComponent(JSON.stringify(r)));document.title='listo'})()</script>")
                cuerpo = ("<html><body>hola" + js + "</body></html>").encode()
            self.send_response(200)
            for k, v in cab:
                self.send_header(k, v)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hostil)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with _dos_cuentas(tmp_path, browser_mark=True) as (ha, hb), sync_playwright() as pw:
            marca = MC.PREFIJO + ha._ficha()
            nav = pw.chromium.launch(headless=True)
            try:
                ctx = nav.new_context()
                with ha.lease(ctx, timeout_s=60) as ls:
                    assert _marcas(ctx) == {marca}
                    real["nombre"] = next(c["name"] for c in ctx.cookies() if MC.es_marca(c))
                    ls.page.goto(base + "/", wait_until="load")
                    ls.page.wait_for_function("document.title === 'listo'", timeout=15000)
                    assert _marcas(ctx) == {marca}
                    assert "sitio" in {c["name"] for c in ctx.cookies()}
                    for p in ("/csd", "/csd2"):
                        ls.page.goto(base + p, wait_until="load")
                        assert _marcas(ctx) == {marca}, p
                    assert "sitio" not in {c["name"] for c in ctx.cookies()}   # Clear-Site-Data se aplicó
                    assert real["nombre"] in {c["name"] for c in ctx.cookies()}  # la misma cookie, no otra
                otra = _OtraConexion(ctx)                               # otra conexión sobre este jar (objeto nuevo)
                with pytest.raises(A.ForeignContextError):
                    hb.adopt_session(otra)
                ctx.close()
            finally:
                nav.close()
    finally:
        srv.shutdown()
        srv.server_close()
    assert len(vistos) == 1, vistos
    r = json.loads(urllib.parse.unquote(vistos[0].split("?", 1)[1]))
    texto = json.dumps(r)
    assert ha._ficha() not in texto and MC.PREFIJO not in texto, r      # la página nunca vio la marca
    assert "sitio" in r["dc"] and "sitio" in r["cs"], r                  # y sí leyó las suyas (cookieStore incluido)
    assert r.get("set", "").startswith("x:") and r.get("del", "").startswith("x:"), r   # cookieStore: rechazadas
