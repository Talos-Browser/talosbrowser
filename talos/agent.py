"""Modo AGENTE (Fase 4): AUTORÍA + REPARACIÓN de recetas — el agente NUNCA es el runtime.

Dos trabajos, un principio:

  - **explore(objetivo, url)** → EXPLORA el sitio hacia un objetivo y EMITE una :class:`talos.recipe.Recipe`.
  - **repair(receta, fallo)** → cuando el :class:`talos.runner.RecipeRunner` + self-heal ya NO pudieron, el
    agente mira la página viva y PARCHEA la receta (nuevo selector / reemplazo / inserción de paso).

Una vez emitida la receta, el que corre es el runner determinista (barato, sin LLM): el agente paga el modelo
UNA vez —al autor/reparar— y la receta luego corre gratis. Es lo contrario a un "agente que scrapea en vivo".

**Guardia read-only** (``allow_mutation=False`` por defecto): explorando un sitio ajeno el agente REHÚSA
acciones destructivas (borrar/pagar/publicar/enviar solicitud…). Buscar/consultar SÍ está permitido (es lectura).
Doble red: (1) el modelo autodeclara ``mutating`` y (2) una lista-negra de textos destructivos. Generaliza la
la regla «explorar es solo lectura» a cualquier proyecto.

Límite conocido de la guardia: un PRESS Enter sobre un input ENVÍA el formulario sin texto de botón (la 2ª
red lee el value tecleado, no "enviar") → ese caso queda solo bajo la autodeclaración ``mutating`` del modelo;
los buscadores lo necesitan, por eso no se prohíbe PRESS en bloque.

Todo el I/O estructurado del agente va por ``model.extract(contenido, schema)`` — el MISMO protocolo
:class:`~talos.models.base.ExtractionModel` que ya usa la escalera y el self-heal. No hay protocolo nuevo.
El núcleo (``_drive``/``_verify_fields``/``_apply_repair``) es PURO sobre un ``page``+``model`` → testeable
con fakes, sin red ni navegador real.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, List, Optional

from pydantic import BaseModel, Field as PField

from .config import OBSERVACIONES_EXPLORE, Config, Headless
from .extract import page_to_markdown
from .healing import resolve_selector
from .models.base import ExtractionModel
from .recipe import (ACTIONS, CLICK, FILL, GOTO, MUTATING_ACTIONS, PRESS, SELECT, WAIT, Field, Recipe, Step,
                     render_template, unresolved_placeholders)
from .errors import TalosError

if TYPE_CHECKING:
    from .runner import RunResult
    from .survey import SiteManual

log = logging.getLogger("talos.agent")

# Acciones de navegación que el agente puede decidir (además de las señales arrived/give_up).
_NAV_ACTIONS = {GOTO, FILL, CLICK, SELECT, PRESS, WAIT}
_ARRIVED, _GIVE_UP = "arrived", "give_up"
_SCROLL = "scroll"          # solo en el modo indexado: desplaza la página (no genera paso de receta)

class ReadOnlyViolation(TalosError, RuntimeError):
    """Se intentó una acción que MUTA estado en modo solo-lectura (la guardia la frenó)."""


# Lista-negra de intención DESTRUCTIVA (guardia read-only). Buscar/consultar/ver/ordenar NO están: son
# lectura y el scraping las necesita. Se compara por FRONTERA DE PALABRA (\b) sobre el texto normalizado
# (sin tildes, minúsculas) — así "Enviar"/"Submit"/"Add" SÍ casan, pero "contriBUYente"/"créditos"(edit)/
# "ordenar" NO (el bug de substring que bloqueaba lectura legítima del dominio estatal).
_DESTRUCTIVE_WORDS = (
    # ES — infinitivos + conjugaciones/imperativos comunes de botón
    "eliminar", "elimina", "elimine", "borrar", "borra", "borre", "quitar", "quita",
    "pagar", "paga", "pague", "pago", "comprar", "compra", "compre", "checkout",
    "publicar", "publica", "publique", "crear", "crea", "cree", "registrar", "registra",
    "registre", "registrarse", "inscribir", "inscribirse", "inscribe",
    "actualizar", "actualiza", "actualice", "guardar", "guarda", "guarde",
    "modificar", "modifica", "modifique", "editar", "edita", "edite",
    "confirmar", "confirma", "confirme", "aprobar", "aprueba", "apruebe",
    "rechazar", "rechaza", "rechace", "cancelar", "cancela", "cancele",
    "transferir", "transfiere", "donar", "dona", "done", "suscribir", "suscribirse", "suscribe",
    "enviar", "envia", "envie", "envio", "aplicar", "aplica", "aplique",
    "finalizar", "finaliza", "finalice", "agregar", "agrega", "agregue", "anadir", "anade", "anada",
    # ES — trámite del dominio estatal (verbos que radican/mutan; NO 'generar'/'expedir'/'solicitar'
    # certificado, que son la RUTA DE LECTURA de antecedentes → bloquearlos rompería el caso de uso.
    # Solo el VERBO 'tramitar', NO el sustantivo 'trámite/s' (= menú de navegación, lectura).
    "tramitar",
    "radicar", "radique", "formalizar", "formalice", "legalizar", "legalice",
    "firmar", "firme", "autorizar", "autorice", "anular", "anule", "postular", "postule",
    "contratar", "contrate", "agendar", "agende", "reservar", "reserve", "renovar", "renueve",
    # EN
    "delete", "remove", "pay", "purchase", "buy", "publish", "create", "register", "update",
    "save", "modify", "edit", "confirm", "approve", "reject", "cancel", "transfer", "donate",
    "subscribe", "send", "submit", "apply", "add", "sign",
)
# Frases (substring): capturan intención destructiva compuesta que ninguna palabra suelta delata.
_DESTRUCTIVE_PHRASES = ("sign up", "add to cart", "place order", "anadir al carrito",
                        "agregar al carrito", "enviar solicitud")
_DESTRUCTIVE_RE = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in _DESTRUCTIVE_WORDS) + r")\b")
_SIGN_IN_RE = re.compile(r"\bsign[\s-]*in\b")


class AgentDecision(BaseModel):
    """La decisión del agente para el SIGUIENTE paso de navegación (una por iteración)."""
    thought: str = PField(description="Razonamiento breve: qué ves y por qué eliges esta acción.")
    action: str = PField(description=f"Una de: {sorted(_NAV_ACTIONS)} | '{_ARRIVED}' (llegaste a los "
                                     f"resultados) | '{_GIVE_UP}' (no hay ruta de solo-lectura).")
    target: Optional[str] = PField(None, description="Descripción HUMANA del elemento (label/placeholder/"
                                                     "texto del botón). Ej: 'Número de documento', 'Consultar'.")
    selector: Optional[str] = PField(None, description="Selector CSS si lo conoces con certeza (opcional; el "
                                                       "runner igual se auto-repara).")
    value: Optional[str] = PField(None, description="Valor a escribir/seleccionar (para fill/select/press).")
    url: Optional[str] = PField(None, description="URL destino (solo para goto).")
    wait_for: Optional[str] = PField(None, description="Qué esperar tras actuar: 'networkidle'|'load'|un ms|"
                                                       "un selector CSS (opcional).")
    mutating: bool = PField(False, description="True si esta acción CREA/EDITA/BORRA/PAGA/PUBLICA algo en el "
                                               "servidor (NO para buscar/consultar ni para iniciar sesión con las "
                                               "credenciales de PARÁMETROS: eso es lectura).")


class IndexedDecision(AgentDecision):
    """Decisión en el modo ``observation="indexed"``: el modelo señala el control por su NÚMERO ``[n]``, puede
    desplazar la página y, al llegar, contestar con una cita del texto visible."""
    action: str = PField(description=f"Una de: {sorted(_NAV_ACTIONS | {_SCROLL})} | '{_ARRIVED}' (llegaste a los "
                                     f"datos) | '{_GIVE_UP}' (no hay ruta de solo-lectura). Para fill/click/select/"
                                     f"press usa 'index'; para una página siguiente, haz click en su control; "
                                     f"'{_SCROLL}' desplaza (value: down|up|top|bottom).")
    index: Optional[int] = PField(None, description="Número [n] del control sobre el que actúas (fill/click/select/"
                                                    "press). Úsalo en vez de describir el elemento.")
    answer: Optional[str] = PField(None, description="Solo con action='arrived' y si el objetivo pide un dato: la "
                                                     "respuesta, copiada del texto visible. Null si no la ves.")
    quote: Optional[str] = PField(None, description="Solo con 'answer': la frase LITERAL del texto visible donde "
                                                    "está la respuesta. Sin cita literal no hay respuesta.")


class ProposedField(BaseModel):
    """Un campo de extracción propuesto por el agente sobre la página de resultados."""
    name: str = PField(description="Nombre corto snake_case del dato. Ej: 'estado', 'fecha_expedicion'.")
    description: str = PField(description="Qué es el dato, en humano. Ej: 'Estado del antecedente'.")
    selector: Optional[str] = PField(None, description="Selector CSS que apunta al valor. Déjalo null si no "
                                                       "estás seguro: el runtime lo extraerá por su escalera "
                                                       "(no inventes un selector).")
    many: bool = PField(False, description="True si el selector casa VARIOS elementos (una lista).")
    attr: Optional[str] = PField(None, description="Atributo a leer en vez del texto (ej. 'href'), si aplica.")


class ProposedFields(BaseModel):
    fields: List[ProposedField] = PField(default_factory=list)


class RepairProposal(BaseModel):
    """Propuesta del agente para arreglar la receta rota."""
    diagnosis: str = PField(description="Por qué falló el paso (selector muerto, elemento movido, etc.).")
    fix_kind: str = PField(description="'new_selector' (cambiar el selector del paso) | 'replace_step' "
                                       "(reemplazar el paso) | 'insert_before' (falta un paso antes) | "
                                       "'give_up' (irreparable).")
    selector: Optional[str] = PField(None, description="Nuevo selector CSS (para new_selector/replace_step/"
                                                       "insert_before).")
    action: Optional[str] = PField(None, description="Acción del paso nuevo (para replace_step/insert_before).")
    target: Optional[str] = PField(None, description="Descripción humana del elemento del paso nuevo.")
    value: Optional[str] = PField(None, description="Valor del paso nuevo, si aplica.")
    wait_for: Optional[str] = PField(None, description="wait_for del paso nuevo, si aplica.")


@dataclass
class ExploreResult:
    recipe: Recipe
    ok: bool
    note: str = ""
    transcript: List[dict] = field(default_factory=list)   # auditable: qué vio/hizo el agente, paso a paso
    # Solo con ``observation="indexed"``: la respuesta del agente a un objetivo que es una pregunta, y la cita LITERAL
    # del texto de la página que la respalda. Sin cita verificable en la página = ``None`` (RN-02).
    answer: Optional[str] = None
    answer_quote: Optional[str] = None


@dataclass
class RepairResult:
    recipe: Optional[Recipe]     # la receta PARCHEADA (copia; persistir con .save) o None si irreparable
    ok: bool
    proposal: Optional[RepairProposal] = None
    note: str = ""


# --------------------------------------------------------------------------------------------------
# Helpers PUROS (testeables sin navegador)
# --------------------------------------------------------------------------------------------------
def _norm(text: str) -> str:
    """Normaliza para comparar textos: minúsculas, sin tildes, espacios colapsados."""
    t = (text or "").lower()
    for a, b in (("á", "a"), ("é", "e"), ("í", "i"), ("ó", "o"), ("ú", "u"), ("ñ", "n")):
        t = t.replace(a, b)
    return re.sub(r"\s+", " ", t).strip()


def _is_destructive(text: str) -> bool:
    """True si el texto sugiere una acción que MUTA estado (guardia read-only). Matching por FRONTERA de
    palabra para no morder substrings inocentes ('contribuyente' no es 'buy', 'créditos' no es 'edit')."""
    n = _SIGN_IN_RE.sub(" ", _norm(text))   # «Sign in» es iniciar sesión (lectura); «sign» suelto sigue siendo firmar
    if _DESTRUCTIVE_RE.search(n):
        return True
    return any(p in n for p in _DESTRUCTIVE_PHRASES)


def _templatize_url(url: Optional[str], params: dict) -> Optional[str]:
    """Templatiza una URL de GOTO reemplazando por ``{clave}`` los valores de params que aparezcan como
    VALOR/SEGMENTO COMPLETO (delimitado por ``= / ? & #`` o los extremos) — así una cédula '1234' NO corrompe
    'id=12345678'. Guardia de longitud ≥3. Hace reusable la vía GET-query. Distinto de :func:`_templatize`
    (exact-match del value completo, para FILL)."""
    if not url:
        return url
    for key, pv in (params or {}).items():
        s = str(pv) if pv is not None else ""
        if len(s) >= 3:
            url = re.sub(r"(?<=[=/])" + re.escape(s) + r"(?=[&/?#]|$)", "{%s}" % key, url)
    return url


def _slug(text: str) -> str:
    s = re.sub(r"\W+", "_", _norm(text)).strip("_")
    return s[:40] or "receta"


def _templatize(value: Optional[str], params: dict) -> Optional[str]:
    """Si ``value`` es EXACTAMENTE el valor de un parámetro (o del query), lo reemplaza por ``{clave}`` para
    que la receta grabada sea REUSABLE con otra consulta. Si no casa nada, deja el literal."""
    if not value:
        return value
    for key, pv in (params or {}).items():
        if pv is not None and str(pv) == value:
            return "{%s}" % key
    return value


def _decision_to_step(d: AgentDecision, params: dict) -> Optional[Step]:
    """Traduce una AgentDecision de navegación a un Step de receta (templatizando el value). None si no es
    una acción de navegación (arrived/give_up) o le falta lo esencial."""
    act = (d.action or "").strip().lower()
    if act not in _NAV_ACTIONS:
        return None
    if act == GOTO:
        # El runner solo respeta ``wait_for`` en pasos WAIT: la espera va en un paso aparte.
        return Step(action=GOTO, url=_templatize_url(d.url or "", params))
    if act == WAIT:
        return Step(action=WAIT, wait_for=d.wait_for or "networkidle")
    val = _templatize(d.value, params)
    return Step(action=act, target=d.target or "", selector=d.selector or None,
                value=val)


def _wait_step_after(d: AgentDecision) -> Optional[Step]:
    """Paso WAIT aparte para el ``wait_for`` de una decisión que NO es WAIT (el runner solo lo respeta en WAIT)."""
    if (d.action or "").strip().lower() == WAIT or not d.wait_for:
        return None
    return Step(action=WAIT, wait_for=d.wait_for)


def _fields_from_proposal(proposed: ProposedFields) -> List[Field]:
    """Convierte la propuesta del modelo en Field de receta, deduplicando por nombre."""
    out: List[Field] = []
    seen: set[str] = set()
    for i, pf in enumerate(proposed.fields or []):
        name = _slug(pf.name) or f"campo_{i + 1}"
        if name in seen:
            name = f"{name}_{i + 1}"
        seen.add(name)
        out.append(Field(name=name, description=pf.description or name, selector=pf.selector or None,
                         optional=True, many=bool(pf.many), attr=pf.attr or None))
    return out


# --------------------------------------------------------------------------------------------------
# Observación + ejecución sobre la página viva
# --------------------------------------------------------------------------------------------------
# Observación RICA (opt-in, ``explore(rich_observation=True)``): el inspector clásico solo ve los controles dentro de un
# <form>, no lista las opciones de un <select> y la fase de campos solo ve markdown (sin ids ni clases, así que el
# modelo no puede proponer un selector). Medido en bench/agente_receta.py: SPA y asistentes sin <form> quedaban ciegos.
_CONTROLS_JS = r"""() => {
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
                      return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'; };
  const lab = el => ((el.labels && el.labels[0]) ? el.labels[0].textContent : '') || el.getAttribute('aria-label')
                    || el.placeholder || '';
  const out = [];
  document.querySelectorAll('input,select,textarea,button,[role=button],a[href]').forEach(el => {
    if (el.type === 'hidden' || !vis(el)) return;
    const o = {tag: el.tagName.toLowerCase()};
    if (el.type) o.type = el.type;
    if (el.id) o.id = el.id;
    if (el.name) o.name = el.name;
    const l = lab(el).replace(/\s+/g, ' ').trim().slice(0, 60); if (l) o.label = l;
    if (o.tag === 'button' || o.tag === 'a' || el.getAttribute('role') === 'button')
      o.text = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim().slice(0, 60);
    if (o.tag === 'select') o.options = [...el.options].map(x => x.text.trim()).slice(0, 15);
    out.push(o);
  });
  return out.slice(0, 40);
}"""

_HTML_JS = r"""(max) => {
  const c = document.body.cloneNode(true);
  c.querySelectorAll('script,style,svg,noscript,template,[hidden]').forEach(e => e.remove());
  const keep = new Set(['id', 'class', 'name', 'type', 'for', 'role', 'aria-label', 'data-testid']);
  c.querySelectorAll('*').forEach(e => [...e.attributes].forEach(a => { if (!keep.has(a.name)) e.removeAttribute(a.name); }));
  return c.outerHTML.replace(/<!--.*?-->/gs, '').replace(/\s+/g, ' ').slice(0, max);
}"""


def _observe_controls(page) -> str:
    """Controles VISIBLES (dentro o fuera de un <form>) con sus opciones, como JSON compacto. '' si falla."""
    import json as _json
    try:
        return "CONTROLES VISIBLES: " + _json.dumps(page.evaluate(_CONTROLS_JS), ensure_ascii=False)[:2500]
    except Exception:  # noqa: BLE001
        return ""


def _observe_html(page, max_chars: int = 6000, shadow: bool = False) -> str:
    """HTML simplificado (sin scripts/estilos; solo id/class/name/type/for/role/aria-label) para proponer selectores.
    ``shadow=True`` conserva el contenido de los shadow roots abiertos (modo indexado)."""
    try:
        if shadow:
            from .agent_indexed import HTML_SHADOW_JS
            return str(page.evaluate(HTML_SHADOW_JS, max_chars) or "")
        return str(page.evaluate(_HTML_JS, max_chars) or "")
    except Exception:  # noqa: BLE001
        return ""


def _observe(page, max_chars: int = 6000, rich: bool = False) -> str:
    """Vista COMPACTA de la página para el modelo: estructura (forms/inputs/botones/captcha) + markdown.

    El CAPTCHA va PRIMERO y aparte: si la estructura es enorme y se trunca, la señal más relevante (¿hay
    captcha?) no debe perderse en el recorte (M5)."""
    parts: List[str] = [f"URL: {getattr(page, 'url', '')}"]
    try:
        from .inspect import inspect_page
        import json as _json
        info = inspect_page(page)
        cap = info.pop("captcha", None)                         # sácalo antes de truncar
        if cap is not None:
            parts.append("CAPTCHA: " + _json.dumps(cap, ensure_ascii=False))
        parts.append("ESTRUCTURA:\n" + _json.dumps(info, ensure_ascii=False)[:2500])
    except Exception:  # noqa: BLE001 — sin inspect seguimos con el markdown
        pass
    try:
        md = page_to_markdown(page, max_chars=max_chars)
        if md:
            parts.append("CONTENIDO:\n" + md)
    except Exception:  # noqa: BLE001
        pass
    if rich:
        extra = _observe_controls(page)
        if extra:
            parts.insert(1, extra)
    return "\n\n".join(parts)


def _do_action(page, d: AgentDecision, params: dict, model, allow_mutation: bool = False) -> "Optional[str]":
    """Ejecuta la acción de navegación sobre la página viva. Devuelve el selector USADO (para cachearlo en el
    Step) o None. Lanza :class:`ReadOnlyViolation` si la guardia frena una mutación, u otra Exception si no se
    pudo (el loop las distingue y realimenta al modelo)."""
    act = (d.action or "").strip().lower()
    if act == GOTO:
        url = render_template(d.url or "", params)
        page.goto(url)
        _wait(page, d.wait_for or "domcontentloaded")
        return None
    if act == WAIT:
        _wait(page, d.wait_for or "networkidle")
        return None
    # Fail-fast: NUNCA escribir un placeholder sin resolver ("{cedula}") en un formulario vivo (RN peligrosa).
    if act in (FILL, SELECT, PRESS):
        miss = unresolved_placeholders(d.value, params)
        if miss:
            raise RuntimeError(f"parámetros sin resolver en el value: {miss}")
    # target vacío + sin selector → no hay a qué apuntar (evita get_by_label('') que casa de más).
    if not (d.target or d.selector):
        raise RuntimeError("paso sin target ni selector: nada que resolver")
    # fill/click/select/press → resolver el elemento robustamente (cached→semantic→heal).
    kind = "botón" if act == CLICK else "campo"
    r = resolve_selector(page, d.target or "", kind=kind, model=model, cached=d.selector)
    if not r:
        raise RuntimeError(f"no se resolvió el elemento: {d.target or d.selector!r}")
    loc = page.locator(r.selector).first
    # Red INDEPENDIENTE del modelo: leer el texto/valor REAL del elemento resuelto y frenarlo si es
    # destructivo (el modelo pudo autodeclarar mutating=False o el selector apuntar a otra cosa que el target).
    if not allow_mutation:
        el_text = _safe_text(loc)
        if _is_destructive(el_text):
            raise ReadOnlyViolation(f"elemento destructivo en modo solo-lectura: {el_text[:50]!r}")
    if act == FILL:
        loc.fill(render_template(d.value or "", params))
    elif act == CLICK:
        loc.click()
    elif act == SELECT:
        loc.select_option(render_template(d.value or "", params))
    elif act == PRESS:
        loc.press(render_template(d.value or "", params) or "Enter")
    if d.wait_for:
        _wait(page, d.wait_for)
    return r.selector


def _do_indexed(page, d: AgentDecision, entry: dict, params: dict, allow_mutation: bool = False, *,
                wait_frames: bool = True) -> str:
    """Actúa sobre el control ``entry`` (de :func:`talos.agent_indexed.observar`), DENTRO de su iframe si lo tiene.
    Devuelve el selector usado. Mismas dos redes read-only que :func:`_do_action`. Un click/press dentro de un
    iframe espera la navegación que ESE iframe pidió durante la acción (``click()`` no la espera), con el mismo vigía
    que la reproducción (``RecipeRunner._vigia_nav``); ``wait_frames=False`` = sin esa espera."""
    from .agent_indexed import frame_para_paso, raiz_del_marco
    from .runner import RecipeRunner
    act = (d.action or "").strip().lower()
    if act in (FILL, SELECT, PRESS):
        miss = unresolved_placeholders(d.value, params)
        if miss:
            raise RuntimeError(f"parámetros sin resolver en el value: {miss}")
    loc = raiz_del_marco(page, entry.get("frames")).locator(entry["selector"]).first
    if loc.count() == 0:
        raise RuntimeError(f"el control [{entry.get('n')}] ya no está en la página")
    if not allow_mutation:
        el_text = _safe_text(loc)
        if _is_destructive(el_text):
            raise ReadOnlyViolation(f"elemento destructivo en modo solo-lectura: {el_text[:50]!r}")
    vigia = None
    if wait_frames and entry.get("frames") and act in (CLICK, PRESS):
        paso = Step(action=act, selector=entry["selector"], frame=frame_para_paso(entry["frames"]))
        vigia = RecipeRunner._vigia_nav(page, paso, True)
    try:
        if act == FILL:
            loc.fill(render_template(d.value or "", params))
        elif act == CLICK:
            loc.click()
        elif act == SELECT:
            loc.select_option(render_template(d.value or "", params))
        elif act == PRESS:
            loc.press(render_template(d.value or "", params) or "Enter")
    except Exception:
        RecipeRunner._esperar_nav(page, vigia, solo_quitar=True)
        raise
    RecipeRunner._esperar_nav(page, vigia)
    if d.wait_for:
        _wait(page, d.wait_for)
    return entry["selector"]


def _safe_text(loc) -> str:
    """Texto del elemento para la guardia: innerText + value + aria-label + title (un botón de solo-icono
    delata su intención en aria-label/title, no en el texto visible). Nunca lanza."""
    parts: List[str] = []
    getters = (lambda: loc.inner_text(), lambda: loc.get_attribute("value"),
               lambda: loc.get_attribute("aria-label"), lambda: loc.get_attribute("title"))
    for getter in getters:
        try:
            v = getter()
            if v:
                parts.append(str(v))
        except Exception:  # noqa: BLE001
            pass
    return " ".join(parts)


def _wait(page, wait_for: Optional[str]) -> None:
    w = str(wait_for or "networkidle").strip()
    try:
        if w in ("networkidle", "load", "domcontentloaded"):
            page.wait_for_load_state(w)
        elif w.isdigit():
            page.wait_for_timeout(int(w))
        else:
            page.wait_for_selector(w)
    except Exception:  # noqa: BLE001 — una espera que no cuaja no debe tumbar la exploración
        pass


# --------------------------------------------------------------------------------------------------
# El LAZO del agente (autoría de navegación) — PURO sobre page+model
# --------------------------------------------------------------------------------------------------
def _drive(page, model, objective: str, *, params: dict, allow_mutation: bool, max_steps: int,
           transcript: List[dict], priors: str = "", rich: bool = False, indexed: bool = False,
           outcome: Optional[dict] = None, max_scrolls: int = 6, contexto: bool = False, manual: str = "",
           any_scheme: bool = False, wait_frames: bool = True) -> tuple[List[Step], str, bool]:
    """Observa→decide→actúa hasta que el agente diga 'arrived' (o se agoten los pasos). Devuelve los Step de
    navegación aprendidos + una nota + si vio un CAPTCHA en la ruta. NO extrae campos (eso lo hace explore).

    ``priors`` (opt-in corpus): bloque de EJEMPLOS de recetas ya resueltas en portales parecidos, inyectado en
    el contenido del prompt como few-shot. Vacío ("", default) → prompt IDÉNTICO al clásico (sin corpus).

    ``indexed`` (``observation="indexed"``, el defecto de explore desde 2026-10-23): controles numerados ``[n]``
    (también en iframes y Shadow DOM), acción ``scroll`` (tope ``max_scrolls``) y respuesta con cita al llegar, que se deja en ``outcome``
    (``answer``/``answer_quote``/``answer_note``). Apagado, el flujo y el prompt son idénticos.

    ``manual`` (opt-in, ``explore(site_manual=…)``): el mapa del sitio (``SiteManual.to_prompt``), ARRIBA del prompt
    como contexto de dónde está cada cosa. Vacío (``""``, defecto) → prompt byte a byte el de siempre.

    ``any_scheme`` (``Config.goto_any_scheme``): sin él, un ``goto`` del modelo a algo que no es la web (``file:``,
    ``view-source:``, ``chrome:``…) se rehúsa como una mutación: el modelo lee la página y una inyección lo llevaría
    a un archivo local, que entraría en la observación siguiente y en la receta.

    ``wait_frames`` (``Config.wait_frame_navigation``): un click/press indexado DENTRO de un iframe espera la
    navegación que ese iframe pidió, como en la reproducción; sin eso la observación siguiente leía su documento viejo."""
    steps: List[Step] = []
    controles: list = []
    scrolls = 0
    note = "sin señal 'arrived'"
    history: List[str] = []
    captcha_seen = False
    model_fails = 0
    for _ in range(max_steps):
        captcha_seen = captcha_seen or _detect_captcha(page)   # OR acumulativo (no solo la página final)
        if outcome is not None and _lectura_captcha_fallo():
            outcome["captcha_no_leido"] = True                 # tres estados: la lectura que falló no es «sin captcha»
        if indexed:
            from .agent_indexed import observar
            obs, controles = observar(page, contexto=contexto)
            obs = f"URL: {getattr(page, 'url', '')}\n\n{obs}"
        else:
            obs = _observe(page, rich=rich)
        hist = "\n".join(history[-8:]) or "(aún nada)"
        # Few-shot del corpus (opt-in): si hay ejemplos de portales parecidos, van ARRIBA como guía. Vacío ("")
        # → el bloque no aparece y el prompt es byte-a-byte el clásico (sin corpus → sin regresión).
        priors_block = f"{priors}\n\n" if priors else ""
        manual_block = f"{manual}\n\n" if manual else ""
        content = (
            f"{priors_block}"
            f"{manual_block}"
            f"OBJETIVO: {objective}\n"
            f"PARÁMETROS disponibles (úsalos como value): {params or '{}'}\n"
            f"MODO: {'lectura+escritura' if allow_mutation else 'SOLO LECTURA (rehúsa mutar estado)'}\n"
            f"HISTORIAL de tus acciones:\n{hist}\n\n"
            f"PÁGINA ACTUAL:\n{obs}"
        )
        instruction = (
            "Eres un AUTOR de scrapers. Decide la ÚNICA siguiente acción para avanzar hacia el objetivo "
            "(navegar, llenar un campo, hacer clic en buscar/consultar). Cuando la página ya muestre los "
            f"DATOS buscados, responde action='{_ARRIVED}'. Iniciar sesión con las credenciales de PARÁMETROS es "
            f"lectura, como buscar. Si solo hay una ruta que MUTA estado y el modo "
            f"es solo-lectura, responde action='{_GIVE_UP}'. NUNCA inventes datos."
        )
        if indexed:
            instruction = (
                "Eres un AUTOR de scrapers. Decide la ÚNICA siguiente acción para avanzar hacia el objetivo. Para "
                "llenar un campo, hacer clic o elegir una opción, responde con el NÚMERO del control en 'index' (los "
                "números salen de CONTROLES; cambian en cada página). Si el dato no está a la vista, usa "
                f"action='{_SCROLL}' (value: down|up|top|bottom) o haz clic en el control de página siguiente. "
                f"Cuando la página ya muestre los DATOS buscados, responde action='{_ARRIVED}'; si el objetivo pide un "
                "dato, pon en 'answer' la respuesta y en 'quote' la frase LITERAL del TEXTO VISIBLE donde está (sin cita "
                f"literal, deja ambos en null). Iniciar sesión con las credenciales de PARÁMETROS es lectura, como "
                f"buscar. Si solo hay una ruta que MUTA estado y el modo es solo-lectura, "
                f"responde action='{_GIVE_UP}'. NUNCA inventes datos."
            )
        try:
            d = model.extract(content, IndexedDecision if indexed else AgentDecision, instruction)
            model_fails = 0
        except Exception as exc:  # noqa: BLE001 — un fallo transitorio (429/JSON) no debe tirar todo (M4)
            model_fails += 1
            history.append(f"· el modelo falló ({model_fails}): {exc!s:.80}")
            if model_fails >= 3:
                note = f"el modelo no decidió tras {model_fails} intentos: {exc!s:.80}"
                break
            continue
        act = (d.action or "").strip().lower()
        if act == _ARRIVED:
            note = "arrived"
            if indexed and outcome is not None:
                _registrar_respuesta(page, d, outcome, transcript)
            break
        if act == _GIVE_UP:
            note = f"give_up: {d.thought[:120]}"
            break
        if indexed and act == _SCROLL:
            if scrolls >= max_scrolls:
                history.append(f"· scroll: tope de {max_scrolls} desplazamientos alcanzado — ignorado")
                transcript.append({"action": act, "ok": False, "error": "tope de desplazamientos"})
                continue
            scrolls += 1
            from .agent_indexed import desplazar
            msg = desplazar(page, d.value)
            history.append(f"· {msg}")
            transcript.append({"action": act, "value": d.value, "ok": "FALLÓ" not in msg})
            continue
        if act not in _NAV_ACTIONS:
            history.append(f"· acción desconocida '{d.action}' — ignorada")
            continue
        entry = None
        n_idx = getattr(d, "index", None) if indexed else None
        if n_idx is not None and act in (FILL, CLICK, SELECT, PRESS):
            if 1 <= int(n_idx) <= len(controles):
                entry = controles[int(n_idx) - 1]
                d.target = d.target or entry.get("etiqueta") or entry.get("selector")
                d.selector = entry["selector"]
            else:
                history.append(f"· {act} [{n_idx}] → FALLÓ: no existe ese número (hay {len(controles)})")
                transcript.append({"action": act, "index": n_idx, "ok": False, "error": "índice inexistente"})
                continue
        # Guardia read-only (1ª red, texto del modelo): autodeclaración + lista-negra sobre target/value/URL
        # (un GOTO a /eliminar?id= también muta). La 2ª red (texto REAL del elemento) vive en _do_action.
        if not allow_mutation and (d.mutating or _is_destructive(d.target or "")
                                   or _is_destructive(d.value or "") or _is_destructive(d.url or "")):
            history.append(f"· REHUSADA (mutaría estado): {act} {d.target or d.url or d.value!r}")
            transcript.append({"refused": True, "action": act, "target": d.target, "url": d.url})
            continue
        if act == GOTO and not any_scheme:                # Config.goto_any_scheme: file:, view-source:, chrome:…
            from .runner import goto_bloqueado
            motivo = goto_bloqueado(render_template(d.url or "", params), None)
            if motivo:
                history.append(f"· REHUSADA: {motivo}")
                transcript.append({"refused": True, "action": act, "url": d.url, "reason": motivo})
                continue
        try:
            if entry is not None:
                used = _do_indexed(page, d, entry, params, allow_mutation, wait_frames=wait_frames)
            else:
                used = _do_action(page, d, params, model, allow_mutation)
            step = _decision_to_step(d, params)
            if step is not None:
                if used:
                    step.selector = used            # cachea el selector que SÍ funcionó
                if entry is not None and entry.get("frames"):
                    from .agent_indexed import frame_para_paso
                    step.frame = frame_para_paso(entry["frames"])   # el paso opera DENTRO del iframe
                steps.append(step)
                extra = _wait_step_after(d)
                if extra is not None:
                    steps.append(extra)
            history.append(f"· {act} {d.target or d.url or ''} → ok")
            transcript.append({"action": act, "target": d.target, "url": d.url, "selector": used, "ok": True,
                               **({"index": n_idx, "frame": entry["frames"] or None} if entry is not None else {})})
        except ReadOnlyViolation as exc:            # la 2ª red frenó una mutación que el texto del modelo ocultó
            history.append(f"· REHUSADA en vivo (elemento destructivo): {act} {d.target or ''}")
            transcript.append({"refused": True, "action": act, "target": d.target,
                               "reason": _sin_secreto(model, str(exc))[:120]})
        except Exception as exc:  # noqa: BLE001 — realimentar el error y dejar que el modelo pruebe otra ruta
            history.append(f"· {act} {d.target or ''} → FALLÓ: {_sin_secreto(model, str(exc)):.100}")
            transcript.append({"action": act, "target": d.target, "ok": False,
                               "error": _sin_secreto(model, str(exc))[:160]})
    return steps, note, captcha_seen


_OBSERVACIONES = OBSERVACIONES_EXPLORE        # qué significa cada una: junto a la tupla, en config.py


class IndexedField(BaseModel):
    """Un dato que el modelo señala POR NÚMERO entre los elementos con texto de la página de resultados."""
    name: str = PField(description="Nombre corto snake_case del dato. Ej: 'estado'.")
    description: str = PField(description="Qué es el dato, en humano.")
    index: int = PField(description="Número [n] del elemento cuyo texto ES el valor (no su etiqueta).")
    many: bool = PField(False, description="True si es una lista (la misma columna/fila repetida).")


class IndexedFields(BaseModel):
    fields: List[IndexedField] = PField(default_factory=list)


def _proponer_campos_indexados(page, model, objective: str,
                               respuesta: Optional[str]) -> "Optional[tuple[ProposedFields, list]]":
    """Fase de campos por ÍNDICE: el modelo dice «el valor es [n]» y Talos deriva el selector del elemento real (id
    estable, o celda por columna y fila, o ``dt``, o clase única, o ruta), así que el modelo no escribe CSS. Devuelve
    la propuesta y, alineado con ella, el ``Field.frame`` de cada campo (``None`` en el documento principal). ``None``
    si no hay elementos o el modelo falla (el llamador cae a la fase clásica)."""
    from .agent_indexed import frame_para_paso, linea_texto, observar_textos
    textos = observar_textos(page)
    if not textos:
        return None
    instr = ("Sobre la PÁGINA DE RESULTADOS, elige los datos a extraer señalando el NÚMERO [n] del elemento cuyo texto "
             "es el valor (no el de su etiqueta). Usa el contexto (región, encabezado, tabla, fila, columna) para no "
             "confundir la tabla de resultados con paneles como «recientes». many=True si es una lista. Si no hay "
             "datos claros, devuelve fields=[]. NUNCA inventes.")
    pista = f"\nRESPUESTA YA ENCONTRADA: {respuesta}" if respuesta else ""
    try:
        r = model.extract(f"OBJETIVO: {objective}{pista}\n\nELEMENTOS CON TEXTO:\n" + "\n".join(linea_texto(e) for e in textos),
                          IndexedFields, instr)
    except Exception as exc:  # noqa: BLE001
        log.debug("el modelo falló al elegir campos por índice (%s)", type(exc).__name__)
        return None
    out: List[ProposedField] = []
    marcos: list = []
    for f in r.fields or []:
        if not (1 <= int(f.index) <= len(textos)):
            continue
        e = textos[int(f.index) - 1]
        sel = e.get("columna") if f.many and e.get("columna") else e.get("selector_final")
        desc = f.description + (f" (junto a «{e['ancla']}»)" if e.get("ancla") else "")
        out.append(ProposedField(name=f.name, description=desc, selector=sel, many=bool(f.many)))
        marcos.append(frame_para_paso(e.get("frames")))         # el dato de un iframe se lee DENTRO de él
    return ProposedFields(fields=out), marcos


def _registrar_respuesta(page, d, outcome: dict, transcript: List[dict]) -> None:
    """Deja en ``outcome`` la respuesta del agente SOLO si su cita está literalmente en el texto de la página (RN-02)."""
    from .agent_indexed import texto_completo, verificar_respuesta
    ans, why = verificar_respuesta(getattr(d, "answer", None), getattr(d, "quote", None), texto_completo(page))
    outcome["answer"] = ans
    outcome["answer_quote"] = ((getattr(d, "quote", None) or "").strip() or None) if ans is not None else None
    outcome["answer_note"] = why
    if getattr(d, "answer", None) and ans is None:
        transcript.append({"answer_rejected": True, "reason": why})


_lectura = threading.local()


def _lectura_captcha_fallo() -> bool:
    """True si la ÚLTIMA ``_detect_captcha`` de este hilo no pudo leer la página (el detector lanzó)."""
    return bool(getattr(_lectura, "fallo", False))


def _detect_captcha(page) -> bool:
    """True si hay captcha en la página actual. Nunca lanza (FakePage/errores → False). Una lectura que falló da
    False pero deja la marca ``_lectura_captcha_fallo()``: ``explore`` la anota en vez de darla por «sin captcha»."""
    _lectura.fallo = False
    try:
        from .captcha.detector import detect
        info = detect(page)
        if getattr(info, "kind", "") == "desconocido":      # lectura ilegible: sin evidencia no se declara un reto
            return False
        # Un «captcha de texto» sin campo donde escribirlo es una imagen cualquiera (el logo de arXiv puntúa 4 por
        # tamaño y forma): no se declara reto, o la receta emitida exigiría resolver un captcha que no existe.
        if getattr(info, "kind", "") == "texto" and not getattr(info, "has_input", True):
            return False
        # Ni una imagen con campo cerca (logo + buscador: arXiv, BBC, Coursera) es un captcha si nada en ella ni en su
        # campo se llama «captcha»: ``named`` lo calcula el detector (los dobles sin ese atributo conservan lo de antes).
        if getattr(info, "kind", "") == "texto" and not getattr(info, "named", True):
            return False
        return bool(info.present)
    except Exception:  # noqa: BLE001
        _lectura.fallo = True
        return False


def _verify_fields(page, fields: List[Field]) -> tuple[List[Field], List[dict], int]:
    """Depura los selectores propuestos SIN perder campos: si un selector NO casa en vivo, se PURGA (queda
    ``selector=None``) y el campo se conserva para que el runner lo extraiga por la ESCALERA (peldaño LLM) —
    coherente con el seam. Una receta nunca sale con selectores fantasma, pero tampoco pierde el dato.

    Devuelve (campos, provenance, nº_verificados_con_selector)."""
    kept: List[Field] = []
    prov: List[dict] = []
    verified = 0
    for f in fields:
        if not f.selector:
            kept.append(f)
            prov.append({"name": f.name, "verified": False, "reason": "sin selector → escalera LLM"})
            continue
        try:
            root = page
            if f.frame:                             # campo de un iframe (modo indexado): se verifica DENTRO de él
                from .agent_indexed import raiz_del_marco
                root = raiz_del_marco(page, [f.frame] if isinstance(f.frame, str) else list(f.frame))
            n = root.locator(f.selector).count()
        except Exception:  # noqa: BLE001 — selector CSS inválido propuesto por el LLM
            n = 0
        if n > 0:
            kept.append(f)
            prov.append({"name": f.name, "verified": True, "matches": n})
            verified += 1
        else:
            f.selector = None                       # purga el fantasma; el campo sobrevive para la escalera
            kept.append(f)
            prov.append({"name": f.name, "verified": False, "matches": 0, "degraded": "escalera LLM"})
    return kept, prov, verified


# --------------------------------------------------------------------------------------------------
# CORPUS de recetas (opt-in vía Config.corpus_dir) — el agente autor lo ENGORDA (escritor) y lo CONSULTA
# como prior/few-shot (lector). AMBOS lados son best-effort: el corpus es una ayuda auxiliar y NUNCA debe
# tumbar el explore ni cambiar su resultado. Con ``corpus_dir=None`` estas funciones son no-ops puras
# (devuelven ""/None sin tocar disco) → el explore queda IDÉNTICO al clásico (opt-in estricto).
# --------------------------------------------------------------------------------------------------
def _open_corpus(config: Optional[Config]):
    """Abre el :class:`~talos.corpus.RecipeCorpus` si ``config.corpus_dir`` está seteado; ``None`` si está
    apagado (default) o si abrirlo falla (permisos/import). Best-effort: nunca lanza."""
    directory = getattr(config, "corpus_dir", None) if config is not None else None
    if not directory:
        return None
    try:
        from .corpus import RecipeCorpus
        return RecipeCorpus(directory)
    except Exception:  # noqa: BLE001 — abrir el corpus es auxiliar; si falla, se degrada al camino clásico
        log.debug("no se pudo abrir el corpus (%s); se sigue sin priors", directory, exc_info=True)
        return None


def _format_priors(priors: List[tuple]) -> str:
    """Formatea las recetas recuperadas del corpus como EJEMPLOS compactos para el prompt del LLM. Muestra, por
    receta, su ``start_url``, la SECUENCIA de pasos (acción + target/url) y los NOMBRES de campos extraídos — la
    "forma" de una solución que ya funcionó en un portal parecido, para que el modelo autore el nuevo con esa
    guía. NO se vuelcan valores de datos (RN-02: los ejemplos guían la ESTRUCTURA, no aportan datos)."""
    lines: List[str] = [
        "EJEMPLOS de recetas YA RESUELTAS en portales parecidos (guía de qué campos pedir y qué pasos dar; "
        "NO copies datos, ADÁPTALOS a ESTA página):"
    ]
    for i, (recipe, score) in enumerate(priors, start=1):
        steps_desc = "; ".join(
            f"{s.action} {(s.target or s.url or '').strip()}".strip()
            for s in (recipe.steps or [])
        ) or "(sin pasos)"
        fields_desc = ", ".join(f.name for f in (recipe.fields or [])) or "(sin campos)"
        lines.append(
            f"[ejemplo {i} · parecido {score:.2f}]\n"
            f"  start_url: {recipe.start_url}\n"
            f"  pasos: {steps_desc}\n"
            f"  campos: {fields_desc}"
        )
    return "\n".join(lines)


def _corpus_priors(config: Optional[Config], domain: str, objective: str, *, top: int = 3) -> str:
    """LECTOR (few-shot): recupera del corpus hasta ``top`` recetas parecidas al portal nuevo (por dominio del
    ``domain`` y por el vocabulario del ``objective`` como labels) y las formatea como EJEMPLOS para el prompt.

    Best-effort de punta a punta: ``corpus_dir=None`` → ``""`` (no toca disco, prompt IDÉNTICO al de hoy); si no
    hay priors o algo falla → ``""`` (el modelo autora igual que sin corpus). NUNCA lanza."""
    corpus = _open_corpus(config)
    if corpus is None:
        return ""
    try:
        priors = corpus.retrieve(domain=domain, labels=objective, top=top)
    except Exception:  # noqa: BLE001 — recuperar es auxiliar; si falla, prompt sin ejemplos
        log.debug("falló retrieve del corpus; se sigue sin priors", exc_info=True)
        return ""
    if not priors:
        return ""
    try:
        return _format_priors(priors)
    except Exception:  # noqa: BLE001 — formatear no debe tumbar el explore
        log.debug("falló formatear priors del corpus; se sigue sin ejemplos", exc_info=True)
        return ""


def _corpus_add(config: Optional[Config], recipe: Recipe) -> None:
    """ESCRITOR: engorda el corpus con una receta OK/verificada (efecto de red: el próximo portal se autora con
    más ejemplos). Best-effort: ``corpus_dir=None`` → no-op; cualquier fallo (disco/permisos) se traga sin tumbar
    el explore ni alterar su resultado. NUNCA lanza."""
    corpus = _open_corpus(config)
    if corpus is None:
        return
    try:
        corpus.add(recipe)
    except Exception:  # noqa: BLE001 — persistir en el corpus es auxiliar; jamás rompe el run principal
        log.debug("no se pudo añadir la receta al corpus; se continúa", exc_info=True)


# --------------------------------------------------------------------------------------------------
# Manual del sitio (opt-in): el mapa que deja ``talos.survey`` se lee antes de navegar
# --------------------------------------------------------------------------------------------------
_USOS_MANUAL = ("prompt", "inicio", "ambos")
_MANUAL_MAX_CHARS = 4000


class _InicioElegido(BaseModel):
    pagina: Optional[str] = PField(None, description="La URL (ruta) de la página del MAPA donde conviene EMPEZAR para "
                                                     "cumplir el objetivo, copiada tal cual del mapa; null si ninguna "
                                                     "sirve o no estás seguro.")
    razon: str = PField("", description="Una frase: por qué esa página.")


class _SinSecretos:
    """El modelo de ``explore`` con ``Config.secret_params``: el texto que se le manda (``extract``, ``ask_text``)
    lleva ``{nombre}`` en lugar del valor secreto y de sus formas codificadas (``talos.secretos``), así que el
    modelo sabe que hay una clave y la usa como marcador (``value="{clave}"``), que Talos rellena al teclear. El
    resto de la API del modelo (uso, visión) pasa tal cual."""

    def __init__(self, model, reemplazos: List[tuple]):
        self._m = model
        self._r = reemplazos                  # [(variante, "{nombre}")], de la más larga a la más corta

    def _limpiar(self, s):
        if isinstance(s, str):
            for v, marca in self._r:
                s = s.replace(v, marca)
        return s

    def extract(self, content, schema, instruction=None, **kw):
        return self._m.extract(self._limpiar(content), schema, self._limpiar(instruction), **kw)

    def ask_text(self, prompt, *a, **kw):
        return self._m.ask_text(self._limpiar(prompt), *a, **kw)

    def __getattr__(self, nombre):
        if nombre in ("_m", "_r"):            # copy/pickle crean la instancia sin __init__: sin esto, recursión
            raise AttributeError(nombre)
        return getattr(self._m, nombre)


def _sin_secreto(model, texto: str) -> str:
    """``texto`` con los ``Config.secret_params`` ya cambiados por ``{nombre}`` si ``model`` es :class:`_SinSecretos`.
    Va ANTES de recortar: un recorte a mitad del valor dejaría su comienzo, que el tapado de después no reconoce."""
    return model._limpiar(texto) if isinstance(model, _SinSecretos) else texto


def _reemplazos_secretos(cfg, params: dict) -> List[tuple]:
    """``[(variante del valor, "{nombre}")]`` de los ``Config.secret_params`` presentes en ``params``."""
    from types import SimpleNamespace
    from .secretos import de_config
    out = []
    for n in tuple(getattr(cfg, "secret_params", ()) or ()):
        out += [(v, "{%s}" % n) for v in de_config(SimpleNamespace(secret_params=(n,)), params)]
    return sorted(set(out), key=lambda x: len(x[0]), reverse=True)


def _texto_manual(site_manual) -> str:
    """El manual como texto de prompt (acepta un ``SiteManual`` o un texto ya armado)."""
    if isinstance(site_manual, str):
        return site_manual[:_MANUAL_MAX_CHARS]
    return site_manual.to_prompt(max_chars=_MANUAL_MAX_CHARS)


def _elegir_inicio(site_manual, objective: str, params: dict, model, start_url: str) -> Optional[str]:
    """UNA llamada: de qué página del manual conviene partir. Devuelve la URL real (``origen + ruta``) o ``None`` si
    el modelo no elige, falla, elige algo que no está en el manual o la elegida ya es ``start_url``. Nunca lanza."""
    if isinstance(site_manual, str):
        return None
    rutas = {p.url: p for p in site_manual.pages}
    instruccion = (
        "Eres un AUTOR de scrapers. Con el MAPA DEL SITIO, elige la página donde conviene EMPEZAR a trabajar para "
        "cumplir el OBJETIVO (por ejemplo la que tiene el formulario que consulta lo pedido). Responde en 'pagina' con "
        "la ruta tal cual aparece en el mapa; si ninguna sirve con claridad, null. No inventes rutas.")
    try:
        r = model.extract(f"{_texto_manual(site_manual)}\n\nOBJETIVO: {objective}\nPARÁMETROS: {params or '{}'}\n"
                          f"PÁGINA DE INICIO ACTUAL: {site_manual.start_url}", _InicioElegido, instruccion)
    except Exception as exc:  # noqa: BLE001 — la elección es una ayuda; sin ella se parte de ``start_url``
        log.debug("el modelo no pudo elegir la página de inicio (%s)", type(exc).__name__)
        return None
    ruta = (getattr(r, "pagina", None) or "").strip()
    if ruta not in rutas:
        return None
    url = site_manual.url_de(ruta)
    if not url or url.rstrip("/") == start_url.rstrip("/"):
        return None
    return url


# --------------------------------------------------------------------------------------------------
# API pública: explore + repair
# --------------------------------------------------------------------------------------------------
def explore(objective: str, start_url: str, model: ExtractionModel, *, config: Optional[Config] = None,
            identity: str = "default", params: Optional[dict] = None, allow_mutation: bool = False,
            max_steps: int = 12, name: Optional[str] = None, rich_observation: bool = False,
            observation: Optional[str] = None, max_scrolls: int = 6, site_manual: "Optional[SiteManual]" = None,
            manual_use: str = "prompt") -> ExploreResult:
    """EXPLORA ``start_url`` hacia ``objective`` con el ``model`` y EMITE una :class:`Recipe`.

    - ``params``: datos de consulta disponibles (ej. ``{'cedula': '123'}``); los valores literales que el
      agente escriba se templatizan a ``{cedula}`` → la receta queda REUSABLE.
    - ``allow_mutation=False`` (defecto): el agente rehúsa acciones destructivas. Búsquedas/consultas OK.
    - El agente autor paga LLM aquí UNA vez; la receta resultante luego la corre el runner GRATIS.
    - ``rich_observation=True`` (opt-in): el agente ve también los controles fuera de un ``<form>`` y las opciones de
      los ``<select>``, y la fase de campos recibe el HTML simplificado para poder proponer selectores. Apagado, el
      prompt es idéntico al de siempre.
    - ``observation``: cómo ve la página el agente. ``None`` (defecto) toma ``Config.explore_observation``, que desde
      2026-10-23 es ``"indexed"``; ``"classic"`` es la observación de antes (solo los controles de un ``<form>``, prompt
      idéntico al de siempre). Con ``"indexed"`` cada control visible va con
      un número ``[n]`` (también fuera de ``<form>``, dentro de iframes y de Shadow DOM abierto) y el modelo responde con
      el número; Talos lo traduce a un selector robusto y anota el ``frame`` del paso. Trae además la acción ``scroll``
      (tope ``max_scrolls``; no entra a la receta) y, si el objetivo es una pregunta, ``ExploreResult.answer`` con su
      ``answer_quote`` literal del texto de la página (sin cita verificable: ``None``). Implica el HTML con shadow roots
      para la fase de campos. Un campo que vive en un iframe sale con ``Field.frame`` y la escalera lo lee DENTRO.
    - ``site_manual`` (opt-in; ``None`` = prompt y flujo idénticos a los de siempre): el mapa del sitio que dejó
      :func:`talos.survey.survey` (un ``SiteManual``). ``manual_use`` decide cómo se usa: ``"prompt"`` lo pone en el
      prompt de decisión; ``"inicio"`` hace UNA llamada antes de navegar para elegir en el manual la página donde
      empezar (la receta conserva ese ``goto``); ``"ambos"``, las dos cosas. Si la elección falla o no es del manual,
      se parte de ``start_url``.
    """
    cfg = config or Config(headless=Headless.NEW)
    if observation is None:
        observation = cfg.explore_observation
    if observation not in _OBSERVACIONES:
        raise ValueError(f"observation debe ser uno de {_OBSERVACIONES}, no {observation!r}")
    if manual_use not in _USOS_MANUAL:
        raise ValueError(f"manual_use debe ser uno de {_USOS_MANUAL}, no {manual_use!r}")
    indexed = observation != "classic"
    con_ctx = observation in ("indexed", "indexed_ctx")       # (a) contexto de ubicación de cada elemento
    campos_idx = observation == "indexed"                     # (b) la fase de campos también por índice
    outcome: dict = {}
    from .browser import TalosBrowser
    params = dict(params or {})
    # Config.secret_params (opt-in): el modelo ve el nombre ({clave}), no el valor; sin ellos, el modelo tal cual.
    reemplazos = _reemplazos_secretos(cfg, params)
    if reemplazos:
        model = _SinSecretos(model, reemplazos)
    transcript: List[dict] = []
    manual_txt = ""
    if site_manual is not None:
        if manual_use in ("prompt", "ambos"):
            manual_txt = _texto_manual(site_manual)
        if manual_use in ("inicio", "ambos"):
            elegida = _elegir_inicio(site_manual, objective, params, model, start_url)
            transcript.append({"manual": "inicio", "elegida": elegida})
            if elegida:
                start_url = elegida
    recipe = Recipe(name or _slug(objective), start_url=start_url, identity=identity, params=list(params))
    recipe.goto().wait("domcontentloaded")
    note, n_verified = "", 0
    kept: list = []
    prov: List[dict] = []
    # LECTOR del corpus (opt-in, best-effort): recupera recetas de portales parecidos y las inyecta como few-shot
    # en el prompt del lazo. corpus_dir=None → "" → prompt IDÉNTICO al clásico. Se calcula UNA vez (no por paso).
    priors = _corpus_priors(cfg, start_url, objective)
    with TalosBrowser(cfg) as browser:
        with browser.context(identity=identity) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(start_url)
                _wait(page, "domcontentloaded")
                steps, note, captcha_seen = _drive(page, model, objective, params=params,
                                                   allow_mutation=allow_mutation, max_steps=max_steps,
                                                   transcript=transcript, priors=priors, rich=rich_observation,
                                                   indexed=indexed, outcome=outcome, max_scrolls=max_scrolls,
                                                   contexto=con_ctx, manual=manual_txt,
                                                   any_scheme=bool(getattr(cfg, "goto_any_scheme", False)),
                                                   wait_frames=bool(getattr(cfg, "wait_frame_navigation", True)))
                recipe.steps.extend(steps)
                # requires_captcha = visto en CUALQUIER punto de la ruta (no solo la página final): un perfil
                # cálido puede ocultarlo en exploración, pero el runner en frío lo necesita declarado.
                recipe.requires_captcha = bool(captcha_seen or _detect_captcha(page))
                if _lectura_captcha_fallo():
                    outcome["captcha_no_leido"] = True
                # Fase de CAMPOS: proponer sobre la página de resultados y VERIFICAR cada selector en vivo.
                md = page_to_markdown(page, max_chars=8000)
                fld_instr = ("Sobre la PÁGINA DE RESULTADOS, propón los campos de datos a extraer. Da un "
                             "selector CSS solo si estás seguro (prefiere #id o [class] estables); si no, "
                             "déjalo null y el runtime lo extraerá por su escalera. many=True si es una "
                             "lista. Si no hay datos claros, devuelve fields=[]. NUNCA inventes.")
                if indexed:      # el texto de iframes y shadow roots no sale en el markdown
                    from .agent_indexed import texto_completo
                    dentro = texto_completo(page, max_chars=4000, solo_interno=True)
                    md = md + (f"\n\nTEXTO DENTRO DE IFRAMES Y SHADOW DOM:\n{dentro}" if dentro else "")
                html = _observe_html(page, shadow=True) if indexed else (_observe_html(page) if rich_observation else "")
                html_block = f"\n\nHTML (para los selectores):\n{html}" if html else ""
                proposed, marcos = None, []
                if campos_idx:
                    pi = _proponer_campos_indexados(page, model, objective, outcome.get("answer"))
                    if pi is not None:
                        proposed, marcos = pi
                if proposed is None:
                    try:
                        proposed = model.extract(f"OBJETIVO: {objective}\n\nRESULTADOS:\n{md}{html_block}",
                                                 ProposedFields, fld_instr)
                    except Exception as _exc:  # noqa: BLE001
                        log.debug("el modelo falló al proponer campos (%s)", type(_exc).__name__)
                        proposed = ProposedFields()
                campos = _fields_from_proposal(proposed)
                for f, fr in zip(campos, marcos):
                    f.frame = fr
                kept, prov, n_verified = _verify_fields(page, campos)
                recipe.fields.extend(kept)
            except Exception as exc:  # noqa: BLE001
                note = f"exploración interrumpida: {_sin_secreto(model, str(exc)):.160}"
    sec = [v for v, _ in reemplazos]
    if sec:                    # secret_params: ni en la nota, ni en el transcript, ni en la receta que se guarda
        from .secretos import tapar
        note = tapar(note, sec)
        transcript[:] = tapar(transcript, sec)
        for s in recipe.steps:
            s.url, s.value = model._limpiar(s.url), model._limpiar(s.value)
    recipe.meta["explore"] = {"objective": tapar(objective, sec) if sec else objective, "note": note,
                              "fields_provenance": prov}
    if outcome.get("captcha_no_leido"):
        # RN-02: no se pudo leer la página para buscar un captcha; la receta no afirma «sin captcha», lo dice
        recipe.meta["explore"]["captcha_no_leido"] = True
        transcript.append({"captcha_no_leido": True})
    # ok = llegó a los datos Y al menos un campo se ancló a un selector verificado (los demás caen a la escalera).
    ok = note == "arrived" and n_verified > 0
    # ESCRITOR del corpus (opt-in, best-effort): SOLO tras un explore OK/verificado engordamos el corpus con la
    # receta emitida (el próximo portal parecido se autora con más ejemplos). corpus_dir=None → no-op; cualquier
    # fallo se traga sin alterar el resultado (ok/nota/recipe intactos).
    if ok:
        _corpus_add(cfg, recipe)
    transcript.append({"summary": note, "fields": [f.name for f in kept], "verificados": n_verified})
    return ExploreResult(recipe=recipe, ok=ok, note=note, transcript=transcript,
                         answer=outcome.get("answer"), answer_quote=outcome.get("answer_quote"))


def _apply_repair(recipe: Recipe, step_index: int, p: RepairProposal) -> Optional[Recipe]:
    """Aplica la propuesta a una COPIA de la receta. Devuelve la copia parcheada o None si 'give_up' /
    índice inválido. Función PURA (no toca la red): la VERIFICACIÓN del selector la hace ``repair``."""
    kind = (p.fix_kind or "").strip().lower()
    if kind == "give_up":
        return None
    if p.action and p.action not in ACTIONS:   # el LLM propuso una acción inexistente ('scroll'/'hover') → inaplicable
        return None                            # (evita el ValueError de Step.__post_init__, M4)
    r = recipe.copy()
    n = len(r.steps)
    if not (0 <= step_index < n) and kind != "insert_before":
        return None
    try:
        return _aplicar_parche(r, n, step_index, kind, p)
    except ValueError:        # acción que exige ``spec`` (foreach/popup/download…) o paso que no se puede armar: inaplicable
        return None


def _aplicar_parche(r: Recipe, n: int, step_index: int, kind: str, p: RepairProposal) -> Optional[Recipe]:
    if kind == "new_selector":
        if not p.selector:
            return None
        r.steps[step_index].selector = p.selector
    elif kind == "replace_step":
        from dataclasses import replace as _dc_replace
        orig = r.steps[step_index]
        # Partir de una COPIA del Step original y sobre-escribir SOLO lo que la propuesta redefine
        # (action/target/selector/value/wait_for). Construir un Step FRESCO perdía silenciosamente
        # submit/expect/skip_when/when/on_fail/frame/mode/via/date_format/repeat/… → reparar el paso de ENVÍO lo
        # convertía en un click ordinario que ya NO pasa por _do_submit (sin ledger at-most-once, sin gate, sin
        # confirmación → riesgo de DOBLE ENVÍO), perdía el testigo de idempotencia (skip_when), la verificación
        # (expect) y la raíz del iframe (frame). ``signature`` se reinicia porque el selector se está (re)definiendo:
        # una nueva localización NO debe arrastrar la huella del elemento viejo.
        r.steps[step_index] = _dc_replace(
            orig,
            action=p.action or orig.action,
            target=p.target or orig.target,
            selector=p.selector or None,
            signature=None,
            value=p.value if p.value is not None else orig.value,
            wait_for=p.wait_for if p.wait_for is not None else orig.wait_for)
    elif kind == "insert_before":
        act = p.action or CLICK
        new = Step(action=act, target=p.target or "", selector=p.selector or None,
                   value=p.value, wait_for=p.wait_for)
        idx = min(max(step_index, 0), n)
        r.steps.insert(idx, new)
    else:
        return None
    if kind == "insert_before":
        nuevo, antes = r.steps[min(max(step_index, 0), n)], None
    else:
        nuevo, antes = r.steps[step_index], (r.steps[step_index] if kind == "new_selector" else orig)
    # RepairProposal no trae URL: un goto NUEVO sin destino no es un arreglo (el que ya era goto conserva el suyo)
    if nuevo.action == GOTO and not nuevo.url and (antes is None or antes.action != GOTO):
        return None
    r.revision += 1
    return r


def failure_from(run: "RunResult") -> dict:
    """Puente :class:`~talos.runner.RunResult` → ``failure`` para :func:`repair`. Busca en el diario el ÚLTIMO
    paso FAILED (índice/acción/url) + su error. Si no hay diario, cae al ``error`` del RunResult (paso 0)."""
    from .journal import FAILED
    j = getattr(run, "journal", None)
    recs = getattr(j, "records", None) if j is not None else None
    if recs:
        for rec in reversed(list(recs)):
            if getattr(rec, "status", None) == FAILED:
                return {"step_index": getattr(rec, "index", 0), "error": getattr(rec, "error", "") or "",
                        "url": getattr(rec, "url", None)}
    return {"step_index": 0, "error": getattr(run, "error", "") or "", "url": None}


def _proposal_is_destructive(p: RepairProposal) -> bool:
    """True si el paso que propone repair MUTA estado y su texto es destructivo (guardia C1c: repair no debe
    inyectar un submit/borrar en una receta que el runner luego corre con allow_mutation=True)."""
    act = (p.action or "").strip().lower()
    if act and act not in MUTATING_ACTIONS:
        return False                                # goto/wait no mutan
    return _is_destructive(p.target or "") or _is_destructive(p.value or "")


def repair(recipe: Recipe, failure: dict, model: ExtractionModel, *, config: Optional[Config] = None,
           params: Optional[dict] = None, allow_mutation: bool = False, max_attempts: int = 3) -> RepairResult:
    """REPARA una receta que el runner ya no pudo correr. ``failure`` = ``{'step_index', 'error', 'url'}``
    (constrúyelo con :func:`failure_from` desde un :class:`~talos.runner.RunResult`).

    El agente re-abre la página (va a ``failure['url']`` si viene; si no, re-navega los pasos previos CON
    ``params`` — nunca escribe placeholders literales), diagnostica y propone un parche que se VERIFICA en
    vivo (el selector nuevo debe resolver **y ser visible**; WAIT/GOTO se validan por tipo). Reintenta hasta
    ``max_attempts``, tolerando propuestas malas. ``allow_mutation=False`` rechaza parches destructivos.
    """
    from .browser import TalosBrowser
    from .runner import goto_bloqueado
    params = dict(params or {})
    n_steps = len(recipe.steps)
    idx = max(0, min(int(failure.get("step_index") or 0), n_steps - 1)) if n_steps else 0   # clamp; None→0
    err = str(failure.get("error", ""))
    url = failure.get("url")
    cfg = config or Config(headless=Headless.NEW)
    # Config.secret_params (opt-in), como en explore: tras reponer los pasos con los params reales, la URL y la página
    # pueden llevar el valor; el modelo ve {nombre}. Sin ellos, el modelo tal cual.
    reemplazos = _reemplazos_secretos(cfg, params)
    sec = [v for v, _ in reemplazos]
    if reemplazos:
        model = _SinSecretos(model, reemplazos)
    failed_step = recipe.steps[idx] if 0 <= idx < n_steps else None
    tried: List[str] = []
    with TalosBrowser(cfg) as browser:
        with browser.context(identity=recipe.identity) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            # Reconstruye el estado: a la URL del fallo si se conoce; si no, re-navega los pasos previos.
            try:
                if url:
                    motivo = goto_bloqueado(url, cfg)
                    if motivo:
                        return RepairResult(None, ok=False, note=f"no se pudo reconstruir el estado: {motivo}")
                    page.goto(url)
                    _wait(page, "domcontentloaded")
                else:
                    _replay(page, recipe, idx, model, params, cfg)
            except Exception as exc:  # noqa: BLE001
                from .secretos import tapar      # se tapa ANTES de recortar: un recorte a mitad dejaría el comienzo
                return RepairResult(None, ok=False, note=f"no se pudo reconstruir el estado: {tapar(str(exc), sec):.120}")

            for attempt in range(max_attempts):
                obs = _observe(page)
                step_desc = (f"acción={failed_step.action} target={failed_step.target!r} "
                             f"selector={failed_step.selector!r} value={failed_step.value!r}"
                             if failed_step else "(paso fuera de rango)")
                prev = ("\n".join(f"- intento previo: {t}" for t in tried)) or "(ninguno)"
                content = (f"PASO QUE FALLÓ (#{idx}): {step_desc}\nERROR: {err}\n"
                           f"INTENTOS PREVIOS:\n{prev}\n\nPÁGINA VIVA:\n{obs}")
                instr = ("La receta se rompió en ese paso. Diagnostica y propón el arreglo MÍNIMO. Prefiere "
                         "'new_selector' con un selector CSS que exista en la PÁGINA VIVA. 'insert_before' "
                         "(ej. un WAIT si es timing, o cerrar un modal) si falta un paso. 'give_up' si es "
                         "irreparable. NUNCA propongas enviar/pagar/borrar para 'arreglar'.")
                try:
                    p = model.extract(content, RepairProposal, instr)
                except Exception as exc:  # noqa: BLE001 — fallo transitorio: no abortar, reintentar (M4)
                    tried.append(f"el modelo falló: {exc!s:.60}")
                    continue
                if (p.fix_kind or "").strip().lower() == "give_up":
                    return RepairResult(None, ok=False, proposal=p, note="el agente se rindió (give_up)")
                if not allow_mutation and _proposal_is_destructive(p):   # C1c
                    tried.append("propuesta destructiva rechazada (solo-lectura)")
                    err = f"{err} | no se aceptan parches que muten estado"
                    continue
                patched = _apply_repair(recipe, idx, p)
                if patched is None:
                    tried.append(f"propuesta inaplicable ({p.fix_kind})")     # M4: continue, no return
                    continue
                kind = (p.fix_kind or "").strip().lower()
                v_idx = idx if kind != "insert_before" else min(idx, len(patched.steps) - 1)
                target_step = patched.steps[v_idx]
                # A4: WAIT/GOTO no necesitan selector → válidos por tipo (arreglos de timing/navegación).
                if target_step.action == GOTO and goto_bloqueado(render_template(target_step.url or "", params), cfg):
                    tried.append("propuesta de goto fuera de la web rechazada")
                    continue
                if target_step.action in (WAIT, GOTO):
                    return RepairResult(patched, ok=True, proposal=p,
                                        note=f"reparado (intento {attempt + 1}, {p.fix_kind}/{target_step.action})")
                sel = target_step.selector or p.selector
                if not (sel and _selector_resolves(page, sel)):          # A4: exige VISIBLE
                    tried.append(f"selector {sel!r} no resolvió/visible")
                    err = f"{err} | el selector {sel!r} no resolvió o no era visible"
                    continue
                # 2ª red en repair (C1c): si el paso parcheado MUTA y el selector nuevo apunta a un elemento
                # DESTRUCTIVO en vivo, rechazar (un 'new_selector' podría reapuntar el clic a "Eliminar todo").
                if not allow_mutation and target_step.action in MUTATING_ACTIONS:
                    el_text = _safe_text(page.locator(sel).first)
                    if _is_destructive(el_text):
                        tried.append(f"selector apunta a elemento destructivo: {el_text[:40]!r}")
                        err = f"{err} | el selector nuevo apunta a algo destructivo ({el_text[:40]!r})"
                        continue
                return RepairResult(patched, ok=True, proposal=p,
                                    note=f"reparado (intento {attempt + 1}, {p.fix_kind})")
    return RepairResult(None, ok=False, note=f"sin arreglo verificable tras {max_attempts} intentos")


def _selector_resolves(page, selector: str) -> bool:
    """El selector casa un elemento VISIBLE (coherente con el peldaño 1 de resolve_selector y la escalera).
    ``count()>0`` a secas dejaba pasar elementos ``display:none`` → falso OK (A4)."""
    try:
        loc = page.locator(selector)
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:  # noqa: BLE001
        return False


def _replay(page, recipe: Recipe, upto: int, model, params: Optional[dict] = None, cfg: Any = None) -> None:
    """Re-ejecuta best-effort los pasos [0, upto) para reconstruir el estado antes del paso que falló. Usa los
    ``params`` REALES (nunca escribe '{cedula}' literal). allow_mutation=True: reproduce lo que la receta ya
    hacía (llenar/buscar) para llegar al mismo punto. Un ``goto`` fuera de la web se omite salvo
    ``Config.goto_any_scheme``: lo que se abre aquí lo lee el modelo."""
    from .runner import goto_bloqueado
    params = dict(params or {})
    for j in range(min(upto, len(recipe.steps))):
        s = recipe.steps[j]
        if s.submit:        # el envío es irreversible: reproducirlo duplicaría el efecto (y se salta el ledger at-most-once)
            log.warning("replay: se omite el paso %d (submit) para no volver a enviar", j)
            continue
        if (s.action or "").strip().lower() == GOTO:
            motivo = goto_bloqueado(render_template(s.url or "", params), cfg)
            if motivo:
                log.warning("replay: se omite el paso %d: %s", j, motivo)
                continue
        d = AgentDecision(thought="replay", action=s.action, target=s.target, selector=s.selector,
                          value=s.value, url=s.url, wait_for=s.wait_for)
        try:
            _do_action(page, d, params, model, allow_mutation=True)
        except Exception as _exc:  # noqa: BLE001 — un paso de replay que falle no aborta; seguimos al siguiente
            log.warning("un paso de replay falló; el estado reconstruido puede no ser el esperado (%s)", type(_exc).__name__)
            pass
