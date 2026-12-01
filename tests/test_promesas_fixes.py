"""Arreglos de la auditoría de promesas: BUG-6 (explore→WAIT), BUG-15 (smart_fill), BUG-8 (visión de campo),
robots en map_site y D1 (selector estructural). Lo que necesita DOM real usa Chromium y se omite sin él."""
import logging
import threading

import pytest
from _fakes import FakeModel, FakePage, ScriptedModel

from talos import locators as L
from talos import sitemap as SM
from talos.agent import AgentDecision, _decision_to_step, _drive
from talos.ladder import extract_fields, vision_read
from talos.lint import lint_write_recipe
from talos.models.openai_compat import OpenAICompatModel
from talos.recipe import CLICK, WAIT, Field, Recipe, Step
from talos.sitemap import map_site


def _chromium():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_chromium = pytest.mark.skipif(not _chromium(), reason="Chromium de Playwright no disponible")


@pytest.fixture
def pagina():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        p = b.new_page()
        yield p
        b.close()


# ---- BUG-6 / D4 ------------------------------------------------------------------------------------
def test_explore_emite_wait_aparte_para_wait_for_del_click():
    page = FakePage(dom={"#buscar": [{"visible": True}]}, eval_value="x")
    model = ScriptedModel([
        AgentDecision(thought="", action="click", target="Consultar", selector="#buscar", wait_for="#estado"),
        AgentDecision(thought="", action="arrived"),
    ])
    steps, note, _ = _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=6, transcript=[])
    assert note == "arrived"
    assert [s.action for s in steps] == [CLICK, WAIT]
    assert steps[0].wait_for is None and steps[1].wait_for == "#estado"


def test_decision_to_step_no_deja_wait_for_fuera_de_wait():
    s = _decision_to_step(AgentDecision(thought="", action="click", target="X", wait_for="load"), {})
    assert s.wait_for is None


def test_lint_avisa_wait_for_en_paso_que_no_es_wait():
    r = Recipe("x", start_url="https://e.com")
    r.steps = [Step(action=CLICK, target="Consultar", wait_for="#estado"), Step(action=WAIT, wait_for="#estado")]
    msgs = [i["msg"] for i in lint_write_recipe(r) if "wait_for" in i["msg"]]
    assert len(msgs) == 1 and "paso 0" in msgs[0]


# ---- BUG-15 / E6 -----------------------------------------------------------------------------------
@needs_chromium
def test_smart_fill_insensible_a_tildes(pagina):
    pagina.set_content('<label for="d">Numero de documento</label><input id="q1" name="zz">'
                       '<input id="d" name="yy">')
    assert L.smart_fill(pagina, "Número de documento", "445566") is True
    assert pagina.input_value("#d") == "445566"


@needs_chromium
def test_smart_fill_placeholder_con_tilde_y_mayusculas(pagina):
    pagina.set_content('<input id="a" name="x" placeholder="NÚMERO DE DOCUMENTO">')
    assert L.smart_fill(pagina, "numero de documento", "1") is True
    assert pagina.input_value("#a") == "1"


@needs_chromium
def test_smart_fill_no_encontrado_avisa_y_strict_lanza(pagina, caplog):
    pagina.set_content('<input id="a" name="x">')
    with caplog.at_level(logging.WARNING, logger="talos.locators"):
        assert L.smart_fill(pagina, "Inexistente", "1") is False
    assert "Inexistente" in caplog.text
    with pytest.raises(LookupError):
        L.smart_fill(pagina, "Inexistente", "1", strict=True)


# ---- BUG-8 / D2 ------------------------------------------------------------------------------------
class _ModeloCampo:
    def __init__(self):
        self.llamadas = []

    def read_field(self, image, description):
        self.llamadas.append(("field", description))
        return "Juan Perez Gomez"

    def read_captcha(self, image, hint=None):          # NO debe usarse si hay read_field
        self.llamadas.append(("captcha", hint))
        return "JuanPerezGomez"


class _SoloCaptcha:
    def read_captcha(self, image, hint=None):
        return "Ana Ruiz"


def test_vision_prefiere_read_field_y_conserva_espacios():
    m = _ModeloCampo()
    assert vision_read(FakePage(), "nombre", m) == "Juan Perez Gomez"
    assert m.llamadas == [("field", "nombre")]


def test_vision_respaldo_a_read_captcha():
    assert vision_read(FakePage(), "nombre", _SoloCaptcha()) == "Ana Ruiz"


def test_peldano_vision_usa_read_field():
    values, _, prov = extract_fields(FakePage(), [Field("nombre", "Nombre completo")], model=_ModeloCampo())
    assert values["nombre"] == "Juan Perez Gomez" and prov["nombre"] == "vision"


def test_openai_read_field_no_altera_el_texto():
    class _Msg:
        content = " Juan Perez Gomez \n"

    class _R:
        choices = [type("C", (), {"message": _Msg})()]
        usage = None

    class _Comp:
        def create(self, **kw):
            return _R()

    m = OpenAICompatModel.__new__(OpenAICompatModel)
    m._client = type("Cl", (), {"chat": type("Ch", (), {"completions": _Comp()})()})()
    m.model, m.temperature, m.captcha_max_tokens, m.captcha_reasoning_effort = "m", 0.0, 64, None
    m._usage_lock = threading.Lock()
    m.usage_log, m._usage_cap = [], 100
    assert m.read_field(b"png", "nombre") == "Juan Perez Gomez"


# ---- robots en map_site ----------------------------------------------------------------------------
class _Robots:
    def sitemaps(self, url):
        return []

    def can_fetch(self, url):
        return "privado" not in url


class _Resp:
    def __init__(self, content, status=200):
        self.content, self.status_code, self.headers = content, status, {}
        self.text = content.decode()


def _mapa(monkeypatch):
    xml = (b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           b'<url><loc>https://e.com/a</loc></url><url><loc>https://e.com/privado</loc></url></urlset>')
    monkeypatch.setattr(SM, "make_fetcher", lambda ua=None, proxy=None: (
        "fake", lambda u, lang, t: _Resp(xml) if u.endswith("sitemap.xml") else _Resp(b"", 404)))


def test_map_site_marca_las_prohibidas(monkeypatch):
    _mapa(monkeypatch)
    r = map_site("https://e.com/", robots=_Robots())
    assert {e.url: e.disallowed for e in r.entries} == {"https://e.com/a": False, "https://e.com/privado": True}


def test_map_site_excluye_prohibidas_opt_in(monkeypatch):
    _mapa(monkeypatch)
    r = map_site("https://e.com/", robots=_Robots(), exclude_disallowed=True)
    assert [e.url for e in r.entries] == ["https://e.com/a"]


# ---- D1: selector estructural sin id ---------------------------------------------------------------
class _Contador(FakeModel):
    llamadas = 0

    def extract(self, content, schema, instruction=None):
        _Contador.llamadas += 1
        return super().extract(content, schema, instruction)


@needs_chromium
def test_schema_llm_sin_id_no_aprende_ruta_estructural_por_defecto(pagina):
    pagina.set_content("<body><main><section><span>Juan Perez Gomez</span></section></main></body>")
    _Contador.llamadas = 0
    f = Field("nombre", "Nombre del titular")
    v1, sels, prov = extract_fields(pagina, [f], model=_Contador({"nombre": "Juan Perez Gomez"}))
    assert v1["nombre"] == "Juan Perez Gomez" and prov["nombre"] == "llm" and "nombre" not in sels


@needs_chromium
def test_schema_llm_sin_id_aprende_selector_y_segunda_corrida_hace_cero_llamadas(pagina):
    pagina.set_content("<body><main><section><span>Juan Perez Gomez</span></section></main></body>")
    _Contador.llamadas = 0
    f = Field("nombre", "Nombre del titular")
    v1, sels, prov = extract_fields(pagina, [f], model=_Contador({"nombre": "Juan Perez Gomez"}),
                                    learn_structural=True)
    assert v1["nombre"] == "Juan Perez Gomez" and prov["nombre"] == "llm" and _Contador.llamadas == 1
    assert "nombre" in sels
    f2 = Field("nombre", "Nombre del titular", selector=sels["nombre"])
    v2, _, prov2 = extract_fields(pagina, [f2], model=_Contador({"nombre": "otro"}))
    assert v2["nombre"] == "Juan Perez Gomez" and prov2["nombre"] == "cached" and _Contador.llamadas == 1


@needs_chromium
def test_smart_click_insensible_a_tildes_y_strict(pagina, caplog):
    pagina.set_content('<button onclick="document.title=\'ok\'">Búsqueda avanzada</button>'
                       '<input type="submit" value="Envíar">')
    assert L.smart_click(pagina, "busqueda AVANZADA") is True
    assert pagina.title() == "ok"
    assert L.button(pagina, "enviar") is not None
    with caplog.at_level(logging.WARNING, logger="talos.locators"):
        assert L.smart_click(pagina, "No existe") is False
    assert any("smart_click" in r.message for r in caplog.records)
    with pytest.raises(LookupError):
        L.smart_click(pagina, "No existe", strict=True)
