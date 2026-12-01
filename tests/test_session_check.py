"""Caso 09: comprobación de la sesión por HTTP (``check_http``), ``Recipe.session_check`` y el latido. Servidor local
en 127.0.0.1 (puerto libre) con sesión sintética que vence por inactividad y se renueva en cada petición."""
import socket
import threading
import time

import pytest

from _fakes import FakePage, FakeTalos
from _http_ctx import HttpContext
from _login_site import Sitio, servir
from talos.cookiesession import TalosSession
from talos.recipe import GOTO, Field, Recipe, Step
from talos.runner import RecipeRunner
from talos.sessioncheck import Heartbeat, check_http, keepalive, login_matcher

LW = "url:/login"


def _sesion_valida(sitio, base):
    tok = sitio.iniciar()
    return TalosSession([{"name": "sid", "value": tok, "domain": "127.0.0.1", "path": "/", "expires": -1}])


# ---- login_matcher --------------------------------------------------------------------------------------------
def test_login_matcher_prefijos_lista_y_funcion():
    m = login_matcher("url:/login")
    assert m("http://x/login?r=1", "") and not m("http://x/panel", "/login en el texto")
    t = login_matcher("text:type=.password")
    assert t("http://x/a", '<input type="password">') and not t("http://x/login", "")
    a = login_matcher(r"iniciar\s+sesi")
    assert a("http://x/iniciar sesion", "") and a("http://x/a", "Iniciar  Sesion")
    assert login_matcher(["url:/sso", "text:LOGIN"])("http://x/a", "LOGIN")
    assert login_matcher(lambda u, t: "x" in u)("http://x", "")
    for malo in (None, "", "url:", [], ["text:  "]):
        with pytest.raises(ValueError):
            login_matcher(malo)


# ---- check_http ------------------------------------------------------------------------------------------------
def test_check_http_true_con_una_sola_peticion_y_renovacion_en_la_sesion():
    sitio = Sitio()
    with servir(sitio) as base:
        sess = _sesion_valida(sitio, base)
        info = {}
        assert check_http(sess, base + "/panel", login_when=LW, detail=info) is True
    assert info["reason"] == "ok" and info["status"] == 200 and info["hops"] == 1
    assert sum(sitio.hits.values()) == 1                     # UNA petición, nada más
    assert sess.get("renov") == "1" and info["renewed"]      # lo renovado quedó en la sesión


def test_check_http_false_solo_si_casa_login_when():
    sitio = Sitio()
    with servir(sitio) as base:
        vencida = TalosSession([{"name": "sid", "value": "viejo", "domain": "127.0.0.1", "path": "/"}])
        info = {}
        assert check_http(vencida, base + "/panel", login_when=LW, detail=info) is False
        assert info["reason"] == "login"
        # la misma página de inicio de sesión, con un login_when que NO la reconoce, no es un «no»: es «sí»
        assert check_http(vencida, base + "/panel", login_when="url:/nunca") is True


@pytest.mark.parametrize("ruta,motivo", [("/freno", "freno"), ("/caido", "freno"), ("/waf", "freno"),
                                         ("/sso", "autoenvio"), ("/no-existe", "estado")])
def test_check_http_none_ante_freno_error_o_autoenvio(ruta, motivo):
    sitio = Sitio()
    with servir(sitio) as base:
        sess = _sesion_valida(sitio, base)
        info = {}
        assert check_http(sess, base + ruta, login_when=LW, detail=info) is None
    assert info["reason"] == motivo


def test_check_http_none_ante_error_de_red():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    puerto = s.getsockname()[1]
    s.close()                                                # puerto cerrado: conexión rechazada
    info = {}
    assert check_http(TalosSession(), f"http://127.0.0.1:{puerto}/panel", login_when=LW, detail=info,
                      timeout=3) is None
    assert info["reason"] == "error"


def test_check_http_con_contexto_devuelve_lo_renovado_solo_con_si():
    sitio = Sitio()
    with servir(sitio) as base:
        tok = sitio.iniciar()
        ctx = HttpContext()
        ctx.add_cookies([{"name": "sid", "value": tok, "domain": "127.0.0.1", "path": "/"}])
        assert check_http(ctx, base + "/panel", login_when=LW) is True
        assert ctx.value("renov") == "1"                     # la renovación volvió al contexto
        sitio.vencer()
        # «no»: el servidor BORRA la cookie (Max-Age=0) al mandar al inicio de sesión; el navegador no se toca
        assert check_http(ctx, base + "/panel-borra", login_when=LW) is False
        assert ctx.value("sid") == tok


def test_check_http_valida_login_when_antes_de_la_red():
    with pytest.raises(ValueError):
        check_http(TalosSession(), "http://127.0.0.1:9/x", login_when="")


# ---- latido ----------------------------------------------------------------------------------------------------
def test_heartbeat_se_pausa_con_tareas_cuenta_errores_y_para_al_instante():
    llamadas = []
    ocupado = {"v": True}

    def beat():
        llamadas.append(1)
        if len(llamadas) == 2:
            raise RuntimeError("roto")
        return True
    hb = Heartbeat(beat, 60, is_busy=lambda: ocupado["v"])
    assert hb.tick() == "pausado" and not llamadas
    ocupado["v"] = False
    assert [hb.tick(), hb.tick(), hb.tick()] == ["vivo", "error", "vivo"]
    assert hb.counts == {"pausado": 1, "vivo": 2, "error": 1}
    hb.start()
    t0 = time.monotonic()
    assert hb.stop(5) is True and time.monotonic() - t0 < 2   # no espera los 60 s del intervalo
    assert not hb.running
    with pytest.raises(ValueError):
        Heartbeat(beat, 0)


def test_heartbeat_gate_salta_con_su_etiqueta_y_on_exit_al_parar():
    from contextlib import contextmanager
    llamadas, estado, salidas = [], {"motivo": "cedido", "abierta": 0}, []

    @contextmanager
    def gate():
        if estado["motivo"] == "rompe":
            raise RuntimeError("compuerta rota")
        estado["abierta"] += 1
        try:
            yield estado["motivo"]
        finally:
            estado["abierta"] -= 1

    def beat():
        assert estado["abierta"] == 1                        # el latido corre DENTRO de la compuerta
        llamadas.append(1)
        return True
    hb = Heartbeat(beat, 60, gate=gate, on_exit=lambda: salidas.append(1))
    assert hb.tick() == "cedido" and not llamadas            # etiqueta: se salta sin latir
    estado["motivo"] = None
    assert hb.tick() == "vivo" and llamadas == [1] and estado["abierta"] == 0
    estado["motivo"] = "rompe"
    assert hb.tick() == "error" and llamadas == [1]          # compuerta rota: no se late
    assert hb.counts == {"cedido": 1, "vivo": 1, "error": 1}
    hb.start()
    assert hb.stop(5) and salidas == [1]                     # on_exit en el hilo, al terminar su bucle


def test_heartbeat_guard_no_se_cruza_con_una_tarea():
    guard = threading.Lock()
    dentro = threading.Event()
    soltar = threading.Event()

    def beat():
        dentro.set()
        soltar.wait(5)
        return True
    hb = Heartbeat(beat, 60, guard=guard)
    t = threading.Thread(target=hb.tick)
    t.start()
    assert dentro.wait(5)
    assert not guard.acquire(timeout=0.2)                    # la tarea espera al latido en vuelo
    soltar.set()
    t.join(5)
    assert guard.acquire(timeout=1)
    guard.release()


def test_keepalive_mantiene_viva_la_sesion_ociosa_y_sin_latido_vence():
    sitio = Sitio(inactividad_s=1.2)                         # 8 latidos de holgura: aguanta la máquina cargada
    with servir(sitio) as base:
        viva = _sesion_valida(sitio, base)
        renovadas = []
        hb = keepalive(viva, base + "/panel", login_when=LW, every_s=0.15, on_renew=renovadas.append)
        try:
            time.sleep(2.5)                                  # 2 veces la inactividad
        finally:
            assert hb.stop(5)
        assert check_http(viva, base + "/panel", login_when=LW) is True
        assert hb.counts["vivo"] >= 3 and renovadas and sitio.inicios == 1
        sola = _sesion_valida(sitio, base)                   # otra sesión, sin latido (invalida la anterior)
        time.sleep(2.5)
        assert check_http(sola, base + "/panel", login_when=LW) is False
    assert sitio.inicios == 2                                # el latido nunca inició sesión


# ---- Recipe.session_check ---------------------------------------------------------------------------------------
def test_recipe_session_check_por_defecto_no_cambia_dict_ni_hash():
    r = Recipe(name="r", start_url="https://p.test/", logged_in_when="#panel")
    d = r.to_dict()
    assert "session_check" not in d and "login_when" not in d
    h0 = r.structural_hash() if hasattr(r, "structural_hash") else None
    r2 = Recipe.from_dict(d)
    assert r2.session_check == "page" and r2.login_when is None
    r3 = Recipe.from_dict(dict(d, session_check="http", login_when=LW))
    assert r3.to_dict()["session_check"] == "http" and r3.to_dict()["login_when"] == LW
    if h0 is not None:
        assert r2.structural_hash() == h0 and r3.structural_hash() != h0
    with pytest.raises(ValueError):
        Recipe(name="r", session_check="cookie")


class _Portal:
    """Portal FALSO para el runner: la sesión vale si ``valida``; sin ella, toda página cae a /login."""
    def __init__(self, base, valida):
        self.base = base
        self.valida = valida
        self.logins = 0


class _PortalPage(FakePage):
    def __init__(self, portal, ctx=None):
        super().__init__(url="about:blank")
        self.portal = portal
        self.visits = []
        if ctx is not None:
            self.context = ctx

    def goto(self, url, **kw):
        self.visits.append(url)
        if url.endswith("/login/ok"):
            self.portal.valida = True
            self.portal.logins += 1
            self.url = self.portal.base + "/panel"
        elif self.portal.valida or url.endswith("/login"):
            self.url = url
        else:
            self.url = self.portal.base + "/login"
        self.actions.append(("goto", url))

    def wait_for_selector(self, selector, **kw):
        if selector == "#panel" and (not self.portal.valida or self.url.endswith("/login")):
            raise TimeoutError(selector)

    def content(self):
        return "<form>LOGIN</form>" if self.url.endswith("/login") else "<p id='dato'>DATO</p>"


def _receta(base, modo):
    r = Recipe(name="r", start_url=base + "/panel", logged_in_when="#panel", session_check=modo, login_when=LW,
               login_steps=[Step(action=GOTO, url=base + "/login/ok")],
               fields=[Field(name="dato", optional=True)])
    return r.goto(base + "/dato")


def test_ensure_session_page_por_defecto_es_lo_de_siempre():
    portal = _Portal("http://p.test", valida=False)
    page = _PortalPage(portal)
    rr = RecipeRunner(FakeTalos())
    r = _receta(portal.base, "page")
    assert rr._ensure_session(page, r, {}) is False
    assert page.visits == [portal.base + "/panel", portal.base + "/login/ok"] and portal.logins == 1


def test_ensure_session_http_si_ahorra_la_pagina_y_no_o_duda_confirman_con_la_pagina():
    sitio = Sitio()
    with servir(sitio) as base:
        ctx = HttpContext()
        ctx.add_cookies([{"name": "sid", "value": sitio.iniciar(), "domain": "127.0.0.1", "path": "/"}])
        portal = _Portal(base, valida=True)
        page = _PortalPage(portal, ctx)
        rr = RecipeRunner(FakeTalos())
        assert rr._ensure_session(page, _receta(base, "http"), {}) is False
        assert page.visits == [] and sitio.hits[("GET", "/panel")] == 1      # el «sí» ahorró la página
        sitio.vencer()                                       # HTTP dice «no», pero la página aún sirve
        assert rr._ensure_session(page, _receta(base, "http"), {}) is False
        assert page.visits == [base + "/panel"] and portal.logins == 0       # el «no» no inició sesión
        portal.valida = False                                # HTTP «no» y la página confirma: ahora sí
        rr._ensure_session(page, _receta(base, "http"), {})
        assert portal.logins == 1
        # una duda (freno) tampoco inicia sesión por sí sola
        r = _receta(base, "http")
        r.start_url = base + "/freno"
        page2 = _PortalPage(_Portal(base, valida=True), ctx)
        rr._ensure_session(page2, r, {})
        assert page2.visits == [base + "/freno"] and page2.portal.logins == 0


def test_ensure_session_http_sin_login_when_cae_a_page():
    portal = _Portal("http://p.test", valida=True)
    page = _PortalPage(portal)
    r = _receta(portal.base, "http")
    r.login_when = None
    assert RecipeRunner(FakeTalos())._ensure_session(page, r, {}) is False
    assert page.visits == [portal.base + "/panel"]


def test_redirect_va_directo_y_solo_inicia_sesion_si_cae_al_login():
    portal = _Portal("http://p.test", valida=False)
    page = _PortalPage(portal)
    rr = RecipeRunner(FakeTalos())
    r = _receta(portal.base, "redirect")
    assert rr._ensure_session(page, r, {}) is True and page.visits == []     # nada antes del destino
    page.goto(portal.base + "/dato")                         # el primer goto (lo hace el bucle)
    assert rr._relogin_if_redirected(page, r, {}) is True and portal.logins == 1
    page.goto(portal.base + "/dato")                         # reintento
    assert rr._relogin_if_redirected(page, r, {}) is False and portal.logins == 1


def test_redirect_en_el_bucle_reintenta_una_vez(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from talos import Config, Talos
    from talos import runner as R

    for valida, esperado, logins in ((False, ["/dato", "/login/ok", "/dato"], 1), (True, ["/dato"], 0)):
        portal = _Portal("http://p.test", valida=valida)
        page = _PortalPage(portal)

        class _Ctx:
            pages = [page]

        class _FakeBrowser:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            @contextmanager
            def context(self, *a, **kw):
                yield _Ctx()

        monkeypatch.setattr(R, "TalosBrowser", _FakeBrowser)
        talos = Talos(config=Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, learn_transport=False))
        talos.capture_evidence = False
        RecipeRunner(talos)._run_impl(_receta(portal.base, "redirect"), "1")
        assert [v.replace(portal.base, "") for v in page.visits] == esperado
        assert portal.logins == logins
