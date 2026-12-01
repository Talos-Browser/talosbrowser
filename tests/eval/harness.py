"""Harness de medición del techo de captcha — métricas + métodos comparables. OFFLINE.

Compara sobre grillas etiquetadas los métodos de PERCEPCIÓN:
  * ``DetectorOnly``       — YOLOX + classmap + gridmark (0 tokens). Barrible por (conf, ioa) → sweep.
  * ``YoloHybridParity``   — el CAMINO DE PRODUCCIÓN EXACTO: ``RecaptchaV2Solver._detect_cells`` (mide
                             lo que se ENVÍA; None ⇒ delega en Qwen). Decisión de integración #3.
  * ``QwenSoM`` / ``PerTile`` — solo si RUN_VISION_EVAL=1 y hay FIREWORKS_API_KEY (gastan tokens).

Contrato de un método: ``predict(fx) -> Pred`` con ``cells:set[int]|None`` (None = delegó),
``calls:int`` (llamadas a Qwen) y ``wall_s:float`` (percepción; cota inferior, excluye screenshot/click).

Métricas (la correcta, no la cómoda): por celda P/R/F1 micro-agregado; por grilla EXACT-MATCH (lo que
reCAPTCHA exige en estático) = métrica principal. Dinámico se puntúa por recall-por-celda (guardia de
precisión) — exact-match no aplica (es iterativo).
"""
from __future__ import annotations

import io
import time
from dataclasses import dataclass, field
from pathlib import Path

_FIX = Path(__file__).resolve().parents[1] / "fixtures" / "recaptcha"


# --------------------------------------------------------------------------- #
# Métricas
# --------------------------------------------------------------------------- #
def prec_rec_f1(pred: set[int], truth: set[int]) -> tuple[float, float, float, bool]:
    """(precision, recall, f1, exact-match) de un conjunto de celdas contra la verdad."""
    tp = len(pred & truth)
    fp = len(pred - truth)
    fn = len(truth - pred)
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    return precision, recall, f1, (pred == truth)


@dataclass
class Agg:
    """Acumulador micro-agregado por celda + exact-match por grilla."""
    tp: int = 0
    fp: int = 0
    fn: int = 0
    exact: int = 0
    grids: int = 0
    calls: int = 0
    wall_s: float = 0.0

    def add(self, pred: set[int], truth: set[int], *, calls: int = 0, wall_s: float = 0.0) -> None:
        self.tp += len(pred & truth)
        self.fp += len(pred - truth)
        self.fn += len(truth - pred)
        self.exact += int(pred == truth)
        self.grids += 1
        self.calls += calls
        self.wall_s += wall_s

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if (self.tp + self.fp) else 1.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if (self.tp + self.fn) else 1.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return (2 * p * r / (p + r)) if (p + r) else 0.0

    @property
    def exact_rate(self) -> float:
        return self.exact / self.grids if self.grids else 0.0


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@dataclass
class Fixture:
    file: str
    word: str
    rows: int
    cols: int
    dynamic: bool
    truth: set[int]
    ref_file: str | None = None
    png: bytes = field(default=b"", repr=False)
    instr: str = ""

    @property
    def n(self) -> int:
        return self.rows * self.cols


def load_fixtures(labels_path: Path | None = None, *, solo_etiquetados: bool = True) -> list[Fixture]:
    """Carga labels.json de ``fixtures/recaptcha`` (o COCO-synth). Salta placeholders sin verdad."""
    import json
    labels_path = labels_path or (_FIX / "labels.json")
    base = labels_path.parent
    out: list[Fixture] = []
    for lab in json.loads(labels_path.read_text(encoding="utf-8")):
        truth = set(lab.get("positive_cells", []))
        if solo_etiquetados and not truth:
            continue
        png_path = base / lab["file"]
        png = png_path.read_bytes() if png_path.exists() else b""
        word = lab["word"]
        out.append(Fixture(
            file=lab["file"], word=word, rows=lab["rows"], cols=lab["cols"],
            dynamic=bool(lab.get("dynamic")), truth=truth, ref_file=lab.get("ref_file"),
            png=png, instr=lab.get("instr") or f"Selecciona todas las imágenes con {word}",
        ))
    return out


# --------------------------------------------------------------------------- #
# Métodos
# --------------------------------------------------------------------------- #
@dataclass
class Pred:
    cells: set[int] | None   # None = el método DELEGÓ (no aplica) → cae a Qwen aguas arriba
    calls: int = 0
    wall_s: float = 0.0


class DetectorOnly:
    """YOLOX + classmap + gridmark, con (conf, ioa) EXPLÍCITOS — la primitiva del sweep. 0 tokens."""

    name = "detector-only"

    def __init__(self, detector, *, conf: float, ioa: float):
        self.detector = detector
        self.conf = conf
        self.ioa = ioa

    def cells_for(self, fx: Fixture) -> set[int] | None:
        from talos.captcha import classmap, gridmark
        ids = classmap.classes_for_instruction(fx.instr)
        if not ids:
            return None
        res = self.detector.detect(fx.png, ids)
        boxes = [b for b in res.boxes if b[4] >= self.conf and b[5] in ids]
        if not boxes:
            return None
        return gridmark.cells_for_boxes(boxes, res.width, res.height, fx.rows, fx.cols, self.ioa)

    def predict(self, fx: Fixture) -> Pred:
        t0 = time.monotonic()
        cells = self.cells_for(fx)
        return Pred(cells=cells, calls=0, wall_s=time.monotonic() - t0)


class YoloHybridParity:
    """El CAMINO DE PRODUCCIÓN EXACTO: ``RecaptchaV2Solver._detect_cells`` (paridad medido↔enviado).

    Mide con los MISMOS umbrales por defecto del solver (los que fija el sweep). None ⇒ el solver
    habría delegado en Qwen. 0 tokens (no toca el modelo). Decisión de integración #3.
    """

    name = "yolo-hybrid(parity)"

    def __init__(self, detector, **solver_kw):
        from talos.captcha.recaptcha import RecaptchaV2Solver

        class _NoModel:
            pass

        self.solver = RecaptchaV2Solver(_NoModel(), detector=detector, **solver_kw)

    def predict(self, fx: Fixture) -> Pred:
        t0 = time.monotonic()
        cells = self.solver._detect_cells(fx.png, fx.instr, fx.rows, fx.cols)
        return Pred(cells=cells, calls=0, wall_s=time.monotonic() - t0)


class QwenSoM:
    """Set-of-Mark con Qwen (voto). GASTA TOKENS — solo bajo RUN_VISION_EVAL con FIREWORKS_API_KEY."""

    name = "qwen-som"

    def __init__(self, model, *, vote_k: int = 3):
        from talos.captcha.recaptcha import RecaptchaV2Solver
        self.model = model
        self.solver = RecaptchaV2Solver(model, vote_k=vote_k, use_detector=False)
        self.vote_k = vote_k

    def predict(self, fx: Fixture) -> Pred:
        from talos.captcha import gridmark
        marked = gridmark.mark_grid(fx.png, fx.rows, fx.cols)
        composed = marked
        if fx.dynamic and fx.ref_file and (_FIX / fx.ref_file).exists():
            composed = gridmark.compose_with_reference(marked, (_FIX / fx.ref_file).read_bytes())
        k = 1 if fx.dynamic else self.vote_k
        reasoning = "none"
        t0 = time.monotonic()
        cells = self.solver._classify(composed, fx.word, fx.rows, fx.cols, fx.dynamic,
                                      k=k, temperature=0.35, reasoning=reasoning)
        return Pred(cells=cells, calls=k, wall_s=time.monotonic() - t0)


class YoloReplaceElseQwen:
    """FUSIÓN 'replace': el detector si disparó (clase cubierta + cajas), si NO → Qwen SoM.

    Es el camino de PRODUCCIÓN completo (parity + fallback ejecutado). Mide el efecto REAL desplegado.
    GASTA TOKENS solo cuando el detector delega. Addressing A1/P1: comparar contra Qwen-only y unión.
    """

    name = "yolo-replace-else-qwen"

    def __init__(self, detector, model, **solver_kw):
        self.parity = YoloHybridParity(detector, **solver_kw)
        self.qwen = QwenSoM(model)

    def predict(self, fx: Fixture) -> Pred:
        p = self.parity.predict(fx)
        if p.cells is not None:
            return p                        # el detector resolvió (0 tokens)
        q = self.qwen.predict(fx)           # delegó → Qwen (tokens)
        return Pred(cells=q.cells, calls=q.calls, wall_s=p.wall_s + q.wall_s)


class YoloUnionQwen:
    """FUSIÓN 'union': det ∪ Qwen. Sube recall (nunca por debajo de cada uno) a COSTO de precisión.

    Útil SOLO para ver si la unión bate al exact-match del replace en COCO-synth (normalmente NO, por
    los FP). GASTA TOKENS (siempre corre Qwen). Sirve para NO desplegar una regresión (A1)."""

    name = "yolo-union-qwen"

    def __init__(self, detector, model, *, conf: float = 0.30, ioa: float = 0.06):
        self.det = DetectorOnly(detector, conf=conf, ioa=ioa)
        self.qwen = QwenSoM(model)

    def predict(self, fx: Fixture) -> Pred:
        d = self.det.cells_for(fx) or set()
        q = self.qwen.predict(fx)
        return Pred(cells=d | (q.cells or set()), calls=q.calls, wall_s=q.wall_s)


class PerTile:
    """Clasificador por-celda histórico (una llamada por casilla). GASTA TOKENS (N por grilla)."""

    name = "per-tile"

    def __init__(self, model):
        from talos.captcha.recaptcha import RecaptchaV2Solver
        self.solver = RecaptchaV2Solver(model, use_detector=False)

    def predict(self, fx: Fixture) -> Pred:
        from PIL import Image

        from talos.captcha import gridmark
        img = Image.open(io.BytesIO(fx.png)).convert("RGB")
        boxes = gridmark.cell_boxes(img.width, img.height, fx.rows, fx.cols)
        instr = fx.instr
        cells: set[int] = set()
        t0 = time.monotonic()
        for i, (x0, y0, x1, y1) in enumerate(boxes, start=1):
            buf = io.BytesIO()
            img.crop((x0, y0, x1, y1)).save(buf, format="PNG")
            if self.solver._matches(buf.getvalue(), instr):
                cells.add(i)
        return Pred(cells=cells, calls=len(boxes), wall_s=time.monotonic() - t0)


# --------------------------------------------------------------------------- #
# Runner + sweep
# --------------------------------------------------------------------------- #
def run_method(method, fixtures: list[Fixture]) -> tuple[Agg, list[dict]]:
    """Corre un método sobre TODAS las fixtures. Una predicción None (delegó) cuenta como conjunto
    VACÍO para la métrica de percepción (el detector no aportó) — así no se le acredita el acierto de
    Qwen. Devuelve (agregado, filas-por-grilla)."""
    agg = Agg()
    filas: list[dict] = []
    for fx in fixtures:
        pred = method.predict(fx)
        cells = pred.cells if pred.cells is not None else set()
        agg.add(cells, fx.truth, calls=pred.calls, wall_s=pred.wall_s)
        p, r, f1, exact = prec_rec_f1(cells, fx.truth)
        filas.append({
            "file": fx.file, "rows": fx.rows, "cols": fx.cols, "dynamic": fx.dynamic,
            "delegado": pred.cells is None, "truth": sorted(fx.truth), "pred": sorted(cells),
            "precision": round(p, 3), "recall": round(r, 3), "f1": round(f1, 3), "exact": exact,
            "calls": pred.calls, "wall_s": round(pred.wall_s, 4),
        })
    return agg, filas


def sweep_detector(detector, fixtures: list[Fixture],
                   confs: tuple[float, ...] = (0.15, 0.25, 0.35, 0.5),
                   covers: tuple[float, ...] = (0.03, 0.10, 0.20, 0.33)) -> list[dict]:
    """Barre (conf × cover_frac_decision) con DetectorOnly. Devuelve una fila por punto operativo con
    métricas micro-agregadas. Elegir el punto SOLO sobre COCO-synth (verdad programática); reales como
    held-out. label_cover_frac (etiquetado) != cover_frac_decision (barrido) — evita circularidad."""
    filas: list[dict] = []
    for conf in confs:
        for cover in covers:
            agg = Agg()
            for fx in fixtures:
                cells = DetectorOnly(detector, conf=conf, ioa=cover).cells_for(fx) or set()
                agg.add(cells, fx.truth)
            filas.append({
                "conf": conf, "cover_frac": cover, "precision": round(agg.precision, 3),
                "recall": round(agg.recall, 3), "f1": round(agg.f1, 3),
                "exact_rate": round(agg.exact_rate, 3), "grids": agg.grids,
            })
    return filas


def formato_tabla(nombre: str, agg: Agg) -> str:
    return (f"{nombre:22} P={agg.precision:.3f} R={agg.recall:.3f} F1={agg.f1:.3f} "
            f"exact={agg.exact_rate:.3f} ({agg.exact}/{agg.grids}) "
            f"calls={agg.calls} wall={agg.wall_s:.3f}s")
