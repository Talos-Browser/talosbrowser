"""Contexto de navegador FALSO que navega por HTTP de verdad (el cliente de Talos) contra el sitio local: tiene
``cookies()``/``add_cookies()``/``clear_cookies()``/``new_page()`` como Playwright, sin Chromium. Sirve para probar
:mod:`talos.account` en hilos y en subprocesos sin abrir navegadores."""
from __future__ import annotations

import threading
from urllib.parse import urlsplit

from talos.cookiesession import TalosSession, _clave_nav
from talos.http import make_requester


class HttpContext:
    def __init__(self):
        self._mu = threading.Lock()
        self.jar: dict = {}
        self.pages: list = []
        self.closed = False
        self.dead = False                      # True = el «navegador» murió: cookies() lanza, como Playwright

    def cookies(self):
        if self.dead:
            raise RuntimeError("Target page, context or browser has been closed")
        with self._mu:
            return [dict(r) for r in self.jar.values()]

    def add_cookies(self, cookies):
        for c in cookies:
            c = dict(c)
            if "url" in c:
                u = urlsplit(c.pop("url"))
                c.setdefault("domain", u.hostname)
            c.setdefault("path", "/")
            c.setdefault("expires", -1)
            c.setdefault("httpOnly", False)
            c.setdefault("secure", False)
            c.setdefault("sameSite", "Lax")
            with self._mu:
                self.jar[_clave_nav(c)] = c

    def clear_cookies(self, name=None, domain=None, path=None):
        with self._mu:
            for k in list(self.jar):
                r = self.jar[k]
                if ((name is None or r["name"] == name) and (domain is None or r["domain"] == domain)
                        and (path is None or r["path"] == path)):
                    del self.jar[k]

    def value(self, name):
        return next((r["value"] for r in self.cookies() if r["name"] == name), None)

    def new_page(self):
        p = HttpPage(self)
        self.pages.append(p)
        return p

    def close(self):
        self.closed = True


class HttpPage:
    def __init__(self, ctx: HttpContext):
        self.context = ctx
        self.url = "about:blank"
        self.html = ""
        self.closed = False
        self.visits: list = []

    def _req(self, method, url, body=None):
        sess = TalosSession(self.context.cookies())
        _n, req = make_requester(session=sess)
        resp = req(method, url, lang="es-CO", timeout=10, body=body,
                   content_type="application/x-www-form-urlencoded" if body else None)
        for r in sess.changes():
            if r.get("deleted"):
                self.context.clear_cookies(name=r["name"], domain=r["domain"], path=r["path"])
            else:
                self.context.add_cookies([r])
        self.visits.append(url)
        self.url = resp.talos.urls[-1]
        self.html = resp.text
        return resp

    def goto(self, url, **kw):
        return self._req("GET", url)

    def post(self, url, body):
        return self._req("POST", url, body)

    def content(self):
        return self.html

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_selector(self, selector, **k):
        if selector.lstrip("#.") not in self.html:
            raise TimeoutError(selector)

    def close(self):
        self.closed = True


def login_http(base: str):
    """``login(page)`` sintético para :class:`talos.account.SessionHost` con estos dobles."""
    def _login(page):
        page.goto(base + "/login")
        page.post(base + "/login", "u=demo&p=demo")
    return _login
