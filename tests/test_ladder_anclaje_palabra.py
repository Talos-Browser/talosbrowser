"""RN-02: el anclaje por subcadena no puede casar DENTRO de una palabra/número ('Activo' dentro de 'Inactivo')."""
import pytest

from talos import ladder as ld
from talos.ladder import extract_fields
from talos.recipe import Field
from tests._fakes import FakeModel, FakePage

_TEXTO = "# Ficha\nEstado: Inactivo\nTotal: 12345 unidades\nReferencia: ABC-5678X"


def _run(valor):
    page = FakePage(dom={}, eval_value=_TEXTO)
    return extract_fields(page, [Field("x", "x")], model=FakeModel({"x": valor}))


@pytest.mark.parametrize("valor", ["Activo", "1234", "ctivo", "BC-5678"])
def test_fragmento_de_palabra_no_es_anclaje(valor):
    v, _s, prov = _run(valor)
    assert v["x"] is None and prov["x"] == "llm_rechazado:no_en_texto_visible"


@pytest.mark.parametrize("valor", ["Inactivo", "12345", "ABC-5678X", "Estado: Inactivo", "12345 unidades"])
def test_valor_completo_sigue_aceptado(valor):
    v, _s, prov = _run(valor)
    assert v["x"] == valor and prov["x"] == "llm"


def test_grounded_unidad_limites():
    txt = ld._fold("Estado: Inactivo")
    w, n = ld._grounding_tokens(txt)
    assert not ld._grounded("Activo", txt, set(w), set(n))
    assert ld._grounded("inactivo", txt, set(w), set(n))
