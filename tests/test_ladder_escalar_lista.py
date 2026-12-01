"""«un nodo, un campo» también entre un escalar y una lista (Chromium real, HTML sintético)."""
import pytest
from playwright.sync_api import sync_playwright

from talos import structfp
from talos.ladder import extract_fields
from talos.recipe import Field

V1 = ('<body><section class="ficha"><ul class="meta"><li class="chip">VIGENTE</li></ul><ul class="etiquetas">'
      '<li class="chip">Activo</li><li class="chip">Urgente</li><li class="chip">Nuevo</li></ul></section></body>')
V2 = ('<body><section class="ficha"><ul class="etiquetas"><li class="chip">Activo</li><li class="chip">Urgente</li>'
      '<li class="chip">Nuevo</li></ul></section></body>')


@pytest.fixture(scope="module")
def pg():
    with sync_playwright() as p:
        br = p.chromium.launch()
        yield br.new_page()
        br.close()


def test_escalar_curado_no_toma_un_item_de_una_lista_ya_leida(pg):
    pg.set_content(V1)
    fp = structfp.field_fingerprint(pg, "ul.meta li")
    assert fp
    pg.set_content(V2)             # el nodo del escalar desapareció; los chips de la lista siguen
    fs = [Field(name="etiquetas", selector="ul.etiquetas li.chip", many=True),
          Field(name="estado", selector="ul.meta li", fingerprint=fp)]
    vals, _sel, prov = extract_fields(pg, fs, heal_fp=True, fp_lists=True, fp_out={})
    assert vals["etiquetas"] == ["Activo", "Urgente", "Nuevo"]
    assert vals["estado"] is None and "estado" not in prov      # antes: 'Activo', el primer chip de la lista
