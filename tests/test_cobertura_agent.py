"""Cobertura de ``talos.agent``: observacion, acciones vivas, lazo, corpus best-effort y ``repair`` completo.

Modelo guionizado (``ScriptedModel``) + pagina y navegador falsos: sin red ni Chromium."""
from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from _fakes import FakePage, ScriptedModel

from talos import agent as A
from talos.agent import (AgentDecision, ProposedFields, ReadOnlyViolation, RepairProposal, _do_action, _drive,
                         _observe, _safe_text, _wait, failure_from, repair)
from talos.config import Config
from talos.recipe import Field, Recipe


def _dec(action, **kw):
    return AgentDecision(thought=kw.pop("thought", "t"), action=action, **kw)


# --- _observe / _wait / _safe_text -----------------------------------------------------------------------
def test_observe_incluye_captcha_primero_y_recorta_la_estructura(monkeypatch):
    page = FakePage(url="https://e.test/p", eval_value="contenido")
    big = {"forms": ["x" * 5000], "captcha": {"kind": "recaptcha"}}
    monkeypatch.setattr("talos.inspect.inspect_page", lambda p: dict(big))
    monkeypatch.setattr(A, "page_to_markdown", lambda p, max_chars: "MD")
    obs = A._observe(page)
    assert obs.startswith("URL: https://e.test/p")
    assert obs.index("CAPTCHA:") < obs.index("ESTRUCTURA:") < obs.index("CONTENIDO:")
    estructura = obs.split("ESTRUCTURA:\n")[1].split("\n\nCONTENIDO")[0]
    assert len(estructura) <= 2500 and "captcha" not in estructura      # el captcha salio antes de recortar


def test_observe_tolera_que_inspect_y_markdown_fallen(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr("talos.inspect.inspect_page", _boom)
    monkeypatch.setattr(A, "page_to_markdown", _boom)
    assert _observe(FakePage(url="u")) == "URL: u"
    monkeypatch.setattr(A, "page_to_markdown", lambda p, max_chars: "")
    assert _observe(FakePage(url="u")) == "URL: u"                      # markdown vacio no agrega seccion


def test_wait_todas_las_formas_y_nunca_lanza():
    p = FakePage()
    for w in ("load", "250", "#listo", None, "  domcontentloaded "):
        _wait(p, w)
    assert p.actions == [("wait_load", "load"), ("wait_ms", 250), ("wait_sel", "#listo"),
                         ("wait_load", "networkidle"), ("wait_load", "domcontentloaded")]

    class _Rota(FakePage):
        def wait_for_selector(self, s):
            raise TimeoutError("no aparece")

    _wait(_Rota(), "#nunca")


def test_safe_text_junta_los_atributos_y_tolera_fallos():
    class _Loc:
        def inner_text(self):
            raise RuntimeError("detached")

        def get_attribute(self, n):
            return {"value": "Borrar", "aria-label": None, "title": "Eliminar todo"}.get(n)

    assert _safe_text(_Loc()) == "Borrar Eliminar todo"


# --- _do_action ------------------------------------------------------------------------------------------
def _pagina_con(sel="#x", **el):
    return FakePage(dom={sel: [{"visible": True, **el}]}, eval_value="md")


def test_do_action_goto_con_plantilla_y_wait():
    p = FakePage()
    assert _do_action(p, _dec("goto", url="https://e.test/?q={cedula}", wait_for="load"), {"cedula": "9"}, None) is None
    assert p.actions == [("goto", "https://e.test/?q=9"), ("wait_load", "load")]
    p2 = FakePage()
    assert _do_action(p2, _dec("wait"), {}, None) is None
    assert p2.actions == [("wait_load", "networkidle")]
    p3 = FakePage()
    _do_action(p3, _dec("goto", url="https://e.test/"), {}, None)
    assert p3.actions[-1] == ("wait_load", "domcontentloaded")


def test_do_action_no_escribe_placeholders_sin_resolver_ni_actua_sin_objetivo():
    p = _pagina_con()
    with pytest.raises(RuntimeError, match="sin resolver"):
        _do_action(p, _dec("fill", selector="#x", target="Doc", value="{cedula}"), {}, None)
    with pytest.raises(RuntimeError, match="sin target ni selector"):
        _do_action(p, _dec("click"), {}, None)
    assert p.actions == []                                              # nada se toco en vivo


def test_do_action_elemento_no_resuelto_es_error():
    with pytest.raises(RuntimeError, match="no se resolvió"):
        _do_action(FakePage(), _dec("click", selector="#nada", target="Nada"), {}, None)


@pytest.mark.parametrize("accion,valor,esperado", [
    ("fill", "{c}", ("fill", "#x", "7")),
    ("select", "{c}", ("select", "#x", "7")),
    ("press", "", ("press", "#x", "Enter")),
    ("press", "Tab", ("press", "#x", "Tab")),
])
def test_do_action_acciones_sobre_el_elemento_y_selector_usado(accion, valor, esperado):
    p = _pagina_con()
    usado = _do_action(p, _dec(accion, selector="#x", target="Campo", value=valor, wait_for="load"), {"c": "7"}, None)
    assert usado == "#x" and esperado in p.actions and p.actions[-1] == ("wait_load", "load")


def test_do_action_la_segunda_red_frena_un_elemento_destructivo_solo_en_solo_lectura():
    p = _pagina_con(text="Eliminar cuenta")
    with pytest.raises(ReadOnlyViolation):
        _do_action(p, _dec("click", selector="#x", target="Continuar"), {}, None, allow_mutation=False)
    assert ("click", "#x") not in p.actions
    assert _do_action(p, _dec("click", selector="#x", target="Continuar"), {}, None, allow_mutation=True) == "#x"
    assert ("click", "#x") in p.actions


# --- _drive -----------------------------------------------------------------------------------------------
def _correr(page, outputs, **kw):
    model = ScriptedModel(outputs)
    tr: list = []
    args = dict(params={}, allow_mutation=False, max_steps=6, transcript=tr)
    args.update(kw)
    return (*_drive(page, model, "obj", **args), model, tr)


def test_drive_give_up_corta_con_la_nota():
    steps, note, cap, _, _ = _correr(FakePage(eval_value="x"), [_dec("give_up", thought="solo hay un pago")])
    assert steps == [] and note == "give_up: solo hay un pago"


def test_drive_el_modelo_falla_tres_veces_seguidas_y_se_rinde():
    steps, note, _, model, _ = _correr(FakePage(eval_value="x"), [RuntimeError("429")] * 5)
    assert steps == [] and note.startswith("el modelo no decidió tras 3 intentos")
    assert len(model.calls) == 3


def test_drive_un_fallo_transitorio_no_corta_y_el_historial_lo_cuenta():
    steps, note, _, model, _ = _correr(FakePage(eval_value="x"), [RuntimeError("json"), _dec("arrived")])
    assert note == "arrived"
    assert "el modelo falló (1)" in model.calls[1]["content"]


def test_drive_accion_desconocida_se_ignora_y_la_destructiva_se_rehusa_con_transcript():
    page = _pagina_con()
    steps, note, _, model, tr = _correr(page, [
        _dec("hover", target="menu"),
        _dec("click", selector="#x", target="Eliminar registro"),
        _dec("goto", url="https://e.test/eliminar?id=1"),
        _dec("click", selector="#x", target="Ok", mutating=True),
        _dec("arrived")])
    assert note == "arrived" and steps == []
    assert "acción desconocida 'hover'" in model.calls[1]["content"]
    assert [t.get("refused") for t in tr] == [True, True, True]
    assert page.actions == []                                           # nada se ejecuto en vivo


def test_drive_segunda_red_y_errores_en_vivo_quedan_en_el_transcript_y_el_lazo_sigue():
    page = _pagina_con(text="Pagar")
    steps, note, _, model, tr = _correr(page, [
        _dec("click", selector="#x", target="Continuar"),               # texto real destructivo -> ReadOnlyViolation
        _dec("click", selector="#no_existe", target="Fantasma"),        # no resuelve -> FALLÓ
        _dec("arrived")])
    assert note == "arrived" and steps == []
    assert tr[0]["refused"] and "destructivo" in tr[0]["reason"]
    assert tr[1]["ok"] is False and "no se resolvió" in tr[1]["error"]
    assert "REHUSADA en vivo" in model.calls[1]["content"] and "FALLÓ" in model.calls[2]["content"]


def test_drive_agrega_el_wait_aparte_y_el_corpus_prior_va_arriba():
    page = _pagina_con()
    steps, note, _, model, _ = _correr(page, [_dec("click", selector="#x", target="Ir", wait_for="load"),
                                              _dec("arrived")], priors="EJEMPLOS AQUI")
    assert [s.action for s in steps] == ["click", "wait"] and steps[1].wait_for == "load"
    assert model.calls[0]["content"].startswith("EJEMPLOS AQUI\n\nOBJETIVO:")


def test_drive_sin_senal_de_llegada_agota_los_pasos_y_detecta_captcha(monkeypatch):
    monkeypatch.setattr(A, "_detect_captcha", lambda p: True)
    steps, note, cap, _, _ = _correr(FakePage(eval_value="x"), [_dec("wait")], max_steps=2)
    assert note == "sin señal 'arrived'" and cap is True and len(steps) == 2


def test_detect_captcha_nunca_lanza(monkeypatch):
    assert A._detect_captcha(object()) is False
    monkeypatch.setattr("talos.captcha.detector.detect", lambda p: SimpleNamespace(present=True))
    assert A._detect_captcha(object()) is True


def test_detect_captcha_imagen_de_texto_sin_campo_no_es_captcha(monkeypatch):
    """Hallado en el banco público: el logo de arXiv puntuaba como «captcha de texto» sin input; la receta emitida
    quedaba con requires_captcha y el runner fallaba por «captcha no resuelto»."""
    from talos.captcha.detector import CaptchaInfo
    monkeypatch.setattr("talos.captcha.detector.detect", lambda p: CaptchaInfo("texto", has_input=False, has_submit=True))
    assert A._detect_captcha(object()) is False
    monkeypatch.setattr("talos.captcha.detector.detect", lambda p: CaptchaInfo("texto", has_input=True))
    assert A._detect_captcha(object()) is True
    monkeypatch.setattr("talos.captcha.detector.detect", lambda p: CaptchaInfo("recaptcha"))
    assert A._detect_captcha(object()) is True        # los que no son de texto no llevan campo propio


# --- _verify_fields ---------------------------------------------------------------------------------------
def test_verify_fields_purga_fantasmas_selector_invalido_y_conserva_los_campos():
    class _P(FakePage):
        def locator(self, sel):
            if sel == "###":
                raise ValueError("css invalido")
            return super().locator(sel)

    page = _P(dom={"#ok": [{"visible": True}, {"visible": True}]})
    fields = [Field(name="a", description="a", selector="#ok"), Field(name="b", description="b", selector="#fantasma"),
              Field(name="c", description="c", selector="###"), Field(name="d", description="d")]
    kept, prov, verified = A._verify_fields(page, fields)
    assert [f.name for f in kept] == ["a", "b", "c", "d"] and verified == 1
    assert [f.selector for f in kept] == ["#ok", None, None, None]
    assert prov[0] == {"name": "a", "verified": True, "matches": 2}
    assert prov[1]["degraded"] == "escalera LLM" and prov[3]["reason"].startswith("sin selector")


# --- corpus best-effort -----------------------------------------------------------------------------------
def test_open_corpus_apagado_y_con_fallo(monkeypatch, tmp_path):
    assert A._open_corpus(None) is None
    assert A._open_corpus(Config()) is None

    def _boom(d):
        raise OSError("sin permisos")

    monkeypatch.setattr("talos.corpus.RecipeCorpus", _boom)
    assert A._open_corpus(Config(corpus_dir=tmp_path)) is None


def test_format_priors_describe_pasos_y_campos_sin_datos():
    r = Recipe("r", start_url="https://p.test/")
    r.goto().click("Consultar", selector="#c").add_field("estado", "Estado", selector=".e")
    vacia = Recipe("v", start_url="https://v.test/")
    txt = A._format_priors([(r, 0.9), (vacia, 0.5)])
    assert "[ejemplo 1 · parecido 0.90]" in txt and "click Consultar" in txt and "campos: estado" in txt
    assert "pasos: (sin pasos)" in txt and "campos: (sin campos)" in txt


class _CorpusFalso:
    def __init__(self, retrieve=None, add_exc=None):
        self._r, self._a, self.agregadas = retrieve, add_exc, []

    def retrieve(self, **kw):
        if isinstance(self._r, Exception):
            raise self._r
        return self._r

    def add(self, recipe):
        if self._a:
            raise self._a
        self.agregadas.append(recipe)


def test_corpus_priors_degrada_a_vacio_en_cada_fallo(monkeypatch):
    monkeypatch.setattr(A, "_open_corpus", lambda cfg: None)
    assert A._corpus_priors(Config(), "d", "o") == ""
    monkeypatch.setattr(A, "_open_corpus", lambda cfg: _CorpusFalso(retrieve=RuntimeError("x")))
    assert A._corpus_priors(Config(), "d", "o") == ""
    monkeypatch.setattr(A, "_open_corpus", lambda cfg: _CorpusFalso(retrieve=[]))
    assert A._corpus_priors(Config(), "d", "o") == ""
    monkeypatch.setattr(A, "_open_corpus", lambda cfg: _CorpusFalso(retrieve=[(Recipe("r"), 0.5)]))
    monkeypatch.setattr(A, "_format_priors", lambda p: (_ for _ in ()).throw(ValueError("fmt")))
    assert A._corpus_priors(Config(), "d", "o") == ""
    monkeypatch.undo()


def test_corpus_add_no_lanza_aunque_el_disco_falle(monkeypatch):
    A._corpus_add(None, Recipe("r"))                                    # apagado: no-op
    c = _CorpusFalso(add_exc=OSError("disco lleno"))
    monkeypatch.setattr(A, "_open_corpus", lambda cfg: c)
    A._corpus_add(Config(), Recipe("r"))
    c2 = _CorpusFalso()
    monkeypatch.setattr(A, "_open_corpus", lambda cfg: c2)
    A._corpus_add(Config(), Recipe("r"))
    assert len(c2.agregadas) == 1


# --- helpers puros restantes ---------------------------------------------------------------------------
def test_slug_norm_y_templatize_url():
    assert A._slug("Antecedentes de Cédula") == "antecedentes_de_cedula" and A._slug("???") == "receta"
    assert A._norm("  ÁÉÍÓÚ  Ñ ") == "aeiou n"
    assert A._templatize_url("https://e.test/c/1234567/x?id=1234567&z=1", {"c": "1234567"}) == \
        "https://e.test/c/{c}/x?id={c}&z=1"
    assert A._templatize_url("https://e.test/?id=12345678", {"c": "1234"}) == "https://e.test/?id=12345678"
    assert A._templatize_url(None, {"c": "123"}) is None and A._templatize_url("u", None) == "u"
    assert A._templatize_url("https://e.test/?id=12", {"c": "12"}) == "https://e.test/?id=12"   # < 3 chars: no


def test_fields_from_proposal_sin_nombre_y_wait_step():
    out = A._fields_from_proposal(ProposedFields(fields=[
        A.ProposedField(name="", description="", many=True, attr="href")]))
    assert out[0].name == "receta"          # _slug nunca da vacio: la rama campo_N de _fields_from_proposal es inalcanzable
    assert out[0].many is True and out[0].attr == "href" and out[0].selector is None
    assert A._wait_step_after(_dec("wait", wait_for="load")) is None
    assert A._wait_step_after(_dec("click")) is None
    assert A._wait_step_after(_dec("click", wait_for="load")).wait_for == "load"
    assert A._decision_to_step(_dec("wait"), {}).wait_for == "networkidle"


def test_apply_repair_ramas_restantes():
    r = Recipe("x", start_url="https://e.test")
    r.goto().click("A", selector="#a")
    mk = lambda **kw: RepairProposal(diagnosis="", **kw)               # noqa: E731
    assert A._apply_repair(r, 1, mk(fix_kind="new_selector")) is None                     # sin selector
    assert A._apply_repair(r, 1, mk(fix_kind="replace_step", action="scroll")) is None    # accion inexistente
    assert A._apply_repair(r, 1, mk(fix_kind="inventado")) is None
    ins = A._apply_repair(r, 99, mk(fix_kind="insert_before", selector="#z"))
    assert [s.selector for s in ins.steps][-1] == "#z" and ins.steps[-1].action == "click"   # indice clamp + click


def test_proposal_is_destructive():
    assert A._proposal_is_destructive(RepairProposal(diagnosis="", fix_kind="insert_before", action="click",
                                                     target="Eliminar todo"))
    assert not A._proposal_is_destructive(RepairProposal(diagnosis="", fix_kind="insert_before", action="wait",
                                                         target="Eliminar"))      # wait no muta
    assert not A._proposal_is_destructive(RepairProposal(diagnosis="", fix_kind="new_selector", target="Buscar"))


def test_failure_from_usa_el_ultimo_paso_fallido_o_el_error_del_run():
    from talos.journal import FAILED
    recs = [SimpleNamespace(status="ok", index=0, error="", url="u0"),
            SimpleNamespace(status=FAILED, index=1, error="e1", url="u1"),
            SimpleNamespace(status=FAILED, index=2, error=None, url=None)]
    run = SimpleNamespace(journal=SimpleNamespace(records=recs), error="global")
    assert failure_from(run) == {"step_index": 2, "error": "", "url": None}
    run2 = SimpleNamespace(journal=SimpleNamespace(records=[recs[0]]), error="global")
    assert failure_from(run2) == {"step_index": 0, "error": "global", "url": None}
    assert failure_from(SimpleNamespace()) == {"step_index": 0, "error": "", "url": None}


# --- repair (navegador falso) -----------------------------------------------------------------------------
class _Ctx:
    def __init__(self, page, con_paginas=True):
        self.pages = [page] if con_paginas else []
        self._p = page

    def new_page(self):
        return self._p


class _Browser:
    def __init__(self, page, con_paginas=True):
        self._p, self._c = page, con_paginas

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        yield _Ctx(self._p, self._c)


def _repair(monkeypatch, page, outputs, recipe=None, failure=None, **kw):
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda cfg: _Browser(page))
    model = ScriptedModel(outputs)
    r = recipe or _receta()
    return repair(r, failure if failure is not None else {"step_index": 2, "error": "no hallado", "url": "https://e.test/x"},
                  model, **kw), model


def _receta():
    r = Recipe("x", start_url="https://e.test", identity="idn")
    r.goto().fill("Documento", "{cedula}", selector="#doc").click("Buscar", selector="#viejo")
    return r


def _prop(**kw):
    kw.setdefault("diagnosis", "d")
    return RepairProposal(**kw)


def test_repair_new_selector_visible_se_acepta_y_va_a_la_url_del_fallo(monkeypatch):
    page = FakePage(dom={"#nuevo": [{"visible": True, "text": "Buscar"}]}, eval_value="md")
    res, model = _repair(monkeypatch, page, [_prop(fix_kind="new_selector", selector="#nuevo")])
    assert res.ok and res.recipe.steps[2].selector == "#nuevo" and "reparado (intento 1" in res.note
    assert page.actions[0] == ("goto", "https://e.test/x")
    assert "PASO QUE FALLÓ (#2)" in model.calls[0]["content"] and "no hallado" in model.calls[0]["content"]


def test_repair_reintenta_con_selector_invisible_y_realimenta_el_error(monkeypatch):
    page = FakePage(dom={"#oculto": [{"visible": False}], "#bueno": [{"visible": True, "text": "Buscar"}]},
                    eval_value="md")
    res, model = _repair(monkeypatch, page, [_prop(fix_kind="new_selector", selector="#oculto"),
                                             _prop(fix_kind="new_selector", selector="#bueno")])
    assert res.ok and "intento 2" in res.note
    segundo = model.calls[1]["content"]
    assert "no resolvió/visible" in segundo and "no era visible" in segundo


def test_repair_give_up_y_agotar_intentos(monkeypatch):
    page = FakePage(eval_value="md")
    res, _ = _repair(monkeypatch, page, [_prop(fix_kind="give_up")])
    assert not res.ok and res.recipe is None and "give_up" in res.note and res.proposal is not None
    res2, _ = _repair(monkeypatch, page, [_prop(fix_kind="new_selector", selector="#nada")], max_attempts=2)
    assert not res2.ok and res2.recipe is None and "tras 2 intentos" in res2.note


def test_repair_tolera_fallo_del_modelo_y_propuesta_inaplicable(monkeypatch):
    page = FakePage(dom={"#ok": [{"visible": True, "text": "Buscar"}]}, eval_value="md")
    res, model = _repair(monkeypatch, page, [RuntimeError("429"), _prop(fix_kind="inventado"),
                                             _prop(fix_kind="new_selector", selector="#ok")])
    assert res.ok and "intento 3" in res.note
    assert "el modelo falló" in model.calls[1]["content"] and "propuesta inaplicable" in model.calls[2]["content"]


def test_repair_wait_o_goto_no_necesitan_selector(monkeypatch):
    page = FakePage(eval_value="md")
    res, _ = _repair(monkeypatch, page, [_prop(fix_kind="insert_before", action="wait", wait_for="networkidle")])
    assert res.ok and res.recipe.steps[2].action == "wait" and len(res.recipe.steps) == 4
    assert "insert_before/wait" in res.note


def test_repair_rechaza_parches_destructivos_en_solo_lectura_y_los_acepta_si_se_permite(monkeypatch):
    page = FakePage(dom={"#del": [{"visible": True, "text": "Eliminar todo"}]}, eval_value="md")
    mala = _prop(fix_kind="replace_step", action="click", target="Eliminar todo", selector="#del")
    res, model = _repair(monkeypatch, page, [mala], max_attempts=2)
    assert not res.ok and "propuesta destructiva rechazada" in model.calls[1]["content"]
    # propuesta inocente en el texto, pero el elemento REAL es destructivo (2a red de repair)
    sutil = _prop(fix_kind="new_selector", selector="#del")
    res2, model2 = _repair(monkeypatch, page, [sutil], max_attempts=2)
    assert not res2.ok and "apunta a elemento destructivo" in model2.calls[1]["content"]
    res3, _ = _repair(monkeypatch, page, [sutil], allow_mutation=True)
    assert res3.ok


def test_repair_sin_url_re_navega_los_pasos_previos_con_los_params_reales(monkeypatch):
    page = FakePage(dom={"#doc": [{"visible": True}], "#nuevo": [{"visible": True, "text": "Buscar"}]},
                    eval_value="md")
    res, _ = _repair(monkeypatch, page, [_prop(fix_kind="new_selector", selector="#nuevo")],
                     failure={"step_index": 2, "error": "x", "url": None}, params={"cedula": "555"})
    assert res.ok
    assert not any(a[0] == "goto" and a[1] == "https://e.test/x" for a in page.actions)   # sin url: no va al fallo
    assert ("fill", "#doc", "555") in page.actions                      # nunca el placeholder literal


def test_repair_replay_que_falla_no_aborta_y_reconstruir_el_estado_fallido_si(monkeypatch):
    page = FakePage(dom={"#n": [{"visible": True, "text": "x"}]}, eval_value="md")
    # un paso previo sin objetivo resoluble: _replay lo registra y sigue
    res, _ = _repair(monkeypatch, page, [_prop(fix_kind="new_selector", selector="#n")],
                     failure={"step_index": 2, "error": "x"})
    assert res.ok

    class _Rota(FakePage):
        def goto(self, url):
            raise OSError("sin red")

    res2, _ = _repair(monkeypatch, _Rota(), [_prop(fix_kind="give_up")])
    assert not res2.ok and "no se pudo reconstruir el estado" in res2.note


def test_repair_indice_fuera_de_rango_y_receta_sin_pasos(monkeypatch):
    page = FakePage(eval_value="md")
    r = Recipe("vacia", start_url="https://e.test")
    res, model = _repair(monkeypatch, page, [_prop(fix_kind="give_up")], recipe=r,
                         failure={"step_index": None, "error": "", "url": "https://e.test/"})
    assert not res.ok and "(paso fuera de rango)" in model.calls[0]["content"]
    res2, model2 = _repair(monkeypatch, page, [_prop(fix_kind="give_up")],
                           failure={"step_index": 99, "error": "", "url": "https://e.test/"})
    assert "(#2)" in model2.calls[0]["content"]                         # clamp al ultimo paso


def test_repair_abre_pagina_si_el_contexto_no_trae(monkeypatch):
    page = FakePage(eval_value="md")
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda cfg: _Browser(page, con_paginas=False))
    res = repair(_receta(), {"step_index": 1, "error": "", "url": "https://e.test/"},
                 ScriptedModel([_prop(fix_kind="give_up")]))
    assert not res.ok and page.actions[0] == ("goto", "https://e.test/")


# --- explore: ramas de error -----------------------------------------------------------------------------
def test_explore_si_el_modelo_falla_al_proponer_campos_no_es_ok_rn02(monkeypatch):
    page = FakePage(eval_value="resultados")
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda cfg: _Browser(page))
    model = ScriptedModel([_dec("arrived"), RuntimeError("json invalido")])
    res = A.explore("consultar", "https://e.test/", model, config=Config(explore_observation="classic"))
    assert res.note == "arrived" and res.recipe.fields == []
    assert res.ok is False                       # llego pero no hay ningun campo verificado: no se declara exito


def test_explore_interrumpido_deja_la_nota_y_no_es_ok(monkeypatch):
    class _Rota(FakePage):
        def goto(self, url):
            raise OSError("sin red")

    monkeypatch.setattr("talos.browser.TalosBrowser", lambda cfg: _Browser(_Rota()))
    res = A.explore("consultar", "https://e.test/", ScriptedModel([_dec("arrived")]), config=Config())
    assert res.ok is False and res.note.startswith("exploración interrumpida: ")
    assert res.recipe.meta["explore"]["note"] == res.note
