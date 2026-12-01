"""``Config(browser_model="driver")``: un driver de Playwright por proceso (``talos.puente``) para N hilos.

Dobles sin Chromium para el enrutado (``persistent`` idéntico, ``shared`` también por el puente) y Chromium real (headless)
contra un servidor local 127.0.0.1 con puerto libre para los riesgos de ``docs/DISENO.md``:
handlers (§2), predicado que bloquea (§3), driver muerto (§4), ``_plazo_playwright`` y el watchdog del runner.
Sin datos reales.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.server
import os
import threading
import time

import psutil
import pytest

import talos.browser as B
from talos import puente as P
from talos.browser import TalosBrowser
from talos.config import Config, Headless

PwError = P.PwError
PwTimeoutError = P.PwTimeoutError


# ---- enrutado (sin Chromium) -----------------------------------------------------------------------------------------
class _PW:
    def __init__(self, cuenta):
        self.cuenta = cuenta
        cuenta["iniciados"] += 1

    def start(self):
        return self

    def stop(self):
        self.cuenta["detenidos"] += 1


@pytest.fixture()
def pw_falso(monkeypatch):
    cuenta = {"iniciados": 0, "detenidos": 0, "puente": 0}
    monkeypatch.setattr(B, "sync_playwright", lambda: _PW(cuenta))

    def _puente_prohibido():
        cuenta["puente"] += 1
        return _PW(cuenta)
    monkeypatch.setattr(P, "start_playwright", _puente_prohibido)
    B.shutdown_shared_driver()
    yield cuenta
    B.shutdown_shared_driver()


def test_persistent_es_el_defecto_y_no_toca_el_puente(pw_falso):
    assert Config().browser_model == "persistent"
    for _ in range(2):
        b = TalosBrowser(Config()).start()
        assert isinstance(b._pw, _PW)
        b.stop()
    assert pw_falso == {"iniciados": 2, "detenidos": 2, "puente": 0}


def test_driver_toma_el_pw_del_puente_y_no_lanza_un_driver_propio(pw_falso):
    b = TalosBrowser(Config(browser_model="driver")).start()
    assert pw_falso == {"iniciados": 1, "detenidos": 0, "puente": 1}   # el _PW que devolvió el puente falso
    assert b._pw_compartido is False and b._job is None
    b.stop()
    assert pw_falso["detenidos"] == 1 and b._pw is None


def test_driver_con_job_object_avisa_que_no_aplica(pw_falso, monkeypatch):
    monkeypatch.setattr(B, "_AVISO_JOB_PUENTE", False)
    eventos = []
    monkeypatch.setattr(B, "log_kv", lambda _lg, _lv, ev, **kw: eventos.append(ev))
    for _ in range(2):
        TalosBrowser(Config(browser_model="driver", kill_on_close=True)).start().stop()
    assert eventos.count("job_object_not_applied") == 1                      # una sola vez
    assert pw_falso["puente"] == 2


def test_valores_desconocidos_lanzan_valueerror_claro_y_shared_usa_el_puente(pw_falso):
    with pytest.raises(ValueError, match="browser_model debe ser"):
        Config(browser_model="compartido")
    cfg = Config()
    cfg.browser_model = "compartido"                 # cambiado tras construir: start() lo rechaza ANTES del driver
    with pytest.raises(ValueError, match="browser_model debe ser"):
        TalosBrowser(cfg).start()
    assert pw_falso == {"iniciados": 0, "detenidos": 0, "puente": 0}
    TalosBrowser(Config(browser_model="shared")).start().stop()            # 'shared' va por el driver del proceso
    assert pw_falso == {"iniciados": 1, "detenidos": 1, "puente": 1}


# ---- Chromium real -----------------------------------------------------------------------------------------------------
_HTML = (b"<!doctype html><title>t</title><h1 id=h>hola</h1><a id=pop target=_blank href='/'>p</a>"
         b"<a id=dl href='/descarga'>d</a>")
_FIN = threading.Event()


class _H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/colgar"):
            _FIN.wait(30)                                # nunca responde a tiempo (el watchdog corta antes)
        body, ct = _HTML, "text/html"
        if self.path.startswith("/descarga"):
            body, ct = b"a,b\n1,2\n", "text/csv"
        try:
            self.send_response(200)
            self.send_header("Content-Type", ct)
            if self.path.startswith("/descarga"):
                self.send_header("Content-Disposition", 'attachment; filename="r.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass


@pytest.fixture(scope="module")
def base():
    _FIN.clear()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        _FIN.set()
        srv.shutdown()
        srv.server_close()


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


real = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@contextlib.contextmanager
def _puente(**kw):
    br = P.Puente(**kw)
    try:
        yield br
    finally:
        br.close()


# Con patchright (Runtime.enable apagado) NO llegan eventos "console", ni con su API sync sola (medido): las pruebas
# de handlers y predicados usan entonces "framenavigated" (un cambio de hash dispara uno en about:blank).
_PATCH = getattr(B, "_STEALTH_DRIVER", "") == "patchright"
_EVT = "framenavigated" if _PATCH else "console"


def _js_emite(tag: str) -> str:
    """JS que dispara UN evento de ``_EVT`` en la página, con la etiqueta ``tag``."""
    return f"location.hash = {tag!r}" if _PATCH else f"console.log({tag!r})"


def _dato(m) -> str:
    """La etiqueta del evento de ``_js_emite`` (texto del console o fragmento de la URL)."""
    return m.url.split("#")[-1] if _PATCH else m.text


_JS_TIC = ("location.hash = 'h' + (window._k = (window._k || 0) + 1)" if _PATCH else "console.log('t')")


def _pagina(br, udd):
    ctx = br.persistente(str(udd), headless=True)
    return ctx, (ctx.pages[0] if ctx.pages else ctx.new_page())


def _nombre_real(p) -> str:
    """Nombre del ejecutable. En Linux ``p.name()`` es el nombre del HILO (node lo deja como «MainThread»), así que
    se toma el de la ruta del ejecutable o de ``argv[0]``."""
    try:
        ruta = p.exe() or (p.cmdline() or [""])[0]
    except psutil.Error:
        ruta = ""
    return (os.path.basename(ruta.replace("\\", "/")) or p.name() or "").lower()


def _hijos(nombre: str) -> list:
    return [p for p in psutil.Process(os.getpid()).children(recursive=True)
            if nombre in _nombre_real(p)]


@real
def test_handler_nunca_corre_a_la_vez_que_el_codigo_de_su_hilo(tmp_path):
    # §2: la carrera «el handler hace append mientras el dueño recorre o vacía» es imposible con la API sync. Aquí el
    # evento se encola en el buzón del dueño y corre en SU hilo al entrar en su siguiente llamada.
    with _puente() as br:
        _, page = _pagina(br, tmp_path / "p")
        d: dict = {}
        hilos = set()
        en_python = [False]
        solapes = [0]

        def h(msg):
            hilos.add(threading.get_ident())
            if en_python[0]:
                solapes[0] += 1
            d[len(d)] = _dato(msg)

        page.on(_EVT, h)
        page.evaluate("window._t = setInterval(() => { " + _JS_TIC + " }, 2)")
        page.wait_for_timeout(200)
        errores, tamanos = 0, set()
        en_python[0] = True
        fin = time.monotonic() + 1.5
        while time.monotonic() < fin:                  # el dueño en código Python: ni una llamada a Playwright
            try:
                for _k in d:                           # mutar el dict a mitad lanzaría RuntimeError
                    pass
                d_copia = dict(d)
                d.clear()
                d.update(d_copia)
            except RuntimeError:
                errores += 1
            tamanos.add(len(d))
        en_python[0] = False
        antes = len(d)
        assert page.url and not page.is_closed() and page.locator("h1") is not None
        assert len(d) == antes                         # propiedades y métodos locales no corren handlers (como en sync)
        page.evaluate("1")                             # la siguiente llamada vacía el buzón ANTES de volver
        despues = len(d)
        page.evaluate("clearInterval(window._t)")
        assert errores == 0 and solapes[0] == 0
        assert hilos == {threading.get_ident()}
        assert len(tamanos) == 1                       # nada cambió mientras el hilo estaba en Python
        assert despues - antes >= 50, (antes, despues)  # lo que llegó en 1,5 s se entregó en la siguiente llamada
        assert br.stats["handlers_executor"] == 0


@real
def test_handler_de_un_hilo_que_termino_corre_en_el_executor_y_el_buzon_huerfano_se_barre(tmp_path):
    with _puente() as br:
        _, page = _pagina(br, tmp_path / "p")
        vistos = []
        th = threading.Thread(target=lambda: page.on(_EVT, lambda m: vistos.append(threading.get_ident())))
        th.start()
        th.join()
        page.evaluate(_js_emite("a"))
        fin = time.monotonic() + 5
        while not vistos and time.monotonic() < fin:
            page.wait_for_timeout(50)
        assert vistos and threading.get_ident() not in vistos   # no en el hilo que llama: en el executor
        assert br.stats["handlers_executor"] >= 1
        # Un buzón con un handler sin correr cuyo hilo ya terminó: el barrido (cada ~1 s) lo pasa al executor.
        caja = {}
        th2 = threading.Thread(target=lambda: caja.setdefault("st", br._hilo()))
        th2.start()
        th2.join()
        corrio = []

        async def poner():
            f = asyncio.get_running_loop().create_future()
            caja["st"].q.put((lambda: corrio.append(threading.get_ident()) or 7, [], f))
            return await f
        t0 = time.monotonic()
        assert br.call(poner) == 7
        assert time.monotonic() - t0 < 5 and corrio and corrio[0] != threading.get_ident()


@real
def test_handler_registrado_desde_el_executor_corre_y_su_route_no_cuelga_la_peticion(tmp_path, base):
    # Un handler que corre en el executor (su hilo dueño terminó) registra otro: el dueño del nuevo era el hilo del
    # executor, que sigue vivo pero no vuelve a mirar su buzón; el handler se encolaba ahí y no corría nunca (el route
    # dejaba la petición colgada y el goto vencía). Ahora va al executor, como el de un hilo que terminó.
    with _puente() as br:
        _, page = _pagina(br, tmp_path / "p")
        listo, vistos = threading.Event(), []

        def h1(_msg):                                  # corre en el executor
            if not listo.is_set():
                page.route("**/ruta*", lambda route: (vistos.append(threading.get_ident()),
                                                       route.fulfill(status=200, body="<p id=r>ruteado</p>",
                                                                     content_type="text/html")))
                listo.set()
        th = threading.Thread(target=lambda: page.on(_EVT, h1))
        th.start()
        th.join()
        page.evaluate(_js_emite("a"))
        assert listo.wait(10)
        page.goto(base + "/ruta", timeout=10_000)
        assert page.inner_text("#r") == "ruteado" and vistos and threading.get_ident() not in vistos


@real
def test_route_unroute_remove_listener_descargas_y_popups(tmp_path, base):
    with _puente() as br:
        ctx, page = _pagina(br, tmp_path / "p")
        vistas = []

        def ruta(route, request):
            vistas.append(request.url)
            route.continue_()
        page.route("**/*", ruta)
        page.goto(base + "/")
        page.unroute("**/*", ruta)                     # el MISMO wrapper: deja de interceptar
        page.goto(base + "/?2")
        assert len(vistas) == 1 and page.inner_text("#h") == "hola"

        class _Oyente:
            def __init__(self):
                self.n = 0

            def on_console(self, m):
                self.n += 1
        o = _Oyente()
        page.on(_EVT, o.on_console)
        page.evaluate(_js_emite("1"))
        page.remove_listener(_EVT, o.on_console)  # método ligado: se halla el mismo wrapper
        page.evaluate(_js_emite("2"))
        page.evaluate("1")
        assert o.n == 1
        with page.expect_download() as info:
            page.click("#dl")
        assert (tmp_path / "r.csv").exists() is False
        info.value.save_as(tmp_path / "r.csv")
        assert (tmp_path / "r.csv").read_text() == "a,b\n1,2\n"
        with ctx.expect_page() as pinfo:
            page.click("#pop")
        nueva = pinfo.value
        nueva.wait_for_load_state()
        assert nueva in ctx.pages and nueva.inner_text("#h") == "hola"


@real
def test_predicado_que_bloquea_congela_el_loop_solo_hasta_su_plazo(tmp_path):
    # §3: Playwright llama al predicado de forma síncrona en el loop: uno que bloquea congela a TODOS los hilos. Con
    # el plazo, el loop queda libre a los 0,5 s, el predicado cuenta como «no coincide» y ya no toca Playwright.
    def maximo_de_latencia(br, bloqueo_s: float) -> "tuple[float, list, bool]":
        _, pa = _pagina(br, tmp_path / f"a{bloqueo_s}")
        _, pb = _pagina(br, tmp_path / f"b{bloqueo_s}")
        assert pb.evaluate("1") == 1
        lat, alto = [], threading.Event()

        def otro():
            while not alto.is_set():
                t0 = time.perf_counter()
                pb.evaluate("1")
                lat.append(time.perf_counter() - t0)
        th = threading.Thread(target=otro)
        th.start()
        toco = []

        def pred(m):
            time.sleep(bloqueo_s)
            try:
                toco.append(_dato(m))
            except PwError as exc:
                toco.append(type(exc).__name__)
            return True
        coincidio = True
        try:
            with pa.expect_event(_EVT, predicate=pred, timeout=1500 + bloqueo_s * 1000):
                pa.evaluate(_js_emite("x"))
        except PwTimeoutError:
            coincidio = False
        time.sleep(0.3)
        alto.set()
        th.join()
        return max(lat), toco, coincidio

    with _puente(predicate_timeout_s=0.5) as br:
        _, pc = _pagina(br, tmp_path / "c")
        with pc.expect_event(_EVT, predicate=lambda m: _dato(m) == "y") as info:   # leer propiedades: en línea
            pc.evaluate(_js_emite("x") + "; " + _js_emite("y"))
        assert _dato(info.value) == "y"
        maximo, toco, coincidio = maximo_de_latencia(br, 2.5)
        time.sleep(2.5)                                # el hilo del predicado vencido termina su sleep
        assert br.stats["predicados_vencidos"] == 1 and coincidio is False
        assert maximo < 2.0, maximo                    # sin el plazo serían >= 2,5 s (abajo)
        assert toco == ["Error"]                       # tras vencer ya no pudo leer m.text
    with _puente(predicate_timeout_s=None) as br:      # contraste: sin plazo el loop queda congelado todo el bloqueo
        maximo, toco, coincidio = maximo_de_latencia(br, 2.5)
        assert maximo >= 2.4 and coincidio is True and toco == ["x"]


@real
def test_driver_muerto_corta_las_llamadas_en_vuelo_y_el_siguiente_arranque_relanza(tmp_path):
    # §4: matar el node a mitad. Una espera de protocolo y una espera que solo vigila el cliente (sin plazo) fallan
    # enseguida con DriverDiedError; asegurar_driver() lanza otro y se puede seguir.
    with _puente() as br:
        _, p1 = _pagina(br, tmp_path / "p1")
        _, p2 = _pagina(br, tmp_path / "p2")
        res = {}

        def esperar(clave, fn):
            try:
                fn()
                res[clave] = ("sin error", 0.0, "")
            except BaseException as exc:  # noqa: BLE001
                res[clave] = (type(exc), time.monotonic(), str(exc))
        hs = [threading.Thread(target=esperar, args=("protocolo", lambda: p1.wait_for_timeout(20000))),
              threading.Thread(target=esperar, args=("cliente", lambda: p2.wait_for_event("download", timeout=0)))]
        for h in hs:
            h.start()
        time.sleep(1.0)
        pid = br.driver_pid()
        assert pid is not None
        psutil.Process(pid).kill()
        t_kill = time.monotonic()
        for h in hs:
            h.join(15)
        assert not any(h.is_alive() for h in hs)
        for clave, (tipo, t, msg) in res.items():
            assert tipo is P.DriverDiedError, (clave, tipo, msg)
            assert t - t_kill < 5, (clave, t - t_kill)
            assert "driver" in msg
        with pytest.raises(PwError):                   # los objetos del driver muerto no reviven
            p1.evaluate("1")
        br.asegurar_driver()
        assert br.driver_pid() not in (None, pid) and br.stats["relanzamientos"] == 1
        _, p3 = _pagina(br, tmp_path / "p1")           # el MISMO perfil se puede reabrir
        p3.set_content("<p id=x>ok</p>")
        assert p3.inner_text("#x") == "ok"


@real
def test_talosbrowser_driver_un_node_para_varios_hilos_y_relanza_si_muere(tmp_path, base):
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "pf", evidence_dir=tmp_path / "ev",
                 browser_model="driver")
    P.shutdown_bridge()
    try:
        listos, seguir = threading.Barrier(4), threading.Event()
        textos, errores = {}, []

        def w(i):
            try:
                with TalosBrowser(cfg) as b:
                    with b.context(f"h{i}") as ctx:
                        p = ctx.new_page()
                        p.goto(base + "/")
                        textos[i] = p.inner_text("#h")
                        listos.wait(30)
                        seguir.wait(30)
            except BaseException as exc:  # noqa: BLE001
                errores.append(repr(exc))
        hs = [threading.Thread(target=w, args=(i,)) for i in range(4)]
        for h in hs:
            h.start()
        while len(textos) < 4 and not errores and any(h.is_alive() for h in hs):
            time.sleep(0.1)
        nodes = _hijos("node")
        seguir.set()
        for h in hs:
            h.join(60)
        assert not errores and textos == {i: "hola" for i in range(4)}
        assert len(nodes) == 1                         # un solo driver para los 4 hilos
        pid = P.get_bridge().driver_pid()
        psutil.Process(pid).kill()                     # el node muere con el puente suelto
        with TalosBrowser(cfg) as b:
            for ident in ("h0", "h1", "h2"):           # mismo navegador, contextos seguidos
                with b.context(ident) as ctx:
                    p = ctx.new_page()
                    p.goto(base + "/")
                    assert p.inner_text("#h") == "hola"
            assert len(b._pw._abiertos) <= 1           # no retiene los contextos ya cerrados
        assert P.get_bridge().driver_pid() != pid
    finally:
        P.shutdown_bridge()
    time.sleep(1.0)
    assert _hijos("node") == []


@real
def test_plazo_playwright_de_account_funciona_a_traves_del_proxy(tmp_path):
    from talos.account import _plazo_playwright, _TopePlazo
    with _puente() as br:
        ctx, page = _pagina(br, tmp_path / "p")
        orig = page._impl_obj._timeout_settings
        with _plazo_playwright((page, ctx), time.monotonic() + 1.5) as n:
            assert n == 2 and isinstance(page._impl_obj._timeout_settings, _TopePlazo)
            t0 = time.monotonic()
            with pytest.raises(PwTimeoutError):
                page.wait_for_selector("#nunca", timeout=0)   # 0 = sin plazo: lo recorta el del líder
            dt = time.monotonic() - t0
        assert 0.8 < dt < 8, dt
        assert page._impl_obj._timeout_settings is orig


@real
def test_watchdog_del_runner_mata_solo_el_chromium_del_item(tmp_path, base):
    from talos import Talos
    from talos.recipe import Recipe
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "pf", evidence_dir=tmp_path / "ev",
                 browser_model="driver", nav_timeout_ms=60_000, min_delay_ms=0, max_delay_ms=0)
    P.shutdown_bridge()
    try:
        with TalosBrowser(cfg) as sano:                # otro navegador del MISMO driver, vivo durante el ítem
            with sano.context("sana") as ctx:
                ps = ctx.new_page()
                ps.goto(base + "/")
                pid = P.get_bridge().driver_pid()
                r = Recipe("colgada", start_url=base + "/colgar")
                r.goto(url="{start_url}")
                r.add_step("extract")
                r.add_field("t", selector="#h")
                t0 = time.monotonic()
                res = Talos(config=cfg).run_recipe(r, "q", item_budget_s=3)
                dt = time.monotonic() - t0
                assert res.ok is False and res.meta.get("watchdog_kill") is True, (res.error, res.meta)
                assert dt < 30, dt
                assert ps.inner_text("#h") == "hola"   # el Chromium sano y el driver siguen vivos
                assert P.get_bridge().driver_pid() == pid
    finally:
        P.shutdown_bridge()


@real
def test_lanzamiento_abandonado_por_una_interrupcion_no_deja_chromium_con_el_perfil(tmp_path):
    # Ctrl+C (KeyboardInterrupt) mientras el hilo espera launch_persistent_context: el lanzamiento sigue en el loop y el
    # contexto llega sin dueño. Con el modelo persistent, TalosBrowser.stop() para el driver y ese Chromium muere; con
    # el puente el driver sigue, y ese Chromium quedaba vivo con el perfil hasta salir del proceso (el siguiente
    # lanzamiento del perfil sale con exitCode=21). La espera de 3 s solo ensancha la ventana.
    import _thread
    import signal
    udd = tmp_path / "p"
    # interrupt_main no hace nada si SIGINT está ignorada, y lo está cuando pytest corre como trabajo en segundo plano
    # de un shell no interactivo (`pytest ... &`): ahí fallaba siempre con «DID NOT RAISE» (medido en Linux)
    previo = signal.signal(signal.SIGINT, signal.default_int_handler)
    with contextlib.ExitStack() as pila:
        pila.callback(signal.signal, signal.SIGINT, previo)
        br = pila.enter_context(_puente())
        lanzado = threading.Event()
        orig = br._lanzar_persistente

        async def lento(u, kw):
            actx = await orig(u, kw)
            lanzado.set()
            await asyncio.sleep(3)
            return actx
        br._lanzar_persistente = lento
        threading.Thread(target=lambda: lanzado.wait(60) and _thread.interrupt_main(), daemon=True).start()
        with pytest.raises(KeyboardInterrupt):
            br.persistente(str(udd), headless=True)
        fin = time.monotonic() + 20
        while br._vivos and time.monotonic() < fin:
            time.sleep(0.2)
        assert not br._vivos                           # el contexto sin dueño se cerró (y su Chromium)
        del br._lanzar_persistente
        _, p = _pagina(br, udd)                        # el mismo perfil se reabre
        p.set_content("<p id=x>ok</p>")
        assert p.inner_text("#x") == "ok"


def _hijos_de(pid: int, nombre: str) -> list:
    try:
        return [p for p in psutil.Process(pid).children(recursive=True) if nombre in _nombre_real(p)]
    except psutil.NoSuchProcess:
        return []


def _hasta(cond, plazo: float = 20.0) -> bool:
    fin = time.monotonic() + plazo
    while not cond() and time.monotonic() < fin:
        time.sleep(0.2)
    return cond()


@real
@pytest.mark.parametrize("como", ["persistente", "launch"])
def test_plazo_vencido_a_mitad_del_lanzamiento_no_deja_chromium_vivo(tmp_path, como):
    # call_timeout_s vence con launch_persistent_context (o launch) en vuelo: la tarea se cancelaba en el loop, pero el
    # lanzamiento seguía en node y su Chromium quedaba vivo sin dueño hasta cerrar el puente (con el perfil tomado).
    # Ahora el lanzamiento termina blindado y lo que trae se cierra. El plazo es de 2 ms: con la máquina libre un
    # `launch` headless tarda ~45 ms (medido el 2026-10-21; con el plazo anterior de 50 ms terminaba antes y la prueba
    # fallaba 3 de 3 sin el TimeoutError), así que 2 ms no alcanzan para arrancar ningún Chromium.
    with _puente() as br:
        pid = br.driver_pid()
        assert pid is not None and _hijos_de(pid, "chrome") == []
        br.call_timeout_s = 0.002
        with pytest.raises(PwTimeoutError, match="puente: la llamada no terminó"):
            if como == "persistente":
                br.persistente(str(tmp_path / "p"), headless=True)
            else:
                P.PlaywrightPuente(br).chromium.launch(headless=True)
        br.call_timeout_s = None
        time.sleep(1.0)                                # el lanzamiento ya llegó o está por llegar
        assert _hasta(lambda: _hijos_de(pid, "chrome") == []), [p.pid for p in _hijos_de(pid, "chrome")]
        assert not br._vivos
        if como == "persistente":
            _, p = _pagina(br, tmp_path / "p")         # el mismo perfil se reabre (sin exitCode=21)
            p.set_content("<p id=x>ok</p>")
            assert p.inner_text("#x") == "ok"


@real
def test_plazo_vencido_al_relanzar_el_driver_no_deja_un_node_huerfano(tmp_path):
    # El node muere y asegurar_driver() relanza con call_timeout_s: el plazo vencía con async_playwright().start() en
    # vuelo y el node nuevo quedaba sin dueño, vivo aun después de close(). Ahora termina blindado y queda como el
    # driver actual; otro relanzamiento que llegue en ese momento lo reusa (candado en el loop).
    br = P.Puente()
    try:
        viejo = br.driver_pid()
        psutil.Process(viejo).kill()
        assert _hasta(lambda: not br.driver_vivo(), 10)
        br.call_timeout_s = 0.05
        with pytest.raises(PwTimeoutError):
            br.asegurar_driver()
        br.call_timeout_s = None
        assert _hasta(br.driver_vivo)                  # el relanzamiento terminó y es el driver actual
        nodes = _hijos("node")
        assert [p.pid for p in nodes] == [br.driver_pid()], ([p.pid for p in nodes], br.driver_pid())
        br.asegurar_driver()                           # lo reusa: no lanza otro
        assert [p.pid for p in _hijos("node")] == [br.driver_pid()]
        assert br.stats["relanzamientos"] == 1
    finally:
        br.close()
    assert _hasta(lambda: _hijos("node") == [], 10), [p.pid for p in _hijos("node")]


# ---- aviso de patchright con ventana (sin Chromium) ------------------------------------------------------------------
def test_aviso_patchright_con_ventana_una_sola_vez(monkeypatch):
    import logging
    visto: list = []

    class _H(logging.Handler):
        def emit(self, record):
            visto.append(record.getMessage())
    h, lg = _H(), logging.getLogger("talos.browser")
    lg.addHandler(h)
    try:
        monkeypatch.setattr(B, "_AVISO_PATCHRIGHT_VENTANA", True)
        monkeypatch.setattr(B, "_STEALTH_DRIVER", "playwright")
        B._avisar_patchright_con_ventana(Config(headless=Headless.INVISIBLE))      # playwright: nada
        monkeypatch.setattr(B, "_STEALTH_DRIVER", "patchright")
        B._avisar_patchright_con_ventana(Config(headless=Headless.NEW))            # sin ventana: nada
        assert not visto
        B._avisar_patchright_con_ventana(Config(headless=Headless.INVISIBLE))      # con ventana: avisa
        B._avisar_patchright_con_ventana(Config(headless=Headless.VISIBLE))        # ...una sola vez
    finally:
        lg.removeHandler(h)
    assert len(visto) == 1 and "patchright_ventana_iframes" in visto[0]
