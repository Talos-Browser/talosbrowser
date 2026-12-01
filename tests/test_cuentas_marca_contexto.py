"""Tres huecos de la marca de cuenta.

1. Un contexto que no admite el atributo ``talos_identity`` (``__slots__``, un ``__setattr__`` propio) quedaba sin
   protección (fallaba abierto, con un aviso en el log). Ahora lleva la marca fuera del objeto
   (``talos.account._MARCAS_FUERA``: por identidad, sin retenerlo); uno que tampoco admite una referencia débil →
   ``ForeignContextError`` (falla cerrado).
2. ``lease(ctx)`` y ``ensure_login(ctx)`` marcaban al entrar, antes de esperar el puesto o el inicio: si vencía
   (``LeaseTimeoutError``/``LoginTimeoutError``) el contexto quedaba como de la cuenta sin haber recibido nada y otra
   cuenta ya no podía usarlo. Ahora al entrar solo se comprueba, y se marca justo antes de ponerle o leerle la sesión.
3. ``browser_mark=True`` (``Config.account_browser_mark``, opt-in): la marca va también en el navegador, como una
   cookie en ``talos-cuenta.invalid``; otra conexión CDP al mismo navegador ve el contexto como ajeno. Talos la deja
   fuera de todo lo que lee o guarda de cookies, y no sale a la red (Chromium real con un servidor y un proxy locales).

Servidores en 127.0.0.1 (puerto libre), cuentas y cookies sintéticas."""
import asyncio
import contextlib
import gc
import http.server
import json
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import weakref

import pytest

from _http_ctx import HttpContext
from test_cuentas_contexto_ajeno_adopt_session import (LW, _carrera, _chromium_ok, _dos_cuentas, _foto, _jar, _que_ignora, _sin_atributos,
                             _una_sola_cuenta)
from talos import _marca_cuenta as MC
from talos import account as A
from talos.account import SessionHost
from talos.cookiesession import TalosSession, records_from_context
from talos.profilelock import ProfileLock


def _clase_slots(slots):
    """Un contexto con ``__slots__`` (sin ``talos_identity``) sobre un :class:`HttpContext`."""
    class CtxSlots:
        __slots__ = slots

        def __init__(self):
            self._c = HttpContext()

        def cookies(self, *_urls):
            return self._c.cookies()

        def add_cookies(self, cookies):
            self._c.add_cookies(cookies)

        def clear_cookies(self, **kw):
            self._c.clear_cookies(**kw)

        def new_page(self):
            return self._c.new_page()

        def value(self, name):
            return self._c.value(name)

        @property
        def pages(self):
            return self._c.pages
    return CtxSlots


_SlotsDebil = _clase_slots(("_c", "__weakref__"))     # admite una referencia débil: va la marca de respaldo


def _sin_marca(ctx) -> bool:
    with A._MARCA_MU:
        return A._marca_de(ctx) is None and id(ctx) not in A._MARCAS_FUERA


def _bm(on: bool) -> dict:
    """``browser_mark`` solo si se enciende (sin el parámetro, la prueba también corre con el código de antes)."""
    return {"browser_mark": True} if on else {}


def _marcas(ctx) -> set:
    """Las cuentas con marca en el navegador, como ``PREFIJO + ficha`` (sin el sufijo de cada instancia)."""
    return {MC.PREFIJO + MC.ficha_de(c["name"]) for c in ctx.cookies() if MC.es_marca(c)}


# ---- 1. sin atributo: marca de respaldo; sin referencia débil: falla cerrado ---------------------------------------
@pytest.mark.parametrize("hacer", [_SlotsDebil, _que_ignora])
def test_sin_atributo_la_marca_va_fuera_del_objeto_y_la_otra_cuenta_falla(tmp_path, hacer):
    with _dos_cuentas(tmp_path) as (ha, hb):
        ctx = hacer()
        with ha.lease(ctx, timeout_s=10):
            assert ctx.value("sid") == ha.tok
        assert getattr(ctx, "talos_identity", None) is None             # el objeto no lo admite
        with A._MARCA_MU:
            assert A._marca_de(ctx) == "cuenta-a" and id(ctx) in A._MARCAS_FUERA
        jar, antes_b = _jar(ctx), _foto(hb)
        with pytest.raises(A.ForeignContextError, match="otra identidad"):
            with hb.lease(ctx, timeout_s=10):
                pass
        with pytest.raises(A.ForeignContextError):
            hb.ensure_login(ctx, timeout_s=10)
        with pytest.raises(A.ForeignContextError):
            hb.adopt_session(ctx)
        assert _jar(ctx) == jar and ctx.value("marca_b") is None and _foto(hb) == antes_b
        with ha.lease(ctx, timeout_s=10):                               # la dueña sigue entrando
            pass
        assert ha.ensure_login(ctx, timeout_s=10) is not None


def test_sin_atributo_ni_referencia_debil_falla_cerrado_sin_tocar_nada(tmp_path):
    with _dos_cuentas(tmp_path) as (ha, _hb):
        ctx = _sin_atributos()
        with pytest.raises(TypeError):
            weakref.ref(ctx)
        antes = _foto(ha)
        with pytest.raises(A.ForeignContextError, match="reject_foreign_context=False"):
            with ha.lease(ctx, timeout_s=10):
                pass
        with pytest.raises(A.ForeignContextError, match="no admite la marca"):
            ha.ensure_login(ctx, timeout_s=10)
        with pytest.raises(A.ForeignContextError):
            ha.adopt_session(ctx)
        assert ctx.cookies() == [] and ctx._c.pages == [] and _foto(ha) == antes
    with _dos_cuentas(tmp_path / "sin", reject_foreign_context=False) as (ha, _hb):
        ctx = _sin_atributos()                                          # el opt-out: como antes
        with ha.lease(ctx, timeout_s=10):
            assert ctx.value("sid") == ha.tok


def test_la_marca_de_respaldo_va_por_identidad_y_no_retiene_el_objeto(tmp_path):
    class Igual(_SlotsDebil):
        __slots__ = ()

        def __eq__(self, otro):                                         # todos «iguales» y con el mismo hash
            return True

        def __hash__(self):
            return 1
    with _dos_cuentas(tmp_path) as (ha, hb):
        uno, otro = Igual(), Igual()
        assert uno == otro
        ha._check_ctx(uno)
        assert _sin_marca(otro)                                         # otro objeto: sin la marca de uno
        hb._check_ctx(otro)
        with pytest.raises(A.ForeignContextError):
            hb._check_ctx(uno)
        ref, k = weakref.ref(uno), id(uno)
        del uno
        gc.collect()
        assert ref() is None and k not in A._MARCAS_FUERA               # murió y su entrada se fue con él


def test_carrera_de_dos_cuentas_con_la_marca_de_respaldo_pasa_una_sola(tmp_path):
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW)
    ha, hb = SessionHost("cuenta-a", **kw), SessionHost("cuenta-b", **kw)
    try:
        for _ in range(200):
            ctx = _SlotsDebil()
            g = _una_sola_cuenta(_carrera([ha] * 4 + [hb] * 4, lambda h: h._check_ctx(ctx)))
            with A._MARCA_MU:
                assert A._marca_de(ctx) == g
    finally:
        ha.close()
        hb.close()


# ---- 2. un préstamo o un inicio que vence no marca ----------------------------------------------------------------
@pytest.mark.parametrize("browser_mark", [False, True])
def test_un_prestamo_vencido_no_marca_el_contexto(tmp_path, browser_mark):
    with _dos_cuentas(tmp_path, max_concurrent=1, **_bm(browser_mark)) as (ha, hb):
        ctx = HttpContext()
        with ha.lease(HttpContext(), timeout_s=10):                     # el único puesto, ocupado
            with pytest.raises(A.LeaseTimeoutError):
                with ha.lease(ctx, timeout_s=0.3):
                    pass
        assert _sin_marca(ctx) and ctx.cookies() == [] and ctx.pages == []   # ni marca, ni sesión, ni pestaña
        with hb.lease(ctx, timeout_s=10):                               # otra cuenta lo puede usar
            assert ctx.value("sid") == hb.tok
        assert ctx.talos_identity == "cuenta-b"


@pytest.mark.parametrize("browser_mark", [False, True])
def test_esperar_un_inicio_en_curso_que_vence_no_marca_el_contexto(tmp_path, browser_mark):
    """Un hilo de cuenta-a está iniciando sesión; otro pide ``ensure_login`` y ``lease`` con su contexto y vence
    esperando (``LoginTimeoutError``): ese contexto no queda de cuenta-a."""
    entra, suelta, estado = threading.Event(), threading.Event(), {"ok": False}

    def login(page):
        entra.set()
        assert suelta.wait(30)
        page.context.add_cookies([{"name": "sid", "value": "t-a", "domain": "127.0.0.1", "path": "/"}])
        estado["ok"] = True
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW, http_check=False,
              **_bm(browser_mark))
    ha = SessionHost("cuenta-a", login=login, confirm=lambda p: estado["ok"], **kw)
    hb = SessionHost("cuenta-b", confirm=lambda p: True, **kw)
    lider_ctx, res = HttpContext(), {}
    lider = threading.Thread(target=lambda: res.setdefault("s", ha.ensure_login(lider_ctx, timeout_s=30)),
                             daemon=True)
    try:
        lider.start()
        assert entra.wait(10)
        c1, c2 = HttpContext(), HttpContext()
        with pytest.raises(A.LoginTimeoutError):
            ha.ensure_login(c1, timeout_s=0.3)
        with pytest.raises(A.LoginTimeoutError):
            with ha.lease(c2, timeout_s=0.3):
                pass
        assert _sin_marca(c1) and _sin_marca(c2) and c1.cookies() == [] == c2.cookies()
        hb.ensure_login(c1, timeout_s=10)                               # otra cuenta los puede usar
        with hb.lease(c2, timeout_s=10):
            pass
        assert c1.talos_identity == c2.talos_identity == "cuenta-b"
    finally:
        suelta.set()
        lider.join(30)
        ha.close()
        hb.close()
    assert res["s"] is not None and lider_ctx.talos_identity == "cuenta-a"   # el contexto del líder sí lo usó


def test_el_lider_que_vence_esperando_el_candado_de_inicio_no_marca(tmp_path):
    """Sin sesión guardada, el líder espera el candado de inicio (lo tiene otro) y vence: el contexto, intacto."""
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW, http_check=False)
    ha = SessionHost("cuenta-a", login=lambda p: None, confirm=lambda p: False, **kw)
    hb = SessionHost("cuenta-b", confirm=lambda p: True, **kw)
    tomado, soltar = threading.Event(), threading.Event()

    def retener():
        lk = ProfileLock(ha.folder / "login", "cuenta:cuenta-a:inicio")
        lk.acquire(5)
        tomado.set()
        soltar.wait(30)
        lk.release()
    t = threading.Thread(target=retener, daemon=True)
    t.start()
    try:
        assert tomado.wait(10)
        c1, c2 = HttpContext(), HttpContext()
        with pytest.raises(A.LoginTimeoutError):
            ha.ensure_login(c1, timeout_s=0.5)
        with pytest.raises(A.LoginTimeoutError):
            with ha.lease(c2, timeout_s=0.5):
                pass
        assert _sin_marca(c1) and _sin_marca(c2) and c1.pages == [] == c2.pages
        with hb.lease(c1, timeout_s=10):
            pass
    finally:
        soltar.set()
        t.join(30)
        ha.close()
        hb.close()


# ---- 3. la marca en el navegador (browser_mark) -------------------------------------------------------------------
class _OtraConexion:
    """El MISMO contexto del navegador visto desde otra conexión CDP: otro objeto de Python (sin la marca del objeto)
    sobre el mismo jar."""

    def __init__(self, nav):
        self._nav = nav

    def cookies(self, *_urls):
        return self._nav.cookies()

    def add_cookies(self, cookies):
        self._nav.add_cookies(cookies)

    def clear_cookies(self, **kw):
        self._nav.clear_cookies(**kw)

    def new_page(self):
        return self._nav.new_page()

    def value(self, name):
        return self._nav.value(name)


def test_browser_mark_otra_conexion_ve_el_contexto_como_ajeno(tmp_path):
    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, hb):
        nav = HttpContext()
        c1, c2 = _OtraConexion(nav), _OtraConexion(nav)
        with ha.lease(c1, timeout_s=10):
            pass
        assert _marcas(nav) == {MC.PREFIJO + ha._ficha()}
        marca = next(c for c in nav.cookies() if MC.es_marca(c))
        assert (marca["secure"], marca["httpOnly"], marca["sameSite"], marca["expires"]) == (True, True, "Strict", -1)
        assert "cuenta-a" not in json.dumps(marca)                      # la ficha no dice el nombre
        assert _sin_marca(c2)                                           # el objeto de la otra conexión: sin marca
        jar, antes_b = _jar(nav), _foto(hb)
        with pytest.raises(A.ForeignContextError, match="otra conexión CDP"):
            with hb.lease(c2, timeout_s=10):
                pass
        with pytest.raises(A.ForeignContextError):
            hb.ensure_login(c2, timeout_s=10)
        with pytest.raises(A.ForeignContextError):
            hb.adopt_session(c2)
        assert _jar(nav) == jar and _foto(hb) == antes_b and _sin_marca(c2)
        with ha.lease(c2, timeout_s=10):                                # la misma cuenta desde la otra conexión
            pass
        assert c2.talos_identity == "cuenta-a" and _marcas(nav) == {MC.PREFIJO + ha._ficha()}


def test_sin_browser_mark_otra_conexion_no_ve_la_marca_como_antes(tmp_path):
    """El opt-in apagado: ni cookie ni lectura (el límite sigue: la marca vive solo en el objeto)."""
    with _dos_cuentas(tmp_path) as (ha, hb):
        nav = HttpContext()
        with ha.lease(_OtraConexion(nav), timeout_s=10):
            pass
        assert _marcas(nav) == set()
        with hb.lease(_OtraConexion(nav), timeout_s=10):
            pass
        assert nav.value("marca_a") == "1" and nav.value("marca_b") == "1"


def test_browser_mark_con_reject_foreign_context_false_no_hace_nada(tmp_path):
    with _dos_cuentas(tmp_path, browser_mark=True, reject_foreign_context=False) as (ha, hb):
        nav = HttpContext()
        with ha.lease(_OtraConexion(nav), timeout_s=10):
            pass
        with hb.lease(_OtraConexion(nav), timeout_s=10):
            pass
        assert _marcas(nav) == set()


def test_browser_mark_un_contexto_ajeno_por_su_objeto_no_recibe_la_cookie(tmp_path):
    """La marca del objeto se mira antes que la del navegador: el contexto de otra identidad no recibe ni la cookie."""
    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, _hb):
        ctx = HttpContext()
        ctx.talos_identity = "cuenta-b"                                 # como lo marca TalosBrowser.context
        with pytest.raises(A.ForeignContextError):
            with ha.lease(ctx, timeout_s=10):
                pass
        assert ctx.cookies() == []


def test_browser_mark_carrera_entre_dos_conexiones_nunca_pasan_las_dos(tmp_path):
    """4 hilos por cuenta, cada cuenta por su conexión (su objeto), 200 veces: nunca pasan las dos cuentas. Este doble
    no deja quitar una cookie concreta (``clear_cookies(**kw)``), así que es lo de antes de la marca con sufijo: si cada una ve la marca
    de la otra fallan las dos (falla cerrado) y el contexto queda de nadie. El desempate, en ``test_marca.py``."""
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW, browser_mark=True)
    ha, hb = SessionHost("cuenta-a", **kw), SessionHost("cuenta-b", **kw)
    fichas = {"cuenta-a": MC.PREFIJO + ha._ficha(), "cuenta-b": MC.PREFIJO + hb._ficha()}
    nadie = 0
    try:
        for _ in range(200):
            nav = HttpContext()
            con = {"cuenta-a": _OtraConexion(nav), "cuenta-b": _OtraConexion(nav)}
            res = _carrera([ha] * 4 + [hb] * 4, lambda h: h._check_ctx(con[h.name]))
            assert {r for _n, r in res} <= {"ok", "ajena"}, res
            pasan = {n for n, r in res if r == "ok"}
            assert len(pasan) <= 1, res
            if pasan:                                                   # (algún hilo suyo pudo llegar tarde y fallar)
                assert fichas[pasan.pop()] in _marcas(nav)
            else:
                nadie += 1
                assert _marcas(nav) == set(fichas.values())             # las dos marcas: nadie más pasa
                for h in (ha, hb):
                    with pytest.raises(A.ForeignContextError):
                        h._check_ctx(_OtraConexion(nav))
    finally:
        ha.close()
        hb.close()
    assert nadie < 200


def test_browser_mark_queda_fuera_de_todo_lo_que_lee_o_guarda_cookies(tmp_path):
    from talos.http import cookies_from_context, jar_from_context
    from talos.livesession import LiveSession
    from talos.session_cookies import SessionCookieKeeper, read_records
    from talos.shared_state import SharedStateKeeper, read_state

    class ConEstado(_OtraConexion):
        def storage_state(self, **_kw):
            return {"cookies": self.cookies(), "origins": []}

    with _dos_cuentas(tmp_path, browser_mark=True) as (ha, _hb):
        nav = HttpContext()
        c1 = ConEstado(nav)
        with ha.lease(c1, timeout_s=10) as ls:
            nav.add_cookies([{"name": "nueva", "value": "1", "domain": "127.0.0.1", "path": "/"}])
            ls.sync()                                                   # Lease.sync sube lo nuevo, no la marca
        assert _marcas(nav)
        nombres = lambda regs: {r["name"] for r in regs}               # noqa: E731
        assert "nueva" in nombres(ha.snapshot().records)
        assert not any(MC.es_marca(r) for r in ha.snapshot().records)
        assert not any(MC.es_marca(r) for r in records_from_context(c1))
        assert not any(MC.es_marca(r) for r in cookies_from_context(c1))
        jar = jar_from_context(c1)
        assert jar is None or not any(c.domain.lstrip(".") == MC.HOST for c in jar.jar)
        sess = TalosSession.from_context(c1)
        assert sess.jar and not any(c.domain.lstrip(".") == MC.HOST for c in sess.jar)
        sess.save(tmp_path / "s.json", allow_plaintext=True)            # .talos_session de TalosSession
        assert not any(c.domain.lstrip(".") == MC.HOST
                       for c in TalosSession.load(tmp_path / "s.json", allow_plaintext=True).jar)
        vivo = LiveSession(c1)
        try:
            assert not any(c.domain.lstrip(".") == MC.HOST for c in vivo.jar)
        finally:
            vivo.close()
        perfil = tmp_path / "perfil"
        perfil.mkdir()
        SessionCookieKeeper(perfil, "x", max_age_s=None).save(c1)       # persist_session_cookies
        regs = [r["cookie"] for r in read_records(perfil)]
        assert "sid" in nombres(regs) and not any(MC.es_marca(r) for r in regs)
        compartido = tmp_path / "compartido"
        compartido.mkdir()
        SharedStateKeeper(compartido, "x", keep_session_cookies=True).save(c1)   # browser_model="shared"
        st = read_state(compartido)
        assert "sid" in nombres(st["cookies"]) and not any(MC.es_marca(r) for r in st["cookies"])


def test_config_account_browser_mark_llega_a_la_cuenta_y_apagado_no_cambia_nada(tmp_path):
    from talos.browser import TalosBrowser
    from talos.config import Config
    assert Config().account_browser_mark is False
    kw = dict(check_url="http://127.0.0.1:9/panel", login_when=LW)
    h = TalosBrowser(Config(storage_dir=str(tmp_path / "a"), account_browser_mark=True)).account("c", **kw).host
    try:
        assert h.browser_mark is True
    finally:
        h.close()
    h = TalosBrowser(Config(storage_dir=str(tmp_path / "b"))).account("c", **kw).host
    try:
        assert h.browser_mark is False and "browser_mark" not in h._cfg   # el mismo dueño que antes
    finally:
        h.close()


# ---- con Chromium real ----------------------------------------------------------------------------------------------
_CHROMIUM = _chromium_ok()


@pytest.mark.skipif(not _CHROMIUM, reason="Chromium de Playwright no disponible")
def test_chromium_los_contextos_de_playwright_y_del_puente_admiten_el_atributo(tmp_path):
    """Ninguno cae en la marca de respaldo ni en el falla-cerrado: sync, async y ``browser_model="driver"``."""
    from playwright.async_api import async_playwright
    from playwright.sync_api import sync_playwright
    from talos.browser import TalosBrowser
    from talos.config import Config

    def revisar(ctx, nombre):
        with A._MARCA_MU:
            assert A._poner_marca(ctx, nombre) is True
            assert id(ctx) not in A._MARCAS_FUERA and A._marca_de(ctx) == nombre
        assert ctx.talos_identity == nombre
    with sync_playwright() as pw:
        nav = pw.chromium.launch(headless=True)
        try:
            ctx = nav.new_context()
            revisar(ctx, "sync")
            ctx.close()
        finally:
            nav.close()

    async def asincrono():
        async with async_playwright() as pw:
            nav = await pw.chromium.launch(headless=True)
            try:
                ctx = await nav.new_context()
                revisar(ctx, "async")
                await ctx.close()
            finally:
                await nav.close()
    asyncio.run(asincrono())
    with TalosBrowser(Config(browser_model="driver", storage_dir=str(tmp_path / "p"))) as b, b.context("x") as ctx:
        assert ctx.talos_identity == "x"
        revisar(ctx, "x")


@contextlib.contextmanager
def _chrome_con_proxy(proxy_url):
    """Chromium ajeno (CDP en 127.0.0.1) que sale TODO por ``proxy_url`` (también loopback)."""
    from test_browser_cdp import _EXE, ASIENTO_S, _puerto_libre
    import psutil
    import shutil
    perfil = tempfile.mkdtemp(prefix="talos_h4_")
    puerto = _puerto_libre()
    proc = subprocess.Popen(
        [_EXE, f"--remote-debugging-port={puerto}", "--remote-debugging-address=127.0.0.1", f"--user-data-dir={perfil}",
         "--headless=new", "--no-first-run", "--no-default-browser-check", "--disable-gpu",
         f"--proxy-server={proxy_url}", "--proxy-bypass-list=<-loopback>", "about:blank"]
        + (["--no-sandbox"] if sys.platform.startswith("linux") else []),   # igual que chrome_ajeno de test_browser_cdp
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{puerto}"
    try:
        fin = time.monotonic() + 30
        while True:
            try:
                with urllib.request.urlopen(url + "/json/version", timeout=1) as r:
                    json.load(r)
                break
            except Exception:  # noqa: BLE001
                if proc.poll() is not None or time.monotonic() > fin:
                    pytest.fail("el Chromium ajeno no abrió el puerto CDP")
                time.sleep(0.2)
        time.sleep(ASIENTO_S)
        yield url
    finally:
        try:
            todos = [psutil.Process(proc.pid)] + psutil.Process(proc.pid).children(recursive=True)
        except psutil.Error:
            todos = []
        for p in todos:
            with contextlib.suppress(psutil.Error):
                p.kill()
        psutil.wait_procs(todos, timeout=10)
        shutil.rmtree(perfil, ignore_errors=True)


@pytest.mark.skipif(not _CHROMIUM, reason="Chromium de Playwright no disponible")
def test_chromium_cdp_dos_conexiones_la_marca_en_el_navegador_y_no_sale_a_la_red(tmp_path):
    """Medido: dos conexiones CDP al mismo navegador (``cdp_default_context``), una a la vez y otra en otro hilo con
    la primera abierta. cuenta-a presta por la primera; cuenta-b, por la otra, recibe ``ForeignContextError`` sin
    tocar nada. Todo sale por un proxy local que anota cada petición, y un servidor local anota cada ``Cookie``: la
    marca no aparece en ninguna, tampoco pidiendo ``https://`` y ``http://`` al host ``.invalid`` desde la página."""
    from talos.browser import TalosBrowser
    from talos.config import Config
    vistos, mu = [], threading.Lock()
    invalido = MC.HOST.encode()

    class Sitio(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            with mu:
                vistos.append(("sitio", self.path, self.headers.get("Cookie") or ""))
            cuerpo = (b"<html><body>ok<img src='https://" + invalido + b"/i.png'><script>"
                      b"fetch('https://" + invalido + b"/x',{credentials:'include',mode:'no-cors'}).catch(()=>{});"
                      b"fetch('http://" + invalido + b"/y',{credentials:'include',mode:'no-cors'}).catch(()=>{});"
                      b"fetch('/z',{credentials:'include'}).catch(()=>{});</script></body></html>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_CONNECT(self):  # noqa: N802
            with mu:
                vistos.append(("proxy-connect", self.path, json.dumps(dict(self.headers))))
            self.send_response(502)
            self.end_headers()

        def do_GET(self):  # noqa: N802
            with mu:
                vistos.append(("proxy", self.path, json.dumps(dict(self.headers))))
            try:
                pedido = urllib.request.Request(self.path, headers={
                    k: v for k, v in self.headers.items() if k.lower() not in ("proxy-connection", "host")})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(pedido, timeout=5) as r:
                    cuerpo = r.read()
                    self.send_response(r.status)
                    self.send_header("Content-Type", r.headers.get("Content-Type", "text/html"))
                    self.send_header("Content-Length", str(len(cuerpo)))
                    self.end_headers()
                    self.wfile.write(cuerpo)
            except Exception:  # noqa: BLE001 — el host .invalid no resuelve: 502
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *a):
            pass

    sitio = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sitio)
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    for s in (sitio, proxy):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{sitio.server_address[1]}"
    try:
        with _dos_cuentas(tmp_path, browser_mark=True) as (ha, hb), \
                _chrome_con_proxy(f"http://127.0.0.1:{proxy.server_address[1]}") as cdp:
            cfg = Config(cdp_url=cdp, cdp_default_context=True, storage_dir=str(tmp_path / "perfiles"))
            otra: dict = {}

            def segunda_conexion():
                try:
                    with TalosBrowser(cfg) as b2, b2.context("x") as c2:
                        otra["sin_marca_objeto"] = _sin_marca(c2)
                        antes = _foto(hb)
                        for fn in (lambda: hb.lease(c2, timeout_s=30).__enter__(),
                                   lambda: hb.ensure_login(c2, timeout_s=30), lambda: hb.adopt_session(c2)):
                            try:
                                fn()
                                otra.setdefault("pasaron", 0)
                                otra["pasaron"] += 1
                            except A.ForeignContextError:
                                otra["ajenas"] = otra.get("ajenas", 0) + 1
                        otra["almacen_igual"] = _foto(hb) == antes
                        otra["jar_sin_b"] = "marca_b" not in {c["name"] for c in c2.cookies()}
                        otra["sigue_sin_marca"] = _sin_marca(c2)        # rechazado: tampoco marca el objeto
                except Exception as exc:  # noqa: BLE001
                    otra["error"] = repr(exc)
            with TalosBrowser(cfg) as b1, b1.context("x") as c1:
                with ha.lease(c1, timeout_s=60) as ls:
                    ls.page.goto(base + "/", wait_until="load")
                    ls.page.wait_for_timeout(1500)
                    for dest in (f"https://{MC.HOST}/", f"http://{MC.HOST}/"):
                        with contextlib.suppress(Exception):
                            ls.page.goto(dest, timeout=5000)
                    # De vuelta a una página normal: con Python 3.10 en Windows, cerrar la pestaña que quedó en
                    # chrome-error:// tras el proxy colgaba page.close() (4 de 4 corridas; con 3.12, no), y la
                    # vuelta puede cruzarse con una navegación de error que llega tarde: se espera y se reintenta.
                    for intento in range(5):
                        ls.page.wait_for_timeout(1000)
                        try:
                            ls.page.goto(base + "/", wait_until="load", timeout=10000)
                            break
                        except Exception:  # noqa: BLE001
                            if intento == 4:
                                raise
                assert _marcas(c1) == {MC.PREFIJO + ha._ficha()}
                assert not any(MC.es_marca(r) for r in ha.snapshot().records)
                assert not any(MC.es_marca(r) for r in records_from_context(c1))
                t = threading.Thread(target=segunda_conexion, daemon=True)  # a la vez, con la primera abierta
                t.start()
                t.join(120)
            assert otra == {"sin_marca_objeto": True, "ajenas": 3, "almacen_igual": True, "jar_sin_b": True,
                            "sigue_sin_marca": True}, otra
            with TalosBrowser(cfg) as b3, b3.context("x") as c3:          # después, otra conexión más
                assert _sin_marca(c3)
                with pytest.raises(A.ForeignContextError, match="otra conexión CDP"):
                    with hb.lease(c3, timeout_s=30):
                        pass
                with ha.lease(c3, timeout_s=60) as ls:                  # la misma cuenta: pasa
                    ls.page.goto(base + "/", wait_until="load")
                    ls.page.wait_for_timeout(1000)
    finally:
        sitio.shutdown()
        proxy.shutdown()
        sitio.server_close()
        proxy.server_close()
    texto = json.dumps(vistos)
    assert any(v[0] == "sitio" for v in vistos) and any(v[0] == "proxy" for v in vistos), vistos
    assert any(v[0] == "proxy-connect" and MC.HOST in v[1] for v in vistos), vistos   # se pidió, pero sin cookie
    assert any(v[0] == "proxy" and MC.HOST in v[1] for v in vistos), vistos           # http:// al host .invalid
    assert MC.PREFIJO not in texto and ha._ficha() not in texto, [v for v in vistos if MC.PREFIJO in json.dumps(v)]
