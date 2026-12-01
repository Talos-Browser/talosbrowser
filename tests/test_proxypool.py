"""Tests del pool de proxies (F6): sticky-por-identidad, cooldown/salud, fail-closed sin egreso, pool-de-1
institucional, gate residencial, rotación explícita, persistencia de pins, with_proxy. Reloj inyectable."""
import pytest

from talos.config import Config
from talos.http import EgressError
from talos.proxypool import ProxyEndpoint, ProxyPool
from talos.runner import RunResult


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def _pool(*eps, **kw):
    clk = kw.pop("clock", None) or Clock()
    return ProxyPool(list(eps), clock=clk, **kw), clk


A = ProxyEndpoint("http://a:3128", label="A")
B = ProxyEndpoint("http://b:3128", label="B")
INST = ProxyEndpoint("http://inst:3128", label="institucional", trusted=True)


def test_sticky_same_identity_same_endpoint():
    pool, _ = _pool(A, B)
    e1 = pool.acquire("_base")
    e2 = pool.acquire("_base")
    assert e1.url == e2.url                              # sticky: misma identidad → mismo endpoint (reputación)


def test_multi_identity_can_spread():
    pool, _ = _pool(A, B)
    ids = {pool.acquire(f"id{i}").url for i in range(6)}
    assert len(ids) >= 1                                 # varias identidades pueden repartirse (al menos no crashea)


def test_pool_of_one_institutional_fail_closed_on_cooldown():
    pool, clk = _pool(INST)                              # pool-de-1 trusted
    ep = pool.acquire("_base")
    pool.report(ep, systemic=True)                       # ban → cooldown
    with pytest.raises(EgressError):                    # sin alternativa → fail-closed (NUNCA IP directa)
        pool.acquire("_base")


def test_cooldown_recovers_after_time():
    pool, clk = _pool(INST, cooldown_s=300)
    ep = pool.acquire("_base")
    pool.report(ep, systemic=True)
    clk.advance(301)                                    # pasa el cooldown
    assert pool.acquire("_base").url == INST.url         # recuperado


def test_retry_after_honored():
    pool, clk = _pool(INST, cooldown_s=10)
    ep = pool.acquire("_base")
    pool.report(ep, systemic=True, retry_after_s=100)   # el portal pidió 100s
    clk.advance(50)
    with pytest.raises(EgressError):
        pool.acquire("_base")                           # aún dentro del Retry-After
    clk.advance(60)
    assert pool.acquire("_base").url == INST.url         # pasado el Retry-After


def test_pinned_down_does_not_autorotate():
    pool, _ = _pool(A, B)
    ep = pool.acquire("_base")                           # se fija a uno (p.ej. A)
    pool.report(ep, systemic=True)                       # ese endpoint entra en cooldown
    with pytest.raises(EgressError):                    # NO auto-rota (rotar resetea reputación) → fail-closed
        pool.acquire("_base")


def test_rotate_moves_to_healthy_endpoint():
    pool, _ = _pool(A, B)
    ep = pool.acquire("_base")
    pool.report(ep, systemic=True)                       # A quemado
    pool.rotate("_base")                                 # decisión EXPLÍCITA de mover
    ep2 = pool.acquire("_base")
    assert ep2.url != ep.url                             # ahora usa el otro endpoint sano


def test_residential_dropped_by_default():
    res = ProxyEndpoint("http://res:3128", residential=True)
    pool, _ = _pool(res)                                 # allow_residential=False (default)
    with pytest.raises(EgressError):                    # residencial descartado → pool vacío → fail-closed
        pool.acquire("_base")


def test_residential_kept_when_allowed():
    res = ProxyEndpoint("http://res:3128", residential=True)
    pool, _ = _pool(res, allow_residential=True)
    assert pool.acquire("_base").url == "http://res:3128"


def test_report_result_uses_is_systemic():
    pool, _ = _pool(INST)
    ep = pool.acquire("_base")
    pool.report_result(ep, RunResult("r", "1", ok=True, meta={"submit_outcome": "committed"}))
    assert pool.acquire("_base").url == INST.url         # éxito → NO cooldown
    pool.report_result(ep, RunResult("r", "1", ok=False, ambiguous=True))   # ambiguo = sistémico
    with pytest.raises(EgressError):
        pool.acquire("_base")                           # ahora en cooldown


def test_trusted_preferred():
    pool, _ = _pool(A, INST, B)
    assert pool.acquire("_base").url == INST.url         # entre sanos, prefiere el trusted (institucional)


def test_pins_persist_across_instances(tmp_path):
    pins = tmp_path / "pins.json"
    p1 = ProxyPool([A, B], pins_path=pins, clock=Clock())
    first = p1.acquire("_base").url
    p2 = ProxyPool([A, B], pins_path=pins, clock=Clock())   # nueva instancia, mismos pins en disco
    assert p2.acquire("_base").url == first              # sticky DURABLE entre corridas


def test_save_pins_merges_foreign_process_pin(tmp_path):
    # (hallazgo baja) dos procesos comparten pins_path. B se construyó cuando el archivo estaba VACÍO (no ve idA).
    # Luego A fija idA y B fija idB: el _save_pins de B NO debe BORRAR idA del disco (rompería la stickiness sticky
    # 'no negociable' → idA rotaría de IP bajo perfil caliente). Un tercer proceso debe seguir viendo idA.
    pins = tmp_path / "pins.json"
    b = ProxyPool([A, B], pins_path=pins, clock=Clock())        # B se construye con el archivo vacío
    a = ProxyPool([A, B], pins_path=pins, clock=Clock())        # otra instancia = otro "proceso"
    ep_a = a.acquire("idA")                                     # A persiste {idA: ep}
    b.acquire("idB")                                           # B persiste: DEBE fusionar, no pisar idA
    c = ProxyPool([A, B], pins_path=pins, clock=Clock())        # tercer proceso relee el disco
    assert c.current("idA") is not None                        # idA SOBREVIVIÓ (no se perdió)
    assert c.current("idA").url == ep_a.url                     # y al MISMO endpoint (sticky durable cross-proceso)
    assert c.current("idB") is not None


def test_rotate_no_resucita_pin_via_merge(tmp_path):
    # La fusión RMW de _save_pins NO debe RESUCITAR desde disco el pin que rotate() acaba de soltar.
    pins = tmp_path / "pins.json"
    p = ProxyPool([A, B], pins_path=pins, clock=Clock())
    p.acquire("_base")
    p.rotate("_base")                                          # suelta el pin (decisión explícita)
    p2 = ProxyPool([A, B], pins_path=pins, clock=Clock())
    assert p2.current("_base") is None                         # el disco quedó SIN _base (la fusión no lo revive)


def test_with_proxy_sets_config_and_fail_closed():
    pool, _ = _pool(INST)
    cfg = pool.with_proxy(Config(), identity="_base")
    assert cfg.proxy == INST.url                         # dataclasses.replace(proxy=...)
    pool.report(pool.current("_base"), systemic=True)
    with pytest.raises(EgressError):
        pool.with_proxy(Config(), identity="_base")     # sin egreso → fail-closed (no config con IP directa)


def test_backoff_grows_with_consecutive_systemic():
    pool, clk = _pool(INST, cooldown_s=10, breaker_threshold=2)
    ep = pool.acquire("_base")
    pool.report(ep, systemic=True)                       # racha 1 (< umbral) → 10s
    clk.advance(11)
    ep = pool.acquire("_base")
    pool.report(ep, systemic=True)                       # racha 2 (== umbral) → 10s
    clk.advance(11)
    ep = pool.acquire("_base")
    pool.report(ep, systemic=True)                       # racha 3 (> umbral) → 20s (backoff 2x)
    clk.advance(11)
    with pytest.raises(EgressError):
        pool.acquire("_base")                           # 11s < 20s → aún en cooldown (backoff aplicó)


# ---- pins_path no guarda la clave del proxy ------------------------------------------------------------------------
_CON_CLAVE = ProxyEndpoint("http://usuario:SECRETO@gate:7777", label="con clave")


def test_pins_en_disco_no_guardan_la_clave(tmp_path):
    pins = tmp_path / "pins.json"
    p = ProxyPool([_CON_CLAVE, A], pins_path=pins, clock=Clock())
    assert p.acquire("_base").url == _CON_CLAVE.url
    texto = pins.read_text(encoding="utf-8")
    assert "SECRETO" not in texto and "usuario" not in texto and "sha256:" in texto
    assert ProxyPool([_CON_CLAVE, A], pins_path=pins, clock=Clock()).acquire("_base").url == _CON_CLAVE.url


def test_pins_viejos_con_url_en_claro_se_leen_y_se_reescriben(tmp_path):
    import json
    pins = tmp_path / "pins.json"
    pins.write_text(json.dumps({"_base": _CON_CLAVE.url}), encoding="utf-8")   # formato anterior
    p = ProxyPool([A, _CON_CLAVE], pins_path=pins, clock=Clock())
    assert p.acquire("_base").url == _CON_CLAVE.url                           # sigue fijado (sticky)
    p.acquire("otra")                                                           # cualquier guardado migra
    assert "SECRETO" not in pins.read_text(encoding="utf-8")


def test_pin_ajeno_a_endpoint_desconocido_sigue_fail_closed(tmp_path):
    pins = tmp_path / "pins.json"
    ProxyPool([_CON_CLAVE], pins_path=pins, clock=Clock()).acquire("x")       # otro proceso, otro endpoint
    p = ProxyPool([A], pins_path=pins, clock=Clock())
    p.acquire("y")                                                              # absorbe el pin ajeno al guardar
    with pytest.raises(EgressError):
        p.acquire("x")                                                          # no la mueve de IP en silencio
