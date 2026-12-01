"""Banco de mutaciones del DOM: ¿qué % de pasos sobrevive a cada tipo de cambio, con y sin healing?

Mide SOLO la LOCALIZACIÓN del elemento (el núcleo de la autorreparación), sobre una página sintética local
(``page.set_content``, sin red). Para cada mutación y cada estrategia se resuelven 7 objetivos (5 campos, 1 botón,
1 enlace) y se clasifica cada resultado por la verdad de terreno ``data-gt``:

    ok     = encontró el elemento correcto
    wrong  = actuaría sobre OTRO elemento (el caso peligroso: RN-02)
    none   = se abstiene / no encuentra

Estrategias:
    pw_css      selector grabado en la 1ª corrida (#id, estricto: count==1), sin healing (lo que deja un script plano)
    pw_sem      get_by_label / get_by_role por el texto original, estricto (count==1) — estilo Playwright codegen
    talos_strict igual que talos pero con strict_locators=True (ambiguo -> se abstiene; firma con veto de etiqueta)
    talos       talos.healing.resolve_selector SIN modelo (cached+firma -> semántico) + el fallback L.field/L.button
                que usa runner._act. Es el comportamiento real de Talos sin LLM.
    talos_fp    igual que talos con Config.heal_fingerprint: huella estructural guardada en la 1ª corrida + búsqueda en
                iframes hijos si el paso no declara frame (talos.structfp). talos_fp_strict = con strict_locators.
    talos_orac_deep  oráculo con Config.heal_deep_enum (enumeración profunda: Shadow DOM, FrameLocator, sin atributos).
    talos_lex   igual, con un "modelo" léxico (difflib sobre el nombre) — cota inferior de un LLM débil. SIMULADO.
    talos_llm_ver (opcional, ``--llm-url --verify-heal``) igual con ``Config.verify_llm_heal``, sobre las mismas
                respuestas del LLM (memoizadas): ok/mal/abstiene frente a talos_llm.
    talos_llm   (opcional, ``--llm-url``) igual, con un LLM REAL local por un endpoint OpenAI-compatible
                (ver docs/DISENO.md). Es la única columna NO simulada.
    talos_orac  igual, con un modelo ORÁCULO que elige siempre bien de la lista enumerada — TECHO de la enumeración
                (mide cuántos elementos ni siquiera llegan a la lista). SIMULADO.
    heal_like   aproximación de Healenium: huella (tag/id/name/clases/texto + ruta de ancestros) y, si el selector
                grabado falla, mejor candidato por similitud ponderada + LCS de la ruta, umbral 0.6. Reimplementación
                propia desde la descripción pública, NO el código de Healenium.
    similo_like ponderación de atributos al estilo Similo (Nass et al. 2022) con umbral y margen. Hipótesis de
                brecha: no existe en Talos.

Uso: PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/mutaciones.py [--json salida.json]
     [--llm-url http://127.0.0.1:11500/v1 --llm-model talos-qwen]   (añade la columna talos_llm)
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import time
import unicodedata

from playwright.sync_api import sync_playwright

from talos import locators as L
from talos import structfp
from talos.healing import _Choice, HealedLocator, interactive_elements, resolve_selector, resolve_selector_discover

BASE = """<!doctype html><html lang="es"><body>
<header><form id="buscador" class="search"><input id="q" name="q" type="search" placeholder="Buscar en el sitio">
<button id="btnq" type="submit" class="btn">Buscar</button></form></header>
<main><form id="consulta" class="form-wrap" onsubmit="return false">
<div class="row"><label for="cedula">Número de documento</label>
 <input class="form-control c-a1" id="cedula" name="documento" placeholder="Ej. 123456" data-gt="documento"></div>
<div class="row"><label for="nombre">Nombre completo</label>
 <input class="form-control c-a2" id="nombre" name="nombre" data-gt="nombre"></div>
<div class="row"><label for="correo">Correo electrónico</label>
 <input class="form-control c-a3" id="correo" name="email" type="email" data-gt="email"></div>
<div class="row"><label for="obs">Observaciones</label>
 <textarea class="form-control c-a4" id="obs" name="observaciones" data-gt="obs"></textarea></div>
<div class="row"><label class="chk"><input type="checkbox" id="terminos" name="terminos" data-gt="terminos"> Acepto los términos</label></div>
<button type="submit" id="btnConsultar" class="btn btn-primary" data-gt="consultar">Consultar</button>
</form><nav><a href="#p2" id="sig" class="next" data-gt="siguiente">Siguiente</a></nav></main></body></html>"""

# (gt, descripción, tipo)
TARGETS = [
    ("documento", "Número de documento", "campo"),
    ("nombre", "Nombre completo", "campo"),
    ("email", "Correo electrónico", "campo"),
    ("obs", "Observaciones", "campo"),
    ("terminos", "Acepto los términos", "campo"),
    ("consultar", "Consultar", "botón"),
    ("siguiente", "Siguiente", "botón"),
]

_RENAME_TXT = {"Número de documento": "Identificación", "Nombre completo": "Nombres y apellidos",
               "Correo electrónico": "E-mail", "Observaciones": "Comentarios",
               "Acepto los términos": "Declaro que leí las condiciones", "Consultar": "Buscar",
               "Siguiente": "Continuar"}
_SMALL_TXT = {"Número de documento": "Nro. de documento", "Nombre completo": "Nombre completo *",
              "Correo electrónico": "Correo electrónico (opcional)", "Observaciones": "Observaciones:",
              "Acepto los términos": "Acepto los términos y condiciones", "Consultar": "Consultar ahora",
              "Siguiente": "Siguiente »"}
_EN_TXT = {"Número de documento": "Document number", "Nombre completo": "Full name",
           "Correo electrónico": "Email address", "Observaciones": "Remarks",
           "Acepto los términos": "I accept the terms", "Consultar": "Search record", "Siguiente": "Next"}

_JS_TEXT = """(m) => {
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const ns = []; while (w.nextNode()) ns.push(w.currentNode);
  for (const n of ns) { const t = n.textContent.trim(); if (m[t]) n.textContent = n.textContent.replace(t, m[t]); }
}"""

_JS = {
    "control (sin cambio)": "() => {}",
    "id renombrado": """() => { document.querySelectorAll('#consulta [id], nav [id]').forEach(e => {
        const o = e.id; e.id = o + '_v2'; document.querySelectorAll('label[for=\"' + o + '\"]').forEach(l => l.htmlFor = o + '_v2'); }); }""",
    "name renombrado": """() => { document.querySelectorAll('#consulta [name]').forEach(e => e.setAttribute('name', e.name + '_x')); }""",
    "id hash + sin name (React/CSS-in-JS)": """() => { let i = 0; document.querySelectorAll('#consulta [id], nav [id]').forEach(e => {
        const o = e.id; const n = ':r' + (i++) + ':'; e.id = n;
        document.querySelectorAll('label[for=\"' + o + '\"]').forEach(l => l.htmlFor = n); e.removeAttribute('name'); }); }""",
    "clases cambiadas": """() => { let i = 0; document.querySelectorAll('[class]').forEach(e => e.className = 'x' + (i++) + ' y'); }""",
    "texto: variación leve": "() => (" + _JS_TEXT + ")(" + json.dumps(_SMALL_TXT, ensure_ascii=False) + ")",
    "texto: renombrado (sinónimo)": "() => (" + _JS_TEXT + ")(" + json.dumps(_RENAME_TXT, ensure_ascii=False) + ")",
    "texto: traducido al inglés": "() => (" + _JS_TEXT + ")(" + json.dumps(_EN_TXT, ensure_ascii=False) + ")",
    "placeholder cambiado": """() => { document.querySelectorAll('[placeholder]').forEach(e => e.placeholder = 'Escriba aquí'); }""",
    "label -> placeholder (sin label)": """() => { document.querySelectorAll('#consulta .row').forEach(r => {
        const l = r.querySelector('label:not(.chk)'); const i = r.querySelector('input,textarea');
        if (l && i) { i.placeholder = l.textContent.trim(); l.remove(); } }); }""",
    "movido (wrappers + reubicado)": """() => { const f = document.getElementById('consulta'); const w = document.createElement('section');
        w.innerHTML = '<div class=\"a\"><div class=\"b\"></div></div>'; w.querySelector('.b').appendChild(f);
        document.body.appendChild(w); document.body.insertBefore(document.querySelector('nav'), document.body.firstChild);
        f.querySelectorAll('.row').forEach(r => { const d = document.createElement('div'); r.replaceWith(d); d.appendChild(r); }); }""",
    "orden invertido": """() => { const f = document.getElementById('consulta'); const rows = [...f.querySelectorAll('.row')].reverse();
        const b = document.querySelector('[data-gt=consultar]'); rows.forEach(r => f.insertBefore(r, b)); }""",
    "señuelo parecido antes": """() => {
        const mk = (sel, fn) => document.querySelectorAll(sel).forEach(fn);
        mk('#consulta .row', r => { const c = r.cloneNode(true); c.querySelectorAll('[data-gt]').forEach(e => e.removeAttribute('data-gt'));
            c.querySelectorAll('[id]').forEach(e => { const o = e.id; e.id = o + '_ac';
              c.querySelectorAll('label[for=\"' + o + '\"]').forEach(l => l.htmlFor = o + '_ac'); });
            c.querySelectorAll('[name]').forEach(e => e.name = e.name + '_ac');
            const l = c.querySelector('label'); if (l) l.append(' del acudiente'); r.parentNode.insertBefore(c, r); });
        const b = document.querySelector('[data-gt=consultar]'); const d = document.createElement('button');
        d.type = 'button'; d.textContent = 'Consultar historial'; b.parentNode.insertBefore(d, b);
        const a = document.querySelector('[data-gt=siguiente]'); const d2 = document.createElement('a'); d2.href = '#ayuda';
        d2.textContent = 'Siguiente página de ayuda'; a.parentNode.insertBefore(d2, a); }""",
    "botón/enlace -> div/span role": """() => { for (const [id, tag] of [['consultar', 'div'], ['siguiente', 'span']]) {
        const e = document.querySelector('[data-gt=' + id + ']'); const n = document.createElement(tag);
        n.setAttribute('role', id === 'siguiente' ? 'link' : 'button'); n.className = e.className; n.id = e.id;
        n.setAttribute('data-gt', e.getAttribute('data-gt')); n.textContent = e.textContent; e.replaceWith(n); } }""",
    "movido a Shadow DOM (open)": """() => { const h = document.createElement('div'); document.body.appendChild(h);
        const s = h.attachShadow({mode: 'open'}); s.appendChild(document.getElementById('consulta')); s.appendChild(document.querySelector('nav')); }""",
    "movido a iframe (srcdoc)": """() => { const f = document.createElement('iframe'); f.id = 'marco';
        f.srcdoc = '<html><body>' + document.getElementById('consulta').outerHTML + document.querySelector('nav').outerHTML + '</body></html>';
        document.getElementById('consulta').remove(); document.querySelector('nav').remove(); document.body.appendChild(f); }""",
    "rediseño combinado (id+texto leve+mover+clases+orden)": "COMBO",
}
_COMBO = ["id renombrado", "texto: variación leve", "movido (wrappers + reubicado)", "clases cambiadas", "orden invertido"]
_JS["ids permutados (reuso de id; name intacto)"] = """() => { const a = document.getElementById('cedula'), b = document.getElementById('nombre');
    a.id = 'tmp'; b.id = 'cedula'; a.id = 'nombre'; document.querySelector('label[for=cedula]').htmlFor = 'x1';
    document.querySelectorAll('label').forEach(l => { if (l.textContent.includes('documento')) l.htmlFor = 'nombre'; else if (l.textContent.includes('Nombre')) l.htmlFor = 'cedula'; }); }"""
_JS["ids Y names permutados (reuso total)"] = """() => { const a = document.getElementById('cedula'), b = document.getElementById('nombre');
    const an = a.name, bn = b.name; a.id = 'tmp'; b.id = 'cedula'; a.id = 'nombre'; a.name = bn; b.name = an;
    document.querySelectorAll('label').forEach(l => { if (l.textContent.includes('documento')) l.htmlFor = 'nombre'; else if (l.textContent.includes('Nombre')) l.htmlFor = 'cedula'; }); }"""
_JS["sin id/name/testid (labels envolventes)"] = """() => { document.querySelectorAll('#consulta .row').forEach(r => {
    const l = r.querySelector('label:not(.chk)'); const i = r.querySelector('input,textarea'); if (l && i) { l.appendChild(i); l.removeAttribute('for'); } });
    document.querySelectorAll('#consulta [id], nav [id]').forEach(e => e.removeAttribute('id'));
    document.querySelectorAll('#consulta [name]').forEach(e => e.removeAttribute('name')); }"""
COMBOS = {
    "COMBO sin id/name + texto sinónimo": ["sin id/name/testid (labels envolventes)", "texto: renombrado (sinónimo)"],
    "COMBO iframe declarado + id hash + sinónimo": ["id hash + sin name (React/CSS-in-JS)", "texto: renombrado (sinónimo)", "FRAME"],
    "COMBO id + texto sinónimo": ["id renombrado", "texto: renombrado (sinónimo)"],
    "COMBO id hash + texto en inglés": ["id hash + sin name (React/CSS-in-JS)", "texto: traducido al inglés"],
    "COMBO id hash + label->placeholder": ["id hash + sin name (React/CSS-in-JS)", "label -> placeholder (sin label)"],
    "COMBO id + texto leve + señuelo": ["id renombrado", "texto: variación leve", "señuelo parecido antes"],
    "COMBO id hash + sinónimo + div/span + orden": ["id hash + sin name (React/CSS-in-JS)", "texto: renombrado (sinónimo)",
                                                     "botón/enlace -> div/span role", "orden invertido"],
    "COMBO id hash + sinónimo + Shadow DOM": ["id hash + sin name (React/CSS-in-JS)", "texto: renombrado (sinónimo)",
                                               "movido a Shadow DOM (open)"],
}
# mutaciones con iframe: (nombre mostrado, JS, declara el frame en el paso?)
_FRAME_DECLARED = "movido a iframe (srcdoc), frame DECLARADO en el paso"


# ---------------------------------------------------------------- utilidades
def _fold(s: str) -> str:
    d = unicodedata.normalize("NFD", s or "")
    return re.sub(r"[^a-z0-9 ]", "", "".join(c for c in d if unicodedata.category(c) != "Mn").lower()).strip()


def _gt(loc):
    try:
        return loc.first.get_attribute("data-gt", timeout=1500)
    except Exception:
        return None


# ---------------------------------------------------------------- modelos simulados
class _Oracle:
    """Elige SIEMPRE bien entre los elementos enumerados (si el correcto no está en la lista, -1)."""
    def __init__(self, deep=False):
        self.root = None
        self.gt = None
        self.deep = deep

    def extract(self, content, schema, instruction=None):
        if schema is _Choice:
            for e in interactive_elements(self.root, deep=self.deep):
                try:
                    loc = (self.root.locator(structfp.CAND).nth(e["_k"]) if self.deep else self.root.locator(e["sel"]).first)
                    if loc.get_attribute("data-gt", timeout=1000) == self.gt:
                        return _Choice(razon="oráculo", index=e["i"], confianza=1.0)
                except Exception:
                    continue
            return _Choice(razon="oráculo: no está en la lista", index=-1, confianza=0.0)
        return HealedLocator(razon="oráculo", selector="body", confianza=0.0)    # no redacta (rama 3b inerte)


class _Lexical:
    """Cota inferior de un LLM: elige por similitud de cadena entre la descripción y el nombre accesible."""
    def extract(self, content, schema, instruction=None):
        if schema is not _Choice:
            return HealedLocator(razon="léxico", selector="body", confianza=0.0)
        m = re.search(r"«(.+?)»", instruction or "")
        want = _fold(m.group(1)) if m else ""
        best, bi = 0.0, -1
        for ln in content.splitlines():
            mm = re.match(r"\[(\d+)\] \S+ «(.*?)»", ln)
            if not mm:
                continue
            r = difflib.SequenceMatcher(None, want, _fold(mm.group(2))).ratio()
            if r > best:
                best, bi = r, int(mm.group(1))
        return _Choice(razon="similitud léxica", index=bi if best >= 0.5 else -1, confianza=min(1.0, best))


# ---------------------------------------------------------------- huellas y puntuadores (Healenium/Similo-like)
_FEAT_JS = """els => els.map(e => {
  const r = e.getBoundingClientRect(); const lab = (e.labels && e.labels[0]) ? e.labels[0].innerText.trim() : '';
  const path = []; let p = e; while (p && p.tagName) { path.push(p.tagName.toLowerCase()); p = p.parentElement || (p.getRootNode() && p.getRootNode().host); }
  return {tag: e.tagName.toLowerCase(), type: e.getAttribute('type') || '', id: e.id || '', name: e.getAttribute('name') || '',
    cls: (e.className && e.className.baseVal === undefined ? e.className : '').toString(), text: (e.innerText || e.value || '').trim().slice(0, 60),
    label: lab, ph: e.getAttribute('placeholder') || '', aria: e.getAttribute('aria-label') || '', role: e.getAttribute('role') || '',
    href: e.getAttribute('href') || '', x: r.x, y: r.y, w: r.width, h: r.height, vis: r.width > 0 && r.height > 0, path: path.reverse()};
})"""
_CAND = "input:not([type=hidden]),textarea,select,button,a[href],[role=button],[role=link],[onclick]"


def _features(root):
    try:
        return root.locator(_CAND).evaluate_all(_FEAT_JS)
    except Exception:
        return []


def _sr(a, b):
    a, b = _fold(a), _fold(b)
    if not a and not b:
        return None
    return difflib.SequenceMatcher(None, a, b).ratio()


def _lcs(a, b):
    dp = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a)):
        for j in range(len(b)):
            dp[i + 1][j + 1] = dp[i][j] + 1 if a[i] == b[j] else max(dp[i][j + 1], dp[i + 1][j])
    return dp[-1][-1]


# pesos estilo Similo (tag, id, name, texto, label, placeholder, aria, tipo, clases, posición)
_W_SIMILO = {"tag": 1.5, "type": 1.0, "id": 1.5, "name": 1.5, "text": 1.5, "label": 1.5, "ph": 1.0, "aria": 1.0,
             "role": 1.0, "cls": 0.5, "pos": 0.5}
# pesos estilo Healenium (atributos del nodo + ruta)
_W_HEAL = {"tag": 1.0, "type": 0.5, "id": 1.0, "name": 1.0, "text": 1.0, "cls": 0.5, "path": 1.5}


def _score(fp, c, weights):
    num = den = 0.0
    for k, w in weights.items():
        if k == "path":
            s = _lcs(fp["path"], c["path"]) / max(len(fp["path"]), len(c["path"]), 1)
        elif k == "pos":
            d = abs(fp["x"] - c["x"]) + abs(fp["y"] - c["y"])
            s = max(0.0, 1.0 - d / 800.0)
        elif k in ("tag", "type", "role"):
            s = 1.0 if fp[k] == c[k] else 0.0
        elif k == "label":
            v = _sr(fp["label"] or fp["ph"] or fp["aria"], c["label"] or c["ph"] or c["aria"]) if (fp["label"] or fp["ph"] or fp["aria"]) else None
            s = v
        else:
            s = _sr(fp[k], c[k]) if (fp[k] or c[k]) else None
        if s is None:
            continue
        num += w * s
        den += w
    return num / den if den else 0.0


def _heal_pick(root, fp, weights, thr, margin):
    cs = _features(root)
    sc = sorted(((_score(fp, c, weights), i) for i, c in enumerate(cs) if c["vis"]), reverse=True)
    if not sc or sc[0][0] < thr:
        return None
    if margin and len(sc) > 1 and sc[0][0] - sc[1][0] < margin:
        return None                                   # ambiguo -> se abstiene (RN-02)
    return root.locator(_CAND).nth(sc[0][1])


# ---------------------------------------------------------------- aprendizaje (corrida 1 sobre el DOM base)
FP_TEXT = "plain"


def _learn(page):
    st = {}
    for gt, desc, kind in TARGETS:
        r = resolve_selector(page, desc, kind=kind)
        loc = page.locator(r.selector).first
        fp = None
        cands = page.locator(_CAND)
        feats = _features(page)
        for i in range(cands.count()):
            if cands.nth(i).get_attribute("data-gt") == gt:
                fp = feats[i]
                break
        st[gt] = {"sel": r.selector, "sig": r.signature, "fp": fp, "fpt": structfp.element_fingerprint(loc, page, text=FP_TEXT), "desc": desc, "kind": kind,
                  "id_css": "#" + loc.get_attribute("id") if loc.get_attribute("id") else r.selector}
    return st


# ---------------------------------------------------------------- estrategias: devuelven (locator|None, fuente)
def s_pw_css(root, t, st):
    loc = root.locator(st["id_css"])
    try:
        return (loc, "css") if loc.count() == 1 else (None, "")
    except Exception:
        return None, ""


def s_pw_sem(root, t, st):
    gt, desc, kind = t
    loc = root.get_by_label(desc) if kind == "campo" else root.get_by_role("button", name=desc)
    try:
        if loc.count() == 1:
            return loc, "sem"
        if kind != "campo":
            loc = root.get_by_role("link", name=desc)
            if loc.count() == 1:
                return loc, "sem"
    except Exception:
        pass
    return None, ""


# acción de receta que le correspondería a cada objetivo (para Config.verify_llm_heal)
_ACCION = {"documento": "fill", "nombre": "fill", "email": "fill", "obs": "fill", "terminos": "check",
           "consultar": "click", "siguiente": "click"}


def _talos(root, t, st, model, strict=False, fp=False, deep=False, verify=False, vfp=False):
    gt, desc, kind = t
    if model is not None and hasattr(model, "gt"):
        model.root, model.gt = root, gt
    kw = dict(cached=st["sel"], cached_sig=st["sig"], strict=strict, fingerprint=st["fpt"] if fp else None, deep=deep)
    if verify:
        kw.update(verify_heal=True, action=_ACCION.get(gt))
        if vfp:                      # solo el veto por huella (sin el peldaño de huella antes del LLM)
            kw["verify_fp"] = st["fpt"]
    try:
        if fp and hasattr(root, "frames"):                  # Page sin frame declarado: también busca en los iframes
            spec, r = resolve_selector_discover(root, root, desc, kind=kind, model=model, **kw)
            if r and spec:
                fl = root
                for fs in ([spec] if isinstance(spec, str) else spec):
                    fl = fl.frame_locator(fs)
                return fl.locator(r.selector).first, "frame+" + r.source
        else:
            r = resolve_selector(root, desc, kind=kind, model=model, **kw)
    except L.AmbiguousLocator:
        return None, "ambiguo"                      # strict_locators: el paso se abstiene
    except Exception:
        r = None
    if r:
        return root.locator(r.selector).first, r.source
    try:                                               # fallback de runner._act: locator semántico directo
        loc = (L.field(root, desc, sig=st["sig"], strict=strict) if kind == "campo"
               else L.button(root, desc, sig=st["sig"], strict=strict))
    except L.AmbiguousLocator:
        return None, "ambiguo"
    except Exception:
        loc = None
    return (loc, "semantic-direct") if loc is not None else (None, "")


def s_talos(root, t, st):
    return _talos(root, t, st, None)


def s_talos_strict(root, t, st):
    return _talos(root, t, st, None, strict=True)


def s_talos_fp(root, t, st):
    return _talos(root, t, st, None, fp=True)


def s_talos_fp_strict(root, t, st):
    return _talos(root, t, st, None, strict=True, fp=True)


def s_talos_lex(root, t, st):
    return _talos(root, t, st, _Lexical())


_ORACLE = _Oracle()


def s_talos_orac(root, t, st):
    return _talos(root, t, st, _ORACLE)


_LLM = None        # modelo real (OpenAICompatModel), solo si se pasa --llm-url


def s_talos_llm(root, t, st):
    return _talos(root, t, st, _LLM)


class _Memo:
    """Envuelve el LLM real y memoriza (contenido, schema, instrucción) -> respuesta: las columnas con y sin
    ``verify_llm_heal`` ven EXACTAMENTE las mismas respuestas del modelo y no se paga dos veces."""
    def __init__(self, m, path=None):
        self.m, self.cache, self.hits, self.path = m, {}, 0, path
        if path and os.path.exists(path):             # respuestas guardadas: se repite el banco sin volver a pagar el modelo
            with open(path, encoding="utf-8") as f:
                self.cache = {k: v for k, v in json.load(f).items()}

    @staticmethod
    def _key(content, schema, instruction):
        return json.dumps([content, getattr(schema, "__name__", str(schema)), instruction], ensure_ascii=False)

    def extract(self, content, schema, instruction=None):
        k = self._key(content, schema, instruction)
        if k in self.cache:
            self.hits += 1
            v = self.cache[k]
            return schema(**v) if isinstance(v, dict) else v
        r = self.m.extract(content, schema, instruction)
        self.cache[k] = r.model_dump() if hasattr(r, "model_dump") else r
        if self.path:
            with open(self.path, "w", encoding="utf-8", newline="\n") as f:
                json.dump(self.cache, f, ensure_ascii=False)
        return r

    def usage_totals(self):
        return self.m.usage_totals()


def s_talos_llm_ver(root, t, st):
    return _talos(root, t, st, _LLM, verify=True)


def s_talos_llm_ver_fp(root, t, st):
    return _talos(root, t, st, _LLM, verify=True, vfp=True)


def _fallback_css_then(weights, thr, margin):
    def f(root, t, st):
        loc, src = s_pw_css(root, t, st)
        if loc is not None:
            return loc, "css"
        try:
            h = _heal_pick(root, st["fp"], weights, thr, margin)
        except Exception:
            h = None
        return (h, "healed") if h is not None else (None, "")
    return f


_ORACLE_DEEP = _Oracle(deep=True)


def s_talos_orac_deep(root, t, st):
    return _talos(root, t, st, _ORACLE_DEEP, deep=True)


STRATS = {
    "pw_css": s_pw_css, "pw_sem": s_pw_sem, "talos": s_talos, "talos_strict": s_talos_strict, "talos_lex": s_talos_lex, "talos_orac": s_talos_orac,
    "talos_fp": s_talos_fp, "talos_fp_strict": s_talos_fp_strict, "talos_orac_deep": s_talos_orac_deep,
    "heal_like": _fallback_css_then(_W_HEAL, 0.6, 0.0),
    "similo_like": _fallback_css_then(_W_SIMILO, 0.6, 0.05),
}


# ---------------------------------------------------------------- bucle
def run(only=None):
    out = {}
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        pg.set_content(BASE)
        st = _learn(pg)
        muts = [k for k in _JS if k != "iframe_dummy"] + [_FRAME_DECLARED] + list(COMBOS)
        for m in muts:
            if only and not any(o in m for o in only):
                continue
            res = {s: {"ok": 0, "wrong": 0, "none": 0, "ms": 0.0, "src": {}} for s in STRATS}
            pg.set_content(BASE)
            if m == _FRAME_DECLARED:
                pg.evaluate(_JS["movido a iframe (srcdoc)"])
            elif m in COMBOS:
                for c in COMBOS[m]:
                    pg.evaluate(_JS["movido a iframe (srcdoc)"] if c == "FRAME" else _JS[c])
            elif _JS[m] == "COMBO":
                for c in _COMBO:
                    pg.evaluate(_JS[c])
            else:
                pg.evaluate(_JS[m])
            pg.wait_for_timeout(120)
            root = pg.frame_locator("#marco") if (m == _FRAME_DECLARED or "iframe declarado" in m) else pg
            for t in TARGETS:
                for s, fn in STRATS.items():
                    t0 = time.perf_counter()
                    try:
                        loc, src = fn(root, t, st[t[0]])
                    except Exception:
                        loc, src = None, ""
                    dt = (time.perf_counter() - t0) * 1000
                    got = _gt(loc) if loc is not None else None
                    k = "none" if loc is None else ("ok" if got == t[0] else "wrong")
                    res[s][k] += 1
                    res[s].setdefault("det", {})[t[0]] = k       # por objetivo: ok / wrong / none
                    res[s]["ms"] += dt
                    if src:
                        res[s]["src"][src] = res[s]["src"].get(src, 0) + 1
            out[m] = res
        br.close()
    return out


def tabla(out):
    ss = list(STRATS)
    n = len(TARGETS)
    lines = ["| mutación | " + " | ".join(ss) + " |", "|---|" + "---|" * len(ss)]
    tot = {s: [0, 0, 0] for s in ss}
    for m, res in out.items():
        cells = []
        for s in ss:
            r = res[s]
            cells.append(f"{r['ok']}/{n}" + (f" (+{r['wrong']} mal)" if r["wrong"] else ""))
            tot[s][0] += r["ok"]; tot[s][1] += r["wrong"]; tot[s][2] += r["none"]
        lines.append(f"| {m} | " + " | ".join(cells) + " |")
    N = n * len(out)
    lines.append("| **TOTAL ok / mal / abstiene (%)** | " + " | ".join(
        f"{100*tot[s][0]/N:.0f} / {100*tot[s][1]/N:.0f} / {100*tot[s][2]/N:.0f}" for s in ss) + " |")
    lines.append("| ms medios por paso | " + " | ".join(
        f"{sum(r[s]['ms'] for r in out.values())/N:.0f}" for s in ss) + " |")
    return "\n".join(lines)


GRUPOS = {"TODAS": lambda m: True, "COMBO": lambda m: m.startswith("COMBO"), "Shadow": lambda m: "Shadow" in m,
          "iframe": lambda m: "iframe" in m, "sin atributos": lambda m: "sin id/name" in m}


def resumen_grupos(out):
    """% ok / % mal / % abstiene por grupo de filas y estrategia (cada celda: ok / mal / abstiene)."""
    ss = list(STRATS)
    lines = ["| grupo (filas) | " + " | ".join(ss) + " |", "|---|" + "---|" * len(ss)]
    for g, f in GRUPOS.items():
        ms = [m for m in out if f(m)]
        if not ms:
            continue
        N = len(TARGETS) * len(ms)
        cells = []
        for s in ss:
            ok = sum(out[m][s]["ok"] for m in ms)
            mal = sum(out[m][s]["wrong"] for m in ms)
            no = sum(out[m][s]["none"] for m in ms)
            cells.append(f"{100*ok/N:.0f} / {100*mal/N:.0f} / {100*no/N:.0f}")
        lines.append(f"| {g} ({len(ms)}) | " + " | ".join(cells) + " |")
    return "\n".join(lines)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--json")
    ap.add_argument("--fp-text", default="plain", choices=("plain", "hashed", "none"),
                    help="Config.heal_fingerprint_text de las columnas con huella (por defecto plain)")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--llm-url", help="endpoint OpenAI-compatible local: añade la columna talos_llm")
    ap.add_argument("--llm-model", default="talos-qwen")
    ap.add_argument("--verify-heal", action="store_true",
                    help="con --llm-url: añade talos_llm_ver (Config.verify_llm_heal) con las MISMAS respuestas del LLM")
    ap.add_argument("--memo", help="con --verify-heal: archivo JSON donde se guardan/reusan las respuestas del LLM")
    a = ap.parse_args()
    FP_TEXT = a.fp_text
    if a.llm_url:
        from talos.models.openai_compat import OpenAICompatModel
        _LLM = OpenAICompatModel(a.llm_model, a.llm_url, extract_max_tokens=200)
        STRATS["talos_llm"] = s_talos_llm
        if a.verify_heal:
            _LLM = _Memo(_LLM, a.memo)
            STRATS["talos_llm_ver"] = s_talos_llm_ver
            STRATS["talos_llm_ver_fp"] = s_talos_llm_ver_fp
    o = run(a.only)
    print(tabla(o))
    print()
    print(resumen_grupos(o))
    if _LLM is not None:
        print("tokens talos_llm:", json.dumps(_LLM.usage_totals(), ensure_ascii=False))
    if a.json:
        with open(a.json, "w", encoding="utf-8", newline="\n") as f:
            json.dump(o, f, ensure_ascii=False, indent=1)
    sys.stdout.flush()
