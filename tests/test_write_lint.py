"""Tests del lint estático de recetas de escritura (F5)."""
from talos.lint import errors, lint_write_recipe
from talos.recipe import Recipe


def _clean_write():
    r = Recipe("w", start_url="https://e.com", params=["archivo"])
    r.blocked_when = "#throttle"
    r.fill("Cédula", "{query}", selector="#c")
    r.upload("Soporte", "{archivo}", selector="#f")
    r.click("Enviar", selector="#e", submit=True, skip_when="visible:#radicado")
    return r


def test_clean_write_recipe_has_no_errors():
    assert errors(lint_write_recipe(_clean_write())) == []


def test_mutating_without_submit_is_error():
    r = Recipe("w").fill("C", "1", selector="#c")            # muta pero no marca submit
    assert any("submit" in e["msg"] for e in errors(lint_write_recipe(r)))


def test_mutating_after_submit_is_error():
    r = (Recipe("w").click("Enviar", selector="#e", submit=True, skip_when="visible:#r")
         .fill("Extra", "x", selector="#x"))
    assert any("DESPUÉS del submit" in e["msg"] for e in errors(lint_write_recipe(r)))


def test_submit_with_on_fail_retry_is_error():
    r = Recipe("w").click("Enviar", selector="#e", submit=True, skip_when="visible:#r", on_fail="retry:3")
    assert any("at-most-once" in e["msg"] for e in errors(lint_write_recipe(r)))


def test_submit_with_repeat_is_error():
    r = Recipe("w")
    r.add_step("click", target="Enviar", selector="#e", submit=True, skip_when="visible:#r",
               repeat={"until": "visible:#r", "max": 3})
    assert any("repeat" in e["msg"] for e in errors(lint_write_recipe(r)))


def test_submit_without_witness_is_warning_not_error():
    r = Recipe("w").click("Enviar", selector="#e", submit=True)   # sin skip_when ni expect_after
    iss = lint_write_recipe(r)
    assert any(i["level"] == "warning" and "testigo" in i["msg"] for i in iss)
    assert not any("testigo" in e["msg"] for e in errors(iss))    # es warning, no bloqueante


def test_press_enter_without_submit_is_warning():
    r = Recipe("w").press("Campo", "Enter", selector="#c")
    assert any("PRESS Enter" in i["msg"] for i in lint_write_recipe(r))


def test_upload_undeclared_param_is_warning():
    r = (Recipe("w", params=[]).upload("S", "{archivo}", selector="#f")
         .click("E", selector="#e", submit=True, skip_when="visible:#r"))
    assert any("no declarado" in i["msg"] for i in lint_write_recipe(r))


def test_missing_blocked_when_is_warning():
    r = Recipe("w").click("Enviar", selector="#e", submit=True, skip_when="visible:#r")
    assert any("blocked_when" in i["msg"] for i in lint_write_recipe(r))
