"""Plugin de pytest: corre pruebas de ``tests/`` con ``Config(browser_model="driver")`` forzado (``talos.puente``).

    PYTHONPATH=bench .venv/Scripts/python.exe -m pytest -p puente_driver_plugin -p no:cacheprovider tests/test_X.py

Todo ``Config`` que se construya con el modelo por defecto (``"persistent"``) pasa a ``"driver"``. Las pruebas que
sustituyen ``talos.browser.sync_playwright`` por un doble NO ven ese doble con el puente (el puente no lo usa): sus
fallas bajo este plugin son de la prueba, no del puente. Al terminar imprime las ``stats`` del puente y lo cierra.
"""
from __future__ import annotations

import talos
import talos.config as _C
from talos import puente as _P

_ORIG = _C.Config.__post_init__


def _forzar_driver(self) -> None:
    if self.browser_model == "persistent":
        self.browser_model = "driver"
    _ORIG(self)


_C.Config.__post_init__ = _forzar_driver


def pytest_report_header(config):
    return f"puente_driver_plugin: Config.browser_model -> 'driver' (talos en {talos.__file__})"


def pytest_terminal_summary(terminalreporter):
    br = _P.bridge_if_running()
    if br is not None:
        terminalreporter.write_line(f"talos.puente stats: {br.stats}")


def pytest_unconfigure(config):
    _P.shutdown_bridge()
    _C.Config.__post_init__ = _ORIG
