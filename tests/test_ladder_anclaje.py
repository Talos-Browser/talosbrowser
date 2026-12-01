"""RN-02 en la escalera: un valor del peldaño LLM solo se acepta si aparece en el texto VISIBLE de la página
(comparado normalizado). Campos derivados exentos por campo (``Field.derived``) y global (``ground_llm=False``)."""
import pytest

from talos import ladder as ld
from talos.ladder import extract_fields
from talos.recipe import Field
from tests._fakes import FakeModel, FakePage

_TEXTO = ("# Ficha\nNombre: ÁLVARO   Pérez Núñez S.A.S.\nFecha de vencimiento: 2024-03-15\n"
          "Valor: $1.234.567,50\nEstado: VIGENTE\nCiudad: Bogotá D.C.")


def _run(valores, campos, texto=_TEXTO, **kw):
    page = FakePage(dom={}, eval_value=texto)
    return extract_fields(page, campos, model=FakeModel(valores), **kw)


def test_inventado_ausente_queda_none_con_motivo():
    v, _s, prov = _run({"sku": "ZZ-INVENTADO-123"}, [Field("sku", "sku")])
    assert v["sku"] is None
    assert prov["sku"] == "llm_rechazado:no_en_texto_visible"


def test_oculto_no_cuenta_como_visible():
    # el texto oculto no llega ni a inner_text ni al markdown del walker: "99 años" no está en el texto visible
    v, _s, prov = _run({"garantia": "99 años"}, [Field("garantia", "garantia")], texto="# Ficha\nNombre: Producto Alfa")
    assert v["garantia"] is None and prov["garantia"].startswith("llm_rechazado")


@pytest.mark.parametrize("valor", [
    "Alvaro Perez Nunez SAS",          # sin tildes, espacios colapsados, sin puntos de la sigla
    "ALVARO PEREZ NUNEZ",              # mayúsculas
    "Perez Nunez Alvaro",              # reordenado: mismas palabras
    "15 de marzo de 2024",             # fecha con otro formato (mes por nombre)
    "15/03/2024",
    "1234567.50",                      # número sin separadores de miles
    "$ 1.234.567,50",
    "vigente",
    "Bogota",
])
def test_parafrasis_legitima_se_sigue_aceptando(valor):
    v, _s, prov = _run({"x": valor}, [Field("x", "x")])
    assert v["x"] == valor and prov["x"] == "llm"


@pytest.mark.parametrize("valor", [
    "16 de marzo de 2024",             # otro día
    "15 de abril de 2024",             # otro mes
    "1.234.568,50",                    # otro número
    "Alvaro Gomez Ruiz",               # nombre distinto
    "CANCELADO",
])
def test_cambiar_un_dato_se_rechaza(valor):
    v, _s, prov = _run({"x": valor}, [Field("x", "x")])
    assert v["x"] is None and prov["x"] == "llm_rechazado:no_en_texto_visible"


def test_lista_conserva_solo_lo_anclado():
    v, _s, prov = _run({"x": ["VIGENTE", "INVENTADO-9"]}, [Field("x", "x", many=True)])
    assert v["x"] == ["VIGENTE"] and prov["x"] == "llm"
    v, _s, prov = _run({"x": ["INVENTADO-9"]}, [Field("x", "x", many=True)])
    assert v["x"] is None and prov["x"].startswith("llm_rechazado")


def test_campo_derivado_queda_exento():
    campos = [Field("resumen", "resumen", derived=True), Field("sku", "sku")]
    v, _s, prov = _run({"resumen": "Contrato vigente de alto valor", "sku": "ZZ-9"}, campos)
    assert v["resumen"] == "Contrato vigente de alto valor" and prov["resumen"] == "llm"
    assert v["sku"] is None


def test_apagado_global_conserva_comportamiento_previo():
    v, _s, prov = _run({"sku": "ZZ-INVENTADO-123"}, [Field("sku", "sku")], ground_llm=False)
    assert v["sku"] == "ZZ-INVENTADO-123" and prov["sku"] == "llm"


def test_sin_texto_visible_se_abstiene():
    v, _s, _p = _run({"x": "algo"}, [Field("x", "x")], texto="")
    assert v["x"] is None                                  # ante la duda, abstenerse (RN-02)


def test_field_derived_va_y_viene_en_dict():
    f = Field("r", "resumen", derived=True)
    assert f.to_dict()["derived"] is True and Field.from_dict(f.to_dict()).derived is True
    assert "derived" not in Field("a").to_dict()           # apagado: serialización idéntica a la previa


def test_grounded_unidad():
    norm = ld._fold(_TEXTO)
    words, nums = ld._grounding_tokens(norm)
    assert ld._grounded("Estado vigente", norm, set(words), set(nums))
    assert not ld._grounded("", norm, set(words), set(nums))
    assert not ld._grounded("!!!", norm, set(words), set(nums))
