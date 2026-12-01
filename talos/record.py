"""Modo GRABAR (Fase 3): la autoría MANUAL de una receta.

Abre el navegador VISIBLE; haces la consulta a mano (navegas, llenas, envías) y Talos captura tus acciones
—con un selector estable y una etiqueta humana— para EMITIR una :class:`talos.recipe.Recipe`. **Alt+clic**
sobre un elemento lo marca como CAMPO de extracción. Al terminar (ENTER), se arma la receta.

Diferencia con Playwright codegen: el artefacto no es código Playwright frágil, sino una receta
auto-reparable (el runner re-resuelve un selector muerto). Los ``value`` grabados quedan LITERALES: edita el
JSON para templatizar la parte variable con ``{query}`` (o ``{params}``) — es un BORRADOR que facilita, no
un scraper final.

Captura robusta a navegaciones: un binding ``__talosPush`` (persistente en el contexto) recibe cada acción,
así los pasos de la página 1 no se pierden al ir a la página 2.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Optional

from .browser import TalosBrowser
from .config import Config, Headless
from .recipe import Recipe

# JS inyectado en cada página: registra clicks/fills/selects y los envía a Python vía window.__talosPush.
# OJO: es un IIFE — add_init_script inyecta el texto TAL CUAL y lo ejecuta; una arrow suelta `()=>{}`
# se definiría pero jamás correría (a diferencia de page.evaluate, que sí la invoca).
RECORDER_JS = r"""
(() => {
  if (window.__talosRecInit) return; window.__talosRecInit = true;
  const esc = s => (window.CSS && CSS.escape) ? CSS.escape(s) : s;
  const selDoc = el => {
    if (el.id) return '#' + esc(el.id);
    const n = el.getAttribute('name'); if (n) return el.tagName.toLowerCase() + '[name="' + n + '"]';
    const t = el.getAttribute('data-testid'); if (t) return '[data-testid="' + t + '"]';
    const parts = []; let node = el, depth = 0;
    while (node && node.nodeType === 1 && depth < 4) {
      if (node.id) { parts.unshift('#' + esc(node.id)); break; }
      let p = node.tagName.toLowerCase();
      const par = node.parentElement;
      if (par) {
        const same = [...par.children].filter(c => c.tagName === node.tagName);
        if (same.length > 1) p += ':nth-of-type(' + (same.indexOf(node) + 1) + ')';
      }
      parts.unshift(p); node = par; depth++;
    }
    return parts.join(' > ');
  };
  // Un elemento dentro de un Shadow DOM abierto: el selector del anfitrión + el camino dentro (Playwright perfora
  // los shadow roots abiertos con el combinador descendiente).
  const sel = el => {
    if (!el || el.nodeType !== 1) return null;
    const root = el.getRootNode && el.getRootNode();
    if (root && root.host && root.nodeType === 11) { const h = sel(root.host); return h ? h + ' ' + selDoc(el) : selDoc(el); }
    return selDoc(el);
  };
  // El <iframe> que contiene esta página (solo se ve desde un marco del mismo origen); null en la página principal.
  const frameSel = () => { try { return window.frameElement ? sel(window.frameElement) : null; } catch (e) { return null; } };
  const label = el => {
    if (!el) return '';
    if (el.labels && el.labels[0]) return el.labels[0].innerText.trim().slice(0, 60);
    return (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name')
            || (el.innerText || '').trim().slice(0, 60) || el.tagName.toLowerCase());
  };
  // Etiqueta de un DATO marcado con Alt+clic: NUNCA su valor (cambia en cada consulta). aria-label, el encabezado de
  // su columna, el <dt> de su <dd>, o el texto que lo precede en su contenedor ("Saldo: <b>…</b>"). '' si no hay.
  const fieldLabel = el => {
    const a = el.getAttribute('aria-label'); if (a) return a.trim().slice(0, 60);
    const cell = el.closest('td,th');
    if (cell && cell.parentElement) {
      const i = [...cell.parentElement.children].indexOf(cell) + 1, tb = cell.closest('table');
      const th = tb && (tb.querySelector('thead th:nth-child(' + i + ')') || tb.querySelector('tr > th:nth-child(' + i + ')'));
      if (th && th !== cell) return th.innerText.trim().slice(0, 60);
      const rh = cell.parentElement.querySelector('th'); if (rh && rh !== cell) return rh.innerText.trim().slice(0, 60);
    }
    const dd = el.closest('dd'), dt = dd && dd.previousElementSibling;
    if (dt && dt.tagName === 'DT') return dt.innerText.trim().slice(0, 60);
    const p = el.parentElement;
    if (p) {
      let txt = '';
      for (const n of p.childNodes) { if (n === el || n.contains(el)) break; txt = (n.textContent || '').trim() || txt; }
      txt = txt.replace(/[:：\s]+$/, '').trim();
      if (txt && txt.length <= 60) return txt;
    }
    return '';
  };
  const push = a => { try { a.frame = frameSel(); window.__talosPush(a); } catch (e) {} };
  const real = e => ((e.composedPath && e.composedPath()[0]) || e.target);
  document.addEventListener('click', e => {
    const t = real(e);
    if (!t || t.nodeType !== 1) return;
    const el = t.closest('button,a,input[type=submit],input[type=button],[role=button]') || t;
    if (e.altKey) {                                     // Alt+clic → marcar como CAMPO de extracción
      push({kind: 'field', selector: sel(t), label: fieldLabel(t),
            value: (t.innerText || t.value || '').trim().slice(0, 80)});
      e.preventDefault(); e.stopPropagation(); return;
    }
    // Un clic para ENFOCAR un campo de texto no es un paso: el fill/select que sigue ya lo lleva.
    if (el === t && /^(INPUT|TEXTAREA|SELECT|LABEL)$/.test(t.tagName) && !/^(submit|button|image|reset|checkbox|radio)$/i.test(t.type || '')) return;
    push({kind: 'click', selector: sel(el), label: label(el)});
  }, true);
  document.addEventListener('change', e => {
    const el = real(e);
    if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT')) {
      // Una contraseña NUNCA sale del navegador: se graba sin su valor y marcada, y la receta la pide como parámetro.
      const secreto = el.tagName === 'INPUT' && String(el.type || '').toLowerCase() === 'password';
      push({kind: el.tagName === 'SELECT' ? 'select' : 'fill', selector: sel(el),
            label: label(el), value: secreto ? '' : el.value, secret: secreto});
    }
  }, true);
})();
"""


def _slug(text: str) -> str:
    s = re.sub(r"\W+", "_", (text or "").strip().lower()).strip("_")
    return s[:40]


def assemble_recipe(name: str, start_url: str, actions: list[dict], *, wait_fields: bool = False) -> Recipe:
    """Arma una :class:`Recipe` desde las acciones grabadas (función PURA, testeable sin navegador).

    Una acción grabada dentro de un ``<iframe>`` del mismo origen trae ``frame`` (el selector del iframe) y su paso
    opera dentro de él. ``wait_fields=True`` (opt-in) añade, tras los pasos, un WAIT por el selector de cada dato
    marcado: en una página que lo pinta con retraso (XHR) la receta espera el dato en vez de leer vacío."""
    r = Recipe(name, start_url=start_url)
    r.goto().wait("networkidle")
    field_n = 0
    esperar: list[str] = []
    for a in actions or []:
        kind = a.get("kind")
        selector = a.get("selector")
        label = a.get("label") or ""
        value = a.get("value") or ""
        kw: dict = {"selector": selector}
        if a.get("frame"):
            kw["frame"] = a["frame"]
        if kind == "fill" and a.get("secret"):
            # contraseña: la receta no lleva el valor (iría en claro al JSON), lleva un {parámetro} que se pide al correr
            base = _slug(label) or "password"
            pname, n = base, 1
            while pname in r.params:
                n += 1
                pname = f"{base}_{n}"
            r.params.append(pname)
            r.fill(label, "{" + pname + "}", **kw)
        elif kind == "fill":
            r.fill(label, value, **kw)
        elif kind == "select":
            r.select(label, value, **kw)
        elif kind == "upload":                              # subida de archivo (el valor real es un {param})
            r.upload(label or "archivo", value or "{archivo}", **kw)
        elif kind == "click":
            r.click(label, **kw)
        elif kind == "field":
            field_n += 1
            fname = _slug(label) or f"campo_{field_n}"
            # evitar nombres duplicados
            existentes = {f.name for f in r.fields}
            if fname in existentes:
                fname = f"{fname}_{field_n}"
            r.add_field(fname, label or fname, selector=selector, frame=a.get("frame") or None)
            if selector and not a.get("frame") and selector not in esperar:
                esperar.append(selector)
    if wait_fields:
        for sel in esperar:
            r.wait(sel)
    return r


def record(url: str, name: str, *, config: Optional[Config] = None,
           on_ready: Optional[Callable[[Any], None]] = None, wait_fields: bool = False) -> Recipe:
    """Abre el navegador VISIBLE, graba tu consulta y devuelve la receta. Alt+clic marca un dato a extraer.

    ``on_ready(page)`` (opcional) se llama tras abrir la página (para pruebas automatizadas que simulan la
    interacción); si es None, espera un ENTER en la consola (uso interactivo real). ``wait_fields``: ver
    :func:`assemble_recipe`."""
    cfg = config or Config(headless=Headless.VISIBLE)
    actions: list[dict] = []
    with TalosBrowser(cfg) as browser:
        with browser.context("__record__") as ctx:
            ctx.expose_binding("__talosPush", lambda source, a: actions.append(a))
            ctx.add_init_script(RECORDER_JS)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def _on_filechooser(fc):                        # captura la SUBIDA de archivo (input[type=file])
                try:
                    sel = fc.element.evaluate(
                        "el => el.id ? '#' + el.id : (el.name ? 'input[name=\"' + el.name + '\"]' : null)")
                    actions.append({"kind": "upload", "selector": sel, "label": "archivo", "value": "{archivo}"})
                except Exception:  # noqa: BLE001
                    pass
            page.on("filechooser", _on_filechooser)
            page.goto(url)
            if on_ready is not None:
                on_ready(page)
            else:
                print("● Grabando. Haz tu consulta a mano; ALT+clic marca un dato a extraer.")
                print("  Cuando termines, vuelve aquí y presiona ENTER.")
                try:
                    input()
                except EOFError:
                    page.wait_for_timeout(120000)
    return assemble_recipe(name, url, actions, wait_fields=wait_fields)
