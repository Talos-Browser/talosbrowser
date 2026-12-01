"""Tests del protocolo de submit a nivel runner (F3): idempotency key, guarda tri-estado (fail-closed),
fail-fast del ledger obligatorio, fail-closed ante ledger corrupto. Sin navegador (el fail-fast retorna antes)."""
import pytest
from _fakes import FakePage, FakeTalos

from talos.recipe import Recipe
from talos.runner import RecipeRunner


def _write_recipe():
    return (Recipe("w", start_url="https://e.com")
            .fill("Cédula", "{query}", selector="#c")
            .click("Enviar", selector="#e", submit=True, skip_when="visible:#radicado"))


def test_idem_key_default_is_recipe_and_query():
    # Clave INYECTIVA (json.dumps de [name, biz]) — no la concatenación cruda con '|' (colisionable).
    assert RecipeRunner._idem_key(Recipe("w"), "123", {"query": "123"}) == '["w", "123"]'


def test_idem_key_from_template_supports_period():
    r = Recipe("w")
    r.submit_gate = {"idempotency_key": "{cedula}:{periodo}"}
    assert RecipeRunner._idem_key(r, "x", {"cedula": "999", "periodo": "2026"}) == '["w", "999:2026"]'


def test_idem_key_is_injective_no_pipe_collision():
    # (name='x', biz='a|b') y (name='x|a', biz='b') colisionaban en 'x|a|b' con la concatenación cruda.
    r1 = Recipe("x")
    r2 = Recipe("x|a")
    k1 = RecipeRunner._idem_key(r1, "a|b", {"query": "a|b"})
    k2 = RecipeRunner._idem_key(r2, "b", {"query": "b"})
    assert k1 != k2


def test_eval_guard_ex_is_tristate():
    run = RecipeRunner(FakeTalos())
    page = FakePage(dom={"#a": [{"visible": True}]}, url="http://x/enviar")
    assert run._eval_guard_ex(page, "visible:#a", {}) is True
    assert run._eval_guard_ex(page, "absent:#a", {}) is False
    assert run._eval_guard_ex(page, "url:enviar", {}) is True
    assert run._eval_guard_ex(page, "bogus:algo", {}) is None      # forma desconocida → UNKNOWN (no fail-open)


def test_eval_guard_ex_eval_error_is_unknown():
    class Boom:
        def locator(self, s):
            raise RuntimeError("no DOM")
    assert RecipeRunner(FakeTalos())._eval_guard_ex(Boom(), "visible:#a", {}) is None


def test_run_fails_fast_when_write_recipe_has_no_ledger():
    # receta de ESCRITURA sin submit_ledger → fail-fast ANTES de lanzar navegador (no convención)
    res = RecipeRunner(FakeTalos()).run(_write_recipe(), query="123")
    assert not res.ok and "submit_ledger" in res.error


def test_run_fails_closed_on_corrupt_ledger(tmp_path):
    p = tmp_path / "ledger.json"
    p.write_text("{corrupto", encoding="utf-8")
    res = RecipeRunner(FakeTalos()).run(_write_recipe(), query="123", submit_ledger=str(p))
    assert not res.ok and "corrupto" in res.error


def test_read_recipe_needs_no_ledger():
    # receta de LECTURA (sin submit) NO exige ledger: pasa el fail-fast y llega al lanzamiento del navegador
    # (FakeTalos sin config → AttributeError). Ese crash PRUEBA que el ledger no la bloqueó.
    r = Recipe("read", start_url="https://e.com").fill("C", "{query}", selector="#c")
    try:
        res = RecipeRunner(FakeTalos()).run(r, query="1")
        assert "submit_ledger" not in (res.error or "")
    except AttributeError:
        pass                                              # llegó al navegador → NO lo bloqueó el ledger


def test_param_patterns_quarantine_malformed_query_without_browser():
    r = _write_recipe()
    r.param_patterns = {"query": r"^\d{6,10}$"}
    res = RecipeRunner(FakeTalos()).run(r, query="abc", submit_ledger="irrelevante")  # L0 retorna antes del ledger
    assert res.quarantined and "malformado" in res.error and res.meta.get("bad_params") == ["query"]


def test_param_patterns_good_query_passes_L0():
    r = Recipe("read", start_url="https://e.com").fill("C", "{query}", selector="#c")
    r.param_patterns = {"query": r"^\d{6,10}$"}
    try:
        res = RecipeRunner(FakeTalos()).run(r, query="1234567")
        assert "malformado" not in (res.error or "")
    except AttributeError:
        pass                                              # cédula válida → pasó L0 → llegó al navegador
