"""Cobertura de ``talos.metrics``: logger estructurado, contadores y resumen."""
from __future__ import annotations

import json
import logging

from talos import metrics
from talos.metrics import Metrics, get_logger, log_kv


def test_get_logger_antepone_espacio_de_nombres_y_respeta_el_propio():
    assert get_logger("engine").name == "talos.engine"
    assert get_logger("talos").name == "talos"
    assert get_logger("talos.x").name == "talos.x"
    # La raíz queda configurada una vez, con un solo handler y sin propagar.
    root = logging.getLogger("talos")
    n = len(root.handlers)
    get_logger("otro")
    assert len(root.handlers) == n >= 1
    assert root.propagate is False


def test_ensure_root_configured_es_idempotente(monkeypatch):
    root = logging.getLogger("talos")
    antes = list(root.handlers)
    monkeypatch.setattr(metrics, "_CONFIGURED", False)
    metrics._ensure_root_configured()
    # Ya había handler: no agrega otro; solo marca configurado.
    assert root.handlers == antes
    assert metrics._CONFIGURED is True


def test_log_kv_entrecomilla_valores_con_espacios_o_igual(caplog):
    lg = logging.getLogger("talos.test_kv")
    lg.propagate = True
    try:
        with caplog.at_level(logging.INFO, logger="talos.test_kv"):
            log_kv(lg, logging.INFO, "ev", a="x y", b="p=q", c=3, d=None)
    finally:
        lg.propagate = False
    msg = caplog.records[-1].getMessage()
    assert msg == "event=ev a='x y' b='p=q' c=3 d=None"


def test_metrics_vacio_no_divide_por_cero():
    s = Metrics().summary()
    assert s == {"totals": {"queries": 0, "ok": 0, "success_rate": 0.0},
                 "sources": {}, "solvers": {}}


def test_record_y_summary_agregan_por_fuente_y_solver():
    m = Metrics()
    m.record("a", ok=True, captcha_attempts=2, latency_ms=100.0, solver="ocr")
    m.record("a", ok=False, captcha_attempts=0, latency_ms=201.0, solver="ocr")
    m.record("b", ok=True, latency_ms=10.0)
    s = m.summary()
    assert s["totals"] == {"queries": 3, "ok": 2, "success_rate": 2 / 3}
    a = s["sources"]["a"]
    assert (a["queries"], a["ok"], a["success_rate"]) == (2, 1, 0.5)
    assert a["avg_captcha_attempts"] == 1.0
    assert a["avg_latency_ms"] == 150.5
    assert s["sources"]["b"]["avg_captcha_attempts"] == 0.0
    # Intentos: max(2,1) + max(0,1) = 3; resueltos solo cuando ok.
    assert s["solvers"] == {"ocr": {"attempts": 3, "solved": 1, "solve_rate": 1 / 3}}


def test_to_json_es_el_resumen_y_conserva_acentos_y_reset_vacia():
    m = Metrics()
    m.record("fuente_ñ", ok=True)
    out = m.to_json(indent=None)
    assert "\n" not in out and "fuente_ñ" in out
    assert json.loads(out) == m.summary()
    assert "\n" in m.to_json()
    m.reset()
    assert m.summary()["totals"]["queries"] == 0
    assert m.summary()["sources"] == {} and m.summary()["solvers"] == {}


def test_record_emite_linea_estructurada(caplog):
    m = Metrics()
    m._logger.propagate = True
    try:
        with caplog.at_level(logging.INFO, logger="talos.metrics"):
            m.record("s", ok=True, captcha_attempts=1, latency_ms=1.234, solver="x")
    finally:
        m._logger.propagate = False
    msg = caplog.records[-1].getMessage()
    assert "event=record" in msg and "source=s" in msg and "latency_ms=1.23" in msg
    assert "solver=x" in msg
