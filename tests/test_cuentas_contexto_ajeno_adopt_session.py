"""Un contexto sin marca y ``adopt_session`` ya no cruzan la sesión de una cuenta a otra.

1. Con ``reject_foreign_context`` (defecto), un contexto SIN marca (creado fuera de Talos, p. ej. con Playwright propio)
   lo aceptaba cualquier cuenta: la cuenta A le ponía su sesión y luego la B la suya, y el mismo jar quedaba con las
   dos. Ahora la primera cuenta que lo usa (``lease``, ``ensure_login``, ``adopt_session``) lo marca
   (``ctx.talos_identity``) antes de ponerle o leerle la sesión, y otra después → ``ForeignContextError`` sin tocar
   nada. Comprobar y marcar es atómico (``talos.account._MARCA_MU``): dos cuentas a la vez, pasa una sola.
2. ``adopt_session(ctx)`` guardaba como sesión de la cuenta las cookies de cualquier contexto (el perfil de otra
   cuenta). Ahora hace la misma comprobación; con una lista de registros, como antes.

``reject_foreign_context=False``: como antes (ni marca ni comprobación). Servidores en 127.0.0.1 (puerto libre),
cuentas y cookies sintéticas."""
import contextlib
import threading
import time
from pathlib import Path

import pytest

from _http_ctx import HttpContext, login_http
from _login_site import Sitio, servir
from talos import account as A
from talos.account import SessionHost

LW = "url:/login"


def _sesion(tok, marca):
    """La sesión de una cuenta: el ``sid`` del sitio y una cookie que dice de qué cuenta es."""
    return [{"name": "sid", "value": tok, "domain": "127.0.0.1", "path": "/", "expires": -1},
            {"name": marca, "value": "1", "domain": "127.0.0.1", "path": "/", "expires": -1}]


@contextlib.contextmanager
def _dos_cuentas(tmp_path, **kw):
    """Dos cuentas, cada una con su sitio (otro puerto de 127.0.0.1) y su sesión ya guardada."""
    sa, sb = Sitio(), Sitio()
    with servir(sa) as base_a, servir(sb) as base_b:
        ha = SessionHost("cuenta-a", storage_dir=tmp_path, check_url=base_a + "/panel", login_when=LW,
                         login=login_http(base_a), **kw)
        hb = SessionHost("cuenta-b", storage_dir=tmp_path, check_url=base_b + "/panel", login_when=LW,
                         login=login_http(base_b), **kw)
        ha.tok, hb.tok = sa.iniciar(), sb.iniciar()
        ha.adopt_session(_sesion(ha.tok, "marca_a"))
        hb.adopt_session(_sesion(hb.tok, "marca_b"))
        try:
            yield ha, hb
        finally:
            ha.close()
            hb.close()


def _jar(ctx):
    return sorted((c["name"], c["value"]) for c in ctx.cookies())


def _foto(h):
    s = h.snapshot()
    return s.rev, s.epoch, s.records


# ---- 1. sin marca: la primera cuenta lo marca, la otra no lo toca ------------------------------------------------
def test_sin_marca_la_primera_cuenta_lo_marca_y_la_otra_falla_sin_tocar_nada(tmp_path):
    with _dos_cuentas(tmp_path) as (ha, hb):
        ctx = HttpContext()
        with ha.lease(ctx, timeout_s=10):
            assert ctx.value("sid") == ha.tok and ctx.value("marca_a") == "1"
        assert ctx.talos_identity == "cuenta-a"
        jar, paginas, antes_b = _jar(ctx), len(ctx.pages), _foto(hb)
        with pytest.raises(A.ForeignContextError, match="otra identidad"):
            with hb.lease(ctx, timeout_s=10):
                pass
        with pytest.raises(A.ForeignContextError):
            hb.ensure_login(ctx, timeout_s=10)
        with pytest.raises(A.ForeignContextError):
            hb.adopt_session(ctx)
        assert _jar(ctx) == jar and ctx.value("marca_b") is None      # nada de cuenta-b en el jar de cuenta-a
        assert len(ctx.pages) == paginas and _foto(hb) == antes_b       # ni pestaña ni almacén de cuenta-b
        assert ctx.talos_identity == "cuenta-a" and not hb.busy
        otro = HttpContext()
        with hb.lease(otro, timeout_s=10):                              # un contexto nuevo: el de cuenta-b
            assert otro.value("marca_b") == "1" and otro.value("marca_a") is None
        assert otro.talos_identity == "cuenta-b"


def test_ensure_login_tambien_marca_el_contexto_sin_marca(tmp_path):
    with _dos_cuentas(tmp_path) as (ha, hb):
        ctx = HttpContext()
        assert hb.ensure_login(ctx, timeout_s=10) is not None and ctx.talos_identity == "cuenta-b"
        with pytest.raises(A.ForeignContextError):
            with ha.lease(ctx, timeout_s=10):
                pass
        assert ctx.value("marca_a") is None and ctx.value("sid") == hb.tok


@pytest.mark.parametrize("marca", [None, 42, b"cuenta-b"])
def test_una_marca_que_no_es_texto_queda_marcada_por_la_primera_cuenta(tmp_path, marca):
    with _dos_cuentas(tmp_path) as (ha, hb):
        ctx = HttpContext()
        ctx.talos_identity = marca
        with ha.lease(ctx, timeout_s=10):
            pass
        assert ctx.talos_identity == "cuenta-a"
        with pytest.raises(A.ForeignContextError):
            hb.ensure_login(ctx, timeout_s=10)


def test_la_misma_cuenta_dos_veces_y_sus_puestos_y_workers_siguen_pasando(tmp_path):
    with _dos_cuentas(tmp_path) as (ha, _hb):
        ctx = HttpContext()
        for _ in range(2):
            with ha.lease(ctx, timeout_s=10):
                assert ctx.value("sid") == ha.tok
        assert ha.ensure_login(ctx, timeout_s=10) is not None and ctx.talos_identity == "cuenta-a"
        for ident in (ha.slot_identity(0), ha.slot_identity(3), "cuenta-a#w1", "cuenta-a#w12"):
            c = HttpContext()
            c.talos_identity = ident
            with ha.lease(c, timeout_s=10):
                assert c.value("sid") == ha.tok
            assert ha.ensure_login(c, timeout_s=10) is not None
            assert c.talos_identity == ident                            # la marca de Talos no se reescribe
        otra = SessionHost("cuenta-a", storage_dir=tmp_path, check_url=ha.check_url, login_when=LW)
        try:                                                            # otra instancia de la misma cuenta: suya
            otra._check_ctx(ctx)
        finally:
            otra.close()


# ---- carrera: comprobar y marcar es atómico ----------------------------------------------------------------------
class _CtxLento:
    """La marca se lee con pausas (cede el GIL) antes de devolverla: abre la ventana entre leer «sin marca» y
    marcar. Sin el candado, dos cuentas leían las dos «sin marca» y pasaban las dos."""

    def __init__(self):
        self._marca = None

    @property
    def talos_identity(self):
        v = self._marca
        for _ in range(20):
            time.sleep(0)
        return v

    @talos_identity.setter
    def talos_identity(self, v):
        self._marca = v


def _carrera(hosts, fn):
    barrera = threading.Barrier(len(hosts))
    res, mu = [], threading.Lock()

    def correr(h):
        barrera.wait()
        try:
            fn(h)
            r = "ok"
        except A.ForeignContextError:
            r = "ajena"
        except Exception as exc:  # noqa: BLE001 — cualquier otra cosa es un fallo de la prueba
            r = type(exc).__name__
        with mu:
            res.append((h.name, r))

    hilos = [threading.Thread(target=correr, args=(h,), daemon=True) for h in hosts]
    for t in hilos:
        t.start()
    for t in hilos:
        t.join(60)
    assert len(res) == len(hosts), res
    return res


def _una_sola_cuenta(res):
    pasan = {n for n, r in res if r == "ok"}
    assert len(pasan) == 1, res
    ganadora = pasan.pop()
    assert all((r == "ok") == (n == ganadora) for n, r in res), res   # la otra: todas ForeignContextError
    return ganadora


def test_carrera_de_dos_cuentas_sobre_un_contexto_sin_marca_pasa_una_sola(tmp_path):
    """N hilos de cada cuenta tras una barrera, 300 veces, con la marca lenta de leer: siempre una sola cuenta."""
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW)
    ha, hb = SessionHost("cuenta-a", **kw), SessionHost("cuenta-b", **kw)
    n, vueltas, ganadas = 4, 300, {"cuenta-a": 0, "cuenta-b": 0}
    try:
        for _ in range(vueltas):
            ctx = _CtxLento()
            g = _una_sola_cuenta(_carrera([ha] * n + [hb] * n, lambda h: h._check_ctx(ctx)))
            assert ctx._marca == g
            ganadas[g] += 1
    finally:
        ha.close()
        hb.close()
    assert sum(ganadas.values()) == vueltas


def test_carrera_de_prestamos_sobre_un_contexto_sin_marca_deja_el_jar_de_una_cuenta(tmp_path):
    """Préstamos de verdad (comprobación HTTP contra el sitio): 3 hilos de cada cuenta, 200 veces. El jar termina con
    la sesión de la ganadora y nada de la otra."""
    with _dos_cuentas(tmp_path) as (ha, hb):
        n, vueltas = 3, 200

        for _ in range(vueltas):
            ctx = HttpContext()

            def prestar(h):
                with h.lease(ctx, timeout_s=30):
                    pass
            g = _una_sola_cuenta(_carrera([ha] * n + [hb] * n, prestar))
            h, otra = (ha, "marca_b") if g == "cuenta-a" else (hb, "marca_a")
            assert ctx.talos_identity == g and ctx.value("sid") == h.tok and ctx.value(otra) is None


# ---- 2. adopt_session -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("de_b", ["marcado", "usado"])
def test_adopt_session_con_el_contexto_de_otra_cuenta_falla_sin_tocar_el_almacen(tmp_path, de_b):
    with _dos_cuentas(tmp_path) as (ha, hb):
        ctx = HttpContext()
        if de_b == "marcado":                                           # como lo marca TalosBrowser.context("cuenta-b")
            ctx.add_cookies(_sesion(hb.tok, "marca_b"))
            ctx.talos_identity = "cuenta-b"
        else:                                                           # sin marca, pero ya lo usó cuenta-b
            with hb.lease(ctx, timeout_s=10):
                pass
        antes = _foto(ha)
        with pytest.raises(A.ForeignContextError):
            ha.adopt_session(ctx)
        assert _foto(ha) == antes                                       # rev, epoch y registros iguales
        assert not any(r["name"] == "marca_b" for r in ha.snapshot().records)


def test_adopt_session_con_registros_sigue_como_antes(tmp_path):
    with _dos_cuentas(tmp_path) as (ha, _hb):
        rev, epoch, _ = _foto(ha)
        s = ha.adopt_session(_sesion("t-lista", "marca_x"))
        assert (s.rev, s.epoch) == (rev + 1, epoch + 1)
        assert {(r["name"], r["value"]) for r in s.records} == {("sid", "t-lista"), ("marca_x", "1")}
        s = ha.adopt_session(tuple(_sesion("t-tupla", "marca_y")))
        assert (s.rev, s.epoch) == (rev + 2, epoch + 2) and len(s.records) == 2


def test_adopt_session_con_un_contexto_sin_marca_lo_marca(tmp_path):
    with _dos_cuentas(tmp_path) as (ha, hb):
        ctx = HttpContext()
        ctx.add_cookies(_sesion("t-a-mano", "marca_mano"))              # una sesión iniciada a mano
        s = ha.adopt_session(ctx)
        assert ctx.talos_identity == "cuenta-a"
        assert {(r["name"], r["value"]) for r in s.records} == {("sid", "t-a-mano"), ("marca_mano", "1")}
        with pytest.raises(A.ForeignContextError):
            with hb.lease(ctx, timeout_s=10):
                pass
        assert ctx.value("marca_b") is None


# ---- reject_foreign_context=False: como antes ------------------------------------------------------------------
def test_reject_foreign_context_false_ni_marca_ni_comprobacion(tmp_path):
    """Lo de antes, también la fuga que el defecto cierra: el mismo jar con las dos sesiones."""
    with _dos_cuentas(tmp_path, reject_foreign_context=False) as (ha, hb):
        ctx = HttpContext()
        with ha.lease(ctx, timeout_s=10):
            pass
        assert not hasattr(ctx, "talos_identity")
        with hb.lease(ctx, timeout_s=10):
            pass
        assert ctx.value("marca_a") == "1" and ctx.value("marca_b") == "1"
        assert hb.ensure_login(ctx, timeout_s=10) is not None and ha.ensure_login(ctx, timeout_s=10) is not None
        ajeno = HttpContext()
        ajeno.add_cookies(_sesion("t-ajeno", "marca_ajena"))
        ajeno.talos_identity = "cuenta-b"
        s = ha.adopt_session(ajeno)
        assert any(r["name"] == "marca_ajena" for r in s.records) and ajeno.talos_identity == "cuenta-b"
        assert not hasattr(ctx, "talos_identity")


def test_cambiar_de_cuenta_a_proposito_con_reject_foreign_context_false(tmp_path):
    sa, sb = Sitio(), Sitio()
    with servir(sa) as base_a, servir(sb) as base_b:
        ha = SessionHost("cuenta-a", storage_dir=tmp_path, check_url=base_a + "/panel", login_when=LW)
        hb = SessionHost("cuenta-b", storage_dir=tmp_path, check_url=base_b + "/panel", login_when=LW,
                         reject_foreign_context=False)
        try:
            ha.adopt_session(_sesion(sa.iniciar(), "marca_a"))
            hb.adopt_session(_sesion(sb.iniciar(), "marca_b"))
            ctx = HttpContext()
            with ha.lease(ctx, timeout_s=10):
                pass
            with hb.lease(ctx, timeout_s=10):                           # sin comprobación: entra en el de cuenta-a
                assert ctx.value("marca_b") == "1"
            assert ctx.talos_identity == "cuenta-a"                     # y no lo remarca
        finally:
            ha.close()
            hb.close()


# ---- un objeto que no admite la marca: como antes, con un aviso por tipo ------------------------------------------
def _sin_atributos():
    class CtxSlots:
        __slots__ = ("_c",)

        def __init__(self):
            self._c = HttpContext()

        def cookies(self):
            return self._c.cookies()

        def add_cookies(self, cookies):
            self._c.add_cookies(cookies)

        def clear_cookies(self, **kw):
            self._c.clear_cookies(**kw)

        def new_page(self):
            return self._c.new_page()

        def value(self, name):
            return self._c.value(name)
    return CtxSlots()


def _que_ignora():
    class CtxSordo(HttpContext):
        def __setattr__(self, k, v):
            if k != "talos_identity":
                super().__setattr__(k, v)
    return CtxSordo()


@pytest.mark.parametrize("hacer", [_sin_atributos, _que_ignora])
def test_un_contexto_que_no_admite_la_marca_ya_no_falla_abierto(tmp_path, hacer):
    """Antes fallaba abierto (las dos cuentas pasaban, con un aviso). Ahora el que admite una referencia débil
    lleva la marca fuera del objeto y el que no da ``ForeignContextError`` sin tocar nada (falla cerrado). Detalle en
    ``tests/test_cuentas_marca_contexto.py``."""
    with _dos_cuentas(tmp_path) as (ha, hb):
        ctx = hacer()
        if hacer is _sin_atributos:
            with pytest.raises(A.ForeignContextError, match="reject_foreign_context=False"):
                with ha.lease(ctx, timeout_s=10):
                    pass
            assert ctx.value("marca_a") is None
        else:
            with ha.lease(ctx, timeout_s=10):
                pass
            with pytest.raises(A.ForeignContextError):
                with hb.lease(ctx, timeout_s=10):
                    pass
            assert ctx.value("marca_a") == "1"
        assert ctx.value("marca_b") is None


# ---- con Chromium real: un contexto de Playwright propio, sin marca -----------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
        return bool(exe) and Path(exe).exists()
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_chromium_contexto_propio_sin_marca_la_primera_cuenta_lo_marca(tmp_path):
    from playwright.sync_api import sync_playwright
    with _dos_cuentas(tmp_path) as (ha, hb), sync_playwright() as pw:
        nav = pw.chromium.launch(headless=True)
        try:
            ctx = nav.new_context()
            assert getattr(ctx, "talos_identity", None) is None
            with ha.lease(ctx, timeout_s=60) as ls:
                ls.page.goto(ha.check_url)
                assert "Iniciar sesion" not in ls.page.content()
            assert ctx.talos_identity == "cuenta-a"
            antes_b = _foto(hb)
            with pytest.raises(A.ForeignContextError):
                with hb.lease(ctx, timeout_s=30):
                    pass
            nombres = {c["name"] for c in ctx.cookies()}
            assert "marca_a" in nombres and "marca_b" not in nombres
            assert _foto(hb) == antes_b
            with ha.lease(ctx, timeout_s=60):                           # la dueña sigue entrando
                pass
            ctx.close()
        finally:
            nav.close()


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_chromium_cdp_el_contexto_por_defecto_lo_marca_la_primera_cuenta(tmp_path):
    """``cdp_default_context``: TalosBrowser no marca el contexto del navegador ajeno; la primera cuenta sí. La marca
    vive en el objeto de Playwright: otra conexión al mismo navegador lo ve sin marca (límite medido, ver docs/GUIA.md)."""
    from test_browser_cdp import chrome_ajeno
    from talos.browser import TalosBrowser
    from talos.config import Config
    cfg = dict(cdp_default_context=True, storage_dir=str(tmp_path / "perfiles"))
    with _dos_cuentas(tmp_path) as (ha, hb), chrome_ajeno() as (url, _proc):
        with TalosBrowser(Config(cdp_url=url, **cfg)) as b:
            with b.context("x") as ctx:
                assert getattr(ctx, "talos_identity", None) is None
                with ha.lease(ctx, timeout_s=60):
                    pass
                assert ctx.talos_identity == "cuenta-a"
            with b.context("x") as ctx:                                 # la misma conexión: el mismo objeto, marcado
                with pytest.raises(A.ForeignContextError):
                    hb.ensure_login(ctx, timeout_s=30)
                assert "marca_b" not in {c["name"] for c in ctx.cookies()}
        with TalosBrowser(Config(cdp_url=url, **cfg)) as b, b.context("x") as ctx:
            assert getattr(ctx, "talos_identity", None) is None         # otra conexión: sin marca
            assert "marca_a" in {c["name"] for c in ctx.cookies()}      # aunque el jar sigue con cuenta-a
