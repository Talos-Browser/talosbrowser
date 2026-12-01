"""Harness de EVALUACIÓN de LECTURA — Tier A.

Sirve una página CONGELADA (``page.route`` fulfill; TODO lo demás → abort = fail-closed, sin red) y corre la
ESCALERA REAL de extracción (:func:`talos.ladder.extract_fields`), puntuando con :mod:`talos.scoring`. Con
``model=None`` es DETERMINISTA (rungs 1-2) → gate de CI: cualquier caída de F1 es una regresión real. Es el punto
"sé que está en 96%": frozen fixtures + scoring determinista (web-poet + WebBench, del diseño investigado).

Follow-up (no en v1): capture/bless con fidelity-replay, baseline.json + CLI, lane recorded-LLM, Tier B (HAR).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Optional

from .recipe import Recipe
from .scoring import RecipeScore, aggregate, score_case


@dataclass
class GoldenCase:
    """Un caso golden: página congelada + resultado ESPERADO (bendecido a mano)."""
    name: str
    page_html: str
    expected: dict                       # {fields, tolerances, critical, ignore, groups, ...} (ver scoring)
    query: str = ""
    params: dict = dc_field(default_factory=dict)
    url: str = "https://frozen.local/"

    @classmethod
    def load(cls, case_dir: "str | Path") -> "GoldenCase":
        d = Path(case_dir)
        case = json.loads((d / "case.json").read_text(encoding="utf-8")) if (d / "case.json").exists() else {}
        expected = json.loads((d / "expected.json").read_text(encoding="utf-8"))
        html = (d / "page" / "result.html").read_text(encoding="utf-8")
        return cls(name=d.name, page_html=html, expected=expected, query=case.get("query", ""),
                   params=dict(case.get("params", {})), url=case.get("url", "https://frozen.local/"))


class GoldenStore:
    """Corpus de goldens en ``<root>/<recipe>/<case>/`` (case.json + expected.json + page/result.html)."""

    def __init__(self, root: "str | Path"):
        self.root = Path(root)

    def recipes(self) -> list:
        return sorted(p.name for p in self.root.iterdir() if p.is_dir()) if self.root.exists() else []

    def cases(self, recipe_name: str) -> list:
        rd = self.root / recipe_name
        if not rd.exists():
            return []
        return [GoldenCase.load(c) for c in sorted(rd.iterdir())
                if c.is_dir() and (c / "expected.json").exists()]


def eval_read(talos, recipe: Recipe, page_html: str, expected: dict, *,
              url: str = "https://frozen.local/", model: Optional[object] = None) -> tuple:
    """Puntúa la extracción de ``recipe`` sobre ``page_html`` congelada. Devuelve ``(CaseScore, values, provenance)``.
    ``model=None`` → escalera determinista (rungs 1-2), la lane del gate de CI. Requiere navegador real."""
    from .browser import TalosBrowser
    from .ladder import extract_fields

    def _serve(route):
        req = route.request
        try:
            is_doc = (req.url.rstrip("/") == url.rstrip("/")) or (getattr(req, "resource_type", "") == "document")
        except Exception:  # noqa: BLE001
            is_doc = True
        if is_doc:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=page_html)
        else:
            route.abort()                                # fail-closed: cero red (determinismo)

    with TalosBrowser(talos.config) as b:
        with b.context(service_workers="block") as ctx:
            page = ctx.new_page()
            page.route("**/*", _serve)
            page.goto(url)
            values, _sels, prov = extract_fields(
                page, recipe.fields, model,
                **({} if getattr(talos.config, "ground_llm", True) else {"ground_llm": False}),
                **({} if getattr(talos.config, "llm_compact_schema", True) else {"llm_compact_schema": False}),
                **({} if getattr(talos.config, "kv_ambiguous_none", True) else {"kv_ambiguous_none": False}),
                **({} if getattr(talos.config, "kv_short_keys_none", True) else {"kv_short_keys_none": False}))
    cs = score_case(expected.get("fields", {}), values, tolerances=expected.get("tolerances"),
                    critical=expected.get("critical", ()), ignore=expected.get("ignore", ()))
    return cs, values, prov


def eval_recipe(talos, recipe: Recipe, cases: list, *, model: Optional[object] = None) -> RecipeScore:
    """Puntúa TODOS los casos de una receta y agrega (micro/macro/exact-rate)."""
    scored = [eval_read(talos, recipe, c.page_html, c.expected, url=c.url, model=model)[0] for c in cases]
    return aggregate(scored)
