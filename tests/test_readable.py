"""Tests del pipeline PURO HTML→markdown (F1): contenido principal, determinismo, degradación por motor,
links, metadata, filtros de tags. Sin Playwright ni red."""
import pytest

import talos.readable as R
from talos.readable import MarkdownDoc, harvest_links, page_metadata, to_markdown

_ART = """<html><head><title>Contrato 123</title></head><body>
<nav><a href="/">MENU PRINCIPAL</a></nav>
<main>
  <h1>Estado del contrato</h1>
  <p>El contrato numero 123 se encuentra VIGENTE a la fecha de hoy segun el sistema de seguimiento contractual.</p>
  <h2>Detalle de las obligaciones del contratista</h2>
  <table><tr><th>Campo</th><th>Valor</th></tr><tr><td>Estado</td><td>vigente</td></tr>
  <tr><td>Plazo</td><td>12 meses</td></tr></table>
  <p>Notas sobre el tramite ante la entidad competente para todos los efectos legales pertinentes del caso.</p>
</main>
<footer>PIE DE PAGINA CONFIDENCIAL</footer>
</body></html>"""


def test_main_content_strips_boilerplate_and_keeps_structure():
    pytest.importorskip("trafilatura")                  # extra [read]; sin él el motor es el recorrido propio
    doc = to_markdown(_ART)
    assert isinstance(doc, MarkdownDoc)
    assert doc.engine == "trafilatura" and doc.engine_version
    assert "Estado del contrato" in doc.markdown
    assert "MENU PRINCIPAL" not in doc.markdown        # nav descartado (contenido principal)
    assert "PIE DE PAGINA" not in doc.markdown          # footer descartado
    assert "| Campo | Valor |" in doc.markdown or "vigente" in doc.markdown   # tabla preservada
    assert doc.markdown.startswith("#")                 # heading en markdown


def test_determinism_same_html_same_markdown():
    a = to_markdown(_ART).markdown
    b = to_markdown(_ART).markdown
    assert a == b and a                                 # función pura: mismo HTML → mismo markdown (BUG-I)


def test_full_page_includes_boilerplate():
    doc = to_markdown(_ART, main_content=False)
    assert doc.engine in ("markdownify", "walker")
    assert "MENU PRINCIPAL" in doc.markdown             # página completa: NO poda el nav


def test_degrades_to_markdownify_without_trafilatura(monkeypatch):
    monkeypatch.setattr(R, "_trafilatura", lambda: None)
    doc = to_markdown(_ART)
    assert doc.engine in ("markdownify", "walker") and doc.markdown   # degradó limpio (sin reventar)


def test_degrades_to_walker_without_any_md_lib(monkeypatch):
    monkeypatch.setattr(R, "_trafilatura", lambda: None)
    monkeypatch.setattr(R, "_markdownify", lambda: None)
    doc = to_markdown(_ART)
    assert doc.engine == "walker"
    assert "Estado del contrato" in doc.markdown        # el walker aún saca el TEXTO (sin estructura md)


def test_recall_guard_full_fallback_when_trafilatura_returns_tiny(monkeypatch):
    # trafilatura devuelve un fragmento minúsculo pero la página tiene texto sustancial → full_fallback
    traf = R._trafilatura()
    if traf is None:
        return
    monkeypatch.setattr(traf, "extract", lambda *a, **k: "x")   # < _RECALL_ABS_FLOOR
    big = "<html><body><main>" + "<p>Contenido sustancial del contrato numero " * 60 + "</p></main></body></html>"
    doc = to_markdown(big)
    assert doc.engine == "full_fallback"                # no devolvió el fragmento minúsculo en silencio


def test_max_chars_clips():
    doc = to_markdown(_ART, max_chars=20)
    assert len(doc.markdown) <= 20


# --- harvest_links ---------------------------------------------------------------------------------
def test_harvest_links_absolutizes_dedupes_sorts_and_filters():
    html = """<a href="/b">b</a><a href="/a">a</a><a href="/a">dup</a>
    <a href="mailto:x@y">m</a><a href="#top">t</a><a href="https://z.com/p">z</a>"""
    links = harvest_links(html, base_url="https://e.com/dir/")
    assert links == ["https://e.com/a", "https://e.com/b", "https://z.com/p"]   # ordenado, dedup, sin mailto/#


# --- page_metadata ---------------------------------------------------------------------------------
def test_page_metadata_title():
    assert page_metadata("<html><head><title>Mi Titulo</title></head><body>x</body></html>").get("title") == "Mi Titulo"


# --- filtros de tags -------------------------------------------------------------------------------
def test_exclude_tags_drops_nodes():
    html = "<html><body><main><p>QUEDA</p><aside class='ads'>PUBLICIDAD</aside></main></body></html>"
    doc = to_markdown(html, main_content=False, exclude_tags=[".ads"])
    assert "QUEDA" in doc.markdown and "PUBLICIDAD" not in doc.markdown


def test_include_tags_keeps_only_matching():
    html = "<html><body><div class='keep'><p>IMPORTANTE</p></div><div class='drop'><p>RUIDO</p></div></body></html>"
    doc = to_markdown(html, main_content=False, include_tags=[".keep"])
    assert "IMPORTANTE" in doc.markdown and "RUIDO" not in doc.markdown


# --- encabezados anidados: markdownify pegaba las palabras («## bc») -----------------------------------------
def test_encabezados_anidados_no_pegan_palabras():
    pytest.importorskip("markdownify")
    md = to_markdown("<html><body><h2><h3>uno</h3><h3>dos</h3></h2><p>x</p></body></html>", main_content=False).markdown
    assert "uno dos" in md and "unodos" not in md
    md = to_markdown("<h1>a<h2>b</h2>c</h1>", main_content=False).markdown
    assert md.split() == ["#", "a", "b", "c"]


def test_encabezados_con_bloques_y_sin_anidar_quedan_como_antes():
    pytest.importorskip("markdownify")
    assert to_markdown("<h2>x<div>y</div>z<p>w</p></h2>", main_content=False).markdown == "## x y z w"
    # sin encabezados anidados el HTML ni se toca
    assert R._aplanar_encabezados("<h1>a</h1><h2>b</h2><p>c</p>") == "<h1>a</h1><h2>b</h2><p>c</p>"


def test_filtro_de_encabezados_con_bloque_es_lineal_y_no_parsea_lo_normal():
    """Sin bloque dentro de un encabezado la página no se parsea otra vez (el mismo objeto); el filtro es una pasada
    por las etiquetas, también con miles de encabezados sin cerrar."""
    normal = "<html><head><title>t</title></head><body><h1>T</h1>" + "<p>celda</p>" * 20000 + "</body></html>"
    assert R._aplanar_encabezados(normal) is normal
    assert R._hay_bloque_en_encabezado("<H2 id=x>b<DIV>c</DIV></H2>")
    assert R._hay_bloque_en_encabezado("<h1>a<h2>b</h2>c</h1>")
    assert not R._hay_bloque_en_encabezado("<h2>b</h2><p>c</p><h3>d <b>e</b></h3><header>x</header>")
    hostil = "<h2>abierto " + "x" * 200_000 + "<h3>" * 5000
    assert R._hay_bloque_en_encabezado(hostil)
    assert not R._hay_bloque_en_encabezado("<h2>" + "x" * 200_000 + "</h2>" + "<p>y</p>" * 5000)
