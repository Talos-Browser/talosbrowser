"""Throttle adaptativo (velocidad L2): el retardo humano se paga solo bajo riesgo observado."""
import time

import pytest

import talos.throttle as throttle
from talos.throttle import AdaptiveRateLimiter, RateLimiter


# ---- escalado de la ventana por riesgo (determinista) -----------------------------------------------------
def test_window_escala_con_riesgo():
    # riesgo 1 → ventana cortés completa (como el RateLimiter clásico)
    assert AdaptiveRateLimiter(400, 1500, initial_risk=1.0).window_ms("https://a.com") == pytest.approx((400.0, 1500.0))
    # riesgo 0 → piso (rápido)
    assert AdaptiveRateLimiter(400, 1500, floor_ms=0, initial_risk=0.0).window_ms("https://a.com") == (0.0, 0.0)
    # riesgo 0.5 → mitad de la ventana
    lo, hi = AdaptiveRateLimiter(400, 1500, initial_risk=0.5).window_ms("https://a.com")
    assert (lo, hi) == pytest.approx((200.0, 750.0))


def test_piso_se_respeta_y_no_supera_el_minimo():
    assert AdaptiveRateLimiter(400, 1500, floor_ms=100, initial_risk=0.0).window_ms("https://a.com") == (100.0, 100.0)
    assert AdaptiveRateLimiter(400, 1500, floor_ms=999).floor_ms == 400   # floor no puede exceder min


# ---- dinámica del riesgo (asimétrica, por dominio, con clamp) ----------------------------------------------
def test_penalize_reward_por_dominio_y_clamp():
    lim = AdaptiveRateLimiter(400, 1500, initial_risk=0.5)
    a, b = "https://a.com/x", "https://b.com/y"
    lim.penalize(a, 0.4)
    assert lim.risk(a) == pytest.approx(0.9)
    assert lim.risk(b) == pytest.approx(0.5)             # independiente por dominio
    lim.penalize(a, 1.0)
    assert lim.risk(a) == 1.0                             # clamp arriba
    lim.reward(a, 5.0)
    assert lim.risk(a) == 0.0                             # clamp abajo


def test_reset_olvida_riesgo():
    lim = AdaptiveRateLimiter(400, 1500, initial_risk=0.2)
    lim.penalize("https://a.com", 0.5)
    lim.reset("https://a.com")
    assert lim.risk("https://a.com") == pytest.approx(0.2)


# ---- cota LRU del estado por-dominio (proceso de larga vida no crece sin límite) --------------------------
def test_rate_limiter_acota_dominios_lru(monkeypatch):
    # Un proceso de larga vida reusa la MISMA instancia sobre muchos hosts distintos; el mapa por-dominio debe
    # quedar acotado (no crecer monotónicamente). Con la cota a 3, tras ver 6 hosts solo sobreviven 3.
    monkeypatch.setattr(throttle, "_MAX_TRACKED_DOMAINS", 3)
    lim = RateLimiter(0, 0)
    for i in range(6):
        lim.wait(f"https://h{i}.example/x")
    assert len(lim._next_allowed) == 3
    # el evictado es el MENOS usado recientemente: sobreviven los 3 últimos hosts vistos
    assert set(lim._next_allowed) == {"h3.example", "h4.example", "h5.example"}


def test_rate_limiter_lru_mueve_al_final_el_reusado(monkeypatch):
    # Un host reusado no debe ser evictado por ser "viejo": al usarse se mueve al final (LRU real).
    monkeypatch.setattr(throttle, "_MAX_TRACKED_DOMAINS", 2)
    lim = RateLimiter(0, 0)
    lim.wait("https://a.example")
    lim.wait("https://b.example")
    lim.wait("https://a.example")            # reusa 'a' → pasa a ser el más reciente
    lim.wait("https://c.example")            # entra 'c' → evicta el menos reciente ('b'), no 'a'
    assert set(lim._next_allowed) == {"a.example", "c.example"}


def test_adaptive_acota_riesgo_y_ritmo_lru(monkeypatch):
    monkeypatch.setattr(throttle, "_MAX_TRACKED_DOMAINS", 3)
    lim = AdaptiveRateLimiter(0, 0, initial_risk=0.5)
    for i in range(6):
        lim.penalize(f"https://h{i}.example", 0.1)   # escribe _risk
        lim.wait(f"https://h{i}.example")            # escribe _next_allowed
    assert len(lim._risk) == 3 and len(lim._next_allowed) == 3


# ---- comportamiento de wait() -----------------------------------------------------------------------------
def test_wait_es_rapido_a_riesgo_cero():
    lim = AdaptiveRateLimiter(400, 1500, floor_ms=0, initial_risk=0.0)
    t0 = time.monotonic()
    lim.wait("https://fast.com")
    lim.wait("https://fast.com")
    assert (time.monotonic() - t0) < 0.2                 # sin retardo humano en un dominio sin detección


def test_wait_espera_cuando_hay_riesgo():
    lim = AdaptiveRateLimiter(100, 100, floor_ms=0, initial_risk=1.0)   # ventana fija de 100 ms
    lim.wait("https://slow.com")                         # 1º: sin espera previa
    slept = lim.wait("https://slow.com")                 # 2º: debe respetar el intervalo
    assert slept > 0.05


def test_penalize_sube_el_retardo_esperado():
    lim = AdaptiveRateLimiter(400, 1500, floor_ms=0, initial_risk=0.0)
    assert lim.window_ms("https://a.com") == (0.0, 0.0)  # empieza rápido
    lim.penalize("https://a.com", 1.0)                   # se observó un bloqueo
    assert lim.window_ms("https://a.com") == pytest.approx((400.0, 1500.0))  # ahora cortés completo


# ---- cableado en el runner --------------------------------------------------------------------------------
def _runner_con_talos(**config_kw):
    import types

    from talos.config import Config
    from talos.runner import RecipeRunner
    t = types.SimpleNamespace(config=Config(min_delay_ms=0, max_delay_ms=0, **config_kw))
    return RecipeRunner(t), t


def test_govern_rate_elige_adaptive_solo_si_esta_activo():
    from talos.throttle import RateLimiter
    runner, t = _runner_con_talos(adaptive_throttle=True)
    runner._govern_rate("https://a.com", False)
    assert isinstance(t._rate_limiter, AdaptiveRateLimiter)

    runner2, t2 = _runner_con_talos(adaptive_throttle=False)
    runner2._govern_rate("https://a.com", False)
    assert isinstance(t2._rate_limiter, RateLimiter) and not isinstance(t2._rate_limiter, AdaptiveRateLimiter)


def test_throttle_signal_penaliza_bloqueo_y_premia_limpio():
    runner, t = _runner_con_talos(adaptive_throttle=True)
    t._rate_limiter = AdaptiveRateLimiter(400, 1500, initial_risk=0.5)
    url = "https://a.com/x"
    runner._throttle_signal(url, ok=False, blocked=True, captcha_hit=False)      # bloqueo → riesgo arriba
    assert t._rate_limiter.risk(url) == pytest.approx(1.0)                       # 0.5 + 0.5 (penalize default)
    for _ in range(4):
        runner._throttle_signal(url, ok=True, blocked=False, captcha_hit=False)  # limpio → riesgo baja (0.05 c/u)
    assert t._rate_limiter.risk(url) == pytest.approx(0.8)


def test_throttle_signal_captcha_tambien_penaliza():
    runner, t = _runner_con_talos(adaptive_throttle=True)
    t._rate_limiter = AdaptiveRateLimiter(400, 1500, initial_risk=0.2)
    runner._throttle_signal("https://a.com", ok=True, blocked=False, captcha_hit=True)  # captcha visto (aunque ok)
    assert t._rate_limiter.risk("https://a.com") > 0.2


def test_throttle_signal_noop_con_rate_limiter_clasico():
    import types

    from talos.runner import RecipeRunner
    from talos.throttle import RateLimiter
    t = types.SimpleNamespace(_rate_limiter=RateLimiter(400, 1500))
    # RateLimiter clásico no tiene penalize → no-op silencioso, sin excepción.
    RecipeRunner(t)._throttle_signal("https://a.com", ok=True, blocked=False, captcha_hit=False)
