"""Flujo del captcha (quién pulsa el submit) y señales de datos — con dobles, sin navegador.

BUG-1/BUG-3: con un paso de la receta que envía, el motor solo LLENA (submit=False); el envío va por ese paso y,
si es de escritura, por el SubmitLedger. BUG-2/D9: el motor nunca envía un formulario distinto del que dejó el
llamador (refill o fallo explícito). BUG-10: captcha explícito fallido → ok False; found/empty y require_data.
Los mismos flujos con Chromium real están en ``test_captcha_flow_real.py``."""
from contextlib import contextmanager

import pytest
from _fakes import FakeCaptcha, FakePage, FakeTalos

from talos import RecipeRunner, Talos
from talos.captcha import detector as detector_mod
from talos.captcha import engine as engine_mod
from talos.captcha.detector import CaptchaInfo
from talos.captcha.engine import CaptchaEngine
from talos.config import Config
from talos.journal import Journal
from talos.recipe import CAPTCHA, CLICK, FILL, GOTO, Field, Recipe, Step
from talos.runner import RunResult
from talos.submitledger import COMMITTED, NONE, SubmitLedger

_TEXTO = CaptchaInfo(kind="texto", has_input=True, has_submit=True)


class _Shot:
    def screenshot(self) -> bytes:
        return b"img"


class _FormPage:
    """Página de formulario para el motor: ``form`` es lo que el portal recibiría al pulsar submit."""

    def __init__(self, doc="123", wipe_on_reload=True):
        self.form = [["input", "text", "doc", "doc", doc]]
        self.wipe = wipe_on_reload
        self.fills, self.clicks, self.sent, self.marks = [], [], [], 0
        self.reloads = 0

    def locator(self, sel):
        return _Shot()

    def fill(self, sel, value):
        self.fills.append((sel, value))

    def click(self, sel):
        self.clicks.append(sel)
        self.sent.append([list(r) for r in self.form])

    def wait_for_load_state(self, state="load"):
        pass

    def reload(self):
        self.reloads += 1
        if self.wipe:                                  # la recarga borra la consulta (lo que medía BUG-2)
            self.form = [["input", "text", "doc", "doc", ""]]

    def evaluate(self, js, *a):
        if "querySelectorAll('input, select, textarea')" in js:
            return [list(r) for r in self.form]
        if engine_mod.PENDING_ATTR in js:
            self.marks += 1
            return True
        return None


class _Solver:
    def __init__(self, name, answers):
        self.name, self.answers, self.calls = name, list(answers), 0

    def handles(self, kind):
        return kind == "texto"

    def solve(self, image, kind):
        self.calls += 1
        return self.answers.pop(0) if self.answers else None


# ---- motor: modo submit=False (BUG-1/BUG-3) -----------------------------------------------------------------------
def test_motor_solo_llena_sin_click_ni_recarga(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage()
    cap = CaptchaEngine([_Solver("vision", ["ABC12"])]).maybe_solve(page, submit=False)
    assert cap["pending"] is True and cap["solved"] is False and cap["answer"] == "ABC12"
    assert page.fills == [('[data-talos="input"]', "ABC12")]
    assert page.clicks == [] and page.reloads == 0                    # el submit lo pulsa la receta
    assert page.marks == 1                                            # input marcado para verificar el envío


def test_motor_solo_llena_pasa_al_siguiente_solver_sin_recargar(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage()
    ocr, vis = _Solver("ocr", [None]), _Solver("vision", ["XYZ"])
    cap = CaptchaEngine([ocr, vis]).maybe_solve(page, submit=False)
    assert cap["pending"] and cap["solver"] == "vision" and cap["attempts"] == 2
    assert page.reloads == 0 and page.clicks == []                    # la recarga borraría lo que llenó la receta


def test_motor_solo_llena_sin_respuesta_no_llena(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage()
    cap = CaptchaEngine([_Solver("ocr", [None])]).maybe_solve(page, submit=False)
    assert cap == {"solved": False, "reason": "sin_respuesta", "attempts": 1}
    assert page.fills == [] and page.clicks == [] and page.reloads == 0


# ---- motor: modo submit=True, la recarga no cambia la consulta (BUG-2/D9) ----------------------------------------
def test_bug2_recarga_que_borra_la_consulta_no_envia(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage(doc="123")
    cap = CaptchaEngine([_Solver("ocr", [None]), _Solver("vision", ["OK"])]).maybe_solve(page)
    assert cap["solved"] is False and cap["reason"] == "consulta_perdida"
    assert page.reloads == 1
    assert page.sent == []                                            # antes: enviaba doc="" (otra consulta)


def test_bug2_refill_vuelve_a_llenar_y_envia_la_consulta_pedida(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage(doc="123")

    def refill(p):
        p.form = [["input", "text", "doc", "doc", "123"]]

    cap = CaptchaEngine([_Solver("ocr", [None]), _Solver("vision", ["OK"])]).maybe_solve(
        page, success=lambda p: True, refill=refill)
    assert cap["solved"] is True
    assert page.reloads == 0                                          # el refill sustituye al reload ciego
    assert page.sent == [[["input", "text", "doc", "doc", "123"]]]


def test_bug2_refill_que_no_deja_la_consulta_igual_no_envia(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage(doc="123")

    def refill(p):
        p.form = [["input", "text", "doc", "doc", "999"]]

    cap = CaptchaEngine([_Solver("ocr", [None]), _Solver("vision", ["OK"])]).maybe_solve(page, refill=refill)
    assert cap["reason"] == "consulta_perdida" and page.sent == []


def test_bug2_sin_lectura_del_formulario_no_reintenta_a_ciegas(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage(wipe_on_reload=False)
    page.evaluate = lambda js, *a: (_ for _ in ()).throw(RuntimeError("contexto destruido"))
    cap = CaptchaEngine([_Solver("ocr", [None]), _Solver("vision", ["OK"])]).maybe_solve(page)
    assert cap["reason"] == "consulta_perdida" and page.sent == []    # fail-closed: no se pudo probar la consulta


def test_motor_reintento_con_formulario_intacto_sigue_igual(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _FormPage(wipe_on_reload=False)                            # el portal conserva la consulta
    cap = CaptchaEngine([_Solver("a", ["MAL"]), _Solver("b", ["BIEN"])]).maybe_solve(
        page, success=lambda p: page.fills[-1][1] == "BIEN")
    assert cap["solved"] is True and cap["attempts"] == 2 and page.reloads == 1
    assert len(page.sent) == 2 and all(s == page.sent[0] for s in page.sent)


# ---- runner: quién pulsa ------------------------------------------------------------------------------------------
def test_fill_only_reglas():
    lectura = Recipe("r").goto("u").fill("Doc", "{query}").solve_captcha().click("Consultar")
    assert RecipeRunner._captcha_fill_only(lectura, 2, lectura.steps[2]) is True
    al_final = Recipe("r").goto("u").fill("Doc", "{query}").solve_captcha()
    assert RecipeRunner._captcha_fill_only(al_final, 2, al_final.steps[2]) is False   # el motor envía (histórico)
    escritura = Recipe("w", steps=[Step(action=GOTO, url="u"), Step(action=CLICK, target="Enviar", submit=True),
                                   Step(action=CAPTCHA)])
    assert RecipeRunner._captcha_fill_only(escritura, 2, escritura.steps[2]) is True  # escritura: el motor JAMÁS pulsa
    login_cap = Step(action=CAPTCHA)
    con_login = Recipe("l", login_steps=[Step(action=FILL, target="u", value="x"), login_cap,
                                         Step(action=CLICK, target="Entrar")])
    assert RecipeRunner._captcha_fill_only(con_login, -1, login_cap) is True
    # Login con captcha al final y receta de escritura: el login no es el envío irreversible → el motor envía el login.
    login_final = Step(action=CAPTCHA)
    esc_login = Recipe("wl", login_steps=[Step(action=FILL, target="u", value="x"), login_final],
                       steps=[Step(action=CLICK, target="Radicar", submit=True)])
    assert RecipeRunner._captcha_fill_only(esc_login, -1, login_final) is False


def test_paso_captcha_pide_submit_false_si_la_receta_envia():
    cap = FakeCaptcha()
    rr = RecipeRunner(FakeTalos(captcha=cap))
    r = Recipe("r").goto("u").fill("Doc", "{query}").solve_captcha().click("Consultar")
    rr._exec_step(FakePage(), r, 2, r.steps[2], {}, True, {}, {"selector_sources": {}, "field_rungs": {}})
    assert cap.calls == [{"submit": False, "refill": False}]          # antes: el motor pulsaba el submit


def test_motor_sin_modo_llenado_no_se_llama_si_la_receta_envia():
    class _Viejo:
        calls = 0

        def maybe_solve(self, page, success_check=None):             # firma vieja: pulsaría el submit
            _Viejo.calls += 1
            return {"solved": True, "reason": "ok"}

    rr = RecipeRunner(FakeTalos(captcha=_Viejo()))
    r = Recipe("r").goto("u").solve_captcha().click("Consultar")
    meta = {"selector_sources": {}, "field_rungs": {}}
    rr._exec_step(FakePage(), r, 1, r.steps[1], {}, True, {}, meta)
    assert _Viejo.calls == 0 and meta["captcha"]["reason"] == "motor_sin_modo_llenado"


def test_inject_captcha_no_se_adelanta_a_un_fill_final():
    r = Recipe("d").goto("https://e.com").click("Aceptar").fill("Cédula", "{query}")
    r.requires_captcha = True
    RecipeRunner._inject_captcha(r)
    assert [s.action for s in r.steps] == [GOTO, CLICK, FILL, CAPTCHA]   # antes: delante del fill (consulta vacía)


def test_inject_captcha_va_delante_del_submit_de_escritura():
    r = Recipe("w", requires_captcha=True,
               steps=[Step(action=GOTO, url="u"), Step(action=FILL, target="N", value="{query}"),
                      Step(action=CLICK, target="Radicar", submit=True), Step(action="check", target="Recibido")])
    RecipeRunner._inject_captcha(r)
    assert [s.action for s in r.steps] == [GOTO, FILL, CAPTCHA, CLICK, "check"]


# ---- runner: verificación del captcha pendiente ------------------------------------------------------------------
class _PendPage(FakePage):
    def __init__(self, pending_value):
        super().__init__()
        self.pending_value = pending_value

    def evaluate(self, js, *a):
        if engine_mod.PENDING_ATTR in js:
            return self.pending_value
        return None


@pytest.mark.parametrize("valor,captcha_sigue,final,esperado", [
    ("ABC", True, False, ("pending", None)),            # el click no envió: sigue pendiente
    ("ABC", True, True, (False, "sin_envio")),          # nadie lo envió → no resuelto
    (None, False, False, (True, "aceptado")),           # la página cambió y ya no hay captcha
    (None, True, False, (False, "rechazado")),          # la página cambió y el captcha volvió → RN-02
])
def test_settle_captcha(monkeypatch, valor, captcha_sigue, final, esperado):
    monkeypatch.setattr(detector_mod, "detect",
                        lambda page: _TEXTO if captcha_sigue else CaptchaInfo(kind="ninguno"))
    meta = {"captcha": {"solved": False, "pending": True, "answer": "ABC", "reason": "pendiente_envio"}}
    RecipeRunner(FakeTalos())._settle_captcha(_PendPage(valor), meta, final=final)
    cap = meta["captcha"]
    if esperado[0] == "pending":
        assert cap["pending"] is True
    else:
        assert (cap["solved"], cap["reason"]) == esperado and not cap["pending"]


def test_settle_captcha_confirmado_por_el_testigo():
    meta = {"captcha": {"solved": False, "pending": True, "answer": "ABC"}}
    RecipeRunner(FakeTalos())._settle_captcha(_PendPage("ABC"), meta, confirmed=True)
    assert meta["captcha"]["solved"] is True and meta["captcha"]["reason"] == "aceptado:testigo"


# ---- runner: _do_submit con captcha ---------------------------------------------------------------------------------
def _write():
    return Recipe("w", start_url="https://p.test", steps=[
        Step(action=GOTO, url="https://p.test"), Step(action=CAPTCHA),
        Step(action=CLICK, target="Radicar", selector="#rad", submit=True)])


def _submit(rr, page, rec, meta, led):
    vals = {"query": "1", "start_url": rec.start_url}
    return rr._do_submit(page, rec, 2, rec.steps[2], vals, True, meta, Journal("w", "1"), None, led,
                         False, "1", {}, rr.talos)


def test_do_submit_con_captcha_fallido_no_despacha_ni_reclama(tmp_path):
    rr = RecipeRunner(FakeTalos())
    rr.talos.capture_evidence = False
    page, rec = FakePage(dom={"#rad": [{"visible": True}]}), _write()
    led = SubmitLedger(tmp_path / "l.json")
    meta = {"selector_sources": {}, "field_rungs": {}, "write_recipe": True,
            "captcha": {"solved": False, "reason": "sin_respuesta", "attempts": 1}}
    res = _submit(rr, page, rec, meta, led)
    assert res is not None and not res.ok and not res.ambiguous
    assert meta["submit_outcome"] == "failed_not_sent"
    assert ("click", "#rad") not in page.actions
    assert led.state(rr._idem_key(rec, "1", {"query": "1"})) == NONE


def test_do_submit_ya_enviado_no_usa_el_captcha_llenado(tmp_path):
    rr = RecipeRunner(FakeTalos())
    rr.talos.capture_evidence = False
    page, rec = FakePage(dom={"#rad": [{"visible": True}]}), _write()
    led = SubmitLedger(tmp_path / "l.json")
    led.mark_committed(rr._idem_key(rec, "1", {"query": "1"}), receipt="test")
    meta = {"selector_sources": {}, "field_rungs": {}, "write_recipe": True,
            "captcha": {"solved": False, "pending": True, "answer": "ABC", "reason": "pendiente_envio"}}
    assert _submit(rr, page, rec, meta, led) is None                  # sigue el bucle (extraer)
    assert meta["submit_outcome"] == "already_done"
    assert meta["captcha"]["unused"] is True and not meta["captcha"]["pending"]
    assert ("click", "#rad") not in page.actions
    assert led.state(rr._idem_key(rec, "1", {"query": "1"})) == COMMITTED


# ---- corridas completas con navegador falso (BUG-10) ---------------------------------------------------------------
class _Ctx:
    def __init__(self, page):
        self.pages = [page]

    def new_page(self):
        return self.pages[0]


def _run_fake(monkeypatch, tmp_path, recipe, page, captcha=None):
    from talos import runner as R

    class _FakeBrowser:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        @contextmanager
        def context(self, **kw):
            yield _Ctx(page)

    monkeypatch.setattr(R, "TalosBrowser", _FakeBrowser)
    t = Talos(config=Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, learn_transport=False))
    t.capture_evidence = False
    if captcha is not None:
        t.captcha = captcha
    return RecipeRunner(t).run(recipe, query="1")


def test_bug10a_paso_captcha_explicito_fallido_da_ok_false(monkeypatch, tmp_path):
    cap = FakeCaptcha({"solved": False, "reason": "agotados_intentos", "attempts": 4})
    rec = Recipe("cap", steps=[Step(action=CAPTCHA)], fields=[Field(name="estado", selector="#estado")])
    assert rec.requires_captcha is False
    res = _run_fake(monkeypatch, tmp_path, rec, FakePage(), cap)
    assert res.ok is False                                            # antes: ok True (RN-02)
    assert "captcha no resuelto" in res.error and res.captcha_attempts == 4


def test_bug10c_todo_opcional_sin_datos_da_senal_empty(monkeypatch, tmp_path):
    rec = Recipe("vacio", fields=[Field(name="estado", selector="#estado"), Field(name="fecha", selector="#f")])
    res = _run_fake(monkeypatch, tmp_path, rec, FakePage())
    assert res.ok is True                                             # el ok por defecto NO cambia
    assert res.found == 0 and res.empty is True


def test_bug10b_require_data_exige_al_menos_un_dato(monkeypatch, tmp_path):
    # «Demasiadas consultas» sin blocked_when: nada hallado. Con require_data (opt-in) ya no es ok.
    rec = Recipe("vacio", require_data=True, fields=[Field(name="estado", selector="#estado")])
    page = FakePage(dom={"p": [{"text": "Demasiadas consultas", "visible": True}]})
    res = _run_fake(monkeypatch, tmp_path, rec, page)
    assert res.ok is False and "require_data" in res.error and res.empty


def test_require_data_con_un_dato_es_ok(monkeypatch, tmp_path):
    rec = Recipe("uno", require_data=True, fields=[Field(name="estado", selector="#estado"),
                                                   Field(name="fecha", selector="#f")])
    res = _run_fake(monkeypatch, tmp_path, rec, FakePage(dom={"#estado": [{"text": "VIGENTE", "visible": True}]}))
    assert res.ok is True and res.found == 1 and not res.empty


def test_found_cuenta_solo_datos_reales():
    r = RunResult("r", "q", ok=True, data={"a": None, "b": "", "c": "  ", "d": [], "e": {}, "f": 0, "g": "x"})
    assert r.found == 2 and not r.empty                               # 0 es un dato; vacíos y None no
    assert RunResult("r", "q", ok=False).empty


def test_require_data_serializa_y_no_cambia_el_hash_por_defecto():
    base = Recipe("r", fields=[Field(name="a")])
    assert "require_data" not in base.to_dict()                       # JSON de siempre
    on = Recipe("r", fields=[Field(name="a")], require_data=True)
    assert Recipe.from_dict(on.to_dict()).require_data is True
    assert base.structural_hash() == Recipe.from_dict(base.to_dict()).structural_hash()
    assert on.structural_hash() != base.structural_hash()
