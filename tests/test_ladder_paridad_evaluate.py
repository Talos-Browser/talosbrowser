"""Paridad del camino rápido de la escalera (UN ``evaluate``) con la ruta por elemento (``is_visible`` +
``inner_text`` por viaje CDP), con Chromium REAL. Cada caso de visibilidad compara el resultado nuevo con la
referencia ``*_cdp`` y comprueba que el camino rápido SÍ se usó (o que cayó a la ruta vieja cuando debe)."""
import pytest

from talos import ladder as ld
from talos.recipe import Field


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")

_HTML = """<!doctype html><html><body>
<ul id=l>
 <li class=r><b class=n>visible uno</b><i class=p> $1 </i><a class=lk href=" /a1 ">x</a></li>
 <li class=r style="display:none"><b class=n>fila oculta</b><i class=p>$2</i></li>
 <li class=r><b class=n style="display:none">nombre oculto</b><i class=p>$3</i></li>
 <li class=r style="visibility:hidden"><b class=n style="visibility:visible">hijo visible de oculto</b><i class=p>$4</i></li>
 <li class=r><b class=n style="opacity:0">opacidad cero</b><i class=p>$5</i></li>
 <li class=r style="content-visibility:hidden"><b class=n>content-vis</b><i class=p>$6</i></li>
 <li class=r><details><summary class=n>resumen</summary><b class=n>dentro de details</b></details><i class=p>$7</i></li>
 <details><li class=r><b class=n>fila en details cerrado</b><i class=p>$8</i></li></details>
 <li class=r><b class=n style="width:0;height:0;display:block;overflow:hidden"></b><i class=p>$9</i></li>
 <li class=r><b class=n style="display:block;width:0;height:10px">ancho cero</b><i class=p>$10</i></li>
 <li class=r><b class=n style="display:contents">contents con texto</b><i class=p>$11</i></li>
 <li class=r><b class=n style="display:contents"></b><i class=p>$12</i></li>
 <li class=r><b class=n style="display:contents"><u style="display:contents"><s>anidado contents</s></u></b><i class=p>$13</i></li>
 <li class=r><b class=n>   </b><i class=p>&nbsp;$14&nbsp;</i></li>
 <li class=r><i class=p>sin nombre $15</i></li>
 <li class=r><b class=n></b><i class=p></i></li>
 <li class=r style="position:absolute;left:-9999px"><b class=n>fuera de pantalla</b><i class=p>$16</i></li>
 <li class=r><b class=n style="position:absolute">posicionado</b><span class=n>segundo n</span><i class=p>$17</i></li>
 <li class=r><b class=n>linea 1<br>linea 2</b><i class=p style="text-transform:uppercase">mayus $18</i></li>
 <li class=r><b class=n style="visibility:collapse">collapse</b><i class=p>$19</i></li>
</ul>
<p class=t style="display:none">oculto primero</p><p class=t>visible segundo</p><p class=t>  </p><p class=t>tercero</p>
<div style="display:none"><span class=anc>dentro de ancestro oculto</span></div><span class=anc>afuera</span>
<svg><text class=sv>texto svg</text></svg>
<a class=lk href="/z">lk</a><a class=lk>sin href</a>
<ul><li class=v><x-h><span class=n>luz</span></x-h></li></ul>
</body></html>"""

_HTML_SOMBRA = """<!doctype html><body><li class=r id=h></li><li class=r><b class=n>luz</b></li><script>
const h=document.getElementById('h'); const s=h.attachShadow({mode:'open'}); s.innerHTML='<b class=n>en sombra</b>';
</script></body>"""


@pytest.fixture(scope="module")
def pagina():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        br = pw.chromium.launch(headless=True)
        try:
            pg = br.new_page()
            pg.set_content(_HTML)
            yield pg
        finally:
            br.close()


def _espiar(pg):
    """Cuenta los evaluate que hace el código bajo prueba (el camino rápido hace exactamente uno)."""
    llamadas = []
    orig = pg.evaluate

    def ev(js, arg=None):
        llamadas.append(1)
        return orig(js, arg)
    pg.evaluate = ev
    return llamadas, lambda: setattr(pg, "evaluate", orig)


def _grupo(sel_fila="li.r", subs=(("n", "b.n", None), ("p", "i.p", None))):
    return Field(name="g", row_selector=sel_fila,
                 item_fields=[Field(name=n, selector=s, attr=a) for n, s, a in subs])


def _comparar_lectura(pg, selector, *, many=False, attr=None, rapido=True):
    llamadas, restaurar = _espiar(pg)
    try:
        nuevo = ld._read_selector(pg, selector, many=many, attr=attr)
    finally:
        restaurar()
    viejo = ld._read_selector_cdp(pg, selector, many=many, attr=attr)
    assert nuevo == viejo, (selector, nuevo, viejo)
    assert (len(llamadas) == 1) is rapido, (selector, len(llamadas))
    return nuevo


def test_grupo_con_todos_los_casos_de_visibilidad_es_identico(pagina):
    f = _grupo()
    llamadas, restaurar = _espiar(pagina)
    try:
        nuevo = ld._extract_group(pagina, f)
    finally:
        restaurar()
    assert len(llamadas) == 1                      # UN viaje, no uno por elemento
    viejo = ld._extract_group_cdp(pagina, f)
    assert nuevo == viejo
    assert nuevo and len(nuevo) >= 10              # el caso no es trivial
    nombres = [r["n"] for r in nuevo]
    # decisiones de Playwright que la regla JS debe respetar:
    assert "opacidad cero" in nombres              # opacity:0 cuenta como visible
    assert "hijo visible de oculto" not in nombres  # la fila padre está oculta: se salta entera
    assert "fila oculta" not in nombres and "nombre oculto" not in nombres


def test_grupo_con_atributo_y_sub_selector_ausente(pagina):
    f = _grupo(subs=(("lk", "a.lk", "href"), ("x", "u.no", None), ("sin", None, None)))
    assert ld._extract_group(pagina, f) == ld._extract_group_cdp(pagina, f)


def test_grupo_sin_filas_es_none(pagina):
    f = _grupo("li.noexiste")
    assert ld._extract_group(pagina, f) is None
    assert ld._extract_group_cdp(pagina, f) is None


@pytest.mark.parametrize("selector,many", [
    ("b.n", True), ("b.n", False), ("i.p", True), ("p.t", False), ("p.t", True), (".anc", False), (".anc", True),
    ("li.r:nth-child(3) .n", False), ("li.r > b", True), ("ul#l li:not(.x) i", True), (".no-existe", False),
    (".no-existe", True), ("details > summary", True), ("details b", True), ("li.r:has(i.p) b", True),
])
def test_lectura_css_identica(pagina, selector, many):
    _comparar_lectura(pagina, selector, many=many)


def test_lectura_atributo_identica(pagina):
    _comparar_lectura(pagina, "a.lk", many=True, attr="href")
    _comparar_lectura(pagina, "a.lk", attr="href")
    _comparar_lectura(pagina, "a.lk", attr="data-no-existe")
    _comparar_lectura(pagina, "li.r a", attr="href")


@pytest.mark.parametrize("selector,many", [
    ("text=visible segundo", False), ("xpath=//p[@class='t']", True), ("//p[@class='t']", True),
    ("p.t >> nth=1", False), ("p:has-text('tercero')", False), ("p:visible", True), ("css=p.t", True),
    ("li.r >> b.n", True), ("p:text('tercero')", False),
])
def test_selectores_de_playwright_caen_a_la_ruta_vieja(pagina, selector, many):
    _comparar_lectura(pagina, selector, many=many, rapido=False)


def test_selector_css_invalido_no_inventa_nada(pagina):
    assert ld._read_selector(pagina, "li[[", many=True) is None
    assert ld._read_selector_cdp(pagina, "li[[", many=True) is None


def test_svg_cae_a_la_ruta_vieja_con_el_mismo_resultado(pagina):
    assert ld._read_selector(pagina, "text.sv") == ld._read_selector_cdp(pagina, "text.sv")


def test_sombra_abierta_cae_a_la_ruta_vieja_y_ve_lo_mismo(pagina):
    pagina.set_content(_HTML_SOMBRA)
    try:
        llamadas, restaurar = _espiar(pagina)
        try:
            nuevo = ld._extract_group(pagina, _grupo(subs=(("n", "b.n", None),)))
        finally:
            restaurar()
        assert nuevo == ld._extract_group_cdp(pagina, _grupo(subs=(("n", "b.n", None),)))
        assert len(llamadas) == 1                  # el rápido dijo unsupported; el resto va por locators
        # con sombra abierta se cae a la ruta de Playwright (su motor y querySelectorAll pueden discrepar)
        assert ld._read_selector(pagina, "b.n", many=True) == ld._read_selector_cdp(pagina, "b.n", many=True)
        assert ld._read_selector(pagina, "b.n", many=True) == ld._read_selector_cdp(pagina, "b.n", many=True)
    finally:
        pagina.set_content(_HTML)


def test_details_abierto_y_cierre_dinamico(pagina):
    pagina.evaluate("document.querySelector('details').open = true")
    try:
        _comparar_lectura(pagina, "details b", many=True)
        assert ld._extract_group(pagina, _grupo()) == ld._extract_group_cdp(pagina, _grupo())
    finally:
        pagina.set_content(_HTML)


def test_interruptor_apagado_usa_solo_la_ruta_vieja(pagina, monkeypatch):
    monkeypatch.setattr(ld, "_FAST", False)
    llamadas, restaurar = _espiar(pagina)
    try:
        assert ld._extract_group(pagina, _grupo()) == ld._extract_group_cdp(pagina, _grupo())
        ld._read_selector(pagina, "b.n", many=True)
    finally:
        restaurar()
    assert llamadas == []


def test_evaluate_que_lanza_cae_a_la_ruta_vieja(pagina):
    orig = pagina.evaluate

    def roto(js, arg=None):
        raise RuntimeError("boom")
    pagina.evaluate = roto
    try:
        nuevo = ld._extract_group(pagina, _grupo())
    finally:
        pagina.evaluate = orig
    assert nuevo == ld._extract_group_cdp(pagina, _grupo())


def test_doble_con_evaluate_que_no_es_del_camino_rapido_cae_a_la_ruta_vieja():
    """``FakePage.evaluate`` devuelve cualquier cosa (markdown, tablas): sin la marca de la escalera se ignora."""
    from tests._fakes import FakePage
    pg = FakePage(dom={".c": [{"text": "uno", "visible": True}]}, eval_value={"vals": ["ajeno"]})
    assert ld._read_selector(pg, ".c") == "uno"
