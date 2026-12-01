"""Clasifica un RunResult de PRODUCCIÓN en una etiqueta de salud — sin gastar reputación de IP en un canario
en vivo (los portales ya tienen tráfico orgánico; clasifica lo que prod YA emite en
vez de martillar el portal con un canario).

Etiquetas (una sola, la más severa): BLOCKED (throttle/mantenimiento) · STRUCTURAL (selector murió / fallo
técnico) · DRIFT (selector vivo, dato equivocado) · ACCURACY (no confirma el query) · COST (cache rot: campos
cayendo a LLM/visión) · OK. Se apoya en el ``meta`` que el runner YA produce (contract/drift/selector_sources/
field_rungs) — cero infra nueva.
"""
from __future__ import annotations

BLOCKED = "BLOCKED"
STRUCTURAL = "STRUCTURAL"
DRIFT = "DRIFT"
ACCURACY = "ACCURACY"
COST = "COST"
OK = "OK"


def classify_result(result) -> str:
    """Etiqueta de salud de un RunResult (lectura). Prioridad: BLOCKED > DRIFT > STRUCTURAL > ACCURACY > COST > OK."""
    meta = getattr(result, "meta", {}) or {}
    contract = meta.get("contract", {}) or {}
    if contract.get("blocked"):
        return BLOCKED                                    # un bloqueo del portal ≠ "sin datos" (nunca leer vacío)
    if meta.get("drift"):
        return DRIFT                                      # el carril sombra vio otra cosa: selector vivo, dato malo
    srcs = list((meta.get("selector_sources", {}) or {}).values())
    if any(s == "healed" for s in srcs):
        return STRUCTURAL                                 # el self-heal se disparó → un selector murió (drift temprano)
    if not getattr(result, "ok", False):
        return ACCURACY if contract.get("unconfirmed") else STRUCTURAL
    rungs = list((meta.get("field_rungs", {}) or {}).values())
    # Un valor del LLM rechazado por el anclaje (``llm_rechazado:...``) también pagó la llamada.
    if rungs and sum(1 for r in rungs if r in ("llm", "vision", "ocr") or str(r).startswith("llm_")) > len(rungs) / 2:
        return COST                                       # >mitad de campos pagando LLM = cache rot (re-aprender selectores)
    return OK


def classify_batch(results) -> dict:
    """Cuenta las etiquetas de una lista de RunResults → resumen operativo por etiqueta."""
    out: dict = {}
    for r in results:
        if r is None:
            continue
        out[classify_result(r)] = out.get(classify_result(r), 0) + 1
    return out
