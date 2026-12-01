"""Concurrencia e idempotencia.

- ``ProxyPool``: una identidad cuyo pin en disco apunta a un endpoint que esta instancia no conoce (otro proceso, o un
  endpoint que se quitó de la lista) ya no se mueve de IP en silencio en su PRIMERA llamada; y una instancia que se
  construyó antes de que otro proceso fijara la identidad relee el disco en vez de fijarla a otro endpoint.
- ``ProxyPool.report``: los workers que informan el MISMO freno (peticiones que salieron antes del alto) cuentan como
  un evento, no como una racha de N: con 16 workers el cooldown ya no llega a ~28 días.
- ``IdempotencyLedger``: una clave o un ``meta`` con separadores Unicode de línea ya no se pierde al releer.
"""
import json
import logging
import threading

import pytest

from talos.dlq import Quarantine
from talos.durable import IdempotencyLedger
from talos.http import EgressError
from talos.proxypool import ProxyEndpoint, ProxyPool
from talos.submitledger import INFLIGHT, NONE, SubmitLedger


class _Reloj:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


A = ProxyEndpoint("http://a.ejemplo:3128", label="A")
B = ProxyEndpoint("http://b.ejemplo:3128", label="B")
INST = ProxyEndpoint("http://inst.ejemplo:3128", label="institucional", trusted=True)
OTRO = ProxyEndpoint("http://usuario:CLAVE@otro.ejemplo:7777", label="otro")


def _pin_en_disco(pins, identidad):
    return json.loads(pins.read_text(encoding="utf-8")).get(identidad)


# ---- 1) el pin a un endpoint desconocido no se pierde en la primera llamada -----------------------------------------
def test_primera_llamada_con_pin_a_endpoint_desconocido_falla_cerrado(tmp_path):
    pins = tmp_path / "pins.json"
    ProxyPool([OTRO], pins_path=pins, clock=_Reloj()).acquire("cuenta1")     # otro proceso la fijó a OTRO
    antes = _pin_en_disco(pins, "cuenta1")
    p = ProxyPool([A], pins_path=pins, clock=_Reloj())                        # esta instancia no conoce OTRO
    with pytest.raises(EgressError, match="no está en este pool"):
        p.acquire("cuenta1")                                                  # antes: devolvía A (cambio de IP)
    assert _pin_en_disco(pins, "cuenta1") == antes                            # y el disco conserva su pin
    assert p.current("cuenta1") is None
    assert "CLAVE" not in pins.read_text(encoding="utf-8")


def test_rotate_explicito_mueve_la_identidad_con_pin_desconocido(tmp_path):
    pins = tmp_path / "pins.json"
    ProxyPool([OTRO], pins_path=pins, clock=_Reloj()).acquire("cuenta1")
    p = ProxyPool([A], pins_path=pins, clock=_Reloj())
    p.rotate("cuenta1")                                                       # decisión explícita del operador
    assert p.acquire("cuenta1").url == A.url
    assert ProxyPool([A], pins_path=pins, clock=_Reloj()).current("cuenta1").url == A.url


def test_repin_missing_vuelve_a_lo_de_antes_con_aviso(tmp_path, caplog):
    pins = tmp_path / "pins.json"
    ProxyPool([OTRO], pins_path=pins, clock=_Reloj()).acquire("cuenta1")
    p = ProxyPool([A], pins_path=pins, clock=_Reloj(), repin_missing=True)
    with caplog.at_level(logging.WARNING, logger="talos.proxypool"):
        assert p.acquire("cuenta1").url == A.url                              # se reasigna, como antes…
    assert any(r.levelno == logging.WARNING and "no está en este pool" in r.getMessage()
               for r in caplog.records)                                       # …pero con aviso
    assert ProxyPool([A], pins_path=pins, clock=_Reloj()).current("cuenta1").url == A.url


def test_pins_a_endpoints_conocidos_siguen_igual(tmp_path):
    pins = tmp_path / "pins.json"
    p1 = ProxyPool([A, B], pins_path=pins, clock=_Reloj())
    e1 = p1.acquire("c1")
    p2 = ProxyPool([B, A], pins_path=pins, clock=_Reloj())                    # mismo pool, otro orden
    assert p2.acquire("c1").url == e1.url
    assert p2.acquire("c2").url in (A.url, B.url)                             # una identidad nueva se fija sin más


def test_instancia_construida_antes_relee_el_pin_de_otro_proceso(tmp_path):
    pins = tmp_path / "pins.json"
    vieja = ProxyPool([A, B], pins_path=pins, clock=_Reloj())                 # arrancó con el archivo vacío
    otro = ProxyPool([A, B], pins_path=pins, clock=_Reloj())
    otro.report(A, systemic=True)                                             # en el otro proceso A está frenado
    assert otro.acquire("cuenta1").url == B.url                               # → la fijó a B
    assert vieja.acquire("cuenta1").url == B.url                              # antes: la fijaba a A y pisaba el disco
    assert ProxyPool([A, B], pins_path=pins, clock=_Reloj()).current("cuenta1").url == B.url


def test_hilos_misma_identidad_un_solo_endpoint(tmp_path):
    pins = tmp_path / "pins.json"
    pool = ProxyPool([A, B], pins_path=pins, clock=_Reloj())
    vistos, barrera = [], threading.Barrier(8)

    def w():
        barrera.wait()
        vistos.append(pool.acquire("cuenta1").url)

    hs = [threading.Thread(target=w) for _ in range(8)]
    for h in hs:
        h.start()
    for h in hs:
        h.join(10)
    assert len(vistos) == 8 and len(set(vistos)) == 1


def test_dos_procesos_que_guardan_a_la_vez_no_pierden_pins(tmp_path):
    # Dos instancias = dos procesos (el candado del SO también excluye entre dos handles del mismo proceso). P lee el
    # disco para fusionar y se detiene; Q fija q1 y guarda; P sigue. Sin candado entre procesos, P escribía su vista
    # vieja ({} + p1) y q1 desaparecía del disco.
    pins = tmp_path / "pins.json"
    p = ProxyPool([A, B], pins_path=pins, clock=_Reloj())
    q = ProxyPool([A, B], pins_path=pins, clock=_Reloj())
    leyo, seguir, llamadas = threading.Event(), threading.Event(), []
    original = p._read_pins_disk

    def lento():
        d = original()
        llamadas.append(1)
        if len(llamadas) == 2:                                                # la lectura de la fusión al guardar
            leyo.set()
            seguir.wait(10)
        return d

    p._read_pins_disk = lento
    hp = threading.Thread(target=p.acquire, args=("p1",))
    hp.start()
    assert leyo.wait(10)
    hq = threading.Thread(target=q.acquire, args=("q1",))
    hq.start()
    hq.join(0.5)                                                              # con el candado, Q espera a P
    seguir.set()
    hp.join(20)
    hq.join(20)
    assert {"p1", "q1"} <= set(json.loads(pins.read_text(encoding="utf-8")))


_FIJADOR = r"""
import logging, sys, time
from pathlib import Path
from talos.proxypool import ProxyEndpoint, ProxyPool
logging.disable(logging.CRITICAL)
pins, quien, listo = sys.argv[1], sys.argv[2], Path(sys.argv[3])
pool = ProxyPool([ProxyEndpoint("http://a.ejemplo:3128"), ProxyEndpoint("http://b.ejemplo:3128")], pins_path=pins)
while not listo.exists():
    time.sleep(0.005)
for i in range(100):
    pool.acquire(f"{quien}{i}")
"""


def test_dos_procesos_reales_fijan_100_identidades_cada_uno(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    raiz = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ, PYTHONPATH=raiz + os.pathsep + os.environ.get("PYTHONPATH", ""))
    script, pins, listo = tmp_path / "fijar.py", tmp_path / "pins.json", tmp_path / "listo"
    script.write_text(_FIJADOR, encoding="utf-8")
    procs = [subprocess.Popen([sys.executable, str(script), str(pins), q, str(listo)], env=env) for q in ("p", "q")]
    try:
        listo.write_text("ya", encoding="utf-8")
        for pr in procs:
            assert pr.wait(timeout=180) == 0
    finally:
        for pr in procs:
            if pr.poll() is None:
                pr.kill()
    disco = json.loads(pins.read_text(encoding="utf-8"))
    assert {f"{q}{i}" for q in ("p", "q") for i in range(100)} <= set(disco)   # antes: se perdían algunos


# ---- 2) un freno informado por N workers es un evento --------------------------------------------------------------
def test_mismo_freno_de_16_workers_no_sube_la_racha(caplog):
    caplog.set_level(logging.CRITICAL, logger="talos.proxypool")
    reloj = _Reloj()
    pool = ProxyPool([INST], clock=reloj)                                     # cooldown_s=300, umbral 3
    pool.acquire("_base")
    for _ in range(16):                                                       # el mismo 429, informado por cada worker
        pool.report(INST, systemic=True)
    assert pool._cooldown_until[INST.url] - reloj.t == 300                    # antes: 300 * 2**13 s ≈ 28 días
    assert pool._consec[INST.url] == 1


def test_freno_repetido_con_retry_after_mayor_alarga_la_espera():
    reloj = _Reloj()
    pool = ProxyPool([INST], clock=reloj, cooldown_s=300)
    pool.report(INST, systemic=True)
    reloj.t += 10
    pool.report(INST, systemic=True, retry_after_s=900)                       # el sitio pide más: se honra
    assert pool._cooldown_until[INST.url] - reloj.t == 900
    pool.report(INST, systemic=True, retry_after_s=5)                         # uno menor no acorta
    assert pool._cooldown_until[INST.url] - reloj.t == 900
    assert pool._consec[INST.url] == 1


def test_frenos_sucesivos_tras_el_cooldown_si_escalan():
    reloj = _Reloj()
    pool = ProxyPool([INST], clock=reloj, cooldown_s=10, breaker_threshold=2)
    esperas = []
    for _ in range(5):                                                        # cada freno llega tras el anterior
        pool.report(INST, systemic=True)
        esperas.append(pool._cooldown_until[INST.url] - reloj.t)
        reloj.t = pool._cooldown_until[INST.url]
    assert esperas == [10, 10, 20, 40, 80]                                    # el backoff de siempre


def test_freno_concurrente_desde_hilos_cuenta_una_vez():
    reloj = _Reloj()
    pool = ProxyPool([INST], clock=reloj, cooldown_s=300)
    barrera = threading.Barrier(16)

    def w():
        barrera.wait()
        pool.report(INST, systemic=True)

    hs = [threading.Thread(target=w) for _ in range(16)]
    for h in hs:
        h.start()
    for h in hs:
        h.join(10)
    assert pool._consec[INST.url] == 1
    assert pool._cooldown_until[INST.url] - reloj.t == 300


# ---- 3) IdempotencyLedger: separadores Unicode dentro de una clave o del meta ---------------------------------------
# Una clave o un ``meta`` con U+2028/U+2029/U+0085 se perdía al releer: ``splitlines`` cortaba la línea JSON en dos y
# la acción irreversible se repetía tras reiniciar.
@pytest.mark.parametrize("sep", [" ", " ", "\x85"])
def test_idempotency_ledger_no_pierde_claves_con_separadores_unicode(tmp_path, sep):
    p = tmp_path / "idem.jsonl"
    led = IdempotencyLedger(p)
    assert led.mark("pago-1", meta={"recibo": f"línea 1{sep}línea 2"})
    assert led.mark(f"pago{sep}2")
    led2 = IdempotencyLedger(p)                                               # reinicio del proceso
    assert led2.seen("pago-1") and led2.seen(f"pago{sep}2")                   # antes: las dos se perdían
    assert led2.mark("pago-1") is False


def test_idempotency_ledger_sigue_leyendo_crlf_y_saltando_lo_corrupto(tmp_path):
    p = tmp_path / "idem.jsonl"
    p.write_bytes(b'{"key": "a"}\r\n{"key": "b"}\r\n{"key": "c", "at"\r\n{"key": "d"}\n')
    assert IdempotencyLedger(p).keys() == {"a", "b", "d"}


# ---- 4) SubmitLedger: «no enviado» no baja a none lo que otro proceso ya confirmó ----------------------------------
# A reclama (none→inflight); B ve el testigo y anota committed (o despachó y quedó ambiguous); el click de A falla
# antes de despacharse (el formulario ya no está) y A anota «no enviado». Antes eso dejaba 'none' sobre el committed
# de B: la próxima corrida, sin el testigo a la vista, reenviaba (doble envío).
@pytest.mark.parametrize("marca", ["committed", "ambiguous"])
def test_mark_not_sent_no_baja_a_none_lo_de_otro_proceso(tmp_path, marca):
    p = tmp_path / "ledger.json"
    a, b = SubmitLedger(p), SubmitLedger(p)                                   # dos procesos, el mismo archivo
    assert a.claim("k") == (NONE, True)
    if marca == "committed":
        b.mark_committed("k", receipt="skip_when")
    else:
        b.mark_ambiguous("k", reason="no confirmó en el plazo")
    a.mark_not_sent("k", reason="elemento no resuelto")
    assert SubmitLedger(p).state("k") == marca
    assert SubmitLedger(p).claim("k") == (marca, False)                       # nadie puede reenviarlo a ciegas


_RECLAMADOR = r"""
import sys, time
from pathlib import Path
from talos.submitledger import SubmitLedger
ruta, salida, listo, n = sys.argv[1], sys.argv[2], Path(sys.argv[3]), int(sys.argv[4])
while not listo.exists():
    time.sleep(0.005)
ganadas = []
for i in range(n):
    prev, gano = SubmitLedger(ruta).claim(f"k{i}")     # una instancia por intento, como el runner con una ruta
    if gano:
        ganadas.append(f"k{i}")
Path(salida).write_text("\n".join(ganadas), encoding="utf-8")
"""


def test_claim_entre_procesos_un_solo_ganador_por_clave(tmp_path):
    # Cuatro procesos reales reclaman las mismas 25 claves a la vez: el candado del SO (msvcrt / flock) debe dejar
    # exactamente un ganador por clave y el archivo legible al final.
    import os
    import subprocess
    import sys
    from pathlib import Path

    raiz = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ, PYTHONPATH=raiz + os.pathsep + os.environ.get("PYTHONPATH", ""))
    script = tmp_path / "reclamar.py"
    script.write_text(_RECLAMADOR, encoding="utf-8")
    ledger, listo, n = tmp_path / "ledger.json", tmp_path / "listo", 25
    procs = [subprocess.Popen([sys.executable, str(script), str(ledger), str(tmp_path / f"r{j}.txt"), str(listo),
                               str(n)], env=env) for j in range(4)]
    try:
        listo.write_text("ya", encoding="utf-8")
        for pr in procs:
            assert pr.wait(timeout=120) == 0
    finally:
        for pr in procs:
            if pr.poll() is None:
                pr.kill()
    ganadas = []
    for j in range(4):
        ganadas += [k for k in (tmp_path / f"r{j}.txt").read_text(encoding="utf-8").split("\n") if k]
    assert sorted(ganadas) == sorted(f"k{i}" for i in range(n))            # cada clave, una sola vez
    assert all(SubmitLedger(ledger).state(f"k{i}") == INFLIGHT for i in range(n))


# ---- 5) DLQ: con redact_pii la consulta tampoco queda en claro dentro de idem_key -----------------------------------
def test_dlq_redact_pii_tapa_la_consulta_dentro_de_idem_key(tmp_path):
    q = Quarantine(tmp_path / "dlq", redact_pii=True)
    p = q.record("receta", "1234567456", "fallo", "fail", idem_key='["receta", "1234567456"]')
    txt = p.read_text(encoding="utf-8")
    assert "1234567456" not in txt                                            # antes: la cédula iba en idem_key
    assert json.loads(txt)["idem_key"] == '["receta", "******7456"]'


def test_dlq_idem_key_hasheada_o_sin_redact_queda_igual(tmp_path):
    hasheada = '["receta", "a1234567890bcdef"]'                               # hash_key: corrida de dígitos, sin PII
    q = Quarantine(tmp_path / "dlq", redact_pii=True)
    rec = json.loads(q.record("receta", "1234567456", "x", "fail", idem_key=hasheada).read_text(encoding="utf-8"))
    assert rec["idem_key"] == hasheada                                        # se sigue casando con el ledger
    clara = '["receta", "1234567456"]'
    q2 = Quarantine(tmp_path / "dlq2")
    assert json.loads(q2.record("receta", "1234567456", "x", "fail", idem_key=clara)
                      .read_text(encoding="utf-8"))["idem_key"] == clara


def test_mark_not_sent_tras_el_propio_claim_sigue_liberando(tmp_path):
    p = tmp_path / "ledger.json"
    led = SubmitLedger(p)
    assert led.claim("k") == (NONE, True)
    led.mark_not_sent("k", reason="elemento no resuelto")
    assert led.state("k") == NONE                                             # el click no salió: seguro reintentar
    assert led.claim("k") == (NONE, True)
    assert [h["state"] for h in led.entry("k")["history"]] == [INFLIGHT, NONE, INFLIGHT]
