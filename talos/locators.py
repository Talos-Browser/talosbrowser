"""Localizadores semánticos: escribir scrapers cortos y robustos.

En vez de selectores frágiles, describes lo que buscas y Talos prueba varias
estrategias (label, placeholder, role, name, id) tolerantes a HTML sucio de
portales viejos. Esto es lo que hace que escribir una fuente sea trivial:

    from talos import locators as L
    L.smart_fill(page, "Número de documento", "123")
    L.smart_click(page, "Consultar")
"""
from __future__ import annotations

import logging
import re
import unicodedata
from typing import Callable, Optional

from playwright.sync_api import Locator, Page

from .errors import TalosError


class AmbiguousLocator(TalosError, LookupError):
    """Varias candidatas visibles y nada las desempata (solo con ``strict=True``): el paso se abstiene en vez de
    actuar sobre ``.first`` a ciegas (RN-02). ``candidates`` describe cada una (tag/type/name/id/etiqueta)."""

    def __init__(self, what: str, candidates: list):
        self.what = what
        self.candidates = candidates
        det = "; ".join(candidates) or "?"
        super().__init__(f"{what!r} es ambiguo: {len(candidates)} candidatas visibles ({det})")


_MAX_CAND = 25            # tope de candidatas que se inspeccionan por estrategia (solo cuando hay más de una)

_NAMES_JS = """el => { const t = s => (s || '').replace(/\\s+/g, ' ').trim(); const n = [];
  if (el.labels) for (const l of el.labels) n.push(t(l.innerText));
  for (const a of ['placeholder', 'aria-label', 'title']) { const v = el.getAttribute && el.getAttribute(a); if (v) n.push(t(v)); }
  const ty = (el.getAttribute && el.getAttribute('type')) || '';
  if (el.tagName === 'INPUT' && /^(submit|button|reset)$/i.test(ty)) n.push(t(el.value));
  if (el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA' && el.tagName !== 'SELECT') n.push(t(el.innerText || el.textContent));
  return {names: n.filter(Boolean).slice(0, 8), tag: el.tagName.toLowerCase(), type: ty || null,
          name: (el.getAttribute && el.getAttribute('name')) || null, id: el.id || null}; }"""


def _norm(text: str) -> str:
    """Forma comparable de un nombre accesible: sin tildes, mayúsculas, signos ni espacios repetidos."""
    return re.sub(r"[^a-z0-9]+", " ", _fold(text)).strip()


def _describe(info: Optional[dict]) -> str:
    if not info:
        return "?"
    bits = [info.get("tag") or "?"]
    for k in ("type", "name", "id"):
        if info.get(k):
            bits.append(f"{k}={info[k]}")
    if info.get("names"):
        bits.append("«" + str(info["names"][0])[:40] + "»")
    return " ".join(bits)


def _pick(loc: Locator, label: Optional[str], sig: Optional[dict], strict: bool) -> Locator:
    """De un Locator con VARIAS coincidencias visibles, la que corresponde (en este orden):
      1. la de nombre accesible IGUAL a ``label`` (la exacta gana a las parciales: «Documento» frente a
         «Documento del acudiente»);
      2. la que casa con la ``sig`` (firma cacheada del paso: tag/type/name; label/ph solo para desempatar);
      3. si aún hay varias: ``strict`` -> :class:`AmbiguousLocator`; si no, la primera del DOM (comportamiento previo).
    Con una sola candidata visible devuelve ``loc.first`` sin más (camino barato, idéntico al de siempre)."""
    try:
        n = min(loc.count(), _MAX_CAND)
    except Exception:
        return loc.first
    vis = []
    for i in range(n):
        try:
            if loc.nth(i).is_visible():
                vis.append(loc.nth(i))
        except Exception:
            continue
    if len(vis) <= 1:
        return loc.first
    infos: dict = {}

    def info(c):
        k = id(c)
        if k not in infos:
            try:
                infos[k] = c.evaluate(_NAMES_JS)
            except Exception:
                infos[k] = None
        return infos[k]

    if label:
        want = _norm(label)
        exact = [c for c in vis if want and any(_norm(x) == want for x in ((info(c) or {}).get("names") or []))]
        if exact:
            vis = exact
    if len(vis) > 1 and sig:
        from .healing import _sig_matches, element_signature
        sigs = {id(c): element_signature(c) for c in vis}
        keep = [c for c in vis if _sig_matches(sig, sigs[id(c)])]
        if keep:
            vis = keep
        if len(vis) > 1:                      # desempate: la que comparte MÁS rasgos con la firma guardada
            def parecido(c):
                cur = sigs[id(c)] or {}
                return sum(1 for k in ("type", "name", "ph", "label") if sig.get(k) and sig.get(k) == cur.get(k))
            best = max(parecido(c) for c in vis)
            top = [c for c in vis if parecido(c) == best]
            if best > 0 and len(top) < len(vis):
                vis = top
    if len(vis) == 1 or not strict:
        return vis[0]
    raise AmbiguousLocator(label or "?", [_describe(info(c)) for c in vis[:8]])


def _first_visible(candidates: list[Callable[[], Locator]], label: Optional[str] = None,
                   sig: Optional[dict] = None, strict: bool = False) -> Optional[Locator]:
    for make in candidates:
        try:
            loc = make()
            if loc.count() > 0 and loc.first.is_visible():
                return _pick(loc, label, sig, strict)
        except AmbiguousLocator:
            raise
        except Exception:
            continue
    return None


log = logging.getLogger("talos.locators")


def _fold(text: str) -> str:
    """Minúsculas y sin tildes («Número» → «numero»): la comparación de etiquetas no depende de ellas."""
    d = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in d if unicodedata.category(c) != "Mn").lower()


def _key(label: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _fold(label))


# XPath: pliega tildes y mayúsculas del texto del DOM para compararlo con la etiqueta ya plegada.
_XP_FROM = "ABCDEFGHIJKLMNOPQRSTUVWXYZÁÉÍÓÚÜÑáéíóúüñ"
_XP_TO = "abcdefghijklmnopqrstuvwxyzaeiouunaeiouun"


def _xp_fold(expr: str) -> str:
    return f"translate({expr}, '{_XP_FROM}', '{_XP_TO}')"


def _xp_lit(text: str) -> str:
    """Literal XPath seguro (maneja comillas simples/dobles)."""
    if "'" not in text:
        return f"'{text}'"
    if '"' not in text:
        return f'"{text}"'
    return "concat(" + ", \"'\", ".join(f"'{p}'" for p in text.split("'")) + ")"


def _by_label_text(page: Page, label: str) -> Locator:
    """Campo cuyo <label> (for= o envolvente) contiene ``label`` sin importar tildes ni mayúsculas."""
    lit = _xp_lit(_fold(label))
    cond = f"contains({_xp_fold('normalize-space(.)')}, {lit})"
    return page.locator(
        f"xpath=//*[(self::input or self::textarea) and @id = //label[{cond}]/@for] | "
        f"//label[{cond}]//input | //label[{cond}]//textarea")


def field(page: Page, label: str, *, sig: Optional[dict] = None, strict: bool = False) -> Optional[Locator]:
    """Encuentra un campo de entrada por etiqueta/placeholder/role/name/id. Con varias coincidencias gana la de
    nombre exacto y luego la que casa con ``sig``; ``strict=True`` lanza :class:`AmbiguousLocator` si siguen varias."""
    k = _key(label)
    return _first_visible([
        lambda: page.get_by_label(label, exact=False),
        lambda: page.get_by_placeholder(label),
        lambda: page.get_by_role("textbox", name=label),
        lambda: page.locator(f'input[name*="{k}" i]'),
        lambda: page.locator(f'input[id*="{k}" i]'),
        lambda: page.locator(f'input[aria-label*="{label}" i]'),
        lambda: _by_label_text(page, label),                 # label/placeholder sin tilde ↔ con tilde
        lambda: _by_attr_folded(page, "placeholder", label),
        lambda: _by_attr_folded(page, "aria-label", label),
    ], label, sig, strict)


def _by_attr_folded(page: Page, attr: str, label: str) -> Locator:
    lit = _xp_lit(_fold(label))
    return page.locator(
        f"xpath=//*[(self::input or self::textarea) and contains({_xp_fold('@' + attr)}, {lit})]")


def button(page: Page, text: str, *, sig: Optional[dict] = None, strict: bool = False) -> Optional[Locator]:
    """Encuentra un botón/enlace por su texto visible (misma desambiguación que :func:`field`)."""
    return _first_visible([
        lambda: page.get_by_role("button", name=text),
        lambda: page.get_by_role("link", name=text),
        lambda: page.locator(f'button:has-text("{text}")'),
        lambda: page.locator(f'input[type=submit][value*="{text}" i]'),
        lambda: page.locator(f'a:has-text("{text}")'),
        lambda: page.get_by_text(text, exact=False),
        lambda: _button_folded(page, text),                  # «Busqueda» ↔ «Búsqueda» (solo si lo demás falló)
    ], text, sig, strict)


def _button_folded(page: Page, text: str) -> Locator:
    """Botón, enlace o submit cuyo texto (o ``value``) contiene ``text`` sin importar tildes ni mayúsculas."""
    lit = _xp_lit(_fold(text))
    txt = f"contains({_xp_fold('normalize-space(.)')}, {lit})"
    val = f"contains({_xp_fold('@value')}, {lit})"
    return page.locator(
        f"xpath=//button[{txt}] | //a[{txt}] | //*[@role='button'][{txt}] | "
        f"//input[(@type='submit' or @type='button')][{val}]")


def smart_fill(page: Page, label: str, value: str, *, strict: bool = False, sig: Optional[dict] = None,
               strict_locators: bool = False) -> bool:
    """Llena un campo localizado semánticamente (insensible a tildes y mayúsculas). Si no lo encuentra:
    ``log.warning`` y devuelve False; con ``strict=True`` lanza ``LookupError`` (para no seguir con el campo
    vacío y dar un resultado «ok» de una consulta vacía)."""
    loc = field(page, label, sig=sig, strict=strict_locators)
    if loc is None:
        msg = f"smart_fill: no se encontró el campo {label!r} (label/placeholder/name/id)"
        log.warning(msg)
        if strict:
            raise LookupError(msg)
        return False
    loc.fill(value)
    return True


def smart_click(page: Page, text: str, *, strict: bool = False, sig: Optional[dict] = None,
                strict_locators: bool = False) -> bool:
    """Hace clic en un botón/enlace por texto (insensible a tildes y mayúsculas). Si no lo encuentra:
    ``log.warning`` y devuelve False; con ``strict=True`` lanza ``LookupError``."""
    loc = button(page, text, sig=sig, strict=strict_locators)
    if loc is None:
        msg = f"smart_click: no se encontró el botón o enlace {text!r}"
        log.warning(msg)
        if strict:
            raise LookupError(msg)
        return False
    loc.click()
    return True


def select_field(page: Page, label: str, *, sig: Optional[dict] = None, strict: bool = False) -> Optional[Locator]:
    """Localiza el ``<select>`` por etiqueta/name/id (para actuar Y luego RELEER el mismo elemento)."""
    k = _key(label)
    return _first_visible([
        lambda: page.get_by_label(label, exact=False),
        lambda: page.locator(f'select[name*="{k}" i]'),
        lambda: page.locator(f'select[id*="{k}" i]'),
    ], label, sig, strict)


def smart_select(page: Page, label: str, value: str) -> bool:
    """Selecciona una opción en un <select> localizado por etiqueta/name/id."""
    loc = select_field(page, label)
    if loc is None:
        return False
    try:
        loc.select_option(label=value)
    except Exception:
        loc.select_option(value)
    return True
