"""Candados, cuentas compartidas y freno por host: reproducciones de carreras.

Cada prueba nombra la carrera que cubre y falla sin su arreglo (dicho en el commit). Reloj falso y archivos en
``tmp_path``: sin servidores, sin navegador y sin dormir."""
import os
import threading
import time

import pytest

from talos import submitledger as sl
from talos.hostgate import HostBlocked, HostGate
from talos.profilelock import COLA_DIR, FairQueue
from talos.submitledger import SubmitLedger

URL = "https://app.portal.example/consulta?id=1"


class Reloj:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def avanzar(self, s: float) -> None:
        self.t += s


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
    h.join(10)
    return caja.get("e", caja.get("r"))


# ---- hostgate: un éxito que salió ANTES de que terminara el alto no es la prueba del half-open ----------------
def test_exito_tardio_de_peticion_enviada_durante_el_alto_no_abre_sin_prueba():
    """Carrera «estampida por un éxito viejo»: una petición en vuelo (o que no pasó por el alto) salió ANTES de que
    terminara el alto y su 200 llega DESPUÉS. No dice nada del servidor de ahora: el alto sigue en half-open y pasa
    UNA petición de prueba; los demás esperan su resultado (docs/GUIA.md, «Freno del servidor»)."""
    r = Reloj()
    g = HostGate(clock=r, jitter_s=0.0)
    g.report(URL, 429)                                # alto de 10 s
    enviada = r() + 2                                 # salió a los 2 s (en vuelo, sin pasar por el alto)
    r.avanzar(12)
    g.report(URL, 200, sent_at=enviada)               # su respuesta llega cuando el alto ya venció
    assert g.wait(URL, timeout=0) == 0 and g.stats["probes"] == 1     # este hilo toma la prueba…
    assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked)   # …y los demás la esperan
    g.report(URL, 200, sent_at=r())                   # la prueba (salió tras el alto) pasa → abre
    assert _en_hilo(lambda: g.wait(URL, timeout=0)) == 0


def test_exito_tardio_diferido_con_archivo_tampoco_abre(tmp_path):
    """Lo mismo cuando el aviso queda pendiente (bloqueo del archivo ocupado, manejador del navegador) y lo publica
    el siguiente ``wait``: el aviso guarda cuándo salió la petición."""
    r = Reloj(time.time())
    g = HostGate(clock=r, jitter_s=0.0, shared_file=tmp_path / "gate.json")
    g.report(URL, 429)
    enviada = r() + 2
    r.avanzar(12)
    with g._archivo.bloqueo(True) as tomado:          # otro proceso tiene el bloqueo: el éxito quedaba pendiente
        assert tomado
        g.report(URL, 200, resource_type="document", via="browser", sent_at=enviada, blocking=False)
    # Un aviso ya diferido (de antes de que su caché viera el alto) también lleva cuándo salió su petición.
    g._pendientes.append(("ok", g.group_of(URL), r(), enviada))
    assert g.wait(URL, timeout=0) == 0 and g.stats["probes"] == 1
    assert not g._pendientes
    assert isinstance(_en_hilo(lambda: g.wait(URL, timeout=0)), HostBlocked)


def test_prueba_con_reloj_del_navegador_unos_ms_atrasado_si_abre():
    """La prueba sale justo al vencer el alto y su ``startTime`` lo da el reloj de Chromium, que puede ir unos ms
    detrás de ``time.time()``: no debe parecer «de antes» (si no, los demás esperarían ``probe_timeout_s``)."""
    r = Reloj()
    g = HostGate(clock=r, jitter_s=0.0)
    g.report(URL, 429)
    r.avanzar(10)
    assert g.wait(URL, timeout=0) == 0 and g.stats["probes"] == 1
    g.report(URL, 200, resource_type="document", via="browser", sent_at=r() - 0.02)
    assert _en_hilo(lambda: g.wait(URL, timeout=0)) == 0 and g.stats["probes"] == 1


def test_exito_sin_sent_at_o_tras_el_alto_sigue_abriendo():
    """Sin ``sent_at`` (no se sabe cuándo salió) se conserva lo de antes: un éxito tras el alto abre."""
    r = Reloj()
    g = HostGate(clock=r, jitter_s=0.0)
    g.report(URL, 429)
    r.avanzar(10)
    g.report(URL, 200)
    assert g.wait(URL, timeout=0) == 0 and g.stats["probes"] == 0


# ---- FairQueue: el turno recién creado (aún sin marca ni candado) no se barre como muerto ---------------------
def test_turno_recien_creado_sin_marca_cuenta_y_no_se_borra(tmp_path):
    """Carrera «el turno nuevo barrido»: entre crear su archivo (``O_EXCL``) y tomar su candado, el turno de OTRO
    proceso está vacío y sin candado. Quien mira la cola en ese instante lo tomaba por muerto: lo borraba (POSIX) o
    no lo contaba (Windows), y el que había llegado antes perdía su lugar en la cola."""
    d = tmp_path / COLA_DIR
    d.mkdir()
    ajeno = d / f"{1:020d}-999999-1-abcdef"          # llegó antes (nombre menor), de otro pid, aún vacío
    ajeno.write_bytes(b"")
    cola = FairQueue(tmp_path)
    try:
        assert cola.ahead() == 1
        assert ajeno.exists()
    finally:
        cola.close()


def test_turno_vacio_viejo_si_se_barre(tmp_path):
    """El que murió entre crear el archivo y escribir su marca sí se barre (por la edad del archivo)."""
    d = tmp_path / COLA_DIR
    d.mkdir()
    muerto = d / f"{1:020d}-999999-1-abcdef"
    muerto.write_bytes(b"")
    viejo = time.time() - 60
    os.utime(muerto, (viejo, viejo))
    cola = FairQueue(tmp_path)
    try:
        assert cola.ahead() == 0
        assert not muerto.exists()
    finally:
        cola.close()


# ---- SubmitLedger: sin el candado del SO no se reescribe el archivo entero ------------------------------------
def test_set_sin_candado_del_so_no_revierte_el_claim_de_otro_proceso(tmp_path, monkeypatch):
    """Carrera «la marca perdida»: en Windows ``msvcrt.locking(LK_LOCK)`` se rinde tras ~10 s y ``_set`` seguía SIN
    candado entre procesos. ``_set`` reescribe el archivo ENTERO, así que entre su lectura y su escritura el
    ``claim`` de otro proceso (none → inflight, el WAL del envío) se perdía: tras un corte, la próxima corrida ve
    ``none`` y REENVÍA (doble envío)."""
    p = tmp_path / "ledger.json"
    a, b = SubmitLedger(p), SubmitLedger(p)           # dos procesos: cada uno con su threading.Lock
    real_lock, real_read = sl._os_lock, SubmitLedger._read
    llamadas = []

    def lock_que_falla_la_primera_vez(fh):
        llamadas.append(1)
        if len(llamadas) == 1:                         # A: el otro dueño retuvo el candado más que los reintentos
            raise OSError(36, "Resource deadlock avoided")
        return real_lock(fh)
    hecho = []

    def leer_y_que_b_reclame(self):
        d = real_read(self)
        if self is a and not hecho:                    # entre la lectura y la escritura de A, B reclama su envío
            hecho.append(1)
            assert b.claim("envio-b") == ("none", True)
        return d
    monkeypatch.setattr(sl, "_os_lock", lock_que_falla_la_primera_vez)
    monkeypatch.setattr(SubmitLedger, "_read", leer_y_que_b_reclame)
    a.mark_committed("envio-a", receipt="ok")          # A sin candado del SO
    if not hecho:                                      # con el arreglo A ni lee ni escribe: B reclama después
        assert b.claim("envio-b") == ("none", True)
    monkeypatch.setattr(SubmitLedger, "_read", real_read)
    assert b.state("envio-b") == "inflight"            # el WAL de B sigue ahí
    assert a.state("envio-a") == "none"                # la marca de A se pierde: conserva su estado (seguro)


def test_mark_inflight_sin_candado_del_so_falla_cerrado(tmp_path, monkeypatch):
    """El WAL antes del click no puede quedar sin escribir en silencio: sin candado → :class:`LedgerLockError`."""
    led = SubmitLedger(tmp_path / "ledger.json")

    def lock_ocupado(fh):
        raise OSError(36, "Resource deadlock avoided")
    monkeypatch.setattr(sl, "_os_lock", lock_ocupado)
    with pytest.raises(sl.LedgerLockError):
        led.mark_inflight("envio")
    monkeypatch.undo()
    assert led.state("envio") == "none"
