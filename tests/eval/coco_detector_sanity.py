"""SANITY Tier-B del detector: recall@IoU0.5 por clase + mAP@0.5 sobre subset COCO val. Sin pycocotools.

ACREDITA que los pesos cargan y DECODIFICAN bien: si el mAP se desploma vs lo publicado (YOLOX-s
~59 mAP@0.5) la receta de preprocesado está ROTA (la fuga #1: /255 o BGR↔RGB de más). Es un gate
GRUESO (roto-vs-ok con ~50 imgs y matcher IoU propio), NO una medición oficial (A8/P11). Evaluar SOLO
en val2017 (jamás train: los pesos se entrenaron ahí → train sobre-acredita).
"""
from __future__ import annotations

from pathlib import Path


def _iou_xyxy(a, b) -> float:
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    ix0, iy0 = max(ax0, bx0), max(ay0, by0)
    ix1, iy1 = min(ax1, bx1), min(ay1, by1)
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    area_a = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    area_b = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _ap_all_points(rec, prec) -> float:
    """AP con interpolación de todos los puntos (área bajo P-R monótona). ``rec``/``prec`` ordenados por
    score descendente (acumulados)."""
    import numpy as np
    mrec = np.concatenate(([0.0], rec, [1.0]))
    mpre = np.concatenate(([0.0], prec, [0.0]))
    for i in range(mpre.size - 1, 0, -1):
        mpre[i - 1] = max(mpre[i - 1], mpre[i])
    idx = np.where(mrec[1:] != mrec[:-1])[0]
    return float(np.sum((mrec[idx + 1] - mrec[idx]) * mpre[idx + 1]))


def evaluar(detector, images: list[dict], *, iou_thr: float = 0.5) -> dict:
    """recall por clase + AP@0.5 por clase + mAP@0.5. ``images`` = salida de coco_fetch.fetch_subset."""
    import numpy as np

    # por clase: lista de (score, es_tp) y nº de gt
    dets: dict[int, list[tuple[float, int]]] = {}
    n_gt: dict[int, int] = {}

    for entry in images:
        png = Path(entry["file"]).read_bytes()
        res = detector.detect(png, None)
        gt_por_cls: dict[int, list[list[float]]] = {}
        for a in entry["anns"]:
            x, y, bw, bh = a["bbox"]
            gt_por_cls.setdefault(a["cls"], []).append([x, y, x + bw, y + bh])
            n_gt[a["cls"]] = n_gt.get(a["cls"], 0) + 1
        # predicciones ordenadas por score desc (greedy matching por clase)
        preds = sorted(res.boxes, key=lambda b: b[4], reverse=True)
        usados: dict[int, set[int]] = {}
        for x0, y0, x1, y1, score, cls in preds:
            gts = gt_por_cls.get(cls, [])
            mejor_iou, mejor_j = 0.0, -1
            for j, g in enumerate(gts):
                if j in usados.get(cls, set()):
                    continue
                iou = _iou_xyxy((x0, y0, x1, y1), g)
                if iou > mejor_iou:
                    mejor_iou, mejor_j = iou, j
            tp = 1 if (mejor_iou >= iou_thr and mejor_j >= 0) else 0
            if tp:
                usados.setdefault(cls, set()).add(mejor_j)
            dets.setdefault(cls, []).append((score, tp))

    por_clase: dict[int, dict] = {}
    aps: list[float] = []
    for cls, total in n_gt.items():
        lst = sorted(dets.get(cls, []), key=lambda t: t[0], reverse=True)
        if not lst or total == 0:
            por_clase[cls] = {"recall": 0.0, "ap": 0.0, "n_gt": total}
            aps.append(0.0)
            continue
        tps = np.array([t[1] for t in lst], dtype=np.float64)
        fps = 1.0 - tps
        tp_cum = np.cumsum(tps)
        fp_cum = np.cumsum(fps)
        rec = tp_cum / total
        prec = tp_cum / np.maximum(tp_cum + fp_cum, 1e-9)
        ap = _ap_all_points(rec, prec)
        por_clase[cls] = {"recall": float(rec[-1]), "ap": round(ap, 3), "n_gt": total}
        aps.append(ap)

    return {"por_clase": por_clase, "mAP@0.5": round(float(sum(aps) / len(aps)), 3) if aps else 0.0}
