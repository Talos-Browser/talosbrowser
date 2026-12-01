"""COCO-synth: teselar una imagen COCO val2017 en una grilla con verdad PROGRAMÁTICA.

Es la base DEFENDIBLE del eval (N grande, verdad no-humana): se toma una imagen val2017, se parte en
``rows×cols`` y una celda es POSITIVA si las cajas ground-truth de la clase-objetivo cubren
``>= label_cover_frac`` del área de la celda (máscara a resolución de imagen → fracción por celda).
Modela el 4x4 de SEGMENTACIÓN (una imagen partida), donde vive el lift del detector.

``label_cover_frac`` es una convención de ETIQUETADO FIJA (0.05–0.10) — distinta del
``cover_frac_decision`` que barre el sweep (evita circularidad). Cachea PNGs + labels.json
en ``fixtures/coco_synth/`` (gitignorados salvo labels.json + este generador).
"""
from __future__ import annotations

import io
import json
from pathlib import Path

_OUT = Path(__file__).resolve().parents[1] / "fixtures" / "coco_synth"

# id contiguo COCO (0..79) → palabra de reto que ``classmap`` reconoce (ES).
_PALABRA = {
    1: "bicicletas", 2: "coches", 3: "motocicletas", 5: "autobuses", 7: "camiones",
    8: "barcos", 9: "semáforos", 10: "hidrantes", 12: "parquímetros",
}


def _mascara_clase(anns, cls: int, w: int, h: int):
    """Máscara binaria (h,w) con 1 donde hay caja ground-truth de la clase ``cls``. Requiere numpy."""
    import numpy as np
    m = np.zeros((h, w), dtype=np.uint8)
    for a in anns:
        if a["cls"] != cls:
            continue
        x, y, bw, bh = a["bbox"]                 # COCO: [x, y, ancho, alto] (top-left)
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(w, int(x + bw)), min(h, int(y + bh))
        if x1 > x0 and y1 > y0:
            m[y0:y1, x0:x1] = 1
    return m


def build_coco_grid(image_entry: dict, target_cls: int, *, rows: int = 4, cols: int = 4,
                    label_cover_frac: float = 0.08) -> tuple[bytes, list[int]]:
    """(png_bytes, positive_cells 1..N) para una imagen y una clase-objetivo. PURA salvo lectura de img."""
    import numpy as np
    from PIL import Image

    from talos.captcha import gridmark
    img = Image.open(image_entry["file"]).convert("RGB")
    w, h = img.size
    mask = _mascara_clase(image_entry["anns"], target_cls, w, h)
    positivos: list[int] = []
    for i, (x0, y0, x1, y1) in enumerate(gridmark.cell_boxes(w, h, rows, cols), start=1):
        area = max(1, (x1 - x0) * (y1 - y0))
        cubierto = int(mask[y0:y1, x0:x1].sum())
        if cubierto / area >= label_cover_frac:
            positivos.append(i)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), positivos


def _clase_dominante(anns) -> int | None:
    """La clase cubierta (soportada) con mayor área total de cajas en la imagen."""
    area: dict[int, float] = {}
    for a in anns:
        if a["cls"] not in _PALABRA:
            continue
        _x, _y, bw, bh = a["bbox"]
        area[a["cls"]] = area.get(a["cls"], 0.0) + max(0.0, bw) * max(0.0, bh)
    if not area:
        return None
    return max(area, key=area.get)


def build_dataset(images: list[dict], *, rows: int = 4, cols: int = 4,
                  label_cover_frac: float = 0.08, out_dir: Path | None = None) -> Path:
    """Materializa el dataset COCO-synth y su labels.json. Devuelve la ruta del labels.json."""
    out_dir = out_dir or _OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    labels: list[dict] = []
    for k, entry in enumerate(images):
        cls = _clase_dominante(entry["anns"])
        if cls is None:
            continue
        png, positivos = build_coco_grid(entry, cls, rows=rows, cols=cols,
                                         label_cover_frac=label_cover_frac)
        if not positivos:
            continue                              # sin celdas positivas no aporta a exact-match
        nombre = f"cocosynth_{cls:02d}_{k:03d}.png"
        (out_dir / nombre).write_bytes(png)
        word = _PALABRA[cls]
        labels.append({
            "file": nombre, "word": word, "rows": rows, "cols": cols, "dynamic": False,
            "positive_cells": positivos,
            "instr": f"Selecciona todas las imágenes con {word}",
            "label_cover_frac": label_cover_frac, "target_cls": cls,
        })
    labels_path = out_dir / "labels.json"
    labels_path.write_text(json.dumps(labels, ensure_ascii=False, indent=2), encoding="utf-8")
    return labels_path


def labels_path() -> Path:
    return _OUT / "labels.json"


def disponible() -> bool:
    return labels_path().exists()
