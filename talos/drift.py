"""Detección de DRIFT — el fallo que NADIE del SOTA OSS atrapa: el selector sigue vivo pero devuelve el dato
EQUIVOCADO (el portal reordenó la tabla, el td cacheado ahora trae la fecha en vez del estado, o peor, el
estado de OTRO ciudadano). El self-heal solo reacciona cuando el selector MUERE; esto reacciona cuando MIENTE.

Mecanismo (carril en SOMBRA, muestreado por el runner): además de leer por el selector cacheado (primario),
en un % de corridas se re-extrae de forma INDEPENDIENTE (tabla/LLM, ignorando el selector) y se comparan campo
a campo. El desacuerdo entre dos extractores independientes es una señal de calidad medible (Evaporate) y su
aparición es el detector de drift más sensible que existe.

El comparador es DETERMINISTA y estrecho (normaliza espacios/mayúsculas; NO usa un juez LLM) — por eso funciona
sobre vocabularios controlados como el de un veredicto de antecedentes. Ignora los campos que varían por
consulta legítimamente (nº de certificado, fecha de generación).
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Optional


def _norm(v: Any) -> Any:
    """Normaliza un valor para comparar: espacios colapsados + minúsculas. Listas elemento a elemento."""
    if v is None:
        return None
    if isinstance(v, list):
        return [_norm(x) for x in v]
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    return re.sub(r"\s+", " ", str(v)).strip().lower()


def compare(primary: dict, shadow: dict, *, fields: Optional[Iterable[str]] = None,
            ignore: Iterable[str] = ()) -> List[dict]:
    """Compara dos extracciones campo a campo. Devuelve las DISCREPANCIAS ``[{field, primary, shadow}]``.

    Solo cuenta como drift cuando la SOMBRA vio un valor (``shadow[campo]`` no es None) y difiere del primario:
    - primario=valor A, sombra=valor B distinto → el selector trae OTRA cosa (celda/persona equivocada).
    - primario=None, sombra=valor        → el selector debería haber hallado el dato y no lo hizo.
    Si la sombra NO vio el campo (None), NO es evidencia de drift (pudo no llegar a ese peldaño) → se omite.

    ``ignore``: campos que varían por consulta y NO deben disparar (numero_certificado, fecha_generacion…).
    """
    names = list(fields) if fields is not None else sorted(set(primary) | set(shadow))
    ign = set(ignore)
    out: List[dict] = []
    for name in names:
        if name in ign:
            continue
        p, s = primary.get(name), shadow.get(name)
        if s is None:
            continue
        if _norm(p) != _norm(s):
            out.append({"field": name, "primary": p, "shadow": s})
    return out
