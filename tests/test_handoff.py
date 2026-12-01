"""Relevo humano (``talos.handoff``) SIN navegador: seguridad del servidor, entradas, coordenadas y vencimientos.

La pestaña es un doble (``_Pagina``/``_CDP``); lo que se mide es el servidor HTTP real en 127.0.0.1 con puerto libre y
el hilo de espera. Las pruebas con Chromium real están en ``test_handoff_real.py``."""
import base64
import http.client
import json
import logging
import re
import threading
import time

import pytest

from _handoff_util import Persona
from talos import Talos
from talos.config import Config
from talos.handoff import HandoffNotice, HandoffResult, run_handoff, validar_entrada

_JPG = base64.b64encode(b"\xff\xd8fake\xff\xd9").decode()


class _CDP:
    def __init__(self):
        self.llamadas = []
        self.handlers = {}
        self.detached = False

    def on(self, ev, cb):
        self.handlers[ev] = cb

    def send(self, metodo, params=None):
        self.llamadas.append((metodo, params or {}))
        if metodo == "Page.captureScreenshot":
            return {"data": _JPG}
        return {}

    def detach(self):
        self.detached = True

    def frame(self, sid="s1", w=800, h=600):
        self.handlers["Page.screencastFrame"]({"data": _JPG, "sessionId": sid,
                                               "metadata": {"deviceWidth": w, "deviceHeight": h, "offsetTop": 0}})

    def de(self, metodo):
        return [p for m, p in self.llamadas if m == metodo]


class _Ctx:
    def __init__(self, cdp):
        self.cdp = cdp

    def new_cdp_session(self, page):
        return self.cdp


class _Loc:
    def __init__(self, n):
        self.n = n
        self.first = self

    def count(self):
        return self.n

    def is_visible(self):
        return True


class _Pagina:
    def __init__(self):
        self.cdp = _CDP()
        self.context = _Ctx(self.cdp)
        self.url = "http://127.0.0.1:1/x"
        self.tipo = "texto"             # lo que ve el detector de captcha
        self.hay = 1                    # cuántos nodos casan con los selectores
        self.frente = 0

    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000)

    def bring_to_front(self):
        self.frente += 1

    def evaluate(self, js, *a):
        if "innerWidth" in js:
            return [800, 600]
        return {"tipo": self.tipo}

    def locator(self, sel):
        return _Loc(self.hay)


class _Corrida:
    """Corre ``run_handoff`` en un hilo y espera a tener la URL del aviso."""

    def __init__(self, page, **kw):
        self.page, self.res, self.urls = page, None, []
        self.listo = threading.Event()
        self.exc = None
        kw.setdefault("mode", "remote")
        kw.setdefault("timeout_s", 20)
        self.kw = kw

        def aviso(n):
            self.urls.append(n.url)
            self.listo.set()

        def corre():
            try:
                self.res = run_handoff(page, on_handoff=aviso, **self.kw)
            except BaseException as exc:  # noqa: BLE001
                self.exc = exc
                self.listo.set()
        self.hilo = threading.Thread(target=corre, daemon=True)
        self.hilo.start()
        assert self.listo.wait(10), "el aviso no llegó"
        assert self.exc is None, self.exc
        self.persona = Persona(self.urls[0]) if self.urls[0] else None

    def terminar(self, plazo=15):
        self.hilo.join(plazo)
        assert not self.hilo.is_alive(), "el relevo no terminó"
        assert self.exc is None, self.exc
        return self.res


def _get(persona, path, **headers):
    return persona.get(path, headers=headers)[0]


# ---- entradas -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("d", [
    {"t": "mouse", "type": "down", "fx": 0.5, "fy": 0.5},
    {"t": "mouse", "type": "move", "fx": 0, "fy": 1, "buttons": 1},
    {"t": "wheel", "fx": 0.1, "fy": 0.2, "dx": 0, "dy": 120},
    {"t": "key", "type": "down", "key": "a", "code": "KeyA", "mods": 0},
    {"t": "text", "text": "123456"},
])
def test_entradas_validas(d):
    assert validar_entrada(d) is not None


@pytest.mark.parametrize("d", [
    None, [], "x", {}, {"t": "nav", "url": "http://x"}, {"t": "eval", "js": "1"},
    {"t": "mouse", "type": "down", "fx": 2, "fy": 0.5}, {"t": "mouse", "type": "down", "fx": True, "fy": 0.5},
    {"t": "mouse", "type": "down", "fx": float("nan"), "fy": 0.5}, {"t": "mouse", "type": "drag", "fx": 0, "fy": 0},
    {"t": "wheel", "fx": 0.1, "fy": 0.2, "dx": "a", "dy": 1}, {"t": "key", "type": "down", "key": "x" * 40},
    {"t": "key", "type": "down", "key": "a", "mods": 99}, {"t": "text", "text": ""}, {"t": "text", "text": "x" * 5000},
])
def test_entradas_no_permitidas(d):
    assert validar_entrada(d) is None


def test_la_rueda_se_acota():
    assert validar_entrada({"t": "wheel", "fx": 0, "fy": 0, "dx": 0, "dy": 10 ** 9})["dy"] == 3000.0


# ---- servidor: token, Host, Origin, clave ------------------------------------------------------------------------
def test_token_malo_host_ajeno_y_origen_ajeno_dan_403_y_el_segundo_uso_se_rechaza():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False, timeout_s=30)
    p = c.persona
    try:
        # token malo / sin token
        assert _get(p, "/?t=" + "x" * 32) == 403
        assert _get(p, "/?t=") == 403
        st, _, cuerpo = p.get("/")                       # sin token: la página para recargar, sin ningún secreto
        assert st == 200 and b"const K=null" in cuerpo and p.token.encode() not in cuerpo
        # Host que no es loopback, o con otro puerto (DNS rebinding)
        assert _get(p, p.path, Host="evil.example") == 403
        assert _get(p, p.path, Host=f"evil.example:{p.port}") == 403
        assert _get(p, p.path, Host="127.0.0.1:1") == 403
        assert _get(p, p.path, Host="10.0.0.5:%d" % p.port) == 403
        # Origin ajeno en un GET con Origin
        assert _get(p, p.path, Origin="http://evil.example") == 403
        # nada de lo anterior gastó el token: el primer uso bueno abre
        assert p.abrir() == 200
        # un segundo uso del mismo token se rechaza, venga de quien venga
        assert _get(p, p.path) == 403
        assert Persona(c.urls[0]).abrir() == 403
        # y la clave de la primera página sigue valiendo
        assert p.estado() == "esperando"
    finally:
        pg_flag = c  # noqa: F841
        c.persona.post("/cancel", {})
        c.terminar()


def test_origin_obligatorio_en_post_y_clave_y_tipo_de_contenido():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        ent = {"t": "text", "text": "abc"}
        assert p.post("/input", ent) == 204
        assert p.post("/input", ent, origin=None) == 403                          # sin Origin
        assert p.post("/input", ent, origin="http://evil.example") == 403           # CSRF
        assert p.post("/input", ent, origin=f"http://127.0.0.1:{p.port + 1}") == 403
        assert p.post("/input", ent, origin=f"https://127.0.0.1:{p.port}") == 403
        assert p.post("/input", ent, host="evil.example") == 403
        assert p.post("/input", ent, clave="mala") == 403
        assert p.post("/input", ent, clave="") == 403
        assert p.post("/input", ent, ctype="text/plain") == 415
        assert p.post("/input", {"t": "nav", "url": "http://x"}) == 400            # tipo de entrada no permitido
        assert p.post("/otra", ent) == 404
        c1 = http.client.HTTPConnection(p.host, p.port, timeout=10)
        c1.request("POST", f"/input?k={p.clave}", body=b"x" * 60000,
                   headers={"Content-Type": "application/json", "Origin": f"http://{p.host}:{p.port}"})
        assert c1.getresponse().status == 413
        c1.close()
        # Sec-Fetch-Site de otro sitio
        c2 = http.client.HTTPConnection(p.host, p.port, timeout=10)
        c2.request("POST", f"/input?k={p.clave}", body=json.dumps(ent),
                   headers={"Content-Type": "application/json", "Origin": f"http://{p.host}:{p.port}",
                            "Sec-Fetch-Site": "cross-site"})
        assert c2.getresponse().status == 403
        c2.close()
        # la clave mala tampoco abre el flujo ni el estado
        assert _get(p, "/stream?k=mala") == 403
        assert _get(p, "/status?k=mala") == 403
    finally:
        p.post("/cancel", {})
        c.terminar()


def test_la_pagina_lleva_csp_estricta_sin_cookies_ni_recursos_externos_y_escapa_el_motivo():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False, reason="<script>alert(1)</script>", identity="cuenta<b>x")
    p = c.persona
    try:
        assert p.abrir() == 200
        h = {k.lower(): v for k, v in p.cabeceras.items()}
        csp = h["content-security-policy"]
        assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
        assert "script-src 'nonce-" in csp and "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert h["cache-control"] == "no-store" and h["referrer-policy"] == "no-referrer"
        assert h["x-frame-options"] == "DENY" and h["x-content-type-options"] == "nosniff"
        assert "set-cookie" not in h
        assert "<script>alert(1)" not in p.html and "&lt;script&gt;alert(1)" in p.html
        assert "cuenta&lt;b&gt;x" in p.html                                       # dice qué identidad es
        assert not re.search(r'(?:src|href)=["\']https?://', p.html)             # nada externo
        assert "localStorage" not in p.html and "document.cookie" not in p.html
    finally:
        p.post("/cancel", {})
        c.terminar()


def test_el_servidor_se_cierra_al_terminar():
    pg = _Pagina()
    ok = {"v": False}
    c = _Corrida(pg, until=lambda p: ok["v"])
    p = c.persona
    assert p.abrir() == 200
    ok["v"] = True
    r = c.terminar()
    assert r.ok and r.how == "human" and r.reason == "resuelto"
    with pytest.raises(OSError):
        http.client.HTTPConnection(p.host, p.port, timeout=2).request("GET", "/")
    assert pg.cdp.detached and pg.cdp.de("Page.stopScreencast")


# ---- CDP: cuadros, coordenadas, teclas ---------------------------------------------------------------------------
def test_cuadro_mjpeg_y_coordenadas_segun_los_metadatos_del_cuadro():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        pg.cdp.frame(w=800, h=600)                       # el navegador entrega un cuadro con su tamaño CSS
        assert p.cuadro() == b"\xff\xd8fake\xff\xd9"
        p.post("/input", {"t": "mouse", "type": "down", "fx": 0.25, "fy": 0.5, "button": "left", "clicks": 1})
        p.post("/input", {"t": "mouse", "type": "up", "fx": 0.25, "fy": 0.5, "button": "left", "clicks": 1})
        p.post("/input", {"t": "wheel", "fx": 1, "fy": 1, "dx": 0, "dy": 100})
        p.post("/input", {"t": "key", "type": "down", "key": "a", "code": "KeyA", "mods": 0})
        p.post("/input", {"t": "key", "type": "down", "key": "Enter", "code": "Enter", "mods": 0})
        p.post("/input", {"t": "key", "type": "down", "key": "a", "code": "KeyA", "mods": 2})
        p.post("/input", {"t": "text", "text": "123456"})
        t0 = time.time()
        while len(pg.cdp.de("Input.insertText")) < 1 and time.time() - t0 < 10:
            time.sleep(0.05)
        raton = pg.cdp.de("Input.dispatchMouseEvent")
        assert (raton[0]["type"], raton[0]["x"], raton[0]["y"]) == ("mousePressed", 200.0, 300.0)
        assert raton[0]["button"] == "left" and raton[0]["clickCount"] == 1
        assert raton[1]["type"] == "mouseReleased"
        assert (raton[2]["type"], raton[2]["x"], raton[2]["y"], raton[2]["deltaY"]) == ("mouseWheel", 800.0, 600.0, 100.0)
        teclas = pg.cdp.de("Input.dispatchKeyEvent")
        assert (teclas[0]["key"], teclas[0]["text"], teclas[0]["windowsVirtualKeyCode"]) == ("a", "a", 65)
        assert (teclas[1]["key"], teclas[1]["text"], teclas[1]["windowsVirtualKeyCode"]) == ("Enter", "\r", 13)
        assert "text" not in teclas[2] and teclas[2]["modifiers"] == 2           # Ctrl+A no escribe una «a»
        assert pg.cdp.de("Input.insertText") == [{"text": "123456"}]
        assert {"sessionId": "s1"} in pg.cdp.de("Page.screencastFrameAck")        # cada cuadro se confirma
    finally:
        p.post("/cancel", {})
        c.terminar()


def test_sin_cuadros_del_screencast_hay_cuadro_por_captura():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        assert p.cuadro() == b"\xff\xd8fake\xff\xd9"
        assert pg.cdp.de("Page.captureScreenshot")
    finally:
        p.post("/cancel", {})
        c.terminar()


def _jpeg_de(ancho, alto):
    """Un JPEG mínimo: APP0 y SOF0 (lo que lee el relevo para saber el tamaño)."""
    sof = b"\x08" + alto.to_bytes(2, "big") + ancho.to_bytes(2, "big") + b"\x03\x01\x22\x00\x02\x11\x01\x03\x11\x01"
    return b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc0" + (len(sof) + 2).to_bytes(2, "big") + sof + b"\xff\xd9"


def test_un_cuadro_que_no_cuadra_con_su_metadata_no_se_muestra_pero_se_confirma():
    """Chromium a veces entrega primero un cuadro en blanco de 1920×636 con metadata de 1920×1080 (visto en Linux): la
    persona que clicaba sobre él mandaba el clic 85 px más abajo. Se confirma igual (el screencast sigue) y el cuadro
    que se muestra no cambia; a escala 2 (pantalla HiDPI) y sin tamaño legible no se descarta nada."""
    from talos.handoff import _arrancar_screencast, _dims_jpeg, _Estado
    cdp, e = _CDP(), _Estado("a", "r", 10)
    _arrancar_screencast(cdp, e)
    meta = {"deviceWidth": 1920, "deviceHeight": 1080, "offsetTop": 0, "pageScaleFactor": 1}

    def cuadro(sid, jpeg):
        cdp.handlers["Page.screencastFrame"]({"data": base64.b64encode(jpeg).decode(), "sessionId": sid,
                                              "metadata": meta})
    malo, bueno, doble = _jpeg_de(1920, 636), _jpeg_de(1920, 1080), _jpeg_de(3840, 2160)
    assert _dims_jpeg(malo) == (1920, 636) and _dims_jpeg(b"\xff\xd8fake\xff\xd9") is None
    cuadro(1, malo)
    assert (e.seq, e.frame, e.acks) == (0, None, [1])
    cuadro(2, bueno)
    cuadro(3, doble)
    assert (e.seq, e.frame, e.acks) == (2, doble, [1, 2, 3])
    cuadro(4, b"\xff\xd8fake\xff\xd9")
    assert e.seq == 3


# ---- resultados: RN-02 ---------------------------------------------------------------------------------------------
def test_vencer_el_tiempo_es_ok_false_nunca_exito():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False, timeout_s=1.0)
    r = c.terminar()
    assert (r.ok, r.how, r.reason) == (False, "timeout", "vencio_el_tiempo")
    assert 0.9 <= r.waited_s < 8


def test_el_relevo_se_recorta_al_plazo_del_inicio_de_sesion():
    """Dentro de ``SessionHost.login`` la pestaña lleva el tope de plazo del líder: el relevo no lo sobrepasa."""
    class _Impl:
        class _timeout_settings:            # noqa: N801 — el doble de account._TopePlazo
            activo = True
            _deadline = time.monotonic() + 3.0
    pg = _Pagina()
    pg._impl_obj = _Impl()
    t0 = time.monotonic()
    r = run_handoff(pg, mode="window", until=lambda p: False, timeout_s=600)
    assert (r.ok, r.how) == (False, "timeout") and time.monotonic() - t0 < 6


def test_cancelar_es_ok_false():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False)
    assert c.persona.abrir() == 200
    c.persona.post("/cancel", {})
    r = c.terminar()
    assert (r.ok, r.how) == (False, "cancelled")


def test_sin_until_listo_solo_vale_si_el_detector_ya_no_ve_el_desafio():
    pg = _Pagina()
    pg.tipo = "texto"
    c = _Corrida(pg, timeout_s=4.0)
    p = c.persona
    assert p.abrir() == 200
    time.sleep(0.8)
    assert c.hilo.is_alive()                              # sin «Listo» no se da por resuelto (aunque no cambie nada)
    p.post("/done", {})
    time.sleep(1.5)
    assert c.hilo.is_alive() and p.estado() == "desafio_sigue"   # «Listo» con el desafío todavía ahí: sigue esperando
    r = c.terminar()
    assert (r.ok, r.how, r.reason) == (False, "timeout", "desafio_sigue")


def test_sin_until_listo_con_el_desafio_resuelto_es_ok():
    pg = _Pagina()
    c = _Corrida(pg, timeout_s=20)
    p = c.persona
    assert p.abrir() == 200
    pg.tipo = "ninguno"
    time.sleep(0.8)
    assert c.hilo.is_alive()                              # el detector no basta sin «Listo»
    p.post("/done", {})
    r = c.terminar()
    assert (r.ok, r.how) == (True, "human")


@pytest.mark.parametrize("until,quedan,url_nueva", [
    ("absent:#aviso", 0, None), ("#ok", 1, None), ("url:/panel", 1, "http://127.0.0.1:1/panel"),
    ("http://127.0.0.1:1/panel", 1, "http://127.0.0.1:1/panel"), (re.compile(r"/panel$"), 1, "http://127.0.0.1:1/panel"),
])
def test_formas_de_until(until, quedan, url_nueva):
    pg = _Pagina()
    pg.hay = 1 if until == "absent:#aviso" else 0
    c = _Corrida(pg, until=until, timeout_s=20)
    assert c.persona.abrir() == 200
    time.sleep(0.9)
    assert c.hilo.is_alive()                              # todavía no se cumple
    pg.hay = quedan
    if url_nueva:
        pg.url = url_nueva
    r = c.terminar()
    assert r.ok and r.how == "human"


def test_until_estable_no_cree_un_parpadeo():
    pg = _Pagina()
    visto = []

    def until(p):
        visto.append(1)
        return len(visto) == 1                            # cierto una vez y luego falso: no es resuelto

    c = _Corrida(pg, until=until, timeout_s=1.5)
    r = c.terminar()
    assert not r.ok and r.how == "timeout"


def test_pestana_cerrada_es_cancelado_no_exito():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False)
    assert c.persona.abrir() == 200

    def muerta(ms):
        raise RuntimeError("Target closed")
    pg.wait_for_timeout = muerta
    r = c.terminar()
    assert (r.ok, r.how, r.reason) == (False, "cancelled", "pagina_cerrada")


def test_un_aviso_que_revienta_no_cancela_la_espera():
    pg = _Pagina()
    ok = {"v": False}

    def malo(n):
        raise RuntimeError("webhook caído")
    res = {}
    t = threading.Thread(target=lambda: res.setdefault("r", run_handoff(pg, mode="remote", on_handoff=malo,
                                                                         until=lambda p: ok["v"], timeout_s=20)))
    t.start()
    time.sleep(1.0)
    assert t.is_alive()
    ok["v"] = True
    t.join(15)
    assert res["r"].ok


def test_modo_window_trae_al_frente_y_espera_sin_servidor():
    pg = _Pagina()
    ok = {"v": False}
    avisos = []
    res = {}
    t = threading.Thread(target=lambda: res.setdefault("r", run_handoff(
        pg, mode="window", on_handoff=avisos.append, until=lambda p: ok["v"], timeout_s=20)))
    t.start()
    time.sleep(1.0)
    assert t.is_alive() and pg.frente == 1 and avisos[0].url is None and avisos[0].mode == "window"
    assert not pg.cdp.llamadas                            # sin CDP ni servidor en modo ventana
    ok["v"] = True
    t.join(15)
    assert res["r"].ok and res["r"].mode == "window"


def test_modo_window_sin_until_y_sin_desafio_visible_no_inventa_exito():
    pg = _Pagina()
    pg.tipo = "ninguno"
    r = run_handoff(pg, mode="window", timeout_s=3)
    assert not r.ok and r.how == "cancelled" and r.reason.startswith("sin_desafio_detectable")


def test_modo_desconocido():
    with pytest.raises(ValueError):
        run_handoff(_Pagina(), mode="vnc")


# ---- el token no se filtra -----------------------------------------------------------------------------------------
def test_el_token_no_va_a_logs_ni_a_meta_ni_al_repr(caplog):
    pg = _Pagina()
    ok = {"v": False}
    caplog.set_level(logging.DEBUG)
    c = _Corrida(pg, until=lambda p: ok["v"])
    p = c.persona
    tok = p.token
    assert len(tok) >= 22                                  # 128 bits o más (192 en base64 url)
    p.abrir()
    _get(p, "/?t=mal")
    p.post("/input", {"t": "nav"})
    ok["v"] = True
    r = c.terminar()
    assert isinstance(r, HandoffResult) and tok not in json.dumps(r.as_meta()) and tok not in repr(r)
    assert p.clave not in json.dumps(r.as_meta())
    assert tok not in caplog.text and p.clave not in caplog.text
    n = HandoffNotice(identity="a", reason="r", expires_at=1.0, timeout_s=2.0, mode="remote", url=c.urls[0])
    assert tok not in repr(n)


def test_tokens_y_claves_distintos_por_relevo_y_puertos_distintos():
    a, b = _Corrida(_Pagina(), until=lambda p: False), _Corrida(_Pagina(), until=lambda p: False)
    try:
        pa, pb = a.persona, b.persona
        assert pa.token != pb.token and pa.port != pb.port
        assert pa.abrir() == 200 and pb.abrir() == 200 and pa.clave != pb.clave
        # lo de A no abre nada de B (ni su token, ni su clave) y viceversa
        assert Persona(a.urls[0].replace(str(pa.port), str(pb.port))).abrir() == 403
        pb_con_clave_de_a = Persona(b.urls[0])
        pb_con_clave_de_a.clave = pa.clave
        assert pb_con_clave_de_a.estado() == "http403"
        assert pb_con_clave_de_a.post("/input", {"t": "text", "text": "x"}) == 403
    finally:
        for r in (a, b):
            r.persona.post("/cancel", {})
            r.terminar()


# ---- API y Config --------------------------------------------------------------------------------------------------
def test_apagado_no_hace_nada():
    t = Talos(config=Config())
    assert Config().human_handoff is None
    r = t.handoff(_Pagina(), reason="x")
    assert (r.ok, r.how) == (False, "disabled")


def test_config_valida_el_modo():
    assert Config(human_handoff="remote").human_handoff == "remote"
    assert Config(human_handoff="window").human_handoff == "window"
    with pytest.raises(ValueError):
        Config(human_handoff="vnc")


def test_host_no_loopback_avisa(caplog):
    pg = _Pagina()
    caplog.set_level(logging.WARNING)
    c = _Corrida(pg, until=lambda p: False, host="0.0.0.0")
    try:
        assert "NO es loopback" in caplog.text
        assert c.persona.host == "127.0.0.1"               # la URL que se da es la del host que publica el puerto
        assert c.persona.abrir() == 200
    finally:
        c.persona.post("/cancel", {})
        c.terminar()


def test_ipv6_loopback():
    import socket
    try:
        sk = socket.socket(socket.AF_INET6)
        sk.bind(("::1", 0))
        sk.close()
    except OSError:
        pytest.skip("sin IPv6 loopback")
    c = _Corrida(_Pagina(), until=lambda p: False, host="::1")
    try:
        assert c.urls[0].startswith("http://[::1]:")
        assert c.persona.abrir() == 200
        assert _get(c.persona, "/status?k=" + c.persona.clave, Host="evil.example") == 403
    finally:
        c.persona.post("/cancel", {})
        c.terminar()


def test_talos_handoff_usa_la_config_y_llama_al_aviso():
    avisos = []
    pg = _Pagina()
    t = Talos(config=Config(human_handoff="remote", human_handoff_timeout_s=1.0, on_handoff=avisos.append))
    r = t.handoff(pg, reason="2FA", until=lambda p: False, identity="cuenta_x")
    assert (r.ok, r.how, r.identity, r.mode) == (False, "timeout", "cuenta_x", "remote")
    assert avisos and avisos[0].reason == "2FA" and avisos[0].identity == "cuenta_x"
    assert avisos[0].expires_at > time.time() - 5 and avisos[0].url.startswith("http://127.0.0.1:")
    with pytest.raises(ValueError):
        t.handoff(None, reason="x")                         # sin corrida en curso ni page


# ---- revisión de seguridad y concurrencia (t29s) ------------------------------------------------------------------
def _puerto_libre() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    n = s.getsockname()[1]
    s.close()
    return n


def test_un_aviso_lento_o_colgado_no_retrasa_el_vencimiento():
    """``on_handoff`` corre en su hilo: un webhook que tarda (o no vuelve) no deja la corrida esperando más que el plazo."""
    suelta = threading.Event()
    r = {}
    t0 = time.monotonic()
    h = threading.Thread(target=lambda: r.setdefault("r", run_handoff(
        _Pagina(), mode="remote", until=lambda p: False, timeout_s=1.0, on_handoff=lambda n: suelta.wait(30))))
    h.start()
    h.join(15)
    suelta.set()
    assert not h.is_alive() and time.monotonic() - t0 < 8
    assert (r["r"].ok, r["r"].how) == (False, "timeout")


def test_docker_puerto_publicado_con_hosts_permitidos():
    """``-p 127.0.0.1:9000:P``: el navegador manda ``Host: 127.0.0.1:9000``. Con ``allowed_hosts`` se acepta ese valor
    exacto (y los otros nombres de loopback con ese puerto); el resto, no (DNS rebinding)."""
    real = _puerto_libre()
    c = _Corrida(_Pagina(), until=lambda p: False, port=real, allowed_hosts=["127.0.0.1:9000", "Talos.LAN:9443"])
    assert c.urls[0].startswith("http://127.0.0.1:9000/?t=")             # la URL del aviso es la publicada
    p = c.persona
    p.port = real                                                       # la prueba habla con el puerto real
    pub = {"Host": "127.0.0.1:9000"}
    try:
        for host in ("evil.example:9000", "127.0.0.1:9001", "talos.lan.evil:9443", "10.0.0.5:9000", "talos.lan:9444"):
            assert _get(p, p.path, Host=host) == 403, host
        st, _, cuerpo = p.get(p.path, headers=pub)                       # gasta el token con el Host publicado
        assert st == 200
        p.clave = re.search(rb'const K="([^"]+)"', cuerpo).group(1).decode()
        for host in ("127.0.0.1:9000", "localhost:9000", "[::1]:9000", f"127.0.0.1:{real}", "talos.lan:9443"):
            assert p.post("/input", {"t": "text", "text": "x"}, host=host, origin=f"http://{host}") == 204, host
        assert p.post("/input", {"t": "text", "text": "x"}, host="127.0.0.1:9000",
                      origin="http://127.0.0.1:9001") == 403            # Origin de otro puerto: CSRF
    finally:
        p.post("/cancel", {}, host="127.0.0.1:9000", origin="http://127.0.0.1:9000")
        c.terminar()


@pytest.mark.parametrize("malo", ["127.0.0.1", "*:9000", "http://127.0.0.1:9000", "127.0.0.1:0", "127.0.0.1:70000",
                                  "a b:9000", ""])
def test_hosts_permitidos_mal_formados_son_error(malo):
    with pytest.raises(ValueError):
        Config(human_handoff="remote", human_handoff_allowed_hosts=[malo])
    with pytest.raises(ValueError):
        run_handoff(_Pagina(), mode="remote", allowed_hosts=[malo], timeout_s=1)


def test_talos_handoff_pasa_los_hosts_permitidos():
    avisos = []
    t = Talos(config=Config(human_handoff="remote", human_handoff_timeout_s=0.5, on_handoff=avisos.append,
                            human_handoff_allowed_hosts=["127.0.0.1:9000"]))
    t.handoff(_Pagina(), until=lambda p: False)
    t0 = time.monotonic()
    while not avisos and time.monotonic() - t0 < 5:
        time.sleep(0.05)
    assert avisos[0].url.startswith("http://127.0.0.1:9000/?t=")
    assert Config().human_handoff_allowed_hosts == []


def test_recargar_la_pagina_no_pierde_el_relevo_y_el_token_sigue_gastado():
    """Recargar pide ``/`` (la página quitó el token de la URL): llega la página sin secretos ni identidad, y la de la
    pestaña sigue valiendo con la clave que guardó. El enlace del aviso ya no abre nada."""
    c = _Corrida(_Pagina(), until=lambda p: False, identity="cuenta_r", reason="2FA")
    p = c.persona
    try:
        assert p.abrir() == 200
        assert "sessionStorage" in p.html and "history.replaceState" in p.html
        st, hdr, cuerpo = p.get("/")
        html_ = cuerpo.decode()
        assert st == 200 and "const K=null" in html_ and p.clave not in html_
        assert "cuenta_r" not in html_ and "2FA" not in html_
        assert {k.lower(): v for k, v in hdr.items()}["content-security-policy"].startswith("default-src 'none'")
        s = json.loads(p.get(f"/status?k={p.clave}")[2])
        assert (s["state"], s["identity"], s["reason"]) == ("esperando", "cuenta_r", "2FA")
        assert _get(p, p.path) == 403                                      # el token: un solo uso
    finally:
        p.post("/cancel", {})
        c.terminar()


@pytest.mark.parametrize("key,code,mods", [
    ("v", "KeyV", 2), ("V", "KeyV", 10), ("v", "KeyV", 4), ("c", "KeyC", 2), ("x", "KeyX", 2), ("м", "KeyV", 2),
    ("Insert", "Insert", 8), ("Insert", "Insert", 2), ("Delete", "Delete", 8), ("Paste", "", 0), ("Copy", "", 0),
    ("Cut", "", 0),
])
def test_los_atajos_del_portapapeles_no_pasan(key, code, mods):
    """Por CDP, Ctrl+V pega el portapapeles del equipo REMOTO (medido con Chromium en test_handoff_real)."""
    for tipo in ("down", "up"):
        assert validar_entrada({"t": "key", "type": tipo, "key": key, "code": code, "mods": mods}) is None


@pytest.mark.parametrize("key,code,mods", [("v", "KeyV", 0), ("V", "KeyV", 8), ("v", "KeyV", 1), ("a", "KeyA", 2),
                                           ("z", "KeyZ", 2), ("Insert", "Insert", 0), ("Delete", "Delete", 0)])
def test_las_demas_teclas_pasan(key, code, mods):
    assert validar_entrada({"t": "key", "type": "down", "key": key, "code": code, "mods": mods}) is not None


def test_lote_de_entradas_llega_en_orden_y_entero_o_nada():
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        pg.cdp.frame(w=800, h=600)
        lote = [{"t": "key", "type": "down", "key": "a", "code": "KeyA", "mods": 0},
                {"t": "mouse", "type": "down", "fx": 0.5, "fy": 0.5, "button": "left", "clicks": 1},
                {"t": "mouse", "type": "up", "fx": 0.5, "fy": 0.5, "button": "left", "clicks": 1},
                {"t": "key", "type": "up", "key": "a", "code": "KeyA", "mods": 0},
                {"t": "text", "text": "fin"}]
        assert p.post("/input", [lote[0], {"t": "eval", "js": "1"}]) == 400         # uno malo: no entra ninguno
        assert p.post("/input", [lote[0]] * 65) == 400                            # más de 64 por lote
        assert p.post("/input", []) == 400
        assert p.post("/input", lote) == 204
        t0 = time.time()
        while not pg.cdp.de("Input.insertText") and time.time() - t0 < 10:
            time.sleep(0.05)
        orden = [(m, q.get("type")) for m, q in pg.cdp.llamadas if m.startswith("Input.")]
        assert orden == [("Input.dispatchKeyEvent", "keyDown"), ("Input.dispatchMouseEvent", "mousePressed"),
                         ("Input.dispatchMouseEvent", "mouseReleased"), ("Input.dispatchKeyEvent", "keyUp"),
                         ("Input.insertText", None)]
    finally:
        p.post("/cancel", {})
        c.terminar()


def test_con_la_cola_casi_llena_un_lote_entra_entero_o_es_503(monkeypatch):
    """Antes, con la cola llena a medias, entraba medio lote y la respuesta era 204: una tecla quedaba apretada."""
    import talos.handoff as H
    suelta, dentro = threading.Event(), threading.Event()
    original = H._despachar

    def lento(cdp, ent, meta):                           # el hilo de Playwright se traba en la primera entrada
        dentro.set()
        suelta.wait(15)
        return original(cdp, ent, meta)
    monkeypatch.setattr(H, "_despachar", lento)
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        txt = [{"t": "text", "text": "a"}] * 64
        assert p.post("/input", txt) == 204
        assert dentro.wait(10)                           # sacó 1 y se trabó: quedan 63 en la cola de 512
        for _ in range(7):
            assert p.post("/input", txt) == 204          # 63 + 448 = 511: cabe 1 más
        assert p.post("/input", [{"t": "text", "text": "X"}] * 2) == 503
        assert p.post("/input", [{"t": "text", "text": "Y"}]) == 204
        suelta.set()
        t0 = time.time()
        while "Y" not in [q.get("text") for q in pg.cdp.de("Input.insertText")] and time.time() - t0 < 15:
            time.sleep(0.05)
        textos = [q.get("text") for q in pg.cdp.de("Input.insertText")]
        assert textos == ["a"] * 512 + ["Y"]             # ninguna «X»: el lote que no cabía no entró a medias
    finally:
        suelta.set()
        p.post("/cancel", {})
        c.terminar()


def test_json_anidado_a_miles_de_niveles_es_400_sin_traza(capfd):
    c = _Corrida(_Pagina(), until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        cx = http.client.HTTPConnection(p.host, p.port, timeout=10)
        cx.request("POST", f"/input?k={p.clave}", body=b"[" * 30000,
                   headers={"Content-Type": "application/json", "Origin": f"http://{p.host}:{p.port}"})
        assert cx.getresponse().status == 400
        cx.close()
    finally:
        p.post("/cancel", {})
        c.terminar()
    assert "Traceback" not in capfd.readouterr().err


def test_entradas_despues_de_terminar_dan_410(monkeypatch):
    """Entre el final de la espera y el cierre del servidor (la página lee el estado final) ya no entra nada."""
    import talos.handoff as H
    monkeypatch.setattr(H, "_GRACIA_S", 3.0)
    ok = {"v": False}
    pg = _Pagina()
    c = _Corrida(pg, until=lambda p: ok["v"])
    p = c.persona
    assert p.abrir() == 200
    ok["v"] = True
    t0 = time.time()
    while p.estado() != "listo" and time.time() - t0 < 10:
        time.sleep(0.05)
    assert p.post("/input", {"t": "text", "text": "tarde"}) == 410
    assert p.post("/done", {}) == 410
    assert c.terminar().ok
    assert not pg.cdp.de("Input.insertText")


def test_tope_de_conexiones_y_cierre_de_las_que_quedan_abiertas():
    """40 conexiones mudas: el servidor atiende 32 (un hilo cada una) y cierra las demás al aceptarlas; al terminar el
    relevo cierra también las 32, sin esperar a que venza su plazo de lectura."""
    import socket
    ok = {"v": False}
    antes = threading.active_count()
    c = _Corrida(_Pagina(), until=lambda p: ok["v"])
    p = c.persona
    socks = []
    try:
        for _ in range(40):
            socks.append(socket.create_connection((p.host, p.port), timeout=5))
            time.sleep(0.03)                                                # sin desbordar la cola de listen()
        time.sleep(1.0)
        assert threading.active_count() - antes <= 32 + 4                   # 32 conexiones + servidor, espera, aviso
        cerradas = 0
        for s in socks:
            s.settimeout(0.3)
            try:
                if s.recv(1) == b"":
                    cerradas += 1
            except (socket.timeout, TimeoutError):
                pass
            except ConnectionError:
                cerradas += 1
        assert cerradas >= 8                                                # las que pasan del tope
        ok["v"] = True
        t0 = time.monotonic()
        assert c.terminar().ok
        for s in socks:
            s.settimeout(5)
            try:
                assert s.recv(1) == b""
            except ConnectionError:
                pass
        assert time.monotonic() - t0 < 6                                    # no los 10 s de plazo de cada una
    finally:
        for s in socks:
            s.close()


def test_un_puerto_fijo_sirve_a_un_relevo_a_la_vez():
    """Dos relevos a la vez con el mismo ``human_handoff_port``: el segundo no puede abrirlo (``OSError``; en Windows,
    sin ``SO_EXCLUSIVEADDRUSE`` se ataba igual y se repartían las visitas), y tampoco otro socket cualquiera con
    ``SO_REUSEADDR``. Al terminar, el siguiente relevo SÍ reabre ese puerto (aunque queden conexiones en TIME_WAIT)."""
    import socket
    fijo = _puerto_libre()
    a = _Corrida(_Pagina(), until=lambda p: False, port=fijo)
    try:
        with pytest.raises(OSError):
            run_handoff(_Pagina(), mode="remote", port=fijo, until=lambda p: False, timeout_s=5)
        intruso = socket.socket()
        intruso.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            intruso.bind(("127.0.0.1", fijo))
        intruso.close()
        assert a.persona.abrir() == 200 and a.persona.estado() == "esperando"
    finally:
        a.persona.post("/cancel", {})
        a.terminar()
    b = _Corrida(_Pagina(), until=lambda p: False, port=fijo)          # el puerto fijo se reabre enseguida
    try:
        assert b.persona.abrir() == 200
    finally:
        b.persona.post("/cancel", {})
        b.terminar()


def test_sin_cuadro_todavia_un_clic_no_va_a_la_esquina():
    from talos.handoff import _despachar
    cdp = _CDP()
    clic = validar_entrada({"t": "mouse", "type": "down", "fx": 0.5, "fy": 0.5})
    _despachar(cdp, clic, {})
    _despachar(cdp, validar_entrada({"t": "wheel", "fx": 0.5, "fy": 0.5, "dy": 50}), {})
    assert cdp.de("Input.dispatchMouseEvent") == []
    _despachar(cdp, clic, {"deviceWidth": 800, "deviceHeight": 600})
    assert cdp.de("Input.dispatchMouseEvent")[0]["x"] == 400.0


def test_el_cuadro_por_captura_toma_el_tamano_por_cdp_no_del_sitio():
    """``window.innerWidth`` lo puede redefinir el sitio (y desviar los clics); el tamaño sale de ``getLayoutMetrics``."""
    class _CDPMetricas(_CDP):
        def send(self, metodo, params=None):
            if metodo == "Page.getLayoutMetrics":
                self.llamadas.append((metodo, {}))
                return {"cssVisualViewport": {"clientWidth": 1000, "clientHeight": 500}}
            return super().send(metodo, params)
    pg = _Pagina()
    pg.cdp = _CDPMetricas()
    pg.context = _Ctx(pg.cdp)
    pg.evaluate = lambda js, *a: [1, 1] if "innerWidth" in js else {"tipo": "texto"}     # el sitio miente
    c = _Corrida(pg, until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        assert p.cuadro()                                                    # llega el cuadro por captura
        p.post("/input", {"t": "mouse", "type": "down", "fx": 0.5, "fy": 0.5, "button": "left", "clicks": 1})
        t0 = time.time()
        while not pg.cdp.de("Input.dispatchMouseEvent") and time.time() - t0 < 10:
            time.sleep(0.05)
        r = pg.cdp.de("Input.dispatchMouseEvent")[0]
        assert (r["x"], r["y"]) == (500.0, 250.0)
    finally:
        p.post("/cancel", {})
        c.terminar()


def test_video_y_estado_no_se_incrustan_desde_otro_sitio():
    c = _Corrida(_Pagina(), until=lambda p: False)
    p = c.persona
    try:
        assert p.abrir() == 200
        for sfs in ("cross-site", "same-site"):
            assert _get(p, f"/status?k={p.clave}", **{"Sec-Fetch-Site": sfs}) == 403
            assert _get(p, f"/stream?k={p.clave}", **{"Sec-Fetch-Site": sfs}) == 403
        assert _get(p, f"/status?k={p.clave}", **{"Sec-Fetch-Site": "same-origin"}) == 200
        st, hdr, _ = p.get(f"/status?k={p.clave}")
        h = {k.lower(): v for k, v in hdr.items()}
        assert h["x-content-type-options"] == "nosniff" and h["cache-control"] == "no-store"
    finally:
        p.post("/cancel", {})
        c.terminar()
