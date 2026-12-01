"""RN-02 en el runner. Una guarda (``when``/``until``/``expect_before``) de forma desconocida no cuenta
como verdadera; ``repeat`` que agota ``max`` sin cumplir su ``until`` queda anotado; un ``param_patterns`` que no
compila no deja pasar el parámetro. Todo sin navegador."""
import pytest
from _fakes import FakePage, FakeTalos

from talos import Config
from talos.recipe import Recipe, Step
from talos.runner import RecipeRunner, _StepError


def _rr(**cfg):
    t = FakeTalos()
    t.config = Config(**cfg)
    return RecipeRunner(t)


# ---- 1. guardas de forma desconocida ----------------------------------------------------------------------
def test_when_de_forma_desconocida_no_cuenta_como_verdadero():
    rr = _rr()
    page = FakePage(dom={"#a": [{"visible": True}]}, url="https://e.test/ok")
    with pytest.raises(_StepError, match="guarda desconocida"):
        rr._eval_guard(page, "visibel:#a", {})            # errata de «visible»
    with pytest.raises(_StepError):
        rr._eval_guard(page, "sin_dos_puntos", {})


def test_guardas_validas_siguen_igual():
    rr = _rr()
    page = FakePage(dom={"#a": [{"visible": True}]}, url="https://e.test/ok")
    assert rr._eval_guard(page, "visible:#a", {}) is True
    assert rr._eval_guard(page, "absent:#zz", {}) is True
    assert rr._eval_guard(page, "url:/ok", {}) is True
    assert rr._eval_guard(page, "url:/otra", {}) is False
    assert rr._eval_guard(page, " VISIBLE : #a ", {}) is True
    assert rr._eval_guard(page, "visible:{sel}", {"sel": "#a"}) is True


def test_strict_guards_false_vuelve_a_lo_de_antes():
    rr = _rr(strict_guards=False)
    page = FakePage(url="https://e.test/ok")
    assert rr._eval_guard(page, "visibel:#a", {}) is True


def test_until_desconocido_no_corta_el_repeat():
    rr = _rr()
    llamadas = []
    rr._exec_step_retry = lambda *a, **k: llamadas.append(1)
    step = Step(action="click", selector="#mas", repeat={"max": 5, "until": "absnet:#mas"})
    with pytest.raises(_StepError, match="guarda desconocida"):
        rr._exec_with_policy_(FakePage(), Recipe("r"), 0, step, {}, True)
    assert len(llamadas) == 1                               # corrió una vez y no dio por cumplido el until


def test_expect_before_desconocido_cuarentena_el_envio():
    r = Recipe("w")
    r.submit_gate = {"expect_before": "visibel:#btn"}
    page = FakePage(dom={"#btn": [{"visible": True}]})
    g = _rr()._submit_gate(page, r, {}, {})
    assert not g["passed"] and any("expect_before" in x for x in g["reasons"])
    r.submit_gate = {"expect_before": "visible:#btn"}
    assert _rr()._submit_gate(page, r, {}, {})["passed"] is True


# ---- 2. repeat que agota max sin cumplir until ------------------------------------------------------------
def test_repeat_agotado_sin_until_queda_en_meta():
    rr = _rr()
    rr._exec_step_retry = lambda *a, **k: None
    page = FakePage(dom={"#mas": [{"visible": True}]})
    step = Step(action="click", selector="#mas", repeat={"max": 3, "until": "absent:#mas"})
    meta: dict = {}
    rr._exec_with_policy_(page, Recipe("r"), 4, step, {}, True, None, meta)
    assert meta["repeat"][4] == {"max": 3, "ran": 3, "until_met": False}


def test_repeat_que_cumple_until_queda_cumplido():
    rr = _rr()
    rr._exec_step_retry = lambda *a, **k: None
    page = FakePage(dom={})                                 # #mas ausente: until cumplido a la primera
    step = Step(action="click", selector="#mas", repeat={"max": 3, "until": "absent:#mas"})
    meta: dict = {}
    rr._exec_with_policy_(page, Recipe("r"), 4, step, {}, True, None, meta)
    assert meta["repeat"][4] == {"max": 3, "ran": 1, "until_met": True}


def test_paso_sin_repeat_no_toca_meta():
    rr = _rr()
    rr._exec_step_retry = lambda *a, **k: None
    meta: dict = {}
    rr._exec_with_policy_(FakePage(), Recipe("r"), 0, Step(action="click", selector="#a"), {}, True, None, meta)
    assert "repeat" not in meta


# ---- 3. param_patterns que no compila ---------------------------------------------------------------------
def test_param_pattern_invalido_no_deja_pasar_el_parametro():
    r = Recipe("w")
    r.param_patterns = {"cedula": "(", "otro": r"^\d+$"}
    bad = RecipeRunner._bad_params(r, "", {"cedula": "123", "otro": "45"})
    assert bad == ["cedula"]


def test_param_pattern_valido_sigue_igual():
    r = Recipe("w")
    r.param_patterns = {"cedula": r"^\d{3}$"}
    assert RecipeRunner._bad_params(r, "", {"cedula": "123"}) == []
    assert RecipeRunner._bad_params(r, "", {"cedula": "12x"}) == ["cedula"]


# ---- 5. de punta a punta (navegador falso): un `when` con errata aborta, no ejecuta el clic -------------
def test_run_con_when_de_errata_no_ejecuta_el_paso_y_no_es_exito(monkeypatch, tmp_path):
    from test_cobertura_runner import CPage, _install_browser, _talos
    page = CPage({"#d": [{"text": "VALOR"}], "#a": [{}]})
    _install_browser(monkeypatch, page)
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x")
    r.click("A", selector="#a", when="visibel:#a")
    r.add_field("dato", "el dato", selector="#d", optional=False)
    res = RecipeRunner(_talos(tmp_path)).run(r, "q")
    assert res.ok is False and "guarda desconocida" in (res.error or "")
    assert [a for a in page.actions if a[0] == "click"] == []


# ---- 4. blocked_when ilegible en el runner: ya fallaba cerrado (regresión) --------------------------------
def test_blocked_when_ilegible_no_cuenta_como_no_bloqueado():
    r = Recipe("r")
    r.blocked_when = "#x"

    class Rota(FakePage):
        def locator(self, sel):
            raise RuntimeError("boom")
    c = _rr()._check_contracts(Rota(), r, {}, "", {})
    assert c["blocked"] is None


def test_param_pattern_invalido_con_strict_guards_false_se_ignora_como_antes():
    r = Recipe("w")
    r.param_patterns = {"cedula": "(", "otro": r"^\d+$"}
    assert RecipeRunner._bad_params(r, "", {"cedula": "123", "otro": "45"}, estricto=False) == []
    assert RecipeRunner._bad_params(r, "", {"cedula": "123", "otro": "4x"}, estricto=False) == ["otro"]
