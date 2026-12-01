"""Escalera de extracción — saca los datos de la página subiendo por peldaños de más barato/determinista a
más robusto/caro, SOLO hasta donde haga falta, cacheando cada éxito.

Es la mitad "extraer" del seam (la otra es "navegar", en :mod:`talos.runner`). Aquí vive "el máximo de ayuda
del navegador": aunque el layout cambie, mientras el DATO esté en la página, la escalera lo encuentra — sin
ser un agente (no decide a dónde ir, solo lee lo que ya tiene enfrente).

Peldaños (por campo), barato → robusto:
  1. **Selector cacheado** → lectura directa de un elemento VISIBLE (gratis).       [`_read_selector`]
  2. **Estructural** → tablas/listas por estructura.                                 [`extract_tables`]
  3. **Schema-LLM** → página→markdown→schema Pydantic; y **aprende un selector** del valor devuelto para no
     re-pagar el LLM la próxima vez.                                                 [`_extract_llm` + `_learn_selector`]
  4. **Visión** → screenshot + modelo de visión (canvas/imágenes).                   [`vision_read`]

Grupos (listas de REGISTROS): un :class:`talos.recipe.Field` con ``row_selector`` + ``item_fields`` se extrae
por FILA (cada registro es una unidad → no se des-alinean columnas paralelas).

RN-02: dato no hallado → ``None``, NUNCA se inventa. Solo se aceptan valores de elementos VISIBLES (un texto
oculto en una plantilla no es un dato).
"""
from __future__ import annotations

import dataclasses
import json
import keyword
import logging
import re
from typing import Any, List, Optional

from playwright.sync_api import Page

from .models.base import ExtractionModel
from .recipe import Field
from . import framefp, listfp, structfp

log = logging.getLogger("talos.ladder")

_FAST = True   # camino rápido (un evaluate por lectura/grupo); False fuerza la ruta por elemento (A/B y pruebas)


# --- Peldaño 1: lectura por selector (solo elementos VISIBLES) --------------------------------------
def _read_one(loc, attr: Optional[str]) -> Optional[str]:
    if attr:
        v = loc.get_attribute(attr)
    else:
        v = loc.inner_text()
    return (v or "").strip() or None


# --- Camino rápido: UN evaluate por lectura/grupo (en vez de un viaje CDP por elemento) ---------------
# La regla de visibilidad replica la de Playwright 1.61 (``computeBox`` + ``isElementStyleVisibilityVisible``,
# la de ``Locator.is_visible``): ``display: contents`` visible si algún hijo lo es; ``checkVisibility()`` (cubre
# ``display:none`` en ancestros, ``content-visibility`` y ``<details>`` cerrado); ``visibility`` distinto de
# ``visible``; y caja no vacía. ``opacity:0`` cuenta como visible (igual que Playwright). Si algo no se puede
# garantizar igual (selector que no es CSS puro, sombra abierta, elemento no HTML, error) el JS devuelve
# ``unsupported`` y Python cae a la ruta vieja por elemento. Los textos vuelven SIN recortar: el ``strip`` y el
# paso a ``None`` los hace Python, con la misma regla que ``_read_one``.
_FAST_JS_LIB = r"""
const cache = new Map();
const cs = e => { let s = cache.get(e); if (!s) { s = getComputedStyle(e); cache.set(e, s); } return s; };
const textVis = n => { const r = document.createRange(); r.selectNode(n); const b = r.getBoundingClientRect();
  return b.width > 0 && b.height > 0; };
const vis = e => {
  const st = cs(e);
  if (st.display === 'contents') {
    for (let c = e.firstChild; c; c = c.nextSibling) {
      if (c.nodeType === 1 && vis(c)) return true;
      if (c.nodeType === 3 && textVis(c)) return true;
    }
    return false;
  }
  if (Element.prototype.checkVisibility) { if (!e.checkVisibility()) return false; }
  else { const d = e.closest('details,summary');
    if (d !== e && d && d.nodeName === 'DETAILS' && !d.open) return false; }
  if (st.visibility !== 'visible') return false;
  const r = e.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
};
const UNSUP = {talos: 1, unsupported: true};
const hasShadow = () => { for (const e of document.querySelectorAll('*')) if (e.shadowRoot) return true; return false; };
const html = e => e.namespaceURI === 'http://www.w3.org/1999/xhtml';
const raw = (e, attr) => attr ? e.getAttribute(attr) : e.innerText;
"""

_READ_JS = "([sel, many, attr]) => {" + _FAST_JS_LIB + r"""
  try {
    if (hasShadow()) return UNSUP;
    const els = [...document.querySelectorAll(sel)];
    if (!els.length) return {talos: 1, vals: []};
    if (!els.every(html)) return UNSUP;
    if (many) return {talos: 1, vals: els.filter(vis).map(e => raw(e, attr))};
    return {talos: 1, vals: vis(els[0]) ? [raw(els[0], attr)] : []};
  } catch (err) { return UNSUP; }
}"""

_GROUP_JS = "([rowSel, fields]) => {" + _FAST_JS_LIB + r"""
  try {
    if (hasShadow()) return UNSUP;
    const rows = [...document.querySelectorAll(rowSel)];
    if (!rows.every(html)) return UNSUP;
    const recs = [];
    for (const row of rows) {
      if (!vis(row)) continue;
      const rec = [];
      for (const [sel, attr] of fields) {
        let v = null;
        if (sel !== null) {
          const el = row.querySelector(sel);
          if (el) { if (!html(el)) return UNSUP; if (vis(el)) v = raw(el, attr); }
        }
        rec.push(v);
      }
      recs.push(rec);
    }
    return {talos: 1, recs: recs};
  } catch (err) { return UNSUP; }
}"""

# Selectores que el motor de Playwright resuelve y ``querySelectorAll`` no (o distinto): van a la ruta vieja.
_NOT_PURE_CSS = re.compile(
    r"""^\s*(?:[\w-]+\s*=|["'/]|\.\.|>>)|>>|:(?:has-text|text|text-is|text-matches|visible|nth-match|above|below|"""
    r"""near|left-of|right-of|light|scope)\b|\bnth=|\blayout=""", re.I)


def _fast_ok(page: Any, *selectors: str) -> bool:
    return callable(getattr(page, "evaluate", None)) and not any(_NOT_PURE_CSS.search(s) for s in selectors)


def _fast_eval(page: Any, js: str, arg: Any) -> Optional[dict]:
    """Corre el evaluate rápido; None si no se puede (doble sin evaluate real, error, o el JS dijo unsupported)."""
    try:
        res = page.evaluate(js, arg)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(res, dict) or res.get("talos") != 1 or res.get("unsupported"):
        return None
    return res


def _read_selector(page: Page, selector: str, *, many: bool = False, attr: Optional[str] = None) -> Any:
    """Lee el texto (o el atributo ``attr``) de un selector, SOLO de elementos visibles. None/[] si nada."""
    if _FAST and _fast_ok(page, selector):
        res = _fast_eval(page, _READ_JS, [selector, bool(many), attr])
        if res is not None and isinstance(res.get("vals"), list):
            vals = [((v or "").strip() or None) for v in res["vals"]]
            if many:
                return [v for v in vals if v] or None
            return vals[0] if vals else None
    return _read_selector_cdp(page, selector, many=many, attr=attr)


def _read_selector_cdp(page: Page, selector: str, *, many: bool = False, attr: Optional[str] = None) -> Any:
    """Ruta por elemento (un viaje CDP cada uno): referencia y caída cuando el camino rápido no aplica."""
    try:
        loc = page.locator(selector)
        if loc.count() == 0:
            return None
        if many:
            out = []
            for el in loc.all():
                try:
                    if not el.is_visible():
                        continue
                except Exception:
                    continue
                v = _read_one(el, attr)
                if v:
                    out.append(v)
            return out or None
        first = loc.first
        if not first.is_visible():
            return None
        return _read_one(first, attr)
    except Exception:  # noqa: BLE001
        return None


def _extract_group(page: Page, f: Field) -> Optional[list[dict]]:
    """Extrae un GRUPO con UN evaluate; cae a la ruta por elemento si el camino rápido no aplica."""
    subs = [(sub.selector or None, sub.attr) for sub in f.item_fields]
    if _FAST and _fast_ok(page, f.row_selector, *[s for s, _ in subs if s]):
        res = _fast_eval(page, _GROUP_JS, [f.row_selector, [[s, a] for s, a in subs]])
        if res is not None and isinstance(res.get("recs"), list):
            out: list[dict] = []
            for rec in res["recs"]:
                d = {sub.name: ((v or "").strip() or None) if v is not None else None
                     for sub, v in zip(f.item_fields, rec)}
                if any(v is not None for v in d.values()):
                    out.append(d)
            return out or None
    return _extract_group_cdp(page, f)


def _extract_group_cdp(page: Page, f: Field) -> Optional[list[dict]]:
    """Ruta por elemento de :func:`_extract_group` (referencia y caída). Extrae un GRUPO (lista de registros): por cada elemento visible que case ``row_selector``, lee los
    ``item_fields`` con selectores RELATIVOS a esa fila. Mantiene alineadas las columnas."""
    try:
        rows = page.locator(f.row_selector)
        out: list[dict] = []
        for row in rows.all():
            try:
                if not row.is_visible():
                    continue
            except Exception:
                continue
            rec: dict[str, Any] = {}
            for sub in f.item_fields:
                val = None
                if sub.selector:
                    try:
                        sloc = row.locator(sub.selector)
                        if sloc.count() > 0 and sloc.first.is_visible():
                            val = _read_one(sloc.first, sub.attr)
                    except Exception:
                        val = None
                rec[sub.name] = val
            if any(v is not None for v in rec.values()):
                out.append(rec)
        return out or None
    except Exception as exc:  # noqa: BLE001
        log.debug("extract_group %s falló: %s", f.name, exc)
        return None


# --- Peldaño 2: extracción estructural de TABLAS ---------------------------------------------------
_TABLES_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  return [...document.querySelectorAll('table')].map(t => {
    // Solo las filas DIRECTAS de esta tabla (no las de tablas anidadas).
    const rows = [...t.querySelectorAll('tr')].filter(r => r.closest('table') === t);
    if (!rows.length) return { headers: [], records: [] };
    const cellsOf = tr => [...tr.children].filter(c => c.tagName === 'TD' || c.tagName === 'TH').map(c => clean(c.innerText));
    // Encabezados reales: solo los que están en <thead>.
    let headers = [...t.querySelectorAll('thead th')].filter(th => th.closest('table') === t).map(th => clean(th.innerText));
    const headerRow = rows.find(r => r.closest('thead'));
    let bodyRows = rows.filter(r => !r.closest('thead'));
    if (!headers.length) {
      // Sin thead: usa la primera fila SOLO si TODAS sus celdas son <th> (header de verdad, no th-de-fila).
      const first = rows[0];
      const allTh = first && [...first.children].filter(c => c.tagName === 'TD' || c.tagName === 'TH').every(c => c.tagName === 'TH');
      if (allTh) { headers = cellsOf(first); bodyRows = rows.slice(1); }
    }
    const records = bodyRows.map(r => {
      const cells = cellsOf(r);
      if (headers.length) { const o = {}; cells.forEach((c, i) => { o[headers[i] || ('col' + i)] = c; }); return o; }
      return cells;
    }).filter(r => (Array.isArray(r) ? r.length : Object.keys(r).length));
    return { headers, records };
  }).filter(t => t.records.length);
}
"""


def extract_tables(page: Page) -> list[dict]:
    """Devuelve las TABLAS como ``[{headers, records}]``. Determinista, sin LLM. Robusto a tablas anidadas y a
    filas con ``<th scope=row>`` (tablas clave-valor típicas del Estado, que antes salían vacías)."""
    try:
        res = page.evaluate(_TABLES_JS)
        return res if isinstance(res, list) else []       # blindaje: siempre lista
    except Exception as exc:  # noqa: BLE001
        log.debug("extract_tables falló: %s", exc)
        return []


# --- Peldaño 3: extracción por SCHEMA-LLM (+ aprende un selector) -----------------------------------
def _safe_name(name: str) -> str:
    """Nombre válido para un campo de Pydantic (evita que UN nombre inválido tumbe todo el peldaño 3)."""
    s = re.sub(r"\W", "_", name)
    if not s or s[0].isdigit() or s.startswith("_") or keyword.iskeyword(s) or s.startswith("model_"):
        s = "f_" + s.lstrip("_")
    return s


def _build_model(fields: list[Field]):
    """Modelo Pydantic dinámico desde los campos (todos Optional → None). Devuelve (Model, {safe: original})."""
    from pydantic import Field as PydField, create_model

    defs: dict[str, Any] = {}
    alias: dict[str, str] = {}
    for f in fields:
        safe = _safe_name(f.name)
        while safe in alias:            # colisión tras sanear → desambigua
            safe += "_"
        alias[safe] = f.name
        typ = Optional[List[str]] if f.many else Optional[str]
        defs[safe] = (typ, PydField(default=None, description=f.description or f.name))
    return create_model("ExtraccionDinamica", **defs), alias


def _mark_compact(Model, compact: bool):
    """``Config.llm_compact_schema``: marca el modelo dinámico para que el cliente LLM (si lo entiende, p. ej.
    :class:`talos.models.openai_compat.OpenAICompatModel`) mande el schema COMPACTO en el prompt. Apagado, el modelo
    queda sin marca y el prompt es el de siempre (el JSON-schema completo de Pydantic)."""
    if compact:
        Model.__talos_schema_style__ = "compact"
    return Model


def _norm_label(s: Optional[str]) -> str:
    """Normaliza una etiqueta para comparar (minúsculas, sin tildes, alfanumérico colapsado a espacios)."""
    if not s:
        return ""
    s = s.lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _contig_subseq(sub: list, full: list) -> bool:
    """True si ``sub`` es una subsecuencia CONTIGUA de tokens de ``full``."""
    n = len(sub)
    return n > 0 and any(full[i:i + n] == sub for i in range(len(full) - n + 1))


# JS: cosecha pares CLAVE-VALOR de CUALQUIER layout (no solo <table>): filas de 2 celdas, dt/dd, y
# div/li/p con "etiqueta + valor" (primer hijo label-ish). La web moderna es div-grid; sin esto esos campos
# caían al LLM. Devuelve [[clave, valor], ...].
_KV_JS = r"""
() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const out = [];
  const push = (k, v) => { k = clean(k); v = clean(v); if (k && v && k.length < 60) out.push([k, v]); };
  document.querySelectorAll('tr').forEach(tr => {                    // tabla: filas de 2 celdas
    const c = [...tr.children].filter(x => x.tagName === 'TD' || x.tagName === 'TH');
    if (c.length === 2) push(c[0].innerText, c[1].innerText);
  });
  document.querySelectorAll('dt').forEach(dt => {                    // listas de definición
    const dd = dt.nextElementSibling;
    if (dd && dd.tagName === 'DD') push(dt.innerText, dd.innerText);
  });
  const labelish = el => {
    if (['LABEL', 'DT', 'TH', 'STRONG', 'B'].includes(el.tagName)) return true;
    if (/label|titulo|title|campo|key|nombre|field/i.test(el.className || '')) return true;
    return /:\s*$/.test(el.textContent || '');
  };
  document.querySelectorAll('div,li,p').forEach(box => {             // div-grid: etiqueta + valor en 2 hijos
    const k = [...box.children].filter(x => x.nodeType === 1);
    if (k.length === 2 && labelish(k[0]) && k[1].children.length <= 2) push(k[0].innerText, k[1].innerText);
  });
  return out;
}
"""


def extract_kv(page: Page) -> list:
    """Pares ``[clave, valor]`` de la página en CUALQUIER layout (tabla / dl / div-grid). Determinista, sin LLM."""
    try:
        res = page.evaluate(_KV_JS)
        return [(p[0], p[1]) for p in res if isinstance(p, list) and len(p) == 2] if isinstance(res, list) else []
    except Exception as exc:  # noqa: BLE001
        log.debug("extract_kv falló: %s", exc)
        return []


def _table_pairs(tables: list[dict]) -> list:
    """Deriva pares [clave, valor] de la ESTRUCTURA de tablas (filas [k,v] o dicts de 1 par)."""
    out = []
    for t in tables:
        for rec in t.get("records", []):
            if isinstance(rec, list) and len(rec) >= 2 and isinstance(rec[0], str):
                out.append((rec[0], rec[1]))
            elif isinstance(rec, dict) and len(rec) == 1:
                k, v = next(iter(rec.items()))
                out.append((k, v))
    return out


def _match_pairs(pairs: list, field: Field, ambiguous_none: bool = True,
                 short_keys_none: bool = True) -> Optional[str]:
    """Casa la etiqueta de un campo escalar contra pares ``[clave, valor]`` (de tabla o div-grid). **Igualdad
    exacta primero**; contención SOLO por secuencia de tokens de etiquetas MULTI-palabra (una etiqueta de 1 sola
    palabra como 'estado' NUNCA agarra 'estado civil', ni 'fecha' agarra 'fecha de nacimiento'). ``ambiguous_none``
    (``Config.kv_ambiguous_none``): la etiqueta casada se repite con otro valor → None; ``False`` = la primera, como antes.
    ``short_keys_none`` (``Config.kv_short_keys_none``): tampoco al revés, una CLAVE de 1 palabra («Estado: Vigente»)
    no la agarra el campo «Estado civil» (le falta justo la palabra que distingue); ``False`` = como antes."""
    label = _norm_label(field.description or field.name)
    alt = _norm_label(field.name)
    cands = [c for c in (label, alt) if c]
    if not cands:
        return None

    def _ret(v):
        return v.strip() if isinstance(v, str) else v

    norm = [(_norm_label(k), v) for k, v in pairs if k and v not in (None, "", [])]
    def _unico(k0, v0):
        # La misma etiqueta con OTRO valor más abajo (una lista de registros: «Estado» por fila): no se sabe cuál fila
        # es la pedida, y la primera no es «la» respuesta (RN-02: ante la duda, None).
        v0 = _ret(v0)
        if not ambiguous_none:
            return v0
        return v0 if all(_ret(v) == v0 for k, v in norm if k == k0) else None

    for k, v in norm:                                    # 1) igualdad exacta de etiqueta (la vía segura)
        if k in cands:
            return _unico(k, v)
    for k, v in norm:                                    # 2) contención por TOKENS, solo etiquetas multi-palabra
        ktok = k.split()
        for c in cands:
            ctok = c.split()
            if len(ctok) >= 2 and (_contig_subseq(ctok, ktok)
                                   or ((len(ktok) >= 2 or not short_keys_none) and _contig_subseq(ktok, ctok))):
                return _unico(k, v)
    return None


def _match_in_tables(tables: list[dict], field: Field) -> Optional[str]:
    """Compat: casa un campo contra la ESTRUCTURA de tablas (deriva pares → :func:`_match_pairs`)."""
    return _match_pairs(_table_pairs(tables), field)


# JS: aprende un selector ANCLADO A TEXTO. El nodo-valor (td) suele no tener atributo estable, pero su
# etiqueta hermana (th 'Estado') sí sobrevive rediseños. Devuelve {label, ptag, etag} o null.
_ANCHOR_JS = r"""
(value) => {
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();
  let E = null;
  for (const el of document.querySelectorAll('td,dd,span,div,p,li,strong,b,a,th,output')) {
    if (norm(el.textContent) === value && el.children.length <= 1) { E = el; break; }
  }
  if (!E) return null;
  const ok = L => L && L.length <= 60 && L.indexOf('"') < 0;
  // Solo es ANCLA lo que es una ETIQUETA (th/dt/label, con ':' final o clase de etiqueta). En una tabla horizontal el
  // hermano anterior de un td es OTRO VALOR («1001», el dato de la consulta): anclar ahí aprende un selector que solo
  // sirve para esa consulta y desalinea los campos (hallado en bench/agente_receta.py).
  const labelish = el => ['TH', 'DT', 'LABEL'].includes(el.tagName) || /:\s*$/.test(el.textContent || '')
                         || /label|titulo|title|campo|key|field/i.test(el.className || '');
  const P = E.previousElementSibling;                    // th/td en la misma fila, dt antes de dd, span-label…
  if (P && labelish(P)) {
    const L = norm(P.textContent).replace(/[:\s]+$/, '');
    if (ok(L)) return { label: L, ptag: P.tagName.toLowerCase(), etag: E.tagName.toLowerCase() };
  }
  const cell = E.closest('td');                          // tabla horizontal: el encabezado (th) de SU columna
  const tb = cell && cell.closest('table');
  const hr = tb && tb.querySelector('thead tr');
  const th = hr && [...hr.children][[...cell.parentElement.children].indexOf(cell)];
  if (th && th.tagName === 'TH') {
    const L = norm(th.textContent).replace(/[:\s]+$/, '');
    if (ok(L)) return { label: L, ptag: 'th', etag: 'td', header: true };
  }
  return null;
}
"""


def _learn_anchor_selector(page: Page, value: str) -> Optional[str]:
    """Aprende un selector RELATIVO A UNA ANCLA DE TEXTO ('el td tras el th «Estado»'). Para tablas clave-valor
    donde el nodo del valor no tiene atributo estable — la fuga de costo #1 (esos campos re-pagaban LLM en cada
    corrida). El ancla sobrevive rediseños; el valor cambia por consulta. Devuelve un xpath VERIFICADO o None."""
    try:
        info = page.evaluate(_ANCHOR_JS, value)
        if not isinstance(info, dict) or "label" not in info:
            return None
        lbl = info["label"]                              # ya viene sin ':' final; el th puede tenerlo o no
        if info.get("header"):                           # el td de la MISMA columna que el th «lbl»
            xp = (f'xpath=//table[.//th[normalize-space(.)="{lbl}"]]//tbody//td[count(preceding-sibling::td)='
                  f'count(ancestor::table[1]//th[normalize-space(.)="{lbl}"]/preceding-sibling::th)]')
        else:
            xp = (f'xpath=//{info["ptag"]}[normalize-space(.)="{lbl}" or normalize-space(.)="{lbl}:"]'
                  f'/following-sibling::{info["etag"]}[1]')
        probe = page.locator(xp)
        if probe.count() == 1 and (probe.first.inner_text() or "").strip() == value:
            return xp
    except Exception:  # noqa: BLE001
        return None
    return None


def _learn_selector(page: Page, value: str, *, structural: bool = False) -> Optional[str]:
    """Aprende un selector estable para ``value`` (para no re-pagar el LLM). Dos vías, verificadas releyendo:
    (a) **ANCLA DE TEXTO** (el td tras el th «Estado») — se prueba PRIMERO porque solo triunfa si el valor está
    en una estructura clave-valor, y el ancla de texto sobrevive rediseños y los ids AUTOGENERADOS de ASP.NET
    (ctl00_…) que cambian al mover un panel; (b) atributo estable del propio nodo — para valores SUELTOS sin
    etiqueta hermana (ahí un id/name legítimo sí sirve). (c) con ``structural=True`` (opt-in,
    ``Config.learn_structural_selectors``): ruta ``tag:nth-of-type`` desde body o un ancestro con id. Se verifica
    en ESTA página, pero en otra respuesta con otra maquetación puede caer en otro nodo y leer otro texto: por eso
    no va por defecto (RN-02); conviene acompañarla de ``Field.pattern``."""
    if not value or not isinstance(value, str):
        return None
    anchored = _learn_anchor_selector(page, value)       # (a) anclado a texto (clave-valor) — preferido
    if anchored:
        return anchored
    try:                                                 # (b) atributo estable del nodo (valor suelto)
        from .healing import _stable_selector_from
        loc = page.get_by_text(value, exact=True)
        if loc.count() == 1 and loc.first.is_visible():
            sel = _stable_selector_from(loc.first)
            if sel:
                probe = page.locator(sel)
                if probe.count() == 1 and (probe.first.inner_text() or "").strip() == value:
                    return sel
            # (c) opt-in, sin id/atributo estable: ruta ESTRUCTURAL (tag:nth-of-type desde body), verificada releyendo.
            sel = _structural_selector(loc.first) if structural else None
            if sel:
                probe = page.locator(sel)
                if probe.count() == 1 and (probe.first.inner_text() or "").strip() == value:
                    return sel
    except Exception:  # noqa: BLE001
        pass
    return None


_JS_STRUCTURAL = r"""el => {
  const parts = [];
  let n = el;
  while (n && n.nodeType === 1 && n !== document.body) {
    if (n.id && /^[A-Za-z][\w-]*$/.test(n.id) && document.querySelectorAll('#' + n.id).length === 1) {
      parts.unshift('#' + n.id); return parts.join(' > ');
    }
    const tag = n.tagName.toLowerCase();
    const sibs = [...n.parentElement.children].filter(c => c.tagName === n.tagName);
    parts.unshift(sibs.length > 1 ? tag + ':nth-of-type(' + (sibs.indexOf(n) + 1) + ')' : tag);
    n = n.parentElement;
  }
  return n === document.body ? 'body > ' + parts.join(' > ') : parts.join(' > ');
}"""


def _structural_selector(loc) -> Optional[str]:
    """Ruta CSS estructural del nodo (tag:nth-of-type hasta body o un ancestro con id). None si falla."""
    try:
        sel = loc.evaluate(_JS_STRUCTURAL)
        return sel if isinstance(sel, str) and sel else None
    except Exception:  # noqa: BLE001
        return None


def _extract_llm(page: Page, fields: list[Field], model, *, max_chars: int = 12000,
                 compact_schema: bool = True) -> dict:
    """Extrae los campos con el modelo LLM (markdown → schema Pydantic validado). {} si falla/sin model."""
    if model is None or not fields:
        return {}
    try:
        from .extract import page_to_markdown
        Model, alias = _build_model(fields)
        _mark_compact(Model, compact_schema)
        md = page_to_markdown(page, max_chars=max_chars)
        obj = model.extract(
            md, Model,
            "Extrae SOLO lo que aparezca en el contenido. Si un dato no está, deja null. NO inventes.",
        )
        return {orig: getattr(obj, safe, None) for safe, orig in alias.items()}
    except Exception as exc:  # noqa: BLE001 — nunca tumba: degrada a lo cacheado
        log.warning("extracción por schema-LLM falló: %s", str(exc)[:160])
        return {}


# --- Anclaje (RN-02): un valor del LLM solo se acepta si aparece en el texto VISIBLE ---------------------
_MESES = {m: i + 1 for i, ms in enumerate((
    ("enero", "january", "jan", "ene"), ("febrero", "february", "feb"), ("marzo", "march", "mar"),
    ("abril", "april", "apr", "abr"), ("mayo", "may"), ("junio", "june", "jun"), ("julio", "july", "jul"),
    ("agosto", "august", "aug", "ago"), ("septiembre", "setiembre", "september", "sep", "sept"),
    ("octubre", "october", "oct"), ("noviembre", "november", "nov"), ("diciembre", "december", "dec", "dic")))
    for m in ms}
_RE_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_GROUND_MIN_COVERAGE = 0.8      # fracción mínima de palabras del valor presentes en el texto (reordenado/espaciado)
_GROUND_REJECTED = "llm_rechazado:no_en_texto_visible"


def _fold(s: str) -> str:
    """casefold + sin tildes (NFKD) + espacios colapsados."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(s).casefold())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"(?<=\b[^\W\d_])\.(?=[^\W\d_](?:\b|\.))", "", s)     # siglas: 'S.A.S.' → 'SAS.'
    return re.sub(r"\s+", " ", s).strip()


def _grounding_tokens(s: str) -> tuple[list[str], list[str]]:
    """(palabras, números) de un texto ya normalizado. Un número se reduce a sus dígitos sin ceros a la izquierda
    ('1.234,50' → '123450', '03' → '3'); un nombre de mes cuenta como su número (marzo → '3')."""
    nums = [d.lstrip("0") or "0" for d in (re.sub(r"\D", "", m) for m in _RE_NUM.findall(s))]
    words = []
    for w in re.findall(r"[^\W\d_]+", s):
        if w in _MESES:
            nums.append(str(_MESES[w]))
        else:
            words.append(w)
    return words, nums


def _en_texto(v: str, text_norm: str) -> bool:
    """Subcadena ``v`` en ``text_norm`` SIN partir una palabra o un número: 'activo' no casa dentro de 'inactivo' ni
    '1234' dentro de '12345' (un valor contrario o distinto no es un dato anclado)."""
    if v not in text_norm:
        return False
    pre = r"(?<![^\W_])" if v[0].isalnum() else ""
    post = r"(?![^\W_])" if v[-1].isalnum() else ""
    return re.search(pre + re.escape(v) + post, text_norm) is not None


def _grounded(value: str, text_norm: str, text_words: set, text_nums: set) -> bool:
    """¿``value`` aparece en el texto visible, comparado normalizado? (1) subcadena exacta tras casefold/sin
    tildes/espacios; (2) por TOKENS: todos los números del valor (por sus dígitos, así '15 de marzo de 2024'
    casa con '2024-03-15' y '$1.234.567' con '1234567') están en el texto y al menos ``_GROUND_MIN_COVERAGE`` de
    sus palabras de 3+ letras también. Un valor sin números ni palabras comparables NO se acepta (abstenerse)."""
    v = _fold(value)
    if not v:
        return False
    if _en_texto(v, text_norm):
        return True
    words, nums = _grounding_tokens(v)
    if not nums and not words:
        return False
    if any(n not in text_nums for n in nums):
        return False
    key = [w for w in words if len(w) >= 3] or words
    if not key:
        return bool(nums)
    hit = sum(1 for w in key if w in text_words)
    return hit / len(key) >= _GROUND_MIN_COVERAGE


def _visible_text(page: Page) -> str:
    """Texto VISIBLE de la página: el del cuerpo (``inner_text`` no incluye lo oculto) más el markdown que ve el
    LLM (cubre iframes same-origin y ``href`` de enlaces). '' si no se pudo leer."""
    parts = []
    try:
        t = page.inner_text("body")
        if isinstance(t, str):
            parts.append(t)
    except Exception:  # noqa: BLE001
        pass
    try:
        from .extract import page_to_markdown
        md = page_to_markdown(page)
        if isinstance(md, str):
            parts.append(md)
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(parts)


def _ground_llm_values(page: Page, fields: list[Field], llm: dict) -> tuple[dict, dict]:
    """Filtra lo que devolvió el LLM: ``(aceptados, motivos)``. Los campos ``derived=True`` (resumen,
    clasificación: el valor NO está literalmente en la página) pasan sin comprobar. Lista (``many``): se quedan
    los elementos anclados; si ninguno, el campo queda sin valor."""
    check = [f for f in fields if not f.derived and llm.get(f.name) not in (None, "", [])]
    if not check:
        return dict(llm), {}
    text = _visible_text(page)
    norm = _fold(text)
    words, nums = _grounding_tokens(norm)
    wset, nset = set(words), set(nums)
    out, why = dict(llm), {}
    for f in check:
        v = llm.get(f.name)
        if isinstance(v, (list, tuple)):
            kept = [x for x in v if x not in (None, "") and norm and _grounded(str(x), norm, wset, nset)]
            out[f.name] = kept or None
            if not kept:
                why[f.name] = _GROUND_REJECTED
        elif not (norm and _grounded(str(v), norm, wset, nset)):
            out[f.name] = None
            why[f.name] = _GROUND_REJECTED
    return out, why


# --- Anclaje con EVIDENCIA (``Config.ground_llm_evidence``) -----------------------------------------------
_EVID_PREFIX = "llm_rechazado:"
_STOP = {"de", "del", "la", "el", "los", "las", "en", "por", "para", "con", "que", "y", "o", "un", "una", "al",
         "the", "of", "and", "for", "to", "a", "es", "se", "su", "sus"}
# Grupos de sinónimos de etiqueta (prefijos de 5 letras o palabra exacta); amplían los términos del campo, no los reemplazan.
_SINONIMOS = [
    {"precio", "valor", "costo", "tarifa", "monto", "price", "cost", "amount", "cuesta", "cobra"},
    {"fecha", "date", "publicado", "publicada", "emitido", "emitida", "dia"},
    {"ciudad", "lugar", "municipio", "ubicacion", "localidad", "sede", "city", "location"},
    {"vendedor", "vende", "vendedora", "proveedor", "anunciante", "seller", "vendor", "tienda"},
    {"nombre", "name", "titular", "razon", "denominacion"},
    {"telefono", "celular", "movil", "phone", "tel"},
    {"correo", "email", "mail", "e-mail"},
    {"direccion", "domicilio", "address"},
    {"codigo", "cod", "code"},          # «referencia» NO: un código de envío no es el SKU (invento medido)
]
_MONEDA = re.compile(r"[$€£]|\b(?:cop|usd|eur|mxn|pesos?|dolares?|euros?)\b")


def _squash(s: str) -> str:
    """_fold + todo lo que no es letra/dígito colapsado a un espacio (la cita puede cambiar puntuación/espacios)."""
    return re.sub(r"[\W_]+", " ", _fold(s)).strip()


_RE_MARCAS = re.compile(r"</?[A-Za-z][^<>]{0,200}>")


def _sin_marcas(cita: str) -> str:
    """La cita sin las etiquetas HTML que el modelo copió alrededor del texto (``<h2>Cafetera</h2>``): un 7B cita el
    marcado y no el texto visible. Solo quita marcas con forma de etiqueta; lo demás queda igual."""
    return _RE_MARCAS.sub(" ", cita)


def _label_terms(f: Field) -> set:
    """Términos de etiqueta del campo: palabras (3+ letras, sin vacías) del nombre y de la descripción, plegadas,
    más los sinónimos de los grupos que toquen alguno."""
    raw = re.split(r"[\W_]+", _fold(f"{f.name} {f.description or ''}"))
    terms = {w for w in raw if (len(w) >= 3 or w in ("tel", "cod")) and w not in _STOP and not w.isdigit()}
    for grupo in _SINONIMOS:
        if any(_term_hit(t, grupo) for t in terms):
            terms |= grupo
    return terms


def _term_hit(term: str, words) -> bool:
    """¿``term`` aparece entre ``words``? Exacto, o por prefijo común de 5 letras cuando ambos son largos."""
    if term in words:
        return True
    if len(term) >= 5:
        p = term[:5]
        return any(len(w) >= 5 and w[:5] == p for w in words)
    return False


def _evidence_context(text: str, cita_sq: str) -> Optional[str]:
    """Texto plegado de la LÍNEA (o bloque de hasta 3 líneas) donde aparece la cita, más la línea anterior si la
    cita abre la línea (etiqueta arriba, valor abajo). Sin línea que la contenga, ventana de ±80 caracteres."""
    lines = [_squash(x) for x in text.split("\n")]
    keep = [(i, x) for i, x in enumerate(lines) if x]
    for n in (1, 2, 3):
        for k in range(len(keep) - n + 1):
            bloque = " ".join(x for _, x in keep[k:k + n])
            pos = bloque.find(cita_sq)
            if pos < 0:
                continue
            ctx = bloque
            if not re.search(r"[^\W\d_]{3,}", bloque[:pos]) and k > 0:        # la cita abre la línea: mirar la anterior
                ctx = keep[k - 1][1] + " " + ctx
            return ctx
    full = _squash(text)
    pos = full.find(cita_sq)
    return None if pos < 0 else full[max(0, pos - 80): pos + len(cita_sq) + 80]


# Etiqueta ESTRUCTURAL de la cita, leída del DOM: el encabezado de la columna (``th``), el ``dt`` de un ``dd``, el
# ``label``/``legend``/``aria-label`` del control o grupo y el título de la sección que la contiene. Devuelve, por cada
# elemento con texto, ``{t: texto, tag, l: [etiquetas]}`` (acotado); Python elige el más interno que contiene la cita.
_JS_ETIQUETAS = """() => {
  const sq = s => (s || '').replace(/\\s+/g, ' ').trim();
  const H = /^H[1-6]$/;
  const out = [];
  const els = document.body ? document.body.querySelectorAll('*') : [];
  const lim = Math.min(els.length, 4000);
  for (let i = 0; i < lim; i++) {
    const el = els[i];
    if (/^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|HEAD|SVG)$/.test(el.tagName)) continue;
    const t = sq(el.textContent);
    if (!t || t.length > 600) continue;
    const l = [];
    const push = x => { x = sq(x); if (x && l.indexOf(x) < 0) l.push(x.slice(0, 160)); };
    if (el.tagName === 'TD' || el.tagName === 'TH') {
      const tr = el.parentElement, tb = tr && tr.closest('table');
      if (tb && tr) {
        const th = (tb.querySelector('thead tr') || tb.rows[0]);
        if (th && th !== tr && th.cells[el.cellIndex]) push(th.cells[el.cellIndex].textContent);
        if (el.tagName === 'TD' && tr.cells[0] && tr.cells[0] !== el && tr.cells[0].tagName === 'TH') push(tr.cells[0].textContent);
      }
    }
    if (el.tagName === 'DD') {
      let p = el.previousElementSibling;
      while (p && p.tagName !== 'DT') p = p.previousElementSibling;
      if (p) push(p.textContent);
    }
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      if (a.tagName === 'LABEL') push(a.textContent);
      if (a.tagName === 'FIELDSET') { const g = a.querySelector('legend'); if (g) push(g.textContent); }
      const al = a.getAttribute && a.getAttribute('aria-label'); if (al) push(al);
      const lb = a.getAttribute && a.getAttribute('aria-labelledby');
      if (lb) lb.split(/\\s+/).forEach(id => { const r = document.getElementById(id); if (r && r !== el) push(r.textContent); });
      if (a !== el && (a.tagName === 'SECTION' || a.tagName === 'ARTICLE')) {
        const h = a.querySelector('h1,h2,h3,h4,h5,h6'); if (h && !el.contains(h)) push(h.textContent);
      }
    }
    if (el.id) { const lf = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (lf) push(lf.textContent); }
    out.push({t: t.slice(0, 600), tag: el.tagName, l: l.slice(0, 6), h: H.test(el.tagName)});
  }
  return out;
}"""


def _dom_labels(page: Page) -> list:
    """Elementos con texto y su etiqueta estructural (:data:`_JS_ETIQUETAS`); ``[]`` si no se pudo leer."""
    try:
        r = page.evaluate(_JS_ETIQUETAS)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for e in r if isinstance(r, list) else []:
        if isinstance(e, dict) and isinstance(e.get("t"), str):
            out.append((_squash(e["t"]), bool(e.get("h")), [_squash(x) for x in e.get("l") or [] if isinstance(x, str)]))
    return out


def _dom_context(dom: list, cita_sq: str) -> tuple:
    """``(etiquetas, es_encabezado)`` del elemento MÁS INTERNO cuyo texto contiene la cita: sus etiquetas
    estructurales unidas y si él mismo es un encabezado (``h1``-``h6``). ``("", False)`` si ninguno la contiene."""
    best = None
    for t, h, labs in dom:
        if cita_sq in t and (best is None or len(t) < len(best[0])):
            best = (t, h, labs)
    if best is None:
        return "", False
    return " ".join(best[2]), best[1]


# Un encabezado que ES el valor hace de etiqueta («título») solo para campos que piden el nombre de la cosa.
_CAMPO_TITULO = {"producto", "articulo", "item", "product", "titulo", "title"}


# Tipo del valor como etiqueta (como la moneda para el precio): una FECHA citada para un campo de fecha. Se descarta si la
# cita nombra otro papel de la fecha (entrega, vencimiento...): «fecha de entrega» no es la fecha de publicación.
_RE_FECHA_VALOR = re.compile(r"^(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2} (?:de )?[a-z]+\.? (?:de )?\d{4})$")
_OTRO_PAPEL_FECHA = re.compile(r"\b(?:entrega\w*|envio|enviado|llegada|vence\w*|vencimiento|caduca\w*|expira\w*|nacimiento|"
                               r"cierre|limite|hasta|garantia|devolucion|actualiza\w*|modifica\w*|visita\w*)\b")
# «Se ofrece X…»: el verbo que introduce el nombre de la cosa pegado al valor hace de etiqueta del producto.
_INTRO_PRODUCTO = r"\b(?:se ofrece|se ofrecen|ofrece|ofrecen|oferta de|se vende|se venden|en venta)\b[\s:]+(?:(?:el|la|los|las|un|una) )?"


def _nombre_terms(f: Field) -> set:
    """Palabras del NOMBRE del campo (no de su descripción): «Código SKU del producto» no es un campo de producto."""
    return {w for w in re.split(r"[\W_]+", _fold(f.name)) if w}


def _tipo_hace_de_etiqueta(f: Field, terms: set, value: str, cn: str, antes: str) -> bool:
    """¿La cita, sin repetir la etiqueta, queda respaldada por el TIPO del valor? (1) fecha en campo de fecha, si ni la
    cita ni las palabras que la preceden en la página nombran otro papel de la fecha; (2) producto introducido por
    «se ofrece»/«en venta» justo antes del valor."""
    vf = _fold(value)
    if terms & _SINONIMOS[1] and _RE_FECHA_VALOR.match(vf) and not _OTRO_PAPEL_FECHA.search(antes + " " + cn):
        return True
    if _nombre_terms(f) & _CAMPO_TITULO and vf and re.search(_INTRO_PRODUCTO + re.escape(vf), cn):
        return True
    return False


def _evidence_ok(f: Field, value: str, cita: Optional[str], text: str, norm_sq: str, dom: Optional[list] = None,
                 extended: bool = False) -> tuple:
    """``(ok, motivo)`` de un valor del LLM con su cita: (1) la cita existe en el texto visible; (2) contiene el
    valor; (3) en ella o en su línea/bloque aparece la etiqueta o un término de la descripción del campo; con ``dom``
    (:func:`_dom_labels`) también vale la etiqueta ESTRUCTURAL del elemento que la contiene."""
    if not cita or not str(cita).strip():
        return False, "sin_evidencia"
    if extended:
        cita = _sin_marcas(cita)
        if not cita.strip():
            return False, "sin_evidencia"
    cita_sq = _squash(cita)
    if not cita_sq or cita_sq not in norm_sq:
        return False, "evidencia_no_en_texto"
    cn = _fold(cita)
    cw, cnn = _grounding_tokens(cn)
    if not _grounded(str(value), cn, set(cw), set(cnn)):
        return False, "evidencia_sin_valor"
    ctx = _evidence_context(text, cita_sq) or cita_sq
    words = set(re.split(r"[\W_]+", ctx))
    terms = _label_terms(f)
    if any(_term_hit(t, words) for t in terms):
        return True, "ok"
    if terms & _SINONIMOS[0] and _MONEDA.search(cn):          # precio: la moneda de la cita hace de etiqueta
        return True, "ok"
    if not extended:
        return False, "evidencia_sin_etiqueta"
    pos = norm_sq.find(cita_sq)
    antes = " ".join(norm_sq[max(0, pos - 60):pos].split()[-5:]) if pos > 0 else ""
    if _tipo_hace_de_etiqueta(f, terms, str(value), cn, antes):
        return True, "ok"
    if dom:                                  # la etiqueta puede estar en el DOM y no en la línea de texto
        labs, es_enc = _dom_context(dom, cita_sq)
        if labs and any(_term_hit(t, set(re.split(r"[\W_]+", labs))) for t in terms):
            return True, "ok"
        if es_enc and _nombre_terms(f) & _CAMPO_TITULO:                       # el título de la página ES el nombre del producto
            return True, "ok"
    return False, "evidencia_sin_etiqueta"


def _build_evidence_model(fields: list[Field]):
    """Como :func:`_build_model` pero cada campo trae su cita: ``<campo>`` (el valor) y ``<campo>_evidence`` (la cita
    literal del contenido). Dos claves PLANAS por campo, no un objeto anidado ``{"value","evidence"}``: un 1,5B real
    ignoraba el anidado y contestaba valores sueltos (16 de 16 respuestas inválidas; ver ``docs/DISENO.md`` §3.3).
    Devuelve ``(Model, {safe: original}, {original: safe_de_la_cita})``."""
    from pydantic import Field as PydField, create_model, field_validator

    def _txt(v):
        return str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v

    def _lista(v):
        return [_txt(v)] if isinstance(v, (str, int, float)) and not isinstance(v, bool) else v

    def _una(v):                       # cita escalar: si el modelo manda varias, se juntan
        return "\n".join(str(x) for x in v if x) if isinstance(v, (list, tuple)) else _txt(v)

    defs: dict[str, Any] = {}
    validators: dict[str, Any] = {}
    alias: dict[str, str] = {}
    ev_of: dict[str, str] = {}
    for f in fields:
        safe = _safe_name(f.name)
        while safe in alias or safe in ev_of.values():
            safe += "_"
        alias[safe] = f.name
        evk = safe + "_evidence"
        while evk in alias or evk in ev_of.values():
            evk += "_"
        ev_of[f.name] = evk
        desc = f.description or f.name
        defs[safe] = (Optional[List[str]] if f.many else Optional[str], PydField(default=None, description=desc))
        defs[evk] = (Optional[List[str]] if f.many else Optional[str], PydField(
            default=None, description=f"Cita LITERAL y corta del contenido donde aparece el dato «{desc}» "
                                      "(la línea o frase, con su etiqueta); null si no está."))
        validators[f"v_{safe}"] = field_validator(safe, mode="before")(classmethod(
            lambda cls, v, _m=f.many: _lista(v) if _m else _txt(v)))
        validators[f"v_{evk}"] = field_validator(evk, mode="before")(classmethod(
            lambda cls, v, _m=f.many: _lista(v) if _m else _una(v)))
    return create_model("ExtraccionConEvidencia", __validators__=validators, **defs), alias, ev_of


def _extract_llm_evidence(page: Page, fields: list[Field], model, *, max_chars: int = 12000,
                          compact_schema: bool = True) -> tuple[dict, dict]:
    """Como :func:`_extract_llm` pero pide por campo valor + cita. Devuelve ``(valores, citas)`` ({} y {} si falla)."""
    if model is None or not fields:
        return {}, {}
    try:
        from .extract import page_to_markdown
        Model, alias, ev_of = _build_evidence_model(fields)
        _mark_compact(Model, compact_schema)
        md = page_to_markdown(page, max_chars=max_chars)
        obj = model.extract(
            md, Model,
            "Extrae SOLO lo que aparezca en el contenido. Si un dato no está, deja el campo y su _evidence en null. NO "
            "inventes. Para cada dato rellena también su campo _evidence con la cita LITERAL y corta del contenido "
            "donde aparece, con su etiqueta o la frase que lo introduce.",
        )
        vals = {orig: getattr(obj, safe, None) for safe, orig in alias.items()}
        cites = {orig: getattr(obj, ev_of[orig], None) for orig in alias.values()}
        return vals, cites
    except Exception as exc:  # noqa: BLE001 — nunca tumba: degrada a lo cacheado
        log.warning("extracción por schema-LLM con evidencia falló: %s", str(exc)[:160])
        return {}, {}


def _check_evidence(page: Page, fields: list[Field], llm: dict, cites: dict, *,
                    structural: bool = True) -> tuple[dict, dict]:
    """Filtra ``llm`` exigiendo evidencia (:func:`_evidence_ok`): ``(aceptados, motivos)``. Los campos ``derived``
    pasan sin comprobar (su valor no está literalmente en la página). Lista: se quedan los ítems con cita válida."""
    check = [f for f in fields if not f.derived and llm.get(f.name) not in (None, "", [])]
    if not check:
        return dict(llm), {}
    text = _visible_text(page)
    norm_sq = _squash(text)
    dom = _dom_labels(page) if structural else None
    out, why = dict(llm), {}
    for f in check:
        v, c = llm.get(f.name), cites.get(f.name)
        if isinstance(v, (list, tuple)):
            cs = [c] if isinstance(c, str) else list(c or [])
            kept, motivo = [], "sin_evidencia"
            for x in v:
                if x in (None, ""):
                    continue
                res = [_evidence_ok(f, str(x), ci, text, norm_sq, dom, structural) for ci in cs] or [(False, "sin_evidencia")]
                hit = next((r for r in res if r[0]), None)
                if hit:
                    kept.append(x)
                else:
                    motivo = res[0][1]
            out[f.name] = kept or None
            if not kept:
                why[f.name] = _EVID_PREFIX + motivo
        else:
            ok, motivo = _evidence_ok(f, str(v), c if isinstance(c, str) else None, text, norm_sq, dom, structural)
            if not ok:
                out[f.name] = None
                why[f.name] = _EVID_PREFIX + motivo
    return out, why


# --- Campos dentro de un iframe (Field.frame) --------------------------------------------------------
def _frame_of(page: Any, spec: Any, timeout: int = 10000) -> Any:
    """El ``Frame`` que cuelga de ``page`` siguiendo ``spec`` (selector del <iframe>, o lista afuera->adentro). Espera a
    que el iframe exista y cargue. None si no se halla (RN-02: sus campos quedan en None, no se leen de otro lado)."""
    root = page
    try:
        for s in ([spec] if isinstance(spec, str) else list(spec)):
            h = root.locator(s).first.element_handle(timeout=timeout)
            root = h.content_frame()
            if root is None:
                return None
            root.wait_for_load_state("domcontentloaded", timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        log.debug("no se halló el iframe del campo (%s)", type(exc).__name__)
        return None
    return root


def _marco_curado(page: Any, spec: Any, fs: list[Field], frame_out: Optional[dict], text: str) -> Any:
    """``Config.heal_frame``: el ``Frame`` de un grupo de campos que declaran el mismo ``frame``, curándolo si el iframe
    cambió de id (:func:`talos.framefp.resolve_frame`). ``probe``: ¿algún campo del grupo resuelve dentro de ese frame
    (por su selector, su huella o su ``row_selector``)? Deja en ``frame_out[campo]`` lo aprendido (iframe curado, huellas
    y curaciones nuevas) para que el runner lo guarde. None si no se halla (RN-02: los campos quedan en None)."""
    healed = next((f.frame_healed for f in fs if f.frame_healed), None)
    fps = next((f.frame_fp for f in fs if f.frame_fp), None)

    def probe(fr) -> bool:
        for f in fs:
            if f.row_selector and fr.locator(f.row_selector).count() > 0:
                return True
            if f.selector and _read_selector(fr, f.selector, many=f.many, attr=f.attr) not in (None, "", []):
                return True
            if f.fingerprint and not f.many and structfp.field_pick(fr, f.fingerprint, f.attr):
                return True
        return False

    res = framefp.resolve_frame(page, spec, healed=healed, fps=fps, probe=probe, text=text)
    if not res.found:
        return None
    if frame_out is not None:
        n = 1 if isinstance(spec, str) else len(spec)
        info = {"healed": res.spec(spec) if res.changed else None, "fps": framefp.merged_fps(fps, res, n),
                "names": [f.name for f in fs],
                "events": [{"level": k, "old": lv.old, "new": lv.sel, "via": lv.via, "score": lv.score,
                            "margin": lv.margin} for k, lv in enumerate(res.levels) if lv.how == "healed"]}
        for f in fs:
            frame_out[f.name] = info
    return res.frame


def _por_marcos(page: Any, fields: list[Field], model: Optional[ExtractionModel], kw: dict) -> tuple[dict, dict, dict]:
    """Reparte los campos según su ``frame``: los del documento principal y los de cada iframe se extraen por separado
    (la escalera entera —selector, pares clave-valor, LLM— lee dentro del frame correspondiente)."""
    kw = dict(kw)
    heal_frame = kw.pop("heal_frame", False)
    frame_out = kw.pop("frame_out", None)
    frame_text = kw.pop("frame_text", "plain")
    values: dict[str, Any] = {}
    selectors: dict[str, str] = {}
    provenance: dict[str, str] = {}
    grupos: dict[str, tuple] = {"": (None, [])}
    for f in fields:
        k = json.dumps(f.frame, sort_keys=True) if f.frame else ""
        grupos.setdefault(k, (f.frame, []))[1].append(f)
    for spec, fs in grupos.values():
        if not fs:
            continue
        if not spec:
            root = page
        elif heal_frame:
            root = _marco_curado(page, spec, fs, frame_out, frame_text)
        else:
            root = _frame_of(page, spec)
        if root is None:
            for f in fs:
                values[f.name], provenance[f.name] = None, "marco_no_hallado"
            continue
        v, s, p = extract_fields(root, [dataclasses.replace(f, frame=None) for f in fs] if spec else fs, model, **kw)
        values.update(v)
        selectors.update(s)
        provenance.update(p)
    return ({f.name: values.get(f.name) for f in fields}, selectors, provenance)


def _huella_campo(page: Any, f: Field, selector: Optional[str], heal_fp: bool, fp_text: str, fp_out: Optional[dict],
                  refrescar: bool = False) -> None:
    """``heal_fingerprint``: aprende la huella del nodo que lee ``selector`` (solo campos escalares). Si el campo ya
    traía una, solo se refresca (``refrescar``) cuando el selector se acaba de re-aprender por otra vía."""
    if not (heal_fp and fp_out is not None and selector) or f.many or f.is_group:
        return
    if f.fingerprint and not refrescar:
        return
    fp = structfp.field_fingerprint(page, selector, f.attr, fp_text)
    if fp:
        fp_out[f.name] = fp


def _huella_lista(page: Any, f: Field, fp_lists: bool, fp_text: str, fp_out: Optional[dict]) -> None:
    """``heal_fingerprint_lists``: aprende la huella de la lista (``many``) o del grupo que acaba de leer su selector."""
    if not (fp_lists and fp_out is not None) or f.fingerprint:
        return
    subs = [(x.name, x.selector, x.attr) for x in f.item_fields] if f.is_group else None
    fp = listfp.list_fingerprint(page, f.selector, f.attr, f.row_selector if f.is_group else None, subs, fp_text)
    if fp:
        fp_out[f.name] = fp


def _tomados(values: dict) -> set:
    """Los textos que ya leyeron los demás campos (escalares, listas y grupos): «un nodo, un campo»."""
    out: set = set()
    for x in values.values():
        if isinstance(x, str):
            out.add(x)
        elif isinstance(x, list):
            out.update(listfp._planos(x))
    return out


def _curar_lista(page: Any, f: Field, values: dict, fp_events: Optional[list]) -> Any:
    """``heal_fingerprint_lists``: la lista o el grupo del campo por su huella, o None (se abstiene)."""
    if not listfp.es_de_lista(f.fingerprint) or bool(f.fingerprint.get("group")) != bool(f.is_group):
        return None
    hit = listfp.list_pick(page, f.fingerprint, f.attr, _tomados({k: v for k, v in values.items() if k != f.name}))
    if not hit:
        return None
    v = hit["value"]
    if f.is_group:
        v = [{x.name: row.get(x.name) for x in f.item_fields} for row in v]
    if fp_events is not None:
        fp_events.append({"field": f.name, "source": "fingerprint", "kind": "group" if f.is_group else "list",
                          "score": hit["score"], "margin": hit["margin"], "items": hit["n"]})
    return v


# --- Orquestación de la escalera -------------------------------------------------------------------
def extract_fields(page: Page, fields: list[Field], model: Optional[ExtractionModel] = None, *,
                   learn_structural: bool = False, ground_llm: bool = True,
                   ground_llm_evidence: bool = False, llm_compact_schema: bool = True,
                   heal_fp: bool = False, fp_text: str = "plain",
                   fp_out: Optional[dict] = None, heal_frame: bool = False, frame_out: Optional[dict] = None,
                   frame_text: str = "plain", fp_lists: bool = False,
                   fp_events: Optional[list] = None, kv_ambiguous_none: bool = True,
                   label_strict: bool = True, kv_short_keys_none: bool = True) -> tuple[dict, dict, dict]:
    """Extrae el esquema subiendo la escalera solo lo necesario.

    Devuelve ``(valores, selectores, procedencia)``:
      - ``valores``     = ``{campo: valor|None}`` (RN-02: no hallado → None).
      - ``selectores``  = ``{campo: selector}`` resueltos por selector (peldaño 1), por TABLA (peldaño 2) o
                          APRENDIDOS tras el LLM → el runner los cachea ("aprende una vez, corre gratis").
      - ``procedencia`` = ``{campo: 'cached'|'group'|'kv'|'llm'|'vision'}`` (observabilidad de costo:
                          cuántos y en qué peldaño se resolvió cada campo). Un valor del LLM que NO aparece en el
                          texto visible queda en ``None`` con ``'llm_rechazado:no_en_texto_visible'``.

    ``ground_llm`` (por defecto activo; RN-02): el peldaño LLM solo acepta valores anclados en el texto visible
    (normalizado: sin tildes/mayúsculas, números por sus dígitos). ``Field.derived=True`` lo exime por campo
    (resumen, clasificación); ``ground_llm=False`` (``Config.ground_llm``) lo apaga entero.

    ``ground_llm_evidence`` (``Config.ground_llm_evidence``, opt-in): el LLM devuelve por campo valor + cita
    literal y el valor solo entra si la cita está en el texto visible, contiene el valor y, en ella o en su línea,
    aparece la etiqueta o un término de la descripción del campo (motivo en la procedencia, p. ej.
    ``'llm_rechazado:evidencia_sin_etiqueta'``). Apagado = como antes.

    ``llm_compact_schema`` (por defecto activo; ``Config.llm_compact_schema``): el cliente LLM manda el schema en forma
    COMPACTA (menos tokens de entrada); ``False`` = el JSON-schema completo de Pydantic de antes.

    ``heal_fp`` (``Config.heal_fingerprint``; apagado = como antes): un campo escalar que se lee con éxito por su selector
    aprende la huella estructural de su nodo (``fp_out[campo]``; el llamador la guarda en ``Field.fingerprint``), y si el
    selector deja de dar valor y los pares clave-valor tampoco, el campo se busca por esa huella (umbral y margen de
    :mod:`talos.structfp`; sin ganadora clara, o con dos candidatas que den datos distintos, se abstiene). Procedencia
    ``'fingerprint'``. El selector hallado así NO se devuelve en ``selectores`` (no se cachea una adivinanza: cada corrida
    vuelve a puntuar). ``fp_text``: ``Config.heal_fingerprint_text`` para la etiqueta. Los campos de lista (``many``) y los
    grupos solo llevan huella con ``fp_lists`` (``Config.heal_fingerprint_lists``, encendido por defecto en el runner; ver
    :mod:`talos.listfp`): la del contenedor común y la ruta de los ítems; sin ganadora clara se abstiene, y lo curado se
    anota en ``fp_events``.
    ``label_strict`` (``Config.heal_label_strict``, encendido): la huella de un campo no toma una candidata cuya etiqueta
    difiere de la guardada en una palabra que las distingue («Fecha de fin» por «Fecha de inicio»); ``False`` = como antes.
    ``Field.frame``: los campos de un iframe se extraen DENTRO de ese frame.

    ``heal_frame`` (``Config.heal_frame``, encendido por defecto en el runner; apagado = como antes): si el ``<iframe>``
    de ``Field.frame`` cambió de id, se cura (:mod:`talos.framefp`: por la huella del iframe, o el único donde el campo
    resuelve, o el único que hay; si no, el campo queda en None). Lo aprendido (iframe curado, huellas, curaciones) se deja en ``frame_out[campo]``.
    """
    if any(f.frame for f in fields):
        return _por_marcos(page, fields, model, dict(
            learn_structural=learn_structural, ground_llm=ground_llm, ground_llm_evidence=ground_llm_evidence,
            llm_compact_schema=llm_compact_schema, heal_fp=heal_fp, fp_text=fp_text, fp_out=fp_out,
            heal_frame=heal_frame, frame_out=frame_out, frame_text=frame_text, fp_lists=fp_lists,
            fp_events=fp_events, kv_ambiguous_none=kv_ambiguous_none, label_strict=label_strict,
            kv_short_keys_none=kv_short_keys_none))
    values: dict[str, Any] = {}
    selectors: dict[str, str] = {}
    provenance: dict[str, str] = {}
    pending: list[Field] = []
    grupos_sin_dato: list[Field] = []

    # Peldaño 1: selector cacheado (grupos aparte).
    for f in fields:
        if f.is_group:
            values[f.name] = _extract_group(page, f)
            provenance[f.name] = "group"
            if values[f.name]:
                _huella_lista(page, f, heal_fp and fp_lists, fp_text, fp_out)
            elif heal_fp and fp_lists:
                grupos_sin_dato.append(f)
            continue
        if f.selector:
            v = _read_selector(page, f.selector, many=f.many, attr=f.attr)
            if v not in (None, "", []):
                values[f.name] = v
                selectors[f.name] = f.selector
                provenance[f.name] = "cached"
                if f.many:
                    _huella_lista(page, f, heal_fp and fp_lists, fp_text, fp_out)
                else:
                    _huella_campo(page, f, f.selector, heal_fp, fp_text, fp_out)
                continue
        values[f.name] = None
        pending.append(f)

    # Peldaño 2: pares CLAVE-VALOR en CUALQUIER layout (tabla / dl / div-grid), determinista, sin LLM — solo
    # escalares de texto. Aprende un selector anclado a texto para no re-escanear la próxima corrida.
    if pending:
        pairs = extract_kv(page)
        if pairs:
            still: list[Field] = []
            for f in pending:
                if f.many or f.attr:
                    still.append(f)
                    continue
                v = _match_pairs(pairs, f, kv_ambiguous_none, kv_short_keys_none)
                if v not in (None, "", []):
                    values[f.name] = v
                    provenance[f.name] = "kv"
                    sel = _learn_selector(page, v, structural=learn_structural) if isinstance(v, str) else None
                    if sel:
                        selectors[f.name] = sel
                        _huella_campo(page, f, sel, heal_fp, fp_text, fp_out, refrescar=True)
                else:
                    still.append(f)
            pending = still

    # Peldaño 2b (``heal_fingerprint``): el selector cacheado y los pares clave-valor no dieron el dato, y el campo trae
    # la huella de su nodo -> se busca por ella. Va DESPUÉS del clave-valor (que ancla en la etiqueta, evidencia más
    # fuerte) y ANTES del LLM; sin ganadora clara el campo sigue su camino y, si nadie lo halla, queda en None.
    if heal_fp and pending:
        still = []
        for f in pending:
            tomados = _tomados(values)                      # lo que ya leyeron los demás campos (también listas y grupos)
            if f.many and fp_lists:
                v = _curar_lista(page, f, values, fp_events)
                if v:
                    values[f.name] = v
                    provenance[f.name] = "fingerprint"
                else:
                    still.append(f)
                continue
            hit = structfp.field_pick(page, f.fingerprint, f.attr, tomados, label_strict) if (f.fingerprint and not f.many) else None
            v = (hit["value"].strip() or None) if hit else None
            if v is not None:
                values[f.name] = v
                provenance[f.name] = "fingerprint"
            else:
                still.append(f)
        pending = still

    # Los grupos cuyo selector no dio filas se buscan por la huella del grupo (``heal_fingerprint_lists``); van aquí para
    # saber ya lo que leyeron los demás campos.
    for f in grupos_sin_dato:
        v = _curar_lista(page, f, values, fp_events)
        if v:
            values[f.name] = v
            provenance[f.name] = "fingerprint"

    # Peldaño 3: schema-LLM (+ aprende selector).
    if pending and model is not None:
        cites: dict = {}
        if ground_llm_evidence:
            llm, cites = _extract_llm_evidence(page, pending, model, compact_schema=llm_compact_schema)
        else:
            llm = _extract_llm(page, pending, model, compact_schema=llm_compact_schema)
        rejected: dict = {}
        if ground_llm and llm:                           # RN-02: lo que el LLM inventó (no está en la página) no entra
            llm, rejected = _ground_llm_values(page, pending, llm)
        if ground_llm_evidence and llm:                  # además, cada valor debe traer una cita que lo respalde
            llm, rej2 = _check_evidence(page, pending, llm, cites)
            rejected = {**rej2, **rejected}
        still = []
        for f in pending:
            v = llm.get(f.name)
            if f.name in rejected:
                provenance[f.name] = rejected[f.name]    # motivo visible; la visión aún puede intentarlo
            if v not in (None, "", []):
                values[f.name] = v
                provenance[f.name] = "llm"
                if not f.many and not f.attr and isinstance(v, str):
                    sel = _learn_selector(page, v, structural=learn_structural)
                    if sel:
                        selectors[f.name] = sel
                        _huella_campo(page, f, sel, heal_fp, fp_text, fp_out, refrescar=True)
            else:
                still.append(f)
        pending = still

    # Peldaño 4: visión (último recurso) — escalares que nadie pudo leer del DOM, si el modelo puede VER.
    # CAP de presupuesto: la visión es cara y re-fotografía la página por campo → limitar el gasto. Y CADA
    # llamada va envuelta: la visión JAMÁS debe tumbar la extracción entera (los obligatorios ya resueltos).
    if pending and model is not None and (getattr(model, "read_field", None) is not None
                                  or getattr(model, "read_captcha", None) is not None):
        budget = _VISION_BUDGET
        for f in pending:
            if budget <= 0:
                break
            if f.many or f.attr:
                continue
            try:
                v = vision_read(page, f.description or f.name, model)
            except Exception as exc:  # noqa: BLE001
                log.debug("vision_read('%s') falló: %s", f.name, str(exc)[:100])
                continue
            budget -= 1
            if v not in (None, "", []):
                values[f.name] = v
                provenance[f.name] = "vision"

    return values, selectors, provenance


_VISION_BUDGET = 3      # máx. llamadas de visión por extracción (la visión es el peldaño más caro)


def ocr_extract(data: bytes, fields: list[Field], model, ocr, llm_compact_schema: bool = True) -> dict:
    """Peldaño OCR/PDF: cuando el DATO llega en un PDF o imagen (no en el DOM — el caso de los portales
    que entregan certificados en PDF), OCR-ea los ``data`` (bytes) a texto y extrae por schema-LLM.

    ``ocr`` es el SEAM: un objeto con ``to_text(bytes) -> str`` (o un callable ``ocr(bytes) -> str``). Quien
    integra lo inyecta (p. ej. LegereOCR). Núcleo PURO (sin navegador): testeable con fakes. {} si
    falta algo o falla — nunca inventa (RN-02). ``llm_compact_schema`` (``Config.llm_compact_schema``, por defecto
    activo): el cliente LLM manda el schema compacto, igual que ``extract_fields``."""
    if not data or model is None or ocr is None or not fields:
        return {}
    try:
        to_text = ocr.to_text if hasattr(ocr, "to_text") else ocr
        text = to_text(data)
    except Exception as exc:  # noqa: BLE001
        log.warning("OCR falló: %s", str(exc)[:120])
        return {}
    if not text or not isinstance(text, str):
        return {}
    try:
        Model, alias = _build_model(fields)
        _mark_compact(Model, llm_compact_schema)
        obj = model.extract(
            text, Model,
            "Extrae SOLO lo que aparezca en el TEXTO OCR. Si un dato no está, deja null. NO inventes.")
        return {orig: getattr(obj, safe, None) for safe, orig in alias.items()}
    except Exception as exc:  # noqa: BLE001
        log.warning("extracción OCR→schema-LLM falló: %s", str(exc)[:120])
        return {}


def vision_read(page: Page, prompt: str, model) -> Optional[str]:
    """Peldaño 4 (último recurso): un modelo de VISIÓN lee la página desde un screenshot recortado al
    contenido principal. Para páginas donde el dato no está en el DOM (canvas, imágenes). None si el modelo
    no sabe ver. Usa ``read_field(image, descripción)`` (no altera el texto); si el modelo no lo implementa,
    cae a ``read_captcha(image, hint)`` (que es de captcha: puede quitar espacios)."""
    read = getattr(model, "read_field", None) or getattr(model, "read_captcha", None)
    if read is None:
        return None
    try:
        main = page.locator("main")
        target = main.first if main.count() > 0 else page
        png = target.screenshot()
        out = read(png, prompt)
        return (out or "").strip() or None
    except Exception as exc:  # noqa: BLE001
        log.warning("vision_read falló: %s", str(exc)[:160])
        return None
