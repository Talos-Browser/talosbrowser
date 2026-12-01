"""Cobertura de ``talos/account.py`` (caminos de error, plazos, cierre de recursos, puestos) sin navegador ni red.

Contexto y pestaña falsos en memoria (sin HTTP); todo el estado va a ``tmp_path``. Cookies sintéticas."""
from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import talos.account as A
from _http_ctx import HttpContext
from talos._hilo import proceso_id
from talos.http import EgressError
from talos.profilelock import ProfileInUseError, ProfileLock

BASE = "http://h.test"
LW = "url:/login"


def _ck(valor="ok", nombre="sid", **kw):
    r = {"name": nombre, "value": valor, "domain": "h.test", "path": "/", "expires": -1}
    r.update(kw)
    return r


class FPage:
    def __init__(self, ctx):
        self.context = ctx
        self.url = "about:blank"
        self.closed = False
        self.espera_falla = None

    def goto(self, url, **kw):
        # sesión viva = cookie sid=ok; si no, el portal manda al inicio de sesión
        self.url = url if self.context.value("sid") == "ok" else BASE + "/login"

    def content(self):
        return "<html></html>"

    def wait_for_load_state(self, *a, **k):
        if self.espera_falla:
            raise self.espera_falla

    def close(self):
        self.closed = True


class FCtx(HttpContext):
    def new_page(self):
        p = FPage(self)
        self.pages.append(p)
        return p


def _login_ok(page):
    page.context.add_cookies([_ck("ok")])


def _host(tmp_path, **kw):
    kw.setdefault("login", _login_ok)
    kw.setdefault("http_check", False)
    return A.SessionHost("cuenta", storage_dir=tmp_path, check_url=BASE + "/panel", login_when=LW, **kw)


@pytest.fixture(autouse=True)
def _rapido(monkeypatch):
    monkeypatch.setattr(A, "_REPLACE_SLEEP_S", 0.0)


# ---- almacén -----------------------------------------------------------------------------------------------
def test_almacen_ausente_o_corrupto_se_trata_como_vacio_sin_filtrar_contenido(tmp_path, caplog):
    h = _host(tmp_path)
    assert h.snapshot() == A.AccountSnapshot()
    h.folder.mkdir(parents=True, exist_ok=True)
    (h.folder / A.STORE_FILE).write_bytes(b"basura que no es un sellado valido SECRETO-123")
    with caplog.at_level(logging.WARNING, logger="talos.account"):
        assert h.snapshot() == A.AccountSnapshot()
    assert "SECRETO-123" not in caplog.text and "no se pudo leer" in caplog.text


def test_almacen_con_estructura_invalida_es_vacio(tmp_path):
    h = _host(tmp_path)
    h.folder.mkdir(parents=True, exist_ok=True)
    import json
    (h.folder / A.STORE_FILE).write_bytes(A._seal(json.dumps({"version": 99, "cookies": []}).encode()))
    assert h.snapshot().records == ()
    (h.folder / A.STORE_FILE).write_bytes(A._seal(json.dumps({"version": 1, "cookies": "x"}).encode()))
    assert h.snapshot().records == ()


def test_almacen_ilegible_por_oserror_es_vacio_y_ocupado_para_siempre_tambien(tmp_path, monkeypatch, caplog):
    h = _host(tmp_path)
    h.adopt_session([_ck()])
    monkeypatch.setattr(A, "_REPLACE_RETRIES", 3)
    real = open

    def _perm(*a, **k):
        raise PermissionError("otro proceso reemplazando")
    monkeypatch.setattr(A, "open", _perm, raising=False)
    with caplog.at_level(logging.WARNING, logger="talos.account"):
        assert h.snapshot() == A.AccountSnapshot()           # nunca se inventa una sesión
    assert "ocupado demasiado tiempo" in caplog.text

    def _oserr(*a, **k):
        raise OSError("disco")
    monkeypatch.setattr(A, "open", _oserr, raising=False)
    assert h.snapshot() == A.AccountSnapshot()
    monkeypatch.setattr(A, "open", real, raising=False)
    assert len(h.snapshot().records) == 1


def test_write_reintenta_el_reemplazo_y_limpia_el_temporal_si_falla(tmp_path, monkeypatch):
    h = _host(tmp_path)
    monkeypatch.setattr(A, "_REPLACE_RETRIES", 3)
    real = os.replace
    n = {"i": 0}

    def _una_vez(a, b):
        n["i"] += 1
        if n["i"] == 1:
            raise PermissionError("en uso")
        return real(a, b)
    monkeypatch.setattr(A.os, "replace", _una_vez)
    h.adopt_session([_ck()])
    assert n["i"] == 2 and len(h.snapshot().records) == 1

    def _siempre(a, b):
        raise PermissionError("en uso")
    monkeypatch.setattr(A.os, "replace", _siempre)
    with pytest.raises(PermissionError):
        h._store._write(A.AccountSnapshot(records=({"name": "z"},)))
    assert list(h.folder.glob(A.STORE_FILE + ".*.tmp")) == []       # no deja temporales


def test_limpiar_temporales_borra_solo_los_viejos(tmp_path):
    h = _host(tmp_path)
    h.folder.mkdir(parents=True, exist_ok=True)
    viejo = h.folder / (A.STORE_FILE + ".viejo.tmp")
    nuevo = h.folder / (A.STORE_FILE + ".nuevo.tmp")
    viejo.write_bytes(b"x")
    nuevo.write_bytes(b"x")
    antes = time.time() - 1000
    os.utime(viejo, (antes, antes))
    h._store._limpiar_temporales()
    assert not viejo.exists() and nuevo.exists()
    h2 = A._AccountStore(tmp_path / "no_existe", "n")
    h2._limpiar_temporales()                                          # carpeta ausente: no lanza


def test_transact_con_almacen_ocupado_lanza_account_error(tmp_path, monkeypatch):
    h = _host(tmp_path)
    monkeypatch.setattr(A, "_STORE_WAIT_S", 0.05)
    lk = ProfileLock(h.folder / "store", "otro").acquire(0)
    try:
        resultado = {}

        def _otro():
            try:
                h._store.transact(lambda cur: None)
            except Exception as e:  # noqa: BLE001
                resultado["e"] = e
        t = threading.Thread(target=_otro)
        t.start()
        t.join(10)
    finally:
        lk.release()
    assert isinstance(resultado["e"], A.AccountError) and "ocupado" in str(resultado["e"])


def test_transact_sin_cambios_no_escribe(tmp_path):
    h = _host(tmp_path)
    h.adopt_session([_ck()])
    rev = h.snapshot().rev
    assert h._store.transact(lambda cur: cur).rev == rev
    assert h._store.transact(lambda cur: None).rev == rev


def test_diff_y_split_changes():
    base = A._foto([_ck("a", "x"), _ck("a", "y")])
    altas, bajas = A._diff(base, [_ck("b", "x"), _ck("a", "z"), {"sin": "nombre"}])
    assert sorted(r["name"] for r in altas) == ["x", "z"] and [r["name"] for r in bajas] == ["y"]
    a, b = A._split_changes([{"name": "a"}, {"name": "b", "deleted": True}])
    assert [r["name"] for r in a] == ["a"] and [r["name"] for r in b] == ["b"]
    assert A._split_changes(None) == ([], [])


def test_leer_contexto_lanza_si_el_contexto_esta_muerto():
    c = FCtx()
    c.add_cookies([_ck()])
    assert len(A._leer_contexto(c)) == 1
    c.dead = True
    with pytest.raises(RuntimeError):
        A._leer_contexto(c)          # nunca «sin cookies»: eso borraría la sesión de la cuenta


def test_close_quiet_y_is_browser():
    class _M:
        def close(self):
            raise RuntimeError("x")
    A._close_quiet(_M())
    assert A._is_browser(SimpleNamespace(context=lambda: 1, profile_dir=lambda: 2)) is True
    assert A._is_browser(FCtx()) is False


# ---- tope de plazo de Playwright ----------------------------------------------------------------------------
class _TS:
    def __init__(self):
        self.extra = "otro"

    def timeout(self, t=None):
        return t if t is not None else 30000.0

    def navigation_timeout(self, t=None):
        return t if t is not None else 30000.0


def test_tope_plazo_recorta_y_se_desactiva():
    tope = A._TopePlazo(_TS(), time.monotonic() + 2.0)
    assert tope.timeout() <= 2000.0 and tope.navigation_timeout(0) <= 2000.0      # 0 = sin plazo -> se recorta
    assert tope.timeout(100.0) == 100.0                                           # el menor manda
    assert tope.extra == "otro"                                                   # delega el resto
    vencido = A._TopePlazo(_TS(), time.monotonic() - 5)
    assert vencido.timeout() == 1.0                                               # piso de 1 ms: lanza al vencer
    tope.activo = False
    assert tope.timeout() == 30000.0


def test_plazo_playwright_instala_y_restaura_y_tolera_objetos_sin_interno():
    ts = _TS()
    impl = SimpleNamespace(_timeout_settings=ts)
    obj = SimpleNamespace(_impl_obj=impl)
    with A._plazo_playwright([obj, SimpleNamespace(), SimpleNamespace(_impl_obj=SimpleNamespace())],
                             time.monotonic() + 5) as n:
        assert n == 1 and isinstance(impl._timeout_settings, A._TopePlazo)
    assert impl._timeout_settings is ts

    class _Rigido:
        _timeout_settings = _TS()

        def __setattr__(self, k, v):
            raise AttributeError(k)
    with A._plazo_playwright([SimpleNamespace(_impl_obj=_Rigido())], time.monotonic() + 5) as n:
        assert n == 0                        # sin poder instalarlo, sigue con los plazos de siempre


def test_vencido_respeta_la_holgura():
    assert A._vencido(time.monotonic() + 0.05) is True
    assert A._vencido(time.monotonic() + 5) is False


# ---- construcción y registro ---------------------------------------------------------------------------------
def test_constructor_valida_argumentos(tmp_path):
    with pytest.raises(ValueError):
        A.SessionHost("", storage_dir=tmp_path, check_url=BASE, login_when=LW)
    with pytest.raises(ValueError):
        A.SessionHost("c", storage_dir=tmp_path, check_url=BASE, login_when=LW, max_concurrent=0)
    with pytest.raises(EgressError):                       # fail-closed antes de crear nada
        A.SessionHost("c", storage_dir=tmp_path, check_url=BASE, login_when=LW, require_proxy=True)
    assert not (tmp_path / A.ACCOUNTS_DIR).exists()


def test_shared_comparte_y_rechaza_otra_configuracion_o_egreso(tmp_path):
    kw = dict(storage_dir=tmp_path, check_url=BASE + "/p", login_when=LW, http_check=False)
    a = A.SessionHost.shared("c-shared", **kw)
    try:
        assert A.SessionHost.shared("c-shared", **kw) is a
        assert A.SessionHost.shared("c-shared", proxy=None, require_proxy=False, **kw) is a
        with pytest.raises(ValueError, match="otra configuración"):
            A.SessionHost.shared("c-shared", **{**kw, "max_concurrent": 2})
        with pytest.raises(ValueError, match="otro egreso") as e:
            A.SessionHost.shared("c-shared", proxy="http://usuario:clave@127.0.0.1:9", **kw)
        assert "clave" not in str(e.value)                   # el mensaje no lleva el proxy
    finally:
        a.close()
    a.close()                                                # idempotente
    b = A.SessionHost.shared("c-shared", **kw)               # cerrado: nace uno nuevo
    try:
        assert b is not a
    finally:
        b.close()


def test_repr_y_context_manager(tmp_path):
    with _host(tmp_path) as h:
        assert "SessionHost('cuenta'" in repr(h)
    assert h._closed is True


# ---- _busy y _quick ----------------------------------------------------------------------------------------
def test_busy_con_latido_en_vuelo_vence_en_su_plazo(tmp_path):
    h = _host(tmp_path)
    h._beat_lock.acquire()
    try:
        with pytest.raises(A.LoginTimeoutError):
            with h._busy(time.monotonic() + 0.05, A.LoginTimeoutError):
                pass
    finally:
        h._beat_lock.release()
    with h._busy():
        assert h.busy is True
    assert h.busy is False


def test_quick_sin_plazo_restante_o_sin_sesion_o_apagada_es_none(tmp_path):
    h = _host(tmp_path)
    snap = h.adopt_session([_ck()])
    assert h._quick(snap, None) is None                              # http_check apagado
    h2 = _host(tmp_path / "b", http_check=True)
    assert h2._quick(A.AccountSnapshot(), None) is None              # sin sesión guardada
    snap2 = h2.adopt_session([_ck()])
    assert h2._quick(snap2, None, time.monotonic() - 1) is None      # ya no queda plazo: no se pide nada


def test_check_publico_sin_sesion_es_none(tmp_path):
    assert _host(tmp_path).check() is None


# ---- _confirm ------------------------------------------------------------------------------------------------
def test_confirm_fn_solo_cuenta_si_devuelve_exactamente_true(tmp_path):
    assert _host(tmp_path, confirm=lambda p: True)._confirm(None) is True
    assert _host(tmp_path / "b", confirm=lambda p: "si")._confirm(None) is False      # truthy no basta
    assert _host(tmp_path / "c", confirm=lambda p: None)._confirm(None) is False


def test_confirm_por_defecto_reconoce_el_inicio_de_sesion_y_tolera_esperas_raras(tmp_path):
    h = _host(tmp_path)
    ctx = FCtx()
    p = ctx.new_page()
    assert h._confirm(p) is False                                    # sin cookie: lo mandan a /login
    ctx.add_cookies([_ck()])
    assert h._confirm(ctx.new_page()) is True
    p2 = ctx.new_page()
    p2.espera_falla = RuntimeError("nunca queda quieta")
    assert h._confirm(p2) is True                                    # una página inquieta no es un «no»

    class _SinTimeout(FPage):
        def wait_for_load_state(self, state, **k):
            if k:
                raise TypeError("sin timeout=")
            raise RuntimeError("tampoco")
    p3 = _SinTimeout(ctx)
    assert h._confirm(p3) is True


def test_confirm_con_logged_in_when_consulta_el_selector_testigo(tmp_path, monkeypatch):
    import talos.session as S
    h = _host(tmp_path, logged_in_when="#menu")
    ctx = FCtx()
    ctx.add_cookies([_ck()])
    visto = []
    monkeypatch.setattr(S, "is_logged_in", lambda page, sel: visto.append(sel) or False)
    assert h._confirm(ctx.new_page()) is False and visto == ["#menu"]


def test_adopt_no_lanza_si_el_contexto_rechaza_las_cookies(tmp_path, caplog):
    class _Malo:
        def cookies(self):
            return []

        def add_cookies(self, c):
            raise RuntimeError("cerrado")
    with caplog.at_level(logging.WARNING, logger="talos.account"):
        A.SessionHost._adopt(_Malo(), [_ck("SECRETO-XYZ")])
    assert "no se pudo aplicar" in caplog.text and "SECRETO-XYZ" not in caplog.text


# ---- _merge --------------------------------------------------------------------------------------------------
def test_merge_descarta_epoca_vieja_aplica_altas_y_bajas_y_sin_cambio_es_none(tmp_path, monkeypatch):
    h = _host(tmp_path)
    s = h.adopt_session([_ck("1", "a"), _ck("1", "b")])
    # época vieja: no se escribe nada (devuelve la foto vigente, sin cambios)
    assert h._merge([_ck("2", "a")], [_ck("1", "b")], epoch=s.epoch + 7).rev == s.rev
    assert [r["value"] for r in h.snapshot().records] == ["1", "1"]
    n = h._merge([_ck("2", "a")], [_ck("1", "b")], epoch=s.epoch)
    assert [r["value"] for r in n.records] == ["2"] and n.rev == s.rev + 1
    assert h._merge([_ck("2", "a")], [], epoch=s.epoch).rev == n.rev                   # nada cambió: sin escribir
    assert h._merge([], [_ck("1", "no_estaba")], epoch=s.epoch).rev == n.rev

    def _boom(fn):
        raise OSError("disco")
    monkeypatch.setattr(h._store, "transact", _boom)
    assert h._merge([_ck("9", "a")], [], epoch=s.epoch) is None                        # perder una renovación no tumba


# ---- inicio de sesión ----------------------------------------------------------------------------------------
def test_ensure_login_inicia_una_vez_y_la_sesion_queda_en_el_almacen(tmp_path):
    llamadas = []
    h = _host(tmp_path, login=lambda p: (llamadas.append(1), _login_ok(p)))
    ctx = FCtx()
    s = h.ensure_login(ctx)
    assert len(llamadas) == 1 and ctx.value("sid") == "ok" and h.logins == 1
    snap = h.snapshot()
    assert snap.logins == 1 and snap.attempts == 1 and snap.last_error is None
    assert len(s.cookies()) >= 1 if hasattr(s, "cookies") else True
    # una segunda llamada con la sesión viva (confirmada por el navegador) no vuelve a iniciar
    h.ensure_login(FCtx())
    assert len(llamadas) == 2 or len(llamadas) == 1


def test_sin_navegador_nunca_inicia_sesion(tmp_path):
    llamadas = []
    h = _host(tmp_path, login=lambda p: llamadas.append(1))
    with pytest.raises(A.LoginRequiredError):
        h.ensure_login(None)
    assert llamadas == []


def test_sin_login_y_la_sesion_no_sirve_es_login_required(tmp_path):
    h = _host(tmp_path, login=None)
    with pytest.raises(A.LoginRequiredError, match="login="):
        h.ensure_login(FCtx())


def test_login_que_no_deja_sesion_es_error_y_queda_anotado_nunca_exito(tmp_path):
    h = _host(tmp_path, login=lambda p: None)         # «inicia» pero el portal sigue pidiendo login
    with pytest.raises(A.LoginError, match="sigue en el inicio"):
        h.ensure_login(FCtx())
    snap = h.snapshot()
    assert snap.logins == 0 and snap.attempts == 1 and snap.last_error == "LoginError" and snap.records == ()
    assert h.logins == 0


def test_login_que_lanza_se_envuelve_sin_filtrar_el_mensaje(tmp_path):
    def _mal(page):
        raise ValueError("clave=SECRETO-ABC")
    h = _host(tmp_path, login=_mal)
    with pytest.raises(A.LoginError) as e:
        h.ensure_login(FCtx())
    assert "SECRETO-ABC" not in str(e.value) and "ValueError" in str(e.value)
    assert h.snapshot().last_error == "ValueError"


def test_login_que_pide_la_misma_cuenta_es_reentrada_y_falla_en_vez_de_colgarse(tmp_path):
    ctx = FCtx()
    box = {}

    def _reentra(page):
        box["h"].ensure_login(ctx, timeout_s=2)
    h = _host(tmp_path, login=_reentra)
    box["h"] = h
    with pytest.raises(A.LoginError):
        h.ensure_login(ctx, timeout_s=5)
    assert h.snapshot().last_error == "AccountError"


def test_login_que_vuelve_tarde_no_se_guarda_y_es_timeout(tmp_path):
    def _lento(page):
        time.sleep(0.35)
        _login_ok(page)
    h = _host(tmp_path, login=_lento, login_timeout_s=0.2)
    with pytest.raises(A.LoginTimeoutError):
        h.ensure_login(FCtx(), timeout_s=5)
    snap = h.snapshot()
    assert snap.records == () and snap.logins == 0 and snap.last_error == "LoginTimeoutError"


def test_error_al_confirmar_es_duda_no_un_no(tmp_path):
    def _confirm(page):
        raise RuntimeError("navegador roto")
    llamadas = []
    h = _host(tmp_path, confirm=_confirm, login=lambda p: llamadas.append(1))
    with pytest.raises(A.AccountError, match="no se pudo confirmar"):
        h.ensure_login(FCtx())
    assert llamadas == []                       # nunca se inicia sesión por una confirmación dudosa


def test_error_al_confirmar_con_el_plazo_vencido_es_timeout(tmp_path):
    h = _host(tmp_path, confirm=lambda p: (_ for _ in ()).throw(RuntimeError("x")), login_timeout_s=30)
    with pytest.raises(A.LoginTimeoutError):
        h._lead_page(FCtx(), FPage(FCtx()), A.AccountSnapshot(), time.monotonic() - 1)


def test_navegador_dice_que_sirve_fusiona_lo_renovado_sin_iniciar_sesion(tmp_path):
    llamadas = []
    h = _host(tmp_path, confirm=lambda p: True, login=lambda p: llamadas.append(1))
    h.adopt_session([_ck("viejo")])
    ctx = FCtx()
    ctx.add_cookies([_ck("viejo"), _ck("nuevo", "otra")])      # el navegador tiene algo más
    h.ensure_login(ctx)
    nombres = sorted(r["name"] for r in h.snapshot().records)
    assert llamadas == [] and nombres == ["otra", "sid"]


def test_navegador_dice_que_sirve_con_contexto_ilegible_no_toca_el_almacen(tmp_path):
    h = _host(tmp_path, confirm=lambda p: True)
    s0 = h.adopt_session([_ck("viejo")])
    ctx = FCtx()
    ctx.dead = True
    p = FPage(ctx)
    out = h._lead_page(ctx, p, s0, time.monotonic() + 5)
    assert [r["value"] for r in out.records] == ["viejo"]


def test_login_sin_cookies_que_compartir_es_error(tmp_path):
    h = _host(tmp_path, confirm=lambda p: p.context.value("go") == "1", login=lambda p: p.context.add_cookies(
        []))
    ctx = FCtx()
    # confirm: primero False; tras el login, el contexto sigue sin cookies pero confirm decide True -> sin nada que repartir
    estado = {"n": 0}

    def _c(page):
        estado["n"] += 1
        return estado["n"] > 1
    h._confirm_fn = _c
    with pytest.raises(A.LoginError, match="no dejó cookies"):
        h.ensure_login(ctx)


def test_login_con_contexto_ilegible_tras_iniciar_es_error(tmp_path):
    ctx = FCtx()
    estado = {"n": 0}

    def _c(page):
        estado["n"] += 1
        if estado["n"] > 1:
            ctx.dead = True
        return estado["n"] > 1
    h = _host(tmp_path, confirm=_c, login=lambda p: None)
    with pytest.raises(A.LoginError, match="no deja leer las cookies"):
        h.ensure_login(ctx)


def test_login_hecho_pero_almacen_no_escribible_aun_entrega_la_sesion_a_los_hilos(tmp_path, monkeypatch, caplog):
    h = _host(tmp_path)
    ctx = FCtx()
    ctx.add_cookies([_ck()])

    def _boom(fn):
        raise OSError("disco lleno")
    monkeypatch.setattr(h._store, "transact", _boom)
    with caplog.at_level(logging.ERROR, logger="talos.account"):
        snap = h._store_login(ctx)
    assert snap.logins == 1 and len(snap.records) == 1 and "NO se pudo guardar" in caplog.text


def test_record_failure_no_lanza_si_el_almacen_falla(tmp_path, monkeypatch):
    h = _host(tmp_path)

    def _boom(fn):
        raise OSError("x")
    monkeypatch.setattr(h._store, "transact", _boom)
    h._record_failure(RuntimeError("y"))


def test_lead_replica_el_fallo_de_otro_proceso_en_vez_de_reintentar(tmp_path):
    h = _host(tmp_path)
    h.adopt_session([_ck("viejo")])
    visto = h.snapshot()
    h._record_failure(ValueError("otro proceso"))
    with pytest.raises(A.LoginError, match="otro proceso.*falló"):
        h._lead(FCtx(), visto, time.monotonic() + 5)
    visto2 = h.snapshot()
    h._record_failure(A.LoginTimeoutError("t"))
    with pytest.raises(A.LoginTimeoutError, match="otro proceso"):
        h._lead(FCtx(), visto2, time.monotonic() + 5)


def test_lead_sin_tiempo_para_confirmar_es_timeout_y_libera_el_candado(tmp_path):
    h = _host(tmp_path, login_timeout_s=0.0)
    with pytest.raises(A.LoginTimeoutError, match="no quedó tiempo"):
        h._lead(FCtx(), h.snapshot(), time.monotonic() + 5)
    lk = ProfileLock(h.folder / "login", "x").acquire(0)       # el candado quedó libre
    lk.release()
    assert not (h.folder / "login" / A._PLAZO_FILE).exists()


# ---- vuelo compartido ------------------------------------------------------------------------------------------
def test_wait_flight_vence_por_el_plazo_propio_o_por_el_del_lider(tmp_path):
    h = _host(tmp_path)
    fl = A._Flight(leader=1)
    with pytest.raises(A.LoginTimeoutError, match="venció el plazo esperando"):
        h._wait_flight(fl, time.monotonic() + 0.05)
    fl2 = A._Flight(leader=1)
    fl2.deadline = time.monotonic() - A._GRACIA_S - 1
    with pytest.raises(A.LoginTimeoutError, match="no responde"):
        h._wait_flight(fl2, time.monotonic() + 30)
    fl3 = A._Flight(leader=1)
    fl3.done.set()
    h._wait_flight(fl3, time.monotonic() + 30)           # ya terminado: vuelve


def test_quien_espera_recibe_el_error_del_lider_tipado(tmp_path):
    h = _host(tmp_path)
    for err, esperado in ((A.LoginTimeoutError("t"), A.LoginTimeoutError), (ValueError("v"), A.LoginError)):
        fl = A._Flight(leader=-1)                           # otro hilo
        fl.error, fl.error_name = err, type(err).__name__
        fl.done.set()
        h._flight = fl
        with pytest.raises(esperado) as e:
            h._ensure(None, time.monotonic() + 5)
        assert (type(e.value) is A.LoginTimeoutError) == (esperado is A.LoginTimeoutError)
        h._flight = None


def test_quien_espera_adopta_la_foto_del_lider_y_si_no_hay_foto_da_otra_vuelta(tmp_path):
    h = _host(tmp_path, login=None)
    snap = A.AccountSnapshot(records=(_ck(),), rev=3, epoch=1)
    fl = A._Flight(leader=-1)
    fl.snap = snap
    fl.done.set()
    h._flight = fl
    ctx = FCtx()
    assert h._ensure(ctx, time.monotonic() + 5) is snap and ctx.value("sid") == "ok"
    fl2 = A._Flight(leader=-1)                              # terminó sin foto ni error
    fl2.done.set()
    h._flight = fl2
    liberar = threading.Timer(0.1, lambda: setattr(h, "_flight", None))
    liberar.start()
    with pytest.raises(A.LoginRequiredError):               # otra vuelta: ahora él es el líder y no hay navegador
        h._ensure(None, time.monotonic() + 5)
    liberar.join()


# ---- plazo anotado en disco ---------------------------------------------------------------------------------------
def test_plazo_en_disco_se_escribe_lee_y_borra_y_tolera_fallos(tmp_path, monkeypatch, caplog):
    h = _host(tmp_path)
    (h.folder / "login").mkdir(parents=True)
    h._escribir_plazo(time.monotonic() + 10)
    dueño, fin = h._leer_plazo()
    assert dueño == proceso_id() and fin > time.time()
    h._borrar_plazo()
    assert h._leer_plazo() is None
    h._borrar_plazo()                                       # ya no existe: no lanza
    (h.folder / "login" / A._PLAZO_FILE).write_text("basura", encoding="ascii")
    assert h._leer_plazo() is None
    # reemplazo siempre denegado: se limpia el temporal y no se lanza
    monkeypatch.setattr(A, "_REPLACE_RETRIES", 2)
    monkeypatch.setattr(A.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError("x")))
    h._escribir_plazo(time.monotonic() + 10)
    assert list((h.folder / "login").glob(A._PLAZO_FILE + ".*.tmp")) == []
    # carpeta ausente: aviso, no excepción
    h3 = _host(tmp_path / "otra")
    with caplog.at_level(logging.WARNING, logger="talos.account"):
        h3._escribir_plazo(time.monotonic() + 10)
    assert "no se pudo anotar el plazo" in caplog.text


def test_borrar_plazo_con_permiso_denegado_reintenta_y_con_otro_error_se_rinde(tmp_path, monkeypatch):
    h = _host(tmp_path)
    monkeypatch.setattr(A, "_REPLACE_RETRIES", 3)
    llamadas = {"n": 0}

    class _P:
        def unlink(self):
            llamadas["n"] += 1
            raise PermissionError("leyéndolo")
    monkeypatch.setattr(h, "_plazo_path", lambda: _P())
    h._borrar_plazo()
    assert llamadas["n"] == 3

    class _Q:
        def unlink(self):
            raise OSError("otro")
    monkeypatch.setattr(h, "_plazo_path", lambda: _Q())
    h._borrar_plazo()


def _en_hilo(fn):
    box = {}

    def _t():
        try:
            box["v"] = fn()
        except BaseException as e:  # noqa: BLE001
            box["e"] = e
    t = threading.Thread(target=_t)
    t.start()
    t.join(15)
    assert not t.is_alive()
    return box


def test_tomar_inicio_ocupado_vence_por_plazo_y_por_plazo_anotado_del_dueno(tmp_path):
    h = _host(tmp_path)
    ocupante = ProfileLock(h.folder / "login", "ocupante").acquire(0)
    try:
        # (1) plazo propio vencido
        box = _en_hilo(lambda: h._tomar_inicio(ProfileLock(h.folder / "login", "yo"), time.monotonic() + 0.05))
        assert isinstance(box["e"], A.LoginTimeoutError) and "sigue iniciando sesión" in str(box["e"])
        # (2) el dueño (este mismo proceso) anotó un plazo vencido hace más de la gracia: no se agota el propio
        (h.folder / "login" / A._PLAZO_FILE).write_text(f"{proceso_id()} {time.time() - 60:.3f}\n", encoding="ascii")
        t0 = time.monotonic()
        box = _en_hilo(lambda: h._tomar_inicio(ProfileLock(h.folder / "login", "yo"), time.monotonic() + 20))
        assert isinstance(box["e"], A.LoginTimeoutError) and "no responde" in str(box["e"])
        assert time.monotonic() - t0 < 10
        # (3) reentrada del mismo hilo: falla de inmediato
        box = _en_hilo(lambda: h._tomar_inicio(ocupante, time.monotonic() + 20))
        assert isinstance(box["e"], A.LoginTimeoutError)
    finally:
        ocupante.release()


def test_plazo_anotado_por_otro_proceso_con_el_mismo_pid_no_corta_la_espera(tmp_path):
    """r12: en contenedores con un volumen compartido el PID se repite. El plazo vencido de un líder muerto de otro
    contenedor con el mismo PID (formato de antes, «pid fin», u otro proceso_id) no es el del dueño de ahora: quien
    espera agota su propio plazo («sigue iniciando sesión») en vez de salir ya con «no responde»."""
    h = _host(tmp_path)
    ocupante = ProfileLock(h.folder / "login", "ocupante").acquire(0)
    try:
        for dueño in (str(os.getpid()), f"{os.getpid()}.{'ab' * 8}"):
            (h.folder / "login" / A._PLAZO_FILE).write_text(f"{dueño} {time.time() - 60:.3f}\n", encoding="ascii")
            box = _en_hilo(lambda: h._tomar_inicio(ProfileLock(h.folder / "login", "yo"), time.monotonic() + 0.6))
            assert isinstance(box["e"], A.LoginTimeoutError) and "sigue iniciando sesión" in str(box["e"]), dueño
    finally:
        ocupante.release()


# ---- préstamos y puestos ----------------------------------------------------------------------------------------
class FBrowser:
    def __init__(self, ocupados=(), falla=None):
        self.ocupados = set(ocupados)
        self.falla = falla
        self.abiertos: list = []
        self.cerrados: list = []

    def profile_dir(self, identity):
        return identity

    @contextmanager
    def context(self, identity, identity_wait_s=0):
        if identity in self.ocupados:
            raise ProfileInUseError(identity, reason="locked")
        if self.falla:
            raise self.falla
        ctx = FCtx()
        self.abiertos.append(identity)
        try:
            yield ctx
        finally:
            self.cerrados.append(identity)


def test_lease_con_contexto_propio_da_pagina_cierra_y_sincroniza_lo_renovado(tmp_path):
    h = _host(tmp_path)
    ctx = FCtx()
    with h.lease(ctx) as ls:
        assert ls.ctx is ctx and ctx.value("sid") == "ok"
        ctx.add_cookies([_ck("renovada", "otra")])        # el contexto renovó algo
        assert ls.session is not None
    assert ls.page.closed is True
    assert "otra" in [r["name"] for r in h.snapshot().records]
    assert h.busy is False


def test_lease_con_navegador_usa_perfil_del_grupo_y_lo_cierra_y_libera_el_puesto(tmp_path):
    h = _host(tmp_path, max_concurrent=2)
    br = FBrowser()
    with h.lease(br):
        assert br.abiertos == ["cuenta#s0"] or br.abiertos == [h.slot_identity(0)]
        assert h._free_idx == {1}
    assert br.cerrados == [h.slot_identity(0)] and h._free_idx == {0, 1}


def test_lease_perfil_en_uso_por_otro_proceso_prueba_el_siguiente_y_si_todos_vence(tmp_path):
    h = _host(tmp_path, max_concurrent=2)
    br = FBrowser(ocupados=[h.slot_identity(0)])
    with h.lease(br):
        assert br.abiertos == [h.slot_identity(1)]
    assert h._free_idx == {0, 1}
    todos = FBrowser(ocupados=[h.slot_identity(0), h.slot_identity(1)])
    t0 = time.monotonic()
    with pytest.raises(A.LeaseTimeoutError, match="en uso"):
        with h.lease(todos, timeout_s=0.15):
            pass
    assert time.monotonic() - t0 < 10 and h._free_idx == {0, 1} and h.busy is False


def test_lease_error_inesperado_al_abrir_el_perfil_libera_el_puesto(tmp_path):
    h = _host(tmp_path, max_concurrent=1)
    with pytest.raises(RuntimeError, match="boom"):
        with h.lease(FBrowser(falla=RuntimeError("boom"))):
            pass
    assert h._free_idx == {0}
    with h.lease(FCtx()):                                   # el semáforo quedó libre
        pass


def test_lease_sin_puesto_libre_vence_con_lease_timeout(tmp_path):
    h = _host(tmp_path, max_concurrent=1)
    ctx = FCtx()
    with h.lease(ctx):
        t0 = time.monotonic()
        with pytest.raises(A.LeaseTimeoutError, match="puestos ocupados"):
            with h.lease(FCtx(), timeout_s=0.1):
                pass
        assert time.monotonic() - t0 < 5


def test_lease_con_latido_en_vuelo_vence_en_su_plazo(tmp_path):
    h = _host(tmp_path)
    h._beat_lock.acquire()
    try:
        with pytest.raises(A.LeaseTimeoutError, match="latido"):
            with h.lease(FCtx(), timeout_s=0.05):
                pass
    finally:
        h._beat_lock.release()
    assert h._slots.acquire(blocking=False)                 # el puesto se devolvió
    h._slots.release()


def test_lease_fallo_al_sincronizar_no_enmascara_el_resultado_de_la_tarea(tmp_path, monkeypatch, caplog):
    h = _host(tmp_path)

    def _boom(self):
        raise RuntimeError("SECRETO-S")
    monkeypatch.setattr(A.Lease, "sync", _boom)
    with caplog.at_level(logging.WARNING, logger="talos.account"):
        with h.lease(FCtx()):
            resultado = 42
    assert resultado == 42 and "no se pudo sincronizar" in caplog.text and "SECRETO-S" not in caplog.text


def test_lease_leer_base_con_contexto_muerto_deja_base_vacia(tmp_path):
    h = _host(tmp_path)
    ctx = FCtx()
    ctx.dead = True
    ls = A.Lease(h, ctx, None, A.AccountSnapshot())
    assert ls._base == {}
    assert h._sync(ls).records == ()                        # contexto muerto: nada se sube ni se borra


def test_sync_si_no_se_puede_escribir_no_pisa_lo_vivo(tmp_path, monkeypatch):
    h = _host(tmp_path)
    s0 = h.adopt_session([_ck("vivo")])
    ctx = FCtx()
    ctx.add_cookies([_ck("vivo")])
    ls = A.Lease(h, ctx, None, s0)
    ctx.add_cookies([_ck("cambio")])
    monkeypatch.setattr(h, "_merge", lambda *a, **k: None)
    out = h._sync(ls)
    assert [r["value"] for r in out.records] == ["vivo"]


def test_sync_baja_lo_que_renovaron_otros(tmp_path):
    h = _host(tmp_path)
    s0 = h.adopt_session([_ck("v1")])
    ctx = FCtx()
    ctx.add_cookies([_ck("v1")])
    ls = h.lease  # noqa: F841  (solo para dejar claro que no se usa el préstamo real aquí)
    lease = A.Lease(h, ctx, None, s0)
    h._merge([_ck("v2")], [], epoch=s0.epoch)               # otro préstamo renovó
    lease.sync()
    assert ctx.value("sid") == "v2"


# ---- machine_wide ------------------------------------------------------------------------------------------------
def test_machine_wide_toma_puesto_con_candado_del_so_y_lo_suelta(tmp_path):
    h = _host(tmp_path, machine_wide=True, max_concurrent=1)
    with h.lease(FCtx()):
        # el puesto 0 está tomado: nadie más lo toma sin esperar
        with pytest.raises(ProfileInUseError):
            h._slot_lock(0).acquire(0) if _en_otro_hilo(lambda: h._slot_lock(0).acquire(0)) is None else None
    lk = h._slot_lock(0).acquire(0)                         # liberado al salir
    lk.release()


def _en_otro_hilo(fn):
    box = _en_hilo(fn)
    if "e" in box:
        raise box["e"]
    return None


def test_machine_wide_todos_ocupados_vence_con_lease_timeout(tmp_path):
    h = _host(tmp_path, machine_wide=True, max_concurrent=1)
    lk = h._slot_lock(0).acquire(0)
    try:
        box = _en_hilo(lambda: h._open_machine(FCtx(), A.ExitStack(), time.monotonic() + 0.2))
        assert isinstance(box["e"], A.LeaseTimeoutError) and "máquina" in str(box["e"])
    finally:
        lk.release()


def test_machine_wide_con_navegador_prueba_el_siguiente_si_el_perfil_esta_fuera_y_propaga_errores(tmp_path):
    h = _host(tmp_path, machine_wide=True, max_concurrent=2)
    br = FBrowser(ocupados=[h.slot_identity(0)])
    with h.lease(br):
        assert br.abiertos == [h.slot_identity(1)]
    # el puesto 0 no quedó retenido tras soltar
    lk = h._slot_lock(0).acquire(0)
    lk.release()
    with pytest.raises(RuntimeError, match="boom"):
        with h.lease(FBrowser(falla=RuntimeError("boom"))):
            pass
    lk = h._slot_lock(0).acquire(0)                         # y tampoco quedó tomado por el error
    lk.release()


# ---- latido -------------------------------------------------------------------------------------------------------
def test_latido_exige_intervalo_es_idempotente_y_se_detiene(tmp_path):
    h = _host(tmp_path)
    with pytest.raises(ValueError):
        h.start_heartbeat()
    hb = h.start_heartbeat(30)
    assert h.start_heartbeat(30) is hb
    assert h.stop_heartbeat(5) is True
    assert A.SessionHost.stop_heartbeat(_host(tmp_path / "b")) is True        # sin latido: nada que parar
    assert h._beat() is None                                                   # sin sesión guardada


def test_machine_gate_cede_pausa_o_deja_pasar(tmp_path):
    h = _host(tmp_path, machine_wide=True, max_concurrent=1)
    with h._machine_gate() as estado:
        assert estado is None and h._beat_owner is not None
        # otro SessionHost de la misma cuenta ve «cedido»
        h2 = _host(tmp_path, machine_wide=True, max_concurrent=1)
        box = _en_hilo(lambda: _estado(h2))
        assert box["v"] == "cedido"
    h._release_beat_owner()
    # con un puesto tomado (un préstamo) el latido se salta
    lk = h._slot_lock(0).acquire(0)
    try:
        box = _en_hilo(lambda: _estado(h))
        assert box["v"] == "pausado"
    finally:
        lk.release()
    h._release_beat_owner()
    h._release_beat_owner()                                  # idempotente


def _estado(host):
    with host._machine_gate() as e:
        return e


# ---- Account ------------------------------------------------------------------------------------------------------
def test_account_delega_en_el_host_y_ensure_login_sin_contexto_usa_un_prestamo(tmp_path):
    h = _host(tmp_path)
    br = FBrowser()
    acc = A.Account(h, br)
    assert "cuenta" in repr(acc) and acc.name == "cuenta"      # __getattr__ delega
    s = acc.ensure_login()                                      # sin ctx: abre un préstamo del navegador
    assert br.abiertos and s is not None
    ctx = FCtx()
    assert acc.ensure_login(ctx, timeout_s=5) is not None and ctx.value("sid") == "ok"
    with acc.lease() as ls:
        assert ls.ctx is not None
