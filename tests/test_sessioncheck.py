""":class:`talos.sessioncheck.Heartbeat` y ``SessionHost.start_heartbeat``.

Carrera «rearranque perdido»: ``stop(timeout)`` vuelve sin esperar un latido en vuelo (``False``) y el hilo viejo sigue
vivo hasta terminarlo. Un ``start()`` en ese rato veía ``running`` y no hacía nada; el hilo viejo salía después y el
latido quedaba parado aunque se había pedido. Sin red: el latido es una función local."""
from __future__ import annotations

import threading
import time

from talos.account import SessionHost
from talos.sessioncheck import Heartbeat


def _latido_que_se_traba():
    dentro, soltar = threading.Event(), threading.Event()
    n = [0]

    def beat():
        n[0] += 1
        if n[0] == 1:                                      # el primero queda en vuelo hasta soltarlo
            dentro.set()
            soltar.wait(10)
        return None
    return beat, n, dentro, soltar


def _espera(cond, s=5.0):
    fin = time.monotonic() + s
    while time.monotonic() < fin:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_start_tras_stop_con_un_latido_en_vuelo_vuelve_a_latir():
    beat, n, dentro, soltar = _latido_que_se_traba()
    hb = Heartbeat(beat, 0.02)
    hb.start()
    try:
        assert dentro.wait(5)
        assert hb.stop(timeout=0.05) is False              # el latido sigue en vuelo
        assert hb.start() is hb                            # se vuelve a pedir
        soltar.set()
        assert _espera(lambda: n[0] >= 3), n[0]            # siguió latiendo tras terminar el que estaba en vuelo
        assert hb.running
    finally:
        soltar.set()
        assert hb.stop(5)
    assert not hb.running


def test_un_latido_a_la_vez_tras_el_rearranque():
    """El hilo nuevo no late hasta que el viejo terminó el suyo (sin compuerta, dos latidos no se cruzan)."""
    vuelo, maximo = [0], [0]
    mu = threading.Lock()
    dentro, soltar = threading.Event(), threading.Event()

    def beat():
        with mu:
            vuelo[0] += 1
            maximo[0] = max(maximo[0], vuelo[0])
        if not dentro.is_set():
            dentro.set()
            soltar.wait(10)
        else:
            time.sleep(0.01)
        with mu:
            vuelo[0] -= 1
    hb = Heartbeat(beat, 0.01)
    hb.start()
    try:
        assert dentro.wait(5)
        hb.stop(timeout=0.01)
        hb.start()
        time.sleep(0.2)                                    # el nuevo tendría tiempo de latir varias veces
        soltar.set()
        time.sleep(0.2)
    finally:
        soltar.set()
        assert hb.stop(5)
    assert maximo[0] == 1


def test_session_host_start_heartbeat_tras_stop_con_latido_en_vuelo(tmp_path):
    host = SessionHost("cuenta-f4", storage_dir=tmp_path, check_url="http://127.0.0.1:9/x", login_when="url:/login")
    beat, n, dentro, soltar = _latido_que_se_traba()
    host._beat = beat                                      # sin red: el latido es local
    try:
        host.start_heartbeat(0.02)
        assert dentro.wait(5)
        assert host.stop_heartbeat(timeout=0.05) is False
        hb = host.start_heartbeat(0.02)
        soltar.set()
        assert _espera(lambda: n[0] >= 3), n[0]
        assert hb.running and host.heartbeat is hb
    finally:
        soltar.set()
        host.stop_heartbeat(5)
        host.close()
