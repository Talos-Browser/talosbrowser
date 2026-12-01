"""Espera justa (opt-in): :class:`talos.profilelock.FairQueue`, ``ProfileLock.acquire(fair=True)`` y
``SessionHost(fair_wait=True)``. Carrera que evita: «se cuela el que llega» (el que acaba de soltar y vuelve a pedir
gana a los que esperan; medido en ``docs/DISENO.md``). Todo local: perfiles en ``tmp_path``,
sitio en 127.0.0.1 con puerto libre, subprocesos que se matan con ``kill()`` (``TerminateProcess`` en Windows)."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from talos.profilelock import _COLA_RANCIO_S, COLA_DIR, FairQueue, ProfileInUseError, ProfileLock


def _turnos(folder: Path) -> list:
    try:
        return sorted(os.listdir(folder / COLA_DIR))
    except FileNotFoundError:
        return []


def _hasta(cond, timeout=20.0):
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < timeout, "no se cumplió a tiempo"
        time.sleep(0.01)


def test_sin_fair_el_que_suelta_y_vuelve_a_pedir_se_cuela(tmp_path):
    """Reproduce la falla con el comportamiento de siempre (fair=False): el que espera duerme y el que vuelve gana."""
    a = ProfileLock(tmp_path, "id").acquire()
    ganó = []

    def esperar():
        ProfileLock(tmp_path, "id").acquire(wait_s=30).release()
        ganó.append("espera")
    h = threading.Thread(target=esperar)
    h.start()
    time.sleep(1.0)                                      # su sondeo ya creció (50 → 500 ms)
    a.release()
    b = ProfileLock(tmp_path, "id").acquire(wait_s=30)   # vuelve a pedir YA
    ganó.append("vuelve")
    b.release()
    h.join(30)
    assert ganó[0] == "vuelve"


def test_con_fair_el_que_suelta_y_vuelve_a_pedir_hace_cola(tmp_path):
    a = ProfileLock(tmp_path, "id").acquire()
    orden = []

    def esperar():
        lk = ProfileLock(tmp_path, "id").acquire(wait_s=30, fair=True)
        orden.append("espera")
        time.sleep(0.2)
        lk.release()
    h = threading.Thread(target=esperar)
    h.start()
    _hasta(lambda: len(_turnos(tmp_path)) == 1)
    time.sleep(0.5)
    a.release()
    b = ProfileLock(tmp_path, "id").acquire(wait_s=30, fair=True)
    orden.append("vuelve")
    b.release()
    h.join(30)
    assert orden == ["espera", "vuelve"]
    assert _turnos(tmp_path) == []                       # nadie deja su turno


def test_fifo_entre_hilos_en_orden_de_llegada(tmp_path):
    a = ProfileLock(tmp_path, "id").acquire()
    orden, hs = [], []

    def esperar(i):
        lk = ProfileLock(tmp_path, "id").acquire(wait_s=60, fair=True)
        orden.append(i)
        time.sleep(0.05)
        lk.release()
    for i in range(5):
        h = threading.Thread(target=esperar, args=(i,))
        h.start()
        hs.append(h)
        _hasta(lambda: len(_turnos(tmp_path)) == i + 1)  # llegada conocida: el turno i ya está en la cola
    a.release()
    for h in hs:
        h.join(60)
    assert orden == [0, 1, 2, 3, 4]


def test_reentrada_con_fair_falla_ya_sin_hacer_cola(tmp_path):
    a = ProfileLock(tmp_path, "id").acquire()
    t0 = time.monotonic()
    with pytest.raises(ProfileInUseError) as e:
        ProfileLock(tmp_path, "id").acquire(wait_s=30, fair=True)
    assert e.value.reason == "reentrant" and time.monotonic() - t0 < 1.0
    assert _turnos(tmp_path) == []
    a.release()


def test_fair_sin_espera_es_un_solo_intento(tmp_path):
    a = ProfileLock(tmp_path, "id").acquire()
    r = []

    def intento():
        try:
            ProfileLock(tmp_path, "id").acquire(wait_s=0, fair=True)
            r.append("obtuvo")
        except ProfileInUseError as exc:
            r.append(exc.reason)
    h = threading.Thread(target=intento)
    h.start()
    h.join(10)
    a.release()
    assert r == ["locked"] and _turnos(tmp_path) == []   # sin espera no hay cola (ni carpeta)


_HIJO = """
import sys, time
sys.path.insert(0, sys.argv[1])
from talos.profilelock import FairQueue
q = FairQueue(sys.argv[2])
print("listo", flush=True)
time.sleep(120)
"""


def _turno_en_otro_proceso(folder: Path) -> subprocess.Popen:
    raiz = str(Path(__file__).resolve().parents[1])
    p = subprocess.Popen([sys.executable, "-c", _HIJO, raiz, str(folder)], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "listo"
    return p


def test_turno_de_un_proceso_muerto_se_barre_y_no_bloquea(tmp_path):
    p = _turno_en_otro_proceso(tmp_path)
    assert len(_turnos(tmp_path)) == 1
    p.kill()                                             # TerminateProcess: el SO suelta el candado del turno
    p.wait(30)
    t0 = time.monotonic()
    ProfileLock(tmp_path, "id").acquire(wait_s=30, fair=True).release()
    # a lo sumo _COLA_RANCIO_S detrás del muerto (más la CPU): Windows suelta el candado de un proceso terminado
    # «según los recursos del sistema» (LockFileEx), así que con la máquina cargada puede seguir tomado un rato
    assert time.monotonic() - t0 < 5.0
    fin = time.monotonic() + 15                          # …y el turno del muerto se barre en una mirada posterior
    while _turnos(tmp_path) and time.monotonic() < fin:
        q = FairQueue(tmp_path)
        q.ahead()
        q.close()
        time.sleep(0.2)
    assert _turnos(tmp_path) == []


def test_turno_vivo_pero_parado_no_bloquea_para_siempre(tmp_path):
    # La ventana «reciente» corre desde la marca que escribió el hijo, no desde su «listo»: con la máquina cargada
    # (Windows 3.11 con cuatro suites a la vez) entre esa marca y el acquire pasaron más de _COLA_RANCIO_S, el turno
    # ya no contaba y dt fue 0,0. Sin ventana que medir se repite con otro hijo, en otra carpeta.
    for i in range(3):
        carpeta = tmp_path / f"intento{i}"
        p = _turno_en_otro_proceso(carpeta)              # vivo, pero no refresca su turno (como uno suspendido)
        try:
            (turno,) = _turnos(carpeta)
            marca = float((carpeta / COLA_DIR / turno).read_bytes().split()[0])
            t0 = time.monotonic()
            if marca + _COLA_RANCIO_S - time.time() < 0.6:
                continue
            ProfileLock(carpeta, "id").acquire(wait_s=30, fair=True).release()
            dt = time.monotonic() - t0
            assert 0.4 <= dt < 8.0                       # lo respetó mientras era reciente y luego siguió
            assert len(_turnos(carpeta)) == 1            # el de un proceso VIVO no se borra
            return
        finally:
            p.kill()
            p.wait(30)
    pytest.skip("la máquina no dejó ventana: el turno del hijo llegó rancio tres veces")


def test_el_reloj_de_los_turnos_es_fino_y_de_pared():
    """En Windows con Python < 3.13 ``time.time_ns`` avanza a saltos de ~15,6 ms, o de 0,5–1 ms si otro proceso subió la
    resolución del temporizador (Chromium lo hace): en 20 ms dio 17 a 58 valores; el fino, unos 40 000."""
    from talos.profilelock import _RELOJ_NS
    assert abs(_RELOJ_NS() - time.time_ns()) < 1_000_000_000      # la misma época que time.time_ns
    vistos = set()
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < 0.02:
        vistos.add(_RELOJ_NS())
    assert len(vistos) > 200, len(vistos)


def test_el_turno_pedido_despues_por_otro_proceso_va_detras(tmp_path):
    """El turno que se pide justo después del de otro proceso (1 ms o menos) va detrás. Con el reloj a saltos los dos
    nombres empataban en el tiempo y decidía el PID: en Windows 3.12, 2 a 18 de 40 quedaban delante (y la prueba de
    arriba medía dt = 0)."""
    for i in range(15):
        carpeta = tmp_path / f"c{i}"
        p = _turno_en_otro_proceso(carpeta)
        try:
            (hijo,) = _turnos(carpeta)
            q = FairQueue(carpeta)
            try:
                assert int(hijo.split("-")[0]) < int(q.name.split("-")[0]), i
                assert q.ahead() == 1, i
            finally:
                q.close()
        finally:
            p.kill()
            p.wait(30)


def test_fairqueue_capacidad_y_cierre_idempotente(tmp_path):
    q1 = FairQueue(tmp_path, capacity=2)
    q2 = FairQueue(tmp_path, capacity=2)
    q3 = FairQueue(tmp_path, capacity=2)
    assert (q1.ahead(), q2.ahead(), q3.ahead()) == (0, 1, 2)
    assert q3.ahead() >= q3.capacity and q2.ahead() < q2.capacity
    q1.close()
    q1.close()
    assert q3.ahead() == 1
    q2.close()
    q3.close()
    assert _turnos(tmp_path) == []


def test_session_host_fair_wait_reparte_puestos_en_orden_de_llegada(tmp_path):
    from _http_ctx import HttpContext, login_http
    from _login_site import Sitio, servir
    from talos.account import SessionHost
    sitio = Sitio()
    with servir(sitio) as base:
        host = SessionHost("cuenta", storage_dir=tmp_path, check_url=base + "/panel", login_when="url:/login",
                           login=login_http(base), max_concurrent=1, machine_wide=True, fair_wait=True)
        host.ensure_login(HttpContext())
        cola = host.folder / "slots"
        soltar = threading.Event()
        tomado = threading.Event()
        orden, hs = [], []

        def primero():
            with host.lease(HttpContext(), timeout_s=30):
                tomado.set()
                soltar.wait(30)

        hs.append(threading.Thread(target=primero))
        hs[0].start()
        assert tomado.wait(30)
        # max_concurrent=1: el semáforo del proceso deja pasar de a uno; para que los 4 hagan cola en la MÁQUINA
        # cada uno usa su propio SessionHost (como si fueran procesos distintos).
        hosts = [SessionHost("cuenta", storage_dir=tmp_path, check_url=base + "/panel", login_when="url:/login",
                             login=login_http(base), max_concurrent=1, machine_wide=True, fair_wait=True)
                 for _ in range(4)]

        def tarea_en(i):
            with hosts[i].lease(HttpContext(), timeout_s=60):
                orden.append(i)
                time.sleep(0.05)
        for i in range(4):
            h = threading.Thread(target=tarea_en, args=(i,))
            h.start()
            hs.append(h)
            _hasta(lambda: len(_turnos(cola)) == i + 1)
        soltar.set()
        for h in hs:
            h.join(60)
        for h in hosts + [host]:
            h.close()
    assert orden == [0, 1, 2, 3]
    assert sitio.inicios == 1
    assert _turnos(cola) == []
