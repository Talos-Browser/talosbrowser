"""2c: ``Config`` avisa de un puerto o un riesgo fuera de rango."""
from __future__ import annotations

import warnings

import pytest

from talos.config import Config, ConfigWarning


def _avisos(**kw) -> list[str]:
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        Config(**kw)
    return [str(x.message) for x in w if issubclass(x.category, ConfigWarning)]


def test_puerto_del_relevo_fuera_de_rango_avisa():
    # Antes: construía sin decir nada y fallaba al abrir el relevo (bind con OverflowError), a mitad de la corrida.
    assert any("human_handoff_port" in a and "65535" in a for a in _avisos(human_handoff_port=70000))
    with pytest.raises(ValueError, match="human_handoff_port"):
        Config(human_handoff_port=65536, strict_config=True)


def test_riesgo_inicial_mayor_que_uno_avisa():
    # Antes: el limitador lo recortaba a 1 sin decirlo (throttle._clamp01).
    assert any("throttle_initial_risk" in a and "entre 0 y 1" in a for a in _avisos(throttle_initial_risk=5))
    with pytest.raises(ValueError, match="throttle_initial_risk"):
        Config(throttle_initial_risk=1.5, strict_config=True)


def test_valores_en_rango_no_avisan():
    for kw in ({"human_handoff_port": 0}, {"human_handoff_port": 65535}, {"human_handoff_port": 8765},
               {"throttle_initial_risk": 0}, {"throttle_initial_risk": 0.3}, {"throttle_initial_risk": 1.0}):
        assert _avisos(**kw) == [], kw
