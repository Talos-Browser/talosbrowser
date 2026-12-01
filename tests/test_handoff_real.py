"""Relevo humano con Chromium REAL: la persona (simulada por HTTP) ve el cuadro MJPEG, clica el botón del «desafío» y
la corrida sigue con la sesión guardada en el perfil. Portal local en 127.0.0.1, sin red ni cuentas reales.

Mide: relevo remoto de punta a punta (cookie en el perfil + una corrida nueva SIN relevo), «Listo» con el detector,
vencimiento, el runner con un captcha doble sin resolver, flag apagado idéntico, dos identidades a la vez sin cruce,
el login de una cuenta (2FA) con dos hilos esperando, y un Chromium ajeno por ``cdp_url``."""
import contextlib
import subprocess
import threading
import time
import urllib.request

import pytest

from _handoff_util import Persona, portal
from talos import RecipeRunner, Talos
from talos.browser import TalosBrowser
from talos.config import Config, Headless
from talos.recipe import Field, Recipe, Step


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


class _Humano:
    """``Config.on_handoff`` que lanza a una persona en un hilo. ``accion(persona)`` es lo que hace."""

    def __init__(self, accion=None):
        self.accion = accion or (lambda p: p.clic_en_boton())
        self.avisos, self.hilos, self.errores = [], [], []

    def __call__(self, notice):
        self.avisos.append(notice)

        def corre():
            try:
                p = Persona(notice.url)
                assert p.abrir() == 200
                self.accion(p)
            except BaseException as exc:  # noqa: BLE001
                self.errores.append(exc)
        h = threading.Thread(target=corre, daemon=True)
        h.start()
        self.hilos.append(h)

    def esperar(self):
        for h in self.hilos:
            h.join(30)
        assert not self.errores, self.errores


def _cfg(tmp_path, **kw):
    kw.setdefault("headless", Headless.NEW)
    kw.setdefault("human_handoff", "remote")
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", min_delay_ms=0, max_delay_ms=0,
                  learn_transport=False, nav_timeout_ms=8000, **kw)


def _perfil_tiene_la_cookie(cfg, base, identidad):
    """Abre el perfil de ``identidad`` de cero y dice si el portal ve la cookie al pedir el desafío."""
    with TalosBrowser(cfg) as b, b.context(identity=identidad) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(base + "/desafio")
        return page.locator("#aviso").count() == 0 and page.locator("#ok").count() == 1


@pytest.mark.parametrize("de_sesion", [False, True], ids=["cookie_con_vencimiento", "cookie_de_sesion"])
def test_relevo_remoto_de_punta_a_punta_y_la_sesion_queda_en_el_perfil(tmp_path, de_sesion):
    with portal(cookie_de_sesion=de_sesion) as (base, st):
        humano = _Humano()
        cfg = _cfg(tmp_path, on_handoff=humano, human_handoff_timeout_s=60, persist_session_cookies=de_sesion)
        t = Talos(config=cfg)
        with TalosBrowser(cfg) as b, b.context(identity="cuenta_a") as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(base + "/desafio")
            assert page.locator("#aviso").count() == 1                    # el desafío está ahí
            r = t.handoff(page, reason="verificación de prueba", until="absent:#aviso", identity="cuenta_a",
                          browser=b)
            assert r.ok and r.how == "human" and r.reason == "resuelto" and r.waited_s > 0
            assert page.locator("#ok").count() == 1
            assert "humano" in [c["name"] for c in ctx.cookies()]
        humano.esperar()
        assert len(humano.avisos) == 1 and humano.avisos[0].identity == "cuenta_a"
        # una corrida NUEVA con el mismo perfil entra sin relevo
        humano2 = _Humano()
        cfg2 = _cfg(tmp_path, on_handoff=humano2, persist_session_cookies=de_sesion)
        assert _perfil_tiene_la_cookie(cfg2, base, "cuenta_a")
        assert humano2.avisos == []
        # y OTRA identidad no la hereda
        assert not _perfil_tiene_la_cookie(cfg2, base, "cuenta_b")


def test_la_cookie_de_sesion_sin_persistir_no_sobrevive_al_cierre_y_con_ella_si(tmp_path):
    """Control: sin ``persist_session_cookies`` la cookie de sesión se pierde (por eso el relevo guarda la sesión)."""
    with portal(cookie_de_sesion=True) as (base, st):
        for persistir, espera in ((False, False), (True, True)):
            ident = f"c_{persistir}"
            humano = _Humano()
            cfg = _cfg(tmp_path, on_handoff=humano, human_handoff_timeout_s=60, persist_session_cookies=persistir)
            t = Talos(config=cfg)
            with TalosBrowser(cfg) as b, b.context(identity=ident) as ctx:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(base + "/desafio")
                assert t.handoff(page, until="absent:#aviso", identity=ident, browser=b).ok
            humano.esperar()
            assert _perfil_tiene_la_cookie(_cfg(tmp_path, persist_session_cookies=persistir), base, ident) is espera


def test_listo_sin_until_comprueba_con_el_detector(tmp_path):
    def accion(p):
        p.clic_en_boton()                      # quita el captcha
        time.sleep(0.5)
        p.post("/done", {})                    # «Listo»
    with portal() as (base, st):
        humano = _Humano(accion)
        cfg = _cfg(tmp_path, on_handoff=humano, human_handoff_timeout_s=60)
        t = Talos(config=cfg)
        with TalosBrowser(cfg) as b, b.context(identity="a") as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(base + "/desafio")
            r = t.handoff(page, reason="captcha")
            assert r.ok and r.how == "human"
        humano.esperar()


def test_vence_y_es_ok_false_con_el_servidor_cerrado(tmp_path):
    with portal() as (base, st):
        avisos = []
        cfg = _cfg(tmp_path, on_handoff=avisos.append, human_handoff_timeout_s=2.0)
        t = Talos(config=cfg)
        with TalosBrowser(cfg) as b, b.context(identity="a") as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(base + "/desafio")
            r = t.handoff(page, until="absent:#aviso")
            assert (r.ok, r.how) == (False, "timeout")
            assert page.locator("#aviso").count() == 1                      # nada se dio por resuelto
        with pytest.raises(OSError):
            urllib.request.urlopen(avisos[0].url, timeout=3)


def test_modo_window_con_chromium_real(tmp_path):
    with portal() as (base, st):
        cfg = _cfg(tmp_path, human_handoff="window", human_handoff_timeout_s=30)
        t = Talos(config=cfg)
        with TalosBrowser(cfg) as b, b.context(identity="a") as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(base + "/desafio")
            # En modo ventana resuelve una persona delante del navegador; el doble lo hace desde la propia página.
            page.evaluate("setTimeout(() => document.getElementById('resolver').click(), 800)")
            r = t.handoff(page, until=lambda pg: pg.locator("#aviso").count() == 0)
            assert r.ok and r.mode == "window" and r.how == "human"


# ---- el runner ---------------------------------------------------------------------------------------------------
class _SolverNada:
    name = "doble-nada"
    calls = 0

    def handles(self, kind):
        return kind == "texto"

    def solve(self, image, kind):
        self.calls += 1
        return None


def _receta(base):
    return Recipe(name="consulta", start_url=base + "/form", requires_captcha=True,
                  steps=[Step(action="goto", url=base + "/form"),
                         Step(action="fill", target="Documento", value="{query}"),
                         Step(action="click", target="Consultar")],
                  fields=[Field(name="estado", selector="#estado"), Field(name="doc", selector="#rdoc")])


def _talos_runner(tmp_path, **kw):
    t = Talos(config=_cfg(tmp_path, **kw), solvers=[_SolverNada(), _SolverNada()])      # captcha «doble» sin resolver
    t.capture_evidence = False
    return t


def test_runner_captcha_doble_sin_resolver_pide_relevo_y_sigue(tmp_path):
    with portal() as (base, st):
        humano = _Humano()
        t = _talos_runner(tmp_path, on_handoff=humano, human_handoff_timeout_s=60)
        r = RecipeRunner(t).run(_receta(base), query="DOC-123")
        humano.esperar()
        assert r.ok, r.error
        assert r.data["estado"] == "VIGENTE" and r.data["doc"] == "DOC-123"
        assert r.meta["captcha"]["solved"] is True and r.meta["captcha"]["reason"] == "relevo_humano"
        h = r.meta["handoffs"]
        assert len(h) == 1 and h[0]["ok"] is True and h[0]["how"] == "human" and h[0]["waited_s"] > 0
        assert "captcha sin resolver" in h[0]["asked"] and h[0]["reason"] == "resuelto" and h[0]["identity"]
        assert all(len(str(v)) < 200 for v in h[0].values())
        assert "?t=" not in str(r.meta) and "http" not in str(h)             # ni el token ni la URL
        assert len(humano.avisos) == 1
        assert st["consultas"] == [("DOC-123", True)]                          # la consulta salió ya con la sesión


def test_runner_sin_relevo_o_vencido_falla_como_siempre(tmp_path):
    with portal() as (base, st):
        # flag apagado: idéntico a hoy (captcha no resuelto, sin envío, sin meta['handoffs'])
        t = _talos_runner(tmp_path, human_handoff=None)
        r = RecipeRunner(t).run(_receta(base), query="DOC-1")
        assert not r.ok and "captcha no resuelto" in r.error and "handoffs" not in r.meta
        assert st["consultas"] == []
        # encendido pero nadie atiende: vence, ok False, queda anotado y sigue sin enviarse nada
        t = _talos_runner(tmp_path, human_handoff_timeout_s=2.0)
        r = RecipeRunner(t).run(_receta(base), query="DOC-2")
        assert not r.ok and "captcha no resuelto" in r.error
        assert r.meta["handoffs"][0]["ok"] is False and r.meta["handoffs"][0]["how"] == "timeout"
        assert r.meta["captcha"]["solved"] is False
        assert st["consultas"] == []


# ---- varias cuentas ------------------------------------------------------------------------------------------------
def test_dos_identidades_a_la_vez_sin_cruce(tmp_path):
    with portal() as (base, st):
        urls, resultados, errores = {}, {}, []
        listo = {n: threading.Event() for n in ("a", "b")}

        def aviso_de(n):
            def aviso(notice):
                urls[n] = notice
                listo[n].set()
            return aviso

        def cuenta(n):
            try:
                cfg = _cfg(tmp_path, on_handoff=aviso_de(n), human_handoff_timeout_s=60)
                t = Talos(config=cfg)
                with TalosBrowser(cfg) as b, b.context(identity=f"cuenta_{n}") as ctx:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    page.goto(base + "/desafio")
                    resultados[n] = t.handoff(page, until="absent:#aviso", identity=f"cuenta_{n}", browser=b)
                    resultados[n + "_cookies"] = [c["name"] for c in ctx.cookies()]
            except BaseException as exc:  # noqa: BLE001
                errores.append(exc)
        hilos = [threading.Thread(target=cuenta, args=(n,)) for n in ("a", "b")]
        for h in hilos:
            h.start()
        assert listo["a"].wait(60) and listo["b"].wait(60)
        pa, pb = Persona(urls["a"].url), Persona(urls["b"].url)
        assert pa.port != pb.port and pa.token != pb.token
        assert urls["a"].identity == "cuenta_a" and urls["b"].identity == "cuenta_b"
        assert pa.abrir() == 200 and pb.abrir() == 200
        assert "cuenta_a" in pa.html and "cuenta_b" not in pa.html            # cada página dice SU identidad
        assert "cuenta_b" in pb.html and "cuenta_a" not in pb.html
        # desde A no se ve ni se controla B
        cruzada = Persona(urls["b"].url)
        cruzada.clave = pa.clave
        assert cruzada.estado() == "http403" and cruzada.post("/input", {"t": "text", "text": "x"}) == 403
        assert Persona(urls["a"].url.replace(str(pa.port), str(pb.port))).abrir() == 403
        # A lo resuelve; B sigue esperando
        pa.clic_en_boton()
        hilos[0].join(30)
        assert resultados["a"].ok and "b" not in resultados
        assert hilos[1].is_alive() and pb.estado() == "esperando"
        pb.clic_en_boton()
        for h in hilos:
            h.join(30)
        assert not errores, errores
        assert resultados["a"].ok and resultados["b"].ok
        assert resultados["a"].identity == "cuenta_a" and resultados["b"].identity == "cuenta_b"
        # cada perfil guardó SU sesión y nada más
        assert _perfil_tiene_la_cookie(_cfg(tmp_path), base, "cuenta_a")
        assert _perfil_tiene_la_cookie(_cfg(tmp_path), base, "cuenta_b")


# ---- SessionHost: el login de una cuenta pide relevo (2FA) ----------------------------------------------------------
def test_login_con_relevo_los_otros_hilos_esperan_sin_abrir_un_segundo_login(tmp_path):
    with portal() as (base, st):
        humano = _Humano()
        cfg = _cfg(tmp_path, on_handoff=humano, human_handoff_timeout_s=60)
        t = Talos(config=cfg)
        inicios = []

        def login(page):
            inicios.append(1)
            page.goto(base + "/desafio")
            r = t.handoff(page, reason="2FA", until="#ok", identity="cuenta_2fa")
            assert r.ok, r.reason

        barrera = threading.Barrier(2)
        out, errores, hosts = [None, None], [None, None], []

        def tarea(i):
            try:
                barrera.wait(10)
                with TalosBrowser(cfg) as nav:
                    acc = nav.account("cuenta_2fa", check_url=base + "/panel2", login_when="url:/desafio",
                                      login=login, max_concurrent=2, login_timeout_s=120)
                    hosts.append(acc.host)
                    with acc.lease(timeout_s=120) as ls:
                        ls.page.goto(base + "/panel2")
                        out[i] = ls.page.inner_text("#sesion")
            except BaseException as exc:  # noqa: BLE001
                errores[i] = exc
        hs = [threading.Thread(target=tarea, args=(i,)) for i in range(2)]
        try:
            for h in hs:
                h.start()
            for h in hs:
                h.join(150)
        finally:
            for host in hosts:
                host.close()
        humano.esperar()
        assert errores == [None, None], errores
        assert out == ["dentro", "dentro"]
        assert len(inicios) == 1 and len(humano.avisos) == 1                    # un solo inicio, un solo relevo


# ---- Chromium ajeno por cdp_url ------------------------------------------------------------------------------------
def _chromium_exe():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        return pw.chromium.executable_path


@contextlib.contextmanager
def _chrome_ajeno(tmp_path):
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    puerto = s.getsockname()[1]
    s.close()
    proc = subprocess.Popen([_chromium_exe(), "--headless=new", f"--remote-debugging-port={puerto}",
                             "--remote-debugging-address=127.0.0.1", f"--user-data-dir={tmp_path / 'ajeno'}",
                             "--no-first-run", "--no-sandbox", "--disable-gpu", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        t0 = time.time()
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{puerto}/json/version", timeout=1).read()
                break
            except Exception:  # noqa: BLE001
                assert time.time() - t0 < 30 and proc.poll() is None, "el Chromium ajeno no arrancó"
                time.sleep(0.2)
        from test_browser_cdp import ASIENTO_S   # Chromium recién abierto aún se inicializa
        time.sleep(ASIENTO_S)
        yield f"http://127.0.0.1:{puerto}"
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except Exception:  # noqa: BLE001
            proc.kill()


def test_relevo_con_chromium_ajeno_por_cdp_url(tmp_path):
    with portal() as (base, st), _chrome_ajeno(tmp_path) as cdp:
        humano = _Humano()
        cfg = _cfg(tmp_path, cdp_url=cdp, on_handoff=humano, human_handoff_timeout_s=60)
        t = Talos(config=cfg)
        with TalosBrowser(cfg) as b, b.context(identity="a") as ctx:
            page = ctx.new_page()
            page.goto(base + "/desafio")
            assert page.locator("#aviso").count() == 1
            r = t.handoff(page, until="absent:#aviso", browser=b)
            assert r.ok and r.how == "human", r
            assert page.locator("#ok").count() == 1
        humano.esperar()


# ---- CLI -----------------------------------------------------------------------------------------------------------
def test_cli_run_con_handoff_imprime_la_url_una_vez_en_stderr(tmp_path, monkeypatch, capfd):
    import json as _json
    from talos import cli

    class _T(Talos):                                       # el motor de captcha de la prueba nunca lo resuelve
        def __init__(self, **kw):
            super().__init__(solvers=[_SolverNada()], **kw)
            self.capture_evidence = False
    monkeypatch.setattr("talos.talos.Talos", _T)
    humano = _Humano()
    original = cli._avisar_relevo

    def aviso(notice):
        original(notice)
        humano(notice)
    monkeypatch.setattr(cli, "_avisar_relevo", aviso)
    with portal() as (base, st):
        rec = tmp_path / "receta.json"
        _receta(base).save(rec)
        cli.main(["run", str(rec), "--query", "DOC-9", "--handoff", "remote", "--handoff-timeout", "60",
                  "--storage-dir", str(tmp_path / "perfiles")])
    humano.esperar()
    out, err = capfd.readouterr()
    assert err.count("RELEVO HUMANO") == 1 and err.count("http://127.0.0.1:") == 1 and "?t=" in err
    res = _json.loads(out)
    assert res["ok"] is True and res["data"]["doc"] == "DOC-9"
    assert res["handoffs"][0]["how"] == "human" and "?t=" not in out


# ---- fachada asíncrona ---------------------------------------------------------------------------------------------
def test_aio_el_relevo_no_congela_el_event_loop(tmp_path):
    """``AsyncTalos.run_recipe`` corre la receta en un hilo dedicado: el relevo espera ahí y el loop sigue libre."""
    import asyncio
    from talos.aio import AsyncTalos
    with portal() as (base, st):
        humano = _Humano()

        async def principal():
            ticks = 0
            async with AsyncTalos(lambda: _talos_runner(tmp_path, on_handoff=humano, human_handoff_timeout_s=60),
                                  max_workers=1) as at:
                tarea = asyncio.ensure_future(at.run_recipe(_receta(base), "DOC-7"))
                while not tarea.done():
                    ticks += 1
                    await asyncio.sleep(0.05)
                return await tarea, ticks
        r, ticks = asyncio.run(principal())
        humano.esperar()
        assert r.ok, r.error
        assert r.data["doc"] == "DOC-7" and r.meta["handoffs"][0]["how"] == "human"
        assert ticks > 20                                  # el loop siguió girando mientras la persona resolvía


# ---- revisión de seguridad y concurrencia (t29s) ------------------------------------------------------------------
def test_la_persona_en_un_chromium_real_recarga_pega_su_texto_y_clica(tmp_path):
    """La página del relevo en un Chromium REAL de la persona. Mide primero el riesgo: por CDP, Ctrl+V pega el
    portapapeles del equipo REMOTO. Luego: recargar sigue dentro (y la URL ya no lleva el token); Ctrl+V pega el texto
    del portapapeles de la PERSONA (no el remoto); el texto y el clic llegan en orden y el relevo termina ``ok``."""
    from playwright.sync_api import sync_playwright
    from _handoff_util import BOTON
    l, t_, w, h = BOTON
    remota = ("<body style='margin:0'><input id=s value='SECRETO_REMOTO'><input id=prueba><input id=i>"
              f"<button id=b style='position:absolute;left:{l}px;top:{t_}px;width:{w}px;height:{h}px' "
              "onclick=\"document.body.insertAdjacentHTML('beforeend','<p id=ok>'+document.getElementById('i').value"
              "+'</p>')\">Listo</button></body>")
    vio = {}

    def persona(notice):
        def corre():
            try:
                with sync_playwright() as pw2:
                    b2 = pw2.chromium.launch(headless=True)
                    try:
                        p2 = b2.new_context(permissions=["clipboard-read", "clipboard-write"]).new_page()
                        p2.goto(notice.url)
                        esperando = "document.getElementById('st').textContent.startsWith('esperando')"
                        p2.wait_for_function(esperando, timeout=20000)
                        vio["url_sin_token"] = "?t=" not in p2.url
                        p2.reload()
                        p2.wait_for_function(esperando, timeout=20000)
                        vio["tras_recargar"] = p2.inner_text("#ident")
                        p2.wait_for_function("document.getElementById('v').naturalWidth > 0", timeout=20000)
                        p2.evaluate("navigator.clipboard.writeText('123456')")
                        p2.focus("#v")
                        p2.keyboard.press("Control+V")
                        caja = p2.locator("#v").bounding_box()
                        nw, nh = p2.evaluate("[document.getElementById('v').naturalWidth,"
                                             "document.getElementById('v').naturalHeight]")
                        p2.mouse.click(caja["x"] + (l + w / 2) / nw * caja["width"],
                                       caja["y"] + (t_ + h / 2) / nh * caja["height"])
                        time.sleep(1.0)
                    finally:
                        b2.close()
            except BaseException as exc:  # noqa: BLE001
                vio["error"] = exc
        hilo = threading.Thread(target=corre, daemon=True)
        hilo.start()
        vio["hilo"] = hilo

    cfg = _cfg(tmp_path, on_handoff=persona, human_handoff_timeout_s=60)
    t = Talos(config=cfg)
    with TalosBrowser(cfg) as b, b.context(identity="cuenta_p") as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_content(remota)
        cdp = ctx.new_cdp_session(page)
        page.focus("#s")
        page.evaluate("document.getElementById('s').select()")
        teclas = [("c", "KeyC", 67), ("v", "KeyV", 86)]
        for tipo in ("keyDown", "keyUp"):                              # Ctrl+C en el remoto: su portapapeles
            cdp.send("Input.dispatchKeyEvent", {"type": tipo, "key": "c", "code": "KeyC", "modifiers": 2,
                                                "windowsVirtualKeyCode": teclas[0][2]})
        page.focus("#prueba")
        for tipo in ("keyDown", "keyUp"):                              # Ctrl+V por CDP pega el portapapeles REMOTO
            cdp.send("Input.dispatchKeyEvent", {"type": tipo, "key": "v", "code": "KeyV", "modifiers": 2,
                                                "windowsVirtualKeyCode": teclas[1][2]})
        cdp.detach()
        assert page.input_value("#prueba") == "SECRETO_REMOTO"         # el riesgo existe en este Chromium
        page.focus("#i")
        r = t.handoff(page, until=lambda pg: pg.locator("#ok").count() == 1, identity="cuenta_p", browser=b)
        vio["hilo"].join(30)
        assert "error" not in vio, vio.get("error")
        assert r.ok and r.how == "human", r
        assert vio["url_sin_token"] and vio["tras_recargar"] == "cuenta_p"
        assert page.inner_text("#ok") == "123456"                      # el texto de la persona, y nada del remoto


@pytest.mark.parametrize("modelo", ["persistent", "driver", "shared"])
def test_relevo_remoto_con_cada_browser_model_y_cdp_solo_en_el_hilo_de_la_corrida(tmp_path, monkeypatch, modelo):
    """Con el driver del proceso (``talos.puente``) los objetos de Playwright viven en otro hilo: el relevo sigue
    funcionando, y los cuadros del screencast y las entradas se tratan en el hilo que llamó a ``handoff`` (el servidor
    HTTP solo encola)."""
    import talos.handoff as H
    hilos = {"frame": set(), "despacho": set()}
    poner, despachar = H._Estado.poner_frame, H._despachar

    def espia_frame(self, *a):
        hilos["frame"].add(threading.get_ident())
        return poner(self, *a)

    def espia_despacho(*a):
        hilos["despacho"].add(threading.get_ident())
        return despachar(*a)
    monkeypatch.setattr(H._Estado, "poner_frame", espia_frame)
    monkeypatch.setattr(H, "_despachar", espia_despacho)
    with portal() as (base, st):
        humano = _Humano()
        cfg = _cfg(tmp_path, on_handoff=humano, human_handoff_timeout_s=60, browser_model=modelo)
        t = Talos(config=cfg)
        with TalosBrowser(cfg) as b, b.context(identity=f"cuenta_{modelo}") as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(base + "/desafio")
            r = t.handoff(page, until="absent:#aviso", identity=f"cuenta_{modelo}", browser=b)
            assert r.ok and r.how == "human", r
        humano.esperar()
    yo = threading.get_ident()
    assert hilos["frame"] == {yo} and hilos["despacho"] == {yo}, hilos


def test_runner_relevo_resuelto_pero_el_paso_siguiente_no_se_comprueba_no_es_exito(tmp_path):
    """RN-02: el relevo deja el captcha resuelto, pero si la comprobación de un paso posterior falla la corrida falla."""
    with portal() as (base, st):
        humano = _Humano()
        t = _talos_runner(tmp_path, on_handoff=humano, human_handoff_timeout_s=60)
        rec = _receta(base)
        rec.steps[2] = Step(action="click", target="Consultar", expect={"kind": "visible", "sel": "#nunca"})
        r = RecipeRunner(t).run(rec, query="DOC-5")
        humano.esperar()
        assert r.meta["handoffs"][0]["ok"] is True and r.meta["captcha"]["reason"] == "relevo_humano"
        assert not r.ok and r.error
