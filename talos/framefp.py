"""Curar el ``frame`` cuando el propio ``<iframe>`` cambia de id o de clases (``Config.heal_frame``, encendido).

``Step.frame`` y ``Field.frame`` son el selector CSS del ``<iframe>`` (o una lista afuera->adentro). Si el sitio le
cambia el id, el paso fallaba y el campo salía ``None``. Aquí viven las dos piezas:

* **Huella del iframe** (:func:`iframe_fingerprint`): ruta de tags de sus ancestros, ``name``, ``title``, la RUTA de
  ``src`` (sin query ni fragmento), su posición entre los iframes hermanos y el encabezado que lo precede. Nunca
  valores de formularios ni la query. ``heal_fingerprint_text`` manda sobre ``title`` y el encabezado (como en la
  huella de los pasos): ``plain`` el texto, ``hashed`` un conjunto de hashes de palabras, ``none`` nada.
* **Curar** (:func:`resolve_frame`): si el selector declarado no aparece, los candidatos son los iframes del MISMO
  ORIGEN que el documento que los contiene, en ese nivel de anidamiento. Se elige (a) por la huella del iframe, con
  umbral y margen como los de paso (:mod:`talos.structfp`); si no hay huella, (b) el único candidato donde el paso o
  el campo resuelve (``probe``); o (c) el único iframe que hay. En cualquier otro caso se abstiene (RN-02): un dato
  jamás sale de otro iframe. Un iframe de otro origen nunca es candidato.

El runner nunca escribe la receta: lo curado y las huellas viajan en ``Step.frame_healed``/``frame_fp`` (y los de
``Field``), que el almacén aprendido (:mod:`talos.learned`) guarda aparte y que no entran al ``structural_hash``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from . import structfp

log = logging.getLogger("talos.framefp")

GRACE_MS = 3000          # lo que se espera al selector declarado antes de intentar curar
CAND_IFRAMES = "iframe,frame"
_MAX_CANDS = 40

_IFRAME_FP_JS = r"""(el) => {
  const t = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 60);
  const gen = s => !s || /ctl00|_ctl\d\d|\d{4,}|^:r/.test(s);
  const path = []; let p = el.parentElement;
  while (p && p.tagName && path.length < 4) { path.push(p.tagName.toLowerCase()); p = p.parentElement; }
  const doc = el.ownerDocument;
  const sib = [...doc.querySelectorAll('iframe,frame')]; const gi = sib.indexOf(el);
  let src = '';
  try {
    const u = new URL(el.getAttribute('src') || '', doc.baseURI);
    if (/^(https?|file):$/.test(u.protocol)) src = u.pathname.slice(0, 120);
  } catch (e) {}
  let head = '';
  for (const h of doc.querySelectorAll('h1,h2,h3,h4,h5,h6,legend,summary,[role=heading]')) {
    if (h.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) head = t(h.innerText || h.textContent);
  }
  const nm = el.getAttribute('name');
  return {path, name: (nm && !gen(nm)) ? nm : '', title: t(el.getAttribute('title') || el.getAttribute('aria-label')),
          src, head, pos: sib.length > 1 && gi >= 0 ? Math.round(100 * gi / (sib.length - 1)) / 100 : 0};
}"""

# selectores propuestos para un iframe (el primero que sea ÚNICO en su documento y apunte a ese elemento)
_IFRAME_SELS_JS = r"""(el) => {
  const gen = s => !s || /ctl00|_ctl\d\d|\d{4,}|^:r/.test(s);
  const esc = s => (window.CSS && CSS.escape) ? CSS.escape(s) : s;
  const out = []; const tag = el.tagName.toLowerCase();
  if (el.id && !gen(el.id)) out.push('#' + esc(el.id));
  const nm = el.getAttribute('name'); if (nm && !gen(nm) && !nm.includes('"')) out.push(tag + '[name="' + nm + '"]');
  const ti = el.getAttribute('title'); if (ti && !ti.includes('"')) out.push(tag + '[title="' + ti + '"]');
  const raw = (el.getAttribute('src') || '').split(/[?#]/)[0];
  if (raw && !raw.includes('"') && !/^(data|javascript|about):/i.test(raw)) out.push(tag + '[src^="' + raw + '"]');
  return out;
}"""

_TXT_KEYS = ("title", "head")


def iframe_fingerprint(handle, text: str = "plain") -> Optional[dict]:
    """Huella del elemento ``<iframe>`` (un ElementHandle). None si falla. ``text``: ``heal_fingerprint_text``."""
    try:
        fp = handle.evaluate(_IFRAME_FP_JS)
    except Exception as exc:  # noqa: BLE001
        log.debug("no se pudo tomar la huella del iframe (%s)", type(exc).__name__)
        return None
    if not isinstance(fp, dict):
        return None
    for k in _TXT_KEYS:
        v = fp.pop(k, "") or ""
        if text == "plain" and v:
            fp[k] = v
        elif text == "hashed" and v:
            fp[k + "h"] = sorted({structfp._wh(w) for w in structfp._words(v)})
        elif text == "none":
            fp["no" + k] = True
    return {k: v for k, v in fp.items() if v not in ("", [], None)} or None


# ---------------------------------------------------------------- puntuación
_WF = {"src": 2.0, "name": 1.5, "title": 1.5, "head": 1.5, "path": 1.0}     # rasgos de identidad
_WPOS = 1.0
_ID_KEYS = ("src", "name", "title", "head")


def _text_score(fp: dict, c: dict, k: str) -> Optional[float]:
    if (k + "h") in fp:                                    # guardado como hashes de palabras: Jaccard
        ha, hb = set(fp[k + "h"]), {structfp._wh(w) for w in structfp._words(c.get(k) or "")}
        return (len(ha & hb) / len(ha | hb)) if (ha or hb) else None
    if fp.get("no" + k):
        return None
    a, b = fp.get(k), c.get(k)
    if a and b:
        return max(0.0, (structfp._ratio(a, b) - 0.4) / 0.6)
    return 0.0 if a else None                              # quitado en el candidato = en contra; nuevo = ni a favor ni en contra


def score_iframe(fp: dict, c: dict) -> tuple:
    """``(puntaje_total, puntaje_de_identidad)`` 0..1 entre la huella guardada y un candidato. El de identidad no cuenta
    la posición: sirve para el margen (dos iframes gemelos solo distinguibles por su orden no se adivinan)."""
    num = den = 0.0
    for k, w in _WF.items():
        if k == "path":
            a, b = fp.get("path") or [], c.get("path") or []
            s = (structfp._lcs(a, b) / max(len(a), len(b))) if (a or b) else None
        elif k == "name":
            s = None if (not fp.get("name") or not c.get("name")) else (1.0 if fp["name"] == c["name"] else 0.0)
        elif k == "src":
            a, b = fp.get("src"), c.get("src")
            s = (1.0 if a == b else max(0.0, (structfp._ratio(a, b) - 0.4) / 0.6)) if (a and b) else (0.0 if a else None)
        else:
            s = _text_score(fp, c, k)
        if s is None:
            continue
        num += w * s
        den += w
    ident = num / den if den else 0.0
    if "pos" in fp:
        p = max(0.0, 1.0 - 6.0 * abs((fp.get("pos") or 0) - (c.get("pos") or 0)))
        return (num + _WPOS * p) / (den + _WPOS), ident
    return ident, ident


def _has_identity(fp: dict) -> bool:
    """Una huella sin ningún rasgo propio (solo ancestros y posición) no basta para buscar."""
    return any(fp.get(k) for k in ("src", "name", "title", "head", "titleh", "headh"))


def pick_by_fingerprint(fp: dict, cands: list, min_score: float = structfp.MIN_SCORE,
                        min_margin: float = structfp.MIN_MARGIN) -> Optional[tuple]:
    """``(índice, puntaje, margen)`` de la ganadora CLARA o None. Umbral sobre el puntaje total; margen sobre el de
    identidad (la posición sola no desempata)."""
    if not fp or not _has_identity(fp) or not cands:
        return None
    sc = sorted(((score_iframe(fp, c), i) for i, c in enumerate(cands)), key=lambda x: (-x[0][1], -x[0][0]))
    (tot, ident), best = sc[0]
    if tot < min_score:
        return None
    margin = ident - sc[1][0][1] if len(sc) > 1 else 1.0
    if margin < min_margin:
        return None
    return best, tot, margin


# ---------------------------------------------------------------- navegar un nivel
def _origin(url: str) -> Optional[str]:
    """Origen de una URL; None si hereda el del padre (about:blank, srcdoc)."""
    try:
        u = urlsplit(url or "")
    except ValueError:
        return "?"
    if u.scheme in ("", "about"):
        return None
    return f"{u.scheme}://{u.netloc}"


def _same_origin(parent_url: str, child_url: str) -> bool:
    c = _origin(child_url)
    if c is None:
        return True
    p = _origin(parent_url)
    return p is not None and p == c


def _enter(parent, sel: str, wait_ms: int) -> Optional[tuple]:
    """``(Frame, ElementHandle)`` del iframe que ``sel`` halla en ``parent``, o None. ``wait_ms`` > 0 espera a que
    aparezca; 0 solo mira ahora."""
    try:
        if wait_ms > 0:
            loc = parent.locator(sel).first
            loc.wait_for(state="attached", timeout=wait_ms)
            h = loc.element_handle(timeout=2000)
        else:
            h = parent.query_selector(sel)              # una sola ida al navegador (count + handle eran dos)
        cf = h.content_frame() if h is not None else None
        if cf is None:
            return None
        cf.wait_for_load_state("domcontentloaded", timeout=10000)
        return cf, h
    except Exception as exc:  # noqa: BLE001
        log.debug("no se entró al iframe (%s)", type(exc).__name__)
        return None


def selector_for_iframe(parent, handle) -> Optional[str]:
    """Selector CSS del iframe ``handle`` dentro de ``parent``: el primero ÚNICO que apunta a ese elemento (id, name,
    title, ruta de src); como último recurso su posición."""
    try:
        sels = handle.evaluate(_IFRAME_SELS_JS) or []
        for s in sels:
            try:
                ok = parent.locator(s).evaluate_all("(els, t) => els.length === 1 && els[0] === t", handle)
            except Exception:  # noqa: BLE001
                continue
            if ok:
                return s
        k = parent.locator(CAND_IFRAMES).evaluate_all("(els, t) => els.indexOf(t)", handle)
        return f"{CAND_IFRAMES} >> nth={k}" if isinstance(k, int) and k >= 0 else None
    except Exception:  # noqa: BLE001
        return None


def _candidates(parent) -> list:
    """Iframes del MISMO origen que ``parent``, en ese nivel: ``[(Frame, ElementHandle)]``."""
    out = []
    try:
        handles = parent.locator(CAND_IFRAMES).element_handles()[:_MAX_CANDS]
        purl = getattr(parent, "url", "") or ""
        for h in handles:
            cf = h.content_frame()
            if cf is not None and _same_origin(purl, getattr(cf, "url", "") or ""):
                out.append((cf, h))
    except Exception as exc:  # noqa: BLE001
        log.debug("no se pudieron listar los iframes (%s)", type(exc).__name__)
    return out


@dataclass
class Level:
    """Resultado de un nivel de la cadena: ``sel`` efectivo, cómo se obtuvo y la huella tomada (si cabe)."""
    sel: str
    how: str                              # 'declared' | 'cached' | 'healed'
    fp: Optional[dict] = None
    via: Optional[str] = None             # sólo 'healed': 'fingerprint' | 'probe' | 'single'
    score: Optional[float] = None
    margin: Optional[float] = None
    old: Optional[str] = None             # sólo 'healed': el selector que no apareció


@dataclass
class FrameRes:
    frame: Any = None                     # Frame de Playwright (el más interno) o None si no se halló
    levels: list = field(default_factory=list)

    @property
    def found(self) -> bool:
        return self.frame is not None

    def spec(self, declared: Any) -> Any:
        """El selector efectivo, con la forma del declarado (str o lista)."""
        sels = [lv.sel for lv in self.levels]
        return sels[0] if isinstance(declared, str) else sels

    @property
    def healed(self) -> list:
        return [lv for lv in self.levels if lv.how == "healed"]

    @property
    def changed(self) -> bool:
        """¿Algún nivel se resuelve por un selector distinto del declarado (curado ahora o ya cacheado)?"""
        return any(lv.how != "declared" for lv in self.levels)


def _align(v: Any, n: int) -> list:
    """``v`` (str, lista o None) como lista de ``n`` elementos (None donde falta)."""
    if v is None:
        return [None] * n
    xs = [v] if isinstance(v, str) else list(v)
    return (xs + [None] * n)[:n]


def _safe(fn: Optional[Callable], frame) -> bool:
    if fn is None:
        return False
    try:
        return bool(fn(frame))
    except Exception:  # noqa: BLE001
        return False


def _below(levels: list, k: int, probe: Optional[Callable]) -> Optional[Callable]:
    """``ok(frame)``: ¿lo que cuelga del nivel ``k`` (los selectores declarados de abajo y el ``probe`` en la hoja)
    resuelve dentro de ``frame``? None si no hay ``probe`` (la vía (b) no existe)."""
    if probe is None:
        return None
    if k == len(levels) - 1:
        return lambda fr: _safe(probe, fr)

    def ok(fr):
        cur = fr
        for s in levels[k + 1:]:
            hit = _enter(cur, s, 0)
            if hit is None:
                return False
            cur = hit[0]
        return _safe(probe, cur)
    return ok


def _heal_level(parent, fp: Optional[dict], below: Optional[Callable]) -> Optional[tuple]:
    """Elige el iframe de ``parent`` por (a) huella, (b) único donde ``below`` resuelve o (c) único iframe.
    ``(Frame, Handle, via, score, margin)`` o None (se abstiene)."""
    cands = _candidates(parent)
    if not cands:
        return None
    if fp:                                                         # (a)
        infos = [iframe_fingerprint(h, "plain") or {} for _cf, h in cands]    # en claro, sólo en memoria
        hit = pick_by_fingerprint(fp, infos)
        if hit is None:
            return None
        i, sc, mg = hit
        return cands[i][0], cands[i][1], "fingerprint", round(sc, 3), round(mg, 3)
    if below is not None:                                          # (b)
        ok = [c for c in cands if below(c[0])]
        if len(ok) == 1:
            return ok[0][0], ok[0][1], "probe", None, None
    if len(cands) == 1:                                            # (c)
        return cands[0][0], cands[0][1], "single", None, None
    return None


def resolve_frame(page, declared: Any, *, healed: Any = None, fps: Optional[list] = None,
                  probe: Optional[Callable] = None, text: str = "plain", wait_ms: int = 10000,
                  grace_ms: int = GRACE_MS) -> FrameRes:
    """Halla el ``Frame`` que cuelga de ``page`` siguiendo ``declared`` (selector o lista afuera->adentro), curando
    los niveles cuyo selector no aparece. Orden por nivel: el declarado (ya), el curado en caché (ya), el declarado
    esperando ``grace_ms``, curar, y por último el declarado esperando el resto de ``wait_ms`` (un iframe lento no se
    confunde con uno renombrado). ``healed``/``fps``: lo aprendido (misma forma que ``declared``). ``probe(frame)``:
    ¿el paso o campo resuelve dentro de ese frame? (vía (b) y niveles intermedios). Sin ``found``, nada se halló."""
    levels_decl = [declared] if isinstance(declared, str) else list(declared or [])
    n = len(levels_decl)
    hl, fl = _align(healed, n), (list(fps) + [None] * n)[:n] if fps else [None] * n
    res = FrameRes()
    parent = page
    for k, s in enumerate(levels_decl):
        got = None
        tried = [("declared", s)] + ([("cached", hl[k])] if hl[k] and hl[k] != s else [])
        for how, sel in tried:
            hit = _enter(parent, sel, 0)
            if hit:
                got = (hit, sel, how, None)
                break
        if got is None:
            hit = _enter(parent, s, grace_ms)
            if hit:
                got = (hit, s, "declared", None)
        if got is None:
            heal = _heal_level(parent, fl[k], _below(levels_decl, k, probe))
            if heal is not None:
                cf, h, via, sc, mg = heal
                new = selector_for_iframe(parent, h)
                if new:
                    got = ((cf, h), new, "healed", (via, sc, mg))
        if got is None and wait_ms > grace_ms:
            hit = _enter(parent, s, wait_ms - grace_ms)
            if hit:
                got = (hit, s, "declared", None)
        if got is None:
            res.frame = None
            return res
        (cf, h), sel, how, extra = got
        lv = Level(sel=sel, how=how, fp=iframe_fingerprint(h, text))
        if how == "healed" and extra:
            lv.via, lv.score, lv.margin, lv.old = extra[0], extra[1], extra[2], s
        res.levels.append(lv)
        parent = cf
    res.frame = parent
    return res


def merged_fps(old: Optional[list], res: FrameRes, n: int) -> Optional[list]:
    """Huellas a guardar: la nueva donde el nivel sirvió por su selector declarado o ya cacheado; la anterior donde
    se acaba de curar (una adivinanza no reescribe la huella: la envenenaría). None si no hay ninguna."""
    prev = (list(old) + [None] * n)[:n] if old else [None] * n
    out = []
    for k in range(n):
        lv = res.levels[k] if k < len(res.levels) else None
        out.append(lv.fp if (lv is not None and lv.how != "healed" and lv.fp) else prev[k])
    return out if any(out) else None
