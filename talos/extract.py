"""Pipeline de extracción estructurada estilo *Instructor*.

La idea es la misma que popularizó la librería ``instructor``: en vez de pedirle
al LLM "texto libre", le pasas un **schema Pydantic** y obtienes una instancia
validada. Aquí lo aplicamos al DOM de un portal:

    1. ``page_to_markdown(page)``  ->  convierte la página viva en texto limpio.
    2. ``extract_to(page, Schema, model)``  ->  ese texto + schema -> ``BaseModel``.

El paso (2) delega en cualquier objeto que cumpla ``ExtractionModel`` (ver
``talos/models/base.py``), así que el modelo concreto (Ollama local, Qwen en la
nube, OpenAI, vLLM...) es intercambiable sin tocar este módulo.

Best-practices para evitar alucinaciones
----------------------------------------
- Declara los campos del schema como ``Optional[...] = None`` (o con default).
  Si un dato no aparece en la página, el modelo debe poder devolver ``null`` en
  lugar de inventarlo. Un campo obligatorio empuja al modelo a rellenar a la
  fuerza, que es justo lo que no queremos en un dato verificable.
- Usa ``Field(description=...)`` para describir *qué* es cada campo en lenguaje
  natural; el extractor incluye el JSON-Schema (con esas descripciones) en el
  prompt.
- Mantén el markdown lo más limpio y corto posible: menos ruido = menos errores.
- ``instruction`` es para contexto puntual ("las fechas vienen en DD/MM/AAAA"),
  no para meter datos que deberían salir del propio contenido.

Ejemplo
-------
    from typing import Optional
    from pydantic import BaseModel, Field
    from talos.extract import extract_to

    class Cedula(BaseModel):
        nombre: Optional[str] = Field(None, description="Nombre completo del titular")
        estado: Optional[str] = Field(None, description="Estado del documento")

    dato = extract_to(page, Cedula, model, instruction="Si no hay dato, deja null")
"""
from __future__ import annotations

from typing import Type, TypeVar

from playwright.sync_api import Page
from pydantic import BaseModel

from .models.base import ExtractionModel

T = TypeVar("T", bound=BaseModel)


# JavaScript que se ejecuta en el contexto de la página para sacar el texto
# principal. Prioriza el contenido semántico (``<main>`` / ``<article>``) y cae
# al ``<body>`` si el portal no usa esas etiquetas. Se apoya en ``innerText``
# (no ``textContent``) para respetar saltos de línea visibles y omitir nodos
# ocultos, y colapsa la sangría/espaciado sobrante línea a línea.
_TO_MARKDOWN_JS = r"""
() => {
  const SKIP = new Set(['SCRIPT','STYLE','NOSCRIPT','SVG','IFRAME','CANVAS','TEMPLATE','AUDIO','VIDEO','SELECT','OPTION']);
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const visible = el => { try { return !el.checkVisibility || el.checkVisibility(); } catch (e) { return true; } };

  function tableToMd(tbl) {
    const rows = [...tbl.querySelectorAll('tr')].filter(r => r.closest('table') === tbl);
    if (!rows.length) return '';
    const cellsOf = tr => [...tr.children]
      .filter(c => c.tagName === 'TD' || c.tagName === 'TH')
      .map(c => clean(c.innerText).replace(/\|/g, '\\|'));
    let headers = [...tbl.querySelectorAll('thead th')].filter(th => th.closest('table') === tbl).map(th => clean(th.innerText));
    let body = rows.filter(r => !r.closest('thead'));
    if (!headers.length) {
      const first = rows[0];
      const allTh = first && [...first.children].filter(c => c.tagName === 'TD' || c.tagName === 'TH').every(c => c.tagName === 'TH');
      if (allTh) { headers = cellsOf(first); body = rows.slice(1); }
      else { headers = cellsOf(first).map((_, i) => 'col' + (i + 1)); }
    }
    const out = ['| ' + headers.join(' | ') + ' |', '| ' + headers.map(() => '---').join(' | ') + ' |'];
    for (const r of body) { const c = cellsOf(r); if (c.length) out.push('| ' + c.join(' | ') + ' |'); }
    return out.join('\n');
  }

  const parts = [];
  function walk(node) {
    if (node.nodeType === Node.TEXT_NODE) {
      const t = node.textContent.replace(/\s+/g, ' ');
      if (t.trim()) parts.push(t);
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    const tag = node.tagName;
    if (SKIP.has(tag)) return;
    if (node.getAttribute && node.getAttribute('aria-hidden') === 'true') return;
    if (!visible(node)) return;
    if (/^H[1-6]$/.test(tag)) { parts.push('\n\n' + '#'.repeat(+tag[1]) + ' ' + clean(node.innerText) + '\n'); return; }
    if (tag === 'BR') { parts.push('\n'); return; }
    if (tag === 'P') { parts.push('\n\n'); node.childNodes.forEach(walk); parts.push('\n'); return; }
    if (tag === 'LI') { parts.push('\n- '); node.childNodes.forEach(walk); return; }
    if (tag === 'A') {
      const href = node.getAttribute('href'); const txt = clean(node.innerText);
      if (txt) parts.push(href ? '[' + txt + '](' + href + ')' : txt);
      return;
    }
    if (tag === 'TABLE') { parts.push('\n\n' + tableToMd(node) + '\n'); return; }
    node.childNodes.forEach(walk);
    if (['DIV','SECTION','UL','OL','TR','ARTICLE','HEADER','FOOTER'].includes(tag)) parts.push('\n');
  }

  const main = document.querySelector('main') || document.querySelector('article')
            || document.querySelector('[role=main]') || document.body;
  if (main) walk(main);
  for (const fr of document.querySelectorAll('iframe')) {          // resultados en iframes same-origin
    try { const d = fr.contentDocument; if (d && d.body) { parts.push('\n\n'); walk(d.body); } } catch (e) {}
  }
  return parts.join('')
    .replace(/[ \t]+/g, ' ')
    .replace(/ *\n */g, '\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}
"""


def page_to_markdown(page: Page, max_chars: int = 0) -> str:
    """Extrae el contenido principal de la página como Markdown limpio (para LLMs).

    Recorre el contenedor semántico (``<main>``/``<article>``/``[role=main]``/``<body>``) y los iframes
    same-origin, PRESERVANDO estructura: encabezados (``#``), listas (``- ``), enlaces ``[t](href)`` y
    TABLAS en formato Markdown. Salta scripts/estilos y **elementos NO renderizados** (``display:none``,
    ``aria-hidden``, ``<option>``) para no colar texto invisible como si fuera un dato.

    ``max_chars`` (>0) recorta la salida — evita reventar el contexto del LLM en páginas enormes. Cae a
    ``innerText`` del body si el walker no produce nada.
    """
    try:
        md = page.evaluate(_TO_MARKDOWN_JS) or ""
    except Exception:  # noqa: BLE001 — un JS que falle no debe tumbar la extracción
        md = ""
    if not md.strip():
        try:
            md = page.evaluate("() => (document.body ? document.body.innerText : '')") or ""
        except Exception:  # noqa: BLE001
            md = ""
    if max_chars and len(md) > max_chars:
        md = md[:max_chars].rstrip() + "\n…(truncado)"
    return md


def extract_to(
    page: Page,
    schema: Type[T],
    model: ExtractionModel,
    instruction: str | None = None,
) -> T:
    """Extrae datos estructurados de la página actual a una instancia de ``schema``.

    Convierte la página en texto con :func:`page_to_markdown` y se lo entrega al
    ``model`` (cualquier ``ExtractionModel``) junto al schema Pydantic, que se
    encarga de pedirle al LLM JSON válido y validarlo contra el modelo.

    Recordatorio: para no alucinar, declara los campos del schema como
    ``Optional`` con default ``None`` y descríbelos con ``Field(description=...)``.

    Args:
        page: Página de Playwright (API síncrona) tras una consulta exitosa.
        schema: Subclase de ``pydantic.BaseModel`` que describe la salida.
        model: Implementación de ``ExtractionModel`` (Ollama, Qwen, OpenAI...).
        instruction: Indicación adicional opcional para el extractor (formato de
            fechas, idioma, "deja null si no hay dato", etc.).

    Returns:
        Una instancia validada de ``schema`` con los datos hallados.
    """
    markdown = page_to_markdown(page)
    return model.extract(markdown, schema, instruction)
