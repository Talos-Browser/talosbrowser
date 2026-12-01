"""Cobertura de los caminos de error y de borde de ``ladder``, ``healing``, ``locators`` y ``extract``.

Cada prueba afirma un COMPORTAMIENTO (RN-02: dato no hallado = None, un fallo del modelo/navegador no se
convierte en dato, ningún peldaño tumba la extracción), no solo que la línea corra. Sin navegador: dobles locales.
"""
from __future__ import annotations

import logging
from typing import Any

import pytest
from _fakes import FakeLocator, FakeModel, FakePage, ScriptedModel

from talos import extract as ex
from talos import healing as H
from talos import ladder as ld
from talos import locators as L
from talos.recipe import Field


# --------------------------------------------------------------------------------------------------
# Dobles
# --------------------------------------------------------------------------------------------------
class Boom(Exception):
    pass


class PageEval(FakePage):
    """FakePage cuyo ``evaluate`` despacha por una subcadena del JS (o por función)."""

    def __init__(self, dom=None, handlers: dict | None = None, **kw):
        super().__init__(dom=dom, **kw)
        self.handlers = handlers or {}

    def evaluate(self, js, *args):
        for key, h in self.handlers.items():
            if key in js:
                if isinstance(h, BaseException):
                    raise h
                return h(*args) if callable(h) else h
        return self.eval_value


class RaisingLocatorPage(FakePage):
    def locator(self, selector):
        raise Boom("locator")


class El:
    """Elemento de fila con control fino (visible/raise/subelementos)."""

    def __init__(self, visible=True, vis_raises=False, subs: dict | None = None):
        self._visible, self._vis_raises, self._subs = visible, vis_raises, subs or {}

    def is_visible(self):
        if self._vis_raises:
            raise Boom("is_visible")
        return self._visible

    def locator(self, sel):
        v = self._subs.get(sel)
        if isinstance(v, BaseException):
            raise v
        return v if v is not None else FakeLocator(FakePage(), sel, [])


class RowsLoc:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


def _sub(page, sel, **el):
    return FakeLocator(page, sel, [el])


# --------------------------------------------------------------------------------------------------
# ladder: peldaño 1 (lectura por selector)
# --------------------------------------------------------------------------------------------------
def test_read_selector_many_salta_ocultos_vacios_y_los_que_explotan():
    page = FakePage(dom={".c": [
        {"visible": True, "text": "uno"},
        {"visible": False, "text": "oculto"},          # texto de una plantilla oculta: NO es dato
        {"visible": True, "text": "   "},              # vacío tras strip: no cuenta
        {"visible": True, "text": "dos"},
    ]})
    assert ld._read_selector(page, ".c", many=True) == ["uno", "dos"]


def test_read_selector_many_is_visible_que_lanza_se_descarta():
    class Weird(FakeLocator):
        def all(self):
            ok = FakeLocator(self.page, self.selector, [{"visible": True, "text": "ok"}])

            class Bad:
                def is_visible(self):
                    raise Boom("detached")

            return [Bad(), ok]

    page = FakePage()
    page.locator = lambda s: Weird(page, s, [{"visible": True}])
    assert ld._read_selector(page, "x", many=True) == ["ok"]


def test_read_selector_many_todo_vacio_es_none_no_lista_vacia():
    page = FakePage(dom={".c": [{"visible": False, "text": "a"}, {"visible": True, "text": ""}]})
    assert ld._read_selector(page, ".c", many=True) is None


def test_read_selector_primero_oculto_es_none_y_error_del_navegador_es_none():
    page = FakePage(dom={".h": [{"visible": False, "text": "no"}]})
    assert ld._read_selector(page, ".h") is None
    assert ld._read_selector(RaisingLocatorPage(), ".h") is None          # un fallo nunca se vuelve dato


def test_read_selector_atributo():
    page = FakePage(dom={"a": [{"visible": True, "attrs": {"href": " /x "}}]})
    assert ld._read_selector(page, "a", attr="href") == "/x"
    assert ld._read_selector(page, "a", attr="src") is None


# --------------------------------------------------------------------------------------------------
# ladder: grupos
# --------------------------------------------------------------------------------------------------
def _group_field():
    return Field(name="filas", row_selector="tr.r", item_fields=[
        Field(name="nombre", selector=".n"),
        Field(name="url", selector="a", attr="href"),
        Field(name="sinsel"),                                    # sin selector → None, no se inventa
    ])


def test_extract_group_alinea_registros_y_descarta_filas_invalidas():
    pg = FakePage()
    fila_ok = El(subs={
        ".n": _sub(pg, ".n", visible=True, text="Ana"),
        "a": _sub(pg, "a", visible=True, attrs={"href": "/a"}),
    })
    fila_oculta = El(visible=False, subs={".n": _sub(pg, ".n", visible=True, text="FANTASMA")})
    fila_rota = El(vis_raises=True)
    fila_sin_datos = El(subs={".n": _sub(pg, ".n", visible=False, text="oculto")})   # celda invisible
    fila_sub_explota = El(subs={".n": Boom("x"), "a": _sub(pg, "a", visible=True, attrs={"href": "/b"})})
    pg.locator = lambda s: RowsLoc([fila_ok, fila_oculta, fila_rota, fila_sin_datos, fila_sub_explota])
    out = ld._extract_group(pg, _group_field())
    assert out == [
        {"nombre": "Ana", "url": "/a", "sinsel": None},
        {"nombre": None, "url": "/b", "sinsel": None},          # error en una celda → None, la fila sigue
    ]


def test_extract_group_sin_filas_o_con_error_es_none():
    pg = FakePage()
    pg.locator = lambda s: RowsLoc([])
    assert ld._extract_group(pg, _group_field()) is None
    assert ld._extract_group(RaisingLocatorPage(), _group_field()) is None


def test_extract_fields_grupo_tiene_procedencia_group():
    pg = FakePage()
    pg.locator = lambda s: RowsLoc([El(subs={".n": _sub(pg, ".n", visible=True, text="Ana")})])
    f = Field(name="filas", row_selector="tr", item_fields=[Field(name="nombre", selector=".n")])
    vals, sels, prov = ld.extract_fields(pg, [f])
    assert vals["filas"] == [{"nombre": "Ana"}] and prov["filas"] == "group" and "filas" not in sels


# --------------------------------------------------------------------------------------------------
# ladder: tablas / kv
# --------------------------------------------------------------------------------------------------
def test_extract_tables_y_kv_blindados():
    boom = PageEval(handlers={"querySelectorAll": Boom("js")})
    assert ld.extract_tables(boom) == []
    assert ld.extract_kv(boom) == []
    assert ld.extract_tables(PageEval(eval_value="no es lista")) == []
    assert ld.extract_kv(PageEval(eval_value={"x": 1})) == []
    # pares mal formados se ignoran, los buenos pasan
    assert ld.extract_kv(PageEval(eval_value=[["a", "b"], ["solo"], "x", ["a", "b", "c"]])) == [("a", "b")]


def test_table_pairs_ignora_registros_que_no_son_par():
    t = [{"records": [["k", "v"], {"a": "1", "b": "2"}, {"unico": "9"}, [1, 2], ["x"]]}]
    assert ld._table_pairs(t) == [("k", "v"), ("unico", "9")]


def test_match_pairs_sin_etiqueta_utilizable_es_none():
    # nombre y descripción sin ningún alfanumérico → no hay con qué casar (RN-02)
    assert ld._match_pairs([("a", "b")], Field(name="???", description="!!")) is None


# --------------------------------------------------------------------------------------------------
# ladder: modelo dinámico y LLM
# --------------------------------------------------------------------------------------------------
def test_build_model_desambigua_nombres_que_colisionan_al_sanear():
    Model, alias = ld._build_model([Field(name="a-b"), Field(name="a b"), Field(name="1x")])
    assert len(alias) == 3 and set(alias.values()) == {"a-b", "a b", "1x"}
    assert all(k.isidentifier() for k in alias)
    assert Model().__dict__ and all(v is None for v in Model().__dict__.values())     # todo Optional → None


def test_extract_llm_sin_modelo_o_sin_campos_es_vacio_y_fallo_del_modelo_no_tumba():
    pg = FakePage(eval_value="texto")
    assert ld._extract_llm(pg, [Field(name="a")], None) == {}
    assert ld._extract_llm(pg, [], FakeModel()) == {}
    assert ld._extract_llm(pg, [Field(name="a")], ScriptedModel([Boom("429")])) == {}


# --------------------------------------------------------------------------------------------------
# ladder: aprender selectores
# --------------------------------------------------------------------------------------------------
_XP = ('xpath=//th[normalize-space(.)="Estado" or normalize-space(.)="Estado:"]'
       '/following-sibling::td[1]')


def _anchor_page(text="VIGENTE", count_el=1, info=None):
    info = {"label": "Estado", "ptag": "th", "etag": "td"} if info is None else info
    dom = {_XP: [{"visible": True, "text": text}] * count_el}
    return PageEval(dom=dom, handlers={"previousElementSibling": info})


def test_learn_anchor_devuelve_xpath_verificado():
    assert ld._learn_anchor_selector(_anchor_page(), "VIGENTE") == _XP


def test_learn_anchor_rechaza_lo_no_verificable():
    # valor releído distinto → no se aprende un selector que lea otra cosa
    assert ld._learn_anchor_selector(_anchor_page(text="OTRO"), "VIGENTE") is None
    # xpath ambiguo (2 nodos) → no es único
    assert ld._learn_anchor_selector(_anchor_page(count_el=2), "VIGENTE") is None
    # JS sin ancla / forma inválida
    assert ld._learn_anchor_selector(PageEval(handlers={"previousElementSibling": None}), "V") is None
    assert ld._learn_anchor_selector(PageEval(handlers={"previousElementSibling": {"x": 1}}), "V") is None
    # el navegador falla
    assert ld._learn_anchor_selector(PageEval(handlers={"previousElementSibling": Boom("js")}), "V") is None


def test_learn_selector_valor_vacio_o_no_texto_es_none():
    pg = FakePage()
    assert ld._learn_selector(pg, "") is None
    assert ld._learn_selector(pg, None) is None
    assert ld._learn_selector(pg, 123) is None


def test_learn_selector_prefiere_el_ancla():
    assert ld._learn_selector(_anchor_page(), "VIGENTE") == _XP


def _loose_page(stable_eval, structural_eval=None, text="V1", dup=False):
    """Valor suelto (sin ancla): get_by_text lo halla y el JS de selector estable/estructural responde."""
    els = [{"visible": True, "text": text, "eval": None}]
    if dup:
        els = els * 2

    def stable_or_struct(js_arg=None, *a):
        return None

    pg = PageEval(dom={"#v": [{"visible": True, "text": text}], "body > div > span:nth-of-type(2)":
                       [{"visible": True, "text": text}]})
    pg.get_by_text = lambda t, exact=True: _Loose(pg, els, stable_eval, structural_eval)
    return pg


class _Loose(FakeLocator):
    def __init__(self, page, els, stable_eval, structural_eval):
        super().__init__(page, ":text", els)
        self._stable, self._struct = stable_eval, structural_eval

    @property
    def first(self):
        return _Loose(self.page, self._els[:1], self._stable, self._struct)

    def evaluate(self, js):
        if "const parts" in js:                      # _JS_STRUCTURAL
            if isinstance(self._struct, BaseException):
                raise self._struct
            return self._struct
        return self._stable                          # _stable_selector_from


def test_learn_selector_atributo_estable_del_nodo_verificado_releyendo():
    assert ld._learn_selector(_loose_page("#v"), "V1") == "#v"
    # el selector estable existe pero relee OTRO texto → no se aprende (RN-02)
    pg = _loose_page("#v")
    pg.dom["#v"][0]["text"] = "otro"
    assert ld._learn_selector(pg, "V1") is None


def test_learn_selector_estructural_solo_si_se_pide():
    pg = _loose_page(None, "body > div > span:nth-of-type(2)")
    assert ld._learn_selector(pg, "V1") is None                                          # opt-in apagado
    assert ld._learn_selector(pg, "V1", structural=True) == "body > div > span:nth-of-type(2)"


def test_learn_selector_estructural_que_no_relee_igual_no_se_aprende():
    pg = _loose_page(None, "body > div > span:nth-of-type(2)")
    pg.dom["body > div > span:nth-of-type(2)"][0]["text"] = "distinto"
    assert ld._learn_selector(pg, "V1", structural=True) is None


def test_learn_selector_texto_duplicado_o_error_es_none():
    assert ld._learn_selector(_loose_page("#v", dup=True), "V1") is None
    pg = FakePage()

    def boom(*a, **k):
        raise Boom("x")

    pg.get_by_text = boom
    pg.evaluate = lambda *a: None
    assert ld._learn_selector(pg, "V1") is None


def test_structural_selector_blindado():
    assert ld._structural_selector(_Loose(FakePage(), [{}], None, "body > p")) == "body > p"
    assert ld._structural_selector(_Loose(FakePage(), [{}], None, Boom("js"))) is None
    assert ld._structural_selector(_Loose(FakePage(), [{}], None, "")) is None
    assert ld._structural_selector(_Loose(FakePage(), [{}], None, 5)) is None


# --------------------------------------------------------------------------------------------------
# ladder: orquestación (extract_fields)
# --------------------------------------------------------------------------------------------------
def test_extract_fields_kv_aprende_selector_y_many_attr_no_se_resuelven_por_kv():
    pg = PageEval(
        dom={_XP: [{"visible": True, "text": "VIGENTE"}]},
        handlers={"previousElementSibling": {"label": "Estado", "ptag": "th", "etag": "td"},
                  "querySelectorAll('tr')": [["Estado", "VIGENTE"], ["Cédula", "123"]]})
    fields = [Field(name="Estado"), Field(name="cedula", description="Cédula", many=True),
              Field(name="enlace", description="Cédula", attr="href")]
    vals, sels, prov = ld.extract_fields(pg, fields)
    assert vals["Estado"] == "VIGENTE" and prov["Estado"] == "kv" and sels["Estado"] == _XP
    # many/attr nunca salen del kv: sin modelo quedan en None (RN-02), no se les cuela "123"
    assert vals["cedula"] is None and vals["enlace"] is None
    assert "cedula" not in prov and "enlace" not in prov


def test_extract_fields_llm_aprende_selector_y_vacios_siguen_pendientes():
    pg = PageEval(
        dom={_XP: [{"visible": True, "text": "VIGENTE"}]},
        handlers={"previousElementSibling": {"label": "Estado", "ptag": "th", "etag": "td"}})
    fields = [Field(name="estado"), Field(name="otro"), Field(name="lista", many=True)]
    model = FakeModel({"estado": "VIGENTE", "otro": "", "lista": ["a", "b"]})
    pg.eval_value = "Estado VIGENTE a b"               # el texto visible que el modelo "vio" (anclaje RN-02)
    vals, sels, prov = ld.extract_fields(pg, fields, model)
    assert vals["estado"] == "VIGENTE" and prov["estado"] == "llm" and sels["estado"] == _XP
    assert vals["otro"] is None                       # cadena vacía del modelo = no hallado
    assert vals["lista"] == ["a", "b"] and "lista" not in sels      # una lista no aprende selector


class VisionModel:
    """Modelo sin extract útil: solo visión."""

    def __init__(self, fn):
        self.fn = fn
        self.calls = 0

    def extract(self, content, schema, instruction=None):
        return schema()

    def read_field(self, png, prompt):
        self.calls += 1
        return self.fn(prompt)


def test_extract_fields_vision_tiene_tope_y_salta_many_attr():
    pg = FakePage(eval_value="")
    pg.locator = lambda s: FakeLocator(pg, s, [])
    pg.screenshot = lambda **k: b"png"
    m = VisionModel(lambda p: "valor-" + p)
    fields = [Field(name="m", many=True), Field(name="at", attr="href")] + [Field(name=f"f{i}") for i in range(5)]
    vals, _, prov = ld.extract_fields(pg, fields, m)
    assert m.calls == ld._VISION_BUDGET == 3            # el tope de presupuesto manda
    assert [n for n, p in prov.items() if p == "vision"] == ["f0", "f1", "f2"]
    assert vals["f3"] is None and vals["f4"] is None and vals["m"] is None and vals["at"] is None


def test_extract_fields_vision_que_explota_no_tumba_pero_si_gasta_presupuesto():
    pg = FakePage(eval_value="")
    pg.locator = lambda s: FakeLocator(pg, s, [])
    pg.screenshot = lambda **k: b"png"

    def fn(prompt):
        if prompt == "f0":
            raise Boom("vision")
        return "ok-" + prompt

    m = VisionModel(fn)
    fields = [Field(name=f"f{i}") for i in range(4)]
    vals, _, prov = ld.extract_fields(pg, fields, m)
    # vision_read se traga el error (devuelve None): el intento fallido SÍ gasta presupuesto (3 llamadas, no 4)
    assert vals["f0"] is None and "f0" not in prov
    assert vals["f1"] == "ok-f1" and vals["f2"] == "ok-f2" and vals["f3"] is None
    assert m.calls == 3


def test_extract_fields_vision_devuelve_vacio_es_none():
    pg = FakePage(eval_value="")
    pg.locator = lambda s: FakeLocator(pg, s, [])
    pg.screenshot = lambda **k: b"png"
    vals, _, prov = ld.extract_fields(pg, [Field(name="a")], VisionModel(lambda p: "   "))
    assert vals["a"] is None and prov == {}


# --------------------------------------------------------------------------------------------------
# ladder: OCR y visión directa
# --------------------------------------------------------------------------------------------------
def test_ocr_extract_falla_con_gracia():
    f = [Field(name="a")]

    def malo(data):
        raise Boom("ocr")

    assert ld.ocr_extract(b"x", f, FakeModel({"a": "1"}), malo) == {}                  # OCR cae → {}
    assert ld.ocr_extract(b"x", f, FakeModel({"a": "1"}), lambda d: "") == {}          # texto vacío
    assert ld.ocr_extract(b"x", f, FakeModel({"a": "1"}), lambda d: 123) == {}         # no es str
    assert ld.ocr_extract(b"x", f, ScriptedModel([Boom("llm")]), lambda d: "texto") == {}   # LLM cae
    assert ld.ocr_extract(b"x", f, FakeModel({"a": "1"}), lambda d: "texto") == {"a": "1"}


def test_ocr_extract_acepta_objeto_con_to_text():
    class Ocr:
        def to_text(self, b):
            return "hola"

    assert ld.ocr_extract(b"x", [Field(name="a")], FakeModel({"a": "z"}), Ocr()) == {"a": "z"}


def test_vision_read_casos():
    pg = FakePage()
    pg.locator = lambda s: FakeLocator(pg, s, [])          # sin <main> → fotografía la página
    pg.screenshot = lambda **k: b"png"

    class SoloCaptcha:
        def read_captcha(self, png, hint):
            return " abc "

    assert ld.vision_read(pg, "x", object()) is None                       # no sabe ver
    assert ld.vision_read(pg, "x", SoloCaptcha()) == "abc"                 # cae a read_captcha
    pg.screenshot = lambda **k: (_ for _ in ()).throw(Boom("shot"))

    class V:
        def read_field(self, png, p):
            return "x"

    assert ld.vision_read(pg, "x", V()) is None                            # el fallo no es dato


# --------------------------------------------------------------------------------------------------
# extract.py
# --------------------------------------------------------------------------------------------------
def test_page_to_markdown_cae_a_innertext_y_trunca():
    class P:
        def __init__(self, a, b):
            self.a, self.b, self.n = a, b, 0

        def evaluate(self, js, *x):
            self.n += 1
            v = self.a if self.n == 1 else self.b
            if isinstance(v, BaseException):
                raise v
            return v

    assert ex.page_to_markdown(P("# T", "otro")) == "# T"
    assert ex.page_to_markdown(P("  ", "texto plano")) == "texto plano"        # walker vacío → innerText
    assert ex.page_to_markdown(P(Boom("js"), "plano")) == "plano"              # JS que falla → innerText
    assert ex.page_to_markdown(P(Boom("js"), Boom("js2"))) == ""               # todo falla → "" (no inventa)
    assert ex.page_to_markdown(P(None, None)) == ""
    out = ex.page_to_markdown(P("a" * 50, ""), max_chars=10)
    assert out == "a" * 10 + "\n…(truncado)"


def test_extract_to_pasa_markdown_y_schema_al_modelo():
    from pydantic import BaseModel
    from typing import Optional

    class S(BaseModel):
        n: Optional[str] = None

    pg = FakePage(eval_value="# hola")
    m = ScriptedModel([S(n="x")])
    assert ex.extract_to(pg, S, m, "ojo").n == "x"
    assert m.calls[0]["content"] == "# hola" and m.calls[0]["instruction"] == "ojo"


# --------------------------------------------------------------------------------------------------
# healing.py
# --------------------------------------------------------------------------------------------------
class SemPage(FakePage):
    """Página sin localizadores semánticos que funcionen (fuerza el self-heal)."""

    def __init__(self, dom=None, inspect_value: Any = None, **kw):
        super().__init__(dom=dom, **kw)
        self.inspect_value = inspect_value

    def get_by_label(self, *a, **k):
        return FakeLocator(self, "lbl", [])

    def get_by_placeholder(self, *a, **k):
        return FakeLocator(self, "ph", [])

    def get_by_role(self, *a, **k):
        return FakeLocator(self, "role", [])


def _patch_inspect(monkeypatch, value=None, exc=None):
    def fake(page):
        if exc:
            raise exc
        return value if value is not None else {"forms": []}

    monkeypatch.setattr(H, "inspect_page", fake)


def test_ask_model_inspeccion_o_modelo_fallan_dan_none(monkeypatch, caplog):
    _patch_inspect(monkeypatch, exc=Boom("x"))
    assert H._ask_model(SemPage(), "d", "campo", FakeModel()) is None
    _patch_inspect(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="talos.healing"):
        assert H._ask_model(SemPage(), "d", "campo", ScriptedModel([Boom("429")])) is None
    assert any("falló" in r.message for r in caplog.records)
    assert H._ask_model(SemPage(), "d", "campo", ScriptedModel(["no soy un HealedLocator"])) is None


def test_ask_model_devuelve_la_decision(monkeypatch):
    _patch_inspect(monkeypatch)
    d = H.HealedLocator(razon="r", selector="#a", confianza=0.9)
    assert H._ask_model(SemPage(), "d", "campo", ScriptedModel([d])) is d


def test_heal_fill_y_click_reparan_solo_con_confianza_suficiente(monkeypatch):
    _patch_inspect(monkeypatch)
    pg = SemPage(dom={"#ok": [{"visible": True}]})
    alto = ScriptedModel([H.HealedLocator(razon="r", selector="#ok", confianza=0.9)])
    assert H.heal_fill(pg, "Cédula", "1", alto) is True
    assert ("fill", "#ok", "1") in pg.actions
    assert H.heal_click(pg, "Consultar", alto) is True
    assert ("click", "#ok") in pg.actions
    # confianza baja → NO se toca nada (evita enviar el formulario por error)
    pg2 = SemPage(dom={"#ok": [{"visible": True}]})
    bajo = ScriptedModel([H.HealedLocator(razon="r", selector="#ok", confianza=0.2)])
    assert H.heal_fill(pg2, "Cédula", "1", bajo) is False
    assert H.heal_click(pg2, "Consultar", bajo) is False
    assert pg2.actions == []
    # sin modelo → False (no repara)
    assert H.heal_fill(pg2, "Cédula", "1") is False and H.heal_click(pg2, "Consultar") is False


def test_heal_fill_y_click_false_si_el_selector_del_modelo_explota(monkeypatch):
    _patch_inspect(monkeypatch)
    pg = SemPage()
    real = pg.locator

    def loc(sel):
        if sel == "#mal":
            raise Boom("selector inválido")
        return real(sel)

    pg.locator = loc
    m = ScriptedModel([H.HealedLocator(razon="r", selector="#mal", confianza=0.9)])
    assert H.heal_fill(pg, "Cédula", "1", m) is False
    assert H.heal_click(pg, "Consultar", m) is False


def test_stable_selector_y_firma_devuelven_none_si_evaluate_lanza():
    class Bad:
        def evaluate(self, js):
            raise Boom("js")

    assert H._stable_selector_from(Bad()) is None
    assert H.element_signature(Bad()) is None


def test_interactive_elements_blindado():
    assert H.interactive_elements(PageEval(handlers={"querySelectorAll": Boom("js")})) == []
    assert H.interactive_elements(PageEval(eval_value="no lista")) == []
    assert H.interactive_elements(PageEval(eval_value=[{"i": 0}])) == [{"i": 0}]


def _els(sel="#btn"):
    return [{"i": 0, "role": "button", "name": "Consultar", "type": "", "sel": sel},
            {"i": 1, "role": "textbox", "name": "Doc", "type": "text", "sel": None}]


def _ch(index=0, conf=0.9):
    return H._Choice(razon="r", index=index, confianza=conf)


def test_choose_element_descarta_lo_dudoso():
    pg = PageEval(dom={"#btn": [{"visible": True}]}, eval_value=_els())
    assert H._choose_element(pg, "Consultar", "botón", ScriptedModel([_ch()])) == "#btn"
    assert H._choose_element(PageEval(eval_value=[]), "x", "campo", ScriptedModel([_ch()])) is None   # sin interactivos
    assert H._choose_element(pg, "x", "campo", ScriptedModel([Boom("429")])) is None                 # modelo cae
    assert H._choose_element(pg, "x", "campo", ScriptedModel(["basura"])) is None                    # tipo erróneo
    assert H._choose_element(pg, "x", "campo", ScriptedModel([_ch(index=-1)])) is None               # ninguno encaja
    assert H._choose_element(pg, "x", "campo", ScriptedModel([_ch(conf=0.1)])) is None               # baja confianza
    assert H._choose_element(pg, "x", "campo", ScriptedModel([_ch(index=7)])) is None                # índice inventado
    assert H._choose_element(pg, "x", "campo", ScriptedModel([_ch(index=1)])) is None                # sin selector derivado
    # el selector elegido ya no es visible / explota al sondear → None
    oculto = PageEval(dom={"#btn": [{"visible": False}]}, eval_value=_els())
    assert H._choose_element(oculto, "x", "campo", ScriptedModel([_ch()])) is None
    roto = PageEval(eval_value=_els())
    roto.locator = lambda s: (_ for _ in ()).throw(Boom("x"))
    assert H._choose_element(roto, "x", "campo", ScriptedModel([_ch()])) is None


def test_resolve_selector_cached_que_explota_cae_a_otras_vias():
    pg = SemPage()
    real = pg.locator

    def loc(sel):
        if sel == "#viejo":
            raise Boom("x")
        return real(sel)

    pg.locator = loc
    assert H.resolve_selector(pg, "Cédula", cached="#viejo") is None          # sin modelo y sin semántica


def test_resolve_selector_semantico_ambiguo_o_roto_no_se_acepta():
    # el locator semántico existe y deriva #dup, pero hay 2 nodos → no es único → no 'semantic'
    pg = SemPage(dom={"#dup": [{"visible": True, "eval": "#dup"}, {"visible": True}]})
    pg.get_by_label = lambda *a, **k: FakeLocator(pg, "lbl", [{"visible": True, "eval": "#dup"}])
    assert H.resolve_selector(pg, "Cédula") is None
    # el sondeo del selector derivado explota → tampoco
    pg2 = SemPage()
    pg2.get_by_label = lambda *a, **k: FakeLocator(pg2, "lbl", [{"visible": True, "eval": "#x"}])
    pg2.locator = lambda s: (_ for _ in ()).throw(Boom("x"))
    assert H.resolve_selector(pg2, "Cédula") is None


def test_resolve_selector_heal_por_eleccion_y_respaldo_redactado(monkeypatch):
    _patch_inspect(monkeypatch)
    # (3a) elección de la lista
    pg = SemPage(dom={"#btn": [{"visible": True}]}, eval_value=_els())
    r = H.resolve_selector(pg, "Consultar", "botón", ScriptedModel([_ch()]))
    assert r and r.selector == "#btn" and r.source == "healed"
    # (3a) falla → (3b) el modelo redacta un selector que sí casa
    pg2 = SemPage(dom={"#red": [{"visible": True}]}, eval_value=[])
    red = H.HealedLocator(razon="r", selector="#red", confianza=0.8)
    r2 = H.resolve_selector(pg2, "Consultar", "botón", ScriptedModel([red]))
    assert r2 and r2.selector == "#red" and r2.source == "healed"
    # (3b) con confianza baja o selector que no casa/explota → None (nunca éxito falso)
    bajo = H.HealedLocator(razon="r", selector="#red", confianza=0.1)
    assert H.resolve_selector(SemPage(dom={"#red": [{"visible": True}]}, eval_value=[]), "x", "campo",
                              ScriptedModel([bajo])) is None
    pg3 = SemPage(eval_value=[])
    assert H.resolve_selector(pg3, "x", "campo", ScriptedModel([red])) is None        # #red no existe
    pg4 = SemPage(eval_value=[])
    pg4.locator = lambda s: (_ for _ in ()).throw(Boom("x"))
    assert H.resolve_selector(pg4, "x", "campo", ScriptedModel([red])) is None


def test_resolve_selector_eleccion_cuyo_sondeo_final_explota(monkeypatch):
    # _choose_element valida el selector una vez; si en el 2º sondeo explota, se cae al respaldo y luego None
    _patch_inspect(monkeypatch)
    pg = SemPage(dom={"#btn": [{"visible": True}]}, eval_value=_els())
    real = pg.locator
    n = {"btn": 0}

    def loc(sel):
        if sel == "#btn":
            n["btn"] += 1
            if n["btn"] >= 2:
                raise Boom("x")
        return real(sel)

    pg.locator = loc
    model = ScriptedModel([_ch(), H.HealedLocator(razon="r", selector="#btn", confianza=0.9)])
    assert H.resolve_selector(pg, "Consultar", "botón", model) is None


# --------------------------------------------------------------------------------------------------
# locators.py
# --------------------------------------------------------------------------------------------------
class LPage:
    """Página falsa con las APIs semánticas de Playwright; ``loc`` decide qué localizador devuelve cada una."""

    def __init__(self, found: dict | None = None):
        self.found = found or {}          # clave: 'label'|'ph'|'role'|'css:<sel>'|'xpath' → lista de elementos
        self.actions: list = []

    def _l(self, key):
        return FakeLocator(self, key, self.found.get(key, []))

    def get_by_label(self, *a, **k):
        return self._l("label")

    def get_by_placeholder(self, *a, **k):
        return self._l("ph")

    def get_by_role(self, *a, **k):
        return self._l("role:" + a[0])

    def get_by_text(self, *a, **k):
        return self._l("text")

    def locator(self, sel):
        return self._l("xpath" if sel.startswith("xpath=") else "css")


def test_first_visible_ignora_candidatos_que_explotan():
    def malo():
        raise Boom("x")

    ok = FakeLocator(FakePage(), "s", [{"visible": True}])
    assert L._first_visible([malo, lambda: FakeLocator(FakePage(), "v", []), lambda: ok]).selector == "s"
    assert L._first_visible([malo]) is None


def test_xp_lit_maneja_comillas():
    assert L._xp_lit("abc") == "'abc'"
    assert L._xp_lit("it's") == '"it\'s"'
    assert L._xp_lit("a'b\"c") == "concat('a', \"'\", 'b\"c')"


def test_field_y_button_hallan_por_los_respaldos_plegados():
    pg = LPage({"xpath": [{"visible": True}]})
    assert L.field(pg, "Número") is not None            # solo el respaldo XPath plegado lo halla
    assert L.button(pg, "Búsqueda") is not None
    assert L.field(LPage(), "x") is None and L.button(LPage(), "x") is None


def test_smart_fill_y_click_estrictos_lanzan_y_no_estrictos_avisan(caplog):
    vacio = LPage()
    with caplog.at_level(logging.WARNING, logger="talos.locators"):
        assert L.smart_fill(vacio, "Doc", "1") is False
        assert L.smart_click(vacio, "Ir") is False
    assert len(caplog.records) == 2
    with pytest.raises(LookupError):
        L.smart_fill(vacio, "Doc", "1", strict=True)
    with pytest.raises(LookupError):
        L.smart_click(vacio, "Ir", strict=True)
    pg = LPage({"label": [{"visible": True}], "role:button": [{"visible": True}]})
    assert L.smart_fill(pg, "Doc", "1") is True
    assert L.smart_click(pg, "Ir") is True


def test_select_field_y_smart_select():
    assert L.select_field(LPage(), "País") is None
    assert L.smart_select(LPage(), "País", "Colombia") is False
    pg = LPage({"label": [{"visible": True}]})
    assert L.select_field(pg, "País") is not None
    assert L.smart_select(pg, "País", "Colombia") is True

    # FakeLocator.select_option no acepta label= → lanza → reintenta por value (no deja el <select> sin tocar)
    assert ("select", "label", "Colombia") in pg.actions
