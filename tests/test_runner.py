"""Tests de la lógica del runner determinista v2 (sin navegador real)."""
import pytest
from _fakes import FakeModel, FakePage, FakeTalos

from talos.journal import DONE, Journal
from talos.recipe import CLICK, EXTRACT, FILL, GOTO, Recipe, Step
from talos.runner import RecipeRunner, _StepError


def _runner(model=None):
    return RecipeRunner(FakeTalos(model=model))


def _meta():
    return {"selector_sources": {}, "field_rungs": {}, "captcha": None}


# --- pasos básicos ---------------------------------------------------------------------------------
def test_goto_uses_start_url():
    page = FakePage()
    r = Recipe("d", start_url="https://e.com").goto()
    _runner()._exec_step(page, r, 0, r.steps[0], {"start_url": "https://e.com", "query": ""}, True)
    assert ("goto", "https://e.com") in page.actions


def test_fill_caches_selector_after_success_and_renders():
    page = FakePage(dom={"#c": [{"visible": True}]})
    r = Recipe("d").fill("Cédula", "{query}", selector="#c")
    used = _runner()._exec_step(page, r, 0, r.steps[0], {"query": "123", "start_url": ""}, True)
    assert used.selector == "#c" and used.source == "cached"
    assert r.steps[0].selector == "#c"                  # cacheado (tras el _apply exitoso)
    assert ("fill", "#c", "123") in page.actions


def test_readonly_blocks_mutation():
    page = FakePage(dom={"#c": [{"visible": True}]})
    r = Recipe("d").fill("X", "v", selector="#c")
    with pytest.raises(_StepError):
        _runner()._exec_step(page, r, 0, r.steps[0], {"query": "", "start_url": ""}, allow_mutation=False)
    assert not page.actions


def test_missing_element_raises():
    page = FakePage(dom={})
    r = Recipe("d").click("Botón inexistente")
    with pytest.raises(_StepError):
        _runner()._exec_step(page, r, 0, r.steps[0], {"query": "", "start_url": ""}, True)


def test_wait_variants():
    page = FakePage()
    rr = _runner()
    rr._wait(page, "networkidle"); rr._wait(page, "500"); rr._wait(page, "#sel")
    assert ("wait_load", "networkidle") in page.actions
    assert ("wait_ms", 500) in page.actions
    assert ("wait_sel", "#sel") in page.actions


# --- fixes de la revisión --------------------------------------------------------------------------
def test_fill_fails_on_unresolved_placeholder():
    # NUNCA escribir "{fecha}" literal en un formulario (fail-fast).
    page = FakePage(dom={"#c": [{"visible": True}]})
    r = Recipe("d", params=["fecha"]).fill("Fecha", "{fecha}", selector="#c")
    with pytest.raises(_StepError):
        _runner()._exec_step(page, r, 0, r.steps[0], {"query": "", "start_url": ""}, True)
    assert not page.actions


def test_inject_captcha_before_submit():
    r = Recipe("d").goto("https://e.com").fill("Cédula", "{query}").click("Consultar")
    r.requires_captcha = True
    RecipeRunner._inject_captcha(r)
    assert [s.action for s in r.steps] == [GOTO, FILL, "captcha", CLICK]  # antes del último mutante


def test_inject_captcha_idempotent():
    r = Recipe("d").goto("https://e.com").solve_captcha().click("X")
    r.requires_captcha = True
    RecipeRunner._inject_captcha(r)
    assert [s.action for s in r.steps].count("captcha") == 1


def test_resume_start_rewinds_to_last_goto():
    r = Recipe("d").goto("p1").fill("a", "x").goto("p2").fill("b", "y").click("go")
    j = Journal("d", "q")
    for i in range(4):                                  # 0..3 done (goto,fill,goto,fill); 4 (click) pendiente
        j.record(i, r.steps[i].action, DONE, url=f"u{i}")
    assert RecipeRunner._resume_start(r, j) == 2        # rebobina al 2º GOTO (re-navega p2 + re-llena b)


def test_captcha_action_records_meta():
    page = FakePage()
    r = Recipe("d").solve_captcha()
    meta = _meta()
    _runner()._exec_step(page, r, 0, r.steps[0], {}, True, {}, meta)
    assert meta["captcha"]["solved"] is True


def test_extract_action_accumulates():
    page = FakePage(dom={"#n": [{"text": "Juan", "visible": True}]})
    r = Recipe("d").add_field("nombre", selector="#n").add_step(EXTRACT)
    accum: dict = {}
    _runner()._exec_step(page, r, 0, r.steps[0], {}, True, accum, _meta())
    assert accum.get("nombre") == "Juan"


# --- transversales: fast-path HTTP + robots.txt (cableado en el runner) ----------------------------
def test_entry_url_first_goto():
    r = Recipe("d", start_url="https://e.com").goto("https://e.com/buscar?q={query}").fill("q", "x")
    assert RecipeRunner._entry_url(r, {"query": "123", "start_url": "https://e.com"}) == \
        "https://e.com/buscar?q=123"


def test_try_fast_path_devuelve_resultado(monkeypatch):
    import talos.fastpath as fp
    monkeypatch.setattr(fp, "http_extract",
                        lambda recipe, query="", params=None, **kw: fp.FastResult(ok=True, data={"x": 1},
                                                                                  url="u", status=200))
    res = _runner()._try_fast_path(Recipe("d", start_url="https://e.com"), "q", {})
    assert res is not None and res.ok and res.data == {"x": 1} and res.meta["fast_path"] is True


def test_try_fast_path_se_abstiene(monkeypatch):
    import talos.fastpath as fp
    monkeypatch.setattr(fp, "http_extract", lambda recipe, query="", params=None, **kw: None)
    assert _runner()._try_fast_path(Recipe("d", start_url="https://e.com"), "q", {}) is None


def test_robots_gate_bloquea_y_permite(monkeypatch):
    import talos.robots as rb
    r = Recipe("d", start_url="https://e.com")
    vals = {"start_url": "https://e.com", "query": ""}
    monkeypatch.setattr(rb.RobotsChecker, "can_fetch", lambda self, url: False)
    gate = _runner()._robots_gate(r, vals, "q")
    assert gate is not None and not gate.ok and gate.meta["robots"] == "disallow"
    monkeypatch.setattr(rb.RobotsChecker, "can_fetch", lambda self, url: True)
    assert _runner()._robots_gate(r, vals, "q") is None


def test_robots_checker_egresa_por_el_proxy_de_la_config():
    """B1: la lectura de robots.txt NO debe salir por la IP cruda — el RobotsChecker del runner hereda
    ``config.proxy``. Sin config (FakeTalos) el proxy es None (retrocompatible)."""
    import types as _t

    from talos.runner import RecipeRunner
    assert RecipeRunner(FakeTalos())._robots().proxy is None       # sin config → sin proxy (comportamiento previo)

    prox = "http://ip-institucional:3128"
    talos = _t.SimpleNamespace(config=_t.SimpleNamespace(proxy=prox, require_proxy=True))
    runner = RecipeRunner(talos)
    rc = runner._robots()
    assert rc.proxy == prox                                        # robots.txt egresa por el MISMO proxy
    assert runner._robots() is rc                                  # cacheado mientras el proxy no cambie

    talos.config.proxy = "http://otro:8080"                        # el proxy efectivo cambia entre corridas
    rc2 = runner._robots()
    assert rc2 is not rc and rc2.proxy == "http://otro:8080"       # se rehace (no reusa el egreso viejo)


def test_eval_expect_url_se_evalua_contra_la_page_no_el_frame():
    """Regresión P6: en un paso enmarcado, ``_eval_expect`` recibe el FrameLocator como ``root``. La URL es
    propiedad de la PÁGINA (un FrameLocator no tiene ``.url``): el ``kind='url'`` debe correr contra la Page,
    no contra el frame, o fallaría espuriamente aunque la URL sea la correcta."""
    page = FakePage(url="https://portal.example/resultado?x=1")

    class _FrameRoot:                                              # imita un FrameLocator: sin atributo .url
        def locator(self, sel):                                   # pragma: no cover — url no toca el DOM
            return page.locator(sel)

    rr = _runner()
    root = _FrameRoot()
    ok, why = rr._eval_expect(root, {"kind": "url", "eq": "resultado"}, {}, page=page)
    assert ok, why                                                 # con page=: casa contra page.url
    # Sin pasar la Page (root enmarcado sin .url) NO casaría → confirma que el frame NO trae la URL (el bug).
    ok_frame, _ = rr._eval_expect(root, {"kind": "url", "eq": "resultado"}, {})
    assert not ok_frame


def test_crawl_pages_dedup_pagina_repetida():
    # FakePage estática = 'siguiente' clicable pero la página NO cambia (botón inerte de la última página).
    # El dedup por huella debe acumular UNA vez y parar, NO duplicar hasta max_pages (era el bug ALTO-1).
    page = FakePage(dom={"#next": [{"visible": True}], ".item": [{"text": "a"}, {"text": "b"}]})
    r = Recipe("d").add_field("items", selector=".item", many=True).paginate("#next", max_pages=6)
    accum = {"items": ["x"]}                              # página 1 ya extraída
    meta = _meta()
    _runner()._crawl_pages(page, r, accum, meta)
    assert accum["items"] == ["x", "a", "b"]             # UNA página nueva, sin duplicados
    assert meta["pages_crawled"] == 2


def test_crawl_pages_no_pagina_en_readonly():
    page = FakePage(dom={"#next": [{"visible": True}], ".item": [{"text": "a"}]})
    r = Recipe("d").add_field("items", selector=".item", many=True).paginate("#next", max_pages=6)
    accum = {"items": ["x"]}
    _runner()._crawl_pages(page, r, accum, _meta(), allow_mutation=False)
    assert accum["items"] == ["x"]                        # read-only: no clickea 'siguiente'
    assert ("click", "#next") not in page.actions


# --- contratos de salida: patrón / bloqueo / confirmación por eco ----------------------------------
def test_contract_pattern_nulifica_el_dato_equivocado():
    r = Recipe("d").add_field("estado", "Estado", pattern=r"VIGENTE|SUSPENDIDO|NO REGISTRA")
    accum = {"estado": "09/01/1996"}                      # una FECHA en el campo estado = celda equivocada
    c = _runner()._check_contracts(FakePage(dom={}), r, accum, "123", {})
    assert accum["estado"] is None                        # NO se entrega el dato equivocado (mejor sin dato)
    assert "estado" in c["pattern_violations"]


def test_contract_pattern_valido_pasa():
    r = Recipe("d").add_field("estado", "Estado", pattern=r"VIGENTE|SUSPENDIDO")
    accum = {"estado": "VIGENTE"}
    c = _runner()._check_contracts(FakePage(dom={}), r, accum, "", {})
    assert accum["estado"] == "VIGENTE" and not c["pattern_violations"]


def test_contract_bloqueo_no_se_lee_como_vacio():
    page = FakePage(dom={"#throttle": [{"visible": True}]})
    r = Recipe("d"); r.blocked_when = "#throttle"
    c = _runner()._check_contracts(page, r, {}, "", {})
    assert c["blocked"] is True                           # portal bloqueado ≠ "sin resultados"


def test_contract_confirmacion_por_eco_de_cedula():
    r = Recipe("d"); r.confirm_field = "cedula_eco"
    run = _runner()
    # eco correcto (con puntos/formato de miles) CONFIRMA
    assert run._check_contracts(FakePage(dom={}), r, {"cedula_eco": "C.C. 1.234.567"}, "1234567", {})["unconfirmed"] is False
    # el resultado no ecoa el query → SIN confirmar (posible bloqueo/página ajena)
    assert run._check_contracts(FakePage(dom={}), r, {"cedula_eco": "otra persona"}, "1234567", {})["unconfirmed"] is True
    # NO confirma un número que solo CONTIENE el query embebido (OTRA persona) — el falso positivo de M2
    assert run._check_contracts(FakePage(dom={}), r, {"cedula_eco": "111234567"}, "1234567", {})["unconfirmed"] is True


# --- detección de DRIFT (carril en sombra) ---------------------------------------------------------
def test_shadow_check_detecta_celda_equivocada():
    # tabla real: Estado→VIGENTE. Pero el selector cacheado (primario) leyó la FECHA (celda equivocada).
    page = FakePage(eval_value=[["Estado", "VIGENTE"]])
    r = Recipe("d").add_field("estado", "Estado del antecedente", selector="#viejo")
    accum = {"estado": "09/01/1996"}                      # lo que trajo el selector cacheado (equivocado)
    meta: dict = {}
    drifts = _runner()._shadow_check(page, r, accum, meta)
    assert drifts and drifts[0]["field"] == "estado"
    assert meta["drift"][0]["shadow"] == "VIGENTE"        # el extractor independiente sí trajo lo correcto


def test_shadow_check_sin_drift_cuando_coinciden():
    page = FakePage(eval_value=[["Estado", "VIGENTE"]])
    r = Recipe("d").add_field("estado", "Estado del antecedente", selector="#ok")
    drifts = _runner()._shadow_check(page, r, {"estado": "VIGENTE"}, {})
    assert drifts == []                                   # primario y sombra coinciden → sin drift


# --- gobernador de ritmo (anti-bloqueo de cuenta) --------------------------------------------------
def test_govern_rate_comparte_limiter_y_espacia(monkeypatch):
    import types
    import talos.throttle as thr
    seen: list = []
    monkeypatch.setattr(thr.RateLimiter, "wait", lambda self, url=None: (seen.append(url), 0.0)[1])
    run = _runner()
    run.talos.config = types.SimpleNamespace(min_delay_ms=400, max_delay_ms=1500)
    run._govern_rate("https://portal.example/consulta", respect_robots=False)
    run._govern_rate("https://portal.example/consulta", respect_robots=False)
    assert getattr(run.talos, "_rate_limiter", None) is not None     # limiter COMPARTIDO entre corridas
    assert seen == ["https://portal.example/consulta"] * 2            # espació ambas peticiones al portal


# --- control de flujo: guardas (when/until) + on_fail + repeat --------------------------------------
def test_eval_guard_formas():
    page = FakePage(dom={"#modal": [{"visible": True}]}, url="https://x/results?ok=1")
    run = _runner()
    assert run._eval_guard(page, "visible:#modal", {}) is True
    assert run._eval_guard(page, "absent:#nope", {}) is True
    assert run._eval_guard(page, "absent:#modal", {}) is False
    assert run._eval_guard(page, "url:results", {}) is True
    assert run._eval_guard(page, "url:login", {}) is False
    with pytest.raises(Exception, match="guarda desconocida"):              # desconocida → falla (f6)
        run._eval_guard(page, "forma_rara_sin_dos_puntos", {})


def test_on_fail_retry_cuenta_intentos(monkeypatch):
    run = _runner()
    calls = {"n": 0}

    def boom(*a, **k):
        calls["n"] += 1
        raise RuntimeError("falla")

    monkeypatch.setattr(run, "_exec_step", boom)
    step = Step(action="click", target="x", on_fail="retry:3")
    with pytest.raises(RuntimeError):
        run._exec_step_retry(FakePage(), None, 0, step, {}, True, None, None)
    assert calls["n"] == 3                                # 3 intentos antes de rendirse


def test_repeat_corre_hasta_until(monkeypatch):
    run = _runner()
    calls = {"n": 0}
    monkeypatch.setattr(run, "_exec_step", lambda *a, **k: calls.__setitem__("n", calls["n"] + 1))
    seq = iter([False, False, True])                      # la guarda 'until' se cumple en la 3ª iteración
    monkeypatch.setattr(run, "_eval_guard", lambda p, g, v: next(seq))
    step = Step(action="click", target="x", repeat={"until": "absent:#more", "max": 5})
    run._exec_with_policy(FakePage(), None, 0, step, {}, True)
    assert calls["n"] == 3                                # se detuvo al cumplirse 'until', no en max=5


# --- primitivas de ESCRITURA: UPLOAD + auditoría ---------------------------------------------------
def test_upload_action_sube_y_audita():
    page = FakePage(dom={"#file": [{"visible": True}]})
    r = Recipe("d").upload("Adjuntar soporte", "{archivo}", selector="#file")
    meta = _meta()
    _runner()._exec_step(page, r, 0, r.steps[0], {"archivo": "/ruta/doc.pdf"}, True, {}, meta)
    assert ("upload", "#file", ["/ruta/doc.pdf"]) in page.actions        # set_input_files
    assert meta["submitted"]["uploads"]["Adjuntar soporte"] == ["/ruta/doc.pdf"]   # rastro de auditoría


def test_upload_multiples_archivos():
    page = FakePage(dom={"#file": [{"visible": True}]})
    r = Recipe("d").upload("Adjuntar", "{a}|{b}", selector="#file")
    _runner()._exec_step(page, r, 0, r.steps[0], {"a": "/1.pdf", "b": "/2.pdf"}, True, {}, _meta())
    assert ("upload", "#file", ["/1.pdf", "/2.pdf"]) in page.actions


def test_upload_read_only_bloqueado():
    page = FakePage(dom={"#file": [{"visible": True}]})
    r = Recipe("d").upload("Adjuntar", "{archivo}", selector="#file")
    with pytest.raises(_StepError):
        _runner()._exec_step(page, r, 0, r.steps[0], {"archivo": "/x"}, allow_mutation=False)
    assert not page.actions                                              # read-only: no subió


def test_upload_fail_fast_placeholder():
    page = FakePage(dom={"#file": [{"visible": True}]})
    r = Recipe("d", params=["archivo"]).upload("Adjuntar", "{archivo}", selector="#file")
    with pytest.raises(_StepError):
        _runner()._exec_step(page, r, 0, r.steps[0], {}, True)           # sin el param → NUNCA sube "{archivo}"
    assert not page.actions


def test_audit_submit_registra_el_fill():
    meta: dict = {}
    RecipeRunner._audit_submit(Step(action="fill", target="Cédula", value="{ced}"), {"ced": "123"}, meta)
    assert meta["submitted"]["fills"]["Cédula"] == "123"                 # QUÉ se escribió (auditoría)


# --- enrutamiento de modelo por tarea (telemetría de costo agregada) -------------------------------
class _UsageModel:
    def __init__(self, totals):
        self._t = totals

    def usage_totals(self):
        return self._t

    def reset_usage(self):
        return []


def test_instrumented_models_sin_duplicar():
    import types
    m = _UsageModel({"calls": 0, "input_tokens": 0, "output_tokens": 0, "by_purpose": {}})
    e = _UsageModel({"calls": 0, "input_tokens": 0, "output_tokens": 0, "by_purpose": {}})
    run3 = RecipeRunner(types.SimpleNamespace(model=m, extract_model=e, captcha_model=e))
    assert len(run3._instrumented_models()) == 2          # m + e (e y captcha son el mismo objeto)
    run1 = RecipeRunner(types.SimpleNamespace(model=m, extract_model=m, captcha_model=m))
    assert len(run1._instrumented_models()) == 1          # todos el mismo → no se duplica


def test_merge_usage_suma_modelos_enrutados():
    m1 = _UsageModel({"calls": 1, "input_tokens": 10, "output_tokens": 5,
                      "by_purpose": {"extract": {"calls": 1, "input_tokens": 10, "output_tokens": 5}}})
    m2 = _UsageModel({"calls": 2, "input_tokens": 20, "output_tokens": 8,
                      "by_purpose": {"captcha_grid": {"calls": 2, "input_tokens": 20, "output_tokens": 8}}})
    merged = RecipeRunner._merge_usage([m1, m2])
    assert merged["calls"] == 3 and merged["input_tokens"] == 30 and merged["output_tokens"] == 13
    assert set(merged["by_purpose"]) == {"extract", "captcha_grid"}


# --- peldaño OCR/PDF en el runner ------------------------------------------------------------------
def test_extract_pdf_baja_con_cookies_y_extrae():
    import types
    resp = types.SimpleNamespace(body=lambda: b"%PDF fake")            # page.context.request.get(url).body()
    page = types.SimpleNamespace(
        url="https://portal.example/verpdf.aspx",
        context=types.SimpleNamespace(request=types.SimpleNamespace(get=lambda url: resp)))
    r = Recipe("d"); r.result_is_pdf = True
    r.add_field("estado", "Estado", optional=False)
    run = RecipeRunner(FakeTalos(model=FakeModel({"estado": "VIGENTE"})))
    run.talos.ocr = lambda data: "Estado: VIGENTE"                     # seam OCR inyectado
    accum = {"estado": None}
    meta: dict = {"field_rungs": {}}
    run._extract_pdf(page, r, accum, meta)
    assert accum["estado"] == "VIGENTE" and meta["field_rungs"]["estado"] == "ocr"


def test_crawl_pages_para_si_no_hay_siguiente():
    page = FakePage(dom={".item": [{"text": "a"}]})       # sin #next
    r = Recipe("d").add_field("items", selector=".item", many=True).paginate("#next", max_pages=5)
    accum = {"items": ["x"]}
    meta = _meta()
    _runner()._crawl_pages(page, r, accum, meta)
    assert meta["pages_crawled"] == 1                     # no hay 'siguiente' → no pagina
    assert accum["items"] == ["x"]
