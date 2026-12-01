"""Asegura que ``_fakes`` sea importable desde los tests (independiente del modo de import de pytest)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

try:
    from hypothesis import HealthCheck, settings
except ImportError:  # hypothesis es del extra [dev]; sin él, las pruebas de propiedades se omiten
    pass
else:
    # «talos» es el de la suite: determinista, sin plazo por ejemplo (la CPU del servidor suele ir al 100 %) y sin base
    # de ejemplos en disco. «hondo» (TALOS_HYPOTHESIS=hondo) es para cazar: muchos más ejemplos, al azar.
    settings.register_profile("talos", max_examples=100, deadline=None, derandomize=True, database=None,
                              suppress_health_check=[HealthCheck.too_slow])
    settings.register_profile("hondo", max_examples=3000, deadline=None, database=None,
                              suppress_health_check=[HealthCheck.too_slow])
    settings.load_profile(os.environ.get("TALOS_HYPOTHESIS", "talos"))


@pytest.fixture(autouse=True)
def _sin_clave_de_sellado_del_entorno(monkeypatch):
    """Ninguna prueba hereda la clave de sellado del entorno (``TALOS_SEAL_KEY``/``TALOS_SEAL_KEY_FILE``): las que la
    usan ponen la suya (``tests/test_seal.py``). Sin esto, una clave exportada en la terminal cambiaría lo que se
    escribe en disco y las pruebas que miran el formato sin clave fallarían por el entorno, no por el código."""
    monkeypatch.delenv("TALOS_SEAL_KEY", raising=False)
    monkeypatch.delenv("TALOS_SEAL_KEY_FILE", raising=False)
