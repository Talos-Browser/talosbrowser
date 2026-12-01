"""Borrar una cookie del navegador nunca vacía el jar entero.

En Playwright 1.50–1.60 (y patchright de esas versiones), ``clear_cookies(name=...)`` lee el jar, lo vacía ENTERO y
vuelve a poner lo leído. En ese hueco se pierde la cookie que el sitio ponga, las peticiones salen sin sesión y otra
conexión ve el jar vacío, sin la marca de ``Config.account_browser_mark``. Talos borra cada cookie con ella misma
vencida (como Playwright 1.61 por dentro), en ``apply_records_to_context`` (y ``LiveSession``) y en
``sitecookies.remove``. Aquí, un doble con el ``clear_cookies`` de 1.50–1.60 y Chromium real."""
from __future__ import annotations

import time

import pytest

from talos.cookiesession import apply_records_to_context
from talos.sitecookies import keys, normalize, remove


class _CtxViejo:
    """Contexto con el ``clear_cookies(name=...)`` de Playwright 1.50–1.60: vacía el jar y vuelve a poner lo que no
    coincide. ``vaciado`` dice si el jar quedó vacío en algún momento."""

    def __init__(self, cookies):
        self.jar = {self._clave(c): dict(c) for c in cookies}
        self.vaciado = False

    @staticmethod
    def _clave(c):
        return (c["name"], c["domain"], c.get("path") or "/")

    def cookies(self):
        return [dict(c) for c in self.jar.values()]

    def add_cookies(self, cookies):
        for c in cookies:
            c = dict(c)
            if "url" in c:
                c["domain"] = c.pop("url").split("//", 1)[1].split("/", 1)[0]
            c.setdefault("path", "/")
            if 0 <= float(c.get("expires", -1)) < time.time():     # vencida: Chromium borra la de su clave
                self.jar.pop(self._clave(c), None)
            else:
                self.jar[self._clave(c)] = c

    def clear_cookies(self, name=None, domain=None, path=None):
        leidas = self.cookies()
        self.jar.clear()
        self.vaciado = True
        self.add_cookies([c for c in leidas if not ((name is None or c["name"] == name)
                                                     and (domain is None or c["domain"] == domain)
                                                     and (path is None or c["path"] == path))])


def _c(nombre, dominio="mi-sitio.test", path="/", **extra):
    return dict({"name": nombre, "value": "v", "domain": dominio, "path": path, "expires": -1,
                 "httpOnly": False, "secure": False, "sameSite": "Lax"}, **extra)


def test_apply_records_borra_sin_vaciar_el_jar():
    ctx = _CtxViejo([_c("sesion"), _c("sale"), _c("sale", "otro.test")])
    r = apply_records_to_context(ctx, [dict(_c("sale"), value="", deleted=True)])
    assert r["deleted"] == 1
    assert not ctx.vaciado
    assert sorted(ctx.jar) == [("sale", "otro.test", "/"), ("sesion", "mi-sitio.test", "/")]


def test_site_cookies_remove_quita_sin_vaciar_el_jar():
    propias = normalize([{"name": "waf", "value": "x", "url": "https://mi-sitio.test/"}])
    ctx = _CtxViejo([_c("sesion"), _c("waf"), _c("waf", path="/renovada"), _c("waf", "otro.test")])
    remove(ctx, keys(propias))
    assert not ctx.vaciado
    assert sorted(ctx.jar) == [("sesion", "mi-sitio.test", "/"), ("waf", "otro.test", "/")]


# ---- Chromium real ----------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def chromium():
    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        pytest.skip("Playwright no disponible")
    pw = sync_playwright().start()
    try:
        b = pw.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001
        pw.stop()
        pytest.skip("Chromium de Playwright no disponible")
    yield b
    b.close()
    pw.stop()


def test_chromium_borra_cada_forma_de_cookie_con_ella_vencida(chromium):
    """Una cookie de host, una de dominio, una de otra ruta, ``__Host-``, ``__Secure-`` y ``HttpOnly`` se borran con
    la cookie vencida que arma Talos desde lo que devuelve ``ctx.cookies()``; las demás quedan."""
    ctx = chromium.new_context()
    try:
        ctx.add_cookies([
            {"name": "host", "value": "1", "url": "https://borra.test/"},
            {"name": "dom", "value": "1", "domain": ".borra.test", "path": "/"},
            {"name": "ruta", "value": "1", "domain": "borra.test", "path": "/sub"},
            {"name": "__Host-s", "value": "1", "url": "https://borra.test/", "secure": True},
            {"name": "__Secure-x", "value": "1", "domain": "borra.test", "path": "/", "secure": True},
            {"name": "ho", "value": "1", "domain": "borra.test", "path": "/", "httpOnly": True},
            {"name": "queda", "value": "1", "domain": "borra.test", "path": "/"},
            {"name": "host", "value": "1", "url": "https://otro.test/"},
        ])
        sale = {"host", "dom", "ruta", "__Host-s", "__Secure-x", "ho"}
        borrar = [dict(c, value="", deleted=True) for c in ctx.cookies()
                  if c["name"] in sale and c["domain"].lstrip(".") == "borra.test"]
        assert len(borrar) == len(sale)
        r = apply_records_to_context(ctx, borrar)
        assert r["deleted"] == len(sale)
        assert sorted((c["name"], c["domain"]) for c in ctx.cookies()) == [("host", "otro.test"),
                                                                            ("queda", "borra.test")]
    finally:
        ctx.close()


def test_chromium_site_cookies_remove(chromium):
    propias = normalize([{"name": "waf", "value": "x", "url": "https://mi-sitio.test/"}])
    ctx = chromium.new_context()
    try:
        ctx.add_cookies([dict(c) for c in propias] + [
            {"name": "waf", "value": "r", "domain": ".mi-sitio.test", "path": "/otra"},
            {"name": "sesion", "value": "1", "url": "https://mi-sitio.test/"},
            {"name": "waf", "value": "ajena", "url": "https://otro.test/"},
        ])
        remove(ctx, keys(propias))
        assert sorted((c["name"], c["domain"]) for c in ctx.cookies()) == [("sesion", "mi-sitio.test"),
                                                                            ("waf", "otro.test")]
    finally:
        ctx.close()
