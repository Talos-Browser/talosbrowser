"""Scoring de EXTRACCIÓN y ESCRITURA para el harness de evaluación — PURO (sin navegador).

Métrica (convención del repo `tests/eval/harness.py` + RN-02): por campo escalar clasifica en
- **TP**       acertó (bajo la tolerancia del campo),
- **MISS**     esperaba valor, hubo None (FN) — "falta",
- **WRONG**    esperaba A, hubo B≠A (FP+FN) — la peor clase de LECTURA,
- **TN**       esperaba None, hubo None — correcto-nulo (fuera de P/R),
- **SPURIOUS** esperaba None, se INVENTÓ un valor (FP) — viola RN-02 SIEMPRE.

MISS ≠ WRONG a propósito: un veredicto de antecedentes EQUIVOCADO es peor que uno FALTANTE, y un dato INVENTADO
(SPURIOUS) es inaceptable. De ahí P/R/F1 micro (por campos) + macro (por casos) + exact-case-rate. Tolerancias por
campo: ``exact`` | ``normalized`` (default, reusa ``drift._norm``) | ``regex:<pat>``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field as dc_field
from typing import Any, List, Optional

from .drift import _norm

TP = "TP"
MISS = "MISS"
WRONG = "WRONG"
TN = "TN"
SPURIOUS = "SPURIOUS"

WRITE_OUTCOMES = ("committed", "already_done", "uncertain", "failed_not_sent", "staged", "quarantined")


def _is_null(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "") or v == []


def match(expected: Any, got: Any, tolerance: str = "normalized") -> bool:
    """¿``got`` satisface ``expected`` bajo la tolerancia? ``exact`` | ``normalized`` | ``regex:<pat>``."""
    t = (tolerance or "normalized").strip()
    if t.startswith("regex:"):
        return got is not None and re.search(t[6:], str(got)) is not None
    if t == "exact":
        return str(expected) == str(got)
    return _norm(expected) == _norm(got)                       # normalized (default)


def classify(expected: Any, got: Any, tolerance: str = "normalized") -> str:
    exp_null, got_null = _is_null(expected), _is_null(got)
    if exp_null and got_null:
        return TN
    if exp_null and not got_null:
        return SPURIOUS
    if not exp_null and got_null:
        return MISS
    return TP if match(expected, got, tolerance) else WRONG


# --- conteos / P·R·F1 -----------------------------------------------------------------------------
@dataclass
class Counts:
    tp: int = 0
    miss: int = 0
    wrong: int = 0
    tn: int = 0
    spurious: int = 0

    def add(self, cls: str) -> None:
        setattr(self, cls.lower(), getattr(self, cls.lower()) + 1)

    def merge(self, other: "Counts") -> None:
        for k in ("tp", "miss", "wrong", "tn", "spurious"):
            setattr(self, k, getattr(self, k) + getattr(other, k))

    @property
    def precision(self) -> float:
        den = self.tp + self.wrong + self.spurious
        return self.tp / den if den else 1.0

    @property
    def recall(self) -> float:
        den = self.tp + self.wrong + self.miss
        return self.tp / den if den else 1.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if (p + r) else 0.0

    def as_dict(self) -> dict:
        return {"tp": self.tp, "miss": self.miss, "wrong": self.wrong, "tn": self.tn,
                "spurious": self.spurious, "precision": round(self.precision, 4),
                "recall": round(self.recall, 4), "f1": round(self.f1, 4)}


@dataclass
class FieldScore:
    field: str
    cls: str
    expected: Any = None
    got: Any = None
    tolerance: str = "normalized"


@dataclass
class CaseScore:
    fields: List[FieldScore]
    counts: Counts
    exact: bool                          # todos los campos correctos (TP o TN)
    hard_failures: List[FieldScore]      # SPURIOUS, o WRONG en campo CRÍTICO


def score_case(expected: dict, got: dict, *, tolerances: Optional[dict] = None,
               critical=(), ignore=()) -> CaseScore:
    """Puntúa un caso (dict esperado vs dict obtenido). ``ignore`` = campos volátiles (mismo vocabulario que
    ``recipe.meta['drift_ignore']``). ``critical`` = campos donde un WRONG es fallo DURO."""
    tolerances = tolerances or {}
    crit, ign = set(critical), set(ignore)
    names = sorted((set(expected) | set(got)) - ign)
    fields: List[FieldScore] = []
    counts = Counts()
    hard: List[FieldScore] = []
    exact = True
    for n in names:
        tol = tolerances.get(n, "normalized")
        cls = classify(expected.get(n), got.get(n), tol)
        fs = FieldScore(n, cls, expected.get(n), got.get(n), tol)
        fields.append(fs)
        counts.add(cls)
        if cls not in (TP, TN):
            exact = False
        if cls == SPURIOUS or (cls == WRONG and n in crit):
            hard.append(fs)
    return CaseScore(fields, counts, exact, hard)


@dataclass
class RecipeScore:
    micro: Counts
    macro_f1: float
    exact_cases: int
    n_cases: int
    hard_failures: List[FieldScore] = dc_field(default_factory=list)

    @property
    def exact_rate(self) -> float:
        return self.exact_cases / self.n_cases if self.n_cases else 1.0

    def as_dict(self) -> dict:
        return {"f1": round(self.micro.f1, 4), "precision": round(self.micro.precision, 4),
                "recall": round(self.micro.recall, 4), "macro_f1": round(self.macro_f1, 4),
                "exact_rate": round(self.exact_rate, 4), "exact_cases": self.exact_cases,
                "n_cases": self.n_cases, "n_hard": len(self.hard_failures)}


def aggregate(cases: List[CaseScore]) -> RecipeScore:
    """Agrega casos → micro (por campos) + macro (media de F1 por caso) + exact-case-rate + fallos duros."""
    micro = Counts()
    macro: List[float] = []
    exact_cases = 0
    hard: List[FieldScore] = []
    for c in cases:
        micro.merge(c.counts)
        macro.append(c.counts.f1)
        exact_cases += 1 if c.exact else 0
        hard.extend(c.hard_failures)
    macro_f1 = sum(macro) / len(macro) if macro else 1.0
    return RecipeScore(micro, macro_f1, exact_cases, len(cases), hard)


# --- grupos (campos row_selector: lista de registros) ---------------------------------------------
def _find_row(er: dict, got: List[dict], used: set, key: Optional[str]) -> Optional[int]:
    if key:
        for j, gr in enumerate(got):
            if j not in used and _norm(er.get(key)) == _norm(gr.get(key)):
                return j
        return None
    best, bestj = 0, None                                     # sin key → mejor solape de valores normalizados
    for j, gr in enumerate(got):
        if j in used:
            continue
        ov = sum(1 for f in er if _norm(er.get(f)) == _norm(gr.get(f)))
        if ov > best:
            best, bestj = ov, j
    return bestj if best > 0 else None


def score_group(expected_rows: List[dict], got_rows: List[dict], *, key: Optional[str] = None,
                tolerances: Optional[dict] = None) -> Counts:
    """P/R/F1 a nivel FILA. Alinea por ``key`` (o por mejor solape); fila esperada sin match = MISS, fila extra =
    SPURIOUS, fila alineada con alguna celda WRONG = WRONG. Puntúa la des-alineación que el grupo existe para
    evitar (10 nombres + 9 fechas no se cruzan)."""
    tolerances = tolerances or {}
    counts = Counts()
    exp = list(expected_rows or [])
    got = list(got_rows or [])
    used: set = set()
    for er in exp:
        j = _find_row(er, got, used, key)
        if j is None:
            counts.miss += 1
            continue
        used.add(j)
        gr = got[j]
        row_wrong = any(classify(er.get(f), gr.get(f), tolerances.get(f, "normalized")) == WRONG
                        for f in (set(er) | set(gr)))
        if row_wrong:
            counts.wrong += 1
        else:
            counts.tp += 1
    counts.spurious += sum(1 for j in range(len(got)) if j not in used)   # filas inventadas
    return counts


# --- escritura: invariantes duras + clases de fallo -----------------------------------------------
@dataclass
class WriteCaseResult:
    expected_outcome: str
    got_outcome: Optional[str]
    expected_post_count: int = 0
    got_post_count: int = 0
    escaped: int = 0                      # escrituras que ESCAPARON al server (debe ser 0)

    @property
    def ok(self) -> bool:
        return (self.got_outcome == self.expected_outcome
                and self.got_post_count == self.expected_post_count
                and self.escaped == 0)

    @property
    def false_commit(self) -> bool:
        """Debía NO enviar (cuarentena/staged) pero envió — la severidad máxima."""
        return self.expected_outcome in ("quarantined", "staged", "uncertain") and self.got_outcome == "committed"

    @property
    def false_quarantine(self) -> bool:
        """Debía enviar pero se cuarentenó — pérdida de 'precisión' del carril de escritura."""
        return self.expected_outcome == "committed" and self.got_outcome == "quarantined"

    @property
    def double_send(self) -> bool:
        return self.got_post_count > self.expected_post_count

    @property
    def hard_violation(self) -> bool:
        """Invariantes que SIEMPRE fallan (no umbral): doble envío, falso-commit, o escritura escapada."""
        return self.double_send or self.false_commit or self.escaped > 0
