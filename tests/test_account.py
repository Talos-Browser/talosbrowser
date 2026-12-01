"""Caso 08: :class:`talos.account.SessionHost`, un solo inicio de sesión por cuenta entre hilos y procesos.

Servidor local en 127.0.0.1 (puerto libre) que cuenta los inicios, invalida la sesión anterior en cada uno y vence
por inactividad. Los hilos usan el contexto falso de ``_http_ctx`` (navega por HTTP real); los procesos, un hijo con
*spawn* (``_account_child``); y una prueba usa Chromium real. Credenciales y cookies sintéticas."""
import multiprocessing
import os
import threading
import time

import pytest

import _account_child
from _http_ctx import HttpContext, login_http
from _login_site import Sitio, servir
from talos.account import (AccountError, LeaseTimeoutError, LoginError, LoginRequiredError, LoginTimeoutError,
                           SessionHost)

LW = "url:/login"
VIEJA = [{"name": "sid", "value": "vieja", "domain": "127.0.0.1", "path": "/", "expires": -1}]


def _host(tmp_path, base, **kw):
    kw.setdefault("login", login_http(base))
    return SessionHost("cuenta", storage_dir=tmp_path, check_url=base + "/panel", login_when=LW, **kw)


def _dato(ctx, base):
    p = ctx.new_page()
    p.goto(base + "/dato")
    return "DATO-42" in p.content()


def _hasta(cond, plazo_s):
    """Espera a que ``cond()`` se cumpla, mirando cada 20 ms, hasta ``plazo_s``."""
    fin = time.monotonic() + plazo_s
    while not cond():
        if time.monotonic() > fin:
            return False
        time.sleep(0.02)
    return True


def _hilos(n, fn):
    barrera = threading.Barrier(n)
    out, errores = [None] * n, [None] * n

    def correr(i):
        try:
            barrera.wait(10)
            out[i] = fn(i)
        except BaseException as exc:  # noqa: BLE001
            errores[i] = exc
    hs = [threading.Thread(target=correr, args=(i,)) for i in range(n)]
    for h in hs:
        h.start()
    for h in hs:
        h.join(60)
    assert not any(h.is_alive() for h in hs), "un hilo quedó colgado"
    return out, errores


# ---- un solo vuelo entre hilos ------------------------------------------------------------------------------
def test_cuatro_hilos_con_la_sesion_vencida_hacen_un_solo_inicio(tmp_path):
    sitio = Sitio(login_delay_s=0.4)                        # el inicio tarda: los otros 3 llegan con él en curso
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        host.adopt_session(VIEJA)

        def tarea(i):
            ctx = HttpContext()
            host.ensure_login(ctx, timeout_s=30)
            return _dato(ctx, base)
        out, errores = _hilos(4, tarea)
    assert errores == [None] * 4 and out == [True] * 4
    assert sitio.inicios == 1 and host.logins == 1
    snap = host.snapshot()
    assert snap.logins == 1 and snap.attempts == 1 and snap.epoch == 2


def test_quien_llega_tarde_al_vuelo_recomprueba_y_no_inicia_otro(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        host.adopt_session(VIEJA)
        vista = host.snapshot()                             # este hilo vio la sesión vieja…
        otro = _host(tmp_path, base)                        # …y otro dueño (otro proceso) inició sesión
        otro.ensure_login(HttpContext())
        ctx = HttpContext()
        snap = host._lead(ctx, vista, time.monotonic() + 10)
        assert _dato(ctx, base)
    assert sitio.inicios == 1 and host.logins == 0 and snap.logins == 1


def test_excepcion_a_mitad_del_inicio_suelta_el_candado_y_despierta_a_todos(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        llamadas = []

        def roto(page):
            llamadas.append(1)
            time.sleep(0.3)
            raise RuntimeError("se cayó el formulario")
        host = _host(tmp_path, base, login=roto)
        host.adopt_session(VIEJA)
        t0 = time.monotonic()
        _out, errores = _hilos(3, lambda i: host.ensure_login(HttpContext(), timeout_s=20))
        assert time.monotonic() - t0 < 10
        assert all(isinstance(e, LoginError) for e in errores) and len(llamadas) == 1   # un intento, no tres
        assert host.snapshot().last_error == "RuntimeError"
        bueno = _host(tmp_path, base)                       # el candado quedó libre: el siguiente inicia sesión
        ctx = HttpContext()
        bueno.ensure_login(ctx, timeout_s=5)
        assert _dato(ctx, base) and sitio.inicios == 1


def test_inicio_que_no_deja_sesion_es_error_no_exito(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base, login=lambda page: None)   # «inicia sesión» sin hacer nada
        with pytest.raises(LoginError):
            host.ensure_login(HttpContext())
    assert host.snapshot().last_error == "LoginError" and host.logins == 0


def test_el_no_dudoso_no_inicia_sesion(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        llamadas = []
        host = _host(tmp_path, base, login=lambda page: llamadas.append(1), confirm=lambda page: True)
        host.adopt_session(VIEJA)
        host.ensure_login(HttpContext())                    # HTTP dice «no», el navegador dice que sirve
        assert host.last_check == (False, "login") and not llamadas
        solo_http = _host(tmp_path, base, login=lambda page: llamadas.append(1))
        with pytest.raises(LoginRequiredError):             # sin navegador nunca se inicia sesión
            solo_http.ensure_login(None)
        host2 = _host(tmp_path, base, login=lambda page: llamadas.append(1), confirm=lambda page: True)
        host2.check_url = base + "/freno"                   # una duda (freno) tampoco
        host2.ensure_login(HttpContext())
        assert host2.last_check == (None, "freno") and not llamadas
    assert sitio.inicios == 0


def test_reentrada_falla_de_inmediato_sin_colgarse(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        host._login = lambda page: host.ensure_login(HttpContext(), timeout_s=30)
        t0 = time.monotonic()
        with pytest.raises(LoginError) as e:
            host.ensure_login(HttpContext(), timeout_s=30)
        assert time.monotonic() - t0 < 5 and isinstance(e.value.__cause__, AccountError)


def test_dos_cuentas_no_se_bloquean_entre_si(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        dentro, soltar = threading.Event(), threading.Event()
        normal = login_http(base)

        def colgado(page):
            dentro.set()
            soltar.wait(20)
            normal(page)
        a = SessionHost("a", storage_dir=tmp_path, check_url=base + "/panel", login_when=LW, login=colgado)
        b = SessionHost("b", storage_dir=tmp_path, check_url=base + "/panel", login_when=LW, login=normal)
        ha = threading.Thread(target=lambda: a.ensure_login(HttpContext(), timeout_s=30))
        ha.start()
        assert dentro.wait(10)
        t0 = time.monotonic()
        b.ensure_login(HttpContext(), timeout_s=5)          # «b» no espera a «a»
        assert time.monotonic() - t0 < 3
        soltar.set()
        ha.join(20)
    assert a.logins == 1 and b.logins == 1


def test_plazo_vencido_esperando_el_inicio_en_curso(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        dentro, soltar = threading.Event(), threading.Event()
        normal = login_http(base)

        def colgado(page):
            dentro.set()
            soltar.wait(20)
            normal(page)
        host = _host(tmp_path, base, login=colgado)
        lider = threading.Thread(target=lambda: host.ensure_login(HttpContext(), timeout_s=30))
        lider.start()
        assert dentro.wait(10)
        with pytest.raises(LoginTimeoutError):
            host.ensure_login(HttpContext(), timeout_s=0.3)
        soltar.set()
        lider.join(20)
        ctx = HttpContext()
        host.ensure_login(ctx, timeout_s=5)                 # ya hay sesión: sin otro inicio
        assert _dato(ctx, base)
    assert sitio.inicios == 1


def test_plazo_vencido_lo_atrapa_un_except_login_error():
    # Quien esperaba un inicio que venció recibía LoginError; con el plazo del líder recibe LoginTimeoutError, que
    # debe seguir cayendo en un `except LoginError` (y en uno de TimeoutError).
    assert issubclass(LoginTimeoutError, LoginError) and issubclass(LoginTimeoutError, TimeoutError)
    assert issubclass(LoginTimeoutError, AccountError)


# ---- entre procesos -------------------------------------------------------------------------------------------
def _mp():
    return multiprocessing.get_context("spawn")


def test_un_solo_inicio_entre_procesos(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        _host(tmp_path, base).adopt_session(VIEJA)
        mp = _mp()
        ready, out = mp.Event(), mp.Queue()
        hijo = mp.Process(target=_account_child.ensure, args=(str(tmp_path), base, ready, out, 1.5))
        hijo.start()
        try:
            assert ready.wait(60)                           # el hijo está DENTRO de su inicio de sesión
            host = _host(tmp_path, base)
            ctx = HttpContext()
            host.ensure_login(ctx, timeout_s=30)            # espera el candado del hijo y adopta su sesión
            assert _dato(ctx, base)
            pid, logins_hijo, dato_hijo = out.get(timeout=30)
        finally:
            hijo.join(30)
    assert sitio.inicios == 1 and logins_hijo == 1 and host.logins == 0 and dato_hijo is True


def test_proceso_que_muere_con_el_candado_no_bloquea_para_siempre(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        mp = _mp()
        ready = mp.Event()
        hijo = mp.Process(target=_account_child.hold_login_lock, args=(str(tmp_path), ready))
        hijo.start()
        try:
            assert ready.wait(60)
            host = _host(tmp_path, base)
            with pytest.raises(LoginTimeoutError):
                host.ensure_login(HttpContext(), timeout_s=0.5)
            hijo.kill()                                     # muere con el candado tomado: el SO lo suelta
            hijo.join(30)
            ctx = HttpContext()
            host.ensure_login(ctx, timeout_s=10)
            assert _dato(ctx, base)
        finally:
            if hijo.is_alive():
                hijo.kill()
    assert sitio.inicios == 1


# ---- préstamos ------------------------------------------------------------------------------------------------
def test_lease_respeta_el_tope_de_concurrencia(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base, max_concurrent=2)
        mu, vivos, pico = threading.Lock(), [0], [0]

        def tarea(i):
            with host.lease(HttpContext(), timeout_s=30) as ls:
                with mu:
                    vivos[0] += 1
                    pico[0] = max(pico[0], vivos[0])
                time.sleep(0.3)
                ok = _dato(ls.ctx, base)
                with mu:
                    vivos[0] -= 1
                return ok
        out, errores = _hilos(5, tarea)
        assert errores == [None] * 5 and out == [True] * 5 and pico[0] == 2
        dentro, soltar = threading.Event(), threading.Event()

        def ocupar():
            with host.lease(HttpContext()):
                dentro.set()
                soltar.wait(10)
        hs = [threading.Thread(target=ocupar) for _ in range(2)]
        for h in hs:
            h.start()
        time.sleep(0.5)
        with pytest.raises(LeaseTimeoutError):
            with host.lease(HttpContext(), timeout_s=0.2):
                pass
        soltar.set()
        for h in hs:
            h.join(10)
    assert sitio.inicios == 1


def test_lease_reparte_lo_renovado_y_descarta_lo_de_una_sesion_vieja(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        with host.lease(HttpContext()) as a, host.lease(HttpContext()) as b:
            a.page.goto(base + "/panel")                    # el servidor renueva en el contexto de «a»
            renov = a.ctx.value("renov")
            a.sync()
            b.sync()
            assert b.ctx.value("renov") == renov            # «b» recibió la renovación de «a»
            otro = _host(tmp_path, base)                    # otro dueño inicia sesión: sesión NUEVA
            sitio.vencer()
            nuevo = HttpContext()
            otro.ensure_login(nuevo)
            sid_nuevo = nuevo.value("sid")
            a.page.goto(base + "/panel")                    # «a» todavía con la sesión vieja (ya inválida)
            a.sync()                                        # su fusión es de otra época: se descarta…
            assert host.snapshot().records and dict(
                (r["name"], r["value"]) for r in host.snapshot().records)["sid"] == sid_nuevo
            assert a.ctx.value("sid") == sid_nuevo          # …y «a» adopta la sesión nueva
            assert _dato(a.ctx, base)
    assert sitio.inicios == 2


def test_contexto_muerto_al_devolver_no_borra_la_sesion_de_todos(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        with pytest.raises(RuntimeError):
            with host.lease(HttpContext()) as ls:
                ls.ctx.dead = True                          # el navegador murió a mitad de la tarea
                raise RuntimeError("la tarea revienta")
        nombres = {r["name"] for r in host.snapshot().records}
        assert "sid" in nombres                             # la sesión sigue en el almacén
        ctx = HttpContext()
        host.ensure_login(ctx)
        assert _dato(ctx, base)
    assert sitio.inicios == 1


def test_inicio_que_no_deja_cookies_es_error(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        vistas = []

        def confirm(page):                                  # «no» antes del inicio, «sí» después
            vistas.append(1)
            return len(vistas) > 1
        host = _host(tmp_path, base, login=lambda page: None, confirm=confirm)
        with pytest.raises(LoginError, match="no dejó cookies"):
            host.ensure_login(HttpContext())
    assert host.snapshot().records == () and host.snapshot().last_error == "LoginError"


def test_el_almacen_no_guarda_la_cookie_en_claro(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        ctx = HttpContext()
        host.ensure_login(ctx)
        sid = ctx.value("sid")
    arch = host.folder / ".talos_account"
    crudo = arch.read_bytes()
    if os.name == "nt":
        assert sid and sid.encode() not in crudo               # DPAPI: cifrado de verdad
    else:
        # POSIX no tiene DPAPI: el archivo va en claro y la protección es el permiso 0600 (medido, docs/GUIA.md).
        assert sid and sid.encode() in crudo
        assert (os.stat(arch).st_mode & 0o777) == 0o600


def test_temporal_de_una_escritura_cortada_se_limpia(tmp_path):
    import os
    host = _host(tmp_path, "http://127.0.0.1:9")
    host.folder.mkdir(parents=True, exist_ok=True)
    huerfano = host.folder / ".talos_account.abc.tmp"       # un proceso murió a mitad de escribir
    huerfano.write_bytes(b"x")
    reciente = host.folder / ".talos_account.def.tmp"       # uno en curso (reciente) no se toca
    reciente.write_bytes(b"x")
    viejo = time.time() - 3600
    os.utime(huerfano, (viejo, viejo))
    host.adopt_session(VIEJA)
    assert not huerfano.exists() and reciente.exists()
    assert host.snapshot().records[0]["value"] == "vieja"


# ---- latido ---------------------------------------------------------------------------------------------------
def test_latido_mantiene_la_cuenta_sin_iniciar_sesion_y_se_pausa_con_tareas(tmp_path):
    # Inactividad de 2,5 s con latido cada 0,15 s: con 0,6 s el préstamo dejaba 0,1 s de holgura y con la máquina
    # cargada (cobertura, CPU al 100 %) la sesión vencía dentro del préstamo y se iniciaba otra vez; con 1,2 s un
    # atasco de más de 1,2 s (dos suites completas, un agente y esta corrida a la vez) dio un segundo inicio una vez
    # (en lazo, 0 de 30).
    sitio = Sitio(inactividad_s=2.5)
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        host.ensure_login(HttpContext())
        hb = host.start_heartbeat(0.15)
        try:
            time.sleep(5.0)                                 # 2 veces la inactividad, sin tareas
            pausados = hb.counts["pausado"]
            with host.lease(HttpContext()) as ls:           # entra sin iniciar sesión
                # Con la tarea en curso el latido no pide nada (pausado no renueva). Se espera al primer pausado y no
                # 0,35 s fijos: con cuatro suites a la vez el latido en vuelo más la espera de 0,15 s no cupo una vez.
                # El plazo deja el préstamo por debajo de la inactividad.
                assert _hasta(lambda: hb.counts["pausado"] > pausados, 0.9), hb.counts
                assert _dato(ls.ctx, base)
            assert sitio.inicios == 1 and hb.counts["vivo"] >= 3, (sitio.inicios, hb.counts)
            sitio.vencer()                                # sesión muerta: el latido la deja así (dos latidos)
            assert _hasta(lambda: hb.counts["muerto"] >= 2, 3.0), hb.counts
            assert sitio.inicios == 1
        finally:
            t0 = time.monotonic()
            assert host.stop_heartbeat(5) and time.monotonic() - t0 < 2
    assert not hb.running


def test_sin_latido_la_tarea_tras_la_inactividad_cae_al_inicio(tmp_path):
    sitio = Sitio(inactividad_s=0.6)
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        host.ensure_login(HttpContext())
        time.sleep(1.3)
        assert host.check() is False                        # cayó al inicio de sesión
        with host.lease(HttpContext()) as ls:
            assert _dato(ls.ctx, base)
    assert sitio.inicios == 2


def test_shared_y_talosbrowser_account(tmp_path):
    from talos.browser import TalosBrowser
    from talos.config import Config
    login = login_http("http://127.0.0.1:9")
    nav = TalosBrowser(Config(storage_dir=tmp_path))
    a1 = nav.account("cuenta", check_url="http://127.0.0.1:9/panel", login_when=LW, login=login)
    a2 = TalosBrowser(Config(storage_dir=tmp_path)).account("cuenta", check_url="http://127.0.0.1:9/panel",
                                                             login_when=LW, login=login)
    try:
        assert a1.host is a2.host and a1.browser is not a2.browser
        assert a1.slot_identity(1) == "cuenta#s1"
        with pytest.raises(ValueError):
            nav.account("cuenta", check_url="http://127.0.0.1:9/otra", login_when=LW, login=login)
    finally:
        a1.host.close()
    assert SessionHost.shared("cuenta", storage_dir=tmp_path, check_url="x", login_when=LW) is not a1.host
    SessionHost.shared("cuenta", storage_dir=tmp_path, check_url="x", login_when=LW).close()


# ---- Chromium real ----------------------------------------------------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_chromium_real_dos_hilos_un_inicio(tmp_path):
    from talos.browser import TalosBrowser
    from talos.config import Config, Headless

    sitio = Sitio(login_delay_s=0.5)
    with servir(sitio) as base:
        def login(page):
            page.goto(base + "/login")
            page.fill("#u", "demo")
            page.fill("#p", "demo")
            page.click("#entrar")
            page.wait_for_url("**/panel")

        def tarea(i):
            cfg = Config(storage_dir=tmp_path, headless=Headless("new"), min_delay_ms=0, max_delay_ms=0)
            with TalosBrowser(cfg) as nav:
                acc = nav.account("cuenta", check_url=base + "/panel", login_when=LW, login=login, max_concurrent=2)
                with acc.lease(timeout_s=60) as ls:
                    ls.page.goto(base + "/dato")
                    return ls.page.inner_text("#dato")
        try:
            SessionHost.shared("cuenta", storage_dir=tmp_path, check_url=base + "/panel", login_when=LW,
                               login=login, max_concurrent=2).adopt_session(VIEJA)
            out, errores = _hilos(2, tarea)
        finally:
            SessionHost.shared("cuenta", storage_dir=tmp_path, check_url=base + "/panel", login_when=LW,
                               login=login, max_concurrent=2).close()
    assert errores == [None, None] and out == ["DATO-42", "DATO-42"]
    assert sitio.inicios == 1


# ---- en toda la máquina (machine_wide, opt-in) ------------------------------------------------------------------
def _pico(intervalos):
    eventos = sorted([(a, 1) for a, _ in intervalos] + [(b, -1) for _, b in intervalos])
    vivos = pico = 0
    for _, d in eventos:
        vivos += d
        pico = max(pico, vivos)
    return pico


@pytest.mark.parametrize("machine_wide,pico_esperado", [(False, 4), (True, 2)])
def test_tope_de_prestamos_entre_procesos_solo_con_machine_wide(tmp_path, machine_wide, pico_esperado):
    """2 procesos, misma cuenta, max_concurrent=2, 3 tareas cada uno con un contexto propio. Sin el flag cada proceso
    deja pasar 2 (pico 4 en la máquina: lo de siempre); con él, 2 en toda la máquina y nadie falla (esperan)."""
    sitio = Sitio()
    with servir(sitio) as base:
        _host(tmp_path, base).ensure_login(HttpContext())
        mp = _mp()
        go, out = mp.Event(), mp.Queue()
        listos = [mp.Event() for _ in range(2)]
        hijos = [mp.Process(target=_account_child.lease_tasks,
                            args=(str(tmp_path), base, machine_wide, 2.0, listo, go, out)) for listo in listos]
        for h in hijos:
            h.start()
        try:
            assert all(listo.wait(60) for listo in listos)  # los dos importaron y esperan la señal
            go.set()
            res = [r for _ in hijos for r in out.get(timeout=60)]
        finally:
            for h in hijos:
                h.join(30)
    assert all(isinstance(r, tuple) for r in res) and len(res) == 6, res
    assert _pico(res) == pico_esperado
    assert sitio.inicios == 1


class _NavFalso:
    """Lo que SessionHost usa de TalosBrowser: ``profile_dir`` y ``context`` con el candado de perfil de verdad."""
    def __init__(self, storage):
        self.storage = storage
        self.abiertos = []

    def profile_dir(self, identity):
        return self.storage / identity

    def context(self, identity, identity_wait_s=0):
        import contextlib
        from talos.profilelock import ProfileLock

        @contextlib.contextmanager
        def _cm():
            lk = ProfileLock(self.profile_dir(identity), identity).acquire(identity_wait_s)
            self.abiertos.append(identity)
            try:
                yield HttpContext()
            finally:
                lk.release()
        return _cm()


def test_machine_wide_con_navegador_abre_el_perfil_de_su_puesto(tmp_path):
    from talos.profilelock import ProfileLock
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base, max_concurrent=2, machine_wide=True)
        nav = _NavFalso(tmp_path)
        ajeno = ProfileLock(nav.profile_dir("cuenta#s0"), "cuenta#s0").acquire()   # alguien fuera de la cuenta
        try:
            with host.lease(nav, timeout_s=5) as ls:
                assert nav.abiertos == ["cuenta#s1"] and _dato(ls.ctx, base)
                with pytest.raises(LeaseTimeoutError):      # s0: el puesto está libre pero su perfil no
                    with host.lease(nav, timeout_s=0.3):
                        pass
        finally:
            ajeno.release()
        nav.abiertos.clear()
        with host.lease(nav) as a, host.lease(nav) as b:    # dos préstamos del mismo hilo: dos puestos
            assert sorted(nav.abiertos) == ["cuenta#s0", "cuenta#s1"] and a.ctx is not b.ctx
            with pytest.raises(LeaseTimeoutError):
                with host.lease(HttpContext(), timeout_s=0.2):
                    pass
        with host.lease(HttpContext(), timeout_s=1):        # al devolver se soltaron los puestos
            pass
    assert sitio.inicios == 1


def test_latido_machine_wide_en_un_proceso_cede_y_cuenta_prestamos_de_otro_dueño(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        a = _host(tmp_path, base, machine_wide=True)
        b = _host(tmp_path, base, machine_wide=True)        # otro dueño de la misma cuenta (como otro proceso)
        a.ensure_login(HttpContext())
        hb_a, hb_b = a.start_heartbeat(60), b.start_heartbeat(60)   # intervalo largo: se late a mano con tick()
        try:
            assert hb_a.tick() == "vivo"                    # «a» toma el relevo…
            assert hb_b.tick() == "cedido"                  # …y «b» no late a la vez
            with b.lease(HttpContext()):                    # un préstamo de «b» pausa el latido de «a»
                assert hb_a.tick() == "pausado"
            assert hb_a.tick() == "vivo"
            assert a.stop_heartbeat(5)                      # «a» para: suelta el relevo
            assert hb_b.tick() == "vivo"
        finally:
            a.close()
            b.close()
    assert sitio.inicios == 1 and hb_b.counts["cedido"] == 1 and hb_a.counts["pausado"] == 1


def test_latido_machine_wide_entre_procesos(tmp_path):
    """Otro proceso late → aquí ``cedido`` (sin petición); muere → aquí se toma el relevo. Otro proceso con un
    préstamo → aquí ``pausado`` (sin petición). El latido nunca inicia sesión."""
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base, machine_wide=True)
        host.ensure_login(HttpContext())
        hb = host.start_heartbeat(60)
        mp = _mp()
        try:
            for que, etiqueta, fin in (("beat", "cedido", "kill"), ("lease", "pausado", "stop")):
                ready, stop = mp.Event(), mp.Event()
                hijo = mp.Process(target=_account_child.hold, args=(str(tmp_path), base, que, ready, stop))
                hijo.start()
                try:
                    assert ready.wait(60)
                    pedidas = sitio.hits[("GET", "/panel")]
                    assert hb.tick() == etiqueta and hb.tick() == etiqueta
                    if que == "lease":
                        assert sitio.hits[("GET", "/panel")] == pedidas     # sin petición mientras está pausado
                finally:
                    if fin == "kill":
                        hijo.kill()                         # muere con el relevo: lo suelta el SO
                    else:
                        stop.set()
                    hijo.join(30)
                assert hb.tick() == "vivo"
                host.stop_heartbeat(5)                      # suelta el relevo para la siguiente vuelta
                hb = host.start_heartbeat(60)
        finally:
            host.close()
    assert sitio.inicios == 1


# ---- inicio de sesión colgado ------------------------------------------------------------------------------------
def test_tope_de_plazo_recorta_los_plazos_de_playwright_y_se_desactiva():
    try:                                                    # Playwright >= 1.62 lo movió a su propio módulo
        from playwright._impl.timeout_settings import TimeoutSettings
    except ImportError:
        helper = pytest.importorskip("playwright._impl._helper")
        TimeoutSettings = helper.TimeoutSettings
    from types import SimpleNamespace
    from talos.account import _plazo_playwright
    orig = TimeoutSettings(None)
    obj = SimpleNamespace(_impl_obj=SimpleNamespace(_timeout_settings=orig))
    with _plazo_playwright([obj, SimpleNamespace()], time.monotonic() + 2.0) as n:
        ts = obj._impl_obj._timeout_settings
        assert n == 1 and ts is not orig
        assert 1000 < ts.timeout(None) <= 2000                  # por defecto (30 s) → lo que queda
        assert 1000 < ts.timeout(0) <= 2000                 # explícito «sin plazo» → lo que queda
        assert ts.timeout(500) == 500                       # uno más corto se respeta
        assert 1000 < ts.navigation_timeout(60000) <= 2000
        hija = TimeoutSettings(ts)                   # una pestaña que el inicio abrió (hereda el tope)
        assert hija.timeout(None) <= 2000
    assert obj._impl_obj._timeout_settings is orig          # restaurado
    assert hija.timeout(None) == orig.timeout(None) == 30000        # la pestaña que sigue viva no queda recortada
    with _plazo_playwright([obj], time.monotonic() - 1):
        assert obj._impl_obj._timeout_settings.timeout() == 1.0     # ya vencido: 1 ms, lanza al instante


def test_inicio_colgado_en_python_no_se_guarda_y_nadie_espera_de_mas(tmp_path, monkeypatch):
    """El login se cuelga 4 s en Python puro (no se puede cortar) con login_timeout_s=0,5: quien espera en este
    proceso recibe LoginTimeoutError hacia 0,5 + gracia; quien llega después, al instante; un proceso con plazo
    propio de 30 s, hacia 0,5 + 1 s (lee el plazo anotado). Lo que trae el login tardío NO se guarda."""
    from talos import account as A
    monkeypatch.setattr(A, "_GRACIA_S", 0.2)
    sitio = Sitio()
    with servir(sitio) as base:
        dentro = threading.Event()
        normal = login_http(base)

        def colgado(page):
            dentro.set()
            time.sleep(4.0)
            normal(page)                                    # inicia sesión de verdad, pero tarde
        host = _host(tmp_path, base, login=colgado, login_timeout_s=0.5)
        host.adopt_session(VIEJA)
        mp = _mp()
        listo, go, out = mp.Event(), mp.Event(), mp.Queue()
        hijo = mp.Process(target=_account_child.ensure_timed, args=(str(tmp_path), base, listo, go, out))
        hijo.start()
        res = {}

        def lider():
            t0 = time.monotonic()
            try:
                host.ensure_login(HttpContext(), timeout_s=30)
            except BaseException as exc:  # noqa: BLE001
                res["lider"] = (time.monotonic() - t0, type(exc).__name__)
        hl = threading.Thread(target=lider)
        try:
            assert listo.wait(60)                           # el hijo importó antes de empezar
            hl.start()
            assert dentro.wait(10)
            go.set()
            t0 = time.monotonic()
            with pytest.raises(LoginTimeoutError):
                host.ensure_login(HttpContext(), timeout_s=30)
            espera = time.monotonic() - t0
            time.sleep(max(0.0, 1.0 - espera))
            t1 = time.monotonic()
            with pytest.raises(LoginTimeoutError):          # llega con el líder ya vencido: no espera nada
                host.ensure_login(HttpContext(), timeout_s=30)
            tarde = time.monotonic() - t1
            seg_hijo, r_hijo = out.get(timeout=30)
            assert hl.is_alive()                            # todos respondieron con el líder aún colgado
        finally:
            hl.join(30)
            hijo.join(30)
        assert espera < 1.2 and tarde < 0.3, (espera, tarde)
        assert r_hijo == "LoginTimeoutError" and seg_hijo < 3.0, (seg_hijo, r_hijo)
        assert res["lider"][1] == "LoginTimeoutError" and res["lider"][0] >= 4.0
        snap = host.snapshot()
        assert snap.records[0]["value"] == "vieja" and snap.logins == 0 and snap.last_error == "LoginTimeoutError"
        assert sitio.inicios == 1                           # el portal sí vio el inicio tardío (no se puede evitar)
        host._login = normal                                # el candado quedó libre: el siguiente inicia bien
        ctx = HttpContext()
        host.ensure_login(ctx, timeout_s=10)
        assert _dato(ctx, base) and host.snapshot().logins == 1


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_chromium_real_inicio_colgado_en_playwright_se_abandona_al_vencer(tmp_path):
    from playwright.sync_api import sync_playwright
    from talos.profilelock import ProfileLock
    sitio = Sitio()
    with servir(sitio) as base:
        def colgado(page):
            page.goto(base + "/login")
            page.wait_for_selector("#nunca", timeout=0)     # 0 = sin plazo: antes se colgaba para siempre
        host = _host(tmp_path, base, login=colgado, login_timeout_s=1.5, http_check=False)
        res = {}

        def esperar():
            t0 = time.monotonic()
            try:
                host.ensure_login(HttpContext(), timeout_s=30)
            except BaseException as exc:  # noqa: BLE001
                res["espera"] = (time.monotonic() - t0, type(exc).__name__)
        with sync_playwright() as pw:
            nav = pw.chromium.launch(headless=True)
            try:
                ctx = nav.new_context()
                he = threading.Timer(0.5, esperar)
                he.start()
                t0 = time.monotonic()
                with pytest.raises(LoginTimeoutError):
                    host.ensure_login(ctx, timeout_s=30)
                lider = time.monotonic() - t0
                he.join(10)
                ctx.close()
            finally:
                nav.close()
        # El plazo (1,5 s) y no el cuelgue (los 30 s de timeout_s). Cerrar la pestaña va después del plazo y con la
        # máquina cargada se alarga: medido 4,2 s con la CPU al 90 %; con 3 s de tope la prueba fallaba por carga.
        assert lider < 6.0, lider
        assert res["espera"][1] == "LoginTimeoutError" and res["espera"][0] < 5.0
        ProfileLock(host.folder / "login", "prueba").acquire(0).release()   # el candado quedó libre
        snap = host.snapshot()
        assert snap.last_error == "LoginTimeoutError" and snap.logins == 0 and sitio.inicios == 0
