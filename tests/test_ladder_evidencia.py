"""``Config.ground_llm_evidence``: el LLM devuelve valor + cita literal y el valor solo entra si la cita está en el
texto visible, contiene el valor y trae (ella o su línea) la etiqueta o un término de la descripción del campo.
Dobles de ``tests/_fakes.py``, sin navegador ni red. Apagado = el camino de siempre."""
import types

import pytest

from talos import Config
from talos import ladder as ld
from talos.ladder import extract_fields
from talos.recipe import Field
from tests._fakes import FakeModel, FakePage

_TEXTO = ("# Aviso\nSe ofrece Taladro Percutor a un precio de $245.000. La oferta fue publicada el 3 de marzo de 2026.\n"
          "El articulo esta disponible en Medellin y lo vende Importadora Zafiro. La referencia de envio es ENV-482-X.\n"
          "Codigo SKU: SK-1234-A\nPrecio\n$99.900\nContacto: Ferreteria Nogal")


def _run(valores, campos, texto=_TEXTO, **kw):
    """``valores``: {campo: {"value","evidence"}}; el schema real es plano (``campo`` + ``campo_evidence``)."""
    plano = {}
    for k, v in valores.items():
        plano[k], plano[k + "_evidence"] = v["value"], v["evidence"]
    page = FakePage(dom={}, eval_value=texto)
    return extract_fields(page, campos, model=FakeModel(plano), ground_llm_evidence=True, **kw)


def _ev(value, evidence):
    return {"value": value, "evidence": evidence}


SKU = Field("sku", "Código SKU del producto")
PRECIO = Field("precio", "Precio de venta")
VEND = Field("vendedor", "Nombre del vendedor")


def test_valor_con_cita_y_etiqueta_se_acepta():
    v, _s, prov = _run({"sku": _ev("SK-1234-A", "Codigo SKU: SK-1234-A")}, [SKU])
    assert v["sku"] == "SK-1234-A" and prov["sku"] == "llm"


def test_invento_leido_de_otro_lugar_se_rechaza_por_falta_de_etiqueta():
    # el caso medido con el LLM real: la «referencia de envío» ENV-... SÍ está en la página, pero no es el SKU
    v, _s, prov = _run({"sku": _ev("ENV-482-X", "La referencia de envio es ENV-482-X.")}, [SKU])
    assert v["sku"] is None and prov["sku"] == "llm_rechazado:evidencia_sin_etiqueta"


def test_sin_cita_se_rechaza():
    v, _s, prov = _run({"sku": _ev("SK-1234-A", None)}, [SKU])
    assert v["sku"] is None and prov["sku"] == "llm_rechazado:sin_evidencia"
    v, _s, prov = _run({"sku": _ev("SK-1234-A", "   ")}, [SKU])
    assert v["sku"] is None and prov["sku"] == "llm_rechazado:sin_evidencia"


def test_cita_inventada_no_esta_en_el_texto():
    v, _s, prov = _run({"sku": _ev("SK-1234-A", "El SKU del producto es SK-1234-A")}, [SKU])
    assert v["sku"] is None and prov["sku"] == "llm_rechazado:evidencia_no_en_texto"


def test_cita_que_no_contiene_el_valor():
    v, _s, prov = _run({"sku": _ev("SK-1234-A", "Contacto: Ferreteria Nogal")}, [SKU])
    assert v["sku"] is None and prov["sku"] == "llm_rechazado:evidencia_sin_valor"


def test_etiqueta_en_la_misma_linea_fuera_de_la_cita():
    # la cita es solo el valor; la etiqueta está en su línea («Codigo SKU: …»)
    v, _s, prov = _run({"sku": _ev("SK-1234-A", "SK-1234-A")}, [SKU])
    assert v["sku"] == "SK-1234-A" and prov["sku"] == "llm"


def test_etiqueta_en_la_linea_de_arriba():
    v, _s, prov = _run({"precio": _ev("$99.900", "$99.900")}, [Field("precio", "Precio de venta")])
    assert v["precio"] == "$99.900" and prov["precio"] == "llm"


def test_cita_con_puntuacion_y_espacios_distintos_no_da_falso_rechazo():
    v, _s, prov = _run({"sku": _ev("SK-1234-A", "codigo  sku - SK-1234-A")}, [SKU])
    assert v["sku"] == "SK-1234-A", prov


def test_precio_en_prosa_sin_la_palabra_precio_usa_la_moneda():
    texto = "Noticias\nAna anuncio desde Cali una oferta: el producto sale por $1.500.000."
    v, _s, prov = _run({"precio": _ev("$1.500.000", "el producto sale por $1.500.000")}, [PRECIO], texto=texto)
    assert v["precio"] == "$1.500.000" and prov["precio"] == "llm"


def test_sinonimo_de_etiqueta():
    # «vende» en la cita ↔ campo «vendedor» (sinónimo/prefijo)
    v, _s, prov = _run({"vendedor": _ev("Importadora Zafiro", "lo vende Importadora Zafiro")}, [VEND])
    assert v["vendedor"] == "Importadora Zafiro" and prov["vendedor"] == "llm"


def test_valor_cambiado_respecto_de_la_cita():
    v, _s, prov = _run({"precio": _ev("$245.001", "un precio de $245.000")}, [PRECIO], ground_llm=False)
    assert v["precio"] is None and prov["precio"] == "llm_rechazado:evidencia_sin_valor"


def test_lista_conserva_solo_los_items_con_cita_valida():
    campo = Field("items", "Código SKU", many=True)
    v, _s, prov = _run({"items": {"value": ["SK-1234-A", "ENV-482-X"],
                                  "evidence": ["Codigo SKU: SK-1234-A", "La referencia de envio es ENV-482-X."]}},
                       [campo])
    assert v["items"] == ["SK-1234-A"] and prov["items"] == "llm"


def test_derivado_queda_exento():
    v, _s, prov = _run({"resumen": _ev("Aviso de un taladro", None)}, [Field("resumen", "Resumen", derived=True)])
    assert v["resumen"] == "Aviso de un taladro" and prov["resumen"] == "llm"


def test_numero_en_value_se_vuelve_texto():
    v, _s, prov = _run({"precio": {"value": 245000, "evidence": "un precio de $245.000"}}, [PRECIO])
    assert v["precio"] == "245000" and prov["precio"] == "llm"


def test_apagado_es_identico_al_anclaje_de_siempre():
    # sin el flag el modelo recibe el schema de siempre (valores planos) y el comportamiento no cambia
    page = FakePage(dom={}, eval_value=_TEXTO)
    v, _s, prov = extract_fields(page, [SKU], model=FakeModel({"sku": "ENV-482-X"}))
    assert v["sku"] == "ENV-482-X" and prov["sku"] == "llm"


def test_schema_pedido_incluye_value_y_evidence():
    class _Espia:
        def __init__(self):
            self.schema = None

        def extract(self, content, schema, instruction=None):
            self.schema = schema
            return schema()

    m = _Espia()
    extract_fields(FakePage(dom={}, eval_value=_TEXTO), [SKU], model=m, ground_llm_evidence=True)
    props = m.schema.model_json_schema()["properties"]
    assert set(props) == {"sku", "sku_evidence"}


def test_respuesta_plana_sin_cita_se_rechaza_sin_romper_el_parseo():
    # un modelo que ignora las claves _evidence (solo da el valor): el valor NO entra (sin cita) y nada revienta
    page = FakePage(dom={}, eval_value=_TEXTO)
    v, _s, prov = extract_fields(page, [SKU], model=FakeModel({"sku": "SK-1234-A"}), ground_llm_evidence=True)
    assert v["sku"] is None and prov["sku"] == "llm_rechazado:sin_evidencia"


def test_runner_pasa_el_flag_solo_si_esta_activo():
    from talos.runner import RecipeRunner
    assert RecipeRunner(types.SimpleNamespace(config=Config()))._evidence_kw() == {}
    assert RecipeRunner(types.SimpleNamespace(config=Config(ground_llm_evidence=True)))._evidence_kw() == \
        {"ground_llm_evidence": True}
    assert RecipeRunner(types.SimpleNamespace())._evidence_kw() == {}


@pytest.mark.parametrize("t,esperado", [("Fecha de publicación", True), ("nombre", True)])
def test_terminos_de_etiqueta(t, esperado):
    assert ld._label_terms(Field("x", t))
