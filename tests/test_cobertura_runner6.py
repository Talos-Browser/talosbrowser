"""Cobertura del runner: liquidación del captcha (RN-02: un captcha no resuelto jamás es éxito), caminos semánticos
de ``_act``, certificación, reanudación con redirección al login y señales del resultado. Sin Chromium."""
from __future__ import annotations

import types

import pytest
from _fakes import FakeCaptcha, FakeLocator
from test_cobertura_runner import CPage, RPage, _install_browser, _talos, _write_recipe

from talos import runner as R
from talos.captcha.engine import PENDING_ATTR
from talos.journal import Journal
from talos.recipe import Recipe, Step
from talos.runner import RecipeRunner, RunResult, _StepError


def _rr(tmp_path, **cfg):
    return RecipeRunner(_talos(tmp_path, **cfg))


# --------------------------------------------------------------------------------------------------
# RunResult
# --------------------------------------------------------------------------------------------------
def test_runresult_found_y_empty_no_cuentan_vacios_ni_data_ausente():
    assert RunResult("r", "q", ok=True, data=None).found == 0 and RunResult("r", "q", ok=True).empty is True
    r = RunResult("r", "q", ok=True, data={"a": None, "b": "  ", "c": [], "d": {}, "e": 0, "f": "x"})
    assert r.found == 2 and r.empty is False                              # 0 SÍ es un dato; lista vacía no
    assert RunResult("r", "q", ok=True, data={"a": None}).empty is True


# --------------------------------------------------------------------------------------------------
# captcha pendiente: verificación de que el paso lo envió
# --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("valor,esperado", [
    ("abc", True),            # el input sigue con la misma respuesta → el paso NO envió
    ("otra", False),          # cambió → la página sí avanzó
    (None, False),            # ya no hay input → la página cambió (se envió)
    (123, None),              # tipo inesperado → no se sabe
])
def test_pending_still_there(valor, esperado):
    page = RPage(handlers={PENDING_ATTR: valor})
    assert RecipeRunner._pending_still_there(page, "abc") is esperado


def test_pending_still_there_contexto_destruido_es_no_se_sabe():
    page = RPage(handlers={PENDING_ATTR: RuntimeError("Execution context was destroyed")})
    assert RecipeRunner._pending_still_there(page, "abc") is None


def _settle(tmp_path, monkeypatch, *, still, again, final=False, confirmed=False, pending=True):
    rr = _rr(tmp_path)
    monkeypatch.setattr(RecipeRunner, "_pending_still_there", staticmethod(lambda page, ans: still))
    import talos.captcha.detector as D

    def _detect(page):
        if isinstance(again, Exception):
            raise again
        return types.SimpleNamespace(is_text=again)

    monkeypatch.setattr(D, "detect", _detect)
    meta = {"captcha": {"pending": pending, "solved": False, "answer": "abc"}}
    rr._settle_captcha(RPage(), meta, confirmed=confirmed, final=final)
    return meta["captcha"]


def test_settle_sin_captcha_o_sin_pendiente_no_toca_nada(tmp_path):
    rr = _rr(tmp_path)
    meta: dict = {}
    rr._settle_captcha(RPage(), meta)
    assert meta == {}
    meta2 = {"captcha": {"pending": False, "solved": False}}
    rr._settle_captcha(RPage(), meta2, final=True)
    assert meta2["captcha"] == {"pending": False, "solved": False}


def test_settle_testigo_de_submit_confirma(tmp_path, monkeypatch):
    cap = _settle(tmp_path, monkeypatch, still=True, again=True, confirmed=True)
    assert cap["solved"] is True and cap["pending"] is False and cap["reason"] == "aceptado:testigo"


def test_settle_el_paso_no_envio_sigue_pendiente_y_al_final_es_no_resuelto(tmp_path, monkeypatch):
    cap = _settle(tmp_path, monkeypatch, still=True, again=False)
    assert cap["pending"] is True and cap["solved"] is False             # un paso intermedio: aún puede enviarlo otro
    cap = _settle(tmp_path, monkeypatch, still=True, again=False, final=True)
    assert cap == {"pending": False, "solved": False, "answer": "abc", "reason": "sin_envio"}   # RN-02


def test_settle_pagina_cambio_acepta_solo_si_ya_no_hay_captcha_de_texto(tmp_path, monkeypatch):
    assert _settle(tmp_path, monkeypatch, still=False, again=False)["reason"] == "aceptado"
    assert _settle(tmp_path, monkeypatch, still=False, again=False)["solved"] is True
    rech = _settle(tmp_path, monkeypatch, still=False, again=True)
    assert rech["solved"] is False and rech["reason"] == "rechazado"      # el captcha reapareció: NO es éxito
    nov = _settle(tmp_path, monkeypatch, still=None, again=RuntimeError("detector roto"))
    assert nov["solved"] is False and nov["reason"] == "no_verificable"   # ante la duda, no resuelto


def test_settle_networkidle_que_cuelga_no_impide_decidir(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    monkeypatch.setattr(RecipeRunner, "_pending_still_there", staticmethod(lambda p, a: True))
    page = RPage()
    page.wait_for_load_state = lambda s: (_ for _ in ()).throw(RuntimeError("colgado"))
    meta = {"captcha": {"pending": True, "solved": False, "answer": "x"}}
    rr._settle_captcha(page, meta, final=True)
    assert meta["captcha"]["reason"] == "sin_envio"


def test_captcha_unused_y_failed():
    meta = {"captcha": {"pending": True, "solved": False}}
    RecipeRunner._captcha_unused(meta, "staged")
    assert meta["captcha"]["unused"] is True and meta["captcha"]["reason"] == "no_usado:staged"
    RecipeRunner._captcha_unused({}, "x")                                  # sin captcha: no-op
    assert RecipeRunner._captcha_failed(meta["captcha"]) is False           # «no usado» no bloquea un «ya hecho»
    assert RecipeRunner._captcha_failed({"solved": False}) is True
    assert RecipeRunner._captcha_failed({"solved": False, "pending": True}) is False
    assert RecipeRunner._captcha_failed(None) is False


def test_solve_captcha_motor_viejo_sin_modo_llenado_no_se_llama(tmp_path):
    t = _talos(tmp_path)

    class _Viejo:
        llamado = False

        def maybe_solve(self, page, success_check=None):
            _Viejo.llamado = True
            return {"solved": True}

    t.captcha = _Viejo()
    cap = RecipeRunner(t)._solve_captcha(RPage(), fill_only=True)
    assert cap == {"solved": False, "reason": "motor_sin_modo_llenado", "attempts": 0}
    assert _Viejo.llamado is False                    # pulsaría el submit FUERA del ledger: fail-closed


def test_solve_captcha_recaptcha_delegado_al_servicio(tmp_path):
    t = _talos(tmp_path)
    t.captcha = FakeCaptcha({"solved": False, "reason": "requiere_servicio:recaptcha", "attempts": 0})
    t.recaptcha_solver = types.SimpleNamespace(solve=lambda page: {"ok": True, "reason": "token", "rounds": 2})
    cap = RecipeRunner(t)._solve_captcha(RPage())
    assert cap["solved"] is True and cap["reason"] == "recaptcha:token" and cap["attempts"] == 2
    t.recaptcha_solver = types.SimpleNamespace(solve=lambda page: {"ok": False, "reason": "timeout"})
    assert RecipeRunner(t)._solve_captcha(RPage())["solved"] is False       # servicio que no resuelve = no resuelto


def test_captcha_fill_only_segun_los_pasos_posteriores():
    r = Recipe("c", start_url="https://p/")
    r.goto("https://p/").add_step("captcha")
    assert RecipeRunner._captcha_fill_only(r, 1, r.steps[1]) is False       # captcha al final: el motor envía (histórico)
    r.click("Buscar", selector="#b")
    assert RecipeRunner._captcha_fill_only(r, 1, r.steps[1]) is True        # un clic después: él envía
    ext = Step(action="captcha")
    assert RecipeRunner._captcha_fill_only(r, 1, ext) is True               # paso ajeno a la receta: lo seguro, no pulsar
    r.login_steps = [Step(action="captcha"), Step(action="click", selector="#in")]
    assert RecipeRunner._captcha_fill_only(r, -1, r.login_steps[0]) is True
    r.login_steps = [Step(action="captcha")]
    assert RecipeRunner._captcha_fill_only(r, -1, r.login_steps[0]) is False
    rw = _write_recipe()
    rw.steps.insert(2, Step(action="captcha"))
    assert RecipeRunner._captcha_fill_only(rw, 2, rw.steps[2]) is True      # receta de escritura: submit por el ledger


# --------------------------------------------------------------------------------------------------
# _act: caminos semánticos directos (sin selector cacheable)
# --------------------------------------------------------------------------------------------------
def _sem(monkeypatch, page, **fns):
    monkeypatch.setattr(R, "resolve_selector", lambda *a, **k: None)
    monkeypatch.setattr(R, "resolve_selector_discover", lambda *a, **k: (None, None))   # heal_fingerprint (defecto)
    for k, v in fns.items():
        monkeypatch.setattr(R.L, k, v)


def _meta(write=True):
    return {"selector_sources": {}, "field_rungs": {}, "captcha": None, "write_recipe": write}


def test_act_fill_semantico_escribe_audita_y_relee_el_eco(tmp_path, monkeypatch):
    page = RPage({"#x": [{"value": ""}]})
    loc = FakeLocator(page, "#x", page.dom["#x"])
    _sem(monkeypatch, page, field=lambda root, target: loc)
    rr = _rr(tmp_path)
    r = Recipe("r")
    st = Step(action="fill", target="Cédula", value="{query}")
    meta = _meta()
    assert rr._act(page, r, 0, st, {"query": "123"}, meta) is None
    assert meta["selector_sources"][0] == "semantic-direct" and meta["submitted"]["fills"]["Cédula"] == "123"
    # el campo no «pegó» el valor: el eco semántico lo detecta (RN-02) en vez de dar el write por bueno
    loc.fill = lambda v: None
    page.dom["#x"][0]["value"] = ""
    with pytest.raises(_StepError, match="eco no coincide"):
        rr._act(page, r, 0, st, {"query": "123"}, _meta())
    st2 = Step(action="fill", target="Cédula", value="1", expect={"kind": "value", "sel": "#x", "eq": "9"})
    with pytest.raises(_StepError, match="expect no se cumplió"):
        rr._act(page, r, 0, st2, {}, _meta())


def test_act_click_semantico_marca_despacho_y_sin_elemento_falla(tmp_path, monkeypatch):
    page = RPage({})
    _sem(monkeypatch, page, button=lambda *a: None, smart_click=lambda root, target: True)
    rr = _rr(tmp_path)
    meta = _meta()
    meta["_submitting"] = True
    st = Step(action="click", target="Enviar")
    assert rr._act(page, Recipe("r"), 0, st, {}, meta) is None
    assert meta["_submit_dispatched"] is True and meta["selector_sources"][0] == "semantic-direct"
    monkeypatch.setattr(R.L, "smart_click", lambda root, target: False)
    meta2 = _meta()
    meta2["_submitting"] = True
    with pytest.raises(_StepError, match="no se pudo resolver el elemento"):
        rr._act(page, Recipe("r"), 0, st, {}, meta2)
    assert meta2["_submit_dispatched"] is True                              # falso-ambiguo por doctrina


def test_act_select_semantico_value_etiqueta_eco_y_expect(tmp_path, monkeypatch):
    page = RPage({})
    el = {"value": "", "selected_label": ""}
    sel = FakeLocator(page, "#s", [el])
    _sem(monkeypatch, page, select_field=lambda root, target: sel)
    rr = _rr(tmp_path)
    st = Step(action="select", target="Ciudad", value="Bogotá")
    sel.select_option = lambda label=None, value=None: el.update(selected_label=label or value or "", value="BOG")
    assert rr._act(page, Recipe("r"), 0, st, {}, _meta()) is None
    assert el["selected_label"] == "Bogotá"
    # el desplegable no quedó en lo pedido → falla el paso, no se cree escrito
    sel.select_option = lambda label=None, value=None: el.update(selected_label="Otra", value="OTR")
    with pytest.raises(_StepError, match="SELECT semántico no pegó"):
        rr._act(page, Recipe("r"), 0, st, {}, _meta())
    st2 = Step(action="select", target="Ciudad", value="x", expect={"kind": "count", "sel": "#s", "eq": "9"})
    with pytest.raises(_StepError, match="expect no se cumplió"):
        rr._act(page, Recipe("r"), 0, st2, {}, _meta())

    calls = []

    def _label_falla(*a, label=None):
        calls.append((a, label))
        if label is not None:
            raise RuntimeError("sin etiqueta")
        el.update(selected_label=a[0])

    sel.select_option = _label_falla
    el.update(selected_label="Bogotá")
    rr._act(page, Recipe("r"), 0, st, {}, _meta())
    assert calls == [((), "Bogotá"), (("Bogotá",), None)]                   # 1º por etiqueta; si falla, posicional


def test_act_placeholder_sin_resolver_no_escribe_nada(tmp_path):
    page = RPage({"#x": [{}]})
    st = Step(action="fill", selector="#x", value="{fecha}")
    with pytest.raises(_StepError, match="sin resolver"):
        _rr(tmp_path)._act(page, Recipe("r"), 0, st, {}, _meta())
    assert page.actions == []


def test_act_sin_resolver_cualquier_accion_es_error_generico(tmp_path, monkeypatch):
    _sem(monkeypatch, RPage({}), field=lambda root, t: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(_StepError, match="no se pudo resolver"):
        _rr(tmp_path)._act(RPage({}), Recipe("r"), 0, Step(action="fill", target="a", value="b"), {}, _meta())
    _sem(monkeypatch, RPage({}))
    with pytest.raises(_StepError, match="no se pudo resolver"):
        _rr(tmp_path)._act(RPage({}), Recipe("r"), 0, Step(action="press", target="a", value="Enter"), {}, _meta())


# --------------------------------------------------------------------------------------------------
# _run_impl de punta a punta: certificación, redirect, reanudación, evidencia
# --------------------------------------------------------------------------------------------------
_H = {"checkValidity": True, "aria-invalid": []}


def test_certificacion_gate_ok_persiste_el_hash_y_nunca_es_exito(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#e": [{}]}, handlers=dict(_H))
    _install_browser(monkeypatch, page)
    r = _write_recipe(submit_gate={"require_certification": True})
    res = RecipeRunner(_talos(tmp_path)).run(r, "1", submit_ledger=tmp_path / "l")
    assert res.ok is False and "CERTIFICADA" in res.error                   # staged: jamás se confunde con envío
    assert res.meta["submit_outcome"] == "staged" and ("click", "#e") not in page.actions
    assert res.updated_recipe.meta["certified_hash"] == res.updated_recipe.structural_hash()


def test_certificacion_gate_rojo_no_persiste_nada(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#e": [{}]}, handlers={"checkValidity": True, "aria-invalid": ["roto"]})
    _install_browser(monkeypatch, page)
    r = _write_recipe(submit_gate={"require_certification": True})
    res = RecipeRunner(_talos(tmp_path)).run(r, "1", submit_ledger=tmp_path / "l")
    assert res.ok is False and res.quarantined is True and "recipe_uncertified" in res.error
    assert "certified_hash" not in res.updated_recipe.meta


def test_receta_ya_certificada_envia_de_verdad(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#e": [{}]}, handlers=dict(_H))
    _install_browser(monkeypatch, page)
    r = _write_recipe(submit_gate={"require_certification": True, "confirm_timeout_ms": 500})
    r.meta["certified_hash"] = r.structural_hash()
    res = RecipeRunner(_talos(tmp_path)).run(r, "1", submit_ledger=tmp_path / "l")
    assert ("click", "#e") in page.actions and res.meta.get("certifying") is None
    assert res.ambiguous is True                                           # sin testigo declarado: ambiguo, no éxito


def test_run_con_submit_terminal_devuelve_el_resultado_del_submit(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#e": [{}]}, handlers={"checkValidity": True, "aria-invalid": ["roto"]})
    _install_browser(monkeypatch, page)
    res = RecipeRunner(_talos(tmp_path)).run(_write_recipe(), "1", submit_ledger=tmp_path / "l")
    assert res.quarantined is True and res.error.startswith("cuarentena: gate")
    assert res.meta["submit_outcome"] == "quarantined" and ("click", "#e") not in page.actions


def test_redirect_al_login_hace_un_solo_reintento_del_goto(monkeypatch, tmp_path):
    page = CPage({"#d": [{"text": "V"}], "#u": [{}], "#entrar": [{}]})
    visitas = []

    def _goto(url):
        visitas.append(url)
        page.url = "https://p/login" if len(visitas) == 1 else url      # la 1ª cae al login, la 2ª ya con sesión

    page.on_goto = _goto
    _install_browser(monkeypatch, page)
    r = Recipe("rd", start_url="https://p/dato", logged_in_when="#avatar", session_check="redirect",
               login_when="url:/login")
    r.goto("https://p/dato")
    r.add_field("dato", "d", selector="#d", optional=False)
    r.login_steps = [Step(action="fill", selector="#u", value="x"), Step(action="click", selector="#entrar")]
    res = RecipeRunner(_talos(tmp_path)).run(r, "q")
    assert res.ok is True and res.data == {"dato": "V"}
    assert visitas == ["https://p/dato", "https://p/dato"]                  # el destino se reintenta UNA vez
    assert ("click", "#entrar") in page.actions


def test_redirect_que_sigue_en_login_tras_reintentar_avisa_y_no_entra_en_bucle(monkeypatch, tmp_path, caplog):
    page = CPage({"#d": [{"text": "V"}], "#u": [{}], "#entrar": [{}]})
    visitas = []
    page.on_goto = lambda url: (visitas.append(url), setattr(page, "url", "https://p/login"))
    _install_browser(monkeypatch, page)
    r = Recipe("rd", start_url="https://p/dato", logged_in_when="#avatar", session_check="redirect",
               login_when="url:/login")
    r.goto("https://p/dato")
    r.login_steps = [Step(action="click", selector="#entrar")]
    with caplog.at_level("WARNING"):
        RecipeRunner(_talos(tmp_path)).run(r, "q")
    assert len(visitas) == 2 and "sigue en el inicio de sesión" in caplog.text


def test_reanudar_rebobina_y_el_journal_sin_hash_lo_recibe(monkeypatch, tmp_path):
    page = CPage({"#d": [{"text": "V"}]})
    _install_browser(monkeypatch, page)
    j = Journal("lec", "q")
    assert j.recipe_hash is None
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x")
    r.add_field("dato", "d", selector="#d", optional=False)
    res = RecipeRunner(_talos(tmp_path)).run(r, "q", journal=j)
    assert res.ok is True and j.recipe_hash == r.structural_hash()


def test_checkpoint_se_guarda_en_cada_paso(monkeypatch, tmp_path):
    page = CPage({"#d": [{"text": "V"}]})
    _install_browser(monkeypatch, page)
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x")
    r.add_field("dato", "d", selector="#d", optional=False)
    cp = tmp_path / "cp.json"
    res = RecipeRunner(_talos(tmp_path)).run(r, "q", checkpoint_path=cp)
    assert res.ok is True and cp.exists()
    j2 = Journal.load_or_new(cp, "lec", "q", r.structural_hash())
    assert j2.is_done(0)                                                   # lo hecho sobrevive a un proceso nuevo


def test_evidencia_de_error_que_no_se_puede_capturar_no_tapa_el_error_original(monkeypatch, tmp_path):
    page = CPage({"#d": [{"text": "V"}]})
    page.content = lambda: (_ for _ in ()).throw(RuntimeError("page muerta"))
    _install_browser(monkeypatch, page)
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x").click("Falta", selector="#falta")
    t = _talos(tmp_path)
    t.capture_evidence = True
    res = RecipeRunner(t).run(r, "q")
    assert res.ok is False and res.evidence is None and res.error          # el error real se conserva


def test_evidencia_ok_se_sella_en_la_cadena_de_procedencia(monkeypatch, tmp_path):
    page = CPage({"#d": [{"text": "V"}]})
    _install_browser(monkeypatch, page)
    sellos = []
    rr = _rr(tmp_path)
    rr.talos.capture_evidence = True
    monkeypatch.setattr(rr, "_seal_evidence", lambda recipe, q, ev, ok: sellos.append((recipe.name, q, ev.sha256, ok)))
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x")
    r.add_field("dato", "d", selector="#d", optional=False)
    res = rr.run(r, "q")
    assert res.ok is True and sellos == [("lec", "q", res.evidence.sha256, True)]


def test_reconcile_writeset_con_locator_que_revienta_no_afirma_discrepancia(tmp_path):
    rr = _rr(tmp_path)
    page = RPage({})
    page.locator = lambda s: (_ for _ in ()).throw(RuntimeError("x"))
    meta = {"submitted": {"trace": [{"idx": 0, "action": "fill", "selector": "#c", "value": "a"}]}}
    assert rr._reconcile_writeset(page, meta, {}) == []


def test_save_journal_con_ruta_persiste(tmp_path):
    j = Journal("r", "q")
    RecipeRunner._save_journal(j, None)                                    # sin ruta: no-op
    p = tmp_path / "j.json"
    RecipeRunner._save_journal(j, p)
    assert p.exists()
