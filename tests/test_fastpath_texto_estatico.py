"""El texto por HTTP estático debe dar el mismo valor que ``inner_text`` del navegador."""
import pytest

from talos.fastpath import _extract_static
from talos.recipe import Field

HTML = """<html><body>
<p id=a>$<b>1.500</b></p>
<p id=b>Pre<span>cio</span> <i>total</i>: <b>$</b><u>1</u>.<u>500</u></p>
<p id=c>Hola<br>mundo</p>
<div id=d>uno<div>dos</div>tres<script>var x=1;</script></div>
<p id=e>a<em>b</em>c</p>
<table><tr id=f><td>Estado:</td><td>VIGENTE</td></tr></table>
</body></html>"""

# Valores medidos con Chromium (inner_text con espacios colapsados) sobre este mismo HTML.
ESPERADO = {"a": "$1.500", "b": "Precio total: $1.500", "c": "Hola mundo", "d": "uno dos tres",
            "e": "abc", "f": "Estado: VIGENTE"}


@pytest.mark.parametrize("modo", ["css", "xpath"])
def test_texto_en_linea_se_pega_como_el_navegador(modo):
    sel = (lambda k: f"#{k}") if modo == "css" else (lambda k: f"//*[@id='{k}']")
    data = _extract_static(HTML, [Field(name=k, selector=sel(k)) for k in ESPERADO])
    assert data == ESPERADO
