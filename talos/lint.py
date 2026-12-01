"""Lint ESTÁTICO de recetas de escritura (sin navegador) — ataja los peores fallos ANTES de correr.

El peor de todos: una receta con acciones mutantes pero SIN marcar ``submit=True`` convierte el ``dry_run`` en un
ENVÍO real (el dry-run solo salta lo marcado). Estos chequeos corren siempre en CI y en el arranque del runner.
Devuelve una lista de ``{level, msg}`` (level ∈ error|warning). Usa :func:`errors` para quedarte solo con los
bloqueantes.
"""
from __future__ import annotations

from .recipe import MUTATING_ACTIONS, PRESS, UPLOAD, WAIT, _TEMPLATE, Recipe


def lint_write_recipe(recipe: Recipe) -> list[dict]:
    """Analiza una receta de escritura y devuelve issues ``[{level, msg}]``."""
    issues: list[dict] = []

    def err(m: str) -> None:
        issues.append({"level": "error", "msg": m})

    def warn(m: str) -> None:
        issues.append({"level": "warning", "msg": m})

    steps = recipe.steps
    submits = [i for i, s in enumerate(steps) if s.submit]
    mutating = [i for i, s in enumerate(steps) if s.action in MUTATING_ACTIONS]

    # 1. Si la receta MUTA, debe haber un submit marcado (si no, el dry-run no protege nada → envío real).
    if mutating and not submits:
        err("hay acciones mutantes pero NINGÚN paso submit=True: el dry-run no protegería el envío")

    # 2. Nada mutante DESPUÉS del último submit (re-escribiría tras enviar).
    if submits:
        last = max(submits)
        after = [i for i in mutating if i > last and not steps[i].submit]
        if after:
            err(f"pasos mutantes DESPUÉS del submit (índices {after}): re-escriben tras enviar")

    # 3. at-most-once: el submit NO puede llevar on_fail=retry ni repeat (máquina de doble-envío).
    for i in submits:
        s = steps[i]
        if (s.on_fail or "").strip().lower().startswith("retry"):
            err(f"submit (paso {i}) con on_fail=retry: viola at-most-once (doble-envío)")
        if s.repeat:
            err(f"submit (paso {i}) con repeat: viola at-most-once (doble-envío)")

    # 4. Cada submit necesita un TESTIGO para confirmar/idempotencia (skip_when o submit_gate.expect_after).
    expect_after = (recipe.submit_gate or {}).get("expect_after")
    for i in submits:
        if not steps[i].skip_when and not expect_after:
            warn(f"submit (paso {i}) sin skip_when ni submit_gate.expect_after: sin testigo para confirmar "
                 f"→ todo envío quedaría AMBIGUO")

    # 5. PRESS Enter/Return sin submit=True: puede ENVIAR el form y saltarse el dry-run.
    for i, s in enumerate(steps):
        if s.action == PRESS and str(s.value or "").strip().lower() in ("enter", "return") and not s.submit:
            warn(f"PRESS Enter (paso {i}) sin submit=True: podría ENVIAR el form y saltarse el dry-run")

    # 6. Rutas de upload con {param} no declarados en recipe.params.
    declared = set(recipe.params) | {"query"}
    for i, s in enumerate(steps):
        if s.action == UPLOAD:
            for k in _TEMPLATE.findall(s.value or ""):
                if k not in declared:
                    warn(f"upload (paso {i}) usa {{{k}}} no declarado en recipe.params")

    # 7. Recomendados para escritura.
    if submits and not recipe.blocked_when:
        warn("receta de escritura sin blocked_when: un throttle/mantenimiento podría leerse como éxito")

    # 8. wait_for en un paso que no es WAIT: el runner lo ignora (solo lo respeta WAIT) → la receta no espera.
    for i, s in enumerate(steps):
        if s.wait_for and s.action != WAIT:
            warn(f"paso {i} ({s.action}) lleva wait_for={s.wait_for!r} pero el runner solo lo respeta en pasos "
                 f"WAIT: no esperará (usa un paso WAIT aparte)")

    return issues


def errors(issues: list[dict]) -> list[dict]:
    """Solo los issues bloqueantes (level=='error')."""
    return [i for i in issues if i.get("level") == "error"]
