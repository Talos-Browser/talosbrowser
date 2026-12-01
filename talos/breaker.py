"""Circuit breaker POR PORTAL (bulkhead) para lotes de escritura.

Minimal (cut-list): N fallos SISTÉMICOS consecutivos en un portal → OPEN — se dejan de intentar los ítems de ESE
portal en el lote; los de OTROS portales siguen (bulkhead). SIN HALF_OPEN persistido: esto es para un LOTE, no un
servicio de larga vida. Clave: los fallos de DATO (cuarentena por gate/param — un lote de cédulas malas) NO cuentan;
solo los SISTÉMICOS (throttle/bloqueo del portal, ambigüedad, fallo técnico) abren el breaker. Así un lote de datos
malos no frena el portal, pero un portal caído sí se deja de martillar (protege la reputación de IP/cuenta).
"""
from __future__ import annotations


class CircuitBreaker:
    """N fallos SISTÉMICOS consecutivos por portal → OPEN. Un no-sistémico (éxito o dato) resetea la racha."""

    def __init__(self, threshold: int = 3):
        self.threshold = max(1, int(threshold))
        self._consec: dict = {}
        self._open: set = set()

    def is_open(self, portal: str) -> bool:
        return portal in self._open

    def record(self, portal: str, *, systemic: bool) -> None:
        if systemic:
            self._consec[portal] = self._consec.get(portal, 0) + 1
            if self._consec[portal] >= self.threshold:
                self._open.add(portal)
        else:
            self._consec[portal] = 0

    def opened(self) -> set:
        return set(self._open)


def is_systemic_failure(result) -> bool:
    """¿El fallo de un RunResult es SISTÉMICO (portal/infra → cuenta para el breaker) o de DATO (cuarentena por
    gate/param del ítem → NO cuenta)? committed/already_done/staged = no fallo. ambiguo = sistémico. cuarentena
    por bloqueo del portal = sistémico; por dato = no. Fallo técnico (no ok, no cuarentena) = sistémico."""
    if getattr(result, "ambiguous", False):
        return True
    meta = getattr(result, "meta", {}) or {}
    if meta.get("submit_outcome") in ("committed", "already_done", "staged"):
        return False
    if getattr(result, "quarantined", False):
        gate = meta.get("gate", {}) or {}
        if gate.get("checks", {}).get("blocked"):
            return True
        err = (getattr(result, "error", "") or "").lower()
        return "blocked" in err or "throttle" in err or "bloquead" in err
    # No-ok, no-cuarentena, no-ambiguo. Cuando el runner marcó el resultado como LECTURA (``write_recipe`` presente
    # y False), un no-ok sin señal de bloqueo suele ser 'registro vacío / sin datos' = fallo de DATO, NO sistémico:
    # N lecturas vacías consecutivas NO deben abrir el breaker y abandonar el resto del crawl (el bloqueo/throttle
    # real ya se detectó arriba). Solo cuenta como sistémico si hay señal de bloqueo/throttle/captcha en el error.
    if "write_recipe" in meta and not meta["write_recipe"]:
        err = (getattr(result, "error", "") or "").lower()
        return "blocked" in err or "throttle" in err or "bloquead" in err or "captcha" in err
    # ESCRITURA, o resultado sin clasificar → fallo técnico = sistémico (comportamiento/contrato previo).
    return not getattr(result, "ok", False)
