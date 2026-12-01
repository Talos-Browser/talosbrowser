"""EVAL de ACCURACY del pipeline reCAPTCHA — OPT-IN, pega SOLO a Fireworks/Qwen (NUNCA a portales).

Compara, sobre las grillas etiquetadas a mano de ``fixtures/recaptcha/``, el camino VIEJO per-tile
(``_matches`` celda-a-celda) contra el NUEVO Set-of-Mark (``mark_grid`` + ``classify_grid`` + voto). Mide
por fixture y agregado: precision/recall por celda, EXACT-MATCH del conjunto, nº de llamadas y latencia.

Ejecutar (gastará tokens de Fireworks; el pytest por defecto lo SALTA):
    set RUN_VISION_EVAL=1 && set FIREWORKS_API_KEY=...   (PowerShell: $env:RUN_VISION_EVAL='1'; ...)
    .venv/Scripts/python.exe -m pytest tests/test_recaptcha_eval.py -q -s

⚠️ DIRECCIONAL, no una tasa de pase: el set es diminuto y las grillas ruidosas son difíciles de
etiquetar (de ahí que no se umbralice). La única ASERCIÓN dura es determinista y no depende del modelo: SoM hace MUCHAS
menos llamadas que el per-tile (16/9 → 1-3). La accuracy se IMPRIME como evidencia, no se umbraliza.
"""
from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path

import pytest

_RUN = os.environ.get("RUN_VISION_EVAL", "").strip().lower() in ("1", "true", "yes")
pytestmark = pytest.mark.skipif(
    not _RUN, reason="eval opt-in: exporta RUN_VISION_EVAL=1 (pega a Fireworks/Qwen, gasta tokens)")

_FIX = Path(__file__).resolve().parent / "fixtures" / "recaptcha"
if _RUN and not (_FIX / "labels.json").is_file():
    pytestmark = pytest.mark.skip(reason="faltan las capturas etiquetadas de tests/fixtures/recaptcha/ (no se publican)")


def _build_model():
    key = os.environ.get("FIREWORKS_API_KEY", "").strip()
    if not key:
        pytest.skip("sin FIREWORKS_API_KEY — no se puede evaluar la accuracy")
    from talos.models.openai_compat import OpenAICompatModel
    return OpenAICompatModel(
        model=os.environ.get("TALOS_VISION_MODEL", "accounts/fireworks/models/qwen3p7-plus"),
        base_url=os.environ.get("TALOS_VISION_BASE", "https://api.fireworks.ai/inference/v1"),
        api_key=key,
    )


def _prec_rec(pred: set[int], truth: set[int]) -> tuple[float, float, bool]:
    tp = len(pred & truth)
    fp = len(pred - truth)
    fn = len(truth - pred)
    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    return precision, recall, (pred == truth)


def test_eval_som_vs_pertile() -> None:
    from PIL import Image

    from talos.captcha import gridmark
    from talos.captcha.recaptcha import RecaptchaV2Solver

    labels = json.loads((_FIX / "labels.json").read_text(encoding="utf-8"))
    model = _build_model()
    solver = RecaptchaV2Solver(model, vote_k=3)

    print("\n" + "=" * 96)
    print(f"{'fixture':28} {'método':9} {'prec':>5} {'recall':>6} {'exact':>6} {'calls':>6} {'seg':>6}")
    print("-" * 96)

    evaluados = 0
    for lab in labels:
        truth = set(lab["positive_cells"])
        if not truth:
            continue  # placeholder sin etiquetar → no entra en métricas
        evaluados += 1
        rows, cols = lab["rows"], lab["cols"]
        n = rows * cols
        img_bytes = (_FIX / lab["file"]).read_bytes()
        img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        word = lab["word"]
        dynamic = bool(lab.get("dynamic"))

        # ---- VIEJO: per-tile (una llamada por celda) ----
        boxes = gridmark.cell_boxes(img.width, img.height, rows, cols)
        instr = f"Selecciona todas las imágenes con {word}"
        t0 = time.monotonic()
        old_pred: set[int] = set()
        old_calls = 0
        for i, (x0, y0, x1, y1) in enumerate(boxes, start=1):
            cell = img.crop((x0, y0, x1, y1))
            buf = io.BytesIO()
            cell.save(buf, format="PNG")
            old_calls += 1
            if solver._matches(buf.getvalue(), instr):
                old_pred.add(i)
        old_seg = time.monotonic() - t0
        op, orr, oex = _prec_rec(old_pred, truth)

        # ---- NUEVO: Set-of-Mark (grilla marcada + 1-3 llamadas + voto) ----
        marked = gridmark.mark_grid(img_bytes, rows, cols)
        composed = marked
        if dynamic and lab.get("ref_file"):
            ref = (_FIX / lab["ref_file"]).read_bytes()
            composed = gridmark.compose_with_reference(marked, ref)
        k = 1 if dynamic else 3
        reasoning = "none" if dynamic else "low"
        t1 = time.monotonic()
        new_pred = solver._classify(composed, word, rows, cols, dynamic,
                                    k=k, temperature=0.35, reasoning=reasoning)
        new_seg = time.monotonic() - t1
        np_, nr, nex = _prec_rec(new_pred, truth)

        print(f"{lab['file']:28} {'per-tile':9} {op:5.2f} {orr:6.2f} {str(oex):>6} "
              f"{old_calls:6d} {old_seg:6.1f}")
        print(f"{'':28} {'SoM':9} {np_:5.2f} {nr:6.2f} {str(nex):>6} {k:6d} {new_seg:6.1f}")
        print(f"{'':28} truth={sorted(truth)}  per-tile={sorted(old_pred)}  SoM={sorted(new_pred)}")
        print("-" * 96)

        # Aserción DURA determinista (no depende del acierto del modelo): SoM llama mucho menos.
        assert k < old_calls, f"SoM debería hacer menos llamadas que per-tile ({k} vs {old_calls})"

    print("=" * 96)
    assert evaluados > 0, "no había fixtures etiquetados para evaluar"
