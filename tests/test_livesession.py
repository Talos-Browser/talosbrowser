"""Traspaso VIVO navegador ↔ HTTP (:class:`talos.livesession.LiveSession`, fila 11 de techo-sesion-api).

Dos capas. Con un contexto FALSO (determinista) se fuerza cada carrera: renovación del HTTP y del navegador sobre la
misma cookie (gana el navegador y queda anotado), cambio que llega DURANTE la entrega, hilo ajeno que nunca toca el
contexto, contexto cerrado a mitad de una entrega, entrega rechazada, y la contabilidad «cada cambio del HTTP termina
en un destino» bajo hilos al azar, y la ventana del compare-and-set (vigía de escrituras). Con Chromium REAL y
servidores locales (127.0.0.1, puerto libre, los dos clientes HTTP): renovación en los dos sentidos en un sitio que
rota la sesión, dos hilos, contexto cerrado a mitad, guarda SSRF y egreso heredados, creación desde otro hilo, el
préstamo de :class:`~talos.account.SessionHost` y la carrera de la ventana provocada con un gancho entre la lectura y
la escritura (respuesta, redirección, página ocupada y ``document.cookie``).
Valores sintéticos: ninguna cookie ni cuenta real."""
from __future__ import annotations

import contextlib
import http.server
import logging
import random
import socketserver
import threading
import time
import types
from collections import Counter

import pytest

from talos import http as H
from talos.cookiesession import TalosSession
from talos.livesession import LiveSession, LiveSessionError

U = "http://127.0.0.1:8123/api"     # solo para armar cabeceras: las pruebas del doble no abren red


# ---- contexto falso -----------------------------------------------------------------------------------------
class TargetClosedError(Exception):
    pass


class InvalidCookie(Exception):
    pass


class FakeCtx:
    """Doble de ``BrowserContext`` con la forma de Playwright. ANOTA toda llamada desde un hilo que no es el dueño
    (en Playwright real eso rompe el bucle de eventos). ``browser_*`` simulan al NAVEGADOR (otro proceso): se pueden
    llamar desde cualquier hilo y no cuentan como llamadas al contexto."""

    def __init__(self, cookies=()):
        self.owner = threading.get_ident()
        self.violaciones: list = []
        self.calls: Counter = Counter()
        self.mu = threading.Lock()
        self.store: dict = {}
        self.listeners: dict = {}
        self.add_hook = None
        self.read_hook = None
        self.reject: set = set()
        self.silent_drop: set = set()
        self.closed = False
        for c in cookies:
            self.browser_set(**c)

    def _check(self, metodo):
        self.calls[metodo] += 1
        if threading.get_ident() != self.owner:
            self.violaciones.append(metodo)
        if self.closed:
            raise TargetClosedError("Target page, context or browser has been closed")

    # -- API de Playwright --
    def cookies(self):
        self._check("cookies")
        with self.mu:
            foto = [dict(r) for r in self.store.values()]
        if self.read_hook is not None:                 # corre DESPUÉS de la foto (una vez)
            h, self.read_hook = self.read_hook, None
            h()
        return foto

    def add_cookies(self, cookies):
        self._check("add_cookies")
        if self.add_hook is not None:
            h, self.add_hook = self.add_hook, None
            h()
        if any(c["name"] in self.reject for c in cookies):
            raise InvalidCookie("Cookie should have a valid domain")
        with self.mu:
            for c in cookies:
                if c["name"] in self.silent_drop:
                    continue
                r = dict(c)
                if "url" in r:
                    r["domain"] = r.pop("url").split("//", 1)[1].split("/", 1)[0].split(":")[0]
                    r["path"] = "/"
                r.setdefault("path", "/")
                r.setdefault("expires", -1)
                r.setdefault("httpOnly", False)
                r.setdefault("secure", False)
                r.setdefault("sameSite", "Lax")
                if 0 <= float(r["expires"]) < time.time():   # vencida: Chromium borra la de su clave
                    self.store.pop((r["name"], r["domain"], r["path"]), None)
                else:
                    self.store[(r["name"], r["domain"], r["path"])] = r

    def clear_cookies(self, name=None, domain=None, path=None):
        self._check("clear_cookies")
        if self.add_hook is not None:
            h, self.add_hook = self.add_hook, None
            h()
        with self.mu:
            for k in list(self.store):
                if (name is None or k[0] == name) and (domain is None or k[1] == domain) \
                        and (path is None or k[2] == path):
                    del self.store[k]

    def on(self, evento, fn):
        self._check("on")
        self.listeners.setdefault(evento, []).append(fn)

    def remove_listener(self, evento, fn):
        self._check("remove_listener")
        self.listeners.get(evento, []).remove(fn)

    def emit(self, evento, *a):
        for fn in list(self.listeners.get(evento, [])):
            fn(*a)

    # -- el navegador --
    def browser_set(self, name, value, domain="127.0.0.1", path="/", expires=-1):
        with self.mu:
            self.store[(name, domain, path)] = {"name": name, "value": value, "domain": domain, "path": path,
                                                "expires": expires, "httpOnly": False, "secure": False,
                                                "sameSite": "Lax"}

    def browser_del(self, name, domain="127.0.0.1", path="/"):
        with self.mu:
            self.store.pop((name, domain, path), None)

    def value(self, name):
        with self.mu:
            v = [r["value"] for r in self.store.values() if r["name"] == name]
        return v[0] if v else None


def _sid(v):
    return {"name": "sid", "value": v}


def _identidad(st, pendientes):
    """Cada cambio del HTTP terminó en exactamente un destino (o sigue pendiente): ninguna pérdida en silencio."""
    return st["http_changes"] == (st["pushed"] + st["superseded"] + st["conflicts"] + st["converged"]
                                  + st["rejected"] + pendientes)


def _en_hilo(fn):
    out, err = [], []

    def correr():
        try:
            out.append(fn())
        except BaseException as exc:  # noqa: BLE001
            err.append(exc)
    h = threading.Thread(target=correr)
    h.start()
    h.join(30)
    assert not h.is_alive()
    return (out[0] if out else None), (err[0] if err else None)


# ---- los dos sentidos (hilo dueño) --------------------------------------------------------------------------
def test_renovacion_del_http_vuelve_al_navegador_en_el_acto():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    assert live.cookie_header(U) == "sid=v1"
    assert live.extract(U, ["sid=v2; Path=/"]) is True
    assert ctx.value("sid") == "v2" and live.pending == 0 and live.stats["pushed"] == 1
    assert ctx.violaciones == []


def test_renovacion_del_navegador_llega_a_la_proxima_peticion():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    ctx.browser_set("sid", "v3")
    assert live.cookie_header(U) == "sid=v3" and live.version == 1
    ctx.browser_set("csrf", "c1")                          # alta del navegador
    assert live.cookie_header(U) in ("sid=v3; csrf=c1", "csrf=c1; sid=v3")


def test_borrados_en_los_dos_sentidos():
    ctx = FakeCtx([_sid("v1"), {"name": "otra", "value": "o"}])
    live = LiveSession(ctx)
    ctx.browser_del("otra")                                # cierre de sesión en el navegador → HTTP
    assert live.cookie_header(U) == "sid=v1"
    live.extract(U, ["sid=; Max-Age=0; Path=/"])          # el servidor borra por HTTP → navegador
    assert ctx.value("sid") is None and live.cookie_header(U) is None


def test_respeta_el_ambito_host_secure_y_particion():
    """Misma cookie en dos hosts, una ``Secure`` y una particionada (CHIPS): cada host recibe solo la suya, lo que
    renueva uno no toca al otro y la renovación vuelve a SU partición con sus marcas."""
    ctx = FakeCtx([{"name": "sid", "value": "A", "domain": "127.0.0.1"},
                   {"name": "sid", "value": "B", "domain": "127.0.0.2"}])
    with ctx.mu:
        ctx.store[("seg", "127.0.0.1", "/")] = {"name": "seg", "value": "S", "domain": "127.0.0.1", "path": "/",
                                                "expires": -1, "httpOnly": True, "secure": True,
                                                "sameSite": "None"}
        ctx.store[("chip", "127.0.0.2", "/")] = {"name": "chip", "value": "C1", "domain": "127.0.0.2",
                                                 "path": "/", "expires": -1, "httpOnly": False, "secure": True,
                                                 "sameSite": "None", "partitionKey": "https://127.0.0.2"}
    live = LiveSession(ctx)
    assert live.cookie_header("http://127.0.0.1:8123/") == "sid=A"         # sin la Secure por http
    assert sorted(live.cookie_header("https://127.0.0.1:8123/").split("; ")) == ["seg=S", "sid=A"]
    assert sorted(live.cookie_header("https://127.0.0.2:8123/").split("; ")) == ["chip=C1", "sid=B"]
    live.extract("https://127.0.0.2:8123/", ["sid=B2; Path=/", "chip=C2; Path=/; Secure; SameSite=None"])
    with ctx.mu:
        st = dict(ctx.store)
    assert st[("sid", "127.0.0.1", "/")]["value"] == "A" and st[("sid", "127.0.0.2", "/")]["value"] == "B2"
    chip = st[("chip", "127.0.0.2", "/")]
    assert (chip["value"], chip.get("partitionKey"), chip["secure"]) == ("C2", "https://127.0.0.2", True)
    assert ctx.violaciones == [] and live.conflicts == []


# ---- quién gana -----------------------------------------------------------------------------------------------
def test_conflicto_gana_el_navegador_y_queda_anotado_sin_valores_en_el_log(caplog):
    """Carrera «renovación doble»: la petición HTTP sale con v1; mientras viaja el navegador renueva a NAV; la
    respuesta trae HTTP. Gana el navegador, y la renovación perdida queda en ``conflicts`` (no en silencio)."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    caplog.set_level(logging.DEBUG, logger="talos.livesession")
    live.cookie_header(U)                                  # sale la petición
    ctx.browser_set("sid", "VALOR-NAV-7")                  # el navegador renueva a la vez
    live.extract(U, ["sid=VALOR-HTTP-9; Path=/"])
    assert ctx.value("sid") == "VALOR-NAV-7" and live.get("sid") == "VALOR-NAV-7"
    (c,) = live.conflicts
    assert (c["name"], c["winner"], c["lost"]["value"]) == ("sid", "browser", "VALOR-HTTP-9")
    assert live.stats["conflicts"] == 1 and live.pending == 0 and _identidad(live.stats, live.pending)
    assert "VALOR-" not in caplog.text and "gana el navegador" in caplog.text


def test_mismo_valor_en_los_dos_lados_no_es_conflicto():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    ctx.browser_set("sid", "igual")
    live.extract(U, ["sid=igual; Path=/"])
    assert live.conflicts == [] and live.stats["converged"] == 1 and _identidad(live.stats, live.pending)


def test_solo_vencimiento_en_el_navegador_no_gana_a_un_valor_nuevo_del_http():
    """Sesión deslizante: el navegador re-fija el MISMO valor con otro vencimiento; eso no compite con el HTTP."""
    ctx = FakeCtx([{"name": "sid", "value": "v1", "expires": time.time() + 600}])
    live = LiveSession(ctx)
    live.cookie_header(U)
    ctx.browser_set("sid", "v1", expires=time.time() + 1200)
    live.extract(U, ["sid=v2; Path=/"])
    assert ctx.value("sid") == "v2" and live.conflicts == []


def test_sin_cambio_concurrente_gana_la_ultima_en_procesarse():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    ctx.browser_set("sid", "nav")
    live.cookie_header(U)                                  # la petición ya sale con nav
    live.extract(U, ["sid=http; Path=/"])
    assert ctx.value("sid") == "http" and live.conflicts == []


# ---- hilos ------------------------------------------------------------------------------------------------------
def test_hilo_ajeno_no_toca_el_contexto_y_su_renovacion_espera_al_dueno():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)

    def trabajador():
        assert live.cookie_header(U) == "sid=v1"           # la instantánea
        return live.extract(U, ["sid=v2; Path=/"])
    cambio, err = _en_hilo(trabajador)
    assert err is None and cambio is True
    assert ctx.violaciones == [] and ctx.value("sid") == "v1" and live.pending == 1
    assert live.sync()["pushed"] == 1
    assert ctx.value("sid") == "v2" and live.pending == 0


def test_hilo_ajeno_que_salio_antes_de_un_cambio_del_navegador_pierde_y_queda_anotado():
    """Carrera «base vieja»: el trabajador sale con v1; el dueño lee la renovación del navegador (nav) antes de que
    llegue la respuesta del trabajador. La base del trabajador es la de SU salida, no la del momento de llegar."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    salio, llego = threading.Event(), threading.Event()

    def trabajador():
        live.cookie_header(U)
        salio.set()
        llego.wait(10)
        live.extract(U, ["sid=http; Path=/"])
    h = threading.Thread(target=trabajador)
    h.start()
    salio.wait(10)
    ctx.browser_set("sid", "nav")
    live.sync()                                            # el jar ya tiene nav
    llego.set()
    h.join(10)
    live.sync()
    assert ctx.value("sid") == "nav" and live.get("sid") == "nav" and len(live.conflicts) == 1
    assert ctx.violaciones == []


def test_cambio_que_llega_durante_la_entrega_no_se_pierde():
    """Carrera «entrega en vuelo»: mientras el dueño empuja v2 (E/S fuera del candado), un trabajador procesa v3.
    v2 llega al navegador, v3 queda pendiente (v2 cuenta como superado) y la siguiente sincronización entrega v3."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)

    def durante():
        def trabajador():
            live.cookie_header(U)
            live.extract(U, ["sid=v3; Path=/"])
        _r, err = _en_hilo(trabajador)
        assert err is None
    ctx.add_hook = durante
    live.extract(U, ["sid=v2; Path=/"])
    assert ctx.value("sid") == "v2" and live.pending == 1 and live.stats["superseded"] == 1
    live.sync()
    assert ctx.value("sid") == "v3" and live.pending == 0 and live.conflicts == []
    assert _identidad(live.stats, live.pending)


def test_sync_close_y_serve_desde_otro_hilo_lanzan_sin_tocar_el_contexto():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    antes = sum(ctx.calls.values())
    for fn in (live.sync, live.close, lambda: live.serve(threading.Event())):
        _r, err = _en_hilo(fn)
        assert isinstance(err, LiveSessionError)
    assert ctx.violaciones == [] and sum(ctx.calls.values()) == antes and live.attached


def test_serve_entrega_lo_de_los_trabajadores_sin_esperar_el_plazo():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    stop = threading.Event()

    def trabajador():
        live.cookie_header(U)
        live.extract(U, ["sid=w; Path=/"])
        t0 = time.monotonic()
        while ctx.value("sid") != "w" and time.monotonic() - t0 < 10:
            time.sleep(0.005)
        stop.set()
        return time.monotonic() - t0
    h = threading.Thread(target=trabajador)
    h.start()
    t0 = time.monotonic()
    live.serve(stop, every_s=30)                           # sin el aviso de la cola esperaría 30 s
    h.join(10)
    assert ctx.value("sid") == "w" and time.monotonic() - t0 < 10 and ctx.violaciones == []


def test_contabilidad_y_convergencia_con_hilos_al_azar():
    """Cuatro trabajadores renuevan tres cookies por HTTP, un hilo «navegador» las cambia por su cuenta (otro
    proceso) y el dueño sincroniza. Al final: cada cambio del HTTP tuvo un destino, navegador y jar coinciden, y
    nadie salvo el dueño tocó el contexto."""
    nombres = ("a", "b", "c")
    ctx = FakeCtx([{"name": n, "value": "0"} for n in nombres])
    live = LiveSession(ctx)
    fin = threading.Event()
    errores: list = []

    def trabajador(i):
        rnd = random.Random(i)
        try:
            for k in range(150):
                live.cookie_header(U)
                n = rnd.choice(nombres)
                live.extract(U, [f"{n}=w{i}-{k}; Path=/"])
        except BaseException as exc:  # noqa: BLE001
            errores.append(exc)

    def navegador():
        rnd = random.Random(99)
        while not fin.is_set():
            ctx.browser_set(rnd.choice(nombres), f"nav-{rnd.random():.6f}")
            time.sleep(0.0005)
    hs = [threading.Thread(target=trabajador, args=(i,)) for i in range(4)]
    nav = threading.Thread(target=navegador)
    nav.start()
    for h in hs:
        h.start()
    while any(h.is_alive() for h in hs):
        live.sync()
    fin.set()
    nav.join(10)
    live.sync()
    live.sync()
    # Los trabajadores pueden terminar en pocas sincronizaciones y el navegador cambiar las tres cookies entre dos
    # de ellas: entonces todo es conflicto o reemplazo y nada se entrega. Con el navegador quieto, un cambio más
    # tiene que llegar al contexto.
    live.cookie_header(U)
    live.extract(U, ["a=final; Path=/"])
    live.sync()
    st = live.stats
    assert errores == [] and ctx.violaciones == []
    assert live.pending == 0 and _identidad(st, live.pending), st
    assert st["http_changes"] == 601 and st["pushed"] > 0 and st["browser_changes"] > 0
    assert ctx.value("a") == "final"
    assert {n: ctx.value(n) for n in nombres} == {n: live.get(n) for n in nombres}


# ---- contexto cerrado, entregas rechazadas -----------------------------------------------------------------
def test_contexto_cerrado_a_mitad_de_la_entrega_no_pierde_lo_pendiente():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)

    def cerrar():
        ctx.closed = True
        raise TargetClosedError("Target page, context or browser has been closed")
    ctx.add_hook = cerrar
    assert live.extract(U, ["sid=v2; Path=/"]) is True       # quien llama no recibe la excepción del navegador
    assert not live.attached and "cerrado" in live.detached_reason
    assert live.pending == 1 and live.changes()[0]["value"] == "v2"
    llamadas = sum(ctx.calls.values())
    assert live.cookie_header(U) == "sid=v2"                 # el HTTP sigue con el jar, sin tocar el contexto
    assert sum(ctx.calls.values()) == llamadas
    otro = FakeCtx()
    live.to_context(otro)                                    # se puede llevar a otro contexto a mano
    assert otro.value("sid") == "v2"


def test_evento_close_desliga_sin_mas_llamadas():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    ctx.emit("close", None)
    ctx.closed = True
    assert not live.attached
    assert live.cookie_header(U) == "sid=v1" and live.sync()["attached"] is False


def test_entrega_rechazada_no_tumba_a_las_demas():
    ctx = FakeCtx([_sid("v1")])
    ctx.reject = {"mala"}
    live = LiveSession(ctx)
    live.cookie_header(U)
    live.extract(U, ["mala=1; Path=/", "buena=2; Path=/"])
    assert ctx.value("buena") == "2" and ctx.value("mala") is None
    assert live.get("mala") == "1" and live.stats["rejected"] == 1 and _identidad(live.stats, live.pending)


def test_navegador_que_descarta_en_silencio_no_borra_del_jar():
    ctx = FakeCtx([_sid("v1")])
    ctx.silent_drop = {"x"}
    live = LiveSession(ctx)
    live.cookie_header(U)
    live.extract(U, ["x=1; Path=/"])
    live.sync()
    assert live.get("x") == "1" and live.stats["not_kept"] == 1


# ---- modo barato por eventos ----------------------------------------------------------------------------------
def test_pull_every_s_lee_solo_con_respuestas_o_al_vencer_el_plazo(monkeypatch):
    import talos.livesession as L
    reloj = [1000.0]
    monkeypatch.setattr(L.time, "monotonic", lambda: reloj[0])
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx, pull_every_s=5.0)
    assert ctx.listeners.get("response")
    base = ctx.calls["cookies"]
    for _ in range(3):
        live.cookie_header(U)
    assert ctx.calls["cookies"] == base and live.stats["pulls_skipped"] == 3
    ctx.browser_set("sid", "v2")
    ctx.emit("response", None)                               # el contexto recibió una respuesta
    assert live.cookie_header(U) == "sid=v2" and ctx.calls["cookies"] == base + 1
    ctx.browser_set("sid", "v3")                              # document.cookie: sin respuesta de red
    assert live.cookie_header(U) == "sid=v2"                 # no se ve hasta el plazo (documentado)
    reloj[0] += 5.1
    assert live.cookie_header(U) == "sid=v3"
    live.close()
    assert not ctx.listeners["response"] and not ctx.listeners["close"]


# ---- la ventana del compare-and-set (vigía de escrituras) ---------------------------------------------------
class FakeResp:
    """Doble de ``playwright.Response``: URL, ``request.timing`` (reloj de pared en ms, como Playwright) y
    ``header_values`` (ida y vuelta al driver en el real: se cuentan las llamadas)."""

    def __init__(self, url, set_cookies, *, falla=False):
        self.url = url
        self._sc = list(set_cookies)
        self.falla = falla
        self.llamadas = 0
        self.sellar()

    def sellar(self, t_cab=None):
        """Fija cuándo llegaron las cabeceras (= cuándo el navegador guardó sus Set-Cookie)."""
        cab = time.time() if t_cab is None else t_cab
        self.request = types.SimpleNamespace(timing={"startTime": (cab - 0.002) * 1000, "responseStart": 2.0})

    def header_values(self, name):
        self.llamadas += 1
        if self.falla:
            raise RuntimeError("Target page, context or browser has been closed")
        return list(self._sc) if name.lower() == "set-cookie" else []


def _carrera(ctx, valor, *, emitir=True, sc=None):
    """Entre la lectura y la escritura del compare-and-set, el navegador guarda el ``Set-Cookie`` de una respuesta
    suya (``valor``); con ``emitir`` su evento ``response`` llega mientras Talos espera la escritura."""
    resp = FakeResp(U, [sc or f"sid={valor}; Path=/"])

    def durante():
        if valor is None:
            ctx.browser_del("sid")
        else:
            ctx.browser_set("sid", valor)
        resp.sellar()
        if emitir:
            ctx.emit("response", resp)
    ctx.add_hook = durante
    return resp


def test_respuesta_del_navegador_pisada_por_la_escritura_vuelve_y_se_cuenta(caplog):
    """La ventana: el navegador renueva ``sid`` (nav2) justo entre la lectura y la escritura de una renovación del
    HTTP (http2), que lo pisa. La vigía ve el Set-Cookie de esa respuesta y en la próxima sincronización devuelve
    nav2 (gana el navegador), y la renovación del HTTP pasa de ``pushed`` a ``conflicts``. Sin la vigía, nav2 se
    perdía en silencio."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    assert "response" not in ctx.listeners                      # sin escrituras no se escucha nada
    live.cookie_header(U)
    resp = _carrera(ctx, "nav2")
    live.extract(U, ["sid=http2; Path=/"])
    assert ctx.value("sid") == "http2" and ctx.listeners.get("response")   # pisado: la ventana existe
    with caplog.at_level(logging.WARNING, logger="talos.livesession"):
        r = live.sync()
    assert ctx.value("sid") == "nav2" and live.get("sid") == "nav2"
    assert r["repaired"] == 1 and r["conflicts"] == 1 and resp.llamadas == 1
    st = live.stats
    assert (st["pushed"], st["conflicts"], st["overwritten"], st["repaired"]) == (0, 1, 1, 1)
    assert _identidad(st, live.pending), st
    c = live.conflicts[0]
    assert c["detected"] == "after_write" and c["repaired"] is True and c["lost"]["value"] == "http2"
    assert "nav2" not in caplog.text and "http2" not in caplog.text and "pisó" in caplog.text
    live.sync()
    assert ctx.value("sid") == "nav2" and live.stats["conflicts"] == 1     # estable: no repara dos veces
    assert live.cookie_header(U) == "sid=nav2"


def test_evento_que_llega_tarde_pagina_ocupada_tambien_se_repara():
    """El evento ``response`` llega tarde (página con el hilo principal ocupado): la sincronización siguiente aún
    no sabe nada; cuando llega, la próxima repara."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    resp = _carrera(ctx, "nav2", emitir=False)
    live.extract(U, ["sid=http2; Path=/"])
    live.sync()
    assert ctx.value("sid") == "http2" and live.stats["conflicts"] == 0
    ctx.emit("response", resp)                                   # llega tarde, con su hora de cabeceras original
    live.sync()
    assert ctx.value("sid") == "nav2" and live.stats["repaired"] == 1
    assert _identidad(live.stats, live.pending)


def test_evento_que_llega_con_la_lectura_se_guarda_para_la_escritura_que_sigue():
    """El navegador guarda nav2 justo DESPUÉS de la foto de la lectura y su evento llega con la respuesta de esa
    lectura, cuando la ventana de la escritura que sigue aún no existe. No se descarta: se guarda y se mira contra
    esa ventana en la sincronización siguiente."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    resp = FakeResp(U, ["sid=nav2; Path=/"])

    def tras_la_foto():
        ctx.browser_set("sid", "nav2")
        resp.sellar()
        ctx.emit("response", resp)
    ctx.read_hook = tras_la_foto
    live.extract(U, ["sid=http2; Path=/"])                     # foto sin nav2, evento, http2 encima
    assert ctx.value("sid") == "http2" and len(live._candidatas) == 1
    live.sync()
    assert ctx.value("sid") == "nav2" and live.get("sid") == "nav2" and live._candidatas == []
    st = live.stats
    assert (st["overwritten"], st["repaired"], st["pushed"]) == (1, 1, 0) and _identidad(st, live.pending)
    live.sync()
    assert live._candidatas == [] and live.stats["overwritten"] == 1          # se guarda una sola vez


def test_cambio_del_navegador_despues_de_la_escritura_no_es_conflicto():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    live.extract(U, ["sid=http2; Path=/"])
    # (a) bien después de la escritura: ni se piden sus cabeceras
    ctx.browser_set("sid", "nav3")
    tarde = FakeResp(U, ["sid=nav3; Path=/"])
    tarde.sellar(time.time() + 1.0)
    ctx.emit("response", tarde)
    live.sync()
    assert tarde.llamadas == 0 and ctx.value("sid") == "nav3" and live.get("sid") == "nav3"
    # (b) justo después (dentro del desfase admitido): la relectura muestra que el navegador lo tiene
    live.cookie_header(U)
    live.extract(U, ["sid=http4; Path=/"])
    ctx.browser_set("sid", "nav5")
    justo = FakeResp(U, ["sid=nav5; Path=/"])
    ctx.emit("response", justo)
    live.sync()
    assert justo.llamadas == 1 and ctx.value("sid") == "nav5" and live.get("sid") == "nav5"
    st = live.stats
    assert st["conflicts"] == 0 and st["overwritten"] == 0 and st["pushed"] == 2 and _identidad(st, live.pending)


def test_evento_viejo_con_el_valor_ya_leido_no_es_conflicto():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    vieja = FakeResp(U, ["sid=v1; Path=/"])                      # la respuesta que fijó v1, con su evento atrasado
    ctx.add_hook = lambda: (vieja.sellar(), ctx.emit("response", vieja))
    live.extract(U, ["sid=http2; Path=/"])
    live.sync()
    assert ctx.value("sid") == "http2" and live.stats["conflicts"] == 0 and live.stats["pushed"] == 1


def test_respuesta_ilegible_o_navegador_que_siguio_se_cuentan_sin_verificar():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    resp = _carrera(ctx, "nav2")
    resp.falla = True                                            # página cerrada: no se sabe qué fijó
    live.extract(U, ["sid=http2; Path=/"])
    live.sync()
    st = live.stats
    assert st["unverified"] == 1 and st["conflicts"] == 0 and ctx.value("sid") == "http2"
    # el navegador pisado siguió por su lado (nav3, sin evento) antes de la reparación: manda lo suyo, sin escribir
    live.cookie_header(U)
    resp = _carrera(ctx, "nav2b")
    live.extract(U, ["sid=http4; Path=/"])
    ctx.browser_set("sid", "nav3")
    escrituras = ctx.calls["add_cookies"]
    live.sync()
    assert ctx.value("sid") == "nav3" and live.get("sid") == "nav3" and ctx.calls["add_cookies"] == escrituras
    assert live.stats["unverified"] == 2 and _identidad(live.stats, live.pending)


def test_renovacion_del_http_posterior_a_la_del_navegador_gana_sin_reparar():
    """Mientras la vigía no ha mirado, un trabajador manda OTRA petición (ya con http2) y el servidor da http3:
    es posterior a nav2, así que no se repara nav2; se entrega http3 y http2 queda como conflicto."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    _carrera(ctx, "nav2", emitir=True)
    live.extract(U, ["sid=http2; Path=/"])

    def trabajador():
        live.cookie_header(U)
        live.extract(U, ["sid=http3; Path=/"])
    assert _en_hilo(trabajador)[1] is None and ctx.violaciones == []
    live.sync()
    assert ctx.value("sid") == "http3"
    st = live.stats
    assert (st["pushed"], st["conflicts"], st["repaired"], st["overwritten"]) == (1, 1, 0, 1)
    assert live.conflicts[0]["repaired"] is False and _identidad(st, live.pending)


def test_renovacion_del_http_concurrente_con_la_del_navegador_pierde():
    """Un trabajador mandó su petición ANTES de que el navegador fijara nav2 y su respuesta (http3) llega después:
    es concurrente con nav2 → gana el navegador (se repara nav2 y http3 queda como conflicto)."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    listo, seguir = threading.Event(), threading.Event()

    def trabajador():
        live.cookie_header(U)                                    # sale ya
        listo.set()
        seguir.wait(10)
        live.extract(U, ["sid=http3; Path=/"])                   # su respuesta llega tarde
    h = threading.Thread(target=trabajador)
    h.start()
    listo.wait(10)
    time.sleep(0.06)                                             # bien antes (más que el margen del reloj)
    live.cookie_header(U)
    _carrera(ctx, "nav2")
    live.extract(U, ["sid=http2; Path=/"])
    seguir.set()
    h.join(10)
    live.sync()
    assert ctx.value("sid") == "nav2" and live.get("sid") == "nav2"
    st = live.stats
    assert (st["pushed"], st["conflicts"], st["repaired"]) == (0, 2, 1) and _identidad(st, live.pending), st


def test_borrado_del_http_que_piso_una_alta_del_navegador_se_repara():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    _carrera(ctx, "nav2")
    live.extract(U, ["sid=; Path=/; Max-Age=0"])               # el HTTP borra; el navegador fijó nav2 en la ventana
    assert ctx.value("sid") is None
    live.sync()
    assert ctx.value("sid") == "nav2" and live.get("sid") == "nav2" and live.stats["repaired"] == 1
    # y al revés: el HTTP fija, el navegador BORRA en la ventana → se vuelve a borrar. (Pasado el desfase: dos
    # ventanas solapadas no dicen cuál escritura pisó, y entonces se cuenta sin reparar.)
    time.sleep(0.15)
    live.cookie_header(U)
    _carrera(ctx, None, sc="sid=; Path=/; Max-Age=0")
    live.extract(U, ["sid=http3; Path=/"])
    assert ctx.value("sid") == "http3"
    live.sync()
    assert ctx.value("sid") is None and live.get("sid") is None and live.stats["repaired"] == 2
    assert _identidad(live.stats, live.pending)


def test_dos_escrituras_seguidas_la_perdida_de_la_primera_se_cuenta_sin_reparar():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    resp = _carrera(ctx, "nav2", emitir=False)
    live.extract(U, ["sid=http2; Path=/"])
    live.cookie_header(U)
    live.extract(U, ["sid=http3; Path=/"])                     # otra renovación, posterior a nav2
    ctx.emit("response", resp)
    live.sync()
    assert ctx.value("sid") == "http3"
    st = live.stats
    assert (st["pushed"], st["conflicts"], st["overwritten"], st["repaired"]) == (1, 1, 1, 0)
    assert _identidad(st, live.pending)


def test_cookie_visible_a_scripts_con_el_sitio_abierto_se_cuenta_sin_verificar():
    """``document.cookie`` no deja rastro: una escritura sobre una cookie sin HttpOnly con una página del sitio
    abierta no se puede verificar y se cuenta. HttpOnly, o sin página del sitio, no."""
    ctx = FakeCtx([_sid("v1")])
    ctx.pages = [types.SimpleNamespace(frames=[types.SimpleNamespace(url="http://127.0.0.1:9/x")])]
    live = LiveSession(ctx)
    live.cookie_header(U)
    live.extract(U, ["sid=http2; Path=/"])
    assert live.stats["unverified"] == 1
    live.cookie_header(U)
    live.extract(U, ["sid=http3; Path=/; HttpOnly"])
    assert live.stats["unverified"] == 1
    ctx.pages = [types.SimpleNamespace(frames=[types.SimpleNamespace(url="https://otro.test/")])]
    live.cookie_header(U)
    live.extract(U, ["k=1; Path=/"])
    assert live.stats["unverified"] == 1


def test_sin_escrituras_vigentes_deja_de_escuchar(monkeypatch):
    import talos.livesession as L
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    live.extract(U, ["sid=http2; Path=/"])
    assert len(ctx.listeners["response"]) == 1
    monkeypatch.setattr(L, "_VIGIA_S", 0.0)
    live.sync()
    assert ctx.listeners["response"] == [] and live._ventanas == {}
    monkeypatch.setattr(L, "_VIGIA_S", 30.0)
    live.cookie_header(U)
    live.extract(U, ["sid=http3; Path=/"])                     # vuelve a escuchar con la escritura siguiente
    assert len(ctx.listeners["response"]) == 1
    live.close()
    assert ctx.listeners["response"] == []


def test_sin_escritura_no_queda_escuchando():
    """Había algo pendiente (se escuchó antes de leer), pero el navegador había cambiado la cookie: conflicto, nada
    se escribió y no queda ninguna ventana, así que deja de escuchar en la misma sincronización."""
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    live.cookie_header(U)
    ctx.browser_set("sid", "nav2")
    live.extract(U, ["sid=http2; Path=/"])
    assert live.stats["conflicts"] == 1 and ctx.value("sid") == "nav2"
    assert ctx.listeners.get("response", []) == [] and live._ventanas == {}


def test_tope_de_ventanas_cuenta_la_que_sale_antes_de_tiempo(monkeypatch):
    import talos.livesession as L
    monkeypatch.setattr(L, "_MAX_VENTANAS", 2)
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    for i in range(3):
        live.cookie_header(U)
        live.extract(U, [f"sid=http{i}; Path=/"])
    st = live.stats
    assert live._n_ventanas == 2 and st["unverified"] == 1 and st["pushed"] == 3 and _identidad(st, live.pending)


# ---- opt-in y bordes -----------------------------------------------------------------------------------------
def test_to_context_de_otro_contexto_no_da_por_entregado_lo_pendiente():
    ctx = FakeCtx([_sid("v1")])
    live = LiveSession(ctx)
    _en_hilo(lambda: (live.cookie_header(U), live.extract(U, ["sid=v2; Path=/"])))
    otro = FakeCtx()
    live.to_context(otro)
    assert otro.value("sid") == "v2" and live.pending == 1
    live.to_context(ctx)                                     # el ligado: sincroniza
    assert ctx.value("sid") == "v2" and live.pending == 0


def test_bordes_de_construccion():
    class Asincrono:
        async def cookies(self):
            return []
    with pytest.raises(TypeError):
        LiveSession(Asincrono())
    with pytest.raises(TypeError):
        LiveSession.load("x")
    ctx = FakeCtx()
    ctx.closed = True
    with pytest.raises(LiveSessionError):
        LiveSession(ctx)
    with pytest.raises(ValueError):
        LiveSession.from_context(FakeCtx(), url="http://127.0.0.1/")
    assert isinstance(LiveSession.from_context(FakeCtx()), TalosSession)


def test_hereda_guarda_ssrf_y_egreso_del_contexto():
    from talos.netguard import BlockedDestinationError, NetGuard
    ctx = FakeCtx([_sid("v1")])
    ctx.talos_netguard = NetGuard(())
    live = LiveSession(ctx)
    hecho = H.make_fetcher(session=live)
    assert hecho is not None
    with pytest.raises(BlockedDestinationError):
        hecho[1]("http://127.0.0.1:9/x", "es", 2)
    ctx2 = FakeCtx()
    ctx2.talos_egress = (None, True)
    with pytest.raises(H.EgressError):
        H.make_fetcher(session=LiveSession(ctx2))


# ---- servidor local (rota la sesión) ----------------------------------------------------------------------
class _HTTPD(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Rotador:
    """Sitio que ROTA la sesión: cada petición con la sesión vigente la reemplaza por otra y la vieja deja de valer
    (el caso que rompe un traspaso de una sola vez). ``/n`` no valida: cuenta y fija ``n=<orden global>``."""

    def __init__(self):
        self.mu = threading.Lock()
        self.vigente = None
        self.seq = 0
        self.rechazos = 0

    def manejar(self, ruta, cookies):
        if ruta not in ("/entrar", "/n", "/pagina", "/api"):
            return 404, "no existe", []                      # /favicon.ico y demás: fuera de la sesión
        with self.mu:
            self.seq += 1
            if ruta == "/entrar":
                self.vigente = f"s{self.seq}"
                return 200, "ENTRO", [f"sid={self.vigente}; Path=/; HttpOnly"]
            if ruta == "/n":
                return 200, "N", [f"n={self.seq}; Path=/"]
            if cookies.get("sid") != self.vigente:
                self.rechazos += 1
                return 401, "FUERA", []
            self.vigente = f"s{self.seq}"
            return 200, "OK", [f"sid={self.vigente}; Path=/; HttpOnly"]


@contextlib.contextmanager
def _servir(sitio):
    class Mh(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            cookies = {}
            for parte in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = parte.strip().partition("=")
                if k:
                    cookies[k] = v
            st, cuerpo, sc, *extra = sitio.manejar(self.path.split("?", 1)[0], cookies)
            data = f"<html><body>{cuerpo}</body></html>".encode()
            self.send_response(st)
            for v in sc:
                self.send_header("Set-Cookie", v)
            for k, v in (extra[0] if extra else ()):
                self.send_header(k, v)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = _HTTPD(("127.0.0.1", 0), Mh)
    hilo = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    pytest.importorskip(request.param)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    return request.param


def _get(cliente, live):
    hecho = H.make_fetcher("UA-prueba", session=live)
    assert hecho is not None and hecho[0] == cliente
    return hecho[1]


def test_red_real_con_el_doble_renueva_en_los_dos_sentidos(cliente):
    sitio = Rotador()
    with _servir(sitio) as base:
        ctx = FakeCtx()
        live = LiveSession(ctx)
        get = _get(cliente, live)
        assert get(base + "/entrar", "es", 10).status_code == 200
        assert ctx.value("sid") == sitio.vigente               # lo fijado por HTTP ya está en el «navegador»
        for _ in range(3):
            assert get(base + "/api", "es", 10).status_code == 200
            sitio.vigente = "nav-" + sitio.vigente               # el navegador renueva por su lado
            ctx.browser_set("sid", sitio.vigente)
        assert get(base + "/api", "es", 10).status_code == 200 and sitio.rechazos == 0


# ---- Chromium real ------------------------------------------------------------------------------------------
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
    yield ctx
    try:
        ctx.close()
    except Exception:  # noqa: BLE001
        pass


def _abre(page, url):
    r = page.goto(url)
    return r.status if r is not None else None


def test_chromium_sitio_que_rota_la_sesion_en_los_dos_sentidos(cliente, ctx_real):
    """Navegador y HTTP se alternan sobre un sitio que rota la sesión en CADA petición. Con la copia de una sola vez
    (``from_context``) el navegador queda con una sesión muerta tras la primera petición HTTP; con LiveSession las
    seis peticiones entran."""
    sitio = Rotador()
    with _servir(sitio) as base:
        page = ctx_real.new_page()
        assert _abre(page, base + "/entrar") == 200
        # control: el problema existe
        copia = TalosSession.from_context(ctx_real)
        hecho = H.make_fetcher("UA-prueba", session=copia)
        assert hecho[1](base + "/api", "es", 10).status_code == 200
        assert _abre(page, base + "/pagina") == 401             # el navegador sigue con la sesión rotada
        # con la sesión viva
        assert _abre(page, base + "/entrar") == 200
        sitio.rechazos = 0
        with LiveSession(ctx_real) as live:
            get = _get(cliente, live)
            for _ in range(3):
                assert _abre(page, base + "/pagina") == 200     # rota en el navegador → el HTTP la lleva
                assert get(base + "/api", "es", 10).status_code == 200   # rota por HTTP → vuelve al navegador
            assert sitio.rechazos == 0 and live.conflicts == []
            assert live.stats["pushed"] == 3 and live.stats["browser_changes"] == 3
        assert not live.attached


def test_chromium_dos_hilos_trabajan_por_http_mientras_el_dueno_navega(cliente, ctx_real):
    sitio = Rotador()
    with _servir(sitio) as base:
        page = ctx_real.new_page()
        assert _abre(page, base + "/n") == 200
        live = LiveSession(ctx_real)
        get = _get(cliente, live)
        errores: list = []

        def trabajador():
            try:
                for _ in range(15):
                    assert get(base + "/n", "es", 10).status_code == 200
            except BaseException as exc:  # noqa: BLE001
                errores.append(exc)
        hs = [threading.Thread(target=trabajador) for _ in range(2)]
        for h in hs:
            h.start()
        vueltas = 0
        while any(h.is_alive() for h in hs) or vueltas < 3:
            assert _abre(page, base + "/n") == 200               # el navegador renueva n
            live.sync()                                          # y entrega lo de los trabajadores
            vueltas += 1
        for h in hs:
            h.join(30)
        live.sync()
        st = live.stats
        assert errores == [], errores
        assert live.pending == 0 and _identidad(st, live.pending), st
        assert st["http_changes"] == 30 and st["browser_changes"] >= 1
        navegador = {c["name"]: c["value"] for c in ctx_real.cookies()}
        assert navegador["n"] == live.get("n")                  # convergen
        live.close()


def test_chromium_contexto_cerrado_a_mitad_con_trabajadores(cliente, chromium):
    sitio = Rotador()
    with _servir(sitio) as base:
        ctx = chromium.new_context()
        page = ctx.new_page()
        assert _abre(page, base + "/n") == 200
        live = LiveSession(ctx)
        get = _get(cliente, live)
        errores, hechas = [], [0]
        cerrado = threading.Event()

        def trabajador():
            try:
                while not cerrado.is_set() or hechas[0] < 20:
                    assert get(base + "/n", "es", 10).status_code == 200
                    hechas[0] += 1
            except BaseException as exc:  # noqa: BLE001
                errores.append(exc)
        h = threading.Thread(target=trabajador)
        h.start()
        while hechas[0] < 5:
            live.sync()
        ctx.close()                                              # el dueño cierra a mitad
        cerrado.set()
        h.join(30)
        assert errores == [] and not live.attached
        assert live.sync()["attached"] is False                  # sin greenlet.error ni TargetClosedError
        assert live.cookie_header(base + "/n") is not None       # el HTTP sigue con el jar


def test_chromium_crear_desde_otro_hilo_no_toca_el_contexto(ctx_real):
    _r, err = _en_hilo(lambda: LiveSession(ctx_real))
    assert isinstance(err, LiveSessionError)
    ctx_real.add_cookies([{"name": "k", "value": "1", "url": "http://127.0.0.1/"}])
    assert any(c["name"] == "k" for c in ctx_real.cookies())   # el bucle de Playwright sigue sano
    live = LiveSession(ctx_real)
    assert live.is_owner() and _en_hilo(live.is_owner)[0] is False
    live.close()


def test_chromium_guarda_ssrf_heredada_del_contexto(ctx_real):
    """La guarda que ``TalosBrowser`` instala con ``Config.block_private_networks`` (``_instalar_guarda``: ruta en el
    contexto + ``ctx.talos_netguard``) la hereda el HTTP de la sesión viva. (Se instala a mano: un segundo Playwright
    síncrono en el mismo hilo que el de este módulo no arranca.)"""
    from talos.browser import _instalar_guarda
    from talos.netguard import BlockedDestinationError, NetGuard
    sitio = Rotador()
    with _servir(sitio) as base:
        _instalar_guarda(ctx_real, NetGuard(()))
        live = LiveSession(ctx_real)
        assert live.talos_netguard is ctx_real.talos_netguard
        hecho = H.make_fetcher(session=live)
        with pytest.raises(BlockedDestinationError):
            hecho[1](base + "/n", "es", 5)
        live.close()
        assert sitio.seq == 0                                    # nada llegó al servidor interno


class Renovador:
    """Sitio de la carrera del compare-and-set: ``/api`` renueva ``sid`` para el HTTP (``/api-pref``, ``pref``);
    ``/nav``, ``/r302`` (en la redirección) y ``/lento`` (espera a ``puerta``) lo renuevan para el navegador."""

    def __init__(self):
        self.mu = threading.Lock()
        self.seq = 0
        self.puerta = threading.Event()
        self.puerta.set()

    def manejar(self, ruta, cookies):
        if ruta == "/lento":
            self.puerta.wait(10)
        with self.mu:
            self.seq += 1
            n = self.seq
        if ruta == "/entrar":
            return 200, "ENTRO", [f"sid=s{n}; Path=/; HttpOnly", f"pref=p{n}; Path=/"]
        if ruta == "/api":
            return 200, "OK", [f"sid=http{n}; Path=/; HttpOnly"]
        if ruta == "/api-pref":
            return 200, "OK", [f"pref=http{n}; Path=/"]
        if ruta in ("/nav", "/lento"):
            return 200, "NAV", [f"sid=nav{n}; Path=/; HttpOnly"]
        if ruta == "/r302":
            return 302, "", [f"sid=nav{n}; Path=/; HttpOnly"], [("Location", "/fin")]
        if ruta == "/fin":
            return 200, "FIN", []
        return 404, "no existe", []


def _valor_nav(ctx, nombre):
    return next((c["value"] for c in ctx.cookies() if c["name"] == nombre), None)


@contextlib.contextmanager
def _en_la_ventana(live, accion):
    """Gancho de prueba: ``accion`` corre UNA vez entre la lectura del compare-and-set y su escritura."""
    original = live._empujar
    hecho = []

    def empujar(plan, nav):
        if not hecho:
            hecho.append(accion())
        return original(plan, nav)
    live._empujar = empujar
    try:
        yield hecho
    finally:
        del live._empujar


@pytest.mark.parametrize("ruta", ["/nav", "/r302"])
def test_chromium_renovacion_del_navegador_en_la_ventana_vuelve_y_se_cuenta(cliente, ctx_real, ruta):
    """La carrera de verdad: entre la lectura y la escritura de una renovación del HTTP, la página pide ``ruta`` y el
    navegador guarda otro ``sid`` (con ``/r302``, el de la redirección). La escritura lo pisa; la vigía ve su
    Set-Cookie y en la próxima sincronización lo devuelve (gana el navegador). Sin la vigía se perdía en
    silencio (medido: falla con el ``talos`` de antes)."""
    sitio = Renovador()
    with _servir(sitio) as base:
        page = ctx_real.new_page()
        assert _abre(page, base + "/entrar") == 200
        with LiveSession(ctx_real) as live:
            get = _get(cliente, live)

            def accion():
                page.evaluate("u => fetch(u).then(r => r.text())", base + ruta)
                return _valor_nav(ctx_real, "sid")
            with _en_la_ventana(live, accion) as nav:
                assert get(base + "/api", "es", 10).status_code == 200
            assert nav[0].startswith("nav") and _valor_nav(ctx_real, "sid").startswith("http")   # pisada
            live.sync()
            assert _valor_nav(ctx_real, "sid") == nav[0] == live.get("sid")
            st = live.stats
            assert (st["overwritten"], st["repaired"], st["conflicts"], st["pushed"], st["unverified"]) == \
                (1, 1, 1, 0, 0), st
            assert live.conflicts[-1]["detected"] == "after_write" and _identidad(st, live.pending)


def test_chromium_evento_retrasado_por_una_pagina_ocupada_tambien_se_repara(cliente, ctx_real):
    """Con el hilo principal de la página ocupado, el navegador guarda la cookie pero el evento ``response`` llega
    segundos después (medido): la vigía la sigue mirando y repara cuando llega."""
    sitio = Renovador()
    with _servir(sitio) as base:
        page = ctx_real.new_page()
        assert _abre(page, base + "/entrar") == 200
        with LiveSession(ctx_real) as live:
            get = _get(cliente, live)

            def accion():
                sitio.puerta.clear()
                page.evaluate("u => { fetch(u); setTimeout(() => { const t = Date.now(); "
                              "while (Date.now() - t < 3000) {} }, 50); }", base + "/lento")
                time.sleep(0.2)                                   # la página ya está ocupada
                sitio.puerta.set()
                fin = time.time() + 10
                while time.time() < fin and not (_valor_nav(ctx_real, "sid") or "").startswith("nav"):
                    time.sleep(0.02)
                return _valor_nav(ctx_real, "sid")
            with _en_la_ventana(live, accion) as nav:
                assert get(base + "/api", "es", 10).status_code == 200
            assert nav[0].startswith("nav") and _valor_nav(ctx_real, "sid").startswith("http")
            live.sync()
            assert live.stats["overwritten"] == 0                 # el evento aún no llegó
            fin = time.time() + 15
            while time.time() < fin and live.stats["overwritten"] == 0:
                time.sleep(0.1)
                live.sync()
            assert _valor_nav(ctx_real, "sid") == nav[0] == live.get("sid")
            st = live.stats
            assert (st["overwritten"], st["repaired"], st["conflicts"], st["unverified"]) == (1, 1, 1, 0), st
            assert _identidad(st, live.pending)


def test_chromium_document_cookie_en_la_ventana_se_cuenta_sin_verificar(cliente, ctx_real):
    """``document.cookie`` no pasa por la red: si la página escribe ``pref`` (visible a scripts) en la ventana, la
    escritura del HTTP la pisa sin rastro. Talos no lo puede ver, así que esa escritura se cuenta en
    ``unverified`` (nunca en silencio)."""
    sitio = Renovador()
    with _servir(sitio) as base:
        page = ctx_real.new_page()
        assert _abre(page, base + "/entrar") == 200
        with LiveSession(ctx_real) as live:
            get = _get(cliente, live)

            def accion():
                page.evaluate("document.cookie = 'pref=navdoc; path=/'")
                return _valor_nav(ctx_real, "pref")
            with _en_la_ventana(live, accion) as nav:
                assert get(base + "/api-pref", "es", 10).status_code == 200
            assert nav == ["navdoc"] and _valor_nav(ctx_real, "pref").startswith("http")    # se perdió...
            live.sync()
            st = live.stats
            assert (st["unverified"], st["overwritten"], st["pushed"]) == (1, 0, 1), st     # ...y quedó contada


def test_chromium_prestamo_sube_al_almacen_lo_que_renovo_el_http(tmp_path, ctx_real):
    """SessionHost: dentro del préstamo, lo que el HTTP renueva vuelve a ``ls.ctx`` y ``Lease.sync`` (al devolver)
    lo sube al almacén. Control: con la copia ``ls.session`` lo renovado no llega al almacén."""
    from _login_site import Sitio, servir
    from talos.account import SessionHost
    sitio = Sitio()
    with servir(sitio) as base:
        tok = sitio.iniciar()
        host = SessionHost("cuenta", storage_dir=tmp_path, check_url=base + "/panel", login_when="url:/login")
        host.adopt_session([{"name": "sid", "value": tok, "domain": "127.0.0.1", "path": "/", "expires": -1}])

        def renov():
            return {r["name"]: r["value"] for r in host.snapshot().records}.get("renov")
        with host.lease(ctx_real, timeout_s=30) as ls:
            _n, get = H.make_fetcher(session=ls.session)
            assert get(base + "/dato", "es", 10).status_code == 200
            copia = get.session.get("renov")
        assert copia is not None and renov() != copia            # la copia no llegó
        with host.lease(ctx_real, timeout_s=30) as ls, LiveSession(ls.ctx) as live:
            _n, get = H.make_fetcher(session=live)
            assert get(base + "/dato", "es", 10).status_code == 200
            viva = live.get("renov")
        assert viva is not None and renov() == viva
        host.close()
