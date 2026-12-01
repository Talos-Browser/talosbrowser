"""Ctrl+C y SIGTERM a mitad de una espera del navegador (``Config.graceful_signals``, talos/_senales.py).

Antes, Ctrl+C mataba el greenlet despachador de Playwright y el ``finally`` que cierra el contexto y guarda las cookies
giraba para siempre (medido en Linux: la CPU al 100 % hasta matarlo); SIGTERM mataba en seco y la cookie de sesión
no llegaba a la corrida siguiente. Con Chromium real, en un proceso hijo (la señal es suya)."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from talos import Config
from talos import _senales

_HIJO = Path(__file__).with_name("_senales_hijo.py")
_RAIZ = Path(__file__).resolve().parents[1]


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


def _hijo(modo, base, fase, graceful="1", timeout=120):
    env = dict(os.environ, PYTHONPATH=str(_RAIZ) + os.pathsep + os.environ.get("PYTHONPATH", ""),
               PYTHONIOENCODING="utf-8")
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, str(_HIJO), modo, str(base), fase, graceful], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env, cwd=str(_RAIZ))
    return p, time.monotonic() - t0


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
@pytest.mark.parametrize("modo,rc", [("int", 7), ("term", 143)])
def test_la_senal_cierra_en_orden_y_la_sesion_queda_guardada(tmp_path, modo, rc):
    p, dur = _hijo(modo, tmp_path / "perfiles", "uno")
    assert "LISTO" in p.stdout and "SIN_SEÑAL" not in p.stdout, (p.stdout, p.stderr[-2000:])
    assert p.returncode == rc, (p.returncode, p.stderr[-2000:])
    assert dur < 25                                     # la espera de la página era de 30 s: la señal la corta
    p2, _ = _hijo(modo, tmp_path / "perfiles", "dos")
    assert "SID=1" in p2.stdout, (p2.stdout, p2.stderr[-2000:])       # la cookie de sesión se guardó al cerrar


def test_apagado_no_toca_las_senales():
    previo = signal.getsignal(signal.SIGINT)
    assert _senales.instalar(Config(graceful_signals=False)) is False
    assert signal.getsignal(signal.SIGINT) is previo


def test_encendido_pone_y_devuelve_los_manejadores():
    if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        pytest.skip("el entorno de pruebas ya maneja SIGINT")
    term_antes = signal.getsignal(signal.SIGTERM)
    puesto = _senales.instalar(Config())
    try:
        assert puesto is True and signal.getsignal(signal.SIGINT) is _senales._al_sigint
        if term_antes in (signal.SIG_DFL, None):
            assert signal.getsignal(signal.SIGTERM) is _senales._al_sigterm
    finally:
        _senales.soltar(puesto)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert signal.getsignal(signal.SIGTERM) == term_antes


def test_un_manejador_propio_no_se_toca():
    def propio(*a):
        pass

    previo = signal.signal(signal.SIGINT, propio)
    try:
        puesto = _senales.instalar(Config())
        assert signal.getsignal(signal.SIGINT) is propio
        _senales.soltar(puesto)
        assert signal.getsignal(signal.SIGINT) is propio
    finally:
        signal.signal(signal.SIGINT, previo)


def test_fuera_del_despachador_la_excepcion_sube_como_siempre():
    with pytest.raises(KeyboardInterrupt):
        _senales._al_sigint(signal.SIGINT, None)
