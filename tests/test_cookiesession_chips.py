"""Cookies particionadas (CHIPS) en el traspaso navegador ↔ HTTP (:mod:`talos.cookiesession`, :mod:`talos.http`,
:mod:`talos.livesession`).

Medido en Chromium con Playwright 1.61: ``context.cookies()`` da la partición como ``partitionKey`` (el sitio de nivel
superior, p. ej. ``https://a.test``) más ``_crHasCrossSiteAncestor``; ``add_cookies`` sin ese bit lo pone en ``True``
(otra partición: la de un iframe de terceros); ``clear_cookies(name, domain, path)`` borra la cookie en TODAS las
particiones, y una cookie vencida con su clave exacta borra solo esa. El HTTP de Talos pide como quien abre la URL
arriba: su nivel superior es el sitio de la propia URL. Dominios ``.test`` (reservados) y respuestas servidas por
``route.fulfill``: nada sale a la red. Valores sintéticos."""
from __future__ import annotations

import time

import pytest

from talos import http as H
from talos.cookiesession import TalosSession, apply_records_to_context

EXP = time.time() + 3600


def _reg(nombre, valor, pk=None, ancestro=None, dominio="embed.test"):
    r = {"name": nombre, "value": valor, "domain": dominio, "path": "/", "expires": EXP, "httpOnly": False,
         "secure": True, "sameSite": "None"}
    if pk is not None:
        r["partitionKey"] = pk
        if ancestro is not None:
            r["_crHasCrossSiteAncestor"] = ancestro
    return r


PROPIA = _reg("sid", "viejo", "https://embed.test", False)      # fijada con Partitioned arriba, en embed.test
DE_A = _reg("tp", "deA", "https://a.test", True)                # fijada por un iframe de embed.test dentro de a.test
DE_B = _reg("tp", "deB", "https://b.test", True)


def _enviadas(s, url):
    h = s.cookie_header(url)
    return sorted(h.split("; ")) if h else []


class _CtxChips:
    """Doble de ``BrowserContext`` con particiones como Chromium (lo medido arriba)."""

    def __init__(self, regs=()):
        self.store: dict = {}
        self.llamadas: list = []
        self.add_cookies(list(regs))
        self.llamadas.clear()

    @staticmethod
    def _clave(c):
        pk = c.get("partitionKey")
        return (c["name"], c["domain"], c.get("path") or "/", pk,
                c.get("_crHasCrossSiteAncestor", True) if pk is not None else None)

    def cookies(self):
        return [dict(r) for r in self.store.values()]

    def add_cookies(self, cookies):
        self.llamadas.append("add_cookies")
        for c in cookies:
            r = dict(c)
            if "url" in r:
                r["domain"] = r.pop("url").split("//", 1)[1].split("/", 1)[0]
            r.setdefault("path", "/")
            if r.get("partitionKey") is not None:
                r.setdefault("_crHasCrossSiteAncestor", True)
            k = self._clave(r)
            if 0 <= float(r.get("expires", -1)) < time.time():
                self.store.pop(k, None)                       # vencida: borra SOLO su clave
            else:
                self.store[k] = r

    def clear_cookies(self, name=None, domain=None, path=None):
        self.llamadas.append("clear_cookies")
        for k in list(self.store):                            # todas las particiones
            if (name is None or k[0] == name) and (domain is None or k[1] == domain) \
                    and (path is None or k[2] == path):
                del self.store[k]

    def valores(self, nombre):
        return sorted((r["value"], r.get("partitionKey"), r.get("_crHasCrossSiteAncestor"))
                      for r in self.store.values() if r["name"] == nombre)


# ---- envío ----------------------------------------------------------------------------------------------------
def test_particionada_bajo_otro_sitio_no_viaja_en_una_peticion_directa():
    s = TalosSession([PROPIA, DE_A, DE_B, _reg("u", "1"),
                      _reg("dom", "d", "https://embed.test", False, dominio=".embed.test"),
                      _reg("anidada", "x", "https://embed.test", True)])
    assert _enviadas(s, "https://embed.test/") == ["dom=d", "sid=viejo", "u=1"]
    assert _enviadas(s, "https://api.embed.test/") == ["dom=d"]
    # Un registro sin el bit (de otra fuente): decide el sitio.
    s2 = TalosSession([_reg("sinbit", "v", "https://embed.test"), _reg("ajena", "a", "https://a.test")])
    assert _enviadas(s2, "https://embed.test/") == ["sinbit=v"]


def test_jar_from_context_no_lleva_particiones_ajenas():
    pytest.importorskip("httpx")
    jar = H.jar_from_context(_CtxChips([PROPIA, DE_A, _reg("u", "1")]))
    assert sorted(c.name for c in jar.jar) == ["sid", "u"]


# ---- identidad: (nombre, dominio, ruta, partición) -------------------------------------------------------------
def test_la_misma_cookie_en_dos_particiones_no_se_pisa():
    s = TalosSession([DE_A, DE_B])
    esperado = [("deA", "https://a.test"), ("deB", "https://b.test")]
    assert sorted((r["value"], r["partitionKey"]) for r in s.to_records()) == esperado
    assert sorted((r["value"], r["partitionKey"]) for r in TalosSession(s).to_records()) == esperado
    assert sorted(c.value for c in s.to_cookiejar()) == ["deA", "deB"]


# ---- vuelta al navegador ----------------------------------------------------------------------------------------
def test_la_renovacion_vuelve_a_su_particion_con_el_bit_de_ancestro():
    ctx = _CtxChips([PROPIA])
    s = TalosSession.from_context(ctx)
    assert s.to_records()[0]["_crHasCrossSiteAncestor"] is False
    assert s.extract("https://embed.test/", ["sid=nuevo; Secure; SameSite=None; Partitioned; Path=/; Max-Age=3600"])
    assert H.cookies_to_context(ctx, s)["updated"] == 1
    assert ctx.valores("sid") == [("nuevo", "https://embed.test", False)]


@pytest.mark.parametrize("conocida", [False, True], ids=["sitio-por-heuristica", "sitio-ya-visto"])
def test_cookie_partitioned_nueva_por_http_vuelve_bajo_el_sitio_de_la_peticion(conocida):
    ctx = _CtxChips([PROPIA] if conocida else [])
    s = TalosSession.from_context(ctx)
    assert s.extract("https://api.embed.test/x", ["n=1; Secure; SameSite=None; Partitioned; Path=/; Max-Age=3600"])
    [r] = [r for r in s.changes() if r["name"] == "n"]
    assert (r["partitionKey"], r["_crHasCrossSiteAncestor"]) == ("https://embed.test", False)
    assert "n=1" in _enviadas(s, "https://api.embed.test/")
    H.cookies_to_context(ctx, s)
    assert ctx.valores("n") == [("1", "https://embed.test", False)]


def test_una_respuesta_no_renueva_ni_borra_la_particion_de_otro_sitio():
    ctx = _CtxChips([DE_A, DE_B])
    s = TalosSession.from_context(ctx)
    s.extract("https://embed.test/", ["tp=X; Secure; SameSite=None; Path=/; Max-Age=3600"])
    assert sorted((r["value"], r.get("partitionKey")) for r in s.to_records()) == \
        [("X", None), ("deA", "https://a.test"), ("deB", "https://b.test")]
    H.cookies_to_context(ctx, s)
    assert ctx.valores("tp") == [("X", None, None), ("deA", "https://a.test", True), ("deB", "https://b.test", True)]
    s.extract("https://embed.test/", ["tp=; Secure; SameSite=None; Path=/; Max-Age=0"])
    H.cookies_to_context(ctx, s)
    assert ctx.valores("tp") == [("deA", "https://a.test", True), ("deB", "https://b.test", True)]


def test_borrar_en_el_navegador_no_arrasa_las_otras_particiones():
    ctx = _CtxChips([_reg("tp", "sin"), DE_A])
    borrar = [{"name": "tp", "value": "", "domain": "embed.test", "path": "/", "deleted": True}]
    assert apply_records_to_context(ctx, borrar)["deleted"] == 1
    assert ctx.valores("tp") == [("deA", "https://a.test", True)]
    # Sin otra partición de ese nombre, dominio y ruta: también con la cookie vencida, nunca con clear_cookies (en
    # Playwright 1.50–1.60 vacía el jar entero un momento).
    ctx2 = _CtxChips([_reg("tp", "sin")])
    assert apply_records_to_context(ctx2, borrar)["deleted"] == 1
    assert ctx2.valores("tp") == [] and ctx2.llamadas == ["add_cookies"]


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


@pytest.fixture
def ctx_real(chromium):
    ctx = chromium.new_context()
    ctx.add_cookies([PROPIA, DE_A, DE_B])
    yield ctx
    try:
        ctx.close()
    except Exception:  # noqa: BLE001
        pass


def _doc_cookie(ctx, arriba, iframe=None):
    """``document.cookie`` que ve una página abierta ARRIBA en ``arriba`` (o el de un iframe ``iframe`` dentro de
    ella): lo que Chromium manda y deja leer en esa partición."""
    pg = ctx.new_page()

    def servir(route):
        u = route.request.url
        cuerpo = "<html><body>ok</body></html>"
        if iframe and u.startswith(arriba) and not u.startswith(iframe):
            cuerpo = f"<html><body><iframe src='{iframe}'></iframe></body></html>"
        route.fulfill(status=200, content_type="text/html", body=cuerpo)

    try:
        pg.route("**/*", servir)
        pg.goto(arriba)
        marco = pg.main_frame if not iframe else next(f for f in pg.frames if f.url.startswith(iframe))
        v = marco.evaluate("document.cookie")
        return sorted(v.split("; ")) if v else []
    finally:
        pg.close()


_RESPUESTA = ["sid=nuevo; Secure; SameSite=None; Partitioned; Path=/; Max-Age=3600",
              "nueva=1; Secure; SameSite=None; Partitioned; Path=/; Max-Age=3600",
              "tp=; Secure; SameSite=None; Path=/; Max-Age=0"]


def _comprobar_navegador(ctx):
    assert _doc_cookie(ctx, "https://embed.test/") == ["nueva=1", "sid=nuevo"]
    assert _doc_cookie(ctx, "https://a.test/", "https://embed.test/marco") == ["tp=deA"]
    assert _doc_cookie(ctx, "https://b.test/", "https://embed.test/marco") == ["tp=deB"]
    sid = sorted((c["value"], c.get("partitionKey"), c.get("_crHasCrossSiteAncestor"))
                 for c in ctx.cookies() if c["name"] == "sid")
    assert sid == [("nuevo", "https://embed.test", False)]


def test_ida_y_vuelta_con_chromium_respeta_las_particiones(ctx_real):
    assert _doc_cookie(ctx_real, "https://embed.test/") == ["sid=viejo"]
    s = TalosSession.from_context(ctx_real)
    assert len(s) == 3
    assert _enviadas(s, "https://embed.test/") == ["sid=viejo"]
    assert s.extract("https://embed.test/", _RESPUESTA)
    H.cookies_to_context(ctx_real, s)
    _comprobar_navegador(ctx_real)


def test_livesession_con_chromium_respeta_las_particiones(ctx_real):
    from talos.livesession import LiveSession
    with LiveSession(ctx_real) as live:
        assert _enviadas(live, "https://embed.test/") == ["sid=viejo"]
        assert live.extract("https://embed.test/", _RESPUESTA)
        _comprobar_navegador(ctx_real)
