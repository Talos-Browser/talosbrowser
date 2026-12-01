"""``talos.hostgate.HostGate``: alto compartido por grupo de hosts ante frenos del servidor (caso 07).

Política con reloj falso (sin dormir); carreras con hilos y procesos reales y un servidor local (127.0.0.1, puerto
libre) que responde 403/429 por ráfaga. Cada prueba nombra la carrera que cubre."""
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talos import hostgate as hg
from talos import httpflow
from talos.config import Config
from talos.hostgate import HostBlocked, HostGate, registrable_domain

RAIZ = Path(__file__).resolve().parents[1]
HIJO = Path(__file__).resolve().parent / "_hostgate_child.py"
URL = "https://app.portal.example/consulta?id=1"


class Reloj:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def avanzar(self, s: float) -> None:
        self.t += s


def _gate(reloj=None, **kw) -> HostGate:
    kw.setdefault("jitter_s", 0.0)
    return HostGate(clock=reloj or Reloj(), **kw)


def _en_hilo(fn):
    """Corre ``fn`` en OTRO hilo (otro dueño de prueba) y devuelve su resultado o su excepción."""
    caja = {}

    def correr():
        try:
            caja["r"] = fn()
        except BaseException as exc:  # noqa: BLE001
            caja["e"] = exc
    h = threading.Thread(target=correr)
    h.start()
    # Sin join(): con threading.get_ident parchado, current_thread() del principal es este hilo mientras vive y
    # join() lanza «cannot join current thread» (pasaba con la máquina cargada).
    fin = time.monotonic() + 10
    while h.is_alive() and time.monotonic() < fin:
        time.sleep(0.005)
    return caja.get("e", caja.get("r"))


# ---- agrupación -------------------------------------------------------------------------------------------
def test_agrupa_por_dominio_registrable_groups_y_group_by():
    assert registrable_domain("https://a.b.portal.example:443/x?y=1") == "portal.example"
    assert registrable_domain("https://login.idp.ejemplo.com/") == "ejemplo.com"
    assert registrable_domain("http://www.ejemplo.co.uk") == "ejemplo.co.uk"
    assert registrable_domain("http://127.0.0.1:8123/a") == "127.0.0.1"
    assert registrable_domain("http://[::1]:8000/") == "::1"
    assert registrable_domain("localhost") == "localhost"
    g = _gate(groups={"login.idp.com": "portal-x"})
    assert g.group_of("https://login.idp.com/sso") == "portal-x"
    assert g.group_of("https://a.login.idp.com/") == "portal-x"
    assert g.group_of("https://otro.idp.com/") == "idp.com"
    assert g.group_of(URL, "manual") == "manual"
    # Dos hosts del mismo portal comparten el castigo (el WAF cuenta por IP, no por host).
    g.report("https://app.portal.example/a", 429)
    assert g.blocked_until("https://estaticos.portal.example/x.js") is not None
    g2 = _gate(group_by=lambda u: "todo")
    g2.report("https://uno.com/", 429)
    assert g2.blocked_until("https://dos.org/") is not None


# ---- política -----------------------------------------------------------------------------------------------
def test_politica_base_escala_x15_tope_60_y_vuelve_a_la_base_tras_la_calma():
    r = Reloj()
    g = _gate(r)
    esperas = []
    for _ in range(7):
        assert g.report(URL, 429)
        esperas.append(round(g.blocked_until(URL) - r(), 3))
        r.avanzar(esperas[-1])                        # se esperó el alto entero…
        assert g.wait(URL, timeout=0) == 0            # …pasa la prueba (half-open)
        r.avanzar(0.5)                                # y su respuesta vuelve a ser un freno
    assert esperas == [10.0, 15.0, 22.5, 33.75, 50.625, 60.0, 60.0]
    r.avanzar(121)                                    # 120 s de calma → vuelve a la base
    g.report(URL, 429)
    assert g.blocked_until(URL) - r() == pytest.approx(10.0)


def test_respuesta_en_vuelo_alarga_el_alto_sin_escalar():
    """Carrera: N peticiones salieron antes del freno y vuelven todas con 403/429. No escalan el alto."""
    r = Reloj()
    g = _gate(r)
    g.report(URL, 429, sent_at=r() - 1)
    for _ in range(20):
        r.avanzar(0.05)
        g.report(URL, 429, sent_at=r() - 1)
    assert g.blocked_until(URL) - r() == pytest.approx(10.0)       # alargado desde la última, nivel base
    r.avanzar(10)
    g.report(URL, 429, sent_at=r() - 11)              # salió ANTES de que terminara el alto: tampoco escala
    assert g.blocked_until(URL) - r() == pytest.approx(10.0)


def test_retry_after_en_segundos_en_fecha_http_y_con_tope():
    r = Reloj(1_700_000_000.0)
    g = _gate(r, retry_after_max_s=120)
    g.report(URL, 503, {"Retry-After": "7"})
    assert g.blocked_until(URL) - r() == pytest.approx(7.0)
    g2 = _gate(r)
    g2.report(URL, 429, {"retry-after": formatdate(r() + 42, usegmt=True)})
    assert g2.blocked_until(URL) - r() == pytest.approx(42.0, abs=1.0)
    g3 = _gate(r, retry_after_max_s=120)
    g3.report(URL, 429, {"Retry-After": "86400"})        # un día: se acota
    assert g3.blocked_until(URL) - r() == pytest.approx(120.0)
    g4 = _gate(r)
    g4.report(URL, 429, {"Retry-After": formatdate(r() - 60, usegmt=True)})   # fecha pasada: 0 s, pero con prueba
    assert g4.blocked_until(URL) is None
    assert g4.wait(URL, timeout=0) == 0 and g4.stats["probes"] == 1


@pytest.mark.parametrize("caso, esperado", [
    ("403 suelto", False), ("403 + Retry-After", True), ("403 tras éxito", True), ("403 WAF", True),
    ("403 ráfaga", True), ("403 always", True), ("403 never", False), ("429", True), ("503", True),
    ("404", False), ("500", False),
])
def test_que_cuenta_como_freno(caso, esperado):
    g = _gate(forbidden="always" if caso == "403 always" else "never" if caso == "403 never" else "heuristic")
    if caso == "403 + Retry-After":
        es = g.report(URL, 403, {"Retry-After": "3"})
    elif caso == "403 tras éxito":
        g.report(URL, 200)
        es = g.report(URL.replace("id=1", "id=2"), 403)          # misma ruta, otra consulta
    elif caso == "403 WAF":
        es = g.report(URL, 403, body="<title>Attention Required! | Cloudflare</title>")
    elif caso == "403 ráfaga":
        g.report("https://app.portal.example/a.js", 403)
        g.report("https://app.portal.example/b.css", 403)
        es = g.report("https://app.portal.example/c", 403)
    elif caso[:3].isdigit() and caso not in ("403 always", "403 never", "403 suelto"):
        es = g.report(URL, int(caso))
    else:
        es = g.report(URL, 403)
    assert es is esperado
    assert (g.blocked_until(URL) is not None) is esperado


# ---- half-open: una sola petición de prueba ---------------------------------------------------------------
def test_half_open_una_sola_prueba_y_luego_abre():
    r = Reloj()
    g = _gate(r)
    g.report(URL, 429)
    assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked)    # durante el alto nadie sale
    r.avanzar(10)
    assert g.wait(URL, timeout=0) == 0 and g.stats["probes"] == 1               # yo tomo la prueba
    otro = _en_hilo(lambda: g.wait(URL, timeout=0))
    assert isinstance(otro, HostBlocked) and otro.until == pytest.approx(r() + 30)   # los demás esperan su resultado
    g.report(URL, 200)                                                         # la prueba pasó → abre
    assert _en_hilo(lambda: g.wait(URL, timeout=0)) == 0
    assert g.stats["probes"] == 1


def test_prueba_que_vuelve_con_freno_da_un_alto_mayor():
    r = Reloj()
    g = _gate(r)
    g.report(URL, 429)
    r.avanzar(10)
    g.wait(URL, timeout=0)
    r.avanzar(0.2)
    g.report(URL, 403, sent_at=r() - 0.2)          # 403 en la URL que ya frenó: cuenta (y escala: salió tras esperar)
    assert g.blocked_until(URL) - r() == pytest.approx(15.0)


@pytest.mark.parametrize("status, forbidden", [(404, "heuristic"), (500, "heuristic"), (403, "never")])
def test_prueba_que_vuelve_sin_freno_aunque_no_sea_200_abre_ya(status, forbidden):
    """La prueba vuelve con 404/500 (o un 403 que no frena): el servidor atiende. No la cerraba (solo un < 400) y los
    demás esperaban ``probe_timeout_s`` (30 s) como si la prueba no hubiera informado. No cuenta como dato limpio."""
    r = Reloj()
    g = _gate(r, forbidden=forbidden)
    g.report(URL, 429)
    r.avanzar(10)
    assert g.wait(URL, timeout=0) == 0 and g.stats["probes"] == 1               # yo tomo la prueba
    eventos: list = []
    assert g.report(URL, status, sink=eventos) is False                        # no es freno…
    assert _en_hilo(lambda: g.wait(URL, timeout=0)) == 0                       # …y los demás salen ya
    assert g.stats["probes"] == 1 and eventos == []                            # sin evento «ok» (no supera un freno)
    assert hg._clave_url(URL) not in g._ok                                     # ni «funcionó hace poco»


def test_prueba_sin_respuesta_vence_y_la_toma_otro_hilo():
    r = Reloj()
    g = _gate(r, probe_timeout_s=5)
    g.report(URL, 429)
    r.avanzar(10)
    g.wait(URL, timeout=0)                          # la tomo y "muero" (mi petición lanzó, nunca informo)
    assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked)
    r.avanzar(5)
    assert _en_hilo(lambda: g.wait(URL, timeout=0)) == 0 and g.stats["probes"] == 2


def test_exito_durante_el_alto_o_de_un_subrecurso_no_abre():
    r = Reloj()
    g = _gate(r)
    g.report(URL, 429)
    g.report(URL, 200)                               # venía de antes: durante el alto no abre
    assert g.blocked_until(URL) is not None
    r.avanzar(10)
    g.report("https://app.portal.example/logo.png", 200, resource_type="image", via="browser")   # pudo ser caché
    assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked) is False   # half-open: la prueba pasa…
    assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked)           # …y solo una
    g.report(URL, 200, resource_type="document", via="browser")
    assert _en_hilo(lambda: g.wait(URL, timeout=0)) == 0


def test_la_prueba_no_la_hereda_un_hilo_nuevo_con_el_mismo_ident(monkeypatch):
    """Linux reutiliza ``threading.get_ident()`` al terminar un hilo: la prueba es de UN hilo, no de su número."""
    r = Reloj()
    g = _gate(r)
    g.report(URL, 429)
    r.avanzar(10)
    monkeypatch.setattr(threading, "get_ident", lambda: 4242)
    assert _en_hilo(lambda: g.wait(URL, timeout=0)) == 0                       # la prueba la toma el hilo A
    assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked)   # el hilo B, mismo ident, no la hereda


def test_timeout_falla_rapido_sin_dormir_y_dice_cuanto_falta():
    g = HostGate(jitter_s=0.0, max_wait_s=2.0)
    g.report(URL, 429)
    t0 = time.monotonic()
    with pytest.raises(HostBlocked) as e:
        g.wait(URL)
    assert time.monotonic() - t0 < 0.5                # se sabe que no alcanza: no espera en vano
    assert e.value.group == "portal.example" and e.value.status == 429
    assert 9.0 < e.value.retry_after_s <= 10.0
    assert "consulta" not in str(e.value) and "id=1" not in str(e.value)   # sin URL (puede llevar datos)


def test_jitter_solo_suma():
    import random
    r = Reloj()
    for semilla in range(20):
        g = HostGate(clock=r, jitter_s=2.0, rng=random.Random(semilla))
        g.report(URL, 429)
        assert 10.0 <= g.blocked_until(URL) - r() <= 12.0


def test_hold_manual_blocked_until_y_release():
    r = Reloj()
    g = _gate(r)
    assert g.blocked_until(URL) is None
    hasta = g.hold(URL, 30, reason="mantenimiento")
    assert hasta == pytest.approx(r() + 30) and g.blocked_until(URL) == hasta
    assert g.hold(URL, 5) == hasta                    # uno más corto no acorta el vigente
    g.release(URL)
    assert g.blocked_until(URL) is None
    assert g.wait(URL, timeout=0) == 0 and g.stats["probes"] == 1     # release no abre de golpe: reanuda con prueba


# ---- navegador: el manejador solo registra -----------------------------------------------------------------
class _Req:
    def __init__(self, rtype, start_ms=0):
        self.resource_type = rtype
        self.timing = {"startTime": start_ms}


class _Resp:
    def __init__(self, url, status, rtype, headers=None):
        self.url, self.status, self.request, self.headers = url, status, _Req(rtype, time.time() * 1000), headers or {}


def test_listener_registra_sin_dormir_y_distingue_datos_de_adorno():
    g = HostGate(jitter_s=0.0, forbidden="always")
    ev = []
    on = g.listener(sink=ev)
    t0 = time.monotonic()
    on(_Resp("https://app.portal.example/logo.png", 403, "image"))
    on(_Resp("https://app.portal.example/api/datos", 403, "xhr"))
    on(_Resp("https://app.portal.example/x", 200, "document"))
    on(object())                                       # una respuesta rara no rompe el navegador
    assert time.monotonic() - t0 < 0.2
    frenos = [e for e in ev if e["kind"] == "brake"]
    assert [e["data_resource"] for e in frenos] == [False, True]
    assert g.blocked_until(URL) is not None


# ---- RunResult: RN-02 --------------------------------------------------------------------------------------
class _R:
    def __init__(self, ok=True, outcome=None):
        self.ok, self.error, self.meta = ok, None, ({"submit_outcome": outcome} if outcome else {})
        self.blocked = self.retry_after_s = None


def _ev(kind, t, **kw):
    base = {"kind": kind, "t": t, "group": "portal.example", "status": 403, "until": time.time() + 5, "via": "browser"}
    base.update(kw)
    return base


def test_aplicar_un_freno_de_datos_nunca_es_exito():
    r = hg.aplicar(_R(), [_ev("brake", 1, data_resource=True, resource_type="xhr")])
    assert r.ok is False and r.blocked["data_resource"] is True and 4 < r.retry_after_s <= 5
    assert "no leer como vacío" in r.error and r.meta["host_gate"]["count"] == 1


def test_aplicar_freno_de_adorno_no_invalida_el_dato():
    r = hg.aplicar(_R(), [_ev("brake", 1, data_resource=False, resource_type="image")])
    assert r.ok is True and r.blocked["data_resource"] is False and r.error is None


def test_aplicar_freno_http_superado_por_el_navegador_no_invalida():
    ev = [_ev("brake", 1, data_resource=True, via="http", key="k"),
          _ev("ok", 2, via="browser", resource_type="document")]
    assert hg.aplicar(_R(), ev).ok is True
    ev_previo = [_ev("ok", 0, via="browser", resource_type="document"), _ev("brake", 1, data_resource=True, via="http")]
    assert hg.aplicar(_R(), ev_previo).ok is False
    assert hg.aplicar(_R(), [_ev("timeout", 1, data_resource=True, via="gate")]).ok is False


def test_aplicar_no_toca_un_envio_ya_confirmado():
    r = hg.aplicar(_R(outcome="committed"), [_ev("brake", 1, data_resource=True)])
    assert r.ok is True and r.blocked is not None


# ---- apagado = idéntico ------------------------------------------------------------------------------------
def test_apagado_es_identico():
    assert Config().host_gate is False and hg.from_config(Config()) is None
    assert hg.current() is None
    with hg.activar(Config()) as ev:
        assert ev is None and hg.current() is None
    r = _R()
    assert hg.aplicar(r, None) is r and r.blocked is None and r.ok is True

    class Ctx:
        llamadas = 0

        def on(self, *a):
            Ctx.llamadas += 1
    assert hg.instalar(Ctx(), Config()) is None and Ctx.llamadas == 0
    # httpflow.send sin alto: cada salto sale tal cual, también tras un 429 (nadie espera).
    llamadas = []

    class Resp:
        status_code, headers, text = 429, {"Retry-After": "60"}, ""

    def one(m, u, h, b, t):
        llamadas.append((m, u, dict(h), b, t))
        return Resp()
    t0 = time.monotonic()
    for _ in range(3):
        httpflow.send(one, None, "GET", URL, headers={"X": "1"}, timeout=3.0)
    assert time.monotonic() - t0 < 0.5
    assert llamadas == [("GET", URL, {"X": "1"}, None, 3.0)] * 3


def test_from_config_true_ruta_e_instancia(tmp_path):
    assert hg.from_config(Config(host_gate=True)) is HostGate.shared()
    propio = HostGate()
    assert hg.from_config(Config(host_gate=propio)) is propio
    compartido = hg.from_config(Config(host_gate=str(tmp_path / "alto.json")))
    assert compartido.shared_file == tmp_path / "alto.json"
    with pytest.raises(TypeError):
        hg.from_config(Config(host_gate=3))


def test_gancho_de_httpflow_espera_antes_e_informa_despues():
    g = HostGate(jitter_s=0.0, max_wait_s=0.0)

    class Resp:
        def __init__(self, s):
            self.status_code, self.headers, self.text = s, {}, ""
    salidas = []

    def one(m, u, h, b, t):
        salidas.append(u)
        return Resp(429 if len(salidas) == 1 else 200)
    with hg.use(g) as ev:
        assert httpflow.send(one, None, "GET", URL).status_code == 429
        with pytest.raises(HostBlocked):
            httpflow.send(one, None, "GET", URL)       # el segundo salto NO sale durante el alto
    assert salidas == [URL] and ev.frenos == 2 and [e["kind"] for e in ev] == ["brake", "timeout"]
    assert hg.current() is None


# ---- hilos reales ------------------------------------------------------------------------------------------
def test_estampida_al_reanudar_solo_pasa_uno():
    """Carrera: 8 hilos esperan el mismo alto; al vencer solo sale la prueba, los demás tras su resultado."""
    g = HostGate(jitter_s=0.0, poll_s=0.02)
    g.hold(URL, 0.6)
    salidas, lock = [], threading.Lock()

    def trabajador():
        g.wait(URL)
        with lock:
            salidas.append(time.monotonic())
            soy_prueba = len(salidas) == 1
        if soy_prueba:
            time.sleep(0.5)                            # la petición de prueba tarda
            g.report(URL, 200)
    hilos = [threading.Thread(target=trabajador) for _ in range(8)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(15)
    assert len(salidas) == 8 and g.stats["probes"] == 1
    salidas.sort()
    assert salidas[1] - salidas[0] >= 0.45, salidas[:3]     # nadie salió con la prueba en curso


class _Waf:
    """WAF de mentira por "IP": más de ``limite`` peticiones en ``ventana`` s → ``estado`` durante ``castigo`` s; cada
    petición durante el castigo lo RENUEVA (lo peor del caso 07)."""

    def __init__(self, limite=6, ventana=0.5, castigo=0.4, estado=403, retry_after=None):
        self.limite, self.ventana, self.castigo, self.estado, self.retry_after = limite, ventana, castigo, estado, \
            retry_after
        self.hasta = 0.0
        self.recientes = []
        self.log = []
        self.lock = threading.Lock()

    def decidir(self):
        ahora = time.monotonic()
        with self.lock:
            if ahora < self.hasta:
                self.hasta = ahora + self.castigo
                self.log.append((ahora, self.estado, True))
                return self.estado
            self.recientes = [t for t in self.recientes if t > ahora - self.ventana] + [ahora]
            if len(self.recientes) > self.limite:
                self.hasta = ahora + self.castigo
                self.log.append((ahora, self.estado, False))
                return self.estado
            self.log.append((ahora, 200, False))
            return 200


@contextmanager
def _servidor(decidir):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            estado, cabeceras = decidir(self.path)
            cuerpo = (b"ok" if estado == 200 else b"bloqueado")
            self.send_response(estado)
            for k, v in cabeceras.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)


def _rafaga(base, gate, hilos=4, exitos=3, intentos=40):
    from talos.http import close_pool, make_fetcher
    ok = []

    def trabajador(i):
        try:
            with hg.use(gate):
                _, get = make_fetcher()
                n = 0
                for _ in range(intentos):
                    if get(f"{base}/item/{i}", timeout=5).status_code == 200:
                        n += 1
                        if n >= exitos:
                            break
                ok.append(n)
        finally:
            close_pool()
    hs = [threading.Thread(target=trabajador, args=(i,)) for i in range(hilos)]
    for h in hs:
        h.start()
    for h in hs:
        h.join(60)
    return ok


def test_rafaga_403_varios_hilos_por_http_no_renueva_la_ventana():
    """Carrera: 4 hilos HTTP contra un WAF que renueva el castigo con cada petición. Sin alto, los hilos lo renuevan
    sin fin; con el alto compartido, casi nada sale durante el castigo y todos terminan."""
    waf = _Waf()
    with _servidor(lambda p: (waf.decidir(), {})) as base:
        sin = _rafaga(base, None)
    en_castigo_sin = sum(1 for _, _, durante in waf.log if durante)
    waf2 = _Waf()
    gate = HostGate(base_s=0.6, max_s=2.0, jitter_s=0.1, forbidden="always", poll_s=0.02)
    with _servidor(lambda p: (waf2.decidir(), {})) as base:
        t0 = time.monotonic()
        con = _rafaga(base, gate)
        dur = time.monotonic() - t0
    en_castigo_con = sum(1 for _, _, durante in waf2.log if durante)
    print(f"\n[hostgate ráfaga] sin alto: {len(waf.log)} peticiones, {en_castigo_sin} durante el castigo, "
          f"éxitos {sin}; con alto: {len(waf2.log)} peticiones, {en_castigo_con} durante el castigo, éxitos {con}, "
          f"{dur:.1f} s, stats {gate.stats}")
    assert con == [3, 3, 3, 3]                                    # con el alto, todos obtienen su dato
    assert en_castigo_con <= 10                                   # solo lo que ya estaba en vuelo (≤ 3 por freno)
    assert en_castigo_sin > 3 * en_castigo_con


def test_prueba_http_que_vuelve_404_no_deja_a_los_demas_esperando_el_plazo_de_la_prueba():
    """Por HTTP real: un 429 con ``Retry-After: 1`` y luego el servidor responde 404 a todo (la URL ya no existe). La
    prueba vuelve con 404 y los otros 3 hilos salen tras ella; antes esperaban ``probe_timeout_s`` (30 s)."""
    from talos.http import close_pool, make_fetcher
    estado = {"n": 0}
    mu = threading.Lock()

    def decidir(p):
        with mu:
            estado["n"] += 1
            return (429, {"Retry-After": "1"}) if estado["n"] == 1 else (404, {})
    gate = HostGate(jitter_s=0.0, poll_s=0.02)
    codigos, errores = [], []
    with _servidor(decidir) as base:
        with hg.use(gate):
            _, get = make_fetcher()
            assert get(base + "/a").status_code == 429
            close_pool()

        def trabajador(i):
            try:
                with hg.use(gate):
                    _, g = make_fetcher()
                    codigos.append(g(f"{base}/x{i}", timeout=5).status_code)
            except BaseException as exc:  # noqa: BLE001
                errores.append(repr(exc))
            finally:
                close_pool()
        t0 = time.monotonic()
        hs = [threading.Thread(target=trabajador, args=(i,)) for i in range(4)]
        for h in hs:
            h.start()
        for h in hs:
            h.join(20)
        dur = time.monotonic() - t0
    assert not errores and codigos == [404] * 4, (codigos, errores)
    assert gate.stats["probes"] == 1
    assert dur < 10, dur                                         # ~1 s del Retry-After; antes, ≥ 30 s


def test_retry_after_por_http_en_segundos_y_en_fecha():
    from talos.http import close_pool, make_fetcher
    for forma in ("segundos", "fecha"):
        estado = {"n": 0}

        def decidir(p):
            estado["n"] += 1
            if estado["n"] == 1:
                return 429, {"Retry-After": "1" if forma == "segundos" else formatdate(time.time() + 2, usegmt=True)}
            return 200, {}
        gate = HostGate(jitter_s=0.0, poll_s=0.02)
        with _servidor(decidir) as base:
            try:
                with hg.use(gate):
                    _, get = make_fetcher()
                    assert get(base + "/a").status_code == 429
                    t0 = time.monotonic()
                    assert get(base + "/b").status_code == 200
                    esperado = time.monotonic() - t0
            finally:
                close_pool()
        assert (0.8 <= esperado <= 3.0) if forma == "segundos" else (0.9 <= esperado <= 3.5), (forma, esperado)
        assert gate.stats["probes"] == 1


# ---- archivo compartido y procesos ------------------------------------------------------------------------
def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(RAIZ) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _hijo(*args):
    return subprocess.Popen([sys.executable, str(HIJO), *map(str, args)], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=_env(), cwd=str(RAIZ))


def _linea(p, plazo=60):
    """Siguiente línea del hijo (con plazo: un hijo colgado no cuelga la prueba)."""
    caja = {}
    h = threading.Thread(target=lambda: caja.setdefault("l", p.stdout.readline()))
    h.start()
    h.join(plazo)
    if "l" not in caja:
        p.kill()
        raise AssertionError("el hijo no respondió")
    return caja["l"].strip()


def test_lectores_sin_bloqueo_nunca_ven_un_json_a_medias(tmp_path):
    """Carrera: un escritor publica sin parar mientras 3 hilos leen sin bloqueo (en Windows, ``os.replace`` choca
    con un lector que tiene el destino abierto: el escritor reintenta)."""
    archivo = tmp_path / "alto.json"
    g = HostGate(shared_file=archivo, jitter_s=0.0)
    lector = hg._Archivo(archivo)
    g.report("https://g0.com/", 429)
    fin = time.monotonic() + 1.5
    malos, lecturas = [], [0]

    def leer():
        while time.monotonic() < fin:
            estado = lector.leer()
            lecturas[0] += 1
            if estado is not None and "g0.com" not in estado:
                malos.append(estado)
    hs = [threading.Thread(target=leer) for _ in range(3)]
    for h in hs:
        h.start()
    n = 0
    while time.monotonic() < fin:
        n += 1
        g.report(f"https://g{n % 50 + 1}.com/", 429)
    for h in hs:
        h.join(10)
    print(f"\n[hostgate archivo] {n} escrituras y {lecturas[0]} lecturas sin bloqueo en 1,5 s, 0 a medias")
    assert not malos and not lector._avisado and n > 20 and lecturas[0] > 100, (n, lecturas)


def test_dos_procesos_comparten_el_alto(tmp_path):
    archivo = tmp_path / "alto.json"
    p = _hijo("brake", archivo, URL, 4)
    assert _linea(p).startswith("hecho")
    assert p.wait(30) == 0
    g = HostGate(shared_file=archivo, jitter_s=0.0, poll_s=0.02)       # otra instancia, otro proceso
    hasta = g.blocked_until(URL)
    assert hasta is not None
    restante = hasta - time.time()
    t0 = time.monotonic()
    g.wait(URL)
    assert time.monotonic() - t0 >= restante - 0.1, restante
    assert time.time() >= hasta and g.stats["probes"] == 1


def test_estampida_entre_procesos_una_sola_prueba(tmp_path):
    archivo = tmp_path / "alto.json"
    g = HostGate(shared_file=archivo, jitter_s=0.0)
    g.hold(URL, 120)
    hijos = [_hijo("wait_probe", archivo, URL, 1.5) for _ in range(3)]
    try:
        for p in hijos:
            assert _linea(p) == "listo"
        time.sleep(0.8)                                 # todos dentro de wait()
        g.release(URL)
        salidas = [_linea(p, 90).split() for p in hijos]
    finally:
        for p in hijos:
            try:
                p.wait(30)
            except subprocess.TimeoutExpired:
                p.kill()
    pruebas = [float(t) for k, t in salidas if k == "prueba"]
    pasan = [float(t) for k, t in salidas if k == "pasa"]
    assert len(pruebas) == 1 and len(pasan) == 2, salidas
    assert min(pasan) - pruebas[0] >= 1.2, salidas         # nadie salió mientras la prueba estaba en curso


def test_proceso_que_muere_con_el_bloqueo_tomado_no_traba_a_nadie(tmp_path):
    archivo = tmp_path / "alto.json"
    p = _hijo("lock_and_hang", archivo)
    try:
        assert _linea(p) == "tomado"
        g = HostGate(shared_file=archivo, jitter_s=0.0)
        t0 = time.monotonic()
        assert g.report(URL, 429, blocking=False) is True     # el manejador del navegador no espera el bloqueo…
        assert time.monotonic() - t0 < 0.2
        assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked)   # …y el proceso ya obedece
        assert g._pendientes
    finally:
        p.kill()                                          # muere con el bloqueo tomado
        p.wait(30)
    t1 = time.monotonic()
    g.hold("https://otro.com/", 1)                         # publica (y vacía lo pendiente) en cuanto el SO suelta
    assert time.monotonic() - t1 < 5.0 and not g._pendientes
    otro = HostGate(shared_file=archivo)
    assert otro.blocked_until(URL) is not None and otro.blocked_until("https://otro.com/") is not None


def test_proceso_que_muere_con_la_prueba_tomada(tmp_path):
    archivo = tmp_path / "alto.json"
    g = HostGate(shared_file=archivo, jitter_s=0.0, poll_s=0.02)
    g.hold(URL, 120)
    p = _hijo("probe_and_die", archivo, URL)
    try:
        assert _linea(p) == "listo"
        time.sleep(0.5)
        g.release(URL)
        assert _linea(p, 60).startswith("prueba")
    finally:
        p.wait(30)
    t0 = time.monotonic()
    g.wait(URL)                                            # espera a que venza la prueba del muerto (1,5 s)…
    w = time.monotonic() - t0
    assert 0.5 <= w <= 10.0 and g.stats["probes"] == 1, w  # …y entonces la toma este proceso


def test_listener_en_rafaga_con_archivo_no_escribe_por_cada_403(tmp_path):
    """Una ráfaga de 403 de subrecursos con el alto ya publicado no escribe el archivo por cada una dentro del
    manejador del navegador: quedan pendientes y el siguiente wait() las publica en UNA escritura."""
    g = HostGate(shared_file=tmp_path / "alto.json", jitter_s=0.0)
    arch = hg._Archivo(tmp_path / "alto.json")
    g.report(URL, 429)
    assert arch.leer_seq()[0] == 1
    on = g.listener(sink=[])
    t0 = time.perf_counter()
    for i in range(30):
        on(_Resp(f"https://app.portal.example/r{i}.js", 403, "script"))
    dur = time.perf_counter() - t0
    assert arch.leer_seq()[0] == 1 and len(g._pendientes) == 30 and g.stats["brakes"] == 31
    g.wait("https://otro-sitio.com/")                    # cualquier wait publica lo pendiente
    seq, grupos = arch.leer_seq()
    assert seq == 2 and not g._pendientes and grupos["portal.example"].until >= time.time() + 9
    print(f"\n[hostgate manejador] 30 frenos en ráfaga: {dur * 1000:.1f} ms en el manejador, 1 escritura después")
    assert dur < 0.5
