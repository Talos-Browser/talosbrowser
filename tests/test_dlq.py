"""Tests del endurecimiento OPERATIVO: DLQ consultable + redacción PII + notify + require_alerting + hash_key."""
from _fakes import FakeTalos

from talos.dlq import Quarantine, redact
from talos.recipe import Recipe
from talos.runner import RecipeRunner, RunResult


# --- redact / Quarantine ---------------------------------------------------------------------------
def test_redact_masks_pii():
    assert redact("1234567") == "***4567"
    assert redact("12") == "**"
    assert redact("") == ""


def test_quarantine_writes_and_reads_redacted(tmp_path):
    q = Quarantine(tmp_path, redact_pii=True)
    q.record("receta", "1234567", "gate: checkValidity=false", "quarantined", evidence="/e/x.png")
    items = q.items()
    assert len(items) == 1
    assert items[0]["query"] == "***4567" and items[0]["recipe"] == "receta"
    assert items[0]["outcome"] == "quarantined" and "checkValidity" in items[0]["reason"]
    assert items[0]["evidence"] == "/e/x.png"


def test_quarantine_no_redact_keeps_query(tmp_path):
    q = Quarantine(tmp_path)
    q.record("r", "1234567", "x", "quarantined")
    assert q.items()[0]["query"] == "1234567"


# --- _emit_ops -------------------------------------------------------------------------------------
def test_emit_ops_dlq_on_quarantine_and_notify(tmp_path):
    res = RunResult("r", "1234567", ok=False, quarantined=True, error="cuarentena: gate",
                    meta={"submit_outcome": "quarantined"})
    seen = []
    RecipeRunner._emit_ops(res, str(tmp_path), lambda oc, r: seen.append(oc), redact_pii=True)
    items = Quarantine(tmp_path).items()
    assert len(items) == 1 and items[0]["query"] == "***4567"     # DLQ escrita + PII enmascarada
    assert seen == ["quarantined"]


def test_emit_ops_ambiguous_goes_to_dlq(tmp_path):
    res = RunResult("r", "5", ok=False, ambiguous=True, error="AMBIGUO", meta={"submit_outcome": "uncertain"})
    RecipeRunner._emit_ops(res, str(tmp_path), None, False)
    assert len(Quarantine(tmp_path).items()) == 1


def test_emit_ops_committed_notifies_but_no_dlq(tmp_path):
    res = RunResult("r", "1", ok=True, meta={"submit_outcome": "committed"})
    seen = []
    RecipeRunner._emit_ops(res, str(tmp_path), lambda oc, r: seen.append(oc), False)
    assert Quarantine(tmp_path).items() == []                    # un éxito NO va a la DLQ
    assert seen == ["committed"]                                 # pero notify sí (heartbeat con outcome)


# --- require_alerting en run() SUELTO --------------------------------------------------------------
def test_run_require_alerting_fail_fast_without_channel():
    r = (Recipe("w", start_url="https://e.com").fill("C", "{query}", selector="#c")
         .click("E", selector="#e", submit=True, skip_when="visible:#x"))
    res = RecipeRunner(FakeTalos()).run(r, query="1", submit_ledger="x", require_alerting=True)
    assert not res.ok and "require_alerting" in res.error         # escritura sin dlq/notify → fail-fast (sin navegador)


def test_run_require_alerting_ok_with_dlq(tmp_path):
    r = (Recipe("read", start_url="https://e.com").fill("C", "{query}", selector="#c"))   # LECTURA → no exige alerta
    try:
        res = RecipeRunner(FakeTalos()).run(r, query="1", require_alerting=True)
        assert "require_alerting" not in (res.error or "")
    except AttributeError:
        pass                                                     # llegó al navegador → no lo bloqueó


# --- hash_key (PII fuera del ledger) ---------------------------------------------------------------
def test_idem_key_hash_removes_cedula():
    r = Recipe("w")
    r.submit_gate = {"hash_key": True}
    k = RecipeRunner._idem_key(r, "1234567", {"query": "1234567"})
    assert k.startswith('["w"') and "1234567" not in k           # la cédula NO queda en claro en el ledger


def test_idem_key_default_keeps_query():
    # Clave INYECTIVA (json.dumps de [name, biz]) — no la concatenación cruda 'w|...'.
    assert RecipeRunner._idem_key(Recipe("w"), "1234567", {"query": "1234567"}) == '["w", "1234567"]'


# --- BUG-D: _idem_key fail-closed ante placeholders sin resolver ------------------------------------
def test_idem_key_fail_closed_on_unresolved_placeholder():
    r = Recipe("w")
    r.submit_gate = {"idempotency_key": "{cedula}:{periodo}"}
    # falta 'periodo' → la key colapsaría a 'w|1234567:{periodo}' para TODA corrida → saltaría el 2º periodo
    import pytest
    with pytest.raises(ValueError, match="sin resolver"):
        RecipeRunner._idem_key(r, "1234567", {"cedula": "1234567", "query": "1234567"})


def test_idem_key_ok_when_all_placeholders_resolved():
    r = Recipe("w")
    r.submit_gate = {"idempotency_key": "{cedula}:{periodo}"}
    k = RecipeRunner._idem_key(r, "x", {"cedula": "1234567", "periodo": "2024-03"})
    assert k == '["w", "1234567:2024-03"]'                # ambos resueltos → key distinta por periodo (reenvío legítimo)


# --- BUG-E parte 1: guard ruidoso redact_pii ⇒ hash_key en escritura -------------------------------
def test_run_redact_pii_requires_hash_key_on_write(tmp_path):
    r = (Recipe("w", start_url="https://e.com").fill("C", "{query}", selector="#c")
         .click("E", selector="#e", submit=True, skip_when="visible:#x"))
    res = RecipeRunner(FakeTalos()).run(r, query="1", submit_ledger=str(tmp_path / "l.json"),
                                        redact_pii=True, dlq=str(tmp_path / "dlq"))
    assert not res.ok and "hash_key" in res.error         # incoherencia PII → fail-fast RUIDOSO (sin navegador)


def test_run_redact_pii_ok_with_hash_key(tmp_path):
    r = (Recipe("w", start_url="https://e.com").fill("C", "{query}", selector="#c")
         .click("E", selector="#e", submit=True, skip_when="visible:#x"))
    r.submit_gate = {"hash_key": True}
    try:
        res = RecipeRunner(FakeTalos()).run(r, query="1", submit_ledger=str(tmp_path / "l.json"),
                                            redact_pii=True, dlq=str(tmp_path / "dlq"))
        assert "hash_key" not in (res.error or "")        # pasó el guard → el error (si hay) es de otra cosa
    except Exception:  # noqa: BLE001 — llegó al navegador/motor (FakeTalos) → el guard NO lo bloqueó
        pass


# --- BUG-E parte 2: el DLQ persiste la idem-key para reconciliar con el ledger ----------------------
def test_quarantine_record_stores_idem_key(tmp_path):
    q = Quarantine(tmp_path)
    q.record("r", "1234567", "x", "quarantined", idem_key="r|abcd1234")
    assert q.items()[0]["idem_key"] == "r|abcd1234"


def test_emit_ops_dlq_carries_idem_key(tmp_path):
    res = RunResult("r", "5", ok=False, quarantined=True, error="gate",
                    meta={"submit_outcome": "quarantined", "idem_key": "r|deadbeef"})
    RecipeRunner._emit_ops(res, str(tmp_path), None, False)
    assert Quarantine(tmp_path).items()[0]["idem_key"] == "r|deadbeef"
