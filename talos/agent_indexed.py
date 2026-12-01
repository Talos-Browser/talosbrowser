"""Observación INDEXADA del agente (``explore(observation="indexed")``, el defecto desde 2026-10-23 por
``Config.explore_observation``).

El modelo ve cada control como ``[n] rol "etiqueta"`` y responde con el NÚMERO; Talos lo traduce a un selector robusto
(id estable > ``name`` > atributo accesible > ruta) y, si el control vive en un iframe, anota el ``frame`` del paso.
Cubre lo que la observación clásica no ve: controles fuera de ``<form>``, dentro de iframes y dentro de Shadow DOM
abierto (el CSS de Playwright atraviesa los shadow roots abiertos, así que ``host p > b`` sirve como selector).

También da el texto visible DESDE la posición de desplazamiento hacia abajo (incluido el de iframes y shadow roots), para
que «desplazar» tenga sentido, y verifica la respuesta final del agente contra el texto de la página (RN-02).

Todo aquí es puro sobre un ``page`` de Playwright: sin estado global, nunca lanza al observar (devuelve vacío).
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any, List, Optional

log = logging.getLogger("talos.agent")

MAX_CONTROLES = 60          # controles listados por observación (todos los marcos juntos)
MAX_TEXTO = 3500            # caracteres de texto visible por observación
MAX_MARCOS = 8              # iframes que se recorren
MAX_SCROLLS = 6             # desplazamientos por exploración (sin pasos infinitos)

# Ayudas JS compartidas: selector robusto de un elemento (relativo a su raíz: documento o shadow root; si está en
# un shadow root se antepone el selector del anfitrión, unido por espacio: el CSS de Playwright atraviesa el shadow).
_HELPERS_JS = r"""
  const esId = id => !!id && !/^(:r|ember|react-|rc_|ext-|\d)/i.test(id) && !/\d{5,}/.test(id);
  const q = (root, sel) => { try { return root.querySelectorAll(sel).length; } catch (e) { return 0; } };
  const cssPath = el => {
    const root = el.getRootNode(); const parts = []; let cur = el;
    while (cur && cur.nodeType === 1) {
      if (cur !== el && esId(cur.id) && q(root, '#' + CSS.escape(cur.id)) === 1) { parts.unshift('#' + CSS.escape(cur.id)); break; }
      let p = cur.tagName.toLowerCase();
      const par = cur.parentNode;
      if (par && par.children) {
        const hermanos = [...par.children].filter(x => x.tagName === cur.tagName);
        if (hermanos.length > 1) p += ':nth-of-type(' + (hermanos.indexOf(cur) + 1) + ')';
      }
      parts.unshift(p);
      if (!par || par === root || par.nodeType !== 1) break;
      cur = par;
    }
    return parts.join(' > ');
  };
  const selectorOf = el => {
    const root = el.getRootNode(); const tag = el.tagName.toLowerCase(); let own = null;
    const cand = [];
    if (esId(el.id)) cand.push('#' + CSS.escape(el.id));
    for (const a of ['name', 'data-testid', 'aria-label', 'placeholder', 'title']) {
      const v = el.getAttribute(a); if (v && v.length < 60) cand.push(tag + '[' + a + '="' + v.replace(/"/g, '\\"') + '"]');
    }
    for (const c of cand) { if (q(root, c) === 1) { own = c; break; } }
    if (!own) own = cssPath(el);
    if (root.host) return selectorOf(root.host) + ' ' + own;
    return own;
  };
  // ---- Contexto de ubicación sacado del DOM real (landmark, encabezado, formulario, tabla, posición) ----
  const txt = (e, n) => ((e && (e.innerText || e.textContent)) || '').replace(/\s+/g, ' ').trim().slice(0, n || 50);
  const subir = n => n.parentElement || (n.getRootNode && n.getRootNode().host) || null;
  const LAND = {header: 'header', nav: 'nav', main: 'main', aside: 'aside', footer: 'footer', dialog: 'dialog',
                banner: 'header', navigation: 'nav', complementary: 'aside', contentinfo: 'footer', search: 'búsqueda'};
  const region = el => {
    for (let c = subir(el); c; c = subir(c)) {
      const t = c.tagName.toLowerCase(), r = c.getAttribute('role');
      const k = LAND[r] || (r ? null : LAND[t]);
      if (k) { const nm = c.getAttribute('aria-label') || ''; return k + (nm ? ' "' + nm.slice(0, 30) + '"' : ''); }
    }
    return '';
  };
  const encabezado = el => {
    for (let cur = el; cur; cur = subir(cur)) {
      for (let sib = cur.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (/^H[1-6]$/.test(sib.tagName)) return txt(sib, 60);
        const hs = sib.querySelectorAll ? sib.querySelectorAll('h1,h2,h3,h4,h5,h6') : [];
        if (hs.length) return txt(hs[hs.length - 1], 60);
      }
      if (/^H[1-6]$/.test(cur.tagName) && cur !== el) return txt(cur, 60);
    }
    return '';
  };
  const formulario = el => {
    const f = el.closest ? el.closest('form') : null, fs = el.closest ? el.closest('fieldset') : null;
    const lg = fs ? fs.querySelector('legend') : null;
    const nm = f ? (f.getAttribute('aria-label') || f.getAttribute('name') || f.id || '') : '';
    return (f ? 'form' + (nm ? ' "' + nm.slice(0, 30) + '"' : '') : '') + (lg ? (f ? ' / ' : '') + 'grupo "' + txt(lg, 40) + '"' : '');
  };
  const tabla = el => {
    const c = el.closest ? el.closest('td,th') : null; const tb = c ? c.closest('table') : null;
    if (!tb) return null;
    const k = c.cellIndex, cab = tb.querySelectorAll('thead th, tr:first-child th');
    const fila = c.parentElement ? c.parentElement.cells : [];
    return {tabla: txt(tb.querySelector('caption'), 40) || encabezado(tb), columna: txt(cab[k], 40),
            fila: c.tagName === 'TD' && k > 0 ? txt(fila[0], 40) : ''};
  };
  const posicion = el => {
    const r = el.getBoundingClientRect(), vh = window.innerHeight, cy = r.top + r.height / 2;
    const ahi = r.bottom > 0 && r.top < vh;
    return (cy < 0 ? 'sobre la vista' : cy > vh ? 'bajo la vista' : cy < vh / 3 ? 'arriba' : cy < 2 * vh / 3 ? 'centro' : 'abajo')
      + (ahi ? ' (en vista)' : '');
  };
  const contexto = el => { const o = {}; const a = region(el), b = encabezado(el), c = formulario(el), d = tabla(el);
    if (a) o.region = a; if (b) o.encabezado = b; if (c) o.formulario = c; if (d) o.tabla = d; o.pos = posicion(el); return o; };
  // Selector ANCLADO por lo que el DOM dice (id estable > celda de tabla por columna y fila > dt > clase única > ruta).
  const comilla = s => s.replace(/"/g, '\\"');
  // Texto EXACTO de la etiqueta (``:text-is``): ``:has-text`` casa por subcadena, y «Valor comercial» tomaba también
  // «Valor comercial anterior» (con las filas en otro orden, el dato de otro campo). Un texto largo va por subcadena.
  const exacto = n => { const t = ((n && n.textContent) || '').replace(/\s+/g, ' ').trim();
    return t.length <= 80 ? ':text-is("' + comilla(t) + '")' : ':has-text("' + comilla(t.slice(0, 40)) + '")'; };
  const anclado = el => {
    const root = el.getRootNode(), tag = el.tagName.toLowerCase();
    if (esId(el.id) && q(root, '#' + CSS.escape(el.id)) === 1) return {sel: '#' + CSS.escape(el.id), col: '#' + CSS.escape(el.id), ancla: ''};
    const c = el.closest('td,th'), tb = c ? c.closest('table') : null;
    if (tb) {
      const ts = (esId(tb.id) && q(root, '#' + CSS.escape(tb.id)) === 1) ? '#' + CSS.escape(tb.id) : selectorOf(tb);
      const k = c.cellIndex + 1, dentro = (el !== c && q(c, tag) === 1) ? ' ' + tag : '';
      const col = ts + ' td:nth-child(' + k + ')' + dentro;
      const filas = tb.querySelectorAll('tbody tr'), clave = txt(c.parentElement.cells[0], 40);
      const cab = tb.querySelectorAll('thead th, tr:first-child th');
      const sel = (filas.length > 1 && clave && k > 1)
        ? ts + ' tr:has(> :first-child' + exacto(c.parentElement.cells[0]) + ') td:nth-child(' + k + ')' + dentro : col;
      return {sel, col, ancla: txt(cab[k - 1], 40)};
    }
    const dd = el.closest('dd'), dt = dd && dd.previousElementSibling && dd.previousElementSibling.tagName === 'DT' ? dd.previousElementSibling : null;
    if (dt && txt(dt, 40)) { const s = 'dt' + exacto(dt) + ' + dd' + ((el !== dd && q(dd, tag) === 1) ? ' ' + tag : '');
      return {sel: s, col: s, ancla: txt(dt, 40)}; }
    // etiqueta en línea: el texto propio del padre («Estado: <b>VIGENTE</b>») ancla el valor
    let ancla = ''; const pa = el.parentElement;
    if (pa && pa.tagName !== 'BODY') { for (const n of pa.childNodes) if (n.nodeType === 3) ancla += n.textContent;
      ancla = ancla.replace(/\s+/g, ' ').trim().slice(0, 40); }
    for (const cl of el.classList) { const s = tag + '.' + CSS.escape(cl); if (q(root, s) === 1) return {sel: s, col: s, ancla}; }
    const s = selectorOf(el); return {sel: s, col: s, ancla};
  };
"""

# Un solo evaluate por marco: controles + texto + posición de desplazamiento. ``opts``:
#   controles (bool), desde_vista (bool: solo lo que no quedó por encima del viewport), max_texto, max_controles,
#   solo_interno (bool: del texto, solo el de shadow roots).
_OBSERVAR_JS = "(opts) => {" + _HELPERS_JS + r"""
  const vis = el => { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el); return s.visibility !== 'hidden' && s.display !== 'none'; };
  const BLOQUE = new Set(['P','DIV','LI','UL','OL','TR','TABLE','H1','H2','H3','H4','H5','H6','SECTION','ARTICLE',
                          'HEADER','FOOTER','NAV','ASIDE','DL','DT','DD','BR','FORM','MAIN','FIELDSET','PRE']);
  const SALTAR = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','SVG','SELECT','OPTION','IFRAME','HEAD']);
  const rolDe = el => {
    const t = el.tagName.toLowerCase(), ty = (el.getAttribute('type') || 'text').toLowerCase(), r = el.getAttribute('role');
    if (r === 'tab') return 'pestaña'; if (r === 'link') return 'enlace'; if (r === 'checkbox') return 'casilla';
    if (r === 'combobox') return 'lista'; if (r === 'button') return 'botón';
    if (t === 'a') return 'enlace'; if (t === 'select') return 'lista'; if (t === 'textarea') return 'área de texto';
    if (t === 'summary') return 'desplegable'; if (t === 'button') return 'botón';
    if (t === 'input') {
      if (['submit','button','image','reset'].includes(ty)) return 'botón';
      if (ty === 'checkbox') return 'casilla'; if (ty === 'radio') return 'opción'; if (ty === 'file') return 'archivo';
      if (['date','datetime-local','month','week','time'].includes(ty)) return 'campo fecha';
      return 'campo';
    }
    return 'editable';
  };
  const etiqueta = el => {
    const l = (el.labels && el.labels[0]) ? el.labels[0].textContent : '';
    const t = (['BUTTON','A','SUMMARY'].includes(el.tagName) || el.getAttribute('role')) ? (el.innerText || '') : '';
    const v = (el.tagName === 'INPUT' && ['submit','button','reset'].includes((el.type || '').toLowerCase())) ? el.value : '';
    const img = el.querySelector && el.querySelector('img[alt]') ? el.querySelector('img[alt]').alt : '';
    return (l || el.getAttribute('aria-label') || t || v || el.placeholder || el.title || img || el.name || el.id || '')
      .replace(/\s+/g, ' ').trim().slice(0, 70);
  };
  const SEL = 'input,select,textarea,button,summary,[role=button],[role=link],[role=tab],[role=checkbox],[role=combobox],a[href],[contenteditable=""],[contenteditable=true]';
  const out = {controles: [], texto: '', y: Math.round(window.scrollY), h: document.documentElement.scrollHeight,
               vh: window.innerHeight, truncado: false};
  const maxT = opts.max_texto || 3500, maxC = opts.max_controles || 60;
  const piezas = []; let largo = 0;
  const poner = (s) => { if (largo >= maxT) { out.truncado = true; return; } piezas.push(s); largo += s.length; };
  const visitar = (nodo, dentro) => {
    for (const hijo of nodo.childNodes) {
      if (largo >= maxT && out.controles.length >= maxC) return;
      if (hijo.nodeType === 3) {
        const s = hijo.textContent.replace(/\s+/g, ' ').trim();
        if (!s || (opts.solo_interno && !dentro)) continue;
        const pe = hijo.parentElement; if (pe && SALTAR.has(pe.tagName.toUpperCase())) continue;
        const rg = document.createRange(); rg.selectNodeContents(hijo); const r = rg.getBoundingClientRect();
        if (r.height <= 0 || r.width <= 0) continue;
        if (opts.desde_vista && r.bottom < 0) continue;
        poner(s);
        continue;
      }
      if (hijo.nodeType !== 1) continue;
      const tag = hijo.tagName.toUpperCase();
      if (SALTAR.has(tag) && tag !== 'SELECT') continue;
      if (getComputedStyle(hijo).display === 'none') continue;
      if (opts.controles && hijo.matches && hijo.matches(SEL) && out.controles.length < maxC) {
        const ty = (hijo.getAttribute('type') || '').toLowerCase();
        if (ty !== 'hidden' && vis(hijo)) {
          const r = hijo.getBoundingClientRect();
          if (!(opts.desde_vista && r.bottom < 0)) {
            const o = {rol: rolDe(hijo), etiqueta: etiqueta(hijo), selector: selectorOf(hijo), tag: hijo.tagName.toLowerCase()};
            if (hijo.disabled) o.desactivado = true;
            if (dentro) o.shadow = true;
            if (hijo.tagName === 'SELECT') {
              o.opciones = [...hijo.options].map(x => x.text.replace(/\s+/g, ' ').trim()).slice(0, 15);
              if (hijo.selectedIndex >= 0 && hijo.value) o.valor = hijo.options[hijo.selectedIndex].text.trim().slice(0, 40);
            } else if (['INPUT','TEXTAREA'].includes(hijo.tagName) && ty !== 'password' && hijo.value && o.rol !== 'botón') {
              o.valor = String(hijo.value).slice(0, 40);
            }
            if (hijo.checked) o.marcado = true;
            if (opts.contexto) o.ctx = contexto(hijo);
            out.controles.push(o);
          }
        }
      }
      if (BLOQUE.has(tag)) poner('\n');
      if (tag === 'TD' || tag === 'TH') poner(' | ');
      if (hijo.shadowRoot) visitar(hijo.shadowRoot, true);
      visitar(hijo, dentro);
      if (BLOQUE.has(tag)) poner('\n');
    }
  };
  visitar(document.body || document.documentElement, false);
  out.texto = piezas.join(' ').replace(/ ?\n ?/g, '\n').replace(/\n{2,}/g, '\n').replace(/[ \t]{2,}/g, ' ').trim();
  return out;
}"""

# Elementos con TEXTO propio (candidatos a «dato») con su contexto y un selector ANCLADO derivado del DOM real.
_TEXTOS_JS = "(opts) => {" + _HELPERS_JS + r"""
  const SALTAR = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','SVG','SELECT','OPTION','IFRAME','HEAD','INPUT','TEXTAREA','BUTTON']);
  const out = [], max = opts.max || 300;
  const visitar = nodo => {
    for (const el of nodo.children) {
      if (out.length >= max) return;
      if (SALTAR.has(el.tagName.toUpperCase()) || getComputedStyle(el).display === 'none') continue;
      if (el.shadowRoot) visitar(el.shadowRoot);
      let propio = ''; for (const n of el.childNodes) if (n.nodeType === 3) propio += n.textContent;
      propio = propio.replace(/\s+/g, ' ').trim();
      if (propio && propio.length <= 140) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          const a = anclado(el);
          out.push({texto: propio.slice(0, 100), selector: a.sel, columna: a.col, ancla: a.ancla, ruta: selectorOf(el),
                    tag: el.tagName.toLowerCase(), ctx: contexto(el)});
        }
      }
      visitar(el);
    }
  };
  visitar(document.body || document.documentElement);
  return out;
}"""

_SELECTOR_ELEMENTO_JS = "(el) => {" + _HELPERS_JS + "return selectorOf(el);}"

# Variante de _HTML_JS que NO descarta los shadow roots (los serializa como <shadow-root>…</shadow-root>).
HTML_SHADOW_JS = r"""(max) => {
  const keep = new Set(['id', 'class', 'name', 'type', 'for', 'role', 'aria-label', 'data-testid']);
  const SALTAR = new Set(['SCRIPT','STYLE','SVG','NOSCRIPT','TEMPLATE','IFRAME']);
  const ser = n => {
    if (n.nodeType === 3) return n.textContent.replace(/\s+/g, ' ');
    if (n.nodeType !== 1 || SALTAR.has(n.tagName.toUpperCase()) || n.hidden) return '';
    const at = [...n.attributes].filter(a => keep.has(a.name)).map(a => ' ' + a.name + '="' + a.value + '"').join('');
    const t = n.tagName.toLowerCase();
    const sh = n.shadowRoot ? '<shadow-root>' + [...n.shadowRoot.childNodes].map(ser).join('') + '</shadow-root>' : '';
    return '<' + t + at + '>' + sh + [...n.childNodes].map(ser).join('') + '</' + t + '>';
  };
  return ser(document.body).replace(/\s+/g, ' ').slice(0, max);
}"""


# --------------------------------------------------------------------------------------------------
# Marcos (iframes)
# --------------------------------------------------------------------------------------------------
def _marcos(page) -> List[tuple]:
    """``[(frame, [selector_del_iframe_1, …])]`` del principal (cadena vacía) y de cada iframe visible, hasta
    :data:`MAX_MARCOS`. El selector de cada iframe se calcula en el marco que lo contiene. Nunca lanza."""
    out: List[tuple] = []
    try:
        main = page.main_frame
    except Exception:  # noqa: BLE001 — un doble sin marcos: solo la página
        return [(page, [])]
    cadenas: dict = {id(main): []}
    out.append((main, []))
    try:
        todos = list(page.frames)
    except Exception:  # noqa: BLE001
        return out
    for fr in todos:
        if fr is main or len(out) > MAX_MARCOS:
            continue
        try:
            padre = fr.parent_frame
            if padre is None or id(padre) not in cadenas:
                continue
            el = fr.frame_element()
            if not el.is_visible():
                continue
            sel = el.evaluate(_SELECTOR_ELEMENTO_JS)
            cadenas[id(fr)] = cadenas[id(padre)] + [sel]
            out.append((fr, cadenas[id(fr)]))
        except Exception:  # noqa: BLE001 — iframe que se fue o no se puede medir: se ignora
            continue
    return out


def raiz_del_marco(page, frames: Optional[List[str]]):
    """Raíz para localizar: la ``page`` o la cadena de ``frame_locator`` (afuera→adentro)."""
    root = page
    for fsel in frames or []:
        root = root.frame_locator(fsel)
    return root


def frame_para_paso(frames: Optional[List[str]]) -> Any:
    """Valor de ``Step.frame``: ``None`` sin iframe, el selector si hay uno, la lista si están anidados."""
    if not frames:
        return None
    return frames[0] if len(frames) == 1 else list(frames)


# --------------------------------------------------------------------------------------------------
# Observación
# --------------------------------------------------------------------------------------------------
def observar(page, *, max_texto: int = MAX_TEXTO, max_controles: int = MAX_CONTROLES,
             contexto: bool = False) -> tuple[str, list]:
    """Devuelve ``(texto_para_el_modelo, controles)``. ``controles[i-1]`` es el control ``[i]``:
    ``{"n", "rol", "etiqueta", "selector", "frames", …}``. Vacío si la página falla (nunca lanza)."""
    controles: list = []
    textos: List[str] = []
    pos = None
    try:
        marcos = _marcos(page)
    except Exception:  # noqa: BLE001
        marcos = []
    for fr, cadena in marcos:
        if len(controles) >= max_controles and sum(map(len, textos)) >= max_texto:
            break
        try:
            r = fr.evaluate(_OBSERVAR_JS, {"controles": True, "desde_vista": True, "max_texto": max_texto,
                                           "max_controles": max_controles - len(controles), "contexto": contexto})
        except Exception:  # noqa: BLE001
            continue
        if not cadena:
            pos = (r.get("y", 0), r.get("h", 0), r.get("vh", 0))
        for c in r.get("controles", []):
            c["frames"] = list(cadena)
            controles.append(c)
        if r.get("texto"):
            textos.append(r["texto"] if not cadena else f"[dentro del iframe {cadena[-1]}]\n{r['texto']}")
    for i, c in enumerate(controles, start=1):
        c["n"] = i
    partes: List[str] = []
    if pos is not None:
        y, h, vh = pos
        resto = max(0, h - (y + vh))
        partes.append(f"DESPLAZAMIENTO: {y} px de {h}; " + (f"quedan ~{resto} px más abajo" if resto > 24
                                                            else "estás al final de la página"))
    partes.append("CONTROLES (responde con el número):\n" + ("\n".join(_linea(c) for c in controles) or "(ninguno)"))
    texto = "\n".join(textos)
    if len(texto) > max_texto:
        texto = texto[:max_texto] + "…"
    partes.append("TEXTO VISIBLE desde tu posición:\n" + (texto or "(vacío)"))
    return "\n\n".join(partes), controles


def _linea(c: dict) -> str:
    s = f'[{c["n"]}] {c["rol"]} "{c.get("etiqueta", "")}"'
    if c.get("valor"):
        s += f' valor="{c["valor"]}"'
    if c.get("marcado"):
        s += " (marcado)"
    if c.get("desactivado"):
        s += " (desactivado)"
    if c.get("opciones"):
        s += " opciones: " + json.dumps(c["opciones"], ensure_ascii=False)
    if c.get("frames"):
        s += " (en un iframe)"
    elif c.get("shadow"):
        s += " (en shadow DOM)"
    return s + _ctx_txt(c.get("ctx"))


def _ctx_txt(ctx: Optional[dict]) -> str:
    """Contexto de ubicación en una línea: ``| región | bajo «encabezado» | form | tabla … | posición``."""
    if not ctx:
        return ""
    p: List[str] = []
    if ctx.get("region"):
        p.append(ctx["region"])
    if ctx.get("encabezado"):
        p.append(f"bajo «{ctx['encabezado']}»")
    if ctx.get("formulario"):
        p.append(ctx["formulario"])
    t = ctx.get("tabla")
    if t:
        p.append("tabla" + (f" «{t['tabla']}»" if t.get("tabla") else "") + (f", fila «{t['fila']}»" if t.get("fila") else "")
                 + (f", columna «{t['columna']}»" if t.get("columna") else ""))
    if ctx.get("pos"):
        p.append(ctx["pos"])
    return "  | " + " | ".join(p) if p else ""


def observar_textos(page, *, max_n: int = 100) -> list:
    """Elementos con texto propio, numerados ``n`` (1…), con contexto y selector anclado, para que el modelo señale el
    valor por NÚMERO y Talos derive el selector (el modelo no escribe CSS). Si sobran, primero se descartan los de
    nav/header/footer. Cada ``selector_final`` ya está verificado en vivo contra su texto (si no casa, cae a la ruta).
    Los de iframes llevan ``frames`` (la cadena de selectores de iframe, afuera->adentro) y su selector se verifica
    DENTRO de ese iframe (el campo de la receta lo lleva en ``Field.frame``). Nunca lanza."""
    todos: list = []
    try:
        marcos = _marcos(page)
    except Exception:  # noqa: BLE001
        return []
    for fr, cadena in marcos:
        try:
            lista = fr.evaluate(_TEXTOS_JS, {"max": 300})
        except Exception:  # noqa: BLE001
            continue
        for e in lista:
            e["frames"] = list(cadena)
            todos.append(e)
    if len(todos) > max_n:
        ruido = ("nav", "header", "footer")
        todos = [e for e in todos if not (e["ctx"].get("region") or "").startswith(ruido)] or todos
        todos = todos[:max_n]
    for i, e in enumerate(todos, start=1):
        e["n"] = i
        e["selector_final"] = _verificar_selector(raiz_del_marco(page, e["frames"]), e)
    return todos


def _verificar_selector(root, e: dict) -> str:
    """El selector anclado solo vale si en vivo casa y su primer elemento trae el texto; si no, la ruta. ``root``: la
    página o el ``frame_locator`` del iframe del elemento."""
    try:
        loc = root.locator(e["selector"])
        if loc.count() >= 1 and _plano(e["texto"][:30]) in _plano(loc.first.inner_text(timeout=1500)):
            return e["selector"]
    except Exception:  # noqa: BLE001
        pass
    return e["ruta"]


def linea_texto(e: dict) -> str:
    s = f'[{e["n"]}] «{e["texto"]}»'
    if e.get("ancla"):
        s += f' (columna/etiqueta «{e["ancla"]}»)'
    if e.get("frames"):
        s += " (en un iframe)"
    return s + _ctx_txt(e.get("ctx"))


def texto_completo(page, *, max_chars: int = 200_000, solo_interno: bool = False) -> str:
    """Todo el texto renderizado (sin recortar por la posición): página, shadow roots abiertos e iframes. Con
    ``solo_interno`` solo el de shadow roots y el de los iframes. '' si falla."""
    partes: List[str] = []
    try:
        marcos = _marcos(page)
    except Exception:  # noqa: BLE001
        return ""
    for fr, cadena in marcos:
        try:
            r = fr.evaluate(_OBSERVAR_JS, {"controles": False, "desde_vista": False, "max_texto": max_chars,
                                           "solo_interno": bool(solo_interno and not cadena)})
        except Exception:  # noqa: BLE001
            continue
        if r.get("texto"):
            partes.append(r["texto"])
    return "\n".join(partes)


def html_con_shadow(page, max_chars: int = 6000) -> str:
    """HTML simplificado que conserva el contenido de los shadow roots abiertos. '' si falla."""
    try:
        return str(page.evaluate(HTML_SHADOW_JS, max_chars) or "")
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------------------------------
# Desplazamiento
# --------------------------------------------------------------------------------------------------
def desplazar(page, direccion: Optional[str] = None) -> str:
    """Desplaza la página: ``down`` (defecto), ``up``, ``top`` o ``bottom``. Devuelve una frase para el historial.
    Espera un instante a que lleguen contenidos diferidos. Nunca lanza."""
    d = (direccion or "down").strip().lower()
    d = {"abajo": "down", "arriba": "up", "inicio": "top", "final": "bottom", "fin": "bottom"}.get(d, d)
    if d not in ("down", "up", "top", "bottom"):
        d = "down"
    js = """(d) => { const a = window.scrollY, vh = window.innerHeight, h = document.documentElement.scrollHeight;
        const y = d === 'top' ? 0 : d === 'bottom' ? h : d === 'up' ? a - 0.8 * vh : a + 0.8 * vh;
        window.scrollTo(0, y); return [a, Math.round(window.scrollY)]; }"""
    try:
        antes, despues = page.evaluate(js, d)
        try:
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass
        if antes == despues:
            return f"scroll {d}: no se movió ({'ya estás al final' if d in ('down', 'bottom') else 'ya estás arriba'})"
        return f"scroll {d}: de {antes} a {despues} px → ok"
    except Exception as exc:  # noqa: BLE001
        return f"scroll {d}: FALLÓ {exc!s:.60}"


# --------------------------------------------------------------------------------------------------
# Respuesta final (RN-02: sin cita en la página no hay respuesta)
# --------------------------------------------------------------------------------------------------
def _plano(texto: str) -> str:
    """Solo letras y dígitos, en minúsculas y sin tildes: compara citas sin depender de espacios ni signos."""
    t = (texto or "").lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n"), ("ü", "u")):
        t = t.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "", t)


def _tokens(texto: str) -> List[str]:
    t = unicodedata.normalize("NFKD", (texto or "").casefold())
    return re.findall(r"[^\W_]+", "".join(ch for ch in t if not unicodedata.combining(ch)))


def _tokens_contiguos(respuesta: str, cita: str) -> bool:
    """La respuesta, sin signos, es la unión de palabras/cifras SEGUIDAS y enteras de la cita (no empieza ni termina a
    mitad de una): «1284350» vale contra «1.284.350» y «5» no vale contra «Total: 15»."""
    a, b = _tokens(respuesta), _tokens(cita)
    if not a:
        return True                          # sin letras ni cifras comparables: manda la comparación plana de antes
    plana = "".join(a)
    for i in range(len(b)):
        unidas = ""
        for tok in b[i:]:
            unidas += tok
            if unidas == plana:
                return True
            if not plana.startswith(unidas):
                break
    return False


def verificar_respuesta(respuesta: Optional[str], cita: Optional[str], texto_pagina: str) -> tuple[Optional[str], str]:
    """``(respuesta_o_None, motivo)``. Vale solo si la cita aparece en el texto de la página y la respuesta está
    dentro de la cita. Sin cita, con cita ausente de la página o con respuesta fuera de la cita → ``None``."""
    r, c = (respuesta or "").strip(), (cita or "").strip()
    if not r:
        return None, "sin respuesta"
    if not c:
        return None, "sin cita"
    pc, pr = _plano(c), _plano(r)
    if len(pc) < 3 or not pr:
        return None, "cita demasiado corta"
    if pc not in _plano(texto_pagina):
        return None, "la cita no está en la página"
    if pr not in pc:
        return None, "la respuesta no está dentro de la cita"
    if not _tokens_contiguos(r, c):          # «5» no es «Total: 15»: la respuesta es palabras/cifras ENTERAS de la cita
        return None, "la respuesta no está dentro de la cita"
    return r, "ok"
