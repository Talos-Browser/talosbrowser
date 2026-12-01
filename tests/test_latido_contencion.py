"""Latido con préstamos en curso: ``SessionHost(beat_while_busy=True)`` (opt-in). Carrera que evita: «préstamo ocioso
pierde la sesión»: el latido se pausa mientras hay préstamos y un préstamo que retiene la sesión sin pedir nada al
portal más que su inactividad la deja morir; el siguiente inicia sesión otra vez (con puestos siempre ocupados, 10-11
inicios en 20 s en ``bench/concurrencia_techo.py latido``). Sitio local en 127.0.0.1 (puerto libre), credenciales
sintéticas, contexto HTTP falso (sin Chromium)."""
import time

import pytest

from _http_ctx import HttpContext, login_http
from _login_site import Sitio, servir
from talos.account import SessionHost


def _ronda(tmp_path, *, machine_wide: bool, beat_while_busy: bool):
    # Holgura (la CPU del servidor va al 100 % con trabajo ajeno): la sesión muere tras 2 s sin pedidos, el latido va
    # cada 0,2 s (10 veces menos) y el préstamo ocioso dura 4,5 s (más del doble: sin el flag, muere seguro). Con 1 s
    # de inactividad falló 1 vez en una suite completa con la máquina saturada (Linux 3.13); 48 de 48 sueltas.
    sitio = Sitio(inactividad_s=2.0)
    with servir(sitio) as base:
        host = SessionHost("cuenta", storage_dir=tmp_path, check_url=base + "/panel", login_when="url:/login",
                           login=login_http(base), machine_wide=machine_wide, beat_while_busy=beat_while_busy)
        try:
            host.start_heartbeat(0.2)
            with host.lease(HttpContext(), timeout_s=30):
                time.sleep(4.5)                          # retiene la sesión sin pedir nada al portal
            with host.lease(HttpContext(), timeout_s=30) as ls:
                ls.page.goto(base + "/dato")
                ok = "DATO-42" in ls.page.content()
            cuentas = dict(host.heartbeat.counts)
        finally:
            host.close()
    return ok, sitio.inicios, cuentas


@pytest.mark.parametrize("machine_wide", [False, True])
def test_sin_el_flag_un_prestamo_ocioso_pierde_la_sesion(tmp_path, machine_wide):
    ok, inicios, cuentas = _ronda(tmp_path, machine_wide=machine_wide, beat_while_busy=False)
    assert ok and inicios == 2                           # reproduce: murió durante el préstamo y se inició otra vez
    assert cuentas.get("pausado", 0) >= 3


@pytest.mark.parametrize("machine_wide", [False, True])
def test_beat_while_busy_mantiene_la_sesion_durante_el_prestamo(tmp_path, machine_wide):
    ok, inicios, cuentas = _ronda(tmp_path, machine_wide=machine_wide, beat_while_busy=True)
    assert ok and inicios == 1
    assert cuentas.get("vivo", 0) >= 3 and cuentas.get("muerto", 0) == 0
