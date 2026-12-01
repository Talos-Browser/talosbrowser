"""Tests del harness de evaluación (P10): classify_result (monitoreo de prod) + GoldenStore (carga del corpus)."""
import json
from types import SimpleNamespace

from talos.classify import (ACCURACY, BLOCKED, COST, DRIFT, OK, STRUCTURAL, classify_batch, classify_result)
from talos.evalrunner import GoldenStore


def _res(ok=True, **meta):
    return SimpleNamespace(ok=ok, meta=meta)


# --- classify_result -------------------------------------------------------------------------------
def test_classify_blocked_wins():
    assert classify_result(_res(ok=False, contract={"blocked": True}, drift=[{"field": "x"}])) == BLOCKED


def test_classify_drift():
    assert classify_result(_res(ok=True, drift=[{"field": "estado"}])) == DRIFT


def test_classify_structural_on_heal():
    assert classify_result(_res(ok=True, selector_sources={0: "healed", 1: "cached"})) == STRUCTURAL


def test_classify_structural_on_technical_fail():
    assert classify_result(_res(ok=False, contract={})) == STRUCTURAL


def test_classify_accuracy_on_unconfirmed():
    assert classify_result(_res(ok=False, contract={"unconfirmed": True})) == ACCURACY


def test_classify_cost_on_llm_heavy():
    assert classify_result(_res(ok=True, field_rungs={0: "llm", 1: "llm", 2: "cached"})) == COST


def test_classify_cost_cuenta_lo_rechazado_por_el_anclaje():
    # El LLM cobró la llamada aunque el anclaje (RN-02) descartara el valor.
    rungs = {0: "llm_rechazado:no_en_texto_visible", 1: "llm", 2: "cached"}
    assert classify_result(_res(ok=True, field_rungs=rungs)) == COST


def test_classify_ok():
    assert classify_result(_res(ok=True, field_rungs={0: "cached", 1: "kv"})) == OK


def test_classify_batch_counts():
    got = classify_batch([_res(ok=True, field_rungs={0: "cached"}),
                          _res(ok=False, contract={"blocked": True}),
                          _res(ok=True, drift=[{"field": "x"}])])
    assert got == {OK: 1, BLOCKED: 1, DRIFT: 1}


# --- GoldenStore -----------------------------------------------------------------------------------
def test_golden_store_loads_cases(tmp_path):
    cd = tmp_path / "procuraduria" / "con_resultado"
    (cd / "page").mkdir(parents=True)
    (cd / "page" / "result.html").write_text("<html><body>x</body></html>", encoding="utf-8")
    (cd / "expected.json").write_text(json.dumps({"fields": {"estado": "VIGENTE"}, "critical": ["estado"]}),
                                      encoding="utf-8")
    (cd / "case.json").write_text(json.dumps({"query": "1234567", "params": {"f": "1"}}), encoding="utf-8")
    store = GoldenStore(tmp_path)
    assert store.recipes() == ["procuraduria"]
    cases = store.cases("procuraduria")
    assert len(cases) == 1
    c = cases[0]
    assert c.name == "con_resultado" and c.query == "1234567" and c.params == {"f": "1"}
    assert c.expected["fields"]["estado"] == "VIGENTE"


def test_golden_store_empty_root(tmp_path):
    assert GoldenStore(tmp_path / "nope").recipes() == []
