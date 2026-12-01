"""``Config.identity_fair_wait`` (opt-in): ``TalosBrowser.context`` espera el perfil por turno FIFO entre hilos y
procesos (``ProfileLock.acquire(fair=True)``, :class:`talos.profilelock.FairQueue`). Apagado, el candado se pide como
siempre. Playwright falso: sin Chromium."""
import os
import threading
import time

import talos.profilelock as PL
from _fake_pw import browser_with
from talos.config import Config


def _cfg(tmp_path, **kw):
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", **kw)


def _turnos(carpeta):
    """Los turnos de la espera justa del perfil: fuera de su carpeta desde r11 (``<padre>/.<carpeta>.cola``)."""
    try:
        return os.listdir(PL.fair_queue_path(carpeta))
    except FileNotFoundError:
        return []


def _hasta(cond, timeout=20.0):
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < timeout, "no se cumplió a tiempo"
        time.sleep(0.01)


def test_apagado_pide_el_candado_como_siempre_y_encendido_por_turno(tmp_path, monkeypatch):
    vistos = []
    original = PL.ProfileLock.acquire

    def espia(self, *a, **kw):
        vistos.append(kw)
        return original(self, *a, **kw)
    monkeypatch.setattr(PL.ProfileLock, "acquire", espia)
    with browser_with(_cfg(tmp_path, identity_wait_s=1.0)).context("a"):
        pass
    with browser_with(_cfg(tmp_path, identity_wait_s=1.0, identity_fair_wait=True)).context("a"):
        pass
    assert vistos == [{}, {"fair": True}]


def test_con_fair_el_que_suelta_y_vuelve_a_pedir_hace_cola(tmp_path):
    cfg = _cfg(tmp_path, identity_wait_s=30.0, identity_fair_wait=True)
    a = browser_with(cfg)
    carpeta = a.profile_dir("x")
    tomado, soltar = threading.Event(), threading.Event()
    orden = []

    def primero():
        with a.context("x"):
            tomado.set()
            soltar.wait(30)

    def espera():
        with browser_with(cfg).context("x"):
            orden.append("espera")
            time.sleep(0.2)
    h1 = threading.Thread(target=primero)
    h1.start()
    assert tomado.wait(10)
    h2 = threading.Thread(target=espera)
    h2.start()
    _hasta(lambda: len(_turnos(carpeta)) == 1)          # su turno ya está en la cola
    time.sleep(0.5)                                      # sin fair, su sondeo ya creció y el que vuelve se cuela
    soltar.set()
    h1.join(30)
    with a.context("x"):                                 # vuelve a pedir enseguida
        orden.append("vuelve")
    h2.join(30)
    assert orden == ["espera", "vuelve"]
    assert _turnos(carpeta) == []
