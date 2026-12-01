"""Huella de un campo de LISTA (``many``) o de un GRUPO (filas con subcampos): ``Config.heal_fingerprint_lists``.

La huella por campo de :mod:`talos.structfp` describe UN nodo. Una lista es otra cosa: es un conjunto de nodos hermanos
bajo un contenedor común (la tabla, la ``<ul>``), y lo que la identifica no es ninguno de ellos sino el contenedor y la
forma en que los ítems cuelgan de él. Por eso la huella de lista guarda:

* la huella del CONTENEDOR (la huella de ``structfp``: tag, clases, ancestros...) con, como etiqueta, el
  encabezado/pie que lo antecede (``<caption>``, ``<h1-6>``, ``aria-label``) y nunca su contenido;
* la ruta relativa de tags del contenedor al ítem (``["tbody", "tr", "td"]``);
* si el ítem es una celda de tabla, su columna y el texto de su encabezado ``<th>`` (modo de texto de
  ``heal_fingerprint_text``): así, con las columnas permutadas se lee la del encabezado correcto o se abstiene;
* las clases comunes de los ítems y cuántos se vieron (``n``, solo informativo: el conteo cambia legítimamente);
* para un grupo, además, la ruta de cada subcampo dentro de la fila y su encabezado.

Nunca guarda valores leídos. Al curar se puntúan los contenedores candidatos con el mismo umbral y margen que los
campos escalares y se abstiene (RN-02) si: dos contenedores parecidos no se distinguen, el mejor contenedor está
vacío (lista vacía legítima: no se toma la de otra), el encabezado ya no aparece, o algún ítem ya lo lee otro campo.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from .structfp import MIN_MARGIN, MIN_SCORE, _FP_FN, _clean, _ratio, _text_mode, _wh, _words, score

log = logging.getLogger("talos.listfp")

_TOP = 6          # contenedores candidatos que se leen (los de mejor puntaje)

_LIB = r"""
const t = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 40);
const gen = s => !s || /ctl00|_ctl\d\d|\d{4,}|^:r/.test(s);
const tag = e => e.tagName.toLowerCase();
const clsOf = el => ((el.getAttribute('class') || '').split(/\s+/)).filter(c => c.length > 1 && c.length < 30 && !gen(c)).sort().slice(0, 4);
const val = (el, attr) => attr ? (el.getAttribute(attr) || '').trim()
  : (el.innerText === undefined ? (el.textContent || '') : el.innerText).trim();
const visible = el => {
  if (el.checkVisibility && !el.checkVisibility()) return false;
  const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0;
};
const idx = e => e.parentElement ? [...e.parentElement.children].indexOf(e) : 0;
const ok = s => /\d{3,}/.test(s) ? '' : s;
const jacc = (a, b) => { const A = new Set(a), B = new Set(b); const u = new Set([...A, ...B]);
  if (!u.size) return 1; let n = 0; for (const x of A) if (B.has(x)) n++; return n / u.size; };
const headsOf = cont => {
  const tb = cont.closest('table') || cont.querySelector('table');
  if (!tb) return [];
  let ths = [...tb.querySelectorAll('thead th')].filter(h => h.closest('table') === tb);
  if (!ths.length) {
    const r = [...tb.querySelectorAll('tr')].find(r => r.closest('table') === tb);
    if (r && r.children.length && [...r.children].every(c => c.tagName === 'TH')) ths = [...r.children];
  }
  return ths.map(h => t(h.innerText));
};
const label = el => {
  const a = el.getAttribute('aria-label'); if (a) return ok(t(a));
  const tb = el.tagName === 'TABLE' ? el : el.closest('table');
  if (tb && tb.caption) return ok(t(tb.caption.innerText));
  let n = el;
  for (let k = 0; k < 3 && n && n.parentElement; k++, n = n.parentElement) {
    let p = n.previousElementSibling, j = 0;
    while (p && j < 3) { if (/^(H[1-6]|LEGEND|CAPTION)$/.test(p.tagName)) return ok(t(p.innerText)); p = p.previousElementSibling; j++; }
  }
  return '';
};
const fpOf = el => { const f = (""" + _FP_FN + r""")(el, 0, 1, [el]); f.txt = label(el); return f; };
const pathTo = (e, c) => { const p = []; for (let n = e; n && n !== c; n = n.parentElement) p.unshift(tag(n)); return p; };
"""

# Aprende: ``els`` = los ítems (o filas) que lee el selector del campo.
_LEARN_JS = "(els, arg) => {" + _LIB + r"""
  const group = !!arg.group;
  const items = els.filter(e => visible(e) && (group || val(e, arg.attr)));
  if (!items.length) return null;
  let cont = items[0].parentElement;
  while (cont && !items.every(e => cont.contains(e))) cont = cont.parentElement;
  if (!cont || cont === document.documentElement || cont === document.body) return null;
  const rels = items.map(e => pathTo(e, cont).join('>'));
  if (!rels.every(r => r === rels[0])) return null;              // ítems a distinta profundidad: no hay ruta única
  let rel = pathTo(items[0], cont), up = 0;
  while (up < 3 && cont.parentElement && cont.parentElement !== document.body && cont.parentElement !== document.documentElement
         && (/^(tbody|thead|tfoot)$/.test(tag(cont)) || !(clsOf(cont).length || label(cont)))) {
    rel.unshift(tag(cont)); cont = cont.parentElement; up++;
  }
  const first = items[0], ix = items.map(idx);
  let col = null, th = '';
  if (/^(TD|TH)$/.test(first.tagName)) { if (ix.every(i => i === ix[0])) col = ix[0] + 1; }
  else if (items.length >= 2 && ix.every(i => i === ix[0]) && first.parentElement.children.length > 1) col = ix[0] + 1;
  if (col && /^(TD|TH)$/.test(first.tagName)) th = ok(headsOf(cont)[col - 1] || '');
  let cls = clsOf(first);
  for (const e of items) { const c = new Set(clsOf(e)); cls = cls.filter(x => c.has(x)); }
  const out = {cont: fpOf(cont), rel, col, th, cls, n: items.length};
  if (group) {
    out.subs = {};
    const heads = headsOf(cont);
    for (const s of arg.subs) {
      let el = null, row = null;
      for (const r of items) { try { el = s.selector ? r.querySelector(s.selector) : null; } catch (e) { el = null; } if (el) { row = r; break; } }
      if (!el || el === row) continue;
      const lv = []; for (let n = el; n && n !== row; n = n.parentElement) lv.unshift([tag(n), idx(n)]);
      out.subs[s.name] = {lv, cls: clsOf(el), th: /^(TD|TH)$/.test(lv[0][0].toUpperCase()) ? ok(heads[lv[0][1]] || '') : ''};
    }
  }
  return out;
}"""

# Candidatos a contenedor (misma etiqueta que el aprendido) con su huella y los encabezados de su tabla.
_SCAN_JS = "(arg) => {" + _LIB + r"""
  const cands = [];
  const walk = r => {
    for (const e of r.querySelectorAll(arg.tag)) cands.push(e);
    for (const e of r.querySelectorAll('*')) if (e.shadowRoot) walk(e.shadowRoot);
  };
  walk(document);
  return cands.slice(0, 400).map((e, i) => ({i, fp: fpOf(e), heads: headsOf(e)}));
}"""

# Lee los ítems (o las filas) de los contenedores elegidos, con la columna ya resuelta por encabezado.
_READ_JS = "(arg) => {" + _LIB + r"""
  const cands = [];
  const walk = r => {
    for (const e of r.querySelectorAll(arg.tag)) cands.push(e);
    for (const e of r.querySelectorAll('*')) if (e.shadowRoot) walk(e.shadowRoot);
  };
  walk(document);
  const p = arg.p;
  const sub = (row, s, col) => {
    let n = row;
    for (let k = 0; k < s.lv.length; k++) {
      const [tg, i] = s.lv[k], ch = [...n.children], j = (k === 0 && col != null) ? col - 1 : i;
      n = ch[j];
      if (!n || tag(n) !== tg) { n = null; break; }
    }
    if (!n && s.cls.length) {
      const tg = s.lv[s.lv.length - 1][0];
      const c = [...row.querySelectorAll(tg)].filter(e => jacc(clsOf(e), s.cls) >= 0.5);
      n = c.length === 1 ? c[0] : null;
    }
    if (!n || !visible(n)) return null;
    return val(n, s.attr) || null;
  };
  const leer = (cont, col, subcols) => {
    let nodes = [cont];
    p.rel.forEach((tg, k) => {
      const ult = k === p.rel.length - 1;
      nodes = nodes.flatMap(n => [...n.children].filter((e, i) => tag(e) === tg && (!ult || col == null || i === col - 1)));
    });
    if (!nodes.length && p.rel.length) {
      const tg = p.rel[p.rel.length - 1];
      nodes = [...cont.querySelectorAll(tg)].filter(e => (col == null || idx(e) === col - 1)
                                                      && (!p.cls.length || jacc(clsOf(e), p.cls) >= 0.5));
    }
    nodes = nodes.filter(visible);
    if (!p.group) return nodes.map(e => val(e, p.attr)).filter(v => v);
    return nodes.map(row => { const d = {}; for (const s of p.subs) d[s.name] = sub(row, s, subcols[s.name]); return d; })
                .filter(d => Object.values(d).some(v => v !== null));
  };
  const mejor = cands[arg.best];
  return arg.picks.map(k => {
    const c = cands[k.i];
    // anidado con el mejor (dentro de él o que lo contiene): no es OTRO contenedor parecido, es parte del mismo
    return {i: k.i, vals: c ? leer(c, k.col, k.subcols) : [], anid: !!(c && mejor && c !== mejor && (mejor.contains(c) || c.contains(mejor)))};
  });
}"""


def _th_guardado(th: str, text: str) -> dict:
    """Aplica ``heal_fingerprint_text`` al encabezado de columna (igual que a la etiqueta de la huella)."""
    if not th:
        return {}
    if text == "plain":
        return {"th": th}
    if text == "hashed":
        hs = sorted({_wh(w) for w in _words(th)})
        return {"thh": hs} if hs else {}
    return {}


def list_fingerprint(root, selector: Optional[str], attr: Optional[str] = None, row_selector: Optional[str] = None,
                     subs: Optional[list] = None, text: str = "plain") -> Optional[dict]:
    """Huella de la lista que lee ``selector`` (campo ``many``) o de las filas de ``row_selector`` (grupo; ``subs`` =
    ``[(nombre, selector, attr)]`` de sus subcampos). ``root`` = Page o Frame. None si no hay ítems visibles, si cuelgan de
    rutas distintas o si falla. Sin valores."""
    group = bool(row_selector)
    sel = row_selector if group else selector
    if not sel:
        return None
    arg = {"attr": attr or None, "group": group,
           "subs": [{"name": n, "selector": s, "attr": a} for n, s, a in (subs or [])]}
    try:
        raw = root.locator(sel).evaluate_all(_LEARN_JS, arg)
    except Exception as exc:  # noqa: BLE001
        log.debug("no se pudo tomar la huella de la lista (%s)", type(exc).__name__)
        return None
    if not isinstance(raw, dict) or not raw.get("rel"):
        return None
    cont = _clean(_text_mode(raw["cont"], text))
    if not cont:
        return None
    fp: dict = {"kind": "list", "cont": cont, "rel": raw["rel"], "n": int(raw.get("n") or 0)}
    if raw.get("col"):
        fp["col"] = int(raw["col"])
    fp.update(_th_guardado(raw.get("th") or "", text))
    if raw.get("cls"):
        fp["cls"] = raw["cls"]
    if group:
        fp["group"] = True
        fp["subs"] = {}
        attrs = {n: a for n, _s, a in (subs or [])}
        for name, s in (raw.get("subs") or {}).items():
            e = {"lv": s["lv"], **_th_guardado(s.get("th") or "", text)}
            if attrs.get(name):
                e["attr"] = attrs[name]
            if s.get("cls"):
                e["cls"] = s["cls"]
            fp["subs"][name] = e
        if not fp["subs"]:
            return None
    return fp


def es_de_lista(fp: Any) -> bool:
    return isinstance(fp, dict) and fp.get("kind") == "list"


def _col_de(heads: list, e: dict) -> tuple:
    """(requiere_encabezado, columna 1-based o None) del encabezado guardado en ``e`` (``th`` o ``thh``) dentro de ``heads``.
    La columna es la del encabezado que mejor casa, solo si casa claro y no hay otro casi igual."""
    th, thh = e.get("th"), e.get("thh")
    if not (th or thh):
        return False, None
    if th:
        sc = [_ratio(th, h) for h in heads]
        umbral = 0.8
    else:
        ha = set(thh)
        sc = []
        for h in heads:
            hb = {_wh(w) for w in _words(h)}
            sc.append(len(ha & hb) / len(ha | hb) if (ha or hb) else 0.0)
        umbral = 0.5
    if not sc:
        return True, None
    orden = sorted(range(len(sc)), key=lambda k: -sc[k])
    mejor = sc[orden[0]]
    if mejor < umbral or (len(orden) > 1 and mejor - sc[orden[1]] < 0.1):
        return True, None
    return True, orden[0] + 1


def _planos(vals: Any) -> list:
    """Todos los textos de un valor leído (para el 'un nodo, un campo')."""
    out: list = []
    for v in vals or []:
        if isinstance(v, dict):
            out.extend(x for x in v.values() if isinstance(x, str))
        elif isinstance(v, str):
            out.append(v)
    return out


def list_pick(root, fp: dict, attr: Optional[str] = None, taken: Any = ()) -> Optional[dict]:
    """Lee la lista por su huella: ``{value, score, margin}`` (``value`` = lista de textos, o lista de registros si es un
    grupo) o None (RN-02). Ver el docstring del módulo para cuándo se abstiene."""
    cont = fp.get("cont") or {}
    if not es_de_lista(fp) or not cont.get("tag") or not (cont.get("cls") or cont.get("txt") or cont.get("txth")):
        return None        # sin rasgos propios (ni clases ni etiqueta) el contenedor no se distingue de cualquier otro
    group = bool(fp.get("group"))
    try:
        cands = root.evaluate(_SCAN_JS, {"tag": cont["tag"]})
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(cands, list):
        return None
    sc = sorted(((score(cont, c["fp"]), c) for c in cands if isinstance(c, dict) and isinstance(c.get("fp"), dict)),
                key=lambda x: -x[0])
    sc = [(s, c) for s, c in sc if s >= MIN_SCORE][:_TOP]
    if not sc:
        return None
    picks, estado = [], {}
    for _s, c in sc:
        req, col = _col_de(c.get("heads") or [], fp)
        subcols, bad = {}, False
        for name, e in (fp.get("subs") or {}).items():
            r2, c2 = _col_de(c.get("heads") or [], e)
            if r2 and c2 is None:
                bad = True
            subcols[name] = c2
        if (req and col is None) or bad:
            estado[c["i"]] = "sin_encabezado"
            continue
        picks.append({"i": c["i"], "col": col if req else fp.get("col"), "subcols": subcols})
    vals_de: dict = {}
    anidados: set = set()
    if picks:
        p = {"rel": fp.get("rel") or [], "cls": fp.get("cls") or [], "group": group, "attr": attr or None,
             "subs": [{"name": n, **e} for n, e in (fp.get("subs") or {}).items()]}
        try:
            reads = root.evaluate(_READ_JS, {"tag": cont["tag"], "picks": picks, "p": p, "best": sc[0][1]["i"]})
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(reads, list):
            return None
        vals_de = {r["i"]: r["vals"] for r in reads if isinstance(r, dict)}
        anidados = {r["i"] for r in reads if isinstance(r, dict) and r.get("anid")}
    # cada contenedor parecido cuenta (también el vacío o el que perdió su encabezado): el mejor puntaje manda y, si está
    # vacío, la lista está vacía de verdad; si otro con OTRO resultado lo alcanza de cerca, no se puede elegir.
    filas = [(s, c["i"], vals_de.get(c["i"])) for s, c in sc if c["i"] not in anidados]
    s0, i0, v0 = filas[0]
    if not v0:
        return None
    rival = next((s for s, i, v in filas[1:] if json.dumps(v, sort_keys=True) != json.dumps(v0, sort_keys=True)), None)
    margin = s0 - rival if rival is not None else 1.0
    if margin < MIN_MARGIN:
        return None
    if any(x in taken for x in _planos(v0)):
        return None
    return {"value": v0, "score": round(s0, 3), "margin": round(margin, 3), "n": len(v0)}

