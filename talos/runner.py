"""Runner determinista de recetas — el MOTOR de ejecución (barato, sin agente).

Ejecuta una :class:`talos.recipe.Recipe` paso a paso: navega con selectores CACHEADOS y **self-heal** (si un
selector murió, lo re-resuelve y lo re-cachea DESPUÉS de que la acción funcione), resuelve el captcha DONDE la
receta lo indique (acción ``captcha``, entre pasos), y extrae el esquema por la ESCALERA (:mod:`talos.ladder`),
aprendiendo selectores para no re-pagar el LLM. Registra cada paso en un :class:`talos.journal.Journal` para
REANUDAR sin reempezar.

El agente NUNCA corre aquí (solo autoría/reparación, otra fase). Compone sobre un :class:`talos.talos.Talos`.
"""
from __future__ import annotations

import hashlib
import logging
import random
import re
import time
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Optional, cast

from . import _regex
from . import hostgate as _hostgate
from . import human
from . import locators as L
from . import otel as _otel
from . import secretos as _secretos
from ._rutas import resolver
from .browser import TalosBrowser
from .evidence import capture
from .healing import Resolved, resolve_selector, resolve_selector_discover
from .structfp import element_fingerprint
from . import framefp as _framefp
from .journal import AMBIGUOUS, DONE, DRY_RUN_SKIP, FAILED, QUARANTINED, SKIPPED, Journal
from .metrics import identity_label as _ident
from .ladder import extract_fields
from .recipe import (CAPTCHA, CHECK, CLICK, CLOSE_POPUP, DATE, DOWNLOAD, EXTRACT, FILL, FOREACH, FOREACH_DEFAULT_MAX,
                     GOTO, MUTATING_ACTIONS, PICK, POPUP, PRESS, SELECT, UPLOAD, WAIT, Recipe, Step, render_template,
                     unresolved_placeholders)
from .result import Evidence
from .submitledger import COMMITTED as _L_COMMITTED
from .submitledger import INFLIGHT as _L_INFLIGHT
from .submitledger import AMBIGUOUS as _L_AMBIGUOUS
from .submitledger import NONE as _L_NONE
from .submitledger import LedgerCorrupt, LedgerLockError, SubmitLedger

if TYPE_CHECKING:
    from .resource_block import ResourceBlocker
    from .talos import Talos

log = logging.getLogger("talos.runner")


_HTTP_SIN_DATO = frozenset((401, 403, 407, 429))     # además de todo 5xx: la respuesta es un freno, no el registro


def _es_estado_de_error(st: Any) -> bool:
    return isinstance(st, int) and not isinstance(st, bool) and (st >= 500 or st in _HTTP_SIN_DATO)


def _estado_documento(page: Any) -> Optional[int]:
    """Estado HTTP del documento que la página muestra AHORA (``responseStatus`` de la entrada de navegación; cambia
    con cada documento nuevo: tras resolver un desafío, un relevo o un re-login). ``None`` si no se puede leer."""
    try:
        st = page.evaluate("() => { const n = performance.getEntriesByType('navigation')[0];"
                           " return n && n.responseStatus ? n.responseStatus : null }")
    except Exception:  # noqa: BLE001
        return None
    return st if isinstance(st, int) and not isinstance(st, bool) and st > 0 else None


class _StepError(RuntimeError):
    """Un paso no se pudo ejecutar (elemento no resuelto, acción bloqueada, parámetro sin resolver)."""


# ---- sniff de widget (para escribir bien y para releer el eco) ------------------------------------
_WIDGET_JS = """el => {
  if (!el) return null;
  const tag = (el.tagName || '').toLowerCase();
  const type = ((el.getAttribute && el.getAttribute('type')) || '').toLowerCase();
  const role = ((el.getAttribute && el.getAttribute('role')) || '').toLowerCase();
  const ro = !!(el.readOnly || (el.getAttribute && el.getAttribute('aria-readonly') === 'true'));
  return {tag, type, role, readonly: ro, disabled: !!el.disabled, editable: !!el.isContentEditable};
}"""

_SPECIAL_INPUT = frozenset({"date", "time", "datetime-local", "month", "week", "range", "color"})
_TYPE_DELAY_MS = 30            # delay por tecla en mode='type' (dispara debounce/typeahead/máscara)
_NAV_GRACIA_MS = 1000          # CLICK/PRESS nav=True que no pidió navegación al volver: cuánto esperar a que la pida
_NAV_GRACIA_MARCO_MS = 250     # lo mismo para un CLICK/PRESS DENTRO de un iframe sin nav=True (el submit del iframe se
                               # pide unos ms después de que click() vuelve)
_XHR_GRACIA_MS = 500           # CLICK/PRESS sin navegación: cuánto esperar a que salga el XHR/fetch que dispara (un
                               # debounce o un setTimeout de 300 ms antes del fetch es común; con 250 no cabía)
_XHR_QUIETO_MS = 150           # tras la última respuesta, sin peticiones nuevas: el JS ya pintó (o encadena otra)
_XHR_TOPE_MS = 10_000          # tope de la espera (un long-polling o un stream nunca terminan)
_FALSY =frozenset({"", "0", "false", "no", "off", "none", "n", "unchecked", "desmarcado"})
REPEAT_MAX_LIMIT = 1000        # techo de ``repeat.max`` (como el de ``foreach``): más se rechaza, no se recorta
RETRY_MAX_LIMIT = 10           # techo de ``on_fail='retry:N'`` (intentos en total)


def _probe_widget(loc) -> Optional[dict]:
    """Sniff barato del elemento (un evaluate): tag/type/role/readonly/editable. None si no se puede leer."""
    try:
        info = loc.evaluate(_WIDGET_JS)
    except Exception:  # noqa: BLE001
        return None
    return info if isinstance(info, dict) else None


def _es_password(loc) -> bool:
    """¿Es un ``<input type=password>``? (para no poner lo tecleado en un mensaje). Ante la duda, ``True``."""
    try:
        return str(loc.get_attribute("type") or "").lower() == "password"
    except Exception:  # noqa: BLE001 — sin poder mirarlo, se trata como secreto
        return True


def _widget_kind(info: Optional[dict]) -> str:
    """Clasifica el widget → select|checkbox|radio|file|special|contenteditable|text (default text)."""
    if not info:
        return "text"
    tag = (info.get("tag") or "").lower()
    typ = (info.get("type") or "").lower()
    role = (info.get("role") or "").lower()
    if tag == "select":
        return "select"
    if info.get("editable"):
        return "contenteditable"
    if tag == "input":
        if typ == "checkbox":
            return "checkbox"
        if typ == "radio":
            return "radio"
        if typ == "file":
            return "file"
        if typ in _SPECIAL_INPUT:
            return "special"
        return "text"
    if role == "checkbox":
        return "checkbox"
    return "text"


def _truthy(val: Optional[str]) -> bool:
    """¿El value pedido marca el checkbox? (para reencaminar un FILL sobre un checkbox)."""
    return str(val if val is not None else "").strip().lower() not in _FALSY


def _user_data_dir_arg(argv: list) -> Optional[str]:
    """Extrae el valor de ``--user-data-dir`` del ``cmdline`` de un proceso Chromium. Soporta ``--user-data-dir=<x>``
    (forma que usa Playwright) y la forma separada ``--user-data-dir`` ``<x>``. None si no aparece. Emparejar el
    valor EXACTO (no substring del cmdline) evita que el marcador 'base' case dentro de 'base#w1' de un hermano."""
    for tok in argv:
        if isinstance(tok, str) and tok.startswith("--user-data-dir="):
            return tok.split("=", 1)[1]
    for j, tok in enumerate(argv):
        if tok == "--user-data-dir" and j + 1 < len(argv):
            return argv[j + 1]
    return None


_AVISO_SIN_PSUTIL = [False]


def _avisar_sin_psutil() -> None:
    """Un aviso por proceso, AL ARRANCAR el presupuesto, si no hay ``psutil``: el watchdog no tiene con qué matar el
    Chromium vencido (la imagen de Docker de referencia instala solo ``fast``) y antes solo se enteraba quien leía el
    log del momento en que vencía. No cambia lo que hace el watchdog."""
    if _AVISO_SIN_PSUTIL[0]:
        return
    try:
        import psutil  # noqa: F401
        return
    except Exception:  # noqa: BLE001
        pass
    _AVISO_SIN_PSUTIL[0] = True
    log.warning("item_budget_s pedido pero psutil no está instalado (extra [batch]): pasado el presupuesto NO se "
                "mata el Chromium del ítem; solo acotan los timeouts por acción")


class _Watchdog:
    """Mata el subárbol de CHROMIUM de ESTE ítem si excede su presupuesto → NADA cuelga indefinidamente. Mata el
    PROCESO (no llama a Playwright desde otro hilo: la sync API no es thread-safe; matar el proceso hace que la
    llamada pendiente reviente con ``TargetClosedError``, que el runner ya convierte en ``RunResult(ok=False)``).
    Best-effort: si ``psutil`` no está, avisa y NO mata (los timeouts por-acción siguen acotando).

    Alcance ACOTADO al navegador de ESTE ítem (``profile_marker`` = su ``--user-data-dir``, único por worker): bajo
    ParallelBatch los N workers son HILOS del MISMO proceso, así que TODOS sus Chromium son hijos del mismo PID. Un
    kill por-nombre a nivel de proceso derribaría los navegadores SANOS de los otros workers (→ TargetClosedError
    espurio en ítems que iban bien). Filtrar por el user-data-dir del ítem mata solo el navegador vencido."""

    def __init__(self, budget_s: float):
        self.budget_s = float(budget_s)
        self.fired = False
        self.profile_marker: Optional[str] = None      # se fija tras lanzar el navegador (su --user-data-dir)
        self._timer: Any = None

    def start(self) -> None:
        import threading
        _avisar_sin_psutil()
        self._timer = threading.Timer(self.budget_s, self._kill)
        self._timer.daemon = True
        self._timer.start()

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()

    def _kill(self) -> None:
        self.fired = True
        try:
            import os
            import psutil
        except Exception:  # noqa: BLE001 — psutil opcional
            log.warning("watchdog: presupuesto excedido pero psutil no está → no se mató Chromium "
                        "(los timeouts por-acción siguen acotando el cuelgue)")
            return
        # EXIGIR marcador no vacío para matar: sin él NO se puede atribuir el navegador a ESTE ítem, y matar 'por
        # nombre' derribaría los Chromium sanos de OTROS workers de un mismo ParallelBatch. Conservador: si aún no
        # hay marcador (ventana de arranque), se ABSTIENE — los timeouts por-acción siguen acotando el cuelgue.
        marker = os.path.normcase(os.path.normpath(self.profile_marker)) if self.profile_marker else ""
        if not marker:
            log.warning("watchdog: presupuesto excedido pero sin marcador de perfil → no se mató Chromium "
                        "(evita derribar navegadores de otros workers; los timeouts por-acción acotan el cuelgue)")
            return
        try:
            me = psutil.Process(os.getpid())
            for ch in me.children(recursive=True):
                try:
                    nm = (ch.name() or "").lower()
                    if not any(k in nm for k in ("chrome", "chromium", "headless")):  # NO el node driver
                        continue
                    # ACOTAR al navegador de ESTE ítem: emparejar el valor EXACTO de --user-data-dir del cmdline con
                    # el marcador (igualdad de ruta normalizada, NO substring). Sin substring 'base' no casa dentro
                    # de 'base#w1' → el worker base ya NO mata a sus hermanos base#wN (su ruta es prefijo, no igual).
                    try:
                        udd = _user_data_dir_arg(ch.cmdline() or [])
                    except Exception:  # noqa: BLE001 — sin cmdline no se puede atribuir → no matar (conservador)
                        continue
                    if udd is None or os.path.normcase(os.path.normpath(udd)) != marker:
                        continue
                    ch.kill()
                except Exception:  # noqa: BLE001
                    continue
        except Exception as _exc:  # noqa: BLE001
            log.debug("watchdog: no se pudo recorrer los procesos hijos (%s)", type(_exc).__name__)
            pass


def _norm_echo(s: Any) -> str:
    """Normaliza para comparar el ECO (lo escrito vs lo que quedó en el DOM): trim + casefold + colapsa espacios.
    v1 BINARIO: coincide-tras-normalizar o falla el paso. (La taxonomía de máscaras/ECO_TRANSFORMADO es v2; para
    máscaras el autor usa un ``expect`` explícito con el valor ya formateado.)"""
    return re.sub(r"\s+", " ", str(s if s is not None else "").strip().casefold())


def _date_triple(s: Any, fmt: str):
    """(día, mes, año) de un string de fecha según ``fmt`` (tokens d/m/y). None si no parsea. Se compara la
    TRIPLETA (nunca por ``Date`` — evita off-by-one de zona horaria)."""
    nums = re.findall(r"\d+", str(s if s is not None else ""))
    toks = re.findall(r"d+|m+|y+", (fmt or "").lower())
    if len(nums) < 3 or len(toks) < 3:
        return None
    d = m = y = None
    for tok, num in zip(toks, nums):
        if tok[0] == "d":
            d = int(num)
        elif tok[0] == "m":
            m = int(num)
        else:
            y = int(num) if len(num) == 4 else 2000 + int(num)
    return (d, m, y) if (d and m and y) else None


def _date_ok(got_display: str, got_fmt: str, iso: str) -> bool:
    """¿El display releído del DOM representa la MISMA fecha que ``iso`` (yyyy-mm-dd)? Compara tripletas → tolera
    el reformateo legítimo de la máscara ('17/7/2026' == '17/07/2026')."""
    want = _date_triple(iso, "yyyy-mm-dd")
    have = _date_triple(got_display, got_fmt)
    return want is not None and have is not None and want == have


def _format_iso(iso: str, fmt: str) -> str:
    """ISO yyyy-mm-dd → display según ``fmt`` (dd/mm/yyyy, d/m/yy, mm-dd-yyyy…). Reemplaza tokens de mayor a menor."""
    try:
        y, mo, d = iso.split("-")
    except ValueError:
        return iso
    out = (fmt or "dd/mm/yyyy").lower()
    for tok, val in (("yyyy", y), ("yy", y[2:]), ("mm", mo), ("dd", d), ("m", str(int(mo))), ("d", str(int(d)))):
        out = out.replace(tok, val)
    return out


# JS del gate: textos de las señales de ERROR VISIBLES. ARIA ([aria-invalid], [role=alert] CON texto — un
# contenedor vacío-desde-load NO es error, ARIA19) + clases de framework (MUI/Angular/Bootstrap) + extras.
_ERROR_SIGNALS_JS = r"""
(args) => {
  const sels = args.sels || [], extra = args.extra || [];
  const base = ['[aria-invalid="true"]','[role="alert"]','.Mui-error','.ng-invalid.ng-touched',
                '.is-invalid','.invalid-feedback','.field-error','.validation-summary-errors','.error'];
  const selectors = extra.concat(base);
  // SCOPE a los form(s) del write-set (evita falsos-positivos de un .error de un banner/ad ajeno). Si el
  // write-set no está en un form (submit por JS), se busca en todo el document (fallback conservador).
  const roots = new Set();
  for (const s of sels) { let el; try { el = document.querySelector(s); } catch(e) { continue; }
    if (el) { const f = el.closest('form'); if (f) roots.add(f); } }
  const scopes = roots.size ? [...roots] : [document];
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0'; };
  const out = [];
  for (const scope of scopes) {
    for (const sel of selectors) {
      let els; try { els = scope.querySelectorAll(sel); } catch (e) { continue; }
      for (const el of els) {
        if (!vis(el)) continue;
        const role = (el.getAttribute && el.getAttribute('role')) || '';
        const ai = el.getAttribute && el.getAttribute('aria-invalid') === 'true';
        const txt = (el.innerText || el.textContent || '').trim();
        if (role === 'alert' && !txt) continue;       // alert vacío no es error (ARIA19)
        out.push(txt.slice(0, 80) || (ai ? 'aria-invalid' : sel));
        if (out.length >= 8) return out;
      }
    }
  }
  return out;
}
"""

# checkValidity ACOTADO a los forms del write-set (no a TODO document.forms: un buscador con required en el header
# no debe cuarentenar cada escritura). null = no se pudo localizar el form → no bloquear por esto.
_CHECK_VALIDITY_JS = r"""
(sels) => {
  const forms = new Set();
  for (const s of sels) { let el; try { el = document.querySelector(s); } catch(e) { continue; }
    if (el) { const f = el.closest('form'); if (f) forms.add(f); } }
  if (forms.size === 0) return null;
  for (const f of forms) if (!f.checkValidity()) return false;
  return true;
}
"""


@dataclass
class RunResult:
    recipe: str
    query: str
    ok: bool
    data: Optional[dict] = None
    evidence: Optional[Evidence] = None
    journal: Optional[Journal] = None
    error: Optional[str] = None
    captcha_attempts: int = 0
    updated_recipe: Optional[Recipe] = None   # COPIA con los selectores APRENDIDOS (persistir con .save)
    meta: dict = field(default_factory=dict)  # procedencia de selectores, peldaño por campo, captcha
    quarantined: bool = False   # el GATE pre-submit dijo NO (culpa del dato/portal-ítem): NO se envió. DLQ.
    ambiguous: bool = False     # submit DESPACHADO sin confirmar: quizá envió. ¡Reconciliar antes que nada!
    downloads: list = field(default_factory=list)   # pasos ``download``: [{step,path,sha256,size,suggested_filename,...}]
    blocked: Optional[dict] = None  # Config.host_gate: freno del servidor visto en la corrida {group,status,reason,until,
    #                                 data_resource,count}; con data_resource la corrida NUNCA es ok (RN-02)
    retry_after_s: Optional[float] = None   # cuánto falta para que termine ese alto al devolver el resultado
    # meta['submit_outcome'] ∈ committed|already_done|uncertain|failed_not_sent|None (tipado del resultado).

    @property
    def found(self) -> int:
        """Cuántos campos de ``data`` traen un dato HALLADO (no None, no vacío). Señal independiente de ``ok``:
        una receta con todos los campos opcionales puede dar ``ok=True`` sin ningún dato (ver ``empty``)."""
        return _count_found(self.data) if isinstance(self.data, dict) else 0

    @property
    def empty(self) -> bool:
        """True si la corrida no trajo NINGÚN dato (``found == 0``). Con ``Recipe.require_data=True`` eso es ok=False."""
        return self.found == 0


def _has_value(v: Any) -> bool:
    """Un dato HALLADO: no None, no texto en blanco, no lista/dict vacío (una tabla con 0 filas no es un dato)."""
    if v is None:
        return False
    if isinstance(v, str):
        return bool(v.strip())
    if isinstance(v, (list, dict, tuple)):
        return len(v) > 0
    return True


def _count_found(data: Optional[dict], fields: Optional[list] = None) -> int:
    """Campos con dato hallado; con ``fields`` cuenta solo los declarados en la receta."""
    if not data:
        return 0
    names = [f.name for f in fields] if fields else list(data)
    return sum(1 for n in names if _has_value(data.get(n)))


# Lo que navega un ``goto`` de receta o del agente sin ``Config.goto_any_scheme``: la web, ``about:blank`` y las
# páginas en línea (``data:``, origen opaco: no abren archivos). Fuera quedan ``file:``, ``view-source:``, ``chrome:``,
# ``devtools:``, ``javascript:``… Sin esto una receta ajena (biblioteca, MCP, la que deja ``explore``) o el LLM de
# ``explore`` (que lee la página: una inyección) abría un archivo local y lo extraía o lo mandaba al modelo.
_ESQUEMA_URL = re.compile(r"\s*([A-Za-z][A-Za-z0-9+.\-]*):")


def goto_bloqueado(url: Any, cfg: Any) -> Optional[str]:
    """``None`` si ``url`` se puede navegar; si no, el motivo (sin la URL: puede llevar una ruta local)."""
    if getattr(cfg, "goto_any_scheme", False) in (True, 1):
        return None
    # Como el analizador de URL de Chromium (WHATWG): quita tabuladores y saltos de línea EN CUALQUIER PUNTO y los
    # caracteres de control y espacios de los extremos; «fi\nle:///…» o «\x01file:///…» abren el archivo igual.
    texto = re.sub(r"[\t\r\n]", "", str(url or "")).strip("".join(map(chr, range(0x21))))
    m = _ESQUEMA_URL.match(texto)
    esquema = m.group(1).lower() if m else ""
    if esquema in ("http", "https", "data") or texto.lower() == "about:blank":
        return None
    if not m:
        return None                                      # sin esquema: Playwright la rechaza, como siempre
    return (f"goto a un esquema que no es la web ({esquema}:): solo http, https, data y about:blank; "
            "Config(goto_any_scheme=True) lo permite")


def _guarda_ssrf(cfg) -> dict:
    """Los kwargs de la guarda SSRF (:mod:`talos.netguard`) para las vías HTTP sin navegador (transporte aprendido,
    JSON embebido, fast-path). Vacío si ``block_private_networks`` está apagado: la llamada queda idéntica."""
    if not getattr(cfg, "block_private_networks", False):
        return {}
    return {"block_private": True, "allow_hosts": tuple(getattr(cfg, "private_network_allow", ()) or ()),
            "proxy_dns": True if getattr(cfg, "block_private_proxy_dns", False) else None}


def _cookies_sitio(cfg) -> dict:
    """``{"cookies": ...}`` con ``Config.site_cookies`` para las vías HTTP sin navegador; vacío si no hay."""
    from .sitecookies import records
    propias = records(cfg)
    return {"cookies": propias} if propias else {}


def _cuerpo_http(cfg) -> dict:
    """``Config.http_max_body_mb``/``http_strict_decoding`` para el fast-path y el JSON embebido; vacío por defecto."""
    from .http import body_options
    return body_options(cfg)


def _make_resource_blocker(blocked_types) -> "ResourceBlocker":
    """Handler de ``route`` que ABORTA los tipos de recurso indicados (imágenes/fuentes/media) y deja pasar
    el resto vía ``fallback`` (compone con otras rutas, p. ej. WriteGuard). Velocidad L3: no descargar lo que no
    hace falta para el dato acelera la carga. A propósito NO se bloquean ``script``/``stylesheet``/``document``
    (pueden condicionar el render del dato). Guardado: ante cualquier error, deja pasar (nunca colgar la nav).
    Es un :class:`talos.resource_block.ResourceBlocker`: cuenta lo abortado (``.snapshot()``)."""
    from .resource_block import ResourceBlocker
    return ResourceBlocker(blocked_types)


class _Cursor:
    """Recorre los pasos con SALTO (``foreach`` vuelve al inicio de su cuerpo). Entrega ``(i, step)`` y, al final, un
    centinela ``(len(steps), None)`` para que el bucle pueda cerrar un foreach cuyo cuerpo llega hasta el último paso."""

    def __init__(self, steps: list, start: int = 0):
        self.steps, self.pos = steps, start

    def __iter__(self):
        return self

    def __next__(self):
        n = len(self.steps)
        if self.pos > n:
            raise StopIteration
        i = self.pos
        self.pos += 1
        return i, (self.steps[i] if i < n else None)

    def jump(self, j: int) -> None:
        self.pos = j


class _Flow:
    """Estado de flujo de UNA corrida: página activa (la pila de popups) y el ``foreach`` en curso (uno a la vez)."""

    def __init__(self, page, cursor: _Cursor):
        self.origin, self.cursor = page, cursor
        self.stack: list = []            # popups abiertos, el más reciente al final
        self.loop: Optional[dict] = None
        self.acc: Optional[dict] = None  # datos de la vuelta en curso (los EXTRACT del cuerpo escriben aquí)

    @property
    def cur(self):
        return self.stack[-1] if self.stack else self.origin


_MISSING = object()


class RecipeRunner:
    """Ejecuta recetas sobre un :class:`Talos` (reusa su captcha/modelo/evidencia)."""

    def __init__(self, talos: "Talos"):
        self.talos = talos

    def run(self, recipe: Recipe, query: str = "", params: Optional[dict] = None, *,
            dlq: Any = None, notify: Optional[Callable[[str, "RunResult"], None]] = None,
            require_alerting: bool = False, redact_pii: bool = False,
            change_store: Any = None, change_ignore: Iterable[str] = (), change_log: Any = None,
            **kwargs: Any) -> RunResult:
        """Envoltura OPERATIVA de :meth:`_run_impl` (el motor). Añade, sin tocar el núcleo:
        - ``dlq``: :class:`talos.dlq.Quarantine` o ruta → escribe un registro por ítem cuarentenado/ambiguo (cola
          consultable para revisión offline). ``redact_pii=True`` enmascara la cédula (query) en lo persistido.
        - ``notify``: callable ``(outcome, result)`` en TODA salida terminal (el caller manda webhook/heartbeat).
        - ``require_alerting``: una receta de ESCRITURA sin ``dlq`` NI ``notify`` → fail-fast (una cuarentena
          silenciosa en un servidor = fail-un-loud). Aplica también a un ``run()`` SUELTO (no solo al lote).
        - ``change_store``: :class:`talos.changes.SnapshotStore` → versiona el registro (change-tracking); en un
          cambio real notifica ('changed') y lo escribe en ``change_log`` si se da. ``change_ignore`` = campos que
          varían por consulta. Solo emite si el run está SANO (una página bloqueada nunca se lee como 'cambió')."""
        write_recipe = any(s.submit for s in recipe.steps)
        submitting = write_recipe and not kwargs.get("dry_run", False) and kwargs.get("allow_mutation", True)
        if submitting and require_alerting and dlq is None and notify is None:
            return RunResult(recipe.name, query, ok=False, updated_recipe=recipe.copy(),
                             error="require_alerting: receta de ESCRITURA sin dlq ni notify (cuarentena silenciosa)")
        # Coherencia PII: pedir redacción del DLQ pero dejar la business-key EN CLARO en el ledger es incoherente
        # (la cédula seguiría a disco sin redactar). Antes era silencioso; ahora fail-fast RUIDOSO. NO forzamos
        # hash_key desde aquí: cambiaría la idem-key y re-enviaría un submit ya COMMITTED (doble-envío). El operador
        # lo declara en la receta (key estable, parte de la identidad de la receta).
        if submitting and redact_pii and not (recipe.submit_gate or {}).get("hash_key"):
            return RunResult(recipe.name, query, ok=False, updated_recipe=recipe.copy(),
                             error="redact_pii=True exige submit_gate.hash_key=True en receta de ESCRITURA "
                                   "(si no, la business-key queda EN CLARO en el ledger)")
        cfg = getattr(self.talos, "config", None)
        from . import learned as _learned               # Config.learned_state: lo aprendido por identidad, fuera de la receta
        recipe, _aprendido = _learned.begin(cfg, recipe, kwargs.get("identity"))
        from ._usage import run_scope as _uso_por_corrida   # costo LLM de ESTA corrida aunque el modelo se comparta
        with _otel.activar(bool(getattr(cfg, "otel", False))), _hostgate.activar(cfg) as _frenos, \
                _uso_por_corrida(*self._instrumented_models()), \
                _otel.span("talos.run_recipe", {"talos.recipe": recipe.name, "talos.steps": len(recipe.steps)}) as sp:
            result = _hostgate.aplicar(self._run_impl(recipe, query, params, **kwargs), _frenos)
            if result is not None:
                _otel.poner(sp, **{"talos.ok": bool(result.ok), "talos.elapsed_ms": result.meta.get("elapsed_ms"),
                                   "talos.found": result.found if result.ok else None})
        if _aprendido is not None and result is not None:
            _aprendido.guardar(result)
        _sec = _secretos.de_config(cfg, params)          # opt-in Config.secret_params: tapa meta/error (no data)
        if _sec and result is not None:
            result.meta, result.error = _secretos.tapar(result.meta, _sec), _secretos.tapar(result.error, _sec)
        self._emit_ops(result, dlq, notify, redact_pii)
        self._emit_change(result, change_store, change_ignore, change_log, notify)
        return result

    @staticmethod
    def _emit_ops(result: "RunResult", dlq, notify, redact_pii: bool) -> None:
        """DLQ (solo terminal-malo) + notify (toda salida terminal). Best-effort: jamás tumba la corrida."""
        if result is None:
            return
        outcome = (result.meta or {}).get("submit_outcome") or ("ok" if result.ok else "fail")
        if dlq is not None and (result.quarantined or result.ambiguous):
            from .dlq import Quarantine
            q = dlq if isinstance(dlq, Quarantine) else Quarantine(dlq, redact_pii=redact_pii)
            ev = getattr(getattr(result, "evidence", None), "screenshot_path", None)
            idem = (result.meta or {}).get("idem_key")      # ya hasheada si hash_key → sin PII en claro
            try:
                q.record(result.recipe, result.query, result.error or "", outcome, evidence=ev, idem_key=idem)
            except Exception as _exc:  # noqa: BLE001
                log.warning("dlq: no se pudo registrar el ítem en la cuarentena (%s)", type(_exc).__name__)
                pass
        if notify is not None:
            try:
                notify(outcome, result)
            except Exception as _exc:  # noqa: BLE001
                log.warning("notify no pudo entregar el aviso (%s)", type(_exc).__name__)
                pass

    @staticmethod
    def _emit_change(result, change_store, change_ignore, change_log, notify) -> None:
        """Change-tracking (opt-in): versiona el registro; en un cambio real notifica + registra. Best-effort,
        jamás tumba la corrida. Solo emite si el run está SANO (el gate vive en :func:`talos.changes.track`)."""
        if change_store is None or result is None:
            return
        try:
            from .changes import ChangeLog, default_key, track
            # Snapshot PREVIO (para revertir la base si el registro durable falla): track() avanza la base a disco
            # ANTES de que aquí podamos entregarla a un sink durable; si record() falla y la base ya avanzó, la
            # próxima corrida vería 'same' y el cambio se perdería PARA SIEMPRE. Guardar el previo permite re-detectar.
            try:
                prev_snap = change_store.get(default_key(result))
            except Exception as _exc:  # noqa: BLE001
                log.debug("change-tracking: no se pudo leer la base previa (%s)", type(_exc).__name__)
                prev_snap = None
            cs = track(result, change_store, ignore=tuple(change_ignore or ()))
            if cs is None:                                # sin veredicto (run no-sano/sin datos) → no afirmar nada
                return
            if isinstance(result.meta, dict):
                result.meta.setdefault("change", {"status": cs.status,
                                                  "fields": [c["field"] for c in cs.changes]})
            if cs.status != "changed":
                return
            # Entrega a los SINKS del cambio (log durable y/o notify), en bloques INDEPENDIENTES: un fallo de uno NO
            # debe saltarse el otro (antes un record() que lanzaba se tragaba TODO y nunca notificaba). track() YA
            # avanzó la base a disco; si el cambio no queda entregado hay que REVERTIR la base para RE-DETECTARLO la
            # próxima corrida — si no, se vería 'same' y el cambio se perdería PARA SIEMPRE (se derrota el propósito
            # del change-tracking). Los sinks NO son intercambiables: el change_log es el registro DURABLE y auditable (el "item de
            # mayor valor" del change-tracking), mientras que notify es una alerta EFÍMERA (una vez vista, se fue). Por eso la
            # durabilidad se evalúa POR-SINK, no con un "basta uno":
            #   - si el sink DURABLE está y FALLA → revertir SIEMPRE, aunque notify haya entregado. Una alerta viva no
            #     sustituye al registro auditable: si no se re-detecta, el ChangeLog NUNCA contendrá esa transición y
            #     un auditor jamás la verá. La posible doble-notificación de la próxima corrida es PREFERIBLE a perder
            #     el registro durable (regresión del criterio anterior "≥1 sink entregó ⇒ no revertir").
            #   - si NO hay sink durable (solo notify): basta con que la alerta efímera se entregue para no revertir;
            #     solo si el/los sink(s) efímero(s) fallan TODOS se revierte (no había registro durable que proteger).
            sinks = 0
            delivered = False               # ¿algún sink (durable o efímero) confirmó la entrega?
            durable_failed = False          # ¿el sink DURABLE estaba presente y falló? (fuerza revert)
            if change_log is not None:
                sinks += 1
                try:
                    (change_log if hasattr(change_log, "record") else ChangeLog(change_log)).record(cs)
                    delivered = True
                except Exception:  # noqa: BLE001 — el sink DURABLE falló → hay que revertir para no perder el registro
                    durable_failed = True
                    log.warning("change-tracking: no se pudo registrar el cambio en el log", exc_info=True)
            if notify is not None:
                sinks += 1
                try:
                    notify("changed", result)
                    delivered = True
                except Exception:  # noqa: BLE001 — notify falló; se evalúa el revert tras probar TODOS los sinks
                    log.warning("change-tracking: notify('changed') lanzó (best-effort)", exc_info=True)
            # Revertir la base (que track() ya avanzó) al estado previo cuando: (a) el sink DURABLE falló —perder el
            # registro auditable pesa más que una re-alerta—, o (b) había sinks y NINGUNO entregó. Sin sinks
            # (change_store como único destino, el cambio queda en meta['change']) NO se revierte: no había a quién
            # entregar. Requiere ``prev_snap`` (la primera detección de un registro no tiene estado previo al que volver).
            if prev_snap is not None and (durable_failed or (sinks and not delivered)):
                log.warning("change-tracking: el cambio no quedó entregado de forma durable; se revierte la base "
                            "para re-detectarlo la próxima corrida", exc_info=True)
                try:
                    change_store.put(cs.key, prev_snap)
                except Exception as _exc:  # noqa: BLE001
                    log.warning("change-tracking: no se pudo revertir la base (%s)", type(_exc).__name__)
                    pass
        except Exception as _exc:  # noqa: BLE001
            log.warning("change-tracking: el seguimiento de cambios falló y se omitió (%s)", type(_exc).__name__)
            pass

    def _run_impl(self, recipe: Recipe, query: str = "", params: Optional[dict] = None, *,
                  journal: Optional[Journal] = None, checkpoint_path: "str | Path | None" = None,
                  resume: bool = False, allow_mutation: bool = True,
                  prefer_http: Optional[bool] = None, respect_robots: bool = False,
                  shadow_rate: float = 0.0, throttle: Optional[bool] = None, dry_run: bool = False,
                  page_hook: Optional[Callable[[Any], None]] = None,
                  block_service_workers: bool = False,
                  submit_ledger: "str | Path | SubmitLedger | None" = None,
                  force_resubmit: bool = False, item_budget_s: Optional[float] = None,
                  identity: Optional[str] = None) -> RunResult:
        """Ejecuta ``recipe`` para ``query`` (+ ``params`` extra declarados en ``recipe.params``).

        - ``checkpoint_path``/``resume``: reanudación real — carga el checkpoint si corresponde y rebobina
          al último GOTO (re-navega y re-llena; el estado de un form no sobrevive a un proceso nuevo).
        - ``allow_mutation=False``: bloquea fill/click/select/press (previsualización read-only).
        - ``prefer_http=True``: intenta el FAST-PATH HTTP (extrae sin navegador si el sitio es estático/GET;
          ver :mod:`talos.fastpath`). ``None`` (por defecto) = lo que diga ``Config.prefer_http`` (False salvo
          ``Config.fast()``). La vía HTTP deja como evidencia el CUERPO de la respuesta (sha256 + volcado, sin screenshot
          porque no hay navegador) y lo sella en el ``provenance_ledger`` si está configurado. No aplica al reanudar.
        - ``throttle``: ``None`` = lo que diga ``Config.adaptive_throttle``. Gobierna el ritmo por dominio; en la ruta
          HTTP una corrida limpia recompensa y un freno (403/429/503, ``Retry-After``) castiga, igual que por navegador.
        - ``respect_robots=True``: cortesía ``robots.txt`` (opt-in, fail-open) — un chequeo a la URL de entrada.
        - ``page_hook``: se invoca con la ``page`` recién creada, ANTES de tocar el sitio (seam de testeo:
          instalar ``WriteGuard`` vía ``page.route`` u otro tap). No-op por defecto → sin efecto en prod.
        - ``block_service_workers=True``: crea el contexto con ``service_workers='block'`` (el harness lo usa
          para que ningún request escape a ``page.route``). Default False → comportamiento normal.
        - ``identity``: OVERRIDE del perfil persistente (user-data-dir) a usar. Por defecto ``None`` → se usa
          ``recipe.identity`` (comportamiento de siempre). El ejecutor PARALELO (:class:`talos.concurrent.ParallelBatch`)
          lo usa para dar a cada hilo su PROPIO perfil en disco: dos Chromium sobre el MISMO user-data-dir se
          corrompen/fallan, así que cada worker corre contra una copia aislada de la identidad.
        """
        t = self.talos
        try:
            recipe.validate()                        # foreach/popup/download: errores claros antes de copiar/abrir nada
        except ValueError as exc:
            return RunResult(recipe.name, query, ok=False, updated_recipe=recipe, error=f"receta inválida: {exc}")
        recipe = recipe.copy()                       # C8: no mutar la receta del caller
        _cfg = getattr(t, "config", None)            # FakeTalos (tests) no la tiene; Talos real siempre sí
        if prefer_http is None:                      # el kwarg manda; si no se pasa, decide la Config (opt-in)
            prefer_http = bool(getattr(_cfg, "prefer_http", False))
        if throttle is None:
            throttle = bool(getattr(_cfg, "adaptive_throttle", False))
        if _cfg is not None and getattr(_cfg, "require_proxy", False) and not getattr(_cfg, "proxy", None):
            return RunResult(recipe.name, query, ok=False, updated_recipe=recipe,   # egreso fail-closed, TODA vía
                             error="require_proxy=True sin config.proxy: egreso fail-closed (no IP directa)")
        params = dict(params or {})
        faltan = [p for p in recipe.params if p not in params]
        if faltan:
            return RunResult(recipe.name, query, ok=False,
                             error=f"faltan parámetros declarados: {faltan}", updated_recipe=recipe)
        vals = {"query": query, "start_url": recipe.start_url, **params}
        # L0: validar los params de ENTRADA contra sus regex ANTES de navegar → cuarentena SIN gastar navegador
        # si el dato de entrada está malformado (p.ej. una cédula que no cumple ^\d{6,10}$).
        bad = self._bad_params(recipe, query, params,
                               estricto=bool(getattr(getattr(self.talos, "config", None), "strict_guards", True)))
        if bad:
            return RunResult(recipe.name, query, ok=False, quarantined=True, updated_recipe=recipe,
                             error=f"parámetro(s) de entrada malformado(s) (L0, sin navegador): {bad}",
                             meta={"submit_outcome": "quarantined", "bad_params": bad})
        self._inject_captcha(recipe)                 # requires_captcha → inserta acción CAPTCHA antes del submit

        # LEDGER de envíos (at-most-once DURABLE). OBLIGATORIO si la receta ESCRIBE de verdad (tiene paso submit y
        # no es dry-run/preview): sin él NO se puede garantizar 'no doble envío' → fail-fast en runtime (no convención).
        write_recipe = any(s.submit for s in recipe.steps)
        ledger: Optional[SubmitLedger] = None
        if write_recipe and not dry_run and allow_mutation:
            if submit_ledger is None:
                return RunResult(recipe.name, query, ok=False, updated_recipe=recipe,
                                 error="receta de ESCRITURA requiere 'submit_ledger' (at-most-once durable): ausente")
            ledger = submit_ledger if isinstance(submit_ledger, SubmitLedger) else SubmitLedger(submit_ledger)
            try:
                ledger.selfcheck()                   # fail-CLOSED: corrupto → no se puede probar 'no enviado'
            except LedgerCorrupt as e:
                return RunResult(recipe.name, query, ok=False, updated_recipe=recipe,
                                 error=f"ledger de envíos corrupto (fail-closed, NO se envía): {e}")

        # Cortesía robots.txt (opt-in): un chequeo a la URL de entrada; fail-open si no hay robots.
        if respect_robots:
            gate = self._robots_gate(recipe, vals, query)
            if gate is not None:
                return gate
        # FAST-PATH HTTP (opt-in): extrae sin navegador si el sitio es estático/GET. No al reanudar (el
        # checkpoint asume el flujo con navegador). http_extract se ABSTIENE (None) si no aplica → seguimos.
        governed = False                                 # el fast-path también debe respetar throttle+crawl-delay
        # GATE at-most-once: el atajo HTTP (transporte directo + fast-path) es SOLO para recetas de LECTURA. Una
        # receta de ESCRITURA (write_recipe: tiene paso submit) JAMÁS toma el atajo: replay_transport ejecutaría el
        # POST aprendido SALTÁNDOSE el SubmitLedger, el gate pre-submit y la idem-key → DOBLE ENVÍO irreversible; y
        # un GET inofensivo aprendido devolvería ok=True SIN enviar (falso 'éxito'). Fail-closed: 'not write_recipe'.
        if prefer_http and not resume and not write_recipe:
            if throttle:
                self._govern_rate(self._entry_url(recipe, vals), respect_robots)
                governed = True                          # no volver a dormir en la vía navegador (evita doble-throttle)
            # TRANSPORTE DIRECTO aprendido primero: cubre lo que el fast-path NO (el dato tras un form-search que
            # dispara un XHR). replay_transport valida obligatorios + confirm_field o se abstiene (None).
            # require_data (opt-in): un atajo que vuelve ok pero SIN ningún dato se descarta (cae al navegador, que
            # aplica el mismo contrato) en vez de entregar un ok vacío.
            direct = self._try_transport(recipe, query, params)
            if direct is not None and not (recipe.require_data and direct.ok and direct.empty):
                return direct
            emb = self._try_embedded(recipe, query, params)       # opt-in Config.embedded_json (no-op si apagado)
            if emb is not None and not (recipe.require_data and emb.ok and emb.empty):
                return emb
            fast = self._try_fast_path(recipe, query, params)
            if fast is not None and not (recipe.require_data and fast.ok and fast.empty):
                return fast

        rhash = recipe.structural_hash()
        # Con seal_profile el checkpoint va sellado (URLs con tokens, la consulta, errores): talos.journal.
        from .sealedprofile import applies as _sella_perfil
        _sellar_diario = bool(checkpoint_path) and _sella_perfil(t.config)
        journal = journal or Journal.load_or_new(checkpoint_path, recipe.name, query, rhash,
                                                 seal_key=getattr(t.config, "seal_key", None))
        if _sellar_diario:
            journal.sealed, journal.seal_key = True, getattr(t.config, "seal_key", None)
        journal.secretos = _secretos.de_config(_cfg, params)     # Config.secret_params: tampoco en el diario ni su checkpoint
        if journal.recipe_hash is None:
            journal.recipe_hash = rhash
        start = self._resume_start(recipe, journal) if resume else 0

        accum: dict[str, Any] = {}
        # ``write_recipe``: hay un paso submit → receta de ESCRITURA. Gatea el auto-eco por paso (para NO cambiar
        # el comportamiento del consumidor de LECTURA vendorizado, cuyas cajas de búsqueda reformatean).
        meta: dict[str, Any] = {"selector_sources": {}, "field_rungs": {}, "captcha": None, "healings": [],
                                "resumed_from": start if resume else None,
                                "write_recipe": write_recipe, "force_resubmit": force_resubmit}

        # CERTIFICACIÓN autónoma (opt-in por submit_gate.require_certification): una receta NUEVA o re-autorada
        # (structural_hash != certified_hash) corre su PRIMER ítem como dry-run GATEADO (llena + valida el gate,
        # NO envía). Verde → se persiste certified_hash y se re-encola (RunResult ok=False, staged); roja →
        # cuarentena. Así una reparación del agente JAMÁS estrena su estructura nueva sobre un submit irreversible.
        if (write_recipe and not dry_run and allow_mutation
                and (recipe.submit_gate or {}).get("require_certification")
                and rhash != recipe.meta.get("certified_hash")):
            meta["certifying"] = True

        t0 = time.monotonic()
        from ._usage import reset_models
        reset_models(self._instrumented_models())    # instrumentación: costo LLM por ESTA corrida

        # Salt de humanización POR-CORRIDA: renueva la trayectoria de ratón/cadencia en cada corrida cuando el
        # operador NO fijó humanize_seed (evita la firma 'idéntica en cada corrida'). Determinista si hay seed fija.
        self._humanize_run_salt = random.getrandbits(48)
        # Watchdog por ÍTEM (opt-in): si la corrida excede el presupuesto, mata Chromium → nada cuelga.
        _identity_used = identity or recipe.identity
        watchdog = _Watchdog(item_budget_s) if item_budget_s and item_budget_s > 0 else None
        if watchdog is not None:
            # Fijar el marcador (user-data-dir de ESTE ítem, único por worker) ANTES de arrancar el timer: si el
            # presupuesto vence durante el arranque del navegador, el kill acotado sigue teniendo a quién apuntar y
            # NO derriba los Chromium sanos de otros workers de un mismo ParallelBatch (el marcador vacío se abstiene).
            try:
                if getattr(t.config, "cdp_url", None):
                    raise RuntimeError("cdp")       # navegador ajeno: el watchdog NUNCA lo mata (sin marcador se abstiene)
                from .browser import profile_path_for
                from .sealedprofile import data_dir_for     # con seal_profile, Chromium corre en la carpeta en RAM
                watchdog.profile_marker = str(data_dir_for(t.config, profile_path_for(t.config, _identity_used)))
            except Exception as _exc:  # noqa: BLE001 — sin marcador el kill se abstiene (conservador, ver _Watchdog._kill)
                log.debug("watchdog: sin marcador de perfil (%s)", type(_exc).__name__)
                pass
            watchdog.start()
        try:
            with TalosBrowser(t.config) as browser:
                with browser.context(identity=_identity_used,
                                     service_workers=("block" if block_service_workers else "allow")) as ctx:
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()
                    if getattr(t.config, "evidence_warc", False) and t.capture_evidence:   # opt-in: WARC reconstruido
                        from .warc import NavRecorder
                        NavRecorder(bool(getattr(t.config, "evidence_warc_secrets", False)),
                                    secrets=_secretos.de_config(t.config, params),
                                    xhr=bool(getattr(t.config, "evidence_warc_xhr", False))).install(page)
                    if page_hook is not None:                # seam de testeo: WriteGuard/route u otro tap sobre la page
                        page_hook(page)
                    # APRENDIZAJE del transporte directo (velocidad): observa los XHR de ESTA corrida para cachear el
                    # llamado que trae el dato. Solo si aún no hay transporte, no se reanuda y no está deshabilitado.
                    # Una vez aprendido, no se instala el tap → cero overhead en las corridas siguientes.
                    xhr_tap = None
                    # NO aprender el transporte en recetas de ESCRITURA: capturaría el POST de radicación y una corrida
                    # posterior con prefer_http lo REEJECUTARÍA como doble envío. El atajo directo solo existe para LECTURA.
                    if (recipe.transport is None and not resume and not write_recipe
                            and getattr(t.config, "learn_transport", True)):
                        from .transport import XhrTap
                        xhr_tap = XhrTap()
                        xhr_tap.install(page)
                    # L3: no descargar imágenes/fuentes/media. TalosBrowser.context() ya lo instaló a nivel de CONTEXTO
                    # (pestañas y popups) y lo dejó en ctx.talos_resource_blocker → no se reinstala aquí.
                    from .resource_block import ResourceBlocker
                    _blk = getattr(ctx, "talos_resource_blocker", None)
                    if not isinstance(_blk, ResourceBlocker):
                        _blk = None
                    if _blk is not None:
                        if page_hook is not None:
                            # Precedencia: las rutas de PÁGINA corren antes que las del contexto, y una que llama
                            # continue_() (WriteGuard lo hacía; hoy usa fallback()) le esconde la petición al
                            # bloqueador de contexto (medido, Playwright 1.61). Antes el bloqueador corría PRIMERO;
                            # se conserva registrando el MISMO handler en la página DESPUÉS del hook: lo que aborta
                            # aquí no llega al contexto y lo demás sigue por fallback → cada petición se cuenta 1 vez.
                            page.route("**/*", _blk)
                    elif getattr(t.config, "block_resources", ()):
                        # Contexto que no creó TalosBrowser (doble de prueba, conexión remota): por página, como antes.
                        _blk = _make_resource_blocker(t.config.block_resources)
                        page.route("**/*", _blk)
                    if throttle and not governed:            # gobernador de ritmo: cortés + anti-bloqueo de cuenta
                        self._govern_rate(self._entry_url(recipe, vals), respect_robots)
                    tracing = bool(getattr(t.config, "trace", False))
                    if tracing:
                        try:
                            ctx.tracing.start(screenshots=True, snapshots=True, sources=True)
                        except Exception as _exc:  # noqa: BLE001 — sin tracing no es fatal
                            log.debug("tracing no disponible (%s)", type(_exc).__name__)
                            tracing = False
                    result: Optional[RunResult] = None
                    redirect_pending = False                 # session_check="redirect": se mira tras el 1er goto
                    from . import handoff as _hand
                    _hand_prev = _hand.fijar(browser, _identity_used, page)   # relevo humano: pestaña/cuenta de ESTE hilo
                    try:
                        if not (resume and start > 0):
                            # login-on-demand si la sesión caducó
                            redirect_pending = bool(self._ensure_session(page, recipe, vals))
                        cursor = _Cursor(recipe.steps, start)
                        flow = _Flow(page, cursor)
                        for i, step in cursor:      # rebobinado: el cursor arranca en el punto de reanudación
                            pg = flow.cur            # página activa (la original, o el popup abierto por un paso ``popup``)
                            # Fin del cuerpo de un foreach (o de la receta): otra vuelta, o cierre del bucle.
                            if flow.loop is not None and i > flow.loop["end"]:
                                if self._foreach_advance(flow, vals, accum, meta):
                                    continue
                            if step is None:
                                break
                            if step.action == FOREACH:
                                try:
                                    self._foreach_start(flow, i, step, vals, accum, meta, journal, pg)
                                except Exception as exc:  # noqa: BLE001 — items ausentes/ilegibles: política del paso
                                    skip = step.optional or (step.on_fail or "").strip().lower() == "skip"
                                    journal.record(i, step.action, SKIPPED if skip else FAILED, url=pg.url,
                                                   error=str(exc)[:200])
                                    self._save_journal(journal, checkpoint_path)
                                    if not skip:
                                        raise
                                    cursor.jump(i + 1 + int(step.spec["body"]))
                                else:
                                    self._save_journal(journal, checkpoint_path)
                                continue
                            # GUARDA condicional (when): el paso corre SOLO si es verdadera; si no, SKIP (no es fallo).
                            if step.when and not self._eval_guard(pg, step.when, vals):
                                journal.record(i, step.action, SKIPPED, url=pg.url, error="when=false")
                                self._save_journal(journal, checkpoint_path)
                                continue
                            # PASO SUBMIT (irreversible): protocolo dedicado — skip_when ESTRICTO (fail-closed), dry-run
                            # que NO envenena el resume, gate, LEDGER at-most-once, UN solo intento, confirmación →
                            # committed | AMBIGUO. Todo lo registra _do_submit; devuelve un RunResult terminal o None.
                            if step.submit:
                                term = self._do_submit(pg, recipe, i, step, vals, allow_mutation, meta,
                                                       journal, checkpoint_path, ledger, dry_run, query, accum, t)
                                if term is not None:
                                    result = term
                                    return result
                                continue
                            # IDEMPOTENCIA (skip_when) para pasos NO-submit: ya hecho → no re-ejecutar.
                            if step.skip_when and self._eval_guard_ex(pg, step.skip_when, vals) is True:
                                journal.record(i, step.action, SKIPPED, url=pg.url, error="skip_when (ya hecho)")
                                self._save_journal(journal, checkpoint_path)
                                continue
                            # Reconciliar el write-set de la página ANTES de NAVEGAR (GOTO, o un click marcado
                            # nav=True) — ataja el cascade-reset de un wizard multipágina (un campo de la página previa
                            # que un cambio posterior blanqueó y que solo se releería al submit, ya en otra página).
                            if (write_recipe and (step.action == GOTO or step.nav)
                                    and (recipe.submit_gate or {}).get("page_reconcile", True)):
                                mism = self._reconcile_writeset(pg, meta, vals)
                                if mism:
                                    names = ", ".join(str(m["target"] or m["sel"]) for m in mism)
                                    ev = (capture(pg, t.config.evidence_dir, f"{recipe.name}_pagegate")
                                          if t.capture_evidence else None)
                                    journal.record(i, step.action, QUARANTINED, url=pg.url,
                                                   error=("page-reconcile: " + names)[:190])
                                    self._save_journal(journal, checkpoint_path)
                                    meta["page_reconcile_mismatch"] = mism
                                    log.warning("CUARENTENA (page-reconcile) '%s' q=%r: %s", recipe.name, query, names)
                                    result = RunResult(recipe.name, query, ok=False, quarantined=True,
                                                       error="cuarentena (write-set cambió antes de navegar): " + names,
                                                       evidence=ev, journal=journal, data=accum or None,
                                                       updated_recipe=recipe, meta=meta)
                                    return result
                            try:
                                if step.action == CLOSE_POPUP:
                                    used = self._close_popup(flow, i)
                                else:
                                    # dentro de un foreach, EXTRACT acumula en los datos de la VUELTA (no se pisan)
                                    used = self._exec_with_policy(pg, recipe, i, step, vals, allow_mutation,
                                                                  flow.acc if flow.loop is not None else accum, meta)
                                    if step.action == POPUP:
                                        flow.stack.append(meta.pop("_popup_new"))
                                if redirect_pending and step.action == GOTO:
                                    redirect_pending = False
                                    if self._relogin_if_redirected(pg, recipe, vals):    # un solo reintento
                                        used = self._exec_with_policy(pg, recipe, i, step, vals, allow_mutation,
                                                                      accum, meta)
                                        if self._on_login_page(pg, recipe):
                                            log.warning("sesión '%s': sigue en el inicio de sesión tras reintentar",
                                                        _ident(recipe.identity))
                                journal.record(i, step.action, DONE, url=pg.url,
                                               selector_used=(used.selector if used else None))
                            except Exception as exc:     # C3: incluye TimeoutError crudos de Playwright
                                skip = step.optional or (step.on_fail or "").strip().lower() == "skip"
                                journal.record(i, step.action, SKIPPED if skip else FAILED,
                                               url=pg.url, error=str(exc)[:200])
                                if not skip:
                                    self._save_journal(journal, checkpoint_path)
                                    if flow.loop is not None:
                                        why = f"paso {i} ({step.action}): {str(exc)[:160]}"
                                        if flow.loop["skip_iter"]:
                                            # foreach con on_fail='skip': la vuelta se descarta y sigue la siguiente
                                            self._foreach_advance(flow, vals, accum, meta, error=why, mid_body=True)
                                            continue
                                        self._foreach_abort(flow, vals, accum, meta, why)   # no perder lo acumulado
                                    raise
                            self._save_journal(journal, checkpoint_path)
                            if step.action == CAPTCHA and self._captcha_failed(meta.get("captcha")):
                                # RN-02: un captcha no resuelto nunca termina en éxito, y no se pulsa NADA más (en una
                                # receta de escritura, ni el submit: no se despacha un envío condenado al rechazo).
                                result = self._captcha_fail_result(pg, recipe, query, journal, meta, accum, t,
                                                                   write_recipe, vals)
                                return result
                            if step.action in (CLICK, PRESS):
                                self._settle_captcha(pg, meta)     # ¿este paso envió el captcha pendiente?
                        self._close_popups_to(flow, 0)           # un popup sin cerrar no sobrevive al bloque

                        # Captcha llenado que ningún paso envió (o cuyo envío no se pudo verificar): se decide aquí,
                        # antes de extraer/paginar (que cambian la página). Pendiente sin envío = NO resuelto.
                        self._settle_captcha(page, meta, final=True)

                        # Extracción FINAL por la escalera (merge sobre lo acumulado por acciones EXTRACT).
                        fps: dict = {}
                        frs: dict = {}
                        evs: list = []
                        values, sels, prov = extract_fields(page, recipe.fields, t.extract_model,
                                                            learn_structural=self._learn_structural(),
                                                            ground_llm=self._ground_llm(), **self._evidence_kw(),
                                                            **self._field_fp_kw(fps, evs), **self._field_frame_kw(frs))
                        for name, sel in sels.items():
                            recipe.cache_field_selector(name, sel)
                        for name, fp in fps.items():
                            recipe.cache_field_fingerprint(name, fp)
                        self._cache_field_frames(recipe, frs, meta)
                        if evs:
                            meta.setdefault("healings", []).extend(evs)
                        for name, p in prov.items():
                            meta["field_rungs"].setdefault(name, p)
                        for name, v in values.items():
                            if v is not None or accum.get(name) is None:
                                accum[name] = v

                        # Peldaño OCR/PDF: si el dato llega en un PDF (no en el DOM) y hay OCR inyectado, baja el
                        # PDF con las cookies del navegador (page.context.request) y extrae del texto OCR.
                        if recipe.result_is_pdf and getattr(t, "ocr", None) is not None:
                            self._extract_pdf(page, recipe, accum, meta)

                        if recipe.pagination:                 # crawl frontier: seguir 'siguiente' y acumular listas
                            self._crawl_pages(page, recipe, accum, meta, allow_mutation)

                        # Carril en SOMBRA (muestreado): re-extrae independiente y compara → detecta drift
                        # ('selector vivo, dato equivocado'). Antes de los contratos, para comparar valores crudos.
                        if shadow_rate > 0 and t.model is not None and random.random() < shadow_rate:
                            self._shadow_check(page, recipe, accum, meta)

                        # Contratos de salida: patrón por campo (nulifica el valor que viola su contrato) + BLOQUEO
                        # (un throttle/error del portal NO se lee como "vacío") + confirmación por eco del query.
                        contract = self._check_contracts(page, recipe, accum, query, meta)

                        evidence = capture(page, t.config.evidence_dir, recipe.name) if t.capture_evidence else None
                        cap = meta.get("captcha")
                        # cuenta TODO captcha que la corrida intentó, no solo el de requires_captcha (un paso
                        # captcha explícito fallido daba ok True). Uno llenado y no usado (submit ya hecho) no bloquea.
                        cap_solved = (not cap) or bool(cap.get("solved", True)) or bool(cap.get("unused"))
                        obligatorios = [f for f in recipe.fields if not f.optional]
                        fields_ok = all(accum.get(f.name) is not None for f in obligatorios) if obligatorios else True
                        # (opt-in) require_data exige al menos UN campo hallado (sin él, todo-opcional y
                        # nada hallado seguía siendo ok True; la señal RunResult.found/empty está siempre).
                        data_ok = (not getattr(recipe, "require_data", False)
                                   or _count_found(accum, recipe.fields) > 0)
                        blocked, unconfirmed = contract["blocked"], contract["unconfirmed"]
                        ok = bool(cap_solved and fields_ok and data_ok and not blocked and blocked is not None
                                  and not unconfirmed)
                        http_mal = None
                        if ok and meta.get("http_status") is not None:
                            # Un goto recibió una página de error y la receta siguió (Config.fail_on_http_error con
                            # login/freno/captcha declarados): solo es éxito si el documento final ya no es de error.
                            fin = _estado_documento(page)
                            if fin is None or _es_estado_de_error(fin):
                                ok, http_mal = False, fin or meta["http_status"]
                            else:
                                meta.pop("http_status", None)
                        if xhr_tap is not None and ok and not write_recipe:   # aprender el transporte directo (best-effort)
                            self._maybe_learn_transport(recipe, xhr_tap, accum, params, query)   # nunca en ESCRITURA
                        if ok and not write_recipe and not resume:             # opt-in Config.embedded_json
                            self._maybe_learn_embedded(recipe, page, accum)
                        _cap = meta.get("captcha") or {}     # L2: realimentar el throttle adaptativo con el riesgo visto
                        self._throttle_signal(self._entry_url(recipe, vals), ok=ok, blocked=blocked,
                                              captcha_hit=bool(_cap) and _cap.get("reason") != "sin_captcha")
                        if evidence is not None:             # provenance: sellar la evidencia en la cadena (si configurado)
                            self._seal_evidence(recipe, query, evidence, ok)
                        err = (None if ok else
                               f"el sitio respondió HTTP {http_mal}; la página de error no se lee como dato" if http_mal else
                               "bloqueado/throttled por el portal (no leer como vacío)" if blocked else
                               "blocked_when no se pudo evaluar: no se sabe si el portal bloqueó" if blocked is None else
                               "resultado sin confirmar: no ecoa el query" if unconfirmed else
                               "captcha no resuelto" if not cap_solved else
                               "campos obligatorios sin resolver" if not fields_ok else
                               "sin datos: ningún campo hallado (require_data)")
                        result = RunResult(recipe.name, query, ok=ok, data=accum, evidence=evidence, journal=journal,
                                           captcha_attempts=int((cap or {}).get("attempts", 0)),
                                           updated_recipe=recipe, meta=meta, error=err)
                        # CERTIFICACIÓN: no se envió (staged). Si el gate pasó, persistir certified_hash en la receta
                        # (viaja en updated_recipe → el caller la guarda) y RE-ENCOLAR. ok=False SIEMPRE: una receta con
                        # submit que solo hizo staging JAMÁS se confunde con éxito (si el caller ignora esto, no envía).
                        if meta.get("certifying"):
                            if meta.get("cert_ok"):
                                recipe.meta["certified_hash"] = rhash
                                result.error = ("receta CERTIFICADA (dry-run + gate OK): re-encolar para ENVIAR de verdad")
                            result.ok = False
                            result.meta["submit_outcome"] = "staged"
                    except Exception as exc:  # noqa: BLE001 — devolver un RunResult, no propagar
                        if watchdog is not None and watchdog.fired:
                            meta["watchdog_kill"] = True
                            emsg = f"watchdog: presupuesto {item_budget_s}s excedido → Chromium terminado"
                        else:
                            emsg = str(exc)[:300]
                        try:
                            evidence = (capture(page, t.config.evidence_dir, f"{recipe.name}_error")
                                        if t.capture_evidence else None)
                        except Exception:  # noqa: BLE001 — page muerta (watchdog) → sin evidencia
                            evidence = None
                        result = RunResult(recipe.name, query, ok=False, error=emsg, evidence=evidence,
                                           journal=journal, data=accum or None, updated_recipe=recipe, meta=meta)
                    finally:
                        _hand.restaurar(_hand_prev)
                        if watchdog is not None:
                            watchdog.cancel()
                        if tracing:
                            try:
                                tdir = Path(t.config.evidence_dir)
                                tdir.mkdir(parents=True, exist_ok=True)
                                # recipe.name es DATO no confiable (recetas compartidas / autoradas por un LLM): sanear
                                # igual que capture()/dlq._slug antes de usarlo como nombre de archivo, o un name con
                                # '..'/separadores escaparía evidence_dir (sobrescritura arbitraria). Las demás rutas con
                                # recipe.name ya van por capture(); esta era la única cruda.
                                safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in recipe.name)[:40]
                                tzip = resolver(tdir / f"{safe_name}_trace.zip")
                                if resolver(tdir) not in tzip.parents:     # defensa en profundidad: nunca fuera de tdir
                                    raise ValueError("trace path fuera de evidence_dir")
                                parar = getattr(browser, "stop_trace", None)   # con seal_profile: sellada (.sealed)
                                if callable(parar):
                                    tzip = parar(ctx, tzip)
                                else:
                                    ctx.tracing.stop(path=str(tzip))
                                if result is not None:
                                    result.meta["trace"] = str(tzip)
                            except Exception:  # noqa: BLE001
                                pass
                        if result is not None:               # telemetría de la corrida (costo + tiempo)
                            result.meta.setdefault("healings", [])    # reporte de curaciones: SIEMPRE presente
                            result.meta.pop("_page_var", None)        # estado interno del foreach, no del resultado
                            if not result.downloads:
                                result.downloads = list(result.meta.get("downloads") or [])
                            result.meta["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
                            if _blk is not None:             # block_resources no es silencioso: qué se abortó
                                result.meta["blocked_resources"] = _blk.snapshot()
                            models = self._instrumented_models()
                            if models:
                                result.meta["llm"] = self._merge_usage(models)
                    return result
        finally:
            if watchdog is not None:
                watchdog.cancel()   # idempotente: garantiza cancelar el timer aunque el LAUNCH del navegador o
                # la apertura del contexto revienten ANTES del try interno (si no, el timer quedaba armado y al
                # vencer mataba el Chromium SANO del ítem siguiente de la misma identidad → TargetClosed espurio).

    # ---- telemetría de costo (agregando los modelos enrutados por tarea) --------------------------
    def _instrumented_models(self) -> list:
        """Modelos DISTINTOS con contabilidad de tokens (compartido con la ruta Source vía talos._usage)."""
        from ._usage import distinct_usage_models
        t = self.talos
        return distinct_usage_models(getattr(t, "model", None), getattr(t, "extract_model", None),
                                     getattr(t, "captcha_model", None))

    @staticmethod
    def _merge_usage(models: list) -> dict:
        """Suma el usage de varios modelos (enrutamiento por tarea) en un solo resumen por corrida."""
        from ._usage import merge_usage
        return merge_usage(models)

    # ---- inyección de captcha y reanudación -------------------------------------------------------
    @staticmethod
    def _inject_captcha(recipe: Recipe) -> None:
        """``requires_captcha`` sin acción CAPTCHA explícita → insertar una ANTES del paso que envía: llenar →
        resolver captcha → enviar → extraer. Ese paso es el último ``submit=True`` si lo hay (receta de escritura), o
        el último mutante si es un click/press. Si no hay paso que envíe (el último mutante es un fill/select…), va
        DESPUÉS de todo lo mutante: antes se insertaba delante de ese fill y el motor enviaba la consulta sin él."""
        if not recipe.requires_captcha or any(s.action == CAPTCHA for s in recipe.steps):
            return
        last_mut = last_submit = None
        for idx, s in enumerate(recipe.steps):
            if s.action in MUTATING_ACTIONS:
                last_mut = idx
            if s.submit:
                last_submit = idx
        cap = Step(action=CAPTCHA, note="auto (requires_captcha)")
        if last_submit is not None:
            recipe.steps.insert(last_submit, cap)
        elif last_mut is not None and recipe.steps[last_mut].action in (CLICK, PRESS):
            recipe.steps.insert(last_mut, cap)
        elif last_mut is not None:
            recipe.steps.insert(last_mut + 1, cap)
        else:
            recipe.steps.append(cap)

    @staticmethod
    def _resume_start(recipe: Recipe, journal: Journal) -> int:
        """Punto de reanudación = el ÚLTIMO GOTO en/antes del primer paso no hecho (frontera de página): se
        re-navega y se re-llenan los pasos de esa página (el estado de un form no sobrevive un proceso nuevo)."""
        r = journal.resume_from()
        if r <= 0:
            return 0
        start = 0
        for j in range(min(r, len(recipe.steps))):
            if recipe.steps[j].action == GOTO:
                start = j
        for j, st in enumerate(recipe.steps):        # dentro del cuerpo de un foreach no hay estado de vuelta: reinicia el bucle
            if st.action == FOREACH and j < start <= j + int((st.spec or {}).get("body", 0)):
                start = j
        return start

    # ---- transversales: robots.txt + fast-path HTTP -----------------------------------------------
    @staticmethod
    def _entry_url(recipe: Recipe, vals: dict) -> str:
        """URL de entrada = el PRIMER GOTO con url (renderizado), o el start_url."""
        url = recipe.start_url
        for s in recipe.steps:
            if s.action == GOTO and (s.url or s.value):
                url = cast(str, s.url or s.value)
                break
        # RN-02: mismo codificado posicional del fast-path que la vía navegador (no render_template crudo), para que
        # la URL de entrada que se compara/audita no discrepe ante un {query} con '&'/'#'/';'/espacio/tilde.
        from .fastpath import render_goto_url
        return render_goto_url(url, vals)

    def _robots(self):
        """RobotsChecker cacheado a nivel de runner (la caché por host sirve entre corridas).

        Egreso: la lectura de robots.txt DEBE salir por el MISMO ``config.proxy`` que el resto del tráfico.
        Antes se construía ``RobotsChecker()`` SIN proxy, así que ``GET /robots.txt`` egresaba por la IP CRUDA
        de la máquina justo antes de cada petición proxied → correlación/deanonimización del mismo host
        y violación silenciosa de ``require_proxy`` (fuga de IP reabierta en el runner). RobotsChecker YA soporta
        ``proxy=`` (sitemap lo pasa bien); este era el único punto de egreso que lo omitía.

        La polaridad fail-closed de ``require_proxy`` (no salir NUNCA por la IP directa) ya la garantiza la
        guarda de entrada de ``_run_impl`` (require_proxy sin proxy → aborta antes de tocar robots); aquí se
        refuerza rehaciendo el checker si el ``proxy`` efectivo cambió entre corridas, para no reusar uno que
        egresaría por un proxy viejo o por la IP cruda. Se conserva el UA por defecto y ``strict=False``
        (fail-open, opt-in) para NO cambiar qué reglas de robots aplican (comportamiento existente)."""
        from .robots import RobotsChecker
        cfg = getattr(self.talos, "config", None)
        proxy = getattr(cfg, "proxy", None)
        guarda = _guarda_ssrf(cfg) or None             # SSRF: con la guarda, robots.txt sale revisado (cada salto)
        rc = getattr(self, "_robots_checker", None)
        if rc is not None and (getattr(rc, "proxy", None) != proxy or getattr(rc, "guard", None) != guarda):
            rc = None                                  # el proxy efectivo cambió → invalidar (no reusar egreso viejo)
        if rc is None:
            rc = self._robots_checker = RobotsChecker(proxy=proxy, guard=guarda)
        return rc

    def _robots_gate(self, recipe: Recipe, vals: dict, query: str) -> Optional[RunResult]:
        """Bloquea si robots.txt prohíbe CUALQUIER URL de navegación (entrada Y destino: el fast-path pide el
        ÚLTIMO GOTO, la vía navegador entra por el primero). None si todo permitido."""
        # RN-02: rendir las URLs a chequear con el MISMO codificado posicional del fast-path (no render_template
        # crudo), para que robots evalúe la URL REAL que la vía navegador/fast-path pedirá y no una con el {query}
        # sin codificar (que además partiría la query y cambiaría la ruta evaluada).
        from .fastpath import render_goto_url
        urls = [render_goto_url(recipe.start_url, vals)] if recipe.start_url else []
        urls += [render_goto_url(s.url or s.value, vals) for s in recipe.steps
                 if s.action == GOTO and (s.url or s.value)]
        rc = self._robots()
        for url in urls:
            if url and not rc.can_fetch(url):
                return RunResult(recipe.name, query, ok=False, error=f"robots.txt prohíbe {url}",
                                 updated_recipe=recipe, meta={"robots": "disallow", "url": url})
        return None

    def _maybe_learn_transport(self, recipe: Recipe, tap, accum: dict, params, query: str) -> None:
        """Tras un run de navegador OK, aprende el TRANSPORTE DIRECTO desde los XHR observados (si aún no hay).

        Best-effort y guardado: cualquier fallo NO afecta el resultado ya calculado ni la corrida. La receta
        aprendida viaja en ``updated_recipe`` → el caller la guarda, igual que los selectores cacheados. En la
        próxima corrida ``_try_transport`` la reejecuta sin navegador (y valida/degrada si el sitio cambió)."""
        try:
            from .transport import learn_transport
            learned = learn_transport(tap.harvest(), accum, params or {}, query)
            if learned is not None:
                recipe.transport = learned
                log.info("transporte directo APRENDIDO para '%s' (%s)", recipe.name, learned.url)
        except Exception as _exc:  # noqa: BLE001 — aprender es opcional; nunca romper el run
            log.debug("no se pudo aprender el transporte directo (%s)", type(_exc).__name__)
            pass

    def _embedded_on(self) -> bool:
        """``Config.embedded_json`` (opt-in, por defecto False): aprender/leer el JSON embebido en el HTML."""
        return bool(getattr(getattr(self.talos, "config", None), "embedded_json", False))

    def _maybe_learn_embedded(self, recipe: Recipe, page, accum: dict) -> None:
        """Tras un run de navegador OK (y con ``Config.embedded_json``), aprende dónde está el dato dentro de los JSON
        embebidos de la página (``talos.embedded``) y lo guarda en ``recipe.embedded``. Best-effort y guardado: nunca
        rompe la corrida. No aprende si ya hay uno, ni en recetas que un GET no alcanza."""
        if not self._embedded_on() or recipe.embedded is not None:
            return
        try:
            from .embedded import embedded_eligible, learn_embedded
            if not embedded_eligible(recipe):
                return
            html = page.content()
            if not isinstance(html, str):
                return
            learned = learn_embedded(html, accum, recipe)
            if learned is not None:
                recipe.embedded = learned
                log.info("JSON embebido APRENDIDO para '%s' (%s campos)", recipe.name, len(learned["map"]))
        except Exception as _exc:  # noqa: BLE001 — aprender es opcional; nunca romper el run
            log.debug("no se pudo aprender el JSON embebido (%s)", type(_exc).__name__)

    def _try_embedded(self, recipe: Recipe, query: str, params: dict) -> Optional[RunResult]:
        """Lee el dato del JSON embebido con UN GET (sin navegador). None si está apagado / no hay ruta aprendida /
        no valida → el caller sigue al fast-path o al navegador. Un fallo PERMANENTE (la página cambió de forma, el
        pattern/obligatorios/``confirm_field`` no casan) descarta la ruta para que el navegador la re-aprenda; uno
        TRANSITORIO (red, freno) la conserva."""
        if not self._embedded_on() or recipe.embedded is None:
            return None
        from .embedded import embedded_extract
        cfg = getattr(self.talos, "config", None)
        try:
            res = embedded_extract(recipe, query, params, proxy=getattr(cfg, "proxy", None),
                                   require_proxy=getattr(cfg, "require_proxy", False), **_guarda_ssrf(cfg),
                                   **_cookies_sitio(cfg), **_cuerpo_http(cfg))
        except Exception as _exc:  # noqa: BLE001
            log.debug("JSON embebido falló; se degrada (%s)", type(_exc).__name__)
            return None
        if res is None:
            return None
        self._http_feedback(self._http_entry(recipe, query, params, res), res)
        if not res.ok:
            if getattr(res, "transient", False) or getattr(res, "blocked", False):
                return None
            log.info("JSON embebido OBSOLETO para '%s' (%s) → se descarta y se re-aprende en el navegador",
                     recipe.name, res.error)
            recipe.embedded = None
            return None
        log.info("JSON embebido: %s campos sin navegador (%s)", len(res.data), res.url)
        return RunResult(recipe.name, query, ok=True, data=res.data, updated_recipe=recipe,
                         evidence=self._http_evidence(recipe, query, res, "embedded", ".html", params),
                         meta={"embedded_json": True, "url": res.url, "status": res.status})

    def _seal_evidence(self, recipe: Recipe, query: str, evidence, ok: bool, extra: Optional[dict] = None) -> None:
        """Sella la evidencia de esta corrida en el registro ENCADENADO de provenance (si ``config.provenance_ledger``).

        El registro (cacheado en la instancia Talos para que el enlace ``prev`` sea correcto entre corridas) firma
        con la clave privada si ``config.provenance_key`` está. Best-effort: un fallo del sellado se REGISTRA pero
        NUNCA rompe el run (recuperar el dato manda; la falta de sello es visible en el log). Ver :mod:`talos.provenance`."""
        from .provenance import seal_evidence
        seal_evidence(self.talos, evidence,
                      meta={"recipe": recipe.name, "query": query, "ok": bool(ok), **(extra or {})})

    def _learn_structural(self) -> bool:
        """``Config.learn_structural_selectors`` (opt-in): aprender rutas ``nth-of-type`` cuando no hay ancla."""
        return bool(getattr(getattr(self.talos, "config", None), "learn_structural_selectors", False))

    def _evidence_kw(self) -> dict:
        """Opciones del peldaño LLM de ``extract_fields`` que salen de ``Config``: ``ground_llm_evidence`` (opt-in) solo
        se pasa cuando está activo, y ``llm_compact_schema`` (por defecto True) solo cuando se apagó."""
        cfg = getattr(self.talos, "config", None)
        kw: dict = {"ground_llm_evidence": True} if getattr(cfg, "ground_llm_evidence", False) is True else {}
        if getattr(cfg, "llm_compact_schema", True) is False:
            kw["llm_compact_schema"] = False
        if getattr(cfg, "kv_ambiguous_none", True) is False:
            kw["kv_ambiguous_none"] = False
        if getattr(cfg, "kv_short_keys_none", True) is False:
            kw["kv_short_keys_none"] = False
        return kw

    def _field_fp_kw(self, fp_out: dict, events: Optional[list] = None) -> dict:
        """``Config.heal_fingerprint`` para la escalera de campos: vacío (= como antes) si está apagado; si no, activa la
        huella por campo y le da dónde dejar las que aprenda (``fp_out``) y el modo de texto de la etiqueta."""
        if not self._heal_fp():
            return {}
        kw = {"heal_fp": True, "fp_out": fp_out,
              "fp_text": getattr(getattr(self.talos, "config", None), "heal_fingerprint_text", "plain")}
        if getattr(getattr(self.talos, "config", None), "heal_label_strict", True) is False:
            kw["label_strict"] = False
        if getattr(getattr(self.talos, "config", None), "heal_fingerprint_lists", False) is True:
            kw.update(fp_lists=True, fp_events=events)       # huella de listas y grupos (encendida por defecto)
        return kw

    def _heal_frame(self) -> bool:
        return bool(getattr(getattr(self.talos, "config", None), "heal_frame", False))

    def _field_frame_kw(self, frame_out: dict) -> dict:
        """``Config.heal_frame`` para la escalera de campos: vacío (= como antes) si está apagado; si no, los campos con
        ``frame`` curan su iframe y dejan lo aprendido en ``frame_out`` (ver :meth:`_cache_field_frames`)."""
        if not self._heal_frame():
            return {}
        return {"heal_frame": True, "frame_out": frame_out,
                "frame_text": getattr(getattr(self.talos, "config", None), "heal_fingerprint_text", "plain")}

    def _cache_field_frames(self, recipe: Recipe, frame_out: dict, meta: Optional[dict]) -> None:
        """Guarda en la receta (copia del runner) lo que ``extract_fields`` aprendió del iframe de cada campo y anota en
        ``meta['healings']`` cada iframe curado (``source='frame'``)."""
        visto: set = set()
        for name, info in frame_out.items():
            recipe.cache_field_frame_state(name, info["healed"], info["fps"])
            if id(info) in visto or meta is None:
                continue
            visto.add(id(info))
            for ev in info["events"]:
                meta.setdefault("healings", []).append(
                    {"field": name, "fields": list(info.get("names") or [name]), "source": "frame", **ev})

    def _ground_llm(self) -> bool:
        """``Config.ground_llm`` (por defecto True): el LLM solo aporta valores anclados en el texto visible (RN-02)."""
        return bool(getattr(getattr(self.talos, "config", None), "ground_llm", True))

    def _http_entry(self, recipe: Recipe, query: str, params: dict, res: Any) -> str:
        """URL de entrada (el dominio que gobierna el ritmo) de una corrida HTTP; si no se puede, la de la respuesta."""
        try:
            return self._entry_url(recipe, {"query": query, "start_url": recipe.start_url, **params}) or res.url
        except Exception:  # noqa: BLE001
            return getattr(res, "url", "") or ""

    def _http_feedback(self, url: str, res: Any) -> None:
        """Realimenta el throttle adaptativo con el resultado de la vía HTTP: una corrida limpia recompensa
        igual que por navegador; un freno del sitio (403/429/503 o ``Retry-After``) castiga."""
        if res is None:
            return
        blocked = bool(getattr(res, "blocked", False))
        self._throttle_signal(url, ok=bool(getattr(res, "ok", False)), blocked=blocked, captcha_hit=False)

    def _http_evidence(self, recipe: Recipe, query: str, res: Any, label: str, suffix: str,
                       params: Optional[dict] = None) -> Optional[Evidence]:
        """Evidencia de la vía HTTP: el CUERPO exacto de la respuesta (sha256 + volcado a disco, sin screenshot) y,
        si hay ``provenance_ledger``, su sello encadenado. None si la evidencia está apagada o no hay cuerpo.
        Best-effort: nunca rompe el run."""
        t = self.talos
        body = getattr(res, "body", None)
        if not body or not getattr(t, "capture_evidence", False):
            return None
        cfg = getattr(t, "config", None)
        if cfg is None:
            return None
        try:
            from .http import http_capture
            ev = http_capture(body, cfg.evidence_dir, f"{recipe.name}_{label}", url=res.url or "", suffix=suffix)
        except Exception as exc:  # noqa: BLE001
            log.warning("no se pudo guardar la evidencia HTTP: %s", exc)
            return None
        exchange = getattr(res, "exchange", None)
        if exchange is not None and getattr(cfg, "evidence_warc", False):     # opt-in: WARC del intercambio
            try:
                from .http import attach_warc
                attach_warc(ev, exchange, body, include_secrets=bool(getattr(cfg, "evidence_warc_secrets", False)),
                            secrets=_secretos.de_config(cfg, params))      # Config.secret_params (opt-in)
            except Exception as exc:  # noqa: BLE001 — sin WARC queda la evidencia del cuerpo (y se dice)
                log.warning("no se pudo escribir el WARC de la evidencia HTTP: %s", exc)
        reval = ({"revalidated": True, "body_sha256": getattr(res, "body_sha256", None)}   # Config.http_cache: un 304
                 if getattr(res, "revalidated", False) else None)                         # no es una captura fresca
        self._seal_evidence(recipe, query, ev, True, reval)
        return ev

    def _throttle_signal(self, url: str, *, ok: bool, blocked: bool, captcha_hit: bool) -> None:
        """Realimenta el throttle ADAPTATIVO (L2): un bloqueo/captcha sube el riesgo del dominio; una petición
        limpia lo baja. No-op si el limitador no es adaptativo (el ``RateLimiter`` clásico no tiene ``penalize``).
        Guardado: nunca afecta el resultado del run."""
        lim = getattr(self.talos, "_rate_limiter", None)
        if lim is None or not hasattr(lim, "penalize"):
            return
        try:
            if blocked or captcha_hit:
                lim.penalize(url)
            elif ok:
                lim.reward(url)
        except Exception:  # noqa: BLE001 — la realimentación es opcional
            pass

    def _try_transport(self, recipe: Recipe, query: str, params: dict) -> Optional[RunResult]:
        """Reejecuta el TRANSPORTE DIRECTO aprendido (si la receta lo tiene) SIN navegador. None si no hay
        transporte / no valida / falló → el caller sigue al fast-path o al navegador.

        Maneja lo que el fast-path NO: portales cuyo dato llega por un XHR tras un form-search. El egreso pasa por
        el seam ``talos.http`` (proxy/require_proxy de la config). ``replay_transport`` ya valida obligatorios +
        ``confirm_field`` (correcto-o-se-abstiene). Como el fast-path, NO produce evidencia → vive bajo el mismo
        opt-in ``prefer_http``."""
        if recipe.transport is None:
            return None
        from .transport import replay_transport
        cfg = getattr(self.talos, "config", None)
        try:
            guarda = _guarda_ssrf(cfg)
            res = replay_transport(recipe, query, params, proxy=getattr(cfg, "proxy", None),
                                   require_proxy=getattr(cfg, "require_proxy", False), **guarda,
                                   **_cookies_sitio(cfg), **_cuerpo_http(cfg))
        except Exception as _exc:  # noqa: BLE001 — cualquier problema del transporte cae al fast-path/navegador
            log.debug("transporte directo falló; se degrada (%s)", type(_exc).__name__)
            return None
        if res is None:
            return None
        self._http_feedback(self._http_entry(recipe, query, params, res), res)
        if not res.ok:
            if getattr(res, "transient", False):
                # Fallo TRANSITORIO (timeout de red, 429/502/503/504, egreso bloqueado): NO es que la API cambiara de
                # forma. Descartar el atajo aquí lo perdería para siempre (si la causa también tumba al navegador, el
                # XhrTap no re-observa y updated_recipe persistiría la receta sin transporte). Se CONSERVA intacto para
                # reintentar en la próxima corrida; esta cae al fast-path/navegador solo por hoy.
                log.info("transporte directo TRANSITORIO para '%s' (%s) → se conserva y se reintenta luego",
                         recipe.name, res.error)
                return None
            # SELF-HEAL del transporte: si el atajo aprendido ya NO valida por un fallo PERMANENTE (la API del sitio
            # cambió de forma/URL, o el confirm_field/obligatorios dejaron de validar), se DESCARTA para que la vía
            # navegador lo RE-APRENDA en esta misma corrida (el tap se instala cuando recipe.transport is None). Sin
            # esto un transporte obsoleto se quedaba pegado, fallando y cayendo al navegador en CADA corrida sin
            # refrescarse. Viaja en updated_recipe → el caller persiste la receta ya sin el transporte roto.
            log.info("transporte directo OBSOLETO para '%s' (%s) → se descarta y se re-aprende en el navegador",
                     recipe.name, res.error)
            recipe.transport = None
            return None
        log.info("transporte directo: %s campos sin navegador (%s)", len(res.data), res.url)
        return RunResult(recipe.name, query, ok=True, data=res.data, updated_recipe=recipe,
                         evidence=self._http_evidence(recipe, query, res, "transport", ".json", params),
                         meta={"transport": True, "url": res.url, "status": res.status})

    def _try_fast_path(self, recipe: Recipe, query: str, params: dict) -> Optional[RunResult]:
        """Intenta extraer sin navegador. None si no aplica/deps faltan/HTTP falló → el caller sigue al browser.

        El egreso pasa por el seam ``talos.http`` con el ``proxy``/``require_proxy`` de la config (fix de la fuga
        el fast-path ya NO sale por la IP cruda). El gobernador de ritmo lo aplica el caller ANTES."""
        from .fastpath import http_extract
        cfg = getattr(self.talos, "config", None)
        from .renderpredict import HTTP, SKIP, para_config
        pred, dec, pkey = para_config(cfg), HTTP, ""      # opt-in: ruta que siempre pide navegador → sin intento HTTP
        if pred is not None:
            try:
                pkey = self._entry_url(recipe, {"query": query, "start_url": recipe.start_url, **params})
            except Exception:  # noqa: BLE001 — sin URL de entrada no hay clave: se actúa como si estuviera apagado
                pred = None
        if pred is not None:
            dec = pred.decide(pkey)
            if dec == SKIP:
                return None
        try:
            guarda = _guarda_ssrf(cfg)
            res = http_extract(recipe, query, params, proxy=getattr(cfg, "proxy", None),
                               require_proxy=getattr(cfg, "require_proxy", False), **guarda,
                               **_cookies_sitio(cfg), **_cuerpo_http(cfg), http_cache=self._http_cache_dir(cfg),
                               capture_exchange=bool(getattr(cfg, "evidence_warc", False)
                                                     and getattr(self.talos, "capture_evidence", False)))
        except Exception as _exc:  # noqa: BLE001 — cualquier problema del fast-path cae al navegador
            log.debug("fast-path falló; se degrada al navegador (%s)", type(_exc).__name__)
            return None
        if res is None:
            return None
        self._http_feedback(self._http_entry(recipe, query, params, res), res)
        if pred is not None and not getattr(res, "blocked", False):   # un freno (403/429) no dice nada del render
            # tampoco un fallo de red (timeout, conexión, 5xx): no es evidencia de que la ruta pida navegador
            pred.record(pkey, bool(res.ok), dec,
                        transient=bool(getattr(res, "transient", False) or (getattr(res, "status", None) or 0) >= 500))
        if not res.ok:
            return None
        log.info("fast-path HTTP: %s campos sin navegador (%s)", len(res.data), res.url)
        return RunResult(recipe.name, query, ok=True, data=res.data, updated_recipe=recipe,
                         evidence=self._http_evidence(recipe, query, res, "fastpath", ".html", params),
                         meta={"fast_path": True, "url": res.url, "status": res.status,
                               **({"revalidated": True, "body_sha256": res.body_sha256}
                                  if getattr(res, "revalidated", False) else {})})

    @staticmethod
    def _http_cache_dir(cfg: Any):
        """Carpeta de ``Config.http_cache`` (``True`` = ``<storage_dir>/http_cache``) o ``None`` (apagada)."""
        from .httpcache import con_clave, resolver_carpeta
        return con_clave(resolver_carpeta(getattr(cfg, "http_cache", None), getattr(cfg, "storage_dir", None)), cfg)

    # ---- gobernador de ritmo (cortesía + anti-bloqueo de cuenta) ----------------------------------
    def _govern_rate(self, entry_url: str, respect_robots: bool) -> None:
        """Espacia las peticiones al portal ANTES de golpearlo: intervalo por dominio (con jitter, del
        RateLimiter) + el ``crawl-delay`` de robots.txt si aplica. El RateLimiter vive en la instancia Talos
        (compartida entre corridas) para que consultas consecutivas al mismo portal NO se disparen en ráfaga —
        justo el bucle que un scraper desde IP datacenter usa para quemarse la cuenta en un portal."""
        t = self.talos
        cfg = t.config
        md = int(getattr(cfg, "min_delay_ms", 0) or 0)
        lim = getattr(t, "_rate_limiter", None)
        if lim is None:
            mx = int(getattr(cfg, "max_delay_ms", md) or md)
            if getattr(cfg, "adaptive_throttle", False):     # L2: el retardo se paga según el riesgo por dominio
                from .throttle import AdaptiveRateLimiter
                lim = t._rate_limiter = AdaptiveRateLimiter(
                    md, mx, floor_ms=int(getattr(cfg, "throttle_floor_ms", 0) or 0),
                    initial_risk=float(getattr(cfg, "throttle_initial_risk", 1.0)))
            else:
                from .throttle import RateLimiter
                lim = t._rate_limiter = RateLimiter(md, mx)
        slept = lim.wait(entry_url)                      # anti-burst por dominio
        if respect_robots and entry_url:                # honrar crawl-delay declarado en robots.txt
            try:
                cd = self._robots().crawl_delay(entry_url)
            except Exception as _exc:  # noqa: BLE001
                log.debug("crawl-delay de robots no legible (%s)", type(_exc).__name__)
                cd = None
            if cd and cd > slept:
                time.sleep(cd - slept)

    # ---- peldaño OCR/PDF (el dato llega en un PDF, no en el DOM) -----------------------------------
    def _extract_pdf(self, page, recipe: Recipe, accum: dict, meta: dict) -> None:
        """Baja el PDF (con las cookies del navegador vía ``page.context.request``) y extrae por OCR→schema-LLM
        los campos escalares que aún faltan. Nunca tumba la corrida (best-effort).

        REQUISITO (M5): descarga ``page.url`` — por tanto la receta debe DEJAR el navegador EN la URL del PDF
        (un ``goto`` a la URL del certificado, o que el submit redirija a él). Si ``page.url`` es la página HTML
        de resultados con un enlace 'Descargar', OCR-ea el HTML y degrada a ``{}`` (no rompe, pero no extrae):
        en ese caso la receta debe resolver el href del PDF y navegar a él antes de la extracción."""
        pend = [f for f in recipe.fields if not f.is_group and accum.get(f.name) is None]
        if not pend:
            return
        from .ladder import ocr_extract
        try:
            resp = page.context.request.get(page.url)
            data = resp.body()
        except Exception as exc:  # noqa: BLE001
            log.debug("no se pudo bajar el PDF (%s)", str(exc)[:100])
            return
        off = {"llm_compact_schema": False} if getattr(getattr(self.talos, "config", None), "llm_compact_schema", True) is False else {}
        got = ocr_extract(data, pend, self.talos.extract_model, self.talos.ocr, **off)
        for name, v in got.items():
            if v not in (None, "", []) and accum.get(name) is None:
                accum[name] = v
                meta["field_rungs"].setdefault(name, "ocr")

    # ---- detección de DRIFT (carril en sombra) ----------------------------------------------------
    def _shadow_check(self, page, recipe: Recipe, accum: dict, meta: dict) -> list:
        """Re-extrae los campos IGNORANDO el selector cacheado (fuerza tabla/LLM, extractor INDEPENDIENTE) y
        compara con lo primario → detecta drift ('el selector sigue vivo pero trae otra cosa'). Nunca tumba la
        corrida. Registra las discrepancias en ``meta['drift']``. Ignora ``recipe.meta['drift_ignore']``."""
        stripped = [dc_replace(f, selector=None) for f in recipe.fields if not f.is_group]
        if not stripped:
            return []
        try:
            shadow_vals, _s, _p = extract_fields(page, stripped, self.talos.extract_model,
                                                    ground_llm=self._ground_llm(), **self._evidence_kw(),
                                                    **self._field_frame_kw({}))
        except Exception as exc:  # noqa: BLE001 — la sombra jamás debe tumbar la corrida real
            log.debug("shadow_check falló: %s", exc)
            return []
        from .drift import compare
        ignore = tuple(recipe.meta.get("drift_ignore", []))
        drifts = compare(accum, shadow_vals, fields=[f.name for f in stripped], ignore=ignore)
        if drifts:
            meta["drift"] = drifts
            log.warning("DRIFT en '%s': %s (selector vivo, dato distinto al extractor independiente)",
                        recipe.name, [d["field"] for d in drifts])
        return drifts

    # ---- contratos de salida (mentira del sitio → fallo ruidoso) ----------------------------------
    @staticmethod
    def _echo_confirms(echo: Any, query: str) -> bool:
        """El eco CONFIRMA el query solo si este aparece como TOKEN COMPLETO (no embebido en un número más
        largo: '1234567' NO confirma '111234567', que es OTRA persona). Fuente única compartida con el fast-path
        y el transporte (``talos.fastpath.confirm_echo``) para que las tres puntas de egreso confirmen IGUAL."""
        from .fastpath import confirm_echo
        return confirm_echo(echo, query)

    def _check_contracts(self, page, recipe: Recipe, accum: dict, query: str, meta: dict) -> dict:
        """Aplica los contratos de salida y devuelve ``{pattern_violations, blocked, unconfirmed}`` (también
        en ``meta['contract']``; ``blocked=None``: el ``blocked_when`` no se pudo evaluar y la corrida no es ``ok``).
        Efecto lateral: un valor que viola su ``pattern`` se NULIFICA en ``accum`` (mejor sin dato que con el dato
        equivocado)."""
        violations: list[str] = []
        for f in recipe.fields:
            if not f.pattern:
                continue
            val = accum.get(f.name)
            if val is None:
                continue
            try:
                if isinstance(val, str):
                    if not _regex.matches(f.pattern, val):
                        accum[f.name] = None
                        violations.append(f.name)
                elif isinstance(val, list):
                    kept = [x for x in val if not isinstance(x, str) or _regex.matches(f.pattern, x)]
                    if len(kept) != len(val):
                        accum[f.name] = kept or None
                        violations.append(f.name)
            except re.error as _e:                  # no compila o no se pudo aplicar a tiempo: sin verificar (RN-02)
                log.warning("pattern del campo %r no %s: el valor no se da por bueno", f.name,
                            "se pudo aplicar a tiempo" if isinstance(_e, _regex.UnverifiableMatch) else "compila")
                accum[f.name] = None
                violations.append(f.name)
        blocked: Optional[bool] = False
        if recipe.blocked_when:
            try:
                loc = page.locator(recipe.blocked_when)
                blocked = loc.count() > 0 and loc.first.is_visible()
            except Exception as _exc:  # noqa: BLE001 — RN-02: «no pude leer» no es «no hay bloqueo» (como en el gate)
                log.warning("blocked_when no se pudo evaluar: el resultado no se da por bueno (%s)", type(_exc).__name__)
                blocked = None
            if blocked and self._relevo_bloqueo(page, recipe, meta):
                blocked = False
        unconfirmed = False
        if recipe.confirm_field and query:
            echo = accum.get(recipe.confirm_field)
            unconfirmed = not (echo is not None and self._echo_confirms(echo, query))
        meta["contract"] = {"pattern_violations": violations, "blocked": blocked, "unconfirmed": unconfirmed}
        return meta["contract"]

    # ---- gate pre-submit (autónomo, determinista, sin LLM) ----------------------------------------
    def _submit_gate(self, page, recipe: Recipe, vals: dict, meta: dict) -> dict:
        """Valida, SIN LLM y sin efectos, que el formulario está COHERENTE y ACEPTADO antes del submit
        irreversible. Devuelve ``{passed, reasons, checks}``. Cualquier razón → el caller CUARENTENA (no envía,
        no espera, no lanza). "El silencio nunca aprueba": si algo no se puede afirmar, se es conservador."""
        cfg = recipe.submit_gate or {}
        reasons: list[str] = []
        checks: dict = {}
        # 1. Reconciliación GLOBAL del write-set (misma página): lo escrito debe SEGUIR en el DOM. Ataja el
        #    cascade-reset (un cambio posterior blanqueó un campo previo) que cada eco por-paso dejó pasar.
        mism = self._reconcile_writeset(page, meta, vals)
        checks["write_mismatch"] = mism
        if mism:
            reasons.append("write-set no coincide con el DOM: "
                           + ", ".join(str(m["target"] or m["sel"]) for m in mism))
        # selectores del write-set → ACOTAN checkValidity y las señales de error al form del envío (no page-wide).
        write_selectors = [e["selector"] for e in
                           ((meta or {}).get("submitted", {}) or {}).get("trace", []) if e.get("selector")]
        # 2. Constraint Validation nativa (required/pattern/type) — el navegador dice si acepta, SIN enviar.
        if cfg.get("check_constraints", True):
            valid = self._check_validity(page, write_selectors)
            checks["constraints_ok"] = valid
            if valid is False:
                reasons.append("checkValidity()=false (campos required/pattern sin cumplir)")
        # 3. Señales de error VISIBLES (ARIA + clases de framework + extras de la receta), acotadas al form.
        errs = self._error_signals(page, cfg.get("error_signals"), write_selectors)
        checks["error_signals"] = errs
        if errs is None:                              # RN-02: «no pude leer» no es «no hay errores»
            reasons.append("señales de error: no se pudieron leer (la página no respondió); no se envía a ciegas")
        elif errs:
            reasons.append("señales de error visibles: " + " | ".join(str(e) for e in errs[:3]))
        # 4. blocked_when ANTES del submit (throttle/mantenimiento) — fallo SISTÉMICO (no del dato → breaker).
        if recipe.blocked_when:
            try:
                loc = page.locator(recipe.blocked_when)
                if (loc.count() > 0 and loc.first.is_visible()
                        and not self._relevo_bloqueo(page, recipe, meta)):
                    checks["blocked"] = True
                    reasons.append("blocked_when visible (throttle/mantenimiento del portal)")
            except Exception as exc:  # noqa: BLE001 — RN-02: un blocked_when que no se evalúa no aprueba el envío
                checks["blocked"] = None
                reasons.append(f"blocked_when: no se pudo evaluar ({type(exc).__name__}); no se envía a ciegas")
        # 5. expect_before (precondición declarada por la receta).
        eb = cfg.get("expect_before")
        try:
            if eb and not self._eval_guard(page, eb, vals):
                reasons.append(f"expect_before falso: {eb}")
        except _StepError as exc:                           # forma desconocida: la precondición no se puede afirmar
            reasons.append(f"expect_before: {exc}")
        # 6. Procedencia estricta: un selector que ALIMENTA el submit resuelto por LLM ('healed') esta corrida NO
        #    se certifica (pudo llenar el campo equivocado). Se certifica la próxima (ya cacheado) o lo ve el operador.
        if cfg.get("strict_provenance", True):
            healed = self._healed_writes(recipe, meta)
            if healed:
                checks["healed"] = healed
                reasons.append(f"selector sanado por LLM sin binding confirmado (usa expect) en pasos {healed}")
        return {"passed": not reasons, "reasons": reasons, "checks": checks}

    def _reconcile_writeset(self, page, meta: dict, vals: dict) -> list:
        """Relee CADA entrada del write-set (traza ordenada) que aún resuelve en la página y compara con lo
        escrito. Devuelve las discrepancias ``[{idx,target,sel,want,got}]``. Entradas de páginas anteriores
        (selector ausente) se SALTAN (su eco por-paso ya corrió). Correcciones:
        - **PRESS se excluye** (es una tecla, no un valor de campo — comparar contra "Enter" = cuarentena injusta).
        - **DEDUP por (selector, frame) quedándose con la ÚLTIMA** escritura (un relleno-corrección no falsa-cuarentena).
        - compara contra ``echo`` si está (PICK→option, DATE→display); ``select`` acepta value O etiqueta;
          ``contenteditable`` se relee por ``inner_text`` (``input_value`` LANZA → hoy pasaba SIN releer)."""
        trace = ((meta or {}).get("submitted", {}) or {}).get("trace", [])
        latest: dict = {}
        order: list = []
        for e in trace:
            if e.get("action") == PRESS:             # H2: PRESS no se reconcilia
                continue
            sel = e.get("selector")
            if not sel or ("value" not in e and "echo" not in e):   # sin selector, o upload → no se reconcilia
                continue
            fr = e.get("frame")                          # con iframes ANIDADOS es una LISTA (unhashable) → normalizar
            k = (sel, tuple(fr) if isinstance(fr, list) else fr)
            if k not in latest:
                order.append(k)
            latest[k] = e                            # se queda con la ÚLTIMA escritura de ese (sel, frame)
        out: list = []
        for k in order:
            e = latest[k]
            sel = e["selector"]
            want = e["echo"] if e.get("echo") is not None else (e.get("value") or "")
            try:
                loc = self._frame_root(page, e.get("frame")).locator(sel)
                if loc.count() == 0:                 # de otra página / ya no existe → no reconciliar aquí
                    continue
                first = loc.first
                if e.get("action") == DATE:                # date: comparar TRIPLETA (d,m,a) — tolera reformateo de máscara
                    got = first.input_value()
                    ok = _date_ok(got, e.get("fmt") or "dd/mm/yyyy", want)   # want = echo = ISO
                else:
                    kind = _widget_kind(_probe_widget(first))
                    if kind in ("checkbox", "radio"):
                        got = "on" if first.is_checked() else "off"
                        ok = got == ("on" if _truthy(want) else "off")
                    elif kind == "select":
                        got, ok = self._select_echo_ok(first, want)
                    elif kind == "contenteditable":
                        got = first.inner_text()
                        ok = _norm_echo(got) == _norm_echo(want)
                    else:
                        got = first.input_value()
                        ok = _norm_echo(got) == _norm_echo(want)
            except Exception:  # noqa: BLE001 — no legible → no afirmar mismatch (conservador, no falsa cuarentena)
                continue
            if not ok:
                out.append({"idx": e.get("idx"), "target": e.get("target"), "sel": sel, "want": want, "got": got})
        return out

    @staticmethod
    def _frame_root(page, frame):
        """Raíz para releer una entrada de traza: la cadena de FrameLocator si la entrada trae ``frame`` (P6), o
        la ``page``. Con ``frame=None`` (sin iframes) devuelve la page tal cual."""
        if not frame:
            return page
        root = page
        for fsel in ([frame] if isinstance(frame, str) else frame):
            root = root.frame_locator(fsel)
        return root

    def _heal_step_frame(self, page, recipe: Recipe, i: int, step: Step, meta: Optional[dict]) -> Step:
        """``Config.heal_frame``: devuelve el paso con el ``frame`` que de verdad sirve hoy (el declarado, el curado ya
        guardado, o uno curado ahora: ver :mod:`talos.framefp`). Sin ``frame``, con el flag apagado o si no se halla
        nada, devuelve el paso tal cual (y falla como siempre). Guarda en la receta el iframe curado y su huella
        (``recipe.cache_step_frame_state``; no toca ``frame``, que es del autor) y anota cada curación nueva en
        ``meta['healings']`` con ``source='frame'``."""
        if not (step.frame and self._heal_frame()) or step.frame_origin in ("discovered", "resolved"):
            return step
        cfg = getattr(self.talos, "config", None)

        def probe(fr) -> bool:
            if step.selector and fr.locator(step.selector).count() > 0:
                return True
            if step.fingerprint and self._heal_fp():
                from .structfp import fingerprint_pick
                return fingerprint_pick(fr, step.fingerprint) is not None
            return False

        res = _framefp.resolve_frame(page, step.frame, healed=step.frame_healed, fps=step.frame_fp, probe=probe,
                                     text=getattr(cfg, "heal_fingerprint_text", "plain"))
        if not res.found:
            return step
        n = 1 if isinstance(step.frame, str) else len(step.frame)
        eff = res.spec(step.frame)
        if 0 <= i < len(recipe.steps):
            recipe.cache_step_frame_state(i, eff if res.changed else None, _framefp.merged_fps(step.frame_fp, res, n))
        for k, lv in enumerate(res.levels):
            if lv.how == "healed" and meta is not None:
                meta.setdefault("healings", []).append(
                    {"step": i, "target": step.target, "source": "frame", "level": k, "old": lv.old, "new": lv.sel,
                     "via": lv.via, "score": lv.score, "margin": lv.margin})
        # 'resolved': marca de la COPIA en memoria (ya resuelta: un segundo paso por aquí no la toma por la declarada)
        return dc_replace(step, frame=eff, frame_origin="resolved") if res.changed else step

    def _step_root(self, page, step: Step):
        """RAÍZ de un paso de ESCRITURA: Page, o el FrameLocator si el paso declara ``frame`` (el iframe carga async
        tras el goto → se espera a que su ``body`` adjunte, igual que ``_act``). Todo el localizar/actuar/verificar
        del paso DEBE colgar de aquí para que DATE/PICK/UPLOAD actúen DENTRO del iframe — si no, la traza del
        write-set y el gate pre-submit (que SÍ leen dentro del frame) quedan desalineados y se enviaría en blanco."""
        root = self._frame_root(page, step.frame)
        if step.frame:
            try:                                         # (sin auto-wait de FrameLocator) → esperar el body del iframe
                root.locator("body").first.wait_for(state="attached", timeout=10000)
            except Exception as _exc:  # noqa: BLE001
                log.debug("el body del iframe no apareció a tiempo (%s)", type(_exc).__name__)
                pass
        return root

    @staticmethod
    def _select_echo_ok(loc, want: str):
        """Un ``<select>`` pudo elegirse por VALUE o por ETIQUETA (la escalera de ``_apply_select``) → el eco
        acepta CUALQUIERA de los dos. Devuelve ``(got, ok)``. Cierra la cuarentena injusta de SELECT-por-etiqueta."""
        got_val = ""
        try:
            got_val = loc.input_value()
        except Exception:  # noqa: BLE001
            pass
        got_label = ""
        try:
            got_label = loc.evaluate("s => (s.selectedOptions && s.selectedOptions[0]) ? "
                                     "(s.selectedOptions[0].label || s.selectedOptions[0].text || '') : ''") or ""
        except Exception:  # noqa: BLE001
            pass
        ok = (_norm_echo(got_val) == _norm_echo(want)
              or (bool(got_label) and _norm_echo(got_label) == _norm_echo(want)))
        return (got_val or got_label, ok)

    @staticmethod
    def _check_validity(page, selectors: Optional[list] = None) -> Optional[bool]:
        """``form.checkValidity()`` (Constraint Validation API) ACOTADO a los form(s) que contienen los elementos
        del WRITE-SET — no a todo ``document.forms`` (un buscador con ``required`` en el header no debe cuarentenar
        cada escritura). None si no se pudo localizar el form del write-set (por sí solo no bloquea)."""
        try:
            r = page.evaluate(_CHECK_VALIDITY_JS, list(selectors or []))
            return None if r is None else bool(r)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _error_signals(page, extra: Optional[list] = None, selectors: Optional[list] = None) -> Optional[list]:
        """Señales de error VISIBLES (ARIA + clases de framework + extras), ACOTADAS al form del write-set (o al
        document si el write-set no está en un form). ``None`` si no se pudieron leer (≠ ``[]`` = «no hay»)."""
        try:
            return page.evaluate(_ERROR_SIGNALS_JS, {"sels": list(selectors or []), "extra": list(extra or [])}) or []
        except Exception as exc:  # noqa: BLE001
            log.warning("gate pre-submit: no se pudieron leer las señales de error (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _healed_writes(recipe, meta: dict) -> list:
        """A1' — índices de la traza (que alimentan el submit) resueltos por LLM SIN confirmación de binding:
        - ``'healed'`` ESTA corrida (``meta['selector_sources']``), o
        - un selector con ``selector_origin='healed'`` PERSISTIDO (cacheado en una corrida previa) y SIN ``expect``
          que confirme el campo. Un ``expect`` positivo lo confía. Es DETERMINISTA (nada de matching fuzzy
          label-vs-target, que se demostró que se rompe con stopwords y falsa-cuarentena con sinónimos)."""
        srcs = (meta or {}).get("selector_sources", {})
        idxs = {e.get("idx") for e in ((meta or {}).get("submitted", {}) or {}).get("trace", [])
                if e.get("idx") is not None}
        steps = getattr(recipe, "steps", [])
        bad = set()
        for i in idxs:
            if srcs.get(i) in ("healed", "fingerprint"):
                bad.add(i)
            elif 0 <= i < len(steps):
                st = steps[i]
                if getattr(st, "selector_origin", None) in ("healed", "fingerprint") and not st.expect:
                    bad.add(i)                            # sanado en una corrida previa, cacheado, sin expect que confirme
        return sorted(bad)

    # ---- protocolo de SUBMIT (at-most-once, honesto con la ambigüedad) ----------------------------
    @staticmethod
    def _save_journal(journal: Journal, checkpoint_path) -> None:
        if checkpoint_path:
            journal.save(checkpoint_path)

    @staticmethod
    def _bad_params(recipe: Recipe, query: str, params: dict, estricto: bool = True) -> list:
        """L0: nombres de params cuyo valor NO cumple su regex en ``recipe.param_patterns``. Un patrón inválido
        en la receta cuenta como NO cumplido (el parámetro no se puede verificar); con ``estricto=False``
        (``Config.strict_guards=False``) se ignora, como antes. Un param sin valor se salta (el chequeo de faltantes ya lo cubre)."""
        pats = recipe.param_patterns or {}
        if not pats:
            return []
        vals = {"query": query, **params}
        bad: list = []
        for name, pat in pats.items():
            v = vals.get(name)
            if v is None:
                continue
            try:
                if not _regex.matches(pat, str(v)):
                    bad.append(name)
            except _regex.UnverifiableMatch:  # no se pudo decidir a tiempo: sin verificar no sale (RN-02)
                bad.append(name)
            except re.error:  # patrón que no compila: el parámetro no se puede verificar → no pasa (RN-02)
                if estricto:
                    bad.append(name)
        return bad

    @staticmethod
    def _idem_key(recipe: Recipe, query: str, vals: dict, estricta: bool = False) -> str:
        """Clave de idempotencia EXPLÍCITA del ledger: ``json.dumps([recipe, business-key])`` (codificación
        INYECTIVA — no la concatenación cruda con '|', que colisiona). La business-key sale de la plantilla
        ``submit_gate['idempotency_key']`` (p.ej. '{cedula}:{periodo}' para reenvíos legítimos por periodo) o, por
        defecto, el ``query``. NO usa el structural_hash (cambia al auto-reparar).

        FAIL-CLOSED: si la plantilla tiene placeholders SIN resolver (p.ej. falta ``periodo`` en ``vals``),
        ``render_template`` los dejaría LITERALES → la key colapsaría a la MISMA para toda corrida de esa cédula
        → un envío legítimo del siguiente periodo se saltaría como ``already_done`` en SILENCIO. Levanta
        ``ValueError`` (el caller cuarentena; nunca colapsa la clave)."""
        cfg = recipe.submit_gate or {}
        tmpl = cfg.get("idempotency_key")
        if tmpl:
            missing = unresolved_placeholders(tmpl, vals)
            if missing:
                raise ValueError(
                    f"idempotency_key '{tmpl}' con placeholders sin resolver {missing}: la clave colapsaría "
                    "y saltaría un envío legítimo (fail-closed)")
        biz = (render_template(tmpl, vals) if tmpl else None) or query or ""
        distintos = [k for k, v in vals.items() if k not in ("query", "start_url") and v is not None and str(v).strip()]
        if estricta and not str(biz).strip() and distintos:
            # Con ledger, sin plantilla (o con una que queda vacía) y sin query, la clave sería [receta, ""] para TODOS
            # los envíos aunque los params cambien: el primero pasaría y los distintos se saltarían como «ya enviado»,
            # con ok=True y sin enviarse (fail-closed). Una receta sin params sí es un único envío y conserva su clave.
            raise ValueError("sin idempotency_key en submit_gate y sin query: la clave sería la misma para todos "
                             f"los envíos de la receta aunque cambien {sorted(distintos)} y saltaría los distintos "
                             "como «ya hecho»")
        if cfg.get("hash_key"):                          # PII: hashear la business-key → la cédula NO queda en el
            import hashlib                               # ledger en claro (sigue siendo determinista → at-most-once OK)
            biz = hashlib.sha256(biz.encode("utf-8")).hexdigest()[:16]
        # Clave INYECTIVA: json.dumps de una lista (igual que corpus._recipe_id). La concatenación cruda
        # ``f"{name}|{biz}"`` NO es inyectiva — con un ledger compartido, (name='x', biz='a|b') y (name='x|a',
        # biz='b') colisionarían en 'x|a|b' y aliasarían el estado at-most-once (un submit legítimo saltado).
        import json as _json
        return _json.dumps([recipe.name, biz], ensure_ascii=False)

    def _eval_guard_ex(self, page, guard: str, vals: dict, root=None) -> Optional[bool]:
        """Como :meth:`_eval_guard` pero TRI-ESTADO: True / False / **None** (no evaluable: error O forma
        desconocida). En pasos submit, None = 'no se puede afirmar el estado' → el caller CUARENTENA (fail-closed).
        ``root`` (Page|FrameLocator): dónde localizar visible/absent (el testigo de un submit framed está DENTRO del
        iframe); ``url``/``captcha`` siempre en la PAGE (el FrameLocator no tiene ``.url``)."""
        loc_root = root if root is not None else page
        g = (render_template(guard, vals) or "").strip()
        kind, _, arg = g.partition(":")
        kind, arg = kind.strip().lower(), arg.strip()
        try:
            if kind == "visible":
                loc = loc_root.locator(arg)
                return loc.count() > 0 and loc.first.is_visible()
            if kind == "absent":
                return loc_root.locator(arg).count() == 0
            if kind == "url":
                return arg in (getattr(page, "url", "") or "")
            if kind == "captcha":
                from .captcha.detector import detect
                return bool(detect(page).present)
        except Exception:  # noqa: BLE001 — error de evaluación → UNKNOWN
            return None
        return None                                  # forma desconocida → UNKNOWN (no fail-open en submit)

    def _exec_submit_click(self, page, recipe: Recipe, i: int, step: Step, vals: dict, meta: dict) -> None:
        """Ejecuta el paso submit UNA sola vez — ignora ``repeat``/``on_fail`` (RFC 9110: el POST NO se
        auto-reintenta; reintentar un submit no confirmado es el ÚNICO camino al doble envío).

        Marca ``meta['_submitting']`` para que ``_act`` registre ``_submit_dispatched`` JUSTO ANTES de invocar el
        primitivo de click: así, si el click LANZA después de despachar el POST, ``_do_submit`` lo trata como AMBIGUO
        (cuarentena/reconciliar), NUNCA como 'no enviado' (que auto-reintentaría → doble envío). La dirección segura
        ante un submit que lanza es siempre ambiguo; un fallo pre-dispatch cae también en ambiguo (coste aceptable)."""
        meta["_submitting"] = True
        try:
            self._exec_step(page, recipe, i, step, vals, allow_mutation=True, accum=None, meta=meta)
        finally:
            meta.pop("_submitting", None)

    def _confirm_submit(self, page, recipe: Recipe, step: Step, vals: dict, root=None) -> Optional[str]:
        """Espera la CONFIRMACIÓN del submit (``expect_after``, o el ``skip_when`` como testigo) dentro del
        timeout, mirando también popups (recibo en ``target=_blank``). ``root`` = raíz del testigo (frame del
        submit). Devuelve el 'recibo' si confirmó, None si no (→ AMBIGUO). Sin testigo declarado → None."""
        cfg = recipe.submit_gate or {}
        guard = cfg.get("expect_after") or step.skip_when
        if not guard:
            return None
        timeout_ms = int(cfg.get("confirm_timeout_ms", 20000))    # generoso (hay portales con colas largas)
        deadline = time.monotonic() + max(0.5, timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            if self._eval_guard_ex(page, guard, vals, root=root) is True:
                return "expect_after"
            for p in list(getattr(getattr(page, "context", None), "pages", []) or [])[1:]:
                try:
                    if self._eval_guard_ex(p, guard, vals) is True:
                        return "popup"
                except Exception:  # noqa: BLE001
                    pass
            try:
                page.wait_for_timeout(250)                        # pulso (también detecta el navegador cerrado)
            except Exception:  # noqa: BLE001
                return None                                       # navegador muerto → no confirmado
        return None

    def _submit_skip(self, journal, checkpoint_path, i, action, page, meta, reason, outcome) -> None:
        meta["submit_outcome"] = outcome
        self._captcha_unused(meta, outcome)          # el captcha llenado para este submit no se envió
        journal.record(i, action, SKIPPED, url=page.url, error=reason)
        self._save_journal(journal, checkpoint_path)
        return None

    def _quar(self, recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path, reason,
              *, ambiguous: bool = False) -> RunResult:
        status = AMBIGUOUS if ambiguous else QUARANTINED
        self._captcha_unused(meta, "cuarentena")     # _quar corta ANTES del click: el captcha llenado no se envió
        ev = (capture(page, t.config.evidence_dir, f"{recipe.name}_{'ambig' if ambiguous else 'gate'}")
              if t.capture_evidence else None)
        journal.record(i, action, status, url=page.url, error=reason[:190])
        self._save_journal(journal, checkpoint_path)
        meta.setdefault("submit_outcome", "uncertain" if ambiguous else "quarantined")
        log.warning("%s '%s' q=%r: %s", status.upper(), recipe.name, query, reason)
        return RunResult(recipe.name, query, ok=False, quarantined=not ambiguous, ambiguous=ambiguous,
                         error=("AMBIGUO: " if ambiguous else "cuarentena: ") + reason,
                         evidence=ev, journal=journal, data=accum or None, updated_recipe=recipe, meta=meta)

    def _captcha_fail_result(self, page, recipe, query, journal, meta, accum, t, write_recipe: bool,
                             vals: dict) -> RunResult:
        """Corrida terminada por un captcha NO resuelto (RN-02): ok=False y nada más se pulsa. En escritura el submit
        no llegó a despacharse → ``failed_not_sent`` (el ledger no se tocó: reintentar es seguro)."""
        cap = meta.get("captcha") or {}
        if write_recipe and not meta.get("submit_outcome"):
            meta["submit_outcome"] = "failed_not_sent"
        try:
            self._throttle_signal(self._entry_url(recipe, vals), ok=False, blocked=False, captcha_hit=True)
        except Exception:  # noqa: BLE001 — la realimentación del throttle nunca tumba el resultado
            pass
        sent = meta.get("submit_outcome") not in (None, "failed_not_sent")
        res = self._result(recipe, query, journal, meta, accum, t, page, ok=False,
                           error=f"captcha no resuelto ({cap.get('reason', '?')})"
                                 + ("; submit NO despachado" if write_recipe and not sent else ""))
        res.captcha_attempts = int(cap.get("attempts", 0) or 0)
        return res

    def _result(self, recipe, query, journal, meta, accum, t, page, *, ok, error=None,
                ambiguous: bool = False) -> RunResult:
        ev = (capture(page, t.config.evidence_dir, f"{recipe.name}_{'ambig' if ambiguous else 'submit'}")
              if t.capture_evidence else None)
        return RunResult(recipe.name, query, ok=ok, ambiguous=ambiguous, error=error,
                         evidence=ev, journal=journal, data=accum or None, updated_recipe=recipe, meta=meta)

    def _do_submit(self, page, recipe: Recipe, i: int, step: Step, vals: dict, allow_mutation: bool, meta: dict,
                   journal, checkpoint_path, ledger, dry_run: bool, query: str, accum: dict, t) -> Optional[RunResult]:
        """PROTOCOLO de submit AUTÓNOMO (at-most-once, honesto con la ambigüedad). Registra el diario y el ledger;
        devuelve un RunResult TERMINAL (cuarentena/ambiguo/no-despachado) o None (continuar el bucle)."""
        action = step.action
        if step.frame and self._heal_frame():
            step = self._heal_step_frame(page, recipe, i, step, meta)       # el testigo y la confirmación leen el iframe vivo
        # DRY-RUN / preview (allow_mutation=False) / CERTIFICACIÓN: NO enviar. Estado propio (DRY_RUN_SKIP) que NO
        # cuenta como done → un run REAL re-alcanza el submit (dry-run NO envenena el resume). En certificación se
        # CORRE el gate (validar la receta nueva) antes de hacer staging: gate rojo → cuarentena recipe_uncertified.
        certifying = bool(meta.get("certifying"))
        if dry_run or not allow_mutation or certifying:
            if certifying:
                gate = self._submit_gate(page, recipe, vals, meta)
                meta["gate"] = gate
                if not gate["passed"]:
                    return self._quar(recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path,
                                      "recipe_uncertified: el gate falló en la certificación: "
                                      + "; ".join(gate["reasons"]))
                meta["cert_ok"] = True
            meta["dry_run"] = True
            meta["submit_outcome"] = "staged"
            self._captcha_unused(meta, "staged")     # dry-run: captcha llenado, JAMÁS enviado (antes el motor sí lo enviaba)
            journal.record(i, action, DRY_RUN_SKIP, url=page.url,
                           error=("certificación: gate OK, NO enviado" if certifying else "dry-run/preview: NO enviado"))
            self._save_journal(journal, checkpoint_path)
            return None
        try:
            key = self._idem_key(recipe, query, vals, estricta=ledger is not None)
        except ValueError as e:                          # placeholders sin resolver → la key colapsaría
            return self._quar(recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path,
                              f"idempotency_key inválida (fail-closed): {e!s:.150}")
        meta["idem_key"] = key                            # el DLQ lo persiste → casar cuarentena con ledger
        # skip_when con eval ESTRICTA (fail-closed): testigo de "ya hecho". El testigo es el MISMO que usa
        # _confirm_submit: submit_gate.expect_after O step.skip_when. Antes solo se miraba step.skip_when, así que
        # una receta cuyo único testigo es expect_after (sin skip_when) NUNCA podía saltar por idempotencia ni
        # auto-reconciliar tras un crash → cuarentena ambigua PERMANENTE aunque el portal ya mostrara la confirmación.
        sroot = self._frame_root(page, step.frame)        # raíz del testigo: un submit framed confirma DENTRO del iframe
        witness = (recipe.submit_gate or {}).get("expect_after") or step.skip_when
        if witness:
            st = self._eval_guard_ex(page, witness, vals, root=sroot)
            if st is True:
                if ledger is not None:
                    ledger.mark_committed(key, receipt="skip_when")
                return self._submit_skip(journal, checkpoint_path, i, action, page, meta,
                                         "skip_when (ya hecho)", "already_done")
            if st is None:                           # UNKNOWN → no se puede afirmar → cuarentena (ni skip ni enviar)
                return self._quar(recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path,
                                  f"testigo de submit no evaluable (fail-closed): {witness}")
        # LEDGER durable (independiente del journal).
        if ledger is not None:
            state = ledger.state(key)
            if state == _L_COMMITTED:
                return self._submit_skip(journal, checkpoint_path, i, action, page, meta,
                                         "ledger: ya enviado", "already_done")
            if state in (_L_INFLIGHT, _L_AMBIGUOUS):
                # intento previo SIN confirmar. Reconciliar LEYENDO: ¿el portal muestra el testigo ahora? Se usa el
                # MISMO testigo que _confirm_submit (expect_after O skip_when) → una receta expect_after-only también
                # auto-reconcilia tras un crash en vez de quedar en cuarentena ambigua permanente.
                if witness and self._eval_guard_ex(page, witness, vals, root=sroot) is True:
                    ledger.mark_committed(key, receipt="reconciled")
                    return self._submit_skip(journal, checkpoint_path, i, action, page, meta,
                                             "reconciliado (testigo presente)", "already_done")
                if not meta.get("force_resubmit"):
                    return self._quar(recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path,
                                      f"submit '{state}' previo SIN confirmar; reconciliar, NO reenviar a ciegas",
                                      ambiguous=True)
                # force_resubmit=True → decisión EXPLÍCITA del caller: cae a reenviar.
        # Captcha que este submit necesita y NO quedó resuelto (defensa en profundidad: el bucle ya corta tras el paso
        # captcha fallido): no se reclama el ledger ni se despacha un envío condenado. Nada salió → seguro reintentar.
        if self._captcha_failed(meta.get("captcha")):
            cap = meta.get("captcha") or {}
            meta["submit_outcome"] = "failed_not_sent"
            journal.record(i, action, FAILED, url=page.url, error=f"captcha no resuelto: {cap.get('reason')}")
            self._save_journal(journal, checkpoint_path)
            return self._result(recipe, query, journal, meta, accum, t, page, ok=False,
                                error=f"captcha no resuelto ({cap.get('reason', '?')}): submit NO despachado")
        # GATE pre-submit.
        gate = self._submit_gate(page, recipe, vals, meta)
        meta["gate"] = gate
        if not gate["passed"]:
            return self._quar(recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path,
                              "gate: " + "; ".join(gate["reasons"]))
        # AT-MOST-ONCE: CLAIM atómico (CAS cross-proceso) ANTES del click. Cierra la carrera entre dos procesos
        # que pasaron el chequeo read-only de arriba: solo UNO transiciona none→inflight y envía.
        if ledger is not None:
            # force_resubmit permite reclamar desde inflight/ambiguo (decisión explícita del operador); default solo none.
            allowed = (_L_NONE, _L_INFLIGHT, _L_AMBIGUOUS) if meta.get("force_resubmit") else (_L_NONE,)
            try:
                # hash_key: la business-key va hasheada en la clave y la query NO se guarda en claro (PII)
                _q = {} if (recipe.submit_gate or {}).get("hash_key") else {"query": query}
                prev, won = ledger.claim(key, allowed_from=allowed, step=i, **_q)
            except LedgerLockError as e:                # sin exclusividad probada → NO reclamar (fail-closed)
                return self._quar(recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path,
                                  f"no se pudo adquirir el lock del ledger (fail-closed): {e!s:.100}", ambiguous=True)
            if not won:
                # PERDÍ la carrera: otro proceso reclamó/confirmó entre mi lectura y ahora. NUNCA mark_not_sent
                # (borraría el inflight del ganador y re-armaría el doble envío). Solo el claimer libera el claim.
                if prev == _L_COMMITTED:
                    return self._submit_skip(journal, checkpoint_path, i, action, page, meta,
                                             "ledger: otro proceso ya confirmó", "already_done")
                return self._quar(recipe, query, journal, meta, accum, t, i, action, page, checkpoint_path,
                                  f"submit '{prev}' reclamado por OTRO proceso; reconciliar, NO reenviar",
                                  ambiguous=True)
        journal.record(i, action, AMBIGUOUS, url=page.url, error="inflight: click a punto de despacharse")
        self._save_journal(journal, checkpoint_path)   # persistir ANTES del click (muere aquí → ledger=inflight)
        try:
            self._exec_submit_click(page, recipe, i, step, vals, meta)
        except Exception as exc:                       # noqa: BLE001
            if meta.get("_submit_dispatched"):
                # El click YA se despachó y el fallo es POSTERIOR (típicamente la verificación post-click de
                # ``expect`` en un portal lento: el POST salió pero el testigo aún no está visible). Tratarlo como
                # 'no enviado' (mark_not_sent) borraría el inflight y habilitaría el DOBLE ENVÍO en el reintento →
                # es AMBIGUO: cuarentena, JAMÁS auto-retry. El único camino correcto es reconciliar leyendo el portal.
                if ledger is not None:
                    ledger.mark_ambiguous(key, reason=f"post-click: {exc!s:.100}")
                meta["submit_outcome"] = "uncertain"
                journal.record(i, action, AMBIGUOUS, url=page.url,
                               error=f"submit despachado; verificación post-click falló: {exc!s:.150}")
                self._save_journal(journal, checkpoint_path)
                return self._result(recipe, query, journal, meta, accum, t, page, ok=False, ambiguous=True,
                                    error="ESCRITURA AMBIGUA: submit despachado pero la verificación post-click "
                                          f"falló; reconciliar, NO reintentar: {exc!s:.150}")
            # El click NO se despachó (elemento no resuelto, etc.) = NO enviado (seguro reintentar).
            if ledger is not None:
                ledger.mark_not_sent(key, reason=str(exc)[:120])
            meta["submit_outcome"] = "failed_not_sent"
            journal.record(i, action, FAILED, url=page.url, error=f"submit no despachado: {exc!s:.150}")
            self._save_journal(journal, checkpoint_path)
            return self._result(recipe, query, journal, meta, accum, t, page, ok=False,
                                error=f"submit NO despachado (seguro reintentar): {exc!s:.150}")
        # Confirmar dentro del timeout (expect_after / skip_when / popups).
        receipt = self._confirm_submit(page, recipe, step, vals, root=sroot)
        self._settle_captcha(page, meta, confirmed=bool(receipt))   # el testigo de submit confirma también el captcha
        if receipt:
            if ledger is not None:
                ledger.mark_committed(key, receipt=receipt)
            meta["submit_outcome"] = "committed"
            journal.record(i, action, DONE, url=page.url)
            self._save_journal(journal, checkpoint_path)
            return None                                # seguir el bucle (extraer la confirmación)
        # NO confirmado → AMBIGUO. Política DURA: cuarentena, JAMÁS auto-retry (el único camino al doble envío).
        if ledger is not None:
            ledger.mark_ambiguous(key, reason="no confirmó en el plazo")
        meta["submit_outcome"] = "uncertain"
        journal.record(i, action, AMBIGUOUS, url=page.url, error="submit despachado SIN confirmar (AMBIGUO)")
        self._save_journal(journal, checkpoint_path)
        return self._result(recipe, query, journal, meta, accum, t, page, ok=False, ambiguous=True,
                            error="ESCRITURA AMBIGUA: submit despachado sin confirmar; reconciliar, NO reintentar")

    def _crawl_pages(self, page, recipe: Recipe, accum: dict, meta: dict, allow_mutation: bool = True) -> None:
        """Crawl frontier: sigue el botón 'siguiente' y ACUMULA los campos de lista/grupo página a página.
        Los escalares NO se re-acumulan (se queda el valor de la 1ª página). Para el crawl cuando: no hay
        siguiente, se alcanza ``max_pages``, o la página REPITE (huella url+datos ya vista — botón inerte en la
        última página). En modo read-only NO pagina (clicar 'siguiente' es una acción con efecto)."""
        if not allow_mutation:
            return
        import json as _json
        pg = recipe.pagination or {}
        next_sel = pg.get("next_selector")
        mp = pg.get("max_pages", 5)
        max_pages = 5 if mp is None else int(mp)          # 0 → desactiva (no reinterpretar como 5)
        wait = pg.get("page_wait")
        list_fields = [f for f in recipe.fields if f.many or f.is_group]
        if not list_fields or max_pages <= 1:
            return
        seen: set[str] = set()
        pages = 1
        while pages < max_pages:
            try:
                r = resolve_selector(page, "siguiente", kind="botón", model=self.talos.model, cached=next_sel)
                if not r:
                    break
                page.locator(r.selector).first.click()
            except Exception:  # noqa: BLE001 — no hay 'siguiente' o el clic falló → fin del crawl
                break
            if r.selector != next_sel:                    # usa el selector SANADO en las próximas páginas
                next_sel = r.selector
                if recipe.pagination is not None:         # el llamador solo entra con paginación declarada
                    recipe.pagination["next_selector"] = r.selector
                recipe.revision += 1
            self._wait(page, wait)
            values, _sels, _prov = extract_fields(page, list_fields, self.talos.extract_model,
                                                  ground_llm=self._ground_llm(), **self._evidence_kw(),
                                                  **self._field_frame_kw({}))
            fp = (getattr(page, "url", "") or "") + "|" + _json.dumps(values, sort_keys=True, default=str)
            if fp in seen:                                # misma página (botón inerte/loop) → fin SIN duplicar
                break
            seen.add(fp)
            added = 0
            for name, v in values.items():
                if isinstance(v, list) and v:
                    cur = accum.get(name)
                    if not isinstance(cur, list):
                        cur = [] if cur is None else [cur]
                        accum[name] = cur
                    cur.extend(v)
                    added += len(v)
            pages += 1
            if added == 0:                                # página sin registros → parar
                break
        meta["pages_crawled"] = pages

    def _ensure_session(self, page, recipe: Recipe, vals: dict) -> bool:
        """Login-on-demand: si la receta declara ``logged_in_when`` y la sesión NO está activa, ejecuta
        ``login_steps`` (credenciales vía {params}) para re-loguearse antes de consultar. No-op si no hay
        testigo declarado o si ya está logueada la sesión.

        ``recipe.session_check`` (opt-in, caso 09): ``"page"`` (por defecto) es lo de siempre. ``"http"`` comprueba
        antes con UNA petición HTTP (:func:`talos.sessioncheck.check_http`): solo su «sí» ahorra la página; un «no»
        o una duda NUNCA inician sesión por sí solos, siguen por la página. ``"redirect"`` no navega aquí: devuelve
        ``True`` y el bucle de pasos mira, tras el primer ``goto``, si la página cayó al inicio de sesión
        (:meth:`_relogin_if_redirected`). Sin ``login_when`` (o sin ``goto``) los dos modos caen a ``"page"``."""
        modo = (getattr(recipe, "session_check", "page") or "page").strip().lower()
        if modo in ("http", "redirect") and not getattr(recipe, "login_when", None):
            log.warning("sesión '%s': session_check=%r sin login_when → se comprueba con la página",
                        _ident(recipe.identity), modo)
            modo = "page"
        if modo == "redirect":
            if any(s.action == GOTO and (s.url or s.value) for s in recipe.steps):
                return True
            log.warning("sesión '%s': session_check='redirect' sin paso goto → se comprueba con la página",
                        _ident(recipe.identity))
            modo = "page"
        if not recipe.logged_in_when or not recipe.start_url:
            return False
        if modo == "http" and self._session_http_ok(page, recipe):
            return False                          # solo el «sí» ahorra la página
        from .session import is_logged_in
        try:
            if goto_bloqueado(recipe.start_url, getattr(self.talos, "config", None)):
                return False                               # Config.goto_any_scheme: el goto de la receta lo dirá
            _hostgate.antes(recipe.start_url)              # Config.host_gate: el alto del grupo antes de navegar
            page.goto(recipe.start_url)
            self._wait(page, "domcontentloaded")
        except Exception:  # noqa: BLE001
            return False
        if is_logged_in(page, recipe.logged_in_when):
            return False
        if not recipe.login_steps:
            log.warning("sesión '%s' caída y sin login_steps → se continúa sin re-loguear", _ident(recipe.identity))
            return False
        log.info("sesión '%s' caída → re-login", _ident(recipe.identity))
        self._run_login_steps(page, recipe, vals)
        return False

    def _maneja_paginas_de_error(self, recipe: Recipe) -> bool:
        """La receta declara cómo pasar un login, un freno o un captcha (``login_when``, ``logged_in_when``,
        ``login_steps``, ``blocked_when``, un paso ``captcha`` o ``requires_captcha``), o hay relevo humano: esas
        páginas llegan a veces con 401/403/429/5xx (el desafío de un WAF, un login con 401) y el ``goto`` no se corta."""
        if (recipe.login_when or recipe.logged_in_when or recipe.login_steps or recipe.blocked_when
                or recipe.requires_captcha or any(s.action == CAPTCHA for s in recipe.steps)):
            return True
        return bool(getattr(getattr(self.talos, "config", None), "human_handoff", None))

    def _session_http_ok(self, page, recipe: Recipe) -> bool:
        """``session_check="http"``: ¿la comprobación por HTTP dice que la sesión SIRVE? (``False`` = no o duda)."""
        from .sessioncheck import check_http
        cfg = getattr(self.talos, "config", None)
        info: dict = {}
        try:
            ctx = page.context
            r = check_http(ctx, recipe.start_url, login_when=cast(str, recipe.login_when), detail=info,
                           proxy=getattr(cfg, "proxy", None),
                           require_proxy=getattr(cfg, "require_proxy", False))
        except Exception as exc:  # noqa: BLE001 — sin contexto o login_when inválido: decide la página
            log.warning("sesión '%s': la comprobación HTTP no se pudo hacer (%s)", _ident(recipe.identity),
                        type(exc).__name__)
            return False
        log.info("sesión '%s' por HTTP: %s (%s)", _ident(recipe.identity),
                 {True: "sirve", False: "inicio de sesión", None: "no se sabe"}[r], info.get("reason"))
        return r is True

    def _on_login_page(self, page, recipe: Recipe) -> bool:
        """¿La página está en el inicio de sesión según ``recipe.login_when``? (error al leer = no se sabe = False)."""
        from .sessioncheck import login_matcher
        try:
            return bool(login_matcher(cast(str, recipe.login_when))(str(page.url or ""), page.content() or ""))
        except Exception:  # noqa: BLE001
            return False

    def _relogin_if_redirected(self, page, recipe: Recipe, vals: dict) -> bool:
        """``session_check="redirect"``: si el primer ``goto`` cayó al inicio de sesión, ejecuta ``login_steps`` y
        devuelve ``True`` (el bucle reintenta ESE paso una vez). Si no cayó, ``False`` sin tocar nada."""
        if not self._on_login_page(page, recipe):
            return False
        if not recipe.login_steps:
            log.warning("sesión '%s': el destino cayó al inicio de sesión y no hay login_steps", _ident(recipe.identity))
            return False
        log.info("sesión '%s': el destino cayó al inicio de sesión → re-login y un reintento", _ident(recipe.identity))
        self._run_login_steps(page, recipe, vals)
        return True

    def _run_login_steps(self, page, recipe: Recipe, vals: dict) -> None:
        for ls in recipe.login_steps:
            try:
                self._exec_step(page, recipe, -1, ls, vals, True)
            except Exception as exc:  # noqa: BLE001 — un paso de login que falle no tumba todo
                log.warning("login_step '%s' falló: %s", ls.action, str(exc)[:100])
                break
        self._wait(page, "networkidle")

    # ---- ejecución de un paso ---------------------------------------------------------------------
    # ---- control de flujo: guardas + repeat + on_fail ---------------------------------------------
    def _eval_guard(self, page, guard: str, vals: dict) -> bool:
        """Evalúa una GUARDA declarativa (when/until) contra la página, SIN eval. Formas: 'visible:<sel>' |
        'absent:<sel>' | 'url:<substr>' | 'captcha'. Error → False. Forma desconocida (una errata): falla con
        ``_StepError`` (RN-02: ``when`` correría un paso que no debía y ``until`` daría por cumplido el bucle);
        con ``Config.strict_guards=False`` → True (no bloquea), como antes."""
        g = (render_template(guard, vals) or "").strip()
        kind, _, arg = g.partition(":")
        kind, arg = kind.strip().lower(), arg.strip()
        try:
            if kind == "visible":
                loc = page.locator(arg)
                return loc.count() > 0 and loc.first.is_visible()
            if kind == "absent":
                return page.locator(arg).count() == 0
            if kind == "url":
                return arg in (getattr(page, "url", "") or "")
            if kind == "captcha":
                from .captcha.detector import detect
                return bool(detect(page).present)
        except Exception:  # noqa: BLE001
            return False
        if bool(getattr(getattr(self.talos, "config", None), "strict_guards", True)):
            raise _StepError(f"guarda desconocida {g!r} (formas: visible:<sel> | absent:<sel> | url:<texto> | captcha)")
        return True

    def _exec_with_policy(self, page, recipe: Recipe, i: int, step: Step, vals: dict, allow_mutation: bool,
                          accum: Optional[dict] = None, meta: Optional[dict] = None) -> Optional[Resolved]:
        """REPEAT (bucle acotado hasta 'until'/'max') + ON_FAIL (retry). El GUARD (when) lo evalúa el bucle
        principal. Lanza si el paso falla y no se reintenta (el caller decide skip vs abort)."""
        with _otel.span("talos.step", {"talos.step.index": i, "talos.step.action": str(step.action)}):
            return self._exec_with_policy_(page, recipe, i, step, vals, allow_mutation, accum, meta)

    def _exec_with_policy_(self, page, recipe: Recipe, i: int, step: Step, vals: dict, allow_mutation: bool,
                           accum: Optional[dict] = None, meta: Optional[dict] = None) -> Optional[Resolved]:
        rp = step.repeat or {}
        maxr = int(rp.get("max", 1) or 1) if step.repeat else 1
        if maxr > REPEAT_MAX_LIMIT:     # una receta ajena no deja el navegador en un bucle de mil millones de vueltas
            raise _StepError(f"repeat: max={maxr} pasa del techo de {REPEAT_MAX_LIMIT} vueltas")
        until = rp.get("until") if step.repeat else None
        used = None
        ran, met = 0, False
        for _ in range(max(1, maxr)):
            used = self._exec_step_retry(page, recipe, i, step, vals, allow_mutation, accum, meta)
            ran += 1
            if not step.repeat:
                break
            if until and self._eval_guard(page, until, vals):
                met = True
                break
        if step.repeat and until and meta is not None:      # RN-02: agotar ``max`` sin cumplir ``until`` no pasa en silencio
            meta.setdefault("repeat", {})[i] = {"max": max(1, maxr), "ran": ran, "until_met": met}
            if not met:
                log.warning("repeat paso %d: %d vueltas sin que se cumpliera until=%r", i, ran, until)
        return used

    def _exec_step_retry(self, page, recipe: Recipe, i: int, step: Step, vals: dict, allow_mutation: bool,
                         accum: Optional[dict], meta: Optional[dict]) -> Optional[Resolved]:
        """Reintenta el paso según on_fail='retry[:N]' (pequeña espera entre intentos); default 1 intento."""
        pol = (step.on_fail or "").strip().lower()
        tries = 1
        if pol.startswith("retry"):
            n = pol.split(":", 1)[1] if ":" in pol else ""
            tries = int(n) if n.isdigit() and int(n) > 0 else 2
            if tries > RETRY_MAX_LIMIT:  # ni millones de intentos (cada uno puede curar con el LLM)
                raise _StepError(f"on_fail=retry:{tries} pasa del techo de {RETRY_MAX_LIMIT} intentos")
        last: Optional[Exception] = None
        for attempt in range(max(1, tries)):
            try:
                return self._exec_step(page, recipe, i, step, vals, allow_mutation, accum, meta)
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt + 1 < tries:
                    self._wait(page, "400")
        raise last  # type: ignore[misc]

    def _exec_step(self, page, recipe: Recipe, i: int, step: Step, vals: dict, allow_mutation: bool,
                   accum: Optional[dict] = None, meta: Optional[dict] = None) -> Optional[Resolved]:
        accum = accum if accum is not None else {}
        meta = meta if meta is not None else {"selector_sources": {}, "field_rungs": {}, "captcha": None}
        action = step.action
        if step.frame and action not in (GOTO, WAIT, EXTRACT, CAPTCHA) and self._heal_frame():
            step = self._heal_step_frame(page, recipe, i, step, meta)       # Config.heal_frame: el iframe que sirve hoy

        if action == CAPTCHA:
            # Si un paso POSTERIOR de la receta envía el formulario (o la receta ESCRIBE), el motor solo
            # deja el captcha llenado; el submit lo pulsa ese paso (por el SubmitLedger si es submit=True).
            fill_only = self._captcha_fill_only(recipe, i, step)
            try:
                meta["captcha"] = self._solve_captcha(page, fill_only=fill_only, meta=meta)
            except Exception as exc:  # noqa: BLE001 — registrar el fallo: un captcha que revienta NO está resuelto
                meta["captcha"] = {"solved": False, "reason": f"error:{type(exc).__name__}", "attempts": 0}
                raise
            return None

        if action == EXTRACT:   # extracción INTERMEDIA (acumula lo hallado en esta página, multi-página)
            fps: dict = {}
            frs: dict = {}
            evs: list = []
            v, sels, prov = extract_fields(page, recipe.fields, self.talos.extract_model,
                                           learn_structural=self._learn_structural(),
                                           ground_llm=self._ground_llm(), **self._evidence_kw(),
                                           **self._field_fp_kw(fps, evs), **self._field_frame_kw(frs))
            for name, sel in sels.items():
                recipe.cache_field_selector(name, sel)
            for name, fp in fps.items():
                recipe.cache_field_fingerprint(name, fp)
            self._cache_field_frames(recipe, frs, meta)
            if evs and meta is not None:
                meta.setdefault("healings", []).extend(evs)
            for name, p in prov.items():
                meta["field_rungs"].setdefault(name, p)
            for name, val in v.items():
                if val is not None and accum.get(name) is None:
                    accum[name] = val
            return None

        if action in MUTATING_ACTIONS and not allow_mutation:
            raise _StepError(f"acción con efecto '{action}' bloqueada (modo read-only)")

        if action == UPLOAD:
            miss = unresolved_placeholders(step.value, vals)
            if miss:
                raise _StepError(f"parámetros sin resolver en la ruta del archivo: {miss}")
            files = self._upload_files(step.value, vals, meta.get("_page_var"))   # una ruta o varias con '|'
            sel = step.selector or "input[type=file]"
            via = (step.via or "input").lower()
            # RAÍZ enmarcada (P6): el input/botón se localiza DENTRO del iframe si el paso lo declara — paridad con
            # _act/_trace_write/gate. ``expect_file_chooser`` es evento a nivel PAGE (el diálogo del SO no es del
            # frame), así que ese SÍ va contra ``page``; el click que lo dispara va contra ``root``.
            root = self._step_root(page, step)
            try:
                if via == "chooser":
                    # inputs creados AL vuelo por un botón: interceptar el diálogo del sistema.
                    with page.expect_file_chooser() as fc:
                        root.locator(sel).first.click()
                    fc.value.set_files(files)
                else:
                    root.locator(sel).first.set_input_files(files)      # 'input' (default): funciona en inputs OCULTOS
            except Exception as exc:  # noqa: BLE001
                raise _StepError(f"upload ({via}) a {sel!r} falló: {exc!s:.100}") from exc
            recipe.cache_step_selector(i, sel)
            if meta is not None:                                        # rastro de auditoría: qué se subió
                meta.setdefault("submitted", {}).setdefault("uploads", {})[step.target or sel] = files
            self._trace_write(meta, i, step, vals, sel, files=files)
            # verificación: expect explícito manda; via='input' relee files.length; via='chooser' NO (el input real
            # no es `sel`, que es el botón) → declara un expect para chooser (documentado).
            if step.expect:
                ok, why = self._eval_expect(root, step.expect, vals, page=page)   # page=: 'url' se evalúa contra la Page, no el frame
                if not ok:
                    raise _StepError(f"expect no se cumplió (paso {i}, upload): {why}")
            elif via == "input" and i >= 0 and (meta or {}).get("write_recipe"):
                self._echo_upload(root, step, i, sel)
            return None

        if action == POPUP:
            return self._do_popup(page, recipe, i, step, vals, meta)

        if action == DOWNLOAD:
            return self._do_download(page, recipe, i, step, vals, meta)

        if action == PICK:
            return self._do_pick(page, recipe, i, step, vals, meta)

        if action == DATE:
            return self._do_date(page, recipe, i, step, vals, meta)

        if action == GOTO:
            # RN-02: rendir con el MISMO codificado posicional del fast-path (NO render_template crudo). Antes esta
            # vía NAVEGADOR pasaba el {query} CRUDO a page.goto → un '&'/'#'/';'/espacio/tilde en el valor partía la
            # query y el servidor podía devolver el registro de OTRA consulta, DISCREPANDO del fast-path (que ya
            # percent-codifica). render_goto_url aplica la MISMA lógica (estructural crudo + valores codificados).
            from .fastpath import render_goto_url
            url = render_goto_url(step.url or recipe.start_url or step.value, vals)
            if not url:
                raise _StepError("goto sin URL: el paso (o la receta) necesita url / start_url, o un value con la dirección")
            motivo = goto_bloqueado(url, getattr(self.talos, "config", None))   # Config.goto_any_scheme
            if motivo:
                raise _StepError(motivo)
            _hostgate.antes(url)                         # Config.host_gate: el alto del grupo antes de navegar
            resp = page.goto(url)
            st = getattr(resp, "status", None)
            if (_es_estado_de_error(st)
                    and getattr(getattr(self.talos, "config", None), "fail_on_http_error", True) is not False):
                # RN-02: la página de error del servidor (5xx) o del WAF/login (401/403/407/429) no es el dato; un
                # selector que case con su <h1> la entregaría como éxito. Un 404/410 sí puede ser el «no existe» del portal.
                meta["http_status"] = st
                if not self._maneja_paginas_de_error(recipe):
                    raise _StepError(f"goto: el sitio respondió HTTP {st}; la página de error no se lee como dato "
                                     "(Config.fail_on_http_error=False lo desactiva)")
                # Con login, freno, captcha o relevo declarados, esa página puede ser la que la receta sabe pasar: se
                # sigue, y al final decide el estado del documento que quede (_estado_documento).
            self._wait(page, "domcontentloaded")
            return None

        if action == WAIT:
            self._wait(page, step.wait_for)
            return None

        return self._act(page, recipe, i, step, vals, meta)

    def _strict_locators(self) -> bool:
        return bool(getattr(getattr(self.talos, "config", None), "strict_locators", False))

    def _heal_fp(self) -> bool:
        return bool(getattr(getattr(self.talos, "config", None), "heal_fingerprint", False))

    def _verify_llm_heal(self) -> bool:
        return bool(getattr(getattr(self.talos, "config", None), "verify_llm_heal", False))

    def _wait_frame_nav(self) -> bool:
        return bool(getattr(getattr(self.talos, "config", None), "wait_frame_navigation", True))

    def _wait_click_xhr(self) -> bool:
        return bool(getattr(getattr(self.talos, "config", None), "wait_click_xhr", True))

    def _heal_deep(self) -> bool:
        return bool(getattr(getattr(self.talos, "config", None), "heal_deep_enum", False))

    def _resolve_step(self, root, step: Step, kind: str, target: Optional[str] = None,
                      page=None, found: Optional[dict] = None, trace: Optional[list] = None) -> Optional[Resolved]:
        """``resolve_selector`` del paso; con ``strict_locators`` una ambigüedad se vuelve un _StepError claro.

        Con ``heal_fingerprint``: usa la huella guardada del paso y, si el paso no declara ``frame`` y falla en la
        página (``page`` dado), busca en los iframes hijos (una sola coincidencia); el frame hallado se devuelve en
        ``found['frame']`` y el selector resuelto es relativo a ese frame. El LLM va DESPUÉS de esa búsqueda."""
        kw: dict = dict(cached=step.selector, cached_sig=step.signature, strict=self._strict_locators())
        fp = step.fingerprint if self._heal_fp() else None
        if fp:
            kw["fingerprint"] = fp
        if self._heal_deep():
            kw["deep"] = True
        if trace is not None:                  # Config.verify_llm_heal: el candidato 'healed' se verifica antes de aceptarlo
            kw.update(verify_heal=True, action=step.action, trace=trace)
        desc = step.target or ""
        discover = bool(page is not None and found is not None and self._heal_fp() and not step.frame)
        try:
            if discover:
                spec, r = resolve_selector_discover(page, root, desc, kind=kind, model=self.talos.model, **kw)
                if spec and found is not None:
                    found["frame"] = spec
                return r
            return resolve_selector(root, desc, kind=kind, model=self.talos.model, **kw)
        except L.AmbiguousLocator as exc:
            raise _StepError(f"ambiguo (strict_locators): {exc}") from exc

    def _fp_wanted(self, recipe: Recipe, i: int, r: Resolved) -> bool:
        """¿Hay que aprender la huella de este paso? No cuando la fuente es la propia huella (derivarla de un elemento
        adivinado la iría corriendo hacia un vecino) ni cuando ya hay una y el selector es cacheado o del LLM."""
        if not self._heal_fp() or r.source == "fingerprint" or not r.selector:
            return False
        step = recipe.steps[i] if 0 <= i < len(recipe.steps) else None
        # 'healed' = adivinanza del LLM: no reescribe una huella ya aprendida (la envenenaría)
        return not (step is None or (step.fingerprint and r.source in ("cached", "healed")))

    def _take_fingerprint(self, root, r: Resolved) -> Optional[dict]:
        return element_fingerprint(root.locator(r.selector).first, root,
                                   text=getattr(getattr(self.talos, "config", None), "heal_fingerprint_text", "plain"))

    def _learn_fingerprint(self, root, recipe: Recipe, i: int, r: Resolved, fp: Any = _MISSING) -> None:
        """``heal_fingerprint``: guarda la huella del elemento recién resuelto. ``fp``: la que se tomó ANTES de actuar
        (un clic que navega se lleva el elemento; tomarla después esperaba por él). Sin ``fp``, se toma ahora."""
        if not self._fp_wanted(recipe, i, r):
            return
        try:
            recipe.cache_step_fingerprint(i, self._take_fingerprint(root, r) if fp is _MISSING else fp)
        except Exception as exc:  # noqa: BLE001
            log.debug("no se pudo guardar la huella (%s)", type(exc).__name__)

    def _semantic_direct(self, fn, root, step: Step):
        kw: dict = {}
        if step.signature:
            kw["sig"] = step.signature
        if self._strict_locators():
            kw["strict"] = True
        return fn(root, step.target or "", **kw)       # sin firma ni strict: la llamada de siempre

    def _act(self, page, recipe: Recipe, i: int, step: Step, vals: dict, meta: dict) -> Optional[Resolved]:
        # Fail-fast: NUNCA escribir un placeholder sin resolver ("{fecha}") en un formulario.
        if step.action in (FILL, SELECT, PRESS, CHECK):
            miss = unresolved_placeholders(step.value, vals)
            if miss:
                raise _StepError(f"parámetros sin resolver en el value del paso: {miss}")

        # RAÍZ del paso: Page o FrameLocator (si el paso declara ``frame``). Todo el localizar/actuar/verificar
        # cuelga de aquí → el elemento se resuelve DENTRO del iframe (re-resuelto en cada acción por FrameLocator).
        root = self._step_root(page, step)
        kind = "botón" if step.action == CLICK else "campo"
        found: dict = {}
        vtrace: Optional[list] = [] if self._verify_llm_heal() else None
        r = self._resolve_step(root, step, kind, page=page, found=found, trace=vtrace)
        if vtrace:
            self._note_heal_trace(meta, i, step, vtrace, r)
        if r and found.get("frame"):
            # iframe no declarado hallado por el runner (heal_fingerprint): el paso opera DENTRO de él desde ya.
            step = dc_replace(step, frame=found["frame"], frame_origin="discovered")
            root = self._step_root(page, step)
        if r:
            # Marcar el despacho ANTES del primitivo de click: si ``loc.click()`` del submit LANZA DESPUÉS de que el
            # POST ya salió (la navegación detacha el frame / el auto-wait post-click agota timeout / el watchdog
            # cierra la page a mitad), la excepción DEBE clasificarse AMBIGUA, no 'no enviado'. Fijarlo después del
            # _apply (como antes) dejaba el flag ausente ante ese fallo → mark_not_sent → DOBLE ENVÍO en el reintento.
            # La dirección segura ante un submit que lanza es SIEMPRE ambiguo: un falso ambiguo cuesta una revisión
            # manual; un falso not_sent radica el trámite dos veces (irreversible). Un fallo genuinamente pre-dispatch
            # (overlay) cae también en ambiguo — coste aceptable por doctrina del módulo.
            if meta.get("_submitting"):
                meta["_submit_dispatched"] = True
            fp_antes = self._take_fingerprint(root, r) if self._fp_wanted(recipe, i, r) else None
            vigia = self._vigia_nav(page, step, self._wait_frame_nav())
            vx = self._vigia_xhr(page, step) if self._wait_click_xhr() else None
            try:
                self._apply(root.locator(r.selector).first, step, vals, seed=self._humanize_seed(recipe, i))
            except Exception as exc:  # noqa: BLE001 — resolvió pero la acción falló (overlay, etc.)
                self._esperar_nav(page, vigia, solo_quitar=True)
                self._esperar_xhr(page, vx, solo_quitar=True)
                raise _StepError(f"acción '{step.action}' sobre {r.selector!r} falló: {exc!s:.100}") from exc
            self._esperar_nav(page, vigia)
            self._esperar_xhr(page, vx, navego=bool(vigia and vigia.get("hecha")))
            _prev = self._snap_step(recipe, i) if vtrace is not None and r.source == "healed" else None
            self._cache_resolved(recipe, i, r, meta, step=step, found=found)   # C2: selector+HUELLA+origen (A1') + reporte
            if _prev is not None:
                self._mark_verified(meta, i)
            meta["selector_sources"][i] = r.source
            if found.get("frame"):
                recipe.cache_step_frame(i, found["frame"])
            self._learn_fingerprint(root, recipe, i, r, fp=fp_antes)
            self._audit_submit(step, vals, meta)
            self._trace_write(meta, i, step, vals, r.selector)       # traza ORDENADA (la entrada porta step.frame)
            # page=: un expect kind='url' se evalúa contra la Page REAL, no contra el FrameLocator (que carece de .url).
            try:
                self._verify_step(root, step, i, vals, r.selector, meta, page=page)  # eco estricto + expect, DENTRO del frame
            except _StepError:
                if _prev is not None:          # verify_llm_heal: lo sanado por el LLM no pasó el expect -> no se cachea
                    self._restore_step(recipe, i, _prev, meta)
                raise
            return r

        # Fallback: locator semántico directo (no cacheable como string) — FILL/CLICK/SELECT. El write se localiza,
        # se ACTÚA y se RELEE sobre el MISMO elemento: sin selector cacheable, _verify_step no reejecuta el eco por
        # paso NI el gate/checkValidity cubren el campo → un write cuyo valor no 'pegó' (máscara/maxlength/rechazo
        # silencioso) pasaría el submit irreversible sin control. Aquí se confirma en el sitio (RN-02).
        val = render_template(step.value, vals)
        write_recipe = bool((meta or {}).get("write_recipe"))
        try:
            if step.action == FILL:
                floc = self._semantic_direct(L.field, root, step)
                if floc is not None:
                    floc.fill(val or "")
                    self._mark_direct(meta, i, step)
                    self._audit_submit(step, vals, meta)
                    self._trace_write(meta, i, step, vals, None)
                    if step.expect:
                        ok, why = self._eval_expect(root, step.expect, vals, page=page)   # page=: 'url' se evalúa contra la Page, no el frame
                        if not ok:
                            raise _StepError(f"expect no se cumplió (paso {i}, {step.target}): {why}")
                    elif write_recipe:
                        self._echo_semantic(floc, val or "", i, step)   # relee input_value y compara (fail si difiere)
                    return None
            if step.action == CLICK:
                # Marcar ANTES del click semántico (mismo criterio que la rama cacheada): si ``smart_click`` LANZA
                # tras despachar el POST del submit, el fallo es AMBIGUO, no 'no enviado' (evita el doble envío). Un
                # smart_click que devuelve False (elemento no hallado) también queda marcado → falso-ambiguo, coste
                # aceptable frente al riesgo de doble radicación.
                if meta.get("_submitting"):
                    meta["_submit_dispatched"] = True
                kw: dict = {}
                if step.signature:
                    kw["sig"] = step.signature
                if self._strict_locators():
                    kw["strict_locators"] = True
                vigia = self._vigia_nav(page, step, self._wait_frame_nav())
                vx = self._vigia_xhr(page, step) if self._wait_click_xhr() else None
                try:
                    hecho = L.smart_click(root, step.target or "", **kw)
                except Exception:
                    self._esperar_nav(page, vigia, solo_quitar=True)
                    self._esperar_xhr(page, vx, solo_quitar=True)
                    raise
                self._esperar_nav(page, vigia, solo_quitar=not hecho)
                self._esperar_xhr(page, vx, solo_quitar=not hecho, navego=bool(vigia and vigia.get("hecha")))
                if hecho:
                    self._mark_direct(meta, i, step)
                    self._verify_step(root, step, i, vals, None, meta, page=page)  # expect en un click (url vs Page real)
                    return None
            if step.action == SELECT:
                sloc = getattr(L, "select_field", None)
                sloc = self._semantic_direct(sloc, root, step) if sloc else None
                if sloc is not None:
                    try:
                        sloc.select_option(label=val or "")
                    except Exception:  # noqa: BLE001
                        sloc.select_option(val or "")
                    self._mark_direct(meta, i, step)
                    self._audit_submit(step, vals, meta)             # cierra el hueco: SELECT semantic sí se audita
                    self._trace_write(meta, i, step, vals, None)
                    if step.expect:
                        ok, why = self._eval_expect(root, step.expect, vals, page=page)   # page=: 'url' se evalúa contra la Page, no el frame
                        if not ok:
                            raise _StepError(f"expect no se cumplió (paso {i}, {step.target}): {why}")
                    elif write_recipe:
                        got, ok = RecipeRunner._select_echo_ok(sloc, val or "")   # acepta value O etiqueta
                        if not ok:
                            raise _StepError(f"SELECT semántico no pegó (paso {i}, {step.target}): quedó {got!r}, "
                                             f"se pedía {val!r}")
                    return None
        except _StepError:
            raise                                                    # una verificación fallida NO se traga
        except L.AmbiguousLocator as exc:
            raise _StepError(f"ambiguo (strict_locators): {exc}") from exc
        except Exception:  # noqa: BLE001 — no encontrado / error al actuar → cae al _StepError genérico de abajo
            pass
        raise _StepError(f"no se pudo resolver el elemento: {step.target!r}")

    # ---- reporte de curaciones: cada selector que se cura queda en meta['healings'] ----------
    def _cache_resolved(self, recipe: Recipe, i: int, r: Resolved, meta: Optional[dict], *,
                        step: Optional[Step] = None, found: Optional[dict] = None) -> None:
        """Cachea el selector resuelto (como siempre) y, si fue una CURACIÓN, la anota en ``meta['healings']``.
        Curación = el selector ya cacheado no sirvió y salió otro (semantic/fingerprint/healed), o un 'healed'/
        'fingerprint' que se estrena (son adivinanzas), o un iframe descubierto. La 1ª resolución semántica de un
        paso sin selector, y el selector cacheado que sigue sirviendo, NO son curaciones."""
        old = recipe.steps[i].selector if 0 <= i < len(recipe.steps) else None
        recipe.cache_step_selector(i, r.selector, r.signature, origin=r.source)
        if meta is None:
            return
        discovered = bool(found and found.get("frame"))
        if not discovered:
            if r.source == "cached" or old == r.selector:
                return
            if old is None and r.source not in ("healed", "fingerprint"):
                return
        entry = {"step": i, "target": (step.target if step else None), "old": old, "new": r.selector,
                 "source": "discovered" if discovered else r.source,
                 "score": getattr(r, "score", None), "margin": getattr(r, "margin", None)}
        if discovered:
            entry["via"] = r.source
            entry["frame"] = (found or {})["frame"]
        meta.setdefault("healings", []).append(entry)

    @staticmethod
    def _snap_step(recipe: Recipe, i: int) -> Optional[tuple]:
        s = recipe.steps[i] if 0 <= i < len(recipe.steps) else None
        return None if s is None else (s.selector, s.signature, s.selector_origin)

    @staticmethod
    def _restore_step(recipe: Recipe, i: int, prev: tuple, meta: Optional[dict]) -> None:
        """Deshace el cacheo de un selector sanado que el ``expect`` del paso desmintió (``verify_llm_heal``)."""
        if 0 <= i < len(recipe.steps):
            s = recipe.steps[i]
            s.selector, s.signature, s.selector_origin = prev
            recipe.revision += 1
        for h in reversed((meta or {}).get("healings", [])):
            if h.get("step") == i and h.get("source") == "healed":
                h["verificado"] = "expect_fallo"
                h["rechazado"] = "el expect del paso no se cumplió tras actuar; el selector sanado no se cachea"
                break

    @staticmethod
    def _mark_verified(meta: Optional[dict], i: int) -> None:
        for h in reversed((meta or {}).get("healings", [])):
            if h.get("step") == i and h.get("source") == "healed":
                h.setdefault("verificado", "ok")
                break

    @staticmethod
    def _note_heal_trace(meta: Optional[dict], i: int, step: Step, trace: list, r: Optional[Resolved]) -> None:
        """``verify_llm_heal``: deja en ``meta['healings']`` cada candidato del LLM que la verificación descartó."""
        if meta is None:
            return
        for t in trace:
            if not t.get("ok"):
                meta.setdefault("healings", []).append({
                    "step": i, "target": step.target, "old": step.selector, "new": None, "source": "healed",
                    "score": None, "margin": None, "rechazado": t.get("motivo"), "candidato": t.get("selector")})

    def _mark_direct(self, meta: dict, i: int, step: Step) -> None:
        """Resolución por locator semántico directo (sin selector cacheable). Si el paso TENÍA un selector
        cacheado que ya no sirvió, es una curación sin selector nuevo (``new``=None)."""
        meta["selector_sources"][i] = "semantic-direct"
        if step.selector:
            meta.setdefault("healings", []).append({
                "step": i, "target": step.target, "old": step.selector, "new": None,
                "source": "semantic-direct", "score": None, "margin": None})

    # ---- popup ------------------------------------------------------------------------------------
    def _do_popup(self, page, recipe: Recipe, i: int, step: Step, vals: dict, meta: dict) -> Optional[Resolved]:
        """Pulsa el elemento dentro de ``expect_popup``. Sin ventana nueva en ``timeout_ms`` el paso FALLA con un
        error claro (nunca sigue a ciegas sobre la página original). La página nueva queda en ``meta['_popup_new']``
        y el bucle de pasos la vuelve la activa."""
        timeout = int((step.spec or {}).get("timeout_ms", 10000))
        click = dc_replace(step, action=CLICK, spec=None)
        try:
            with page.expect_popup(timeout=timeout) as info:
                used = self._act(page, recipe, i, click, vals, meta)
            popup = info.value
        except _StepError:
            raise
        except Exception as exc:  # noqa: BLE001 — TimeoutError de Playwright: no se abrió nada
            raise _StepError(f"popup: tras pulsar {step.target or step.selector!r} no se abrió ninguna pestaña o "
                             f"ventana nueva en {timeout} ms ({type(exc).__name__})") from exc
        try:
            popup.wait_for_load_state("domcontentloaded", timeout=timeout)
        except Exception as _exc:  # noqa: BLE001 — carga lenta: los pasos siguientes esperan por su cuenta
            log.debug("el popup no terminó de cargar a tiempo (%s)", type(_exc).__name__)
        meta["_popup_new"] = popup
        meta.setdefault("popups", []).append({"step": i, "url": getattr(popup, "url", None)})
        return used

    def _close_popup(self, flow: "_Flow", i: int):
        if not flow.stack:
            raise _StepError("close_popup: no hay ningún popup abierto (falta un paso 'popup' antes)")
        self._close_popups_to(flow, len(flow.stack) - 1)
        return None

    @staticmethod
    def _close_popups_to(flow: "_Flow", depth: int) -> None:
        """Cierra los popups por encima de ``depth`` (la página activa vuelve a la anterior)."""
        while len(flow.stack) > depth:
            pop = flow.stack.pop()
            try:
                pop.close()
            except Exception as _exc:  # noqa: BLE001 — ya cerrado por el sitio
                log.debug("popup ya cerrado (%s)", type(_exc).__name__)

    # ---- upload -----------------------------------------------------------------------------------
    def _upload_files(self, spec: Optional[str], vals: dict, page_var: Optional[str] = None) -> list:
        """Rutas locales de un ``upload`` (una o varias con ``'|'``). Quien elige el archivo es quien corre Talos: una
        ruta que es un ``{param}`` ENTERO la pasa el llamador y puede ser absoluta. Lo que escribe la RECETA (literal o
        mezclado con placeholders) no elige cualquier archivo de la máquina: relativa, sin ``..``, sin carpetas ni
        archivos ocultos (``.env``, ``.git``, ``.talos``, ``.ssh``) y fuera de los perfiles y la evidencia (las cookies
        de otra cuenta); ``Config.upload_any_path=True`` quita esa regla (las recetas son tuyas). Y lo que escribe la
        PÁGINA (``{item}`` de un foreach sobre un campo) nunca elige un archivo local: se subiría al sitio el archivo
        que el sitio pidió."""
        from pathlib import PurePosixPath, PureWindowsPath
        files: list = []
        for parte in (spec or "").split("|"):
            parte = parte.strip()
            if not parte:
                continue
            claves = re.findall(r"\{([\w.\-]+)\}", parte)
            if page_var and any(k == page_var or k.startswith(page_var + ".") for k in claves):
                raise _StepError(f"upload: la ruta del archivo sale de la página ({{{page_var}}} de un foreach sobre un "
                                 "campo); la página no elige qué archivo local se sube")
            hechas = [f.strip() for f in (render_template(parte, vals) or "").split("|") if f.strip()]
            entera = re.fullmatch(r"\{([\w.\-]+)\}", parte)
            cfg = getattr(self.talos, "config", None)
            if (entera and entera.group(1) != "start_url") or getattr(cfg, "upload_any_path", False) in (True, 1):
                files.extend(hechas)                            # del LLAMADOR por parámetro, o la receta es de confianza
                continue
            estado = [resolver(d) for d in (getattr(cfg, "storage_dir", None), getattr(cfg, "evidence_dir", None))
                      if d]
            for f in hechas:
                w = PureWindowsPath(f)                          # parte por '/' y '\\' en cualquier sistema
                malo = (bool(w.anchor) or bool(PurePosixPath(f).anchor)
                        or any(x == ".." or x.startswith(".") for x in w.parts))
                if not malo:
                    r = resolver(f)
                    malo = any(r == d or d in r.parents for d in estado)
                if malo:
                    raise _StepError("upload: la ruta que escribe la receta debe ser RELATIVA, sin '..', sin archivos "
                                     "ocultos y fuera de los perfiles y la evidencia; un archivo de otro lado se pasa "
                                     "como parámetro: \"value\": \"{archivo}\"")
                files.append(f)
        return files

    # ---- download ---------------------------------------------------------------------------------
    def _download_dir(self, spec_dir: Optional[str], vals: dict, page_var: Optional[str] = None) -> Path:
        base = Path(getattr(getattr(self.talos, "config", None), "evidence_dir", "./.talos/evidence"))
        if not spec_dir:
            return base / "downloads"
        d = spec_dir.strip()
        m = re.fullmatch(r"\{([\w.\-]+)\}", d)
        # ``page_var``: variable de un foreach sobre un CAMPO extraído. Ese valor lo escribe la PÁGINA, no el llamador,
        # así que no puede elegir una ruta absoluta: pasa por la regla de ruta relativa como cualquier texto de receta.
        if m and page_var and (m.group(1) in (page_var, f"{page_var}_index") or m.group(1).startswith(page_var + ".")):
            m = None
        if m:                                            # lo pasa el LLAMADOR por parámetro: puede ser absoluta
            miss = unresolved_placeholders(d, vals)
            if miss:
                raise _StepError(f"download: parámetros sin resolver en 'dir': {miss}")
            return Path(render_template(d, vals) or "")
        rel = Path(render_template(d, vals) or "")
        if rel.anchor or ".." in rel.parts:              # una receta ajena no escribe fuera de la carpeta de evidencias
            raise _StepError("download: el 'dir' de la receta debe ser RELATIVO a la carpeta de evidencias (sin '..'); "
                             "una ruta absoluta se pasa como parámetro: \"dir\": \"{destino}\"")
        return base / rel

    def _do_download(self, page, recipe: Recipe, i: int, step: Step, vals: dict, meta: dict) -> Optional[Resolved]:
        """Pulsa el elemento dentro de ``expect_download`` y guarda el archivo con :func:`talos.download.page_download`
        (tope de bytes, sniff, nombre saneado, atómico). RN-02: si no llegó el archivo, el paso FALLA; el éxito solo
        se anota (``meta['downloads']`` → ``RunResult.downloads``) con el archivo ya en disco y su sha256."""
        from .download import DEFAULT_ACCEPT, page_download
        sp = step.spec or {}
        timeout_ms = int(sp.get("timeout_ms", 30000))
        max_bytes = int(sp.get("max_bytes", 100 * 1024 * 1024))
        dest = self._download_dir(sp.get("dir"), vals, meta.get("_page_var"))
        click = dc_replace(step, action=CLICK, spec=None)
        box: dict = {}

        def _on_download(d) -> None:
            box["suggested"] = getattr(d, "suggested_filename", None)

        def _action(p) -> None:
            try:
                box["used"] = self._act(p, recipe, i, click, vals, meta)
            except BaseException as exc:  # noqa: BLE001 — page_download lo tragaría: se re-lanza abajo con su mensaje
                box["exc"] = exc
                raise

        page.on("download", _on_download)
        try:
            res = page_download(page, _action, dest, max_bytes=max_bytes,
                                accept_types=tuple(sp.get("accept") or DEFAULT_ACCEPT), timeout=timeout_ms / 1000)
        finally:
            try:
                page.remove_listener("download", _on_download)
            except Exception as _exc:  # noqa: BLE001
                log.debug("no se pudo quitar el listener de descarga (%s)", type(_exc).__name__)
        if "exc" in box:
            raise box["exc"]
        what = step.target or step.selector
        if not res.ok:
            why = {"too_large": f"el archivo supera el tope de {max_bytes} bytes",
                   "empty": "el archivo llegó vacío",
                   "html": "llegó una página HTML en vez de un archivo",
                   "type": "el archivo no es del tipo aceptado",
                   "error": f"no llegó ninguna descarga en {timeout_ms} ms (o el navegador no la completó)",
                   }.get(res.reason or "", f"motivo {res.reason}")
            raise _StepError(f"download: tras pulsar {what!r} no hay archivo: {why}")
        meta.setdefault("downloads", []).append({
            "step": i, "target": step.target, "path": str(res.path), "sha256": res.sha256, "size": res.size,
            "suggested_filename": box.get("suggested") or res.filename, "filename": res.filename,
            "content_type": res.content_type, "url": res.final_url})
        return box.get("used")

    # ---- foreach ----------------------------------------------------------------------------------
    @staticmethod
    def _foreach_items(step: Step, vals: dict, accum: dict) -> list:
        raw = str((step.spec or {})["items"]).strip()
        kind, sep, name = raw.partition(":")
        if sep and kind.strip().lower() in ("param", "field"):
            kind, name = kind.strip().lower(), name.strip()
        else:
            kind, name = "param", raw
        val = (accum if kind == "field" else vals).get(name)
        if val is None:
            raise _StepError(f"foreach: {kind} {name!r} no existe o es None: sin lista no se inventan vueltas")
        if isinstance(val, (list, tuple)):
            return list(val)
        if isinstance(val, str):
            return [x.strip() for x in val.split("|") if x.strip()]    # 'a|b|c' como en upload
        raise _StepError(f"foreach: {kind} {name!r} debe ser una lista (o texto 'a|b|c'), no {type(val).__name__}")

    @staticmethod
    def _foreach_bind(vals: dict, lp: dict) -> None:
        """Deja el elemento de la vuelta en ``vals`` para las plantillas: ``{item}``, ``{item_index}`` (desde 0) y,
        si el elemento es un dict, ``{item.clave}`` por cada valor escalar."""
        for k in lp["bound"]:
            vals.pop(k, None)
        lp["bound"] = set()
        item, var = lp["items"][lp["idx"]], lp["var"]
        new = {var: item, f"{var}_index": lp["idx"]}
        if isinstance(item, dict):
            for k, v in item.items():
                key = f"{var}.{k}"
                if isinstance(k, str) and re.fullmatch(r"[\w.\-]+", key) and isinstance(v, (str, int, float, bool)):
                    new[key] = v
        for k, v in new.items():
            lp["saved"].setdefault(k, vals.get(k, _MISSING))
            vals[k] = v
            lp["bound"].add(k)

    def _foreach_start(self, flow: "_Flow", i: int, step: Step, vals: dict, accum: dict, meta: dict,
                       journal: Journal, pg) -> None:
        """Abre el bucle del paso ``foreach`` (o lo salta entero si su guarda dice que no)."""
        sp = step.spec or {}
        body = int(sp["body"])
        if step.when and not self._eval_guard(pg, step.when, vals):
            journal.record(i, step.action, SKIPPED, url=pg.url, error="when=false")
            flow.cursor.jump(i + 1 + body)
            return
        if step.skip_when and self._eval_guard_ex(pg, step.skip_when, vals) is True:
            journal.record(i, step.action, SKIPPED, url=pg.url, error="skip_when (ya hecho)")
            flow.cursor.jump(i + 1 + body)
            return
        if flow.loop is not None:
            raise _StepError("foreach anidado (no se admite)")
        items = self._foreach_items(step, vals, accum)
        cap = min(int(sp.get("max", FOREACH_DEFAULT_MAX)), len(items))
        collect = sp.get("collect") or f"foreach_{i}"
        info = {"total": len(items), "ran": 0, "failed": 0, "truncated": len(items) > cap, "max": int(sp.get("max", FOREACH_DEFAULT_MAX))}
        meta.setdefault("foreach", {})[i] = info
        if info["truncated"]:
            log.warning("foreach paso %d: %d elementos, se procesan solo los primeros %d (spec.max)", i, len(items), cap)
        if cap == 0:
            accum[collect] = []
            journal.record(i, step.action, DONE, url=pg.url, error="sin elementos")
            flow.cursor.jump(i + 1 + body)
            return
        flow.loop = {"step": i, "start": i + 1, "end": i + body, "items": items[:cap], "idx": 0,
                     "var": sp.get("var") or "item", "collect": collect, "records": [], "info": info,
                     "skip_iter": step.optional or (step.on_fail or "").strip().lower() == "skip",
                     "popup_base": len(flow.stack), "bound": set(), "saved": {}}
        kind, sep, _ = str(sp["items"]).strip().partition(":")
        if sep and kind.strip().lower() == "field":         # elementos escritos por la página: ver _download_dir
            meta["_page_var"] = flow.loop["var"]
        flow.acc = {}
        self._foreach_bind(vals, flow.loop or {})
        journal.record(i, step.action, DONE, url=pg.url)

    def _foreach_close_iter(self, flow: "_Flow", error: Optional[str]) -> None:
        lp = flow.loop
        assert lp is not None
        self._close_popups_to(flow, lp["popup_base"])        # un popup abierto en la vuelta no pasa a la siguiente
        rec = {"index": lp["idx"], "item": lp["items"][lp["idx"]], "data": flow.acc or {}}
        lp["info"]["ran"] += 1
        if error:
            rec["error"] = error
            lp["info"]["failed"] += 1
        lp["records"].append(rec)

    def _foreach_finish(self, flow: "_Flow", vals: dict, accum: dict, meta: dict) -> None:
        lp = flow.loop
        assert lp is not None
        accum[lp["collect"]] = lp["records"]                 # una entrada por vuelta: ninguna pisa a otra
        for k, v in lp["saved"].items():                     # las plantillas vuelven a lo que eran antes del bucle
            if v is _MISSING:
                vals.pop(k, None)
            else:
                vals[k] = v
        flow.loop, flow.acc = None, None
        meta.pop("_page_var", None)

    def _foreach_advance(self, flow: "_Flow", vals: dict, accum: dict, meta: dict, *,
                         error: Optional[str] = None, mid_body: bool = False) -> bool:
        """Cierra la vuelta en curso. True = empieza otra (el cursor salta al inicio del cuerpo); False = el bucle
        terminó (con ``mid_body`` el cursor salta al paso siguiente al cuerpo)."""
        lp = flow.loop
        assert lp is not None
        self._foreach_close_iter(flow, error)
        lp["idx"] += 1
        if lp["idx"] < len(lp["items"]):
            flow.acc = {}
            self._foreach_bind(vals, lp)
            flow.cursor.jump(lp["start"])
            return True
        end = lp["end"]
        self._foreach_finish(flow, vals, accum, meta)
        if mid_body:
            flow.cursor.jump(end + 1)
        return False

    def _foreach_abort(self, flow: "_Flow", vals: dict, accum: dict, meta: dict, why: str) -> None:
        """La corrida aborta a mitad de un foreach: se conserva lo acumulado (incluida la vuelta que falló)."""
        self._foreach_close_iter(flow, why)
        self._foreach_finish(flow, vals, accum, meta)

    @staticmethod
    def _echo_semantic(loc, want: str, i: int, step: Step) -> None:
        """Relee el valor de un FILL semántico-directo y lo compara (normalizado). '' tras un fill no vacío, o un
        valor distinto = rechazo silencioso/campo equivocado → falla el paso (mismo criterio que _echo_value)."""
        try:
            got = loc.input_value()
        except Exception:  # noqa: BLE001 — no es un input clásico (contenteditable, etc.): best-effort, no romper
            return
        if _norm_echo(got) != _norm_echo(want):
            if _es_password(loc):                     # el mensaje va a logs/DLQ: nunca lo tecleado en una contraseña
                raise _StepError(f"eco no coincide (paso {i}, {step.target}): campo password, el valor releído "
                                 f"difiere del escrito ({len(got)} vs {len(want)} caracteres)")
            raise _StepError(f"eco no coincide (paso {i}, {step.target}): quedó {got!r}, se escribió {want!r}")

    @staticmethod
    def _audit_submit(step: Step, vals: dict, meta: Optional[dict]) -> None:
        """Rastro de auditoría de ESCRITURA: registra el valor que se ESCRIBIÓ en un fill/select (para saber
        QUÉ se envió). Ojo PII: el consumidor decide retención (puede contener cédulas, etc.)."""
        if meta is None or step.action not in (FILL, SELECT):
            return
        meta.setdefault("submitted", {}).setdefault("fills", {})[step.target or "campo"] = \
            render_template(step.value, vals)

    @staticmethod
    def _trace_write(meta: Optional[dict], i: int, step: Step, vals: dict, selector: Optional[str],
                     files: Optional[list] = None, echo: Optional[str] = None) -> None:
        """Traza ORDENADA por índice del write-set (lo que consume el gate pre-submit). Cierra los 3 huecos del
        dict keyed-por-target: registra SELECT semántico y PRESS, y no colisiona en fills repetidos/sin-target.
        EXCLUYE los pasos de login (``i < 0``). ``echo`` = lo que debe RELEERSE cuando difiere de ``value`` (PICK
        elige ``option``, DATE deja el display formateado): el gate compara contra ``echo`` si está."""
        if meta is None or i < 0:
            return
        entry: dict = {"idx": i, "action": step.action, "target": step.target, "selector": selector}
        _fr = getattr(step, "frame", None)           # forward-compat: el campo Step.frame llega con iframes (P6)
        if _fr:
            entry["frame"] = _fr
        if files is not None:
            entry["files"] = files
        elif step.action in (FILL, SELECT, PRESS, CHECK, PICK, DATE):
            entry["value"] = render_template(step.value, vals)
        if echo is not None:
            entry["echo"] = echo
        meta.setdefault("submitted", {}).setdefault("trace", []).append(entry)

    def _verify_step(self, root, step: Step, i: int, vals: dict, selector: Optional[str],
                     meta: Optional[dict], *, page=None) -> None:
        """VERIFICACIÓN por paso (semántica Verify Execution de UiPath): si el paso declara ``expect``, se exige;
        si no, y es receta de ESCRITURA, se relee el ECO de lo escrito. Un fallo lanza ``_StepError`` (que el
        bucle convierte en FAILED/cuarentena); como ``_exec_step_retry`` ya re-ejecuta el paso, el retry de
        (acción+verificación) sale gratis. Los pasos de login (``i < 0``) se saltan (best-effort). El gate global
        re-verifica TODO el write-set antes de enviar.

        ``root`` es la RAÍZ del paso (Page o, si el paso declara ``frame``, un FrameLocator): contra ella se releen
        selectores/eco DENTRO del iframe. ``page`` es la Page REAL, que se REENVÍA a ``_eval_expect`` para que un
        expect ``kind='url'`` se evalúe contra la Page (un FrameLocator no tiene ``.url`` → daría '' y fallaría
        espuriamente). Es la ruta PRINCIPAL de verificación (todo selector cacheado/sanado pasa por aquí), así que
        sin este reenvío la corrección de frame-awareness del chequeo de URL quedaba a medias."""
        if i < 0:
            return
        if step.expect:
            ok, why = self._eval_expect(root, step.expect, vals, page=page)
            if not ok:
                raise _StepError(f"expect no se cumplió (paso {i}, {step.target or step.action}): {why}")
            return
        if not (meta or {}).get("write_recipe") or not selector:
            return                                       # auto-eco SOLO en escritura y con selector estable
        if step.action in (FILL, SELECT, CHECK, PICK):
            self._echo_value(root, step, i, vals, selector)   # input_value / is_checked según el widget (en el frame)
        elif step.action == UPLOAD:
            self._echo_upload(root, step, i, selector)

    @staticmethod
    def _echo_value(page, step: Step, i: int, vals: dict, selector: str, want_override: Optional[str] = None) -> None:
        """Relee el valor del DOM y lo compara (normalizado) con lo escrito. '' tras un fill no vacío, o un valor
        distinto, = rechazo silencioso o CAMPO EQUIVOCADO → falla el paso. ``want_override`` = valor esperado
        distinto de ``step.value`` (PICK: el input queda con la OPCIÓN, no con el prefijo tecleado)."""
        want = want_override if want_override is not None else (render_template(step.value, vals) or "")
        try:
            loc = page.locator(selector).first
            info = _probe_widget(loc)
            kind = _widget_kind(info)
            if kind in ("checkbox", "radio"):
                got = "on" if loc.is_checked() else "off"
                ok = got == ("on" if _truthy(want) else "off")
            elif kind == "select":
                got, ok = RecipeRunner._select_echo_ok(loc, want)   # acepta value O etiqueta
            elif kind == "contenteditable":
                got = loc.inner_text()                              # input_value LANZA en no-inputs (H1)
                ok = _norm_echo(got) == _norm_echo(want)
            else:
                got = loc.input_value()
                ok = _norm_echo(got) == _norm_echo(want)
        except Exception:  # noqa: BLE001 — no se pudo releer → no bloquear por el eco (el gate global re-verifica)
            return
        if not ok:
            if str((info or {}).get("type") or "").lower() == "password":   # nunca lo tecleado en el mensaje
                raise _StepError(f"ECO paso {i} ({step.target or 'campo'}): campo password, el DOM quedó con "
                                 f"{len(got)} caracteres y se escribieron {len(want)} (rechazo silencioso o campo "
                                 f"equivocado)")
            raise _StepError(f"ECO paso {i} ({step.target or 'campo'}): se escribió {want!r} pero el DOM quedó "
                             f"en {got!r} (rechazo silencioso o campo equivocado)")

    @staticmethod
    def _echo_upload(page, step: Step, i: int, selector: str) -> None:
        """Confirma que el ``<input type=file>`` quedó con archivos tras el set_input_files."""
        try:
            n = page.locator(selector).first.evaluate("el => (el && el.files) ? el.files.length : 0")
        except Exception as _exc:  # noqa: BLE001
            log.debug("eco de upload no legible (%s)", type(_exc).__name__)
            return
        if not n:
            raise _StepError(f"ECO paso {i} ({step.target or 'upload'}): el input de archivo quedó VACÍO")

    def _eval_expect(self, root, expect: dict, vals: dict, *, page=None):
        """Evalúa un ``expect`` ESTRUCTURADO (dict, no gramática string — los selectores traen ':' y '='):
        {"kind","sel","eq"}, kind ∈ value|checked|count|visible|absent|url. Devuelve ``(ok, motivo)``.

        ``root`` es la RAÍZ contra la que se resuelven los selectores (una Page o, en un paso enmarcado, un
        FrameLocator del iframe). ``page`` es la Page REAL, opcional: la usa SOLO el ``kind=='url'`` porque la
        URL es propiedad de la PÁGINA, no del frame (un FrameLocator no tiene ``.url``). Los callers enmarcados
        pasan ``page=`` para que el chequeo de URL corra siempre contra la Page; los no-enmarcados pasan ``root``
        (que ya ES la Page) y ``page`` queda en None → se usa ``root`` de fallback."""
        kind = str(expect.get("kind", "")).strip().lower()
        sel = render_template(expect.get("sel"), vals)
        eq_raw = expect.get("eq")
        eq = render_template(str(eq_raw), vals) if eq_raw is not None else None
        try:
            if kind == "value":
                got = root.locator(sel).first.input_value()
                return (_norm_echo(got) == _norm_echo(eq or ""), f"value={got!r} != {eq!r}")
            if kind == "text":                        # contenido de un nodo NO-input (contenteditable/div)
                got = root.locator(sel).first.inner_text()
                return (_norm_echo(got) == _norm_echo(eq or ""), f"text={got!r} != {eq!r}")
            if kind == "checked":
                return (bool(root.locator(sel).first.is_checked()), "no está marcado")
            if kind == "count":
                n = root.locator(sel).count()
                return (str(n) == str(eq), f"count={n} != {eq}")
            if kind == "visible":
                loc = root.locator(sel)
                return (loc.count() > 0 and loc.first.is_visible(), "no visible")
            if kind == "absent":
                return (root.locator(sel).count() == 0, "presente")
            if kind == "url":
                # La URL es a nivel PÁGINA: un ``root`` enmarcado (FrameLocator) carece de ``.url`` y devolvería ''
                # → el 'eq' nunca estaría contenido y el paso fallaría espuriamente. Resolver la Page real.
                page_for_url = page if page is not None else root
                return (str(eq) in (getattr(page_for_url, "url", "") or ""), f"url no contiene {eq!r}")
        except Exception as e:  # noqa: BLE001
            return (False, f"error evaluando expect: {e!s:.60}")
        return (True, "")     # kind desconocido a nivel PASO no bloquea (el gate es el estricto para submit)

    def _humanize_seed(self, recipe: Recipe, i: int) -> Optional[int]:
        """Semilla de la HUMANIZACIÓN conductual para el paso ``i`` (opt-in ``config.humanize``).

        Devuelve ``None`` cuando la humanización está APAGADA (o no hay config): con ``None`` el runner recorre
        EXACTAMENTE el camino clásico de hoy (ni ratón simulado ni tecleo carácter-a-carácter). Cuando está
        encendida, la semilla es reproducible: ``config.humanize_seed`` si el operador la fijó, o si no una
        derivada estable de la IDENTIDAD de la receta (así una misma identidad "se mueve igual" siempre). En
        ambos casos se le suma el ÍNDICE del paso para que cada paso tenga su propio ritmo (y no repita el mismo
        trazo/cadencia en todos los campos). Best-effort: cualquier problema al leer la config ⇒ ``None`` (clásico)."""
        try:
            cfg = getattr(self.talos, "config", None)
            if cfg is None or not getattr(cfg, "humanize", False):
                return None
            base = getattr(cfg, "humanize_seed", None)
            if base is None:
                # Sin semilla fija del operador: mezclar un SALT ALEATORIO por-corrida. Sin él, sha256(identity) era
                # una CONSTANTE global → misma trayectoria de ratón byte-idéntica en cada corrida y compartida entre
                # todos los usuarios de la identidad por defecto (firma de bot). Con humanize_seed fijo se conserva
                # el determinismo (tests). El salt se renueva en cada _run_impl (por-corrida); en llamadas directas
                # de test se fija una vez (perezoso) para que una misma identidad siga dando la misma semilla.
                ident = getattr(recipe, "identity", None) or recipe.name or ""
                base = int(hashlib.sha256(ident.encode("utf-8")).hexdigest()[:12], 16)
                salt = getattr(self, "_humanize_run_salt", None)
                if salt is None:
                    salt = self._humanize_run_salt = random.getrandbits(48)
                base ^= salt
            return int(base) + int(i)
        except Exception:  # noqa: BLE001 — la humanización JAMÁS decide el resultado: ante la duda, clásico
            return None

    def _apply(self, loc, step: Step, vals: dict, *, seed: Optional[int] = None) -> None:
        if step.action == FILL:
            self._apply_fill(loc, step, vals, seed=seed)
        elif step.action == CLICK:
            self._human_click(loc, seed)
        elif step.action == SELECT:
            RecipeRunner._apply_select(loc, render_template(step.value, vals) or "")
        elif step.action == CHECK:
            loc.set_checked(_truthy(render_template(step.value, vals)))
        elif step.action == PRESS:
            loc.press(render_template(step.value, vals) or "Enter")

    def _human_click(self, loc, seed: Optional[int]) -> None:
        """Clic con APROXIMACIÓN humana del ratón (opt-in). Antes de ``loc.click()``, arrastra un CURSOR VIRTUAL
        (la última posición conocida, que arranca en el centro del viewport) hasta el centro del elemento por una
        trayectoria Bézier con jitter y perfil acelera-desacelera (:func:`talos.human.mouse_path`).

        Best-effort BLINDADO: con ``seed is None`` (flag apagado) NO se mueve nada → es EXACTAMENTE el
        ``loc.click()`` de hoy. Si el elemento no tiene ``bounding_box`` (modo INVISIBLE / fuera de viewport) o
        cualquier paso del movimiento falla, se DEGRADA al clic directo. La semántica del clic (y por tanto de un
        submit) NUNCA cambia: el movimiento solo precede al mismo ``loc.click()`` de siempre."""
        if seed is not None:
            try:
                box = loc.bounding_box()
                if box is not None:
                    page = loc.page
                    tx = box["x"] + box["width"] / 2.0
                    ty = box["y"] + box["height"] / 2.0
                    cx, cy = self._cursor_pos(page)
                    for x, y, dt in human.mouse_path(cx, cy, tx, ty, seed=seed):
                        page.mouse.move(x, y)
                        page.wait_for_timeout(dt)
                    self._cursor = (tx, ty)               # el cursor virtual queda donde clicó (continuidad)
            except Exception:  # noqa: BLE001 — cualquier fallo del movimiento ⇒ clic directo (nunca romper)
                pass
        loc.click()

    def _cursor_pos(self, page) -> tuple[float, float]:
        """Posición actual del CURSOR VIRTUAL del runner. La primera vez arranca en el centro del viewport (o un
        centro razonable si no se puede leer). Se guarda en la instancia para dar CONTINUIDAD entre clics (el
        ratón no teletransporta: cada trayecto empieza donde acabó el anterior)."""
        pos = getattr(self, "_cursor", None)
        if pos is None:
            cx, cy = 640.0, 400.0
            try:
                vs = getattr(page, "viewport_size", None)
                if vs:
                    cx, cy = vs["width"] / 2.0, vs["height"] / 2.0
            except Exception:  # noqa: BLE001 — sin viewport legible: centro por defecto
                pass
            pos = (cx, cy)
            self._cursor = pos
        return pos

    def _type_humanly(self, loc, val: str, seed: Optional[int]) -> None:
        """Teclea ``val`` en ``loc``. Con ``seed is None`` (flag apagado) = el ``press_sequentially`` de delay FIJO
        de hoy (idéntico). Con la humanización encendida, teclea CARÁCTER-A-CARÁCTER con la cadencia irregular de
        :func:`talos.human.type_delays` (pausas más largas tras espacio/puntuación, jitter por pulsación).

        Best-effort: si algo del tecleo humano falla ANTES de escribir nada, se degrada al ``press_sequentially``
        clásico. Si ya se tecleó parte y falla a media (improbable: es el mismo primitivo), se RE-LANZA para no
        CONCATENAR el valor entero encima de lo ya escrito (el retry del paso re-limpia y reescribe limpio)."""
        if seed is not None:
            typed_any = False
            try:
                delays = human.type_delays(val, seed=seed)
                for ch, dt in zip(val, delays):
                    loc.press_sequentially(ch)
                    typed_any = True
                    loc.page.wait_for_timeout(dt)
                return
            except Exception:  # noqa: BLE001
                if typed_any:
                    raise                                # ya hay tecleo parcial: no re-tecleamos el total encima
        loc.press_sequentially(val, delay=_TYPE_DELAY_MS)

    @staticmethod
    def _apply_select(loc, val: str) -> None:
        """Escalera de ``<select>``: por VALUE → por ETIQUETA visible (determinista, sin LLM; Skyvern hace igual).
        Si nada casa, deja que Playwright lance (lo captura el caller como fallo del paso)."""
        try:
            loc.select_option(val)
        except Exception:  # noqa: BLE001 — no hay opción con ese value → probar por etiqueta visible
            loc.select_option(label=val)

    def _do_date(self, page, recipe: Recipe, i: int, step: Step, vals: dict, meta: dict) -> Optional[Resolved]:
        """Fecha. ``value`` SIEMPRE ISO. ``via`` auto → native (``<input type=date>``) | type (texto enmascarado) |
        calendar (DIFERIDO). native: ``fill(ISO)`` (Playwright valida 'Malformed value'). type: formatear ISO →
        display por ``date_format`` + ``press_sequentially`` + blur. Eco por TRIPLETA (tolera reformateo de máscara)."""
        miss = unresolved_placeholders(step.value, vals)
        if miss:
            raise _StepError(f"date: parámetros sin resolver: {miss}")
        iso = render_template(step.value, vals) or ""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
            raise _StepError(f"date: el value debe ser ISO yyyy-mm-dd, no {iso!r}")
        root = self._step_root(page, step)                # P6: DENTRO del iframe si el paso lo declara (paridad _act)
        r = self._resolve_step(root, step, "campo")
        if not r:
            raise _StepError(f"date: no se resolvió el campo {step.target!r}")
        loc = root.locator(r.selector).first
        info = _probe_widget(loc)
        kind = _widget_kind(info)
        via = (step.via or "auto").lower()
        if via == "auto":
            via = "native" if kind == "special" else ("calendar" if (info and info.get("readonly")) else "type")
        if via == "calendar":
            raise _StepError(f"date via:calendar aún no implementado (campo readonly '{step.target}'): quita el "
                             f"readonly o usa native/type")
        if via == "native":
            loc.fill(iso)                                 # Playwright valida
            display, fmt = iso, "yyyy-mm-dd"
        else:                                             # type: input de texto (enmascarado o no)
            fmt = step.date_format or "dd/mm/yyyy"
            display = _format_iso(iso, fmt)
            loc.click()
            try:
                loc.fill("")
            except Exception:  # noqa: BLE001
                pass
            loc.press_sequentially(display, delay=_TYPE_DELAY_MS)
            try:
                loc.press("Tab")                          # blur → los pickers que parsean en blur commitean
            except Exception:  # noqa: BLE001
                pass
        self._cache_resolved(recipe, i, r, meta, step=step)
        meta["selector_sources"][i] = r.source
        self._learn_fingerprint(root, recipe, i, r)
        self._trace_write(meta, i, step, vals, r.selector, echo=iso)      # echo=ISO → el gate reconcilia por TRIPLETA
        _tr = ((meta or {}).get("submitted", {}) or {}).get("trace", [])
        if _tr:
            _tr[-1]["fmt"] = fmt                          # el reconcile parsea el display del DOM con este formato
        if step.expect:
            ok, why = self._eval_expect(root, step.expect, vals, page=page)   # page=: 'url' se evalúa contra la Page, no el frame
            if not ok:
                raise _StepError(f"expect no se cumplió (paso {i}, date): {why}")
        elif i >= 0 and (meta or {}).get("write_recipe"):
            try:
                got = loc.input_value()
            except Exception:  # noqa: BLE001
                return r
            if not _date_ok(got, fmt, iso):
                raise _StepError(f"ECO date paso {i} ({step.target or 'fecha'}): {iso} (display {display!r}) pero "
                                 f"el DOM quedó en {got!r}")
        return r

    def _do_pick(self, page, recipe: Recipe, i: int, step: Step, vals: dict, meta: dict) -> Optional[Resolved]:
        """TYPEAHEAD/combobox v2 (APG): teclear un PREFIJO → esperar opciones (scope por ``aria-controls``) → elegir
        la opción EXACTA (``step.option``, default = value) → verificar el eco contra la OPCIÓN. NUNCA Enter a
        ciegas; **Escape antes de NO_MATCH** (la variante 'automatic selection' commitea la resaltada al blur).
        Fallback de teclado por ``aria-activedescendant``. NO_MATCH es resultado LIMPIO (enumera las opciones)."""
        miss = unresolved_placeholders(step.value, vals) + unresolved_placeholders(step.option, vals)
        if miss:
            raise _StepError(f"pick: parámetros sin resolver: {miss}")
        typed = render_template(step.value, vals) or ""
        option = cast(str, render_template(step.option, vals) if step.option else typed)
        if step.min_chars and len(typed) < int(step.min_chars):
            raise _StepError(f"pick: '{typed}' más corto que min_chars={step.min_chars} (el combobox no consulta)")
        # RAÍZ enmarcada (P6): el combobox y su listbox se montan DENTRO del iframe si el paso lo declara → todo el
        # localizar/esperar/verificar cuelga de ``root``; ``page`` se conserva SOLO para el timing (wait_for_timeout,
        # que es método de Page, no de FrameLocator).
        root = self._step_root(page, step)
        r = self._resolve_step(root, step, "campo")
        if not r:
            raise _StepError(f"pick: no se resolvió el campo {step.target!r}")
        inp = root.locator(r.selector).first
        inp.click()
        try:
            inp.fill("")                                  # limpiar (anti-concatenación al reintentar)
        except Exception:  # noqa: BLE001
            pass
        inp.press_sequentially(typed, delay=_TYPE_DELAY_MS)   # tecleo REAL (keydown → el typeahead reacciona)
        panel = self._pick_panel(root, inp)               # aria-controls → listbox concreto (o None: frame-wide)
        chosen = self._pick_wait_option(page, root, panel, option)  # espera PRESUPUESTADA; match EXACTO contra la opción
        if chosen is None:
            self._pick_dismiss(inp)                       # Escape: cerrar sin commitear la resaltada
            raise _StepError(f"pick NO_MATCH para option={option!r}; opciones visibles: "
                             f"{self._enumerate_options(panel if panel is not None else root)[:10]}")
        if step.mode == "keyboard":
            if not self._pick_keyboard(inp, root, panel, option):
                self._pick_dismiss(inp)
                raise _StepError(f"pick: no se pudo elegir option={option!r} por teclado")
        else:
            try:
                chosen.click()
            except Exception:  # noqa: BLE001 — item virtualizado/overlay → fallback teclado (jamás Enter ciego)
                if not self._pick_keyboard(inp, root, panel, option):
                    self._pick_dismiss(inp)
                    raise _StepError(f"pick: no se pudo elegir option={option!r} (ni click ni teclado)")
        self._cache_resolved(recipe, i, r, meta, step=step)
        meta["selector_sources"][i] = r.source
        self._learn_fingerprint(root, recipe, i, r)
        self._trace_write(meta, i, step, vals, r.selector, echo=option)   # el gate relee contra la OPCIÓN
        if step.expect:
            ok, why = self._eval_expect(root, step.expect, vals, page=page)   # page=: 'url' se evalúa contra la Page, no el frame
            if not ok:
                raise _StepError(f"expect no se cumplió (paso {i}, pick): {why}")
        elif i >= 0 and (meta or {}).get("write_recipe"):
            self._echo_value(root, step, i, vals, r.selector, want_override=option)
        return r

    @staticmethod
    def _pick_panel(root, inp):
        """El listbox del combobox si declara ``aria-controls`` a un id existente (scoping preciso: evita elegir de
        OTRO listbox abierto/residual). None → buscar en toda la ``root`` (portales sin ARIA). ``root`` es la Page o
        el FrameLocator del paso: el id se resuelve DENTRO del mismo documento donde vive el combobox."""
        try:
            cid = inp.get_attribute("aria-controls")
            if cid:
                loc = root.locator("#" + cid)
                if loc.count() > 0:
                    return loc.first
        except Exception:  # noqa: BLE001
            pass
        return None

    def _pick_wait_option(self, page, search_root, panel, option: str):
        """Espera PRESUPUESTADA (≤3 s, pasos de 150 ms) a que aparezca la opción EXACTA (reemplaza el sleep fijo:
        absorbe debounce/consulta de red). Si YA hay opciones visibles y ninguna casa → NO_MATCH inmediato (no
        esperar el presupuesto completo). Devuelve el locator o None.

        ``page`` es la Page real (para ``wait_for_timeout``, que NO existe en FrameLocator); ``search_root`` es dónde
        se BUSCAN las opciones (el panel, o la raíz enmarcada del paso) — separados para soportar comboboxes en iframe."""
        root = panel if panel is not None else search_root
        deadline = time.monotonic() + 3.0
        while True:
            o = self._pick_option(root, option)
            if o is not None:
                return o
            if self._enumerate_options(root):            # hay opciones pero ninguna es la buscada → NO_MATCH ya
                return None
            if time.monotonic() >= deadline:
                return None
            try:
                page.wait_for_timeout(150)
            except Exception:  # noqa: BLE001
                return None

    @staticmethod
    def _pick_dismiss(inp) -> None:
        """Escape: cierra el popup y devuelve el foco al combobox SIN commitear la opción resaltada (APG)."""
        try:
            inp.press("Escape")
        except Exception:  # noqa: BLE001
            pass

    def _pick_keyboard(self, inp, root, panel, option: str) -> bool:
        """Fallback APG: ArrowDown mueve ``aria-activedescendant`` SIN mover el foco DOM; releer la opción ACTIVA
        y, SOLO cuando == option, Enter. Jamás Enter a ciegas. True si eligió. ``root`` = Page o FrameLocator del paso
        (dónde resolver el id de la opción activa)."""
        want = _norm_echo(option)
        for _ in range(20):
            try:
                inp.press("ArrowDown")
            except Exception:  # noqa: BLE001
                return False
            active = self._pick_active_text(root, inp, panel)
            if active is not None and _norm_echo(active) == want:
                try:
                    inp.press("Enter")
                    return True
                except Exception:  # noqa: BLE001
                    return False
        return False

    @staticmethod
    def _pick_active_text(search_root, inp, panel):
        """Texto de la opción ACTIVA: por ``aria-activedescendant`` del input (APG: el foco DOM no se mueve), o por
        ``[aria-selected=true]``/``.active`` dentro del panel. ``search_root`` = Page o FrameLocator del paso (el id
        de la opción activa se resuelve DENTRO del documento del combobox)."""
        try:
            aid = inp.get_attribute("aria-activedescendant")
            if aid:
                loc = search_root.locator("#" + aid)
                if loc.count() > 0:
                    return loc.first.inner_text()
        except Exception:  # noqa: BLE001
            pass
        root = panel if panel is not None else search_root
        for sel in ('[role="option"][aria-selected="true"]', '[role="option"].active', '.active[role="option"]'):
            try:
                loc = root.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    return loc.first.inner_text()
            except Exception:  # noqa: BLE001
                continue
        return None

    @staticmethod
    def _option_locator(page):
        return page.locator('[role="option"], li[role="option"], [role="listbox"] li, .autocomplete-option')

    @staticmethod
    def _pick_option(page, text: str):
        """Locator de la opción cuyo texto coincide EXACTO (normalizado) con ``text``, o None. A nivel PÁGINA
        (los listbox se montan en <body>: portales MUI/Popper)."""
        want = _norm_echo(text)
        try:
            opts = RecipeRunner._option_locator(page)
            n = opts.count()
        except Exception:  # noqa: BLE001
            return None
        for j in range(min(n, 40)):
            o = opts.nth(j)
            try:
                if o.is_visible() and _norm_echo(o.inner_text()) == want:
                    return o
            except Exception:  # noqa: BLE001
                continue
        return None

    @staticmethod
    def _enumerate_options(page) -> list:
        """Textos de las opciones VISIBLES (datos para el error NO_MATCH → el self-heal elige de la lista)."""
        out: list = []
        try:
            opts = RecipeRunner._option_locator(page)
            for j in range(min(opts.count(), 15)):
                o = opts.nth(j)
                if o.is_visible():
                    out.append((o.inner_text() or "").strip())
        except Exception:  # noqa: BLE001
            pass
        return out

    def _apply_fill(self, loc, step: Step, vals: dict, *, seed: Optional[int] = None) -> None:
        """FILL CONSCIENTE DEL WIDGET. Playwright's ``fill`` chequea Editable → sobre un ``<select>`` o un
        campo ``readonly`` LANZA por timeout y quema el retry. Aquí sniffeamos el elemento y reencaminamos:

        - ``<select>``            → ``select_option`` (el autor puso FILL pero es un desplegable).
        - checkbox/radio/[role]   → ``set_checked`` (Playwright verifica el estado él mismo).
        - ``readonly`` (texto)    → error DIAGNÓSTICO (usa pick/calendario); NUNCA forzar ni tocar el DOM por JS.
        - ``date/time/range``     → fill directo (Playwright valida y lanza 'Malformed value' si no encaja).
        - ``mode='type'``         → limpiar + ``press_sequentially`` (máscaras/typeahead/debounce/editores).
        """
        val = render_template(step.value, vals) or ""
        info = _probe_widget(loc)
        kind = _widget_kind(info)
        if info and info.get("readonly") and kind in ("text", "special"):
            raise _StepError(f"campo readonly '{step.target or ''}': no se escribe directo "
                             f"(usa pick/calendario, o quita el readonly en la receta)")
        if kind == "select":
            RecipeRunner._apply_select(loc, val)      # escalera value→label (el autor puso FILL sobre un select)
        elif kind in ("checkbox", "radio"):
            loc.set_checked(_truthy(val))
        elif kind == "contenteditable":
            # Editores con MODELO (ProseMirror/Quill/Slate): el DOM no es la verdad; hay que teclear de VERDAD.
            loc.click()                               # foco + caret dentro del editor
            loc.press("ControlOrMeta+a")              # select-all portable
            loc.press("Delete")                       # clear explícito (no confiar en fill(''))
            if step.mode == "type":
                self._type_humanly(loc, val, seed)    # contenteditable-type: cadencia humana (opt-in), si no delay fijo
            else:
                loc.page.keyboard.insert_text(val)    # pipeline input real (CDP); los editores lo aceptan
        elif step.mode == "type":
            try:
                loc.fill("")                          # limpiar primero: evita ECO_CONCATENADO al reintentar
            except Exception:  # noqa: BLE001 — algunos widgets no aceptan fill('') → seguir tecleando igual
                pass
            self._type_humanly(loc, val, seed)        # texto plano mode=type: cadencia humana (opt-in), si no delay fijo
        else:
            loc.fill(val)

    @staticmethod
    def _vigia_nav(page, step: Step, marcos: bool = True) -> Optional[dict]:
        """CLICK/PRESS con ``nav=True``: desde ANTES de la acción anota si el marco principal pidió una navegación
        (petición de documento) o la confirmó (``framenavigated``). ``loc.click()`` solo espera las navegaciones que
        el navegador pide MIENTRAS dura la acción, y solo hasta confirmarlas: un envío con JS diferido (o un submit
        con la máquina cargada) vuelve antes de navegar, y la página de destino puede no haber cargado. None si el
        paso no es ``nav`` o la página no emite eventos (dobles de prueba): sin espera, como antes.

        Un CLICK/PRESS DENTRO de un iframe (``step.frame``; ``marcos`` = ``Config.wait_frame_navigation``) vigila
        además la navegación de ESE iframe (o de uno anidado en él) aunque no lleve ``nav``: ``click()`` no espera la
        navegación de un iframe, y la escalera leía su documento viejo (el dato quedaba en None con un servidor
        lento). Sin ``nav`` no hay gracia: solo se espera la navegación que el iframe pidió durante la acción."""
        en_marco = bool(marcos and step.frame)
        if not (step.nav or en_marco) or step.action not in (CLICK, PRESS):
            return None
        try:
            principal = page.main_frame
            vigia: dict = {"pedida": False, "hecha": False, "marco": None,
                           "gracia": _NAV_GRACIA_MS if step.nav else _NAV_GRACIA_MARCO_MS}
            dueno = None
            if en_marco:
                from .ladder import _frame_of
                dueno = _frame_of(page, step.frame, timeout=2000)    # None: cualquier iframe cuenta

            def acepta(f) -> bool:
                if f == principal:
                    return bool(step.nav)
                if not en_marco:
                    return False
                if dueno is None:
                    return True
                while f is not None:                                 # el iframe del paso o uno anidado en él
                    if f == dueno:
                        return True
                    f = f.parent_frame
                return False

            def pedido(req) -> None:
                try:
                    if req.is_navigation_request() and acepta(req.frame):
                        vigia["pedida"] = True
                        vigia["marco"] = vigia["marco"] or req.frame
                except Exception:  # noqa: BLE001 — petición sin marco (service worker): no es la navegación
                    pass

            def navego(frame) -> None:
                try:
                    if (frame == vigia["marco"]) if vigia["marco"] is not None else acepta(frame):
                        vigia["hecha"] = True
                        vigia["marco"] = vigia["marco"] or frame
                except Exception:  # noqa: BLE001
                    pass

            page.on("request", pedido)
            page.on("framenavigated", navego)
            vigia["acepta"] = acepta
            vigia["quitar"] = lambda: (page.remove_listener("request", pedido),
                                       page.remove_listener("framenavigated", navego))
            return vigia
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _esperar_nav(page, vigia: Optional[dict], *, solo_quitar: bool = False) -> None:
        """Tras la acción del :meth:`_vigia_nav`: si el marco principal no navegó todavía, espera a que lo haga (la
        gracia ``_NAV_GRACIA_MS`` si ni la pidió; el timeout de navegación si ya la pidió, o si la pide durante la
        gracia) y luego el ``domcontentloaded`` del documento nuevo. Sin navegación (una SPA que cambia el DOM, un
        clic sin efecto) o sin confirmación (descarga, 204) sigue sin error: deciden el ``expect`` y los pasos
        siguientes. ``solo_quitar``: la acción falló, solo se sueltan los oyentes. Un paso en un iframe sin ``nav``
        no tiene gracia: si el iframe no pidió navegar durante la acción, no espera nada."""
        if vigia is None:
            return
        try:
            if solo_quitar:
                return

            def es_objetivo(f) -> bool:
                return (f == vigia["marco"]) if vigia["marco"] is not None else vigia["acepta"](f)

            if not vigia["hecha"]:
                gracia = not vigia["pedida"]
                try:
                    page.wait_for_event("framenavigated", predicate=es_objetivo,
                                        timeout=vigia["gracia"] if gracia else None)
                except Exception:  # noqa: BLE001 — timeout (o página cerrada)
                    if not vigia["hecha"]:
                        if not (gracia and vigia["pedida"]):
                            return
                        page.wait_for_event("framenavigated", predicate=es_objetivo)   # el servidor tarda
            marco = vigia["marco"]
            (page if marco is None or marco == page.main_frame else marco).wait_for_load_state("domcontentloaded")
        except Exception:  # noqa: BLE001 — la espera nunca decide el paso: lo que siga verá la página que haya
            pass
        finally:
            try:
                vigia["quitar"]()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _vigia_xhr(page, step: Step) -> Optional[dict]:
        """CLICK/PRESS (``Config.wait_click_xhr``): desde ANTES de la acción anota los XHR/fetch que salen (de la página
        o de sus iframes). ``click()`` no espera las peticiones que el clic dispara: en una SPA la escalera leía el DOM
        antes de que llegara la respuesta y el dato quedaba en None (banco del agente, portal ``spa``: las recetas sin
        un ``wait`` explícito, 0 de 3). None si no es CLICK/PRESS o la página no emite eventos (dobles de prueba)."""
        if step.action not in (CLICK, PRESS):
            return None
        try:
            vx: dict = {"pend": {}, "vistas": 0, "ultima": time.monotonic()}

            def sale(req) -> None:
                try:
                    if req.resource_type in ("xhr", "fetch") and not req.is_navigation_request():
                        vx["pend"][id(req)] = req                  # la referencia mantiene estable el id
                        vx["vistas"] += 1
                except Exception:  # noqa: BLE001
                    pass

            def termina(req) -> None:
                if vx["pend"].pop(id(req), None) is not None:
                    vx["ultima"] = time.monotonic()

            page.on("request", sale)
            page.on("requestfinished", termina)
            page.on("requestfailed", termina)
            vx["quitar"] = lambda: (page.remove_listener("request", sale),
                                    page.remove_listener("requestfinished", termina),
                                    page.remove_listener("requestfailed", termina))
            return vx
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _esperar_xhr(page, vx: Optional[dict], *, solo_quitar: bool = False, navego: bool = False) -> None:
        """Tras la acción del :meth:`_vigia_xhr`: si no salió ninguna petición, espera la gracia ``_XHR_GRACIA_MS`` por
        si sale (un clic con ``setTimeout`` o debounce); si salieron, espera a que terminen todas y a que pasen
        ``_XHR_QUIETO_MS`` sin peticiones pendientes (el JS pinta la respuesta o encadena otra), con tope
        ``_XHR_TOPE_MS`` (un long-polling no termina nunca). Si el paso navegó (lo vio :meth:`_vigia_nav`) no espera:
        las peticiones del documento viejo ya no cuentan. Los eventos llegan mientras Playwright espera
        (``wait_for_timeout``), no con ``time.sleep``. La espera nunca decide el paso."""
        if vx is None:
            return
        try:
            if solo_quitar or navego:
                return
            t0 = time.monotonic()
            while time.monotonic() - t0 < _XHR_TOPE_MS / 1000:
                if not vx["pend"]:
                    ahora = time.monotonic()
                    if not vx["vistas"] and ahora - t0 >= _XHR_GRACIA_MS / 1000:
                        break
                    if vx["vistas"] and ahora - vx["ultima"] >= _XHR_QUIETO_MS / 1000:
                        break
                page.wait_for_timeout(25)
        except Exception:  # noqa: BLE001 — página cerrada o doble sin esperas: lo que siga verá la página que haya
            pass
        finally:
            try:
                vx["quitar"]()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _wait(page, wait_for: Optional[str]) -> None:
        if not wait_for:
            try:
                page.wait_for_load_state("networkidle")
            except Exception:  # noqa: BLE001 — networkidle puede colgar con polling; no es fatal
                pass
            return
        w = str(wait_for).strip()
        if w in ("networkidle", "load", "domcontentloaded"):
            page.wait_for_load_state(w)
        elif w.isdigit():
            page.wait_for_timeout(int(w))
        else:
            page.wait_for_selector(w)

    @staticmethod
    def _captcha_fill_only(recipe: Recipe, i: int, step: Step) -> bool:
        """¿El motor debe SOLO llenar el captcha (sin pulsar submit)? Sí si la receta ESCRIBE (el submit irreversible
        va por el ledger, nunca por el motor) o si un paso POSTERIOR envía (click/press/submit). Si no hay ningún
        paso que envíe después (captcha al final), el motor envía como siempre (ruta histórica). Un paso de LOGIN
        (i=-1, corre antes de los pasos y en la página de login) solo mira los login_steps posteriores."""
        if 0 <= i < len(recipe.steps) and recipe.steps[i] is step:
            if any(s.submit for s in recipe.steps):
                return True
            after = recipe.steps[i + 1:]
        else:
            idx = next((k for k, s in enumerate(recipe.login_steps) if s is step), None)
            if idx is None:                          # paso desconocido: lo seguro es no pulsar nada
                return True
            after = recipe.login_steps[idx + 1:]
        return any(s.submit or s.action in (CLICK, PRESS) for s in after)

    @staticmethod
    def _captcha_failed(cap: Optional[dict]) -> bool:
        """Captcha presente que NO quedó resuelto ni pendiente de envío ni descartado por no usarse."""
        c = cap or {}
        return bool(c) and not c.get("solved", True) and not c.get("pending") and not c.get("unused")

    @staticmethod
    def _captcha_unused(meta: dict, why: str) -> None:
        """El submit que iba a llevar el captcha no se pulsó (ya hecho / staging / cuarentena): el captcha llenado no
        se usó. No es un éxito del captcha: queda ``solved=False`` y ``unused=True`` (no bloquea un 'ya hecho')."""
        cap = meta.get("captcha")
        if cap and cap.get("pending"):
            cap.update(pending=False, unused=True, reason=f"no_usado:{why}")

    @staticmethod
    def _pending_still_there(page, answer: Optional[str]) -> Optional[bool]:
        """¿El input del captcha llenado sigue en la página con la misma respuesta? True = el paso no envió el
        formulario; False = la página cambió (se envió); None = no se pudo leer."""
        from .captcha.engine import PENDING_ATTR
        try:
            v = page.evaluate("() => { const e = document.querySelector('[" + PENDING_ATTR + "]');"
                              " return e ? String(e.value == null ? '' : e.value) : null; }")
        except Exception:  # noqa: BLE001 — p.ej. contexto destruido por la navegación del envío
            return None
        if v is None:
            return False
        if not isinstance(v, str):
            return None
        return v == (answer or "")

    def _settle_captcha(self, page, meta: dict, *, confirmed: bool = False, final: bool = False) -> None:
        """Tras el paso que envió un captcha PENDIENTE: ¿el portal lo aceptó? ``confirmed`` = el testigo de submit
        lo confirmó (manda). Si no, si el input llenado sigue igual el paso no envió (sigue pendiente; ``final`` →
        sin envío = no resuelto). Si la página cambió: captcha de texto todavía presente = rechazado (RN-02)."""
        cap = meta.get("captcha")
        if not cap or not cap.get("pending"):
            return
        if confirmed:
            cap.update(pending=False, solved=True, reason="aceptado:testigo")
            return
        try:
            page.wait_for_load_state("networkidle")
        except Exception:  # noqa: BLE001
            pass
        still = self._pending_still_there(page, cap.get("answer"))
        if still is True:
            if final:
                cap.update(pending=False, solved=False, reason="sin_envio")
            return
        try:
            from .captcha.detector import detect
            again = detect(page).is_text
        except Exception:  # noqa: BLE001
            again = None
        if again is False:
            cap.update(pending=False, solved=True, reason="aceptado")
        else:
            cap.update(pending=False, solved=False, reason="rechazado" if again else "no_verificable")

    def _solve_captcha(self, page, fill_only: bool = False, meta: Optional[dict] = None) -> dict:
        t = self.talos
        if fill_only:
            from .captcha.engine import accepts_kw
            if not accepts_kw(t.captcha.maybe_solve, "submit"):
                # Un motor que no sabe 'solo llenar' pulsaría el submit fuera del ledger: fail-closed, no se llama.
                return {"solved": False, "reason": "motor_sin_modo_llenado", "attempts": 0}
            cap = t.captcha.maybe_solve(page, None, submit=False)
        else:
            cap = t.captcha.maybe_solve(page, None)
        reason = str(cap.get("reason", ""))
        if reason.startswith("requiere_servicio:recaptcha") and getattr(t, "recaptcha_solver", None):
            rc = t.recaptcha_solver.solve(page)
            cap = {"solved": bool(rc.get("ok")), "reason": f"recaptcha:{rc.get('reason')}",
                   "attempts": rc.get("rounds", 0), "recaptcha": rc}
        if (getattr(getattr(t, "config", None), "human_handoff", None) and self._captcha_failed(cap)
                and not str(cap.get("reason", "")).startswith("sin_captcha")):
            cap = self._relevo_captcha(page, cap, meta)
        return cap

    def _relevo_bloqueo(self, page, recipe: Recipe, meta: Optional[dict]) -> bool:
        """RELEVO HUMANO ante ``blocked_when`` (opt-in doble: ``human_handoff`` y ``human_handoff_on_blocked``).
        Devuelve True solo si la persona lo despejó: ``blocked_when`` ya no está visible (RN-02: vencer, cancelar o
        seguir el bloqueo = False y la corrida falla como siempre). Apagado no toca nada."""
        cfg = getattr(self.talos, "config", None)
        if not (getattr(cfg, "human_handoff", None) and getattr(cfg, "human_handoff_on_blocked", False)):
            return False
        sel = recipe.blocked_when

        def _despejado(pg) -> bool:
            try:
                loc = pg.locator(sel)
                return not (loc.count() > 0 and loc.first.is_visible())
            except Exception:  # noqa: BLE001 — «no pude leer» no es «despejado»
                return False
        res = self.talos.handoff(page, reason="bloqueo del portal (blocked_when visible)", until=_despejado)
        if meta is not None:
            meta.setdefault("handoffs", []).append(res.as_meta())
        return bool(res.ok) and _despejado(page)

    def _relevo_captcha(self, page, cap: dict, meta: Optional[dict]) -> dict:
        """RELEVO HUMANO (opt-in, ``Config.human_handoff``): el captcha quedó sin resolver; antes de fallar se le pide a
        una persona que lo resuelva en el navegador de esta cuenta. Solo cuenta como resuelto si el detector ya no
        ve el desafío (RN-02); si vence o se cancela, el captcha sigue sin resolver y la corrida falla como siempre."""
        from .captcha.detector import detect
        res = self.talos.handoff(page, reason=f"captcha sin resolver ({cap.get('reason', '?')})",
                                 until=lambda pg: not detect(pg).present)
        if meta is not None:
            meta.setdefault("handoffs", []).append(res.as_meta())
        cap = dict(cap, handoff=res.as_meta())
        if res.ok:
            cap.update(solved=True, pending=False, reason="relevo_humano")
        return cap
