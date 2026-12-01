"""El selector que la escalera APRENDE tras pagar el LLM: en una tabla horizontal (th en ``thead``, valores en ``td``) el
hermano anterior de un ``td`` es otro VALOR, no una etiqueta. Antes se anclaba ahí («el td tras el td 'Taller Alfa SAS'»):
el selector solo servía para esa consulta y desalineaba los campos (hallado con ``bench/agente_receta.py``: la receta
aprendida daba todo ``None`` en la consulta siguiente). Ahora ancla por el encabezado de la columna. Chromium real."""
from __future__ import annotations

import pytest
from playwright.sync_api import sync_playwright

from talos.ladder import _learn_anchor_selector, _learn_selector

TABLA = ('<table><thead><tr><th>Documento</th><th>Nombre</th><th>Estado</th></tr></thead><tbody><tr><td>{d}</td>'
         '<td>{n}</td><td>{e}</td></tr></tbody></table>')
DL = '<dl><div><dt>Estado:</dt><dd>{e}</dd></div></dl>'


@pytest.fixture(scope="module")
def pagina():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b.new_page()
        b.close()


def test_tabla_horizontal_ancla_por_el_encabezado_de_la_columna(pagina):
    pagina.set_content(TABLA.format(d="1001", n="Taller Alfa SAS", e="VIGENTE res. 4417"))
    for valor in ("1001", "Taller Alfa SAS", "VIGENTE res. 4417"):
        xp = _learn_anchor_selector(pagina, valor)
        assert xp and "th[normalize-space(.)=" in xp and valor not in xp      # el ancla es la etiqueta, no el dato
    xp = _learn_anchor_selector(pagina, "VIGENTE res. 4417")
    # sirve para OTRA consulta: lee el valor de la misma columna
    pagina.set_content(TABLA.format(d="1002", n="Comercial Beta", e="SUSPENDIDO res. 5230"))
    assert pagina.locator(xp).inner_text().strip() == "SUSPENDIDO res. 5230"


def test_dato_suelto_sin_etiqueta_no_se_ancla_a_otro_valor(pagina):
    pagina.set_content("<div><span>9001</span><span>VIGENTE</span></div>")
    assert _learn_anchor_selector(pagina, "VIGENTE") is None          # el hermano es otro valor: sin ancla


def test_dt_dd_y_th_td_de_siempre_siguen_anclando(pagina):
    pagina.set_content(DL.format(e="VIGENTE res. 4417"))
    xp = _learn_anchor_selector(pagina, "VIGENTE res. 4417")
    assert xp and "following-sibling::dd" in xp
    pagina.set_content("<table><tr><th>Estado</th><td>VIGENTE res. 4417</td></tr></table>")
    assert "following-sibling::td" in _learn_anchor_selector(pagina, "VIGENTE res. 4417")


def test_learn_selector_usa_el_encabezado(pagina):
    pagina.set_content(TABLA.format(d="1001", n="Taller Alfa SAS", e="VIGENTE res. 4417"))
    assert "th[normalize-space" in _learn_selector(pagina, "VIGENTE res. 4417")
