"""Plugin de pytest: corre pruebas de ``tests/`` con Playwright detrás del puente async (``bench/puente_async.py``).

    PYTHONPATH=bench .venv/Scripts/python.exe -m pytest -p puente_async_plugin -p no:cacheprovider tests/test_X.py

El parche se aplica al IMPORTAR el plugin (antes de que pytest importe los módulos de prueba), así que tanto
``talos.browser.sync_playwright`` como un ``from playwright.sync_api import sync_playwright`` en una prueba usan el
puente. ``PUENTE_HANDLERS=executor`` cambia el modo de handlers; ``PUENTE_TIMEOUT_S`` pone el plazo de seguridad.
"""
from __future__ import annotations

import os

import puente_async

_ORIG = puente_async.instalar()


def pytest_report_header(config):
    return f"puente_async: sync_playwright -> puente (handlers={os.environ.get('PUENTE_HANDLERS', 'dueno')})"


def pytest_terminal_summary(terminalreporter):
    br = puente_async._GLOBAL
    if br is not None:
        terminalreporter.write_line(f"puente_async stats: {br.stats}")


def pytest_unconfigure(config):
    puente_async.cerrar_global()
    puente_async.desinstalar(_ORIG)
