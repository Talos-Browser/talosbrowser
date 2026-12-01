"""Candado de perfil por identidad (caso 02): bloqueo del SO entre procesos + registro entre hilos.

Carrera que se prueba: «dos dueños del mismo perfil» (dos hilos o dos procesos abren la misma identidad a la vez).
Sin navegador: el candado es independiente de Playwright."""
import multiprocessing
import os
import threading
import time

import pytest

import _lock_child
from talos.profilelock import LOCK_NAME, ProfileInUseError, ProfileLock


def _in_thread(fn):
    out = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
    t = threading.Thread(target=run)
    t.start()
    t.join(30)
    assert not t.is_alive()
    return out


def test_adquiere_suelta_y_no_borra_el_archivo(tmp_path):
    lock = ProfileLock(tmp_path, "a").acquire()
    assert lock.held and (tmp_path / LOCK_NAME).exists()
    assert lock.holder_pid() == os.getpid()
    lock.release()
    lock.release()                                   # idempotente
    assert not lock.held
    assert (tmp_path / LOCK_NAME).exists()           # NUNCA se borra (carrera del inodo recreado)
    ProfileLock(tmp_path, "a").acquire().release()   # y se puede volver a tomar


def test_otro_hilo_recibe_error_propio_sin_espera(tmp_path):
    lock = ProfileLock(tmp_path, "a").acquire()
    try:
        out = _in_thread(lambda: ProfileLock(tmp_path, "a").acquire(0))
        exc = out["error"]
        assert isinstance(exc, ProfileInUseError)
        assert exc.identity == "a" and exc.reason == "locked" and exc.holder_pid == os.getpid()
        assert "otro hilo de este proceso" in str(exc)
    finally:
        lock.release()
    out = _in_thread(lambda: ProfileLock(tmp_path, "a").acquire(0).release())   # libre tras soltar
    assert "error" not in out


def test_reentrada_del_mismo_hilo_falla_ya_aunque_haya_espera(tmp_path):
    lock = ProfileLock(tmp_path, "a").acquire()
    try:
        t0 = time.monotonic()
        with pytest.raises(ProfileInUseError) as ei:
            ProfileLock(tmp_path, "a").acquire(wait_s=30)  # esperar a uno mismo = interbloqueo seguro
        assert ei.value.reason == "reentrant"
        assert time.monotonic() - t0 < 1
        with pytest.raises(ProfileInUseError):
            lock.acquire()                               # el mismo objeto tampoco re-entra
    finally:
        lock.release()


def test_sondeo_con_tope_y_reloj_inyectable(tmp_path):
    # Reloj y sleep falsos: la espera no duerme de verdad. El sondeo empieza en 50 ms y se duplica hasta 500 ms.
    lock = ProfileLock(tmp_path, "a").acquire()
    try:
        def intento():
            ahora = [0.0]
            sueños = []

            def sleep(s):
                sueños.append(round(s, 3))
                ahora[0] += s
            try:
                ProfileLock(tmp_path, "a").acquire(3.0, clock=lambda: ahora[0], sleep=sleep)
            except ProfileInUseError as exc:
                return sueños, exc.waited_s
        sueños, esperado = _in_thread(intento)["value"]
    finally:
        lock.release()
    assert sueños[:5] == [0.05, 0.1, 0.2, 0.4, 0.5]
    assert max(sueños) <= 0.5 and abs(sum(sueños) - 3.0) < 1e-6
    assert esperado == 3.0


def test_con_espera_obtiene_cuando_el_otro_suelta(tmp_path):
    lock = ProfileLock(tmp_path, "a").acquire()
    threading.Timer(0.3, lock.release).start()
    out = _in_thread(lambda: ProfileLock(tmp_path, "a").acquire(wait_s=10))
    assert "error" not in out
    out["value"].release()


def test_exclusion_mutua_con_muchos_hilos(tmp_path):
    # Dos (o más) escritores: nunca hay dos dentro de la sección crítica a la vez.
    # El plazo es amplio a propósito: con la máquina cargada (la suite completa abre muchos Chromium) un plazo corto
    # vencía y bajaba el conteo sin que hubiera violación de la exclusión. Lo que se prueba es max_dentro == 1.
    dentro = [0]
    max_dentro = [0]
    obtenidos = [0]
    vencidos = [0]
    guard = threading.Lock()

    def worker():
        for _ in range(30):
            try:
                lock = ProfileLock(tmp_path, "a").acquire(wait_s=60)
            except ProfileInUseError:
                with guard:
                    vencidos[0] += 1
                continue
            with guard:
                dentro[0] += 1
                max_dentro[0] = max(max_dentro[0], dentro[0])
                obtenidos[0] += 1
            time.sleep(0.001)
            with guard:
                dentro[0] -= 1
            lock.release()
    hilos = [threading.Thread(target=worker) for _ in range(6)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(120)
    assert max_dentro[0] == 1, "dos hilos dentro del candado a la vez"
    assert obtenidos[0] == 180, f"{vencidos[0]} esperas vencidas (plazo de 60 s)"


def test_identidades_distintas_no_se_bloquean(tmp_path):
    a = ProfileLock(tmp_path / "a", "a").acquire()
    out = _in_thread(lambda: ProfileLock(tmp_path / "b", "b").acquire(0).release())
    a.release()
    assert "error" not in out


# ---- entre PROCESOS (el error original del caso 02 es entre procesos) -------------------------------------------
def _mp():
    return multiprocessing.get_context("spawn")


def test_otro_proceso_recibe_error_y_luego_obtiene(tmp_path):
    mp = _mp()
    ready, release, out = mp.Event(), mp.Event(), mp.Queue()
    hijo = mp.Process(target=_lock_child.hold, args=(str(tmp_path), "a", ready, release, out))
    hijo.start()
    try:
        assert ready.wait(60), "el hijo no tomó el candado"
        pid_hijo = out.get(timeout=10)
        with pytest.raises(ProfileInUseError) as ei:
            ProfileLock(tmp_path, "a").acquire(0)
        assert ei.value.holder_pid == pid_hijo and ei.value.reason == "locked"
        release.set()
        ProfileLock(tmp_path, "a").acquire(wait_s=20).release()   # el hijo soltó → se obtiene
    finally:
        release.set()
        hijo.join(30)


def test_el_so_suelta_el_candado_si_el_proceso_muere(tmp_path):
    mp = _mp()
    ready, release, out = mp.Event(), mp.Event(), mp.Queue()
    hijo = mp.Process(target=_lock_child.hold, args=(str(tmp_path), "a", ready, release, out))
    hijo.start()
    assert ready.wait(60)
    with pytest.raises(ProfileInUseError):
        ProfileLock(tmp_path, "a").acquire(0)
    hijo.kill()                                       # muere CON el candado tomado: no hay release()
    hijo.join(30)
    lock = ProfileLock(tmp_path, "a").acquire(wait_s=20)   # sin adivinar PIDs: el SO lo liberó
    lock.release()


def test_un_proceso_espera_a_que_este_suelte(tmp_path):
    mp = _mp()
    out = mp.Queue()
    lock = ProfileLock(tmp_path, "a").acquire()
    hijo = mp.Process(target=_lock_child.try_acquire, args=(str(tmp_path), "a", 0, out))
    hijo.start()
    assert out.get(timeout=60) == ("busy", os.getpid())      # sin espera: error propio con nuestro PID
    hijo.join(30)
    hijo = mp.Process(target=_lock_child.try_acquire, args=(str(tmp_path), "a", 30, out))
    hijo.start()
    time.sleep(1.0)
    lock.release()
    assert out.get(timeout=60) == ("ok", None)               # con espera: obtiene al soltar
    hijo.join(30)


def test_hilo_con_el_ident_de_uno_muerto_espera_su_turno(tmp_path, monkeypatch):
    # Linux reutiliza el ident de un hilo que terminó. El candado que tomó un hilo ya terminado (y que suelta otro) no
    # es «reentrante» para el hilo nuevo que hereda su ident: espera su turno como cualquiera.
    from _hilos import en_hilo_con_ident
    lock = ProfileLock(tmp_path, "x")
    a = threading.Thread(target=lock.acquire)
    a.start()
    a.join()
    threading.Timer(0.3, lock.release).start()
    r = en_hilo_con_ident(monkeypatch, a.ident, lambda: ProfileLock(tmp_path, "x").acquire(wait_s=10))
    assert isinstance(r, ProfileLock), r
    r.release()
