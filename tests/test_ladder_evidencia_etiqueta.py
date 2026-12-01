"""``ground_llm_evidence``: la cita correcta que NO repite la palabra de la etiqueta (no se rechaza) sin dejar pasar el invento.

Medido con Qwen3-4B: 13 de 68 valores correctos rechazados por ``evidencia_sin_etiqueta`` («## Cafetera Brewa Duo»,
«Se ofrece X a un precio de…», «El aviso aparecio el 17 de octubre de 2025»). Reglas nuevas, dentro de la misma opción:
(1) la etiqueta ESTRUCTURAL del DOM (``th`` de la columna, ``dt`` de un ``dd``, ``label``/``legend``, título de la
sección); (2) un encabezado que ES el valor, para un campo cuyo NOMBRE es producto/título; (3) el tipo del valor:
una fecha en un campo de fecha (si no la precede otro papel: entrega, vencimiento…) y «se ofrece X» para el producto.
Las dos primeras usan Chromium real con ``set_content``; el resto, dobles sin navegador."""
import pytest

from talos import ladder as ld
from talos.ladder import extract_fields
from talos.recipe import Field
from tests._fakes import FakeModel, FakePage

PRODUCTO = Field("producto", "Nombre del producto")
FECHA = Field("fecha", "Fecha de publicación")
SKU = Field("sku", "Código SKU del producto")
PRECIO = Field("precio", "Precio de venta")


def _run(campo, valor, cita, texto):
    page = FakePage(dom={}, eval_value=texto)
    plano = {campo.name: valor, campo.name + "_evidence": cita}
    v, _s, prov = extract_fields(page, [campo], model=FakeModel(plano), ground_llm_evidence=True)
    return v[campo.name], prov[campo.name]


# ------------------------------------------------------------------------------------------ tipo del valor
def test_fecha_en_prosa_sin_la_palabra_fecha_se_acepta():
    texto = "Aviso\nEl aviso aparecio el 17 de octubre de 2025. La referencia de envio es ENV-1-X."
    v, prov = _run(FECHA, "17 de octubre de 2025", "El aviso aparecio el 17 de octubre de 2025", texto)
    assert v == "17 de octubre de 2025" and prov == "llm"


def test_fecha_iso_con_cita_en_formato_largo():
    texto = "Aviso\nEl aviso aparecio el 17 de octubre de 2025."
    v, prov = _run(FECHA, "2025-10-17", "El aviso aparecio el 17 de octubre de 2025", texto)
    assert v == "2025-10-17" and prov == "llm"


def test_fecha_de_entrega_no_es_la_fecha_de_publicacion():
    # la fecha está en la página y en la cita, pero la precede «entrega»: otro papel, no se acepta (RN-02)
    texto = "Aviso\nEntrega estimada el 3 de noviembre de 2026.\nOtra cosa."
    v, prov = _run(FECHA, "3 de noviembre de 2026", "3 de noviembre de 2026", texto)
    assert v is None and prov == "llm_rechazado:evidencia_sin_etiqueta"
    v, prov = _run(FECHA, "3 de noviembre de 2026", "Entrega estimada el 3 de noviembre de 2026", texto)
    assert v is None and prov == "llm_rechazado:evidencia_sin_etiqueta"


def test_fecha_vencimiento_se_rechaza():
    texto = "Garantia\nLa garantia vence el 5 de enero de 2027."
    v, prov = _run(FECHA, "5 de enero de 2027", "La garantia vence el 5 de enero de 2027", texto)
    assert v is None and prov == "llm_rechazado:evidencia_sin_etiqueta"


def test_valor_que_no_es_fecha_no_hereda_la_regla_de_fecha():
    texto = "Aviso\nEl aviso aparecio en Medellin el 17 de octubre de 2025."
    v, prov = _run(FECHA, "Medellin", "El aviso aparecio en Medellin", texto)
    assert v is None and prov == "llm_rechazado:evidencia_sin_etiqueta"


def test_producto_introducido_por_se_ofrece():
    texto = "Se ofrece Termo Aislor 1L a un precio de 1.180.000 pesos. Lo vende Tienda Aurora SAS."
    v, prov = _run(PRODUCTO, "Termo Aislor 1L", "Se ofrece Termo Aislor 1L a un precio de 1.180.000 pesos.", texto)
    assert v == "Termo Aislor 1L" and prov == "llm"


def test_vendedor_no_se_acepta_como_producto_por_la_misma_frase():
    # «lo vende X» NO introduce un producto: el valor de otro campo atribuido al producto sigue rechazado
    texto = "Se ofrece Termo Aislor 1L a un precio de 1.180.000 pesos. Lo vende Tienda Aurora SAS."
    v, prov = _run(PRODUCTO, "Tienda Aurora SAS", "Lo vende Tienda Aurora SAS.", texto)
    assert v is None and prov == "llm_rechazado:evidencia_sin_etiqueta"


def test_referencia_de_envio_sigue_sin_ser_sku_ni_aunque_el_producto_se_nombre_en_la_descripcion():
    # el campo sku dice «del producto» en su descripción: eso no lo vuelve un campo de producto
    texto = "Se ofrece Termo Aislor 1L a un precio de 1.180.000 pesos. La referencia de envio es ENV-482-X."
    v, prov = _run(SKU, "ENV-482-X", "La referencia de envio es ENV-482-X.", texto)
    assert v is None and prov == "llm_rechazado:evidencia_sin_etiqueta"
    v, prov = _run(SKU, "Termo Aislor 1L", "Se ofrece Termo Aislor 1L a un precio de 1.180.000 pesos.", texto)
    assert v is None and prov == "llm_rechazado:evidencia_sin_etiqueta"


def test_regla_anterior_sigue_disponible_y_rechaza_lo_mismo_de_antes():
    # structural=False = la regla de solo texto (la que se midió con 13 falsos rechazos)
    page = FakePage(dom={}, eval_value="Aviso\nEl aviso aparecio el 17 de octubre de 2025.")
    llm, cites = {"fecha": "17 de octubre de 2025"}, {"fecha": "El aviso aparecio el 17 de octubre de 2025"}
    antes, why = ld._check_evidence(page, [FECHA], llm, cites, structural=False)
    assert antes["fecha"] is None and why["fecha"] == "llm_rechazado:evidencia_sin_etiqueta"
    ahora, why = ld._check_evidence(page, [FECHA], llm, cites)
    assert ahora["fecha"] == "17 de octubre de 2025" and not why


# ------------------------------------------------------------------------------------------ DOM (Chromium real)
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return bool(p.chromium.executable_path)
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="module")
def pagina():
    if not _chromium_ok():
        pytest.skip("Chromium de Playwright no disponible")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        br = p.chromium.launch(headless=True)
        pg = br.new_context().new_page()
        yield pg
        br.close()


def _check(pg, html, campo, valor, cita, **kw):
    pg.set_content(html)
    out, why = ld._check_evidence(pg, [campo], {campo.name: valor}, {campo.name: cita}, **kw)
    return out[campo.name], why.get(campo.name)


def test_encabezado_que_es_el_valor_hace_de_titulo(pagina):
    html = "<body><main><h2>Cafetera Brewa Duo</h2><p>Disponible en Cali.</p></main></body>"
    assert _check(pagina, html, PRODUCTO, "Cafetera Brewa Duo", "Cafetera Brewa Duo") == ("Cafetera Brewa Duo", None)
    # la regla vieja (solo texto) la rechazaba
    assert _check(pagina, html, PRODUCTO, "Cafetera Brewa Duo", "Cafetera Brewa Duo", structural=False) == \
        (None, "llm_rechazado:evidencia_sin_etiqueta")


def test_encabezado_no_vale_para_un_campo_que_no_es_de_titulo(pagina):
    html = "<body><main><h2>Cafetera Brewa Duo</h2><p>Disponible en Cali.</p></main></body>"
    assert _check(pagina, html, SKU, "Cafetera Brewa Duo", "Cafetera Brewa Duo") == \
        (None, "llm_rechazado:evidencia_sin_etiqueta")


def test_parrafo_que_no_es_encabezado_no_hace_de_titulo(pagina):
    html = "<body><main><p>Cafetera Brewa Duo</p></main></body>"
    assert _check(pagina, html, PRODUCTO, "Cafetera Brewa Duo", "Cafetera Brewa Duo") == \
        (None, "llm_rechazado:evidencia_sin_etiqueta")


def test_th_de_la_columna_es_la_etiqueta(pagina):
    html = ("<body><table><thead><tr><th>Ciudad</th><th>Tarifa</th></tr></thead>"
            "<tbody><tr><td>Medellin</td><td>10</td></tr></tbody></table></body>")
    campo = Field("ciudad", "Ciudad de la oferta")
    assert _check(pagina, html, campo, "Medellin", "Medellin") == ("Medellin", None)
    # el mismo valor en la columna de la tarifa NO toma la etiqueta «ciudad»
    assert _check(pagina, html, campo, "10", "10") == (None, "llm_rechazado:evidencia_sin_etiqueta")


def test_dt_de_un_dd_es_la_etiqueta(pagina):
    html = "<body><dl><dt>Vendedor</dt><dd>Almacen El Roble</dd><dt>Plazo</dt><dd>Ferreteria Nogal</dd></dl></body>"
    campo = Field("vendedor", "Nombre del vendedor")
    assert _check(pagina, html, campo, "Almacen El Roble", "Almacen El Roble") == ("Almacen El Roble", None)
    assert _check(pagina, html, campo, "Ferreteria Nogal", "Ferreteria Nogal") == \
        (None, "llm_rechazado:evidencia_sin_etiqueta")


def test_label_y_legend_son_etiquetas(pagina):
    html = ("<body><label>Telefono de contacto <span>555-0100</span></label>"
            "<fieldset><legend>Direccion</legend><span>Calle 1 # 2-3</span></fieldset></body>")
    assert _check(pagina, html, Field("telefono", "Teléfono"), "555-0100", "555-0100") == ("555-0100", None)
    assert _check(pagina, html, Field("direccion", "Dirección"), "Calle 1 # 2-3", "Calle 1 # 2-3") == \
        ("Calle 1 # 2-3", None)


def test_titulo_de_la_seccion_es_la_etiqueta(pagina):
    html = "<body><section><h3>Precio de venta</h3><div><span>$99.900</span></div></section></body>"
    assert _check(pagina, html, Field("precio", "Precio de venta"), "$99.900", "$99.900") == ("$99.900", None)
    html2 = "<body><section><h3>Contacto</h3><div><span>$99.900</span></div></section></body>"
    assert _check(pagina, html2, Field("sku", "Código SKU"), "$99.900", "$99.900") == \
        (None, "llm_rechazado:evidencia_sin_etiqueta")


def test_invento_leido_de_otro_lugar_sigue_rechazado_con_dom(pagina):
    # (la línea de arriba no puede ser la del SKU: la regla de texto ya mira «la línea anterior» si la cita la abre)
    html = ("<body><main><p>Codigo SKU: SK-1234-A</p><p>Envio gratis en la ciudad.</p>"
            "<p>La referencia de envio es ENV-482-X.</p></main></body>")
    for kw in ({}, {"structural": False}):
        assert _check(pagina, html, SKU, "ENV-482-X", "La referencia de envio es ENV-482-X.", **kw) == \
            (None, "llm_rechazado:evidencia_sin_etiqueta")


def test_dom_context_elige_el_elemento_mas_interno():
    dom = [("a b c", False, ["externo"]), ("b", True, ["interno"])]
    assert ld._dom_context(dom, "b") == ("interno", True)
    assert ld._dom_context(dom, "zzz") == ("", False)


# ------------------------------------------------------------------------------------------ cita con marcas HTML
def test_cita_con_etiquetas_html_copiadas_se_acepta():
    # un 7B real cita el marcado («<p>…</p>») y no el texto visible; sin marcas la cita sí está en la página
    texto = "Aviso\nEl aviso aparecio el 17 de octubre de 2025."
    v, prov = _run(FECHA, "2025-10-17", "<p>El aviso aparecio el 17 de octubre de 2025</p>", texto)
    assert v == "2025-10-17" and prov == "llm"


def test_cita_con_marcas_no_salva_un_invento():
    texto = "Aviso\nEl aviso aparecio el 17 de octubre de 2025."
    v, prov = _run(FECHA, "2031-01-01", "<p>El aviso aparecio el 17 de octubre de 2025</p>", texto)
    assert v is None and prov.startswith("llm_rechazado")
    v, prov = _run(FECHA, "2025-10-17", "<null>", texto)
    assert v is None and prov == "llm_rechazado:sin_evidencia"


def test_marcas_en_la_cita_son_tolerancia_de_la_opcion_nueva_solamente():
    # la regla vieja (sin DOM ni tipo) no cambia: _evidence_ok(extended=False) sigue rechazando la cita con marcas
    texto = "Aviso\nLa fecha de publicacion es 2025-10-17."
    ns = ld._squash(texto)
    ok, mot = ld._evidence_ok(FECHA, "2025-10-17", "<p>fecha de publicacion es 2025-10-17</p>", texto, ns, None, False)
    assert (ok, mot) == (False, "evidencia_no_en_texto")
    ok, mot = ld._evidence_ok(FECHA, "2025-10-17", "<p>fecha de publicacion es 2025-10-17</p>", texto, ns, None, True)
    assert ok is True
