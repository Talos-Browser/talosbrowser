"""``HostGate.wait(sleep=..., owner=...)``, la espera que usa la vía async (``talos.aio``)."""
import threading

import pytest

from talos import hostgate
from talos.hostgate import HostBlocked, HostGate


class _Reloj:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_sleep_se_llama_sin_el_candado_tomado_y_avanza_hasta_el_fin_del_alto():
    reloj = _Reloj()
    gate = HostGate(clock=reloj, jitter_s=0, poll_s=0.25)
    gate.hold("http://a.ejemplo.com/x", 1.0)
    dormidas = []

    def otro_hilo(libre):
        if gate._cond.acquire(timeout=0.5):
            libre.append(True)
            gate._cond.release()

    def sleep(s):
        libre = []
        h = threading.Thread(target=otro_hilo, args=(libre,))
        h.start()
        h.join(2)
        assert libre == [True], "sleep() se llamó con el candado del alto tomado"
        dormidas.append(s)
        reloj.t += s
    esperado = gate.wait("http://a.ejemplo.com/y", sleep=sleep, owner="tarea-1")
    assert esperado == pytest.approx(1.0, abs=1e-6)
    assert dormidas and max(dormidas) <= 0.25 + 1e-9        # cada poll_s como mucho (no hay notify en async)
    assert gate.stats["probes"] == 1


def test_la_prueba_del_half_open_es_de_owner_no_del_hilo():
    reloj = _Reloj()
    gate = HostGate(clock=reloj, jitter_s=0)
    url = "http://a.ejemplo.com/x"
    gate.hold(url, 1.0)
    reloj.t += 1.5                                            # venció: half-open, falta la prueba
    gate.wait(url, owner="tarea-1", sleep=lambda s: None)     # tarea-1 se queda la prueba
    with pytest.raises(HostBlocked):                          # otra tarea del MISMO hilo espera su resultado
        gate.wait(url, owner="tarea-2", sleep=lambda s: None, timeout=0)
    assert gate.wait(url, owner="tarea-1", sleep=lambda s: None, timeout=0) == 0.0   # su redirección sí pasa
    gate.report(url, 200)                                     # la prueba vuelve bien: se abre para todos
    assert gate.wait(url, owner="tarea-2", sleep=lambda s: None, timeout=0) == 0.0
    assert gate.stats["probes"] == 1


def test_sin_sleep_la_espera_sync_no_cambia():
    """El camino de siempre (hilos): ``antes`` sin la variable de la vía async duerme en la condición."""
    reloj = _Reloj()
    gate = HostGate(clock=reloj, jitter_s=0, max_wait_s=0)
    gate.hold("http://a.ejemplo.com/x", 5.0)
    with hostgate.use(gate):
        assert hostgate._espera_async.get() is None
        with pytest.raises(HostBlocked) as exc:
            hostgate.antes("http://a.ejemplo.com/z")
    assert exc.value.retry_after_s == pytest.approx(5.0)
