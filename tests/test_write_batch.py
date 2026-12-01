"""Tests de resiliencia de lote (F6): circuit breaker por portal, clasificador sistémico-vs-dato,
RecipeBatchRunner (not_attempted, fail-fast de alerta). Sin navegador (runner FAKE inyectado)."""
import pytest

from talos.breaker import CircuitBreaker, is_systemic_failure
from talos.pool import RecipeBatchRunner
from talos.recipe import Recipe
from talos.runner import RunResult


class _FakeRunner:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def run(self, recipe, query="", **kw):
        self.calls.append(query)
        return self.results.pop(0)


def _write_recipe():
    return Recipe("w").click("Enviar", selector="#e", submit=True, skip_when="visible:#x")


# --- CircuitBreaker (puro) ------------------------------------------------------------------------
def test_breaker_opens_after_threshold_systemic():
    b = CircuitBreaker(threshold=2)
    b.record("p", systemic=True)
    assert not b.is_open("p")
    b.record("p", systemic=True)
    assert b.is_open("p")
    assert not b.is_open("q")                       # bulkhead: otro portal independiente


def test_breaker_resets_on_nonsystemic():
    b = CircuitBreaker(threshold=2)
    b.record("p", systemic=True)
    b.record("p", systemic=False)                   # éxito/dato → resetea la racha
    b.record("p", systemic=True)
    assert not b.is_open("p")


# --- clasificador sistémico vs dato ---------------------------------------------------------------
def test_is_systemic_classifier():
    assert is_systemic_failure(RunResult("w", "1", ok=False, ambiguous=True)) is True
    assert is_systemic_failure(RunResult("w", "1", ok=True, meta={"submit_outcome": "committed"})) is False
    assert is_systemic_failure(RunResult("w", "1", ok=False, meta={"submit_outcome": "already_done"})) is False
    # cuarentena por DATO (gate sin blocked) → NO sistémico
    assert is_systemic_failure(RunResult("w", "1", ok=False, quarantined=True,
                                         meta={"submit_outcome": "quarantined", "gate": {"checks": {}}})) is False
    # cuarentena por BLOQUEO del portal → sistémico
    assert is_systemic_failure(RunResult("w", "1", ok=False, quarantined=True,
                                         meta={"gate": {"checks": {"blocked": True}}})) is True
    assert is_systemic_failure(RunResult("w", "1", ok=False)) is True    # fallo técnico


# --- RecipeBatchRunner ----------------------------------------------------------------------------
def test_batch_breaker_opens_and_marks_not_attempted():
    fake = _FakeRunner([
        RunResult("w", "1", ok=False, ambiguous=True, meta={"submit_outcome": "uncertain"}),
        RunResult("w", "2", ok=False, ambiguous=True, meta={"submit_outcome": "uncertain"}),
    ])
    br = RecipeBatchRunner(talos=None, breaker_threshold=2, uniform_results=False)
    out = br.run_many(_write_recipe(), ["1", "2", "3", "4"], _runner=fake)
    assert fake.calls == ["1", "2"]                 # 3 y 4 NO se intentaron (breaker abierto)
    assert out[2]["status"] == "not_attempted" and out[3]["status"] == "not_attempted"


def test_batch_not_attempted_uniforme_son_runresult():
    fake = _FakeRunner([
        RunResult("w", "1", ok=False, ambiguous=True, meta={"submit_outcome": "uncertain"}),
        RunResult("w", "2", ok=False, ambiguous=True, meta={"submit_outcome": "uncertain"}),
    ])
    br = RecipeBatchRunner(talos=None, breaker_threshold=2)
    out = br.run_many(_write_recipe(), ["1", "2", "3", "4"], _runner=fake)
    assert all(isinstance(r, RunResult) for r in out)
    assert [r.ok for r in out] == [False] * 4          # el bucle `if r.ok` no revienta
    assert [r.query for r in out] == ["1", "2", "3", "4"]
    assert out[2].meta["batch_status"] == "not_attempted" and out[2].error


def test_batch_data_quarantine_does_not_open_breaker():
    fake = _FakeRunner([RunResult("w", str(i), ok=False, quarantined=True,
                                  meta={"submit_outcome": "quarantined", "gate": {"checks": {}}})
                        for i in range(4)])
    br = RecipeBatchRunner(talos=None, breaker_threshold=2)
    br.run_many(_write_recipe(), ["1", "2", "3", "4"], _runner=fake)
    assert fake.calls == ["1", "2", "3", "4"]        # datos malos NO abren el breaker → todos se intentan


def test_batch_item_exception_does_not_sink_batch():
    class _Boom:
        def __init__(self):
            self.calls = []

        def run(self, recipe, query="", **kw):
            self.calls.append(query)
            if query == "2":
                raise RuntimeError("revienta")
            return RunResult("w", query, ok=True, meta={"submit_outcome": "committed"})
    boom = _Boom()
    br = RecipeBatchRunner(talos=None, breaker_threshold=5, uniform_results=False)
    out = br.run_many(_write_recipe(), ["1", "2", "3"], _runner=boom)
    assert boom.calls == ["1", "2", "3"]             # el lote SIGUE tras el ítem que revienta
    assert out[1]["status"] == "error" and out[2].ok is True
    uni = RecipeBatchRunner(talos=None, breaker_threshold=5).run_many(_write_recipe(), ["1", "2", "3"],
                                                                      _runner=_Boom())
    assert isinstance(uni[1], RunResult) and uni[1].ok is False
    assert uni[1].meta["batch_status"] == "error" and uni[1].error == "revienta" and uni[1].recipe == "w"


def test_batch_requires_alerting_for_write_recipe():
    br = RecipeBatchRunner(talos=None, require_alerting=True)
    with pytest.raises(ValueError, match="alert"):
        br.run_many(_write_recipe(), ["1"], _runner=_FakeRunner([]))


def test_batch_read_recipe_no_alerting_required():
    # receta de LECTURA (sin submit) no exige alerta aunque require_alerting=True
    fake = _FakeRunner([RunResult("r", "1", ok=True)])
    br = RecipeBatchRunner(talos=None, require_alerting=True)
    out = br.run_many(Recipe("r").fill("C", "{query}", selector="#c"), ["1"], _runner=fake)
    assert len(out) == 1 and out[0].ok is True
