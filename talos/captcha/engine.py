from __future__ import annotations

from typing import Callable, Optional, Sequence

from playwright.sync_api import Page

from .detector import detect
from .solvers import CaptchaSolver, respuesta_valida

# Estado VISIBLE del formulario que el usuario/la receta llenó, SIN el input del captcha (marcado por detect()).
# Sirve para probar que una recarga NO cambió la consulta antes de enviarla. Devuelve valores que pueden
# ser datos personales: se comparan en memoria y JAMÁS se registran ni viajan en el resultado.
_FORM_STATE_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const SKIP = /^(hidden|submit|button|image|reset|file)$/i;
  const out = [];
  for (const el of document.querySelectorAll('input, select, textarea')) {
    if (el.getAttribute('data-talos') === 'input') continue;
    if (el.tagName === 'INPUT' && SKIP.test(el.type || 'text')) continue;
    if (!vis(el)) continue;
    const t = (el.type || '').toLowerCase();
    const v = (t === 'checkbox' || t === 'radio') ? String(el.checked) : String(el.value == null ? '' : el.value);
    out.push([el.tagName.toLowerCase(), t, el.name || '', el.id || '', v]);
  }
  return out;
}
"""

# Marca el input del captcha recién llenado (modo submit=False): el runner lo usa para saber si el paso de la receta
# que vino después ENVIÓ el formulario (el elemento desaparece o cambia) o no (sigue ahí con la misma respuesta).
PENDING_ATTR = "data-talos-pending"
_MARK_PENDING_JS = ("() => { const e = document.querySelector('[data-talos=\"input\"]');"
                    " if (e) e.setAttribute('" + PENDING_ATTR + "', '1'); return !!e; }")


def accepts_kw(fn: Callable, name: str) -> bool:
    """¿``fn`` acepta el argumento por nombre ``name``? (motores de captcha de terceros con la firma vieja)."""
    import inspect
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def form_state(page: Page) -> Optional[list]:
    """Estado visible del formulario (sin el input del captcha) o ``None`` si no se pudo leer."""
    try:
        st = page.evaluate(_FORM_STATE_JS)
    except Exception:  # noqa: BLE001
        return None
    return [list(x) for x in st] if isinstance(st, list) else None


class CaptchaEngine:
    """La 'escalera': detecta el captcha y prueba cada solver en orden hasta
    resolverlo y validar el envío. Reintenta refrescando el captcha (un solver
    al 85% sube a ~99.9% con 4 intentos).

    Dos modos (``maybe_solve(..., submit=...)``):

    - ``submit=True`` (ruta Source, por defecto): el motor ES quien envía — llena, pulsa el submit que detectó y
      valida. Si tiene que recargar para pedir otro captcha, la recarga puede borrar la consulta: con ``refill`` la
      vuelve a llenar (``Source.navigate``) y, en todo caso, ANTES de cada envío comprueba que el formulario (sin el
      captcha) es el mismo que dejó el llamador. Si no lo es, NO envía y devuelve ``consulta_perdida`` (nunca se envía, ni se da por buena, una consulta distinta de la pedida).
    - ``submit=False`` (runner de recetas, cuando un paso de la receta envía): solo deja el captcha LISTO (llenado),
      sin pulsar nada ni recargar. Devuelve ``pending=True``: el envío lo hace el paso de la receta (por el
      ``SubmitLedger`` si es ``submit=True``) y el runner verifica después si el portal lo aceptó.
    """

    def __init__(self, solvers: Sequence[CaptchaSolver], max_attempts: int = 4):
        self.solvers = list(solvers)
        self.max_attempts = max_attempts

    def maybe_solve(self, page: Page,
                    success: Optional[Callable[[Page], bool]] = None, *,
                    submit: bool = True,
                    refill: Optional[Callable[[Page], None]] = None) -> dict:
        info = detect(page)
        if not info.present:
            return {"solved": True, "reason": "sin_captcha", "attempts": 0}
        if not info.is_text:
            return {"solved": False, "reason": f"requiere_servicio:{info.kind}", "attempts": 0}

        applicable = [s for s in self.solvers if s.handles("texto")]
        if not applicable:
            return {"solved": False, "reason": "sin_solver", "attempts": 0}

        if not submit:
            return self._fill_only(page, info, applicable)

        baseline = form_state(page)      # la consulta tal como la dejó el llamador (antes de tocar nada)
        attempts = 0
        tier = 0
        while attempts < self.max_attempts:
            attempts += 1
            info = detect(page)  # re-marca elementos (el DOM pudo recargarse)
            if not info.present:
                # Tras una recarga fallida «ya no hay captcha» puede ser una página rota o vacía: si el llamador dio su
                # prueba de éxito, esa manda (RN-02: no resuelto no es éxito).
                if attempts > 1 and success is not None and not success(page):
                    return {"solved": False, "reason": "sin_captcha_sin_exito", "attempts": attempts - 1}
                return {"solved": True, "reason": "resuelto", "attempts": attempts}
            if not info.is_text:
                return {"solved": False, "reason": f"requiere_servicio:{info.kind}",
                        "attempts": attempts}
            # Tras una recarga (intento >= 2) el formulario debe seguir siendo el de la consulta pedida. Si no se
            # puede leer o cambió (la recarga lo vació y no hubo refill, o el refill no lo dejó igual), NO se envía.
            if attempts > 1 and (baseline is None or form_state(page) != baseline):
                return {"solved": False, "reason": "consulta_perdida", "attempts": attempts - 1}

            img = page.locator('[data-talos="img"]').screenshot()
            # Escalada: un peldaño por intento; al llegar al mejor solver, se queda
            # en él y reintenta refrescando el captcha. Así OCR (barato) va primero
            # pero, si su respuesta es rechazada, el modelo de visión SÍ entra.
            solver = applicable[min(tier, len(applicable) - 1)]
            tier += 1
            answer = respuesta_valida(solver.solve(img, info.kind))     # vacía, absurda o con basura = sin respuesta
            if not answer:
                self._refresh(page, refill)
                continue

            page.fill('[data-talos="input"]', answer)
            if info.has_submit:
                page.click('[data-talos="submit"]')
            page.wait_for_load_state("networkidle")

            # Sin prueba del llamador, éxito = ya no queda NINGÚN captcha (un reCAPTCHA que apareció no es «resuelto»).
            ok = success(page) if success else not detect(page).present
            if ok:
                return {"solved": True, "reason": "ok", "attempts": attempts,
                        "answer": answer, "solver": solver.name}
            self._refresh(page, refill)

        return {"solved": False, "reason": "agotados_intentos", "attempts": attempts}

    def _fill_only(self, page: Page, info, applicable: list) -> dict:
        """Modo ``submit=False``: llena el captcha y lo deja listo. Sin click, sin recarga (una recarga borraría lo que
        la receta ya llenó). Si un solver no da respuesta, pasa al siguiente sobre la MISMA imagen."""
        if not info.has_input:
            return {"solved": False, "reason": "sin_input", "attempts": 0}
        img = page.locator('[data-talos="img"]').screenshot()
        attempts = 0
        for solver in applicable[:max(1, self.max_attempts)]:
            attempts += 1
            answer = respuesta_valida(solver.solve(img, info.kind))
            if not answer:
                continue
            page.fill('[data-talos="input"]', answer)
            try:
                page.evaluate(_MARK_PENDING_JS)
            except Exception:  # noqa: BLE001 — sin marca, el runner verifica por detect() tras el envío
                pass
            return {"solved": False, "pending": True, "reason": "pendiente_envio", "attempts": attempts,
                    "answer": answer, "solver": solver.name}
        return {"solved": False, "reason": "sin_respuesta", "attempts": attempts}

    @staticmethod
    def _refresh(page: Page, refill: Optional[Callable[[Page], None]] = None) -> None:
        """Pide otro captcha. Con ``refill`` (ruta Source) se vuelve a navegar y llenar la consulta en vez de un
        ``reload`` ciego (que borraba la consulta). Un fallo del refill se propaga: sin consulta no se envía."""
        if refill is not None:
            refill(page)
            try:
                page.wait_for_load_state("networkidle")
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            page.reload()
            page.wait_for_load_state("networkidle")
        except Exception:
            pass
