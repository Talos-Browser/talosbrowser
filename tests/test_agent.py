"""Tests del modo AGENTE (Fase 4): autoría por exploración + reparación.

El agente NUNCA es el runtime. Aquí se prueban: (1) helpers PUROS (guardia read-only, templatizado, mapeo
decisión→paso, campos, parche de reparación) y (2) el LAZO ``_drive`` guionizado sobre fakes (sin red)."""
import types

from _fakes import FakePage, ScriptedModel

from talos.agent import (AgentDecision, ProposedField, ProposedFields, ReadOnlyViolation, RepairProposal,
                         _apply_repair, _decision_to_step, _do_action, _drive, _fields_from_proposal,
                         _is_destructive, _proposal_is_destructive, _selector_resolves, _templatize,
                         _templatize_url, _verify_fields, failure_from)
from talos.recipe import CLICK, FILL, GOTO, WAIT, Field, Recipe, Step


# ---- guardia read-only --------------------------------------------------------------------------
def test_is_destructive():
    # verbos destructivos que ANTES se escapaban (palabra completa, no solo "enviar solicitud")
    for t in ["Eliminar registro", "Pagar ahora", "Publicar", "Enviar", "Submit", "Aplicar",
              "Finalizar compra", "Añadir al carrito", "Add to cart", "Guardar cambios",
              # verbos de trámite del dominio estatal (2ª revisión)
              "Radicar PQRS", "Tramitar solicitud", "Firmar documento", "Anular", "Contratar",
              "Postular", "Formalizar", "Legalizar", "Renovar matrícula"]:
        assert _is_destructive(t), t
    assert _is_destructive("PAGÁR")                      # tildes/mayúsculas normalizadas
    # lectura legítima que NO debe bloquearse (frontera de palabra + 'generar/expedir/solicitar cert' = lectura)
    for t in ["Consultar", "Buscar antecedentes", "Ver detalle", "Contribuyente", "Créditos",
              "Acreditación", "Ordenar por fecha", "Filtrar", "Descargar certificado",
              "Trámites en línea", "Erradicar", "Generar certificado", "Expedir constancia",
              "Ver pagos", "Historial de compras"]:
        assert not _is_destructive(t), t
    # iniciar sesión es lectura («sign» como palabra suelta cazaba «Sign in»); «Sign up», firmar y lo que sigue, no
    for t in ["Sign in", "Sign In", "Sign-in", "Log in", "Entrar", "Iniciar sesión", "Ingresar"]:
        assert not _is_destructive(t), t
    for t in ["Sign up", "Sign the petition", "Sign in to add to cart"]:
        assert _is_destructive(t), t


# ---- templatizado (receta reusable) -------------------------------------------------------------
def test_templatize_reemplaza_valor_de_param():
    assert _templatize("123", {"cedula": "123"}) == "{cedula}"
    assert _templatize("otro", {"cedula": "123"}) == "otro"   # no casa → literal
    assert _templatize(None, {"cedula": "123"}) is None


# ---- decisión → paso ----------------------------------------------------------------------------
def test_decision_to_step():
    g = _decision_to_step(AgentDecision(thought="", action="goto", url="https://e.com"), {})
    assert g.action == GOTO and g.url == "https://e.com"
    w = _decision_to_step(AgentDecision(thought="", action="wait", wait_for="networkidle"), {})
    assert w.action == WAIT and w.wait_for == "networkidle"
    f = _decision_to_step(AgentDecision(thought="", action="fill", target="Doc", value="123"),
                          {"cedula": "123"})
    assert f.action == FILL and f.target == "Doc" and f.value == "{cedula}"   # templatizado
    # arrived/give_up no son pasos
    assert _decision_to_step(AgentDecision(thought="", action="arrived"), {}) is None


# ---- campos propuestos → Field (dedup) ----------------------------------------------------------
def test_fields_from_proposal_dedup():
    p = ProposedFields(fields=[
        ProposedField(name="Estado", description="El estado", selector=".a"),
        ProposedField(name="Estado", description="Otro", selector=".b"),
    ])
    fields = _fields_from_proposal(p)
    names = [f.name for f in fields]
    assert len(names) == 2 and len(set(names)) == 2       # sin duplicados
    assert all(f.optional for f in fields)                # RN-02: opcional por defecto


# ---- parche de reparación (PURO) ----------------------------------------------------------------
def _receta_rota() -> Recipe:
    r = Recipe("x", start_url="https://e.com")
    r.goto().fill("Documento", "{cedula}", selector="#viejo").click("Buscar", selector="#btn")
    return r


def test_apply_repair_new_selector():
    r = _receta_rota()
    patched = _apply_repair(r, 1, RepairProposal(diagnosis="", fix_kind="new_selector", selector="#nuevo"))
    assert patched is not None
    assert patched.steps[1].selector == "#nuevo"
    assert r.steps[1].selector == "#viejo"               # el original NO se mutó (copia)
    assert patched.revision == r.revision + 1


def test_apply_repair_replace_and_insert():
    r = _receta_rota()
    rep = _apply_repair(r, 2, RepairProposal(diagnosis="", fix_kind="replace_step",
                                             action="click", target="Consultar", selector="#c2"))
    assert rep.steps[2].target == "Consultar" and rep.steps[2].selector == "#c2"
    ins = _apply_repair(r, 2, RepairProposal(diagnosis="", fix_kind="insert_before",
                                             action="click", target="Cerrar aviso", selector="#x"))
    assert len(ins.steps) == len(r.steps) + 1
    assert ins.steps[2].target == "Cerrar aviso"


def test_apply_repair_give_up_e_indice_invalido():
    r = _receta_rota()
    assert _apply_repair(r, 1, RepairProposal(diagnosis="", fix_kind="give_up")) is None
    assert _apply_repair(r, 99, RepairProposal(diagnosis="", fix_kind="new_selector", selector="#z")) is None


# ---- el LAZO _drive (guionizado, sin red) --------------------------------------------------------
def test_drive_navega_y_para_en_arrived():
    page = FakePage(dom={"#doc": [{"visible": True}], "#buscar": [{"visible": True}]},
                    eval_value="## Resultados\nEstado: VIGENTE")
    model = ScriptedModel([
        AgentDecision(thought="lleno doc", action="fill", target="Documento", selector="#doc", value="123"),
        AgentDecision(thought="clic buscar", action="click", target="Consultar", selector="#buscar"),
        AgentDecision(thought="ya veo datos", action="arrived"),
    ])
    transcript: list = []
    steps, note, captcha = _drive(page, model, "buscar antecedentes de {cedula}", params={"cedula": "123"},
                                  allow_mutation=False, max_steps=8, transcript=transcript)
    assert note == "arrived"
    assert captcha is False
    assert [s.action for s in steps] == [FILL, CLICK]
    assert steps[0].selector == "#doc" and steps[0].value == "{cedula}"   # selector cacheado + templatizado
    assert ("fill", "#doc", "123") in page.actions                       # en vivo llenó el valor REAL
    assert ("click", "#buscar") in page.actions


def test_drive_guardia_rehusa_mutacion():
    page = FakePage(dom={"#del": [{"visible": True}]}, eval_value="x")
    model = ScriptedModel([
        AgentDecision(thought="intento borrar", action="click", target="Eliminar", selector="#del",
                      mutating=True),
        AgentDecision(thought="me rindo por lectura", action="arrived"),
    ])
    transcript: list = []
    steps, note, _ = _drive(page, model, "objetivo", params={}, allow_mutation=False, max_steps=6,
                            transcript=transcript)
    assert steps == []                                    # no ejecutó la acción destructiva
    assert any(t.get("refused") for t in transcript)      # quedó registrada la negativa
    assert ("click", "#del") not in page.actions          # nunca tocó el botón


# ---- C1b: 2ª red — el TEXTO REAL del elemento resuelto (no solo lo que declara el modelo) -----------
def test_do_action_segunda_red_por_texto_real_del_elemento():
    # El modelo dice target inocuo "Ver detalle" y mutating=False, PERO el selector apunta a un botón que
    # en vivo dice "Eliminar" → la 2ª red (independiente del modelo) lo frena.
    page = FakePage(dom={"#x": [{"visible": True, "text": "Eliminar"}]})
    d = AgentDecision(thought="", action="click", target="Ver detalle", selector="#x", mutating=False)
    try:
        _do_action(page, d, {}, model=None, allow_mutation=False)
        assert False, "debió frenar"
    except ReadOnlyViolation:
        pass
    assert ("click", "#x") not in page.actions
    # con allow_mutation=True SÍ actúa (no hay guardia read-only)
    _do_action(page, AgentDecision(thought="", action="click", target="Ver", selector="#x"),
               {}, model=None, allow_mutation=True)
    assert ("click", "#x") in page.actions


def test_do_action_fail_fast_placeholder_sin_resolver():
    page = FakePage(dom={"#c": [{"visible": True}]})
    d = AgentDecision(thought="", action="fill", target="Cédula", selector="#c", value="{cedula}")
    try:
        _do_action(page, d, {}, model=None, allow_mutation=True)   # params vacíos → placeholder sin resolver
        assert False, "debió fallar por placeholder"
    except RuntimeError as e:
        assert "sin resolver" in str(e)
    assert not page.actions                                # NUNCA escribió "{cedula}"


# ---- M3: templatizar la URL del GOTO --------------------------------------------------------------
def test_templatize_url_y_decision():
    assert _templatize_url("https://x.co/c?ced=123456", {"cedula": "123456"}) == "https://x.co/c?ced={cedula}"
    assert _templatize_url("https://x.co/c?p=12", {"cedula": "12"}) == "https://x.co/c?p=12"   # len<3 no toca
    assert _templatize_url(None, {"cedula": "123456"}) is None
    # NO corrompe un valor que es SUBSTRING de otro número (cédula '1234' dentro de 'id=12345678')
    assert _templatize_url("https://x.co/c?id=12345678", {"cedula": "1234"}) == "https://x.co/c?id=12345678"
    # SÍ templatiza un segmento de path completo
    assert _templatize_url("https://x.co/consulta/123456/ver", {"cedula": "123456"}) == \
        "https://x.co/consulta/{cedula}/ver"
    g = _decision_to_step(AgentDecision(thought="", action="goto", url="https://x.co?ced=123456"),
                          {"cedula": "123456"})
    assert g.url == "https://x.co?ced={cedula}"            # la vía GET-query queda reusable


def test_do_action_bypass_aria_label():
    # botón de SOLO ICONO: sin texto visible, pero aria-label='Eliminar' → la 2ª red igual lo frena
    page = FakePage(dom={"#icon": [{"visible": True, "attrs": {"aria-label": "Eliminar"}}]})
    d = AgentDecision(thought="", action="click", target="Acción", selector="#icon", mutating=False)
    try:
        _do_action(page, d, {}, model=None, allow_mutation=False)
        assert False, "debió frenar por aria-label"
    except ReadOnlyViolation:
        pass
    assert ("click", "#icon") not in page.actions


def test_drive_rehusa_goto_destructivo():
    page = FakePage(dom={}, eval_value="x")
    model = ScriptedModel([
        AgentDecision(thought="", action="goto", url="https://x.co/cuenta/eliminar?id=9"),
        AgentDecision(thought="", action="arrived"),
    ])
    transcript: list = []
    steps, note, _ = _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=6,
                            transcript=transcript)
    assert steps == []                                    # NO navegó a la URL destructiva
    assert any(t.get("refused") for t in transcript)
    assert not any(a[0] == "goto" for a in page.actions)


def test_apply_repair_accion_invalida_no_revienta():
    r = _receta_rota()
    # el LLM propone una acción inexistente ('scroll') → inaplicable (None), NO un ValueError
    assert _apply_repair(r, 1, RepairProposal(diagnosis="", fix_kind="replace_step",
                                              action="scroll", selector="#x")) is None


# ---- M2: campos sin selector verificable DEGRADAN al LLM (no se pierden) --------------------------
def test_verify_fields_degrada_no_descarta():
    page = FakePage(dom={".good": [{"text": "x"}]})
    fields = [Field(name="a", selector=".good"), Field(name="b", selector=".bad"), Field(name="c", selector=None)]
    kept, prov, n_verified = _verify_fields(page, fields)
    assert [f.name for f in kept] == ["a", "b", "c"]      # NINGÚN campo se pierde
    assert kept[0].selector == ".good"                    # el verificado conserva su selector
    assert kept[1].selector is None and kept[2].selector is None   # los otros caen a la escalera LLM
    assert n_verified == 1


# ---- M1: replace_step hereda value/wait_for del original ------------------------------------------
def test_apply_repair_replace_hereda_value():
    r = Recipe("x", start_url="https://e.com")
    r.goto().fill("Cédula", "{cedula}", selector="#viejo", wait_for="networkidle")
    # el modelo solo cambia el selector del FILL; NO repite el value
    patched = _apply_repair(r, 1, RepairProposal(diagnosis="", fix_kind="replace_step", selector="#nuevo"))
    assert patched.steps[1].selector == "#nuevo"
    assert patched.steps[1].value == "{cedula}"           # heredado (no se borró → no llenaría "")
    assert patched.steps[1].wait_for == "networkidle"     # heredado


# ---- A4: _selector_resolves exige VISIBLE ---------------------------------------------------------
def test_selector_resolves_exige_visible():
    page = FakePage(dom={"#vis": [{"visible": True}], "#hid": [{"visible": False}]})
    assert _selector_resolves(page, "#vis")
    assert not _selector_resolves(page, "#hid")           # existe pero oculto → NO cuenta (evita falso OK)
    assert not _selector_resolves(page, "#no-existe")


# ---- C1c: repair no inyecta pasos destructivos ----------------------------------------------------
def test_proposal_is_destructive():
    assert _proposal_is_destructive(RepairProposal(diagnosis="", fix_kind="insert_before",
                                                   action="click", target="Eliminar"))
    assert _proposal_is_destructive(RepairProposal(diagnosis="", fix_kind="replace_step",
                                                   action="click", value="Pagar"))
    assert not _proposal_is_destructive(RepairProposal(diagnosis="", fix_kind="insert_before", action="wait"))
    assert not _proposal_is_destructive(RepairProposal(diagnosis="", fix_kind="replace_step",
                                                       action="click", target="Consultar"))


# ---- B2: puente RunResult → failure ---------------------------------------------------------------
def test_failure_from():
    from talos.journal import DONE, FAILED
    run = types.SimpleNamespace(journal=types.SimpleNamespace(records=[
        types.SimpleNamespace(index=0, action="goto", status=DONE, url="u0", error=None),
        types.SimpleNamespace(index=2, action="click", status=FAILED, url="u2", error="boom"),
    ]), error="algo")
    assert failure_from(run) == {"step_index": 2, "error": "boom", "url": "u2"}
    sin = types.SimpleNamespace(journal=None, error="oops")
    assert failure_from(sin) == {"step_index": 0, "error": "oops", "url": None}


# ---- M4: el lazo tolera fallos transitorios del modelo --------------------------------------------
def test_drive_tolera_fallos_transitorios():
    page = FakePage(dom={"#q": [{"visible": True}]}, eval_value="x")
    model = ScriptedModel([RuntimeError("429"),                       # 1er extract falla…
                           AgentDecision(thought="", action="fill", target="Q", selector="#q", value="1"),
                           AgentDecision(thought="", action="arrived")])
    steps, note, _ = _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=6, transcript=[])
    assert note == "arrived" and [s.action for s in steps] == [FILL]   # se recuperó del fallo


def test_drive_se_rinde_tras_3_fallos_seguidos():
    page = FakePage(dom={}, eval_value="x")
    model = ScriptedModel([RuntimeError("a"), RuntimeError("b"), RuntimeError("c")])
    steps, note, _ = _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=6, transcript=[])
    assert steps == [] and "no decidió" in note
