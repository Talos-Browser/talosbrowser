"""``Config.llm_compact_schema`` (por defecto True): el peldaño LLM manda el schema COMPACTO en el prompt.

Apagado, el prompt es el de siempre byte a byte (el JSON-schema completo de Pydantic). Sin red real: un servidor falso
en 127.0.0.1 (puerto libre) guarda el cuerpo que recibe, y dobles de ``tests/_fakes.py``.
"""
from __future__ import annotations

import json
import types
import pytest

from talos import Config
from talos import ladder as ld
from talos.ladder import extract_fields
from talos.recipe import Field
from tests._fakes import FakeModel, FakePage

openai = pytest.importorskip("openai")

from talos.models.openai_compat import (  # noqa: E402
    SCHEMA_STYLE_ATTR, OpenAICompatModel, compact_schema_text)
from tests.test_cobertura_openai_compat import _Servidor, _ok  # noqa: E402

CAMPOS = [Field("producto", "Nombre del producto"), Field("precio", "Precio de venta"),
          Field("etiquetas", "Etiquetas del aviso", many=True)]
TEXTO = "# Aviso\nProducto: Taladro. Precio: $10.000."


@pytest.fixture
def srv():
    s = _Servidor()
    s.respuestas = [_ok('{"producto": "Taladro", "precio": "$10.000", "etiquetas": null}')]
    yield s
    s.cerrar()


def _prompt_usuario(srv) -> str:
    return srv.cuerpos[-1]["messages"][1]["content"]


def test_texto_compacto_lleva_campos_descripcion_y_tipo():
    M, _ = ld._build_model(CAMPOS)
    d = json.loads(compact_schema_text(M))
    assert list(d) == ["producto", "precio", "etiquetas"]
    assert d["producto"] == "Nombre del producto (texto o null)"
    assert d["etiquetas"] == "Etiquetas del aviso (lista de textos o null)"
    assert "anyOf" not in compact_schema_text(M) and "title" not in compact_schema_text(M)


def test_campo_sin_descripcion_usa_su_nombre():
    M, _ = ld._build_model([Field("sku")])
    assert json.loads(compact_schema_text(M)) == {"sku": "sku (texto o null)"}


def test_compacto_es_bastante_mas_corto_que_el_completo():
    M, _ = ld._build_model(CAMPOS)
    assert len(compact_schema_text(M)) < 0.7 * len(json.dumps(M.model_json_schema(), ensure_ascii=False))


def test_modelo_sin_marca_manda_el_schema_completo_byte_a_byte(srv):
    M, _ = ld._build_model(CAMPOS)
    OpenAICompatModel("m", srv.url).extract(TEXTO, M, "instr")
    assert _prompt_usuario(srv) == (
        f"SCHEMA:\n{json.dumps(M.model_json_schema(), ensure_ascii=False)}\n\nCONTENIDO:\n{TEXTO}")


def test_modelo_marcado_manda_el_compacto(srv):
    M, _ = ld._build_model(CAMPOS)
    setattr(M, SCHEMA_STYLE_ATTR, "compact")
    OpenAICompatModel("m", srv.url).extract(TEXTO, M, "instr")
    assert _prompt_usuario(srv) == f"SCHEMA:\n{compact_schema_text(M)}\n\nCONTENIDO:\n{TEXTO}"


class _Espia:
    def __init__(self):
        self.schemas = []

    def extract(self, content, schema, instruction=None):
        self.schemas.append(schema)
        return schema()


def _marca(schema):
    return getattr(schema, SCHEMA_STYLE_ATTR, None)


def test_ladder_marca_compacto_por_defecto_y_no_con_el_flag_apagado():
    page = FakePage(dom={}, eval_value=TEXTO)
    e = _Espia()
    extract_fields(page, CAMPOS, model=e)
    assert _marca(e.schemas[-1]) == "compact"
    extract_fields(page, CAMPOS, model=e, llm_compact_schema=False)
    assert _marca(e.schemas[-1]) is None


def test_ladder_con_evidencia_tambien_respeta_el_flag():
    page = FakePage(dom={}, eval_value=TEXTO)
    e = _Espia()
    extract_fields(page, CAMPOS, model=e, ground_llm_evidence=True)
    assert _marca(e.schemas[-1]) == "compact"
    extract_fields(page, CAMPOS, model=e, ground_llm_evidence=True, llm_compact_schema=False)
    assert _marca(e.schemas[-1]) is None


def test_extract_llm_directo():
    page = FakePage(dom={}, eval_value=TEXTO)
    e = _Espia()
    ld._extract_llm(page, CAMPOS, e)
    ld._extract_llm(page, CAMPOS, e, compact_schema=False)
    assert [_marca(s) for s in e.schemas] == ["compact", None]


def test_la_marca_no_cambia_lo_extraido():
    page = FakePage(dom={}, eval_value=TEXTO)
    campos = [Field("producto", "Nombre del producto")]
    a = extract_fields(page, campos, model=FakeModel({"producto": "Taladro"}))
    b = extract_fields(page, campos, model=FakeModel({"producto": "Taladro"}), llm_compact_schema=False)
    assert a[0] == b[0]


def test_config_por_defecto_y_runner():
    from talos.runner import RecipeRunner
    assert Config().llm_compact_schema is True
    assert RecipeRunner(types.SimpleNamespace(config=Config()))._evidence_kw() == {}
    assert RecipeRunner(types.SimpleNamespace(config=Config(llm_compact_schema=False)))._evidence_kw() == \
        {"llm_compact_schema": False}
    assert RecipeRunner(types.SimpleNamespace())._evidence_kw() == {}
    kw = RecipeRunner(types.SimpleNamespace(config=Config(llm_compact_schema=False, ground_llm_evidence=True)))
    assert kw._evidence_kw() == {"ground_llm_evidence": True, "llm_compact_schema": False}


def test_extremo_a_extremo_con_servidor_falso(srv):
    page = FakePage(dom={}, eval_value=TEXTO)
    m = OpenAICompatModel("m", srv.url)
    vals, _s, _p = extract_fields(page, CAMPOS, model=m, ground_llm=False)
    assert vals["producto"] == "Taladro"
    assert "(texto o null)" in _prompt_usuario(srv) and "anyOf" not in _prompt_usuario(srv)
    extract_fields(page, CAMPOS, model=m, ground_llm=False, llm_compact_schema=False)
    assert "anyOf" in _prompt_usuario(srv)


# ---------------------------------------------------------------- ocr_extract (mismo flag)
def test_ocr_extract_marca_compacto_por_defecto_y_no_con_el_flag_apagado():
    e = _Espia()
    ld.ocr_extract(b"x", CAMPOS, e, lambda d: TEXTO)
    assert _marca(e.schemas[-1]) == "compact"
    ld.ocr_extract(b"x", CAMPOS, e, lambda d: TEXTO, llm_compact_schema=False)
    assert _marca(e.schemas[-1]) is None


def test_ocr_extract_extremo_a_extremo_con_servidor_falso(srv):
    m = OpenAICompatModel("m", srv.url)
    assert ld.ocr_extract(b"x", CAMPOS, m, lambda d: TEXTO)["producto"] == "Taladro"
    assert "(texto o null)" in _prompt_usuario(srv) and "anyOf" not in _prompt_usuario(srv)
    srv.respuestas.append(_ok('{"producto": "Taladro", "precio": "$10.000", "etiquetas": null}'))
    ld.ocr_extract(b"x", CAMPOS, m, lambda d: TEXTO, llm_compact_schema=False)
    assert "anyOf" in _prompt_usuario(srv)


def test_runner_ocr_pasa_el_flag_solo_cuando_se_apago(monkeypatch):
    from talos.runner import RecipeRunner
    from talos.recipe import Recipe
    vistos = []
    monkeypatch.setattr(ld, "ocr_extract", lambda *a, **k: vistos.append((len(a), k)) or {})

    class _Pg:
        url = "http://127.0.0.1:9/x.pdf"
        context = types.SimpleNamespace(request=types.SimpleNamespace(
            get=lambda u: types.SimpleNamespace(body=lambda: b"%PDF")))

    for cfg in (Config(), Config(llm_compact_schema=False)):
        rr = RecipeRunner(types.SimpleNamespace(config=cfg, extract_model=object(), ocr=lambda d: "t"))
        r = Recipe("t")
        r.add_field("a", "A")
        rr._extract_pdf(_Pg(), r, {"a": None}, {"field_rungs": {}})
    assert vistos == [(4, {}), (4, {"llm_compact_schema": False})]       # por defecto, la llamada de siempre
