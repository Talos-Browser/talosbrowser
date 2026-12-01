"""Localizadores autorreparables (self-healing).

Cuando un portal cambia su HTML, los selectores semánticos de :mod:`talos.locators`
pueden dejar de encontrar el campo o el botón. Este módulo añade una segunda
oportunidad: si ``smart_fill``/``smart_click`` fallan, inspeccionamos la página con
:func:`talos.inspect.inspect_page` y le pedimos a un :class:`ExtractionModel` que,
a partir de la estructura real (forms/inputs/botones), elija el ``name``/``id``/
selector CSS más probable para la descripción que buscamos. Luego actuamos con
``page.locator``.

Uso típico::

    from talos.healing import heal_fill, heal_click

    heal_fill(page, "Número de documento", "123456", model)
    heal_click(page, "Consultar", model)

Si no se pasa ``model``, se hace solo el intento ``smart_*`` y se devuelve su
resultado (sin reparación por LLM).
"""
from __future__ import annotations


import logging
import json
from typing import Any, Optional

from playwright.sync_api import Page
from pydantic import BaseModel, Field

from . import locators as L
from .inspect import inspect_page
from .models.base import ExtractionModel


class HealedLocator(BaseModel):
    """Decisión del modelo sobre qué elemento del DOM corresponde a la descripción.

    El campo de razonamiento va PRIMERO a propósito: al generarse antes que el
    selector, fuerza un pequeño "chain-of-thought" que mejora la elección
    (el modelo razona y luego concluye, no al revés).
    """

    razon: str = Field(
        description="Breve justificación de por qué este elemento corresponde a la "
                    "descripción buscada, citando label/name/id/placeholder.",
    )
    selector: str = Field(
        description="Selector CSS de Playwright que apunta al elemento elegido, "
                    "p. ej. '#cedula', 'input[name=\"q\"]' o 'button:has-text(\"Consultar\")'.",
    )
    confianza: float = Field(
        ge=0.0, le=1.0,
        description="Confianza entre 0 y 1 de que el selector es el correcto.",
    )


# Umbral mínimo de confianza para actuar sobre el selector propuesto por el
# modelo. Por debajo de esto preferimos fallar antes que tocar el elemento
# equivocado (p. ej. enviar el formulario por error).
_MIN_CONFIDENCE = 0.5


def _ask_model(
    page: Page,
    description: str,
    kind: str,
    model: ExtractionModel,
) -> Optional[HealedLocator]:
    """Inspecciona la página y pide al modelo el selector más probable.

    :param kind: ``"campo"`` o ``"botón"``; solo afina la instrucción al modelo.
    :returns: La decisión del modelo, o ``None`` si no se pudo obtener/validar.
    """
    try:
        info: dict[str, Any] = inspect_page(page)
    except Exception as _exc:
        logging.getLogger("talos.healing").debug("no se pudo inspeccionar la página para el self-heal (%s)", type(_exc).__name__)
        return None

    content = json.dumps(info, ensure_ascii=False, indent=2)
    instruction = (
        f"El usuario busca el {kind} descrito como: «{description}». "
        f"Analiza forms/inputs/buttons del CONTENIDO (estructura real del DOM) y "
        f"elige el elemento más probable. Devuelve un selector CSS de Playwright "
        f"válido (preferí #id o [name=\"...\"] si existen; para botones podés usar "
        f"'button:has-text(\"...\")'). Si ninguno encaja, usa confianza baja."
    )
    try:
        decision = model.extract(content, HealedLocator, instruction)
    except Exception as _exc:
        logging.getLogger("talos.healing").warning("el modelo falló al proponer un selector (%s)", type(_exc).__name__)
        return None
    if not isinstance(decision, HealedLocator):
        return None
    return decision


def heal_fill(
    page: Page,
    description: str,
    value: str,
    model: Optional[ExtractionModel] = None,
) -> bool:
    """Llena un campo, autorreparándose si el localizador semántico falla.

    Primero intenta :func:`talos.locators.smart_fill`. Si no encuentra el campo y
    se dispone de ``model``, inspecciona la página y le pide al modelo el selector
    más probable para ``description``, luego llena vía ``page.locator``.

    :param description: Descripción humana del campo (p. ej. "Número de documento").
    :param value: Valor a escribir.
    :param model: Modelo de extracción para la reparación. Si es ``None``, solo
        se intenta ``smart_fill`` y se devuelve su resultado.
    :returns: ``True`` si se llenó el campo; ``False`` en caso contrario.
    """
    if L.smart_fill(page, description, value):
        return True
    if model is None:
        return False

    decision = _ask_model(page, description, "campo", model)
    if decision is None or decision.confianza < _MIN_CONFIDENCE:
        return False
    try:
        loc = page.locator(decision.selector).first
        loc.fill(value)
        return True
    except Exception:
        return False


def heal_click(
    page: Page,
    description: str,
    model: Optional[ExtractionModel] = None,
) -> bool:
    """Hace clic en un elemento, autorreparándose si el localizador falla.

    Primero intenta :func:`talos.locators.smart_click`. Si no encuentra el
    elemento y se dispone de ``model``, inspecciona la página y le pide al modelo
    el selector más probable para ``description``, luego hace clic vía
    ``page.locator``.

    :param description: Descripción humana del botón/enlace (p. ej. "Consultar").
    :param model: Modelo de extracción para la reparación. Si es ``None``, solo
        se intenta ``smart_click`` y se devuelve su resultado.
    :returns: ``True`` si se hizo clic; ``False`` en caso contrario.
    """
    if L.smart_click(page, description):
        return True
    if model is None:
        return False

    decision = _ask_model(page, description, "botón", model)
    if decision is None or decision.confianza < _MIN_CONFIDENCE:
        return False
    try:
        loc = page.locator(decision.selector).first
        loc.click()
        return True
    except Exception:
        return False



class Resolved:
    """Resultado de resolver un selector: el ``selector`` + su ``source`` (cached|semantic|healed) + la ``signature``
    (huella multi-atributo del elemento, para detectar el 'match equivocado' al reusar el selector cacheado)."""
    __slots__ = ("selector", "source", "signature", "score", "margin")

    def __init__(self, selector: str, source: str, signature: Optional[dict] = None,
                 score: Optional[float] = None, margin: Optional[float] = None):
        self.selector = selector
        self.source = source
        self.signature = signature
        self.score = score        # puntaje de la candidata ganadora (huella estructural); None si la fuente no puntúa
        self.margin = margin      # ventaja sobre la segunda candidata; None si no aplica

    def __repr__(self) -> str:  # pragma: no cover
        return f"Resolved({self.selector!r}, {self.source!r})"


def _differ_much(a: str, b: str) -> bool:
    """¿Dos etiquetas difieren MUCHO? (ni una contiene a la otra ni se parecen: ratio < 0.7 sobre texto plegado)."""
    import difflib
    fa, fb = L._norm(a), L._norm(b)
    if not fa or not fb or fa in fb or fb in fa:
        return False
    return difflib.SequenceMatcher(None, fa, fb).ratio() < 0.7


def _sig_matches(saved: Optional[dict], current: Optional[dict], label_veto: bool = False) -> bool:
    """¿La firma GUARDADA sigue describiendo al elemento actual? True si no hay con qué refutar. Compara los
    atributos ESTABLES (tag obligatorio; type/name si ambos existen). label/placeholder pueden cambiar (locale)
    → no se exigen. Un mismatch = el selector apunta a OTRO elemento (rediseño reusó el id/clase).

    ``label_veto`` (opt-in, ``strict_locators``): además veta si la etiqueta (o, sin etiqueta en ninguna de las dos,
    el placeholder) existe en ambas firmas y difiere MUCHO: es lo único que delata la permuta de id+name. Costo
    conocido: una traducción completa de la etiqueta también veta (el paso se re-resuelve por semántica; si esa
    tampoco casa, se abstiene) — por eso no es el comportamiento por defecto."""
    if not saved or not current:
        return True
    if saved.get("tag") != current.get("tag"):
        return False
    for k in ("type", "name"):
        if saved.get(k) and current.get(k) and saved[k] != current[k]:
            return False
    if label_veto:
        pair = (("label", "label") if saved.get("label") and current.get("label")
                else ("ph", "ph") if not saved.get("label") and not current.get("label") else None)
        if pair and saved.get(pair[0]) and current.get(pair[1]) and _differ_much(saved[pair[0]], current[pair[1]]):
            return False
    return True


def _label_sigue_siendo(page, description: str, kind: str, cached_loc, cached_sig: Optional[dict]) -> bool:
    """La etiqueta del elemento cacheado difiere MUCHO de la guardada: ¿renombre (sigue siendo el mismo campo) o
    permuta (el id lo heredó OTRO)? Es renombre si la descripción ya no halla nada o halla ESTE mismo elemento; es
    permuta si la descripción halla un elemento DISTINTO. Ante cualquier duda, False (se re-resuelve)."""
    try:
        alt = (L.field(page, description, sig=cached_sig) if kind == "campo"
               else L.button(page, description, sig=cached_sig))
        if alt is None:
            return True
        return bool(cached_loc.evaluate("(el, o) => el === o", alt.element_handle()))
    except Exception:
        return False


def _stable_selector_from(loc) -> Optional[str]:
    """Deriva un selector CSS ESTABLE de un Locator (id, name, data-testid o aria-label). None si no tiene
    ninguno (no cacheable de forma confiable → mejor re-resolver que cachear algo frágil).

    IGNORA los id/name AUTOGENERADOS de ASP.NET WebForms (``ctl00_…``, ``_ctlNN``): cambian al mover un panel,
    así que cachearlos es cachear fragilidad — mejor re-resolver por semántica/ancla (el caso de los portales
    del Estado)."""
    try:
        return loc.evaluate(
            "el => {"
            "  if (!el || !el.getAttribute) return null;"
            "  const gen = s => !s || /ctl00|_ctl\\d\\d|_gvw?|dnn_ctr/.test(s);"   # id/name generado por ASP.NET
            "  if (el.id && !gen(el.id)) return '#' + CSS.escape(el.id);"
            "  const n = el.getAttribute('name'); if (n && !gen(n)) return el.tagName.toLowerCase() + '[name=\"' + n + '\"]';"
            "  const t = el.getAttribute('data-testid'); if (t) return '[data-testid=\"' + t + '\"]';"
            "  const a = el.getAttribute('aria-label'); if (a) return el.tagName.toLowerCase() + '[aria-label=\"' + a + '\"]';"
            "  return null;"
            "}"
        )
    except Exception:
        return None


def element_signature(loc) -> Optional[dict]:
    """Firma barata de un elemento (tag/type/name/placeholder/label) para detectar el 'match equivocado' al
    reusar un selector cacheado: si el sitio reusó ese id/selector para OTRO elemento, la firma cambia."""
    try:
        return loc.evaluate(_SIG_FN_JS)
    except Exception:
        return None


# Cuerpo JS de la firma (compartido por ``element_signature`` y el camino rápido del selector cacheado).
_SIG_BODY_JS = (
    "{tag: el.tagName,"
    " type: (el.getAttribute && el.getAttribute('type')) || null,"
    " name: (el.getAttribute && el.getAttribute('name')) || null,"
    " ph: (el.getAttribute && el.getAttribute('placeholder')) || null,"
    " label: (el.labels && el.labels[0]) ? el.labels[0].innerText.slice(0, 40) : null}"
)
_SIG_FN_JS = "el => el ? " + _SIG_BODY_JS + " : null"

# Camino feliz del selector cacheado en UNA ida y vuelta (antes: count + is_visible + evaluate = 3). Devuelve
# ``{n, vis, sig}`` del primer elemento. ``vis`` replica la regla de Playwright (visibility, checkVisibility, caja
# con área); ``vis`` es null si hay un caso dudoso (display:contents) y entonces se usa el camino lento.
_CACHED_FAST_JS = (
    "els => { if (!els.length) return {n: 0, vis: false, sig: null}; const el = els[0];"
    " const st = window.getComputedStyle(el);"
    " if (!st || st.display === 'contents') return {n: els.length, vis: null, sig: null};"
    " let vis = st.visibility === 'visible';"
    " if (vis && el.checkVisibility && !el.checkVisibility()) vis = false;"
    " if (vis) { const r = el.getBoundingClientRect(); vis = r.width > 0 && r.height > 0; }"
    " return {n: els.length, vis: vis, sig: vis ? " + _SIG_BODY_JS + " : null}; }"
)
# Interruptor del camino rápido (para el banco antes/después y para desactivarlo si hiciera falta).
CACHED_FAST_PATH = True


def _cached_fast(page, cached: str):
    """``(sig, True)`` si el selector cacheado casa un elemento VISIBLE (firma incluida) en una sola ida y vuelta;
    ``None`` si no se pudo decidir o no casa -> el llamador sigue por el camino de siempre (decide igual)."""
    if not CACHED_FAST_PATH:
        return None
    try:
        r = page.locator(cached).evaluate_all(_CACHED_FAST_JS)
        if isinstance(r, dict) and r.get("vis") is True and isinstance(r.get("sig"), dict):
            return r["sig"]
    except Exception:
        pass
    return None


# JS: enumera los elementos INTERACTIVOS visibles con un selector ESTABLE que derivamos NOSOTROS (no el LLM):
# id/name no-ASP.NET, data-testid, aria-label. Solo los que podemos seleccionar de forma fiable → el modelo
# ELIGE de esta lista (no ALUCINA un selector). Devuelve [{i, role, name, type, sel}].
_INTERACTIVE_JS = r"""
() => {
  const gen = s => !s || /ctl00|_ctl\d\d/.test(s);
  const esc = s => (window.CSS && CSS.escape) ? CSS.escape(s) : s;
  const sel = el => {
    if (el.id && !gen(el.id)) return '#' + esc(el.id);
    const n = el.getAttribute('name'); if (n && !gen(n)) return el.tagName.toLowerCase() + '[name="' + n + '"]';
    const t = el.getAttribute('data-testid'); if (t) return '[data-testid="' + t + '"]';
    const a = el.getAttribute('aria-label'); if (a) return el.tagName.toLowerCase() + '[aria-label="' + a + '"]';
    return null;
  };
  const name = el => {
    if (el.labels && el.labels[0]) return (el.labels[0].innerText || '').trim().slice(0, 60);
    return (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name')
            || (el.innerText || (/^(submit|button|reset)$/i.test(el.type || '') ? el.value : '') || '').trim().slice(0, 60) || '');
  };
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const out = []; let i = 0;
  for (const el of document.querySelectorAll('a[href],button,input,select,textarea,[role=button],[role=link],[onclick]')) {
    if (el.type === 'hidden' || !vis(el)) continue;
    const s = sel(el); if (!s) continue;
    out.push({ i: i++, role: (el.getAttribute('role') || el.tagName.toLowerCase()),
               name: name(el), type: el.getAttribute('type') || '', sel: s });
    if (i >= 60) break;
  }
  return out;
}
"""


def interactive_elements(page: Page, deep: bool = False) -> list:
    """Lista enumerada de interactivos VISIBLES con un selector estable derivado (AX-híbrido). [] si falla.

    ``deep=True`` (``Config.heal_deep_enum``): atraviesa el Shadow DOM abierto, sirve con ``Frame``/``FrameLocator`` y
    lista también los elementos sin id/name/testid/aria-label (selector rol+nombre o ``nth``); ver :mod:`talos.structfp`.
    Sin ``deep`` es la enumeración de siempre."""
    if deep:
        from .structfp import deep_interactive_elements
        return deep_interactive_elements(page)
    try:
        res = page.evaluate(_INTERACTIVE_JS)
        return res if isinstance(res, list) else []
    except Exception:  # noqa: BLE001
        return []


class _Choice(BaseModel):
    """Elección del modelo: el ÍNDICE de un elemento de la lista (no un selector redactado → sin alucinación)."""
    razon: str = Field(description="Por qué ese elemento corresponde a la descripción (rol/nombre).")
    index: int = Field(description="Índice del elemento elegido de la LISTA, o -1 si ninguno encaja.")
    confianza: float = Field(ge=0.0, le=1.0)


def _choose_element(page: Page, description: str, kind: str, model: ExtractionModel, deep: bool = False) -> Optional[str]:
    """Self-heal por ELECCIÓN (no por redacción): enumera los interactivos y el modelo elige el índice; se usa
    el selector que NOSOTROS derivamos (válido por construcción). Devuelve el selector o None."""
    els = interactive_elements(page, deep=True) if deep else interactive_elements(page)
    if not els:
        return None
    listado = "\n".join(f"[{e['i']}] {e.get('role','')} «{e.get('name','')}»"
                        + (f" type={e['type']}" if e.get("type") else "") for e in els)
    instr = (f"El usuario busca el {kind}: «{description}». Elige de la LISTA el índice del elemento que MEJOR "
             f"corresponde por su ROL y NOMBRE. Si ninguno encaja, index=-1.")
    try:
        ch = model.extract("ELEMENTOS INTERACTIVOS:\n" + listado, _Choice, instr)
    except Exception as _exc:  # noqa: BLE001
        logging.getLogger("talos.healing").warning("el modelo falló al elegir un elemento (%s)", type(_exc).__name__)
        return None
    if not isinstance(ch, _Choice) or ch.index < 0 or ch.confianza < _MIN_CONFIDENCE:
        return None
    chosen = next((e for e in els if e.get("i") == ch.index), None)
    if deep and chosen:
        from .structfp import resolve_deep_selector
        return resolve_deep_selector(page, chosen)
    if not chosen or not chosen.get("sel"):
        return None
    try:
        probe = page.locator(chosen["sel"])
        if probe.count() > 0 and probe.first.is_visible():
            return chosen["sel"]
    except Exception:  # noqa: BLE001
        pass
    return None


# --- Verificación del selector 'healed' (``Config.verify_llm_heal``) --------------------------------------
_JS_PROPS = r"""el => {
  const tag = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
  const role = (el.getAttribute('role') || '').toLowerCase();
  const cea = el.getAttribute('contenteditable');
  const ce = cea !== null && cea.toLowerCase() !== 'false';
  let ptr = false; try { ptr = getComputedStyle(el).cursor === 'pointer'; } catch (e) {}
  return {tag, type, role, ce, dis: !!el.disabled, ro: !!el.readOnly, onclick: el.hasAttribute('onclick'),
          tab: el.hasAttribute('tabindex'), href: el.hasAttribute('href'), ptr};
}"""
_NO_TEXTO = {"checkbox", "radio", "button", "submit", "reset", "image", "file", "hidden", "range", "color"}
_ROLES_CLIC = {"button", "link", "menuitem", "tab", "checkbox", "radio", "switch", "option", "menuitemcheckbox",
               "menuitemradio", "treeitem"}


def _compat_type(p: dict, action: Optional[str]) -> Optional[str]:
    """None si el elemento (``p`` = propiedades) sirve para ``action``; si no, el motivo. Acción desconocida = sin veto."""
    tag, typ, role = p.get("tag"), p.get("type"), p.get("role")
    nombre = f"{tag}[{typ}]" if typ else str(tag)
    if p.get("dis"):
        return "deshabilitado"
    if action in ("fill", "date", "pick"):
        if p.get("ro") and tag != "select":
            return "solo lectura"
        if (tag == "input" and typ not in _NO_TEXTO) or tag == "textarea" or p.get("ce") \
                or role in ("textbox", "searchbox", "combobox"):
            return None
        return f"no admite texto ({nombre})"
    if action == "select":
        return None if tag == "select" or role in ("combobox", "listbox") else f"no es un select ({nombre})"
    if action == "check":
        return None if (tag == "input" and typ in ("checkbox", "radio")) or role in ("checkbox", "radio", "switch") \
            else f"no es casilla ({nombre})"
    if action == "upload":
        return None if tag == "input" and typ == "file" else f"no es input file ({nombre})"
    if action == "click":
        entrada = tag in ("input", "select", "textarea")
        if tag in ("button", "summary") or (tag == "a" and p.get("href")) or role in _ROLES_CLIC \
                or (tag == "input" and typ in ("button", "submit", "reset", "image", "checkbox", "radio")) \
                or p.get("onclick") or (not entrada and (p.get("tab") or p.get("ptr"))):
            return None
        return f"no es clicable ({nombre})"
    return None


def verify_healed(root, selector: str, action: Optional[str] = None,
                  cached_sig: Optional[dict] = None, fingerprint: Optional[dict] = None) -> tuple:
    """Verificación barata y determinista de un selector que propuso el LLM (``Config.verify_llm_heal``):
    ``(ok, motivo)``. (1) el elemento es compatible con la acción (``fill``→texto/textarea/contenteditable,
    ``select``→select/combobox, ``click``→clicable, ``check``→casilla); (2) si el paso tenía firma cacheada, mismo
    tag (y mismo type si ambos lo tienen). RN-02: ante un error al comprobar, NO se acepta. El ``expect`` del
    paso es una poscondición (se evalúa tras actuar) y lo exige el runner."""
    try:
        el = root.locator(selector).first
        props = el.evaluate(_JS_PROPS)
        sig = element_signature(el)
    except Exception as exc:  # noqa: BLE001
        return False, f"no verificable ({type(exc).__name__})"
    if not isinstance(props, dict):
        return False, "no verificable"
    why = _compat_type(props, (action or "").lower() or None)
    if why:
        return False, "tipo incompatible con la acción: " + why
    if cached_sig and sig:
        if str(cached_sig.get("tag", "")).lower() != str(sig.get("tag", "")).lower():
            return False, f"firma distinta: tag {cached_sig.get('tag')} -> {sig.get('tag')}"
        if cached_sig.get("type") and sig.get("type") and cached_sig["type"] != sig["type"]:
            return False, f"firma distinta: type {cached_sig['type']} -> {sig['type']}"
    if fingerprint:                  # con la huella guardada (heal_fingerprint): ¿otro del MISMO tipo encaja bastante mejor?
        from .structfp import fingerprint_veto
        why = fingerprint_veto(root, selector, fingerprint)
        if why:
            return False, why
    return True, "ok"


def _heal_candidate(page, sel: str, verify: bool, action: Optional[str], cached_sig: Optional[dict],
                    trace: Optional[list], fingerprint: Optional[dict] = None) -> "Optional[Resolved]":
    """Sondea un candidato 'healed' (visible) y, con ``verify``, lo somete a :func:`verify_healed`. Anota en
    ``trace`` (lista del llamador) cada comprobación: selector, ok y motivo."""
    try:
        probe = page.locator(sel)
        if not (probe.count() > 0 and probe.first.is_visible()):
            return None
    except Exception:  # noqa: BLE001
        return None
    if verify:
        ok, why = verify_healed(page, sel, action, cached_sig, fingerprint)
        if trace is not None:
            trace.append({"selector": sel, "ok": ok, "motivo": why})
        if not ok:
            return None
    return Resolved(sel, "healed", element_signature(probe.first))


def resolve_by_fingerprint(root, fingerprint: dict) -> "Optional[Resolved]":
    """Peldaño de la huella estructural (``Config.heal_fingerprint``): puntúa las candidatas del DOM vivo de ``root``
    con umbral Y margen y devuelve la ganadora CLARA como :class:`Resolved` ('fingerprint'), o None (se abstiene)."""
    from .structfp import fingerprint_pick
    hit = fingerprint_pick(root, fingerprint)
    if hit:
        try:
            probe = root.locator(hit["selector"])
            if probe.count() == 1 and probe.first.is_visible():
                return Resolved(hit["selector"], "fingerprint", element_signature(probe.first),
                                score=hit.get("score"), margin=hit.get("margin"))
        except Exception:
            pass
    return None


def resolve_selector_discover(page, root, description: str, kind: str = "campo",
                              model: Optional[ExtractionModel] = None, cached: Optional[str] = None,
                              cached_sig: Optional[dict] = None, strict: bool = False,
                              fingerprint: Optional[dict] = None, deep: bool = False,
                              verify_heal: bool = False, action: Optional[str] = None,
                              trace: Optional[list] = None) -> tuple:
    """Como :func:`resolve_selector` para un paso SIN ``frame`` declarado (``Config.heal_fingerprint``). Devuelve
    ``(frame_spec | None, Resolved | None)``; el selector de ``Resolved`` es relativo al frame si ``frame_spec`` no es None.
    Orden (evidencia fuerte antes que débil, el LLM al final):

      1. cacheado/semántico en la página;
      2. cacheado/semántico en los iframes hijos: una sola coincidencia, si no se abstiene;
      3. huella estructural en la página y en los iframes: UNA sola ganadora clara en total (con dos sitios
         plausibles no se adivina);
      4. LLM (si hay ``model``), en la página.
    """
    from .structfp import child_frames, discover_frame, frame_spec
    kw: dict[str, Any] = dict(cached=cached, cached_sig=cached_sig, strict=strict)
    vk: dict[str, Any] = dict(verify_heal=verify_heal, action=action, trace=trace)
    try:
        r = resolve_selector(root, description, kind=kind, model=None, deep=deep, **kw)
    except L.AmbiguousLocator:
        if not fingerprint:
            raise
        return None, resolve_selector(root, description, kind=kind, model=model, fingerprint=fingerprint, deep=deep, **vk, **kw)
    if r is not None:
        return None, r
    hit = discover_frame(page, lambda f: resolve_selector(f, description, kind=kind, model=None, **kw))
    if hit:
        return hit
    if fingerprint:
        hits = []
        rm = resolve_by_fingerprint(root, fingerprint)
        if rm is not None:
            hits.append((None, rm))
        for f in child_frames(page):
            rf = resolve_by_fingerprint(f, fingerprint)
            if rf is not None:
                hits.append((f, rf))
        if len(hits) == 1:
            f, rr = hits[0]
            if f is None:
                return None, rr
            spec = frame_spec(f)
            if spec:
                return spec, rr
    if model is not None:
        return None, resolve_selector(root, description, kind=kind, model=model, deep=deep, verify_fp=fingerprint,
                                      **vk, **kw)
    return None, None


def resolve_selector(page: Page, description: str, kind: str = "campo",
                     model: Optional[ExtractionModel] = None, cached: Optional[str] = None,
                     cached_sig: Optional[dict] = None, strict: bool = False,
                     fingerprint: Optional[dict] = None, deep: bool = False,
                     verify_heal: bool = False, action: Optional[str] = None,
                     trace: Optional[list] = None, verify_fp: Optional[dict] = None) -> "Optional[Resolved]":
    """Resuelve un selector USABLE para ``description``, barato→caro, con su PROCEDENCIA y su HUELLA:

      1. ``cached`` — si aún casa un elemento VISIBLE **y su firma coincide con ``cached_sig``** (no apunta a
         OTRO elemento tras un rediseño) → source 'cached'.
      2. Locator SEMÁNTICO → selector estable derivado, ÚNICO y visible → 'semantic'.
      3. Self-heal por LLM (si hay ``model``): elige el selector del DOM, exigiendo VISIBLE → 'healed'.

    Devuelve :class:`Resolved` (selector + source + signature) o ``None``. NO actúa. El runner cachea
    ``.selector`` + ``.signature`` y usa ``.source`` para medir cuántas veces pagó LLM.

    Con VARIAS candidatas semánticas gana la de nombre exacto y luego la que casa con ``cached_sig`` (siempre).
    ``strict=True`` (``Config.strict_locators``): si aún quedan varias lanza :class:`talos.locators.AmbiguousLocator`
    (nunca ``.first`` a ciegas, tampoco delega en el LLM) y la firma cacheada veta también por etiqueta.

    ``fingerprint`` (``Config.heal_fingerprint``): huella estructural guardada del paso. Si cacheado y semántico
    fallan, se puntúan las candidatas del DOM vivo (umbral Y margen; sin ganadora clara se abstiene) ANTES del
    LLM -> source 'fingerprint'. Con ``strict`` y una ambigüedad semántica, la huella puede desempatar; si no,
    la ambigüedad se propaga igual. ``deep`` (``Config.heal_deep_enum``): enumeración profunda para el LLM.

    ``verify_heal`` (``Config.verify_llm_heal``): un candidato del LLM ('healed') solo se acepta si pasa
    :func:`verify_healed` (tipo compatible con ``action``, firma cacheada); si no, se descarta, se prueba el
    siguiente candidato (la redacción de respaldo) o se devuelve None. ``trace`` recibe cada comprobación.
    Con ``verify_heal`` y una huella (``fingerprint`` o ``verify_fp``), la verificación también descarta la elección
    si otro elemento encaja claramente mejor con la huella (:func:`talos.structfp.fingerprint_veto`)."""
    veto_fp = fingerprint or verify_fp
    if cached:
        try:
            loc: Any = page.locator(cached)
            fast = _cached_fast(page, cached)
            if fast is not None or (loc.count() > 0 and loc.first.is_visible()):
                sig = fast if fast is not None else element_signature(loc.first)
                if _sig_matches(cached_sig, sig) and (
                        not strict or _sig_matches(cached_sig, sig, label_veto=True)
                        or _label_sigue_siendo(page, description, kind, loc.first, cached_sig)):
                    return Resolved(cached, "cached", sig)     # la firma guardada aún describe este elemento
                # firma distinta → el selector apunta a OTRO elemento; NO aceptar, re-resolver por semántica.
        except Exception:
            pass
    amb: Optional[L.AmbiguousLocator] = None
    try:
        if kind == "campo":
            loc = L.field(page, description, sig=cached_sig, strict=strict)
        else:
            loc = L.button(page, description, sig=cached_sig, strict=strict)
    except L.AmbiguousLocator as exc:
        if not fingerprint:
            raise                                  # sin huella: exactamente como antes
        amb, loc = exc, None
    if loc is not None:
        sel = _stable_selector_from(loc)
        if sel:
            try:
                probe = page.locator(sel)
                if probe.count() == 1 and probe.first.is_visible():
                    return Resolved(sel, "semantic", element_signature(probe.first))
            except Exception:
                pass
    if fingerprint:
        r = resolve_by_fingerprint(page, fingerprint)
        if r is not None:
            return r
        if amb is not None:
            raise amb                               # la huella tampoco desempata: se abstiene
    if model is not None:
        # (3a) ELEGIR de la lista enumerada (selector derivado por nosotros → sin alucinación). Preferido.
        chosen = _choose_element(page, description, kind, model, deep=deep)
        if chosen:
            r = _heal_candidate(page, chosen, verify_heal, action, cached_sig, trace, veto_fp)
            if r is not None:
                return r
        # (3b) respaldo: que el modelo REDACTE un selector (patrón viejo) si la enumeración no bastó (o si la
        # verificación descartó la elección). Con ``verify_heal`` pasa por la misma verificación.
        decision = _ask_model(page, description, kind, model)
        if decision is not None and decision.confianza >= _MIN_CONFIDENCE:
            r = _heal_candidate(page, decision.selector, verify_heal, action, cached_sig, trace, veto_fp)
            if r is not None:
                return r
    return None
