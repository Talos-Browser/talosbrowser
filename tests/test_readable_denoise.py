"""``denoise`` (Config.read_denoise): segunda pasada que poda comentarios/relacionados dentro de <main>.

Apagado = salida idéntica; encendido = nunca pierde oro respecto a apagado en el corpus sintético (el recall manda).
"""
import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("trafilatura")
pytest.importorskip("selectolax")

from talos.config import Config  # noqa: E402
from talos.readable import to_markdown  # noqa: E402

_BENCH = Path(__file__).resolve().parent.parent / "bench" / "techo_extraccion.py"
_spec = importlib.util.spec_from_file_location("techo_extraccion_bench", _BENCH)
_b = importlib.util.module_from_spec(_spec)
sys.modules["techo_extraccion_bench"] = _b
_spec.loader.exec_module(_b)

CASOS = _b.crear_corpus() + _b.crear_corpus_dificil()


def _caso(i):
    return next(x for x in CASOS if x["id"] == i)


def test_config_apagado_por_defecto():
    assert Config().read_denoise is False


@pytest.mark.parametrize("c", CASOS, ids=lambda c: c["id"])
def test_apagado_es_identico(c):
    assert to_markdown(c["html"], denoise=False).markdown == to_markdown(c["html"]).markdown


@pytest.mark.parametrize("c", CASOS, ids=lambda c: c["id"])
def test_denoise_nunca_pierde_oro_ni_agrega_fuga(c):
    off = _b.puntuar(to_markdown(c["html"]).markdown, c)
    on = _b.puntuar(to_markdown(c["html"], denoise=True).markdown, c)
    assert on["recall"] >= off["recall"]
    assert on["fuga"] <= off["fuga"]


def test_denoise_quita_comentarios_de_post_corto():
    c = _caso("cortomuchos0")
    assert _b.puntuar(to_markdown(c["html"]).markdown, c)["fuga"] > 0
    on = _b.puntuar(to_markdown(c["html"], denoise=True).markdown, c)
    assert on["recall"] == 1.0
    assert on["fuga"] == 0.0


def test_denoise_quita_comentarios_de_articulo():
    c = _caso("articulo0")
    assert _b.puntuar(to_markdown(c["html"]).markdown, c)["fuga"] > 0
    assert _b.puntuar(to_markdown(c["html"], denoise=True).markdown, c)["fuga"] == 0.0


def test_denoise_rescata_tabla_con_comentarios():
    c = _caso("tablacom0")
    assert _b.puntuar(to_markdown(c["html"], denoise=True).markdown, c)["recall"] == 1.0


def test_foro_con_respuestas_class_comment_conserva_todo():
    for c in (x for x in CASOS if x["tipo"] in ("foro_class_comment", "foro_envoltorio")):
        assert _b.puntuar(to_markdown(c["html"], denoise=True).markdown, c)["recall"] == 1.0


def test_sin_bloques_candidatos_no_cambia_nada():
    html = "<html><body><main><h1>T</h1><p>" + "texto util " * 40 + "</p></main></body></html>"
    assert to_markdown(html, denoise=True).markdown == to_markdown(html).markdown


def test_no_poda_el_contenedor_del_contenido():
    html = ("<html><body><div class='comments'><main><h1>T</h1><p>" + "contenido central " * 30 +
            "</p></main></div></body></html>")
    assert "contenido central" in to_markdown(html, denoise=True).markdown


def test_los_comentarios_del_codigo_no_se_podan():
    """Prism (``token comment``) y highlight.js (``hljs-comment``) marcan así los comentarios del código: son contenido."""
    parrafo = "<p>" + "Este articulo explica como configurar el servidor paso a paso con detalle. " * 6 + "</p>"
    codigo = ('<pre><code class="language-python"><span class="token comment"># paso uno: abrir el puerto</span>\n'
              'abrir(8080)\n<span class="hljs-comment"># paso dos: comprobar la respuesta</span>\ncomprobar()'
              '</code></pre>')
    html = f"<html><body><main><article><h1>Guia</h1>{parrafo}{codigo}{parrafo}</article></main></body></html>"
    md = to_markdown(html, denoise=True).markdown
    assert "paso uno" in md and "paso dos" in md
    assert md == to_markdown(html).markdown


@pytest.mark.parametrize("clase", ["entry-content comments-open", "post related-enabled", "content has-comments"])
def test_envoltorio_del_contenido_con_clase_compuesta_no_se_poda(clase):
    # la clase NO se parte por guiones: «comments-open» no es un bloque de comentarios (perdía el 75 % del artículo)
    cuerpo = " ".join(f"Frase numero {i} del cuerpo principal con palabras suficientes para contar." for i in range(40))
    intro = "Introduccion breve del articulo que si se debe conservar siempre en la salida final. " * 12
    html = (f"<html><head><title>T</title></head><body><main><h1>Titulo</h1><p>{intro}</p>"
            f"<div class='{clase}'><p>{cuerpo}</p></div></main></body></html>")
    assert to_markdown(html, denoise=True).markdown == to_markdown(html).markdown


# ---- boilerplate de página, filas de solo enlaces y series con fecha (sopa de div y tablas) ----
NUEVOS = _b.crear_corpus_nuevo()


@pytest.mark.parametrize("c", NUEVOS, ids=lambda c: c["id"])
def test_corpus_nuevo_apagado_identico_y_sin_perdidas(c):
    assert to_markdown(c["html"], denoise=False).markdown == to_markdown(c["html"]).markdown
    off = _b.puntuar(to_markdown(c["html"]).markdown, c)
    on = _b.puntuar(to_markdown(c["html"], denoise=True).markdown, c)
    assert on["recall"] >= off["recall"]
    assert on["fuga"] <= off["fuga"]


def _fuga_tipo(tipo, casos, **kw):
    cs = [c for c in casos if c["tipo"] == tipo]
    return sum(_b.puntuar(to_markdown(c["html"], **kw).markdown, c)["fuga"] for c in cs) / len(cs)


@pytest.mark.parametrize("tipo", ["sopa", "tabla"])
def test_baja_la_fuga_en_sopa_y_tabla(tipo):
    assert _fuga_tipo(tipo, CASOS, denoise=True) < _fuga_tipo(tipo, CASOS)


@pytest.mark.parametrize("tipo", ["sopa_serie_respuestas", "sopa_publicidad", "tabla_con_paginacion"])
def test_corpus_nuevo_baja_la_fuga(tipo):
    assert _fuga_tipo(tipo, NUEVOS, denoise=True) < _fuga_tipo(tipo, NUEVOS)


def test_hilo_en_sopa_con_fechas_conserva_todas_las_respuestas():
    # la serie autor+fecha ES el contenido (no hay cuerpo mayor antes): no se poda
    for c in (x for x in NUEVOS if x["tipo"] in ("sopa_hilo_contenido", "sopa_indice_contenido")):
        assert _b.puntuar(to_markdown(c["html"], denoise=True).markdown, c)["recall"] == 1.0


def test_fila_de_enlaces_solo_se_poda_en_tabla_con_filas_de_datos():
    datos = "".join(f"<tr><td>Codigo{i}-referencia-larga</td><td>{i}0.5 unidades</td></tr>" for i in range(8))
    con_datos = ("<html><body><main><h1>Lista</h1><table>" + datos +
                 "<tr><td colspan=2><a href='/m'>Ver mas resultados</a></td></tr></table></main></body></html>")
    assert "Ver mas resultados" in to_markdown(con_datos).markdown
    md = to_markdown(con_datos, denoise=True).markdown
    assert "Ver mas resultados" not in md and "Codigo7" in md
    # una tabla de solo enlaces (índice) no se toca
    indice = ("<html><body><main><h1>Indice</h1><table>" +
              "".join(f"<tr><td><a href='/{i}'>Entrada numero {i} del indice general</a></td></tr>" for i in range(8)) +
              "</table></main></body></html>")
    assert to_markdown(indice, denoise=True).markdown == to_markdown(indice).markdown


def test_cita_con_autoria_en_footer_no_se_poda():
    cuerpo = " ".join(f"Frase {i} del articulo con palabras suficientes para que cuente como texto." for i in range(20))
    html = (f"<html><body><main><article><h1>T</h1><p>{cuerpo}</p><blockquote><p>La memoria es un musculo que se ejercita."
            "</p><footer>Autora Citada Del Libro</footer></blockquote></article></main></body></html>")
    from talos.readable import _denoise_html
    assert _denoise_html(html) is None          # el footer de una cita (autoría) no es boilerplate
