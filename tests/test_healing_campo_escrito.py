"""El self-heal por elección no manda al LLM lo que hay escrito en un campo."""
import pytest
from playwright.sync_api import sync_playwright

from talos.healing import interactive_elements

SECRETO = "valor-sintetico-123"


@pytest.fixture(scope="module")
def pw_page():
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        yield pg
        br.close()


def test_enumeracion_no_usa_el_valor_de_un_campo_como_nombre(pw_page):
    pw_page.set_content(
        f'<input id="clave" type="password" value="{SECRETO}">'
        f'<input id="doc" type="text" value="{SECRETO}">'
        '<input id="ir" type="submit" value="Consultar">')
    els = interactive_elements(pw_page)
    assert SECRETO not in repr(els)
    # el valor de un botón sí es su nombre
    assert any(e["sel"] == "#ir" and e["name"] == "Consultar" for e in els)
