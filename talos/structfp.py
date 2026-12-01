"""Huella ESTRUCTURAL de un elemento, enumeración profunda y descubrimiento de iframe (autorreparación sin LLM).

Tres piezas, todas opt-in desde ``Config`` (apagadas = comportamiento idéntico):

* **Huella** (``Config.heal_fingerprint``): al acertar un paso se guarda en la receta un JSON pequeño con lo que
  describe al elemento sin depender de su id (tag, type, name, clases, texto/etiqueta, ancestros cercanos,
  posición relativa). Cuando el selector cacheado y el semántico fallan a la vez, :func:`fingerprint_pick` puntúa
  las candidatas del DOM vivo y elige SOLO si hay una ganadora clara (umbral Y margen sobre la segunda); si no,
  se abstiene (RN-02). La huella NUNCA guarda valores que el usuario escribe: para input/textarea/select el texto
  sale de la etiqueta, el aria-label o el placeholder, jamás del ``value``.
* **Enumeración profunda** (``Config.heal_deep_enum``): :func:`deep_interactive_elements` lista los interactivos
  atravesando Shadow DOM abierto, sirve con ``FrameLocator``/``Frame`` y también incluye los que no tienen
  id/name/data-testid/aria-label (selector derivado: rol + nombre, o ``nth`` como último recurso).
* **Iframe no declarado** (con ``heal_fingerprint``): :func:`discover_frame` busca en los frames hijos y solo
  usa uno si hay UNA sola coincidencia.
"""
from __future__ import annotations

import difflib
import hashlib
import logging
import unicodedata
from typing import Any, Optional

log = logging.getLogger("talos.structfp")

# Elementos que pueden ser objetivo de un paso. El motor CSS de Playwright atraviesa el Shadow DOM abierto.
CAND = ("input:not([type=hidden]),textarea,select,button,a[href],[role=button],[role=link],[role=checkbox],"
        "[role=textbox],[role=combobox],[onclick]")

MIN_SCORE = 0.62      # puntaje mínimo (0..1) para aceptar a la ganadora
MIN_MARGIN = 0.06     # ventaja mínima sobre la segunda: sin ella es ambiguo y se abstiene
_MAX_CANDS = 400      # tope de candidatas a puntuar (páginas enormes)

# Una sola función JS (por elemento) comparte las dos rutas: huella de UN elemento y de TODAS las candidatas.
_FP_FN = r"""(el, i, n, els) => {
  const t = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 40);
  const tag = el.tagName.toLowerCase();
  // «form» = su texto interno puede ser lo que ESCRIBIÓ el usuario (input, y también un editor contenteditable o un
  // div role=textbox/combobox): ahí el texto sale de la etiqueta/aria-label/placeholder, nunca de innerText.
  const form = tag === 'input' || tag === 'textarea' || tag === 'select' || el.isContentEditable
    || ['textbox', 'combobox', 'searchbox', 'spinbutton'].includes((el.getAttribute('role') || '').toLowerCase());
  const gen = s => !s || /ctl00|_ctl\d\d|\d{4,}|^:r/.test(s);
  let txt = '';
  if (el.labels && el.labels[0]) txt = t(el.labels[0].innerText);
  if (!txt) txt = t(el.getAttribute('aria-label') || '');
  if (!txt) txt = t(el.getAttribute('placeholder') || '');
  if (!txt && !form) txt = t(el.innerText || el.textContent);
  if (!txt && tag === 'input' && /^(submit|button|reset)$/i.test(el.type || '')) txt = t(el.value);
  const cls = ((el.getAttribute('class') || '').split(/\s+/)).filter(c => c.length > 1 && c.length < 30 && !gen(c)).sort().slice(0, 4);
  const path = []; let p = el.parentElement || (el.getRootNode() && el.getRootNode().host);
  while (p && p.tagName && path.length < 4) { path.push(p.tagName.toLowerCase()); p = p.parentElement || (p.getRootNode() && p.getRootNode().host); }
  const r = el.getBoundingClientRect();
  const nm = el.getAttribute('name');
  // rol EFECTIVO (el explícito o el implícito del tag/type): un <button> que pasa a <div role=button> sigue siendo un botón
  const ty = (el.getAttribute('type') || '').toLowerCase();
  const rol = el.getAttribute('role') || ({a: 'link', button: 'button', select: 'combobox', textarea: 'textbox'}[tag]
    || (tag === 'input' ? ({checkbox: 'checkbox', radio: 'radio', button: 'button', submit: 'button', reset: 'button',
        range: 'slider', search: 'searchbox', number: 'spinbutton'}[ty] || 'textbox') : ''));
  // posición RELATIVA dentro de su contenedor (el <form> o la raíz del documento/shadow): no depende de cuántos
  // elementos hay fuera (encabezado, otro iframe...) -> más estable que el índice global.
  const cont = e => e.closest('form') || e.getRootNode();
  const grupo = els.filter(e => cont(e) === cont(el)); const gi = grupo.indexOf(el);
  return {tag, type: el.getAttribute('type') || '', name: (nm && !gen(nm)) ? nm : '', cls, txt,
          role: rol, path, pos: grupo.length > 1 ? Math.round(100 * gi / (grupo.length - 1)) / 100 : 0,
          vis: r.width > 0 && r.height > 0};
}"""

_ONE_JS = "(els, t) => { const i = els.indexOf(t); if (i < 0) return null; return (" + _FP_FN + ")(els[i], i, els.length, els); }"
_ALL_JS = "els => els.slice(0, " + str(_MAX_CANDS) + ").map((el, i) => (" + _FP_FN + ")(el, i, els.length, els))"


def _clean(fp: Optional[dict]) -> Optional[dict]:
    """Quita lo vacío y la visibilidad (no es identidad): deja el JSON mínimo que se guarda en la receta."""
    if not fp:
        return None
    out = {k: v for k, v in fp.items() if k != "vis" and v not in ("", [], None)}
    return out if out.get("tag") else None


TEXT_MODES = ("plain", "hashed", "none")     # ``Config.heal_fingerprint_text``
_MAX_WORDS = 8                                # palabras que entran al conjunto de hashes


def _words(s: str) -> list:
    return [w for w in _fold(s).split() if w][:_MAX_WORDS]


def _wh(w: str) -> str:
    return hashlib.blake2s(w.encode("utf-8"), digest_size=4).hexdigest()


def _text_mode(fp: dict, mode: str) -> dict:
    """Aplica ``heal_fingerprint_text``: ``plain`` guarda el texto (hasta 40 caracteres); ``hashed`` guarda solo un
    conjunto de hashes de palabras (``txth``) que se compara por Jaccard, sin el texto legible; ``none`` no guarda texto."""
    txt = fp.pop("txt", "") if mode != "plain" else ""
    if mode == "hashed" and txt:
        fp["txth"] = sorted({_wh(w) for w in _words(txt)})
    elif mode == "none":
        fp["notxt"] = True
    return fp


def element_fingerprint(loc, root=None, text: str = "plain") -> Optional[dict]:
    """Huella compacta del elemento al que apunta ``loc`` (un Locator). ``root`` = Page/Frame/FrameLocator donde
    buscar la lista de candidatas (para la posición relativa); por defecto el propio ``loc``. None si falla.
    No incluye valores escritos por el usuario. ``text``: ver :func:`_text_mode`."""
    try:
        if root is None:
            return _clean(_text_mode(loc.evaluate("(el) => (" + _FP_FN + ")(el, 0, 1, [el])"), text))
        handle = loc.element_handle(timeout=2000)
        fp = root.locator(CAND).evaluate_all(_ONE_JS, handle)
        if fp is None:      # no es de las candidatas (div sin role...): huella sin posición
            fp = loc.evaluate("(el) => (" + _FP_FN + ")(el, 0, 1, [el])")
            fp["pos"] = 0
        return _clean(_text_mode(fp, text))
    except Exception as exc:  # noqa: BLE001
        log.debug("no se pudo tomar la huella (%s)", type(exc).__name__)
        return None


# ---------------------------------------------------------------- puntuación
def _fold(s: str) -> str:
    d = unicodedata.normalize("NFD", s or "")
    # letras y dígitos de CUALQUIER alfabeto (antes solo a-z0-9: «Цена» y «Адрес» quedaban ambos en "" y se tomaban
    # por iguales); para el texto latino el resultado es el mismo
    return "".join(c for c in "".join(c for c in d if unicodedata.category(c) != "Mn").lower()
                   if c == " " or c.isalnum()).strip()


def _ratio(a: str, b: str) -> float:
    fa, fb = _fold(a), _fold(b)
    if not fa and not fb:           # nada comparable en ninguno (solo signos): iguales solo si lo son tal cual
        return 1.0 if (a or "").strip() == (b or "").strip() else 0.0
    return difflib.SequenceMatcher(None, fa, fb).ratio()


def _lcs(a: list, b: list) -> int:
    dp = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            dp[i + 1][j + 1] = dp[i][j] + 1 if x == y else max(dp[i][j + 1], dp[i + 1][j])
    return dp[-1][-1]


_W = {"tag": 0.75, "type": 1.0, "name": 1.5, "txt": 2.0, "cls": 1.0, "path": 1.0, "pos": 1.0, "role": 1.5}


def score(fp: dict, c: dict) -> float:
    """Similitud 0..1 entre la huella guardada y una candidata (promedio ponderado de los rasgos presentes)."""
    num = den = 0.0
    for k, w in _W.items():
        a, b = fp.get(k), c.get(k)
        if k == "pos":
            s = max(0.0, 1.0 - 6.0 * abs((a or 0) - (b or 0))) if ("pos" in fp) else None
        elif k == "cls":
            sa, sb = set(a or []), set(b or [])
            s = (len(sa & sb) / len(sa | sb)) if (sa or sb) else None
        elif k == "path":
            s = (_lcs(a or [], b or []) / max(len(a or []), len(b or []))) if (a or b) else None
        elif k == "txt" and "txth" in fp:
            # texto guardado como hashes de palabras (heal_fingerprint_text="hashed"): Jaccard con las de la candidata
            ha, hb = set(fp["txth"]), {_wh(w) for w in _words(b or "")}
            s = (len(ha & hb) / len(ha | hb)) if (ha or hb) else None
        elif k == "txt" and fp.get("notxt"):
            s = None                          # heal_fingerprint_text="none": sin texto guardado, no cuenta ni a favor ni en contra
        elif k == "txt":
            # por debajo de ~0,4 la similitud de cadenas es ruido (textos sin relación): no cuenta como evidencia
            s = max(0.0, (_ratio(a, b) - 0.4) / 0.6) if (a and b) else (0.0 if (a or b) else None)
        elif k in ("name", "type") and not b:
            s = None                          # al candidato le falta el atributo (quitado o no aplica): ni a favor ni en contra
        elif not a and not b:
            s = None
        else:
            s = 1.0 if a == b else 0.0
        if s is None:
            continue
        num += w * s
        den += w
    return num / den if den else 0.0


def rank(fp: dict, cands: list) -> list:
    """[(puntaje, índice)] de las candidatas VISIBLES, de mayor a menor."""
    return sorted(((score(fp, c), i) for i, c in enumerate(cands) if c.get("vis")), reverse=True)


def pick_index(fp: dict, cands: list, min_score: float = MIN_SCORE, min_margin: float = MIN_MARGIN) -> Optional[tuple]:
    """(índice, puntaje, margen) de la ganadora CLARA, o None (sin umbral o ambigua -> se abstiene)."""
    sc = rank(fp, cands)
    if not sc or sc[0][0] < min_score:
        return None
    margin = sc[0][0] - sc[1][0] if len(sc) > 1 else 1.0
    if margin < min_margin:
        return None
    return sc[0][1], sc[0][0], margin


# ---------------------------------------------------------------- huella de un CAMPO de extracción (heal_fingerprint)
# Un campo no es un interactivo: es un nodo de texto (td, span, b...) o un atributo (href, value). Su huella NO guarda
# el valor (cambia en cada consulta y es el dato): guarda dónde está (tag, clases, ancestros, posición relativa en su
# contenedor) y su ETIQUETA (encabezado de columna, th/dt/texto que lo precede), con la misma puntuación que los pasos.
_FIELD_LIB = r"""
const t = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 40);
const gen = s => !s || /ctl00|_ctl\d\d|\d{4,}|^:r/.test(s);
const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'OPTION', 'HTML', 'HEAD', 'BODY', 'META', 'LINK',
                      'TITLE', 'BR', 'HR', 'OPTGROUP']);
const rootOf = el => el.getRootNode();
const val = (el, attr) => attr ? (el.getAttribute(attr) || '').trim()
  : (el.innerText === undefined ? (el.textContent || '') : el.innerText).trim();
const visible = el => {
  if (el.checkVisibility && !el.checkVisibility()) return false;
  const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0;
};
const lista = (root, attr) => {
  const out = [];
  const walk = r => {
    for (const e of r.querySelectorAll('*')) {
      if (e.shadowRoot) walk(e.shadowRoot);
      if (SKIP.has(e.tagName) || (e.namespaceURI !== 'http://www.w3.org/1999/xhtml')) continue;
      const v = val(e, attr);
      if (v && (attr || v.length <= 200)) out.push(e);
    }
  };
  walk(root);
  return out;
};
const contenedor = el => el.closest('table,dl,form,ul,ol,section,article,main,aside') || rootOf(el);
const etiqueta = el => {
  const a = el.getAttribute('aria-label'); if (a) return t(a);
  const cell = el.closest('td,th');
  if (cell && cell.parentElement) {
    const i = [...cell.parentElement.children].indexOf(cell) + 1, tb = cell.closest('table');
    const th = tb && (tb.querySelector('thead th:nth-child(' + i + ')') || tb.querySelector('tr > th:nth-child(' + i + ')'));
    if (th && th !== cell) return t(th.innerText);
    const rh = cell.parentElement.querySelector('th'); if (rh && rh !== cell) return t(rh.innerText);
  }
  const dd = el.closest('dd'), dt = dd && dd.previousElementSibling;
  if (dt && dt.tagName === 'DT') return t(dt.innerText);
  const hit = el.id && rootOf(el).querySelector && rootOf(el).querySelector('label[for="' + CSS.escape(el.id) + '"]');
  if (hit) return t(hit.innerText);
  // tabla clave-valor de dos celdas (<td>Estado</td><td>VIGENTE</td>): la celda anterior es la etiqueta
  if (cell && cell.parentElement && cell.parentElement.children.length === 2 && cell.previousElementSibling) {
    const txt = t(cell.previousElementSibling.innerText); return /\d{3,}/.test(txt) ? '' : txt;
  }
  // texto que lo precede EN EL MISMO contenedor («Saldo: <b>…</b>»); sin subir de nivel (lo anterior sería OTRO dato)
  const p = el.parentElement; let txt = '';
  if (p && !cell) { for (const n of p.childNodes) { if (n === el || n.contains(el)) break; txt = (n.textContent || '').trim() || txt; } }
  txt = t(txt).replace(/[:：\s]+$/, '');
  return /\d{3,}/.test(txt) ? '' : txt;
};
const huella = (el, attr, cache) => {
  const cont = contenedor(el);
  let grupo = cache && cache.get(cont);
  if (!grupo) { grupo = lista(cont, attr); if (cache) cache.set(cont, grupo); }
  const gi = grupo.indexOf(el);
  const path = []; let p = el.parentElement || (rootOf(el) && rootOf(el).host);
  while (p && p.tagName && path.length < 4) { path.push(p.tagName.toLowerCase()); p = p.parentElement || (rootOf(p) && rootOf(p).host); }
  const cls = ((el.getAttribute('class') || '').split(/\s+/)).filter(c => c.length > 1 && c.length < 30 && !gen(c)).sort().slice(0, 4);
  return {tag: el.tagName.toLowerCase(), cls, txt: etiqueta(el), path,
          pos: grupo.length > 1 && gi >= 0 ? Math.round(100 * gi / (grupo.length - 1)) / 100 : 0};
};
"""

_FIELD_ONE_JS = "(el, attr) => {" + _FIELD_LIB + "return huella(el, attr, null); }"
_FIELD_ALL_JS = "(attr) => {" + _FIELD_LIB + r"""
  const cache = new Map(), out = [];
  for (const el of lista(document, attr).slice(0, 1500)) {
    const f = huella(el, attr, cache);
    f.vis = visible(el); f.val = val(el, attr).slice(0, 2000);
    out.push(f);
  }
  return out;
}"""


def field_fingerprint(root, selector: str, attr: Optional[str] = None, text: str = "plain") -> Optional[dict]:
    """Huella del nodo que lee el campo con ``selector`` (``root`` = Page o Frame). Sin el valor: ver arriba. None si
    el elemento no está o falla. ``text``: ver :func:`_text_mode` (aplica a la ETIQUETA)."""
    try:
        fp = root.locator(selector).first.evaluate(_FIELD_ONE_JS, attr or None, timeout=2000)
        return _clean(_text_mode(fp, text)) if isinstance(fp, dict) else None
    except Exception as exc:  # noqa: BLE001
        log.debug("no se pudo tomar la huella del campo (%s)", type(exc).__name__)
        return None


def _etiquetas_distintas(fp: dict, etiqueta: str) -> bool:
    """True si la etiqueta guardada en la huella y la de la candidata difieren en una palabra que las distingue
    («Fecha de fin» contra «Fecha de inicio»): cada una trae una palabra sin pareja parecida en la otra, pero comparten otras. Una variación
    menor (plural, tilde, signos, una palabra de más) no las distingue. Sin etiqueta guardada: False."""
    if fp.get("txth") is not None:
        ha = set(fp["txth"])
        hb = {_wh(w) for w in _words(etiqueta)}
        return bool(ha & hb) and bool(ha - hb) and bool(hb - ha)
    a, b = set(_fold(fp.get("txt") or "").split()), set(_fold(etiqueta).split())
    if not a or not b:
        return False

    def sin_pareja(w: str, otras: set) -> bool:
        return all(difflib.SequenceMatcher(None, w, o).ratio() < 0.8 for o in otras)

    if all(sin_pareja(w, b) for w in a):
        return False                 # sin ninguna palabra en común: no son variantes de la misma etiqueta (lo decide el puntaje)
    return any(sin_pareja(w, b) for w in a - b) and any(sin_pareja(w, a) for w in b - a)


def field_pick(root, fp: dict, attr: Optional[str] = None, taken: Any = (), label_strict: bool = True) -> Optional[dict]:
    """Lee el campo por su huella: puntúa los nodos con valor de ``root`` (incluye Shadow DOM abierto) y devuelve
    ``{value, score, margin}`` de la ganadora CLARA, o None (RN-02). Como todo lo que importa es el DATO, el margen se
    mide contra la mejor candidata que dé OTRO valor (un ``<td>`` y el ``<b>`` que contiene son el mismo dato).

    Un campo puede faltar legítimamente en una página (sin resultados, otra pantalla), y entonces no debe quedarse con
    el dato de un parecido. Dos frenos: una huella SIN rasgos propios (ni clases ni etiqueta: solo tag, ancestros y
    posición) no basta para buscar; y si la ganadora es un nodo que ya leyó otro campo (``taken``: sus valores) se
    abstiene, porque «un nodo, un campo».

    ``label_strict`` (``Config.heal_label_strict``): una candidata cuya etiqueta difiere de la guardada en una palabra
    que las distingue («Fecha de fin» contra «Fecha de inicio», que puntúa 0,89 por parecido de cadenas) no puede ser
    el campo: se descarta. ``False`` = como antes."""
    if not (fp.get("cls") or fp.get("txt") or fp.get("txth")):
        return None
    try:
        cands = root.evaluate(_FIELD_ALL_JS, attr or None)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(cands, list):
        return None
    sc = [(score(fp, c), c.get("val") or "") for c in cands if c.get("vis") and c.get("val")
          and not (label_strict and _etiquetas_distintas(fp, c.get("txt") or ""))]
    if not sc:
        return None
    sc.sort(key=lambda x: -x[0])
    best, value = sc[0]
    if best < MIN_SCORE or value in taken:
        return None
    rival = next((s for s, v in sc[1:] if v != value), None)
    margin = best - rival if rival is not None else 1.0
    if margin < MIN_MARGIN:
        return None
    return {"value": value, "score": round(best, 3), "margin": round(margin, 3)}


# ---------------------------------------------------------------- selector derivado para la ganadora
_ROLE_BY_TAG = {"a": "link", "button": "button", "select": "combobox", "textarea": "textbox"}
_ROLE_BY_TYPE = {"checkbox": "checkbox", "radio": "radio", "button": "button", "submit": "button", "reset": "button",
                 "range": "slider", "search": "searchbox", "number": "spinbutton"}


def _same(root, a, b) -> bool:
    try:
        return bool(a.evaluate("(x, y) => x === y", b.element_handle(timeout=1000)))
    except Exception:  # noqa: BLE001
        return False


def selector_for(root, k: int, role: str = "", name: str = "", sel: Optional[str] = None) -> Optional[str]:
    """Selector USABLE para la candidata nº ``k`` de ``CAND``: el estable (id/name/testid) si es único; si no
    ``role=<rol>[name="..."]`` si es único y apunta al mismo elemento; y como último recurso ``CAND >> nth=k``
    (frágil si cambia el orden: por eso es lo último)."""
    target = root.locator(CAND).nth(k)
    for s in (sel, (f'role={role}[name="{name}"]' if role and name and '"' not in name else None)):
        if not s:
            continue
        try:
            probe = root.locator(s)
            if probe.count() == 1 and _same(root, target, probe.first):
                return s
        except Exception:  # noqa: BLE001
            continue
    return f"{CAND} >> nth={k}"


def fingerprint_pick(root, fp: dict) -> Optional[dict]:
    """Puntúa las candidatas del DOM vivo contra ``fp``. Devuelve ``{selector, score, margin}`` o None (RN-02)."""
    try:
        cands = root.locator(CAND).evaluate_all(_ALL_JS)
    except Exception:  # noqa: BLE001
        return None
    hit = pick_index(fp, cands)
    if hit is None:
        return None
    k, sc, mg = hit
    c = cands[k]
    role = c.get("role") or ""
    stable = _stable_for(root, k)
    sel = selector_for(root, k, role, c.get("txt") or "", stable)
    return {"selector": sel, "score": round(sc, 3), "margin": round(mg, 3)}


VETO_MARGIN = 0.15    # ventaja de otra candidata sobre la elegida para vetar la elección (``fingerprint_veto``)

_CHOSEN_JS = ("(els, t) => ({i: els.indexOf(t), c: els.slice(0, " + str(_MAX_CANDS) + ").map((el, i) => ("
              + _FP_FN + ")(el, i, els.length, els)), n: els.length})")


def fingerprint_veto(root, selector: str, fp: dict, margin: float = VETO_MARGIN) -> Optional[str]:
    """Veto de una elección del LLM por la huella guardada (``Config.verify_llm_heal`` + ``heal_fingerprint``).

    Atrapa el caso que la firma (tag/type) no ve: el LLM eligió OTRO elemento del MISMO tipo (otro ``input`` de
    texto para un ``fill``). La huella no depende de la etiqueta cuando las filas de sinónimos la cambian: posición
    relativa en el formulario, ancestros, clases, ``name``, rol. Se puntúan las candidatas del DOM vivo y se veta si
    OTRA puntúa al menos ``margin`` más que la elegida. Devuelve el motivo del veto, o None (sin veto: la elegida no
    está entre las candidatas, no se pudo medir, o nadie la supera con claridad)."""
    if not fp or not selector:
        return None
    try:
        handle = root.locator(selector).first.element_handle(timeout=2000)
        res = root.locator(CAND).evaluate_all(_CHOSEN_JS, handle)
    except Exception as exc:  # noqa: BLE001
        log.debug("no se pudo medir el veto por huella (%s)", type(exc).__name__)
        return None
    if not isinstance(res, dict) or not isinstance(res.get("c"), list):
        return None
    k, cands = res.get("i"), res["c"]
    if not isinstance(k, int) or not 0 <= k < len(cands):
        return None                      # el elegido no es una candidata de CAND (div sin role...): sin evidencia
    mine = score(fp, cands[k])
    rival = max(((score(fp, c), i) for i, c in enumerate(cands) if i != k and c.get("vis")), default=None)
    if rival is not None and rival[0] - mine >= margin:
        return f"la huella guardada prefiere otro elemento ({rival[0]:.2f} frente a {mine:.2f})"
    return None


def _stable_for(root, k: int) -> Optional[str]:
    from .healing import _stable_selector_from
    return _stable_selector_from(root.locator(CAND).nth(k))


# ---------------------------------------------------------------- enumeración profunda (heal_deep_enum)
_DEEP_JS = r"""els => {
  const gen = s => !s || /ctl00|_ctl\d\d/.test(s);
  const esc = s => (window.CSS && CSS.escape) ? CSS.escape(s) : s;
  const ids = {}, names = {};
  for (const e of els) { if (e.id) ids[e.id] = (ids[e.id] || 0) + 1; const n = e.getAttribute('name'); if (n) names[n] = (names[n] || 0) + 1; }
  const sel = el => {
    if (el.id && !gen(el.id) && ids[el.id] === 1) return '#' + esc(el.id);
    const n = el.getAttribute('name'); if (n && !gen(n) && names[n] === 1) return el.tagName.toLowerCase() + '[name="' + n + '"]';
    const t = el.getAttribute('data-testid'); if (t) return '[data-testid="' + t + '"]';
    const a = el.getAttribute('aria-label'); if (a) return el.tagName.toLowerCase() + '[aria-label="' + a + '"]';
    return null;
  };
  const name = el => {
    if (el.labels && el.labels[0]) return (el.labels[0].innerText || '').trim().slice(0, 60);
    const tg = el.tagName;
    const ed = el.isContentEditable || ['textbox', 'combobox', 'searchbox', 'spinbutton'].includes((el.getAttribute('role') || '').toLowerCase());
    return (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name')
            || ((tg === 'INPUT' || tg === 'TEXTAREA' || tg === 'SELECT' || ed) ?(/^(submit|button|reset)$/i.test(el.type || '') ? (el.value || '') : '') : (el.innerText || el.textContent || '')).trim().slice(0, 60) || '');
  };
  const out = []; let i = 0;
  els.forEach((el, k) => {
    const r = el.getBoundingClientRect();
    if (el.type === 'hidden' || !(r.width > 0 && r.height > 0) || i >= 60) return;
    const ty = el.getAttribute('type') || '';
    out.push({i: i++, k, role: (el.getAttribute('role') || el.tagName.toLowerCase()), name: name(el), type: ty, sel: sel(el)});
  });
  return out;
}"""


def deep_interactive_elements(root) -> list:
    """Interactivos VISIBLES de ``root`` (Page, Frame o FrameLocator), atravesando Shadow DOM abierto, con
    selector derivado: estable único, o rol+nombre, o ``nth``. Cada uno: ``{i, role, name, type, sel}``.
    [] si falla."""
    try:
        raw = root.locator(CAND).evaluate_all(_DEEP_JS)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for e in raw if isinstance(raw, list) else []:
        role = _ROLE_BY_TYPE.get(e.get("type") or "") or _ROLE_BY_TAG.get(e.get("role") or "") or (
            e["role"] if e.get("role") in ("button", "link", "checkbox", "textbox", "combobox") else
            ("textbox" if e.get("role") == "input" else ""))
        out.append({"i": e["i"], "role": e["role"], "name": e["name"], "type": e["type"], "sel": e.get("sel"),
                    "_k": e["k"], "_arole": role})
    return out


def resolve_deep_selector(root, e: dict) -> Optional[str]:
    """Convierte un elemento de :func:`deep_interactive_elements` en un selector verificado (único y visible)."""
    try:
        s = selector_for(root, e["_k"], e.get("_arole") or "", e.get("name") or "", e.get("sel"))
        probe = root.locator(s)
        return s if probe.count() > 0 and probe.first.is_visible() else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- iframe no declarado
def frame_spec(frame) -> Optional[Any]:
    """Selector(es) CSS del ``<iframe>`` que contiene a ``frame`` (str, o lista afuera->adentro si está anidado)."""
    chain: list = []
    g = frame
    while g is not None and g.parent_frame is not None:
        chain.insert(0, g)
        g = g.parent_frame
    specs = []
    for f in chain:
        parent = f.parent_frame
        try:
            h = f.frame_element()
            s = h.evaluate("(e) => { const g = e.id ? '#' + CSS.escape(e.id) : null;"
                           " const n = e.getAttribute('name'); const nm = n ? e.tagName.toLowerCase() + '[name=\"' + n + '\"]' : null;"
                           " return [g, nm]; }")
            chosen = None
            for cand in s:
                if cand and parent.locator(cand).count() == 1:
                    chosen = cand
                    break
            if chosen is None:
                k = parent.locator("iframe,frame").evaluate_all("(els, t) => els.indexOf(t)", h)
                if k < 0:
                    return None
                chosen = f"iframe,frame >> nth={k}"
            specs.append(chosen)
        except Exception:  # noqa: BLE001
            return None
    if not specs:
        return None
    return specs[0] if len(specs) == 1 else specs


def child_frames(page) -> list:
    """Frames hijos (a cualquier profundidad) de ``page``; [] si no hay o falla."""
    try:
        return [f for f in page.frames if f != page.main_frame]
    except Exception:  # noqa: BLE001
        return []


def discover_frame(page, resolve) -> Optional[tuple]:
    """Busca el elemento en los frames hijos de ``page``. ``resolve(frame)`` devuelve un resultado o None (puede
    lanzar si es ambiguo dentro del frame). Con UNA sola coincidencia devuelve ``(spec_del_frame, resultado)``;
    con 0 o con varias (incluida una ambigüedad interna), None: dos frames iguales no se adivinan (RN-02)."""
    hits = []
    for f in child_frames(page):
        try:
            r = resolve(f)
        except Exception:  # noqa: BLE001 — ambiguo dentro del frame: cuenta como coincidencia no clara
            return None
        if r is not None:
            hits.append((f, r))
            if len(hits) > 1:
                return None
    if len(hits) != 1:
        return None
    spec = frame_spec(hits[0][0])
    return (spec, hits[0][1]) if spec else None
