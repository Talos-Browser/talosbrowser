"""Presets de ``Config``."""
from __future__ import annotations

from talos.config import Config


def test_stealth_admite_apagar_una_de_sus_opciones():
    # Antes: TypeError «got multiple values for keyword argument 'humanize'».
    c = Config.stealth(humanize=False)
    assert c.humanize is False and c.spoof_fingerprint is True and c.adaptive_throttle is True


def test_fast_admite_apagar_el_ritmo_adaptativo():
    c = Config.fast(adaptive_throttle=False)
    assert c.adaptive_throttle is False and c.prefer_http is True


def test_presets_sin_override_siguen_igual():
    s = Config.stealth()
    assert (s.spoof_fingerprint, s.humanize, s.adaptive_throttle) == (True, True, True)
    f = Config.fast()
    assert (f.prefer_http, f.adaptive_throttle) == (True, True)
