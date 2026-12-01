"""Descarga ÚNICA de un subset de COCO val2017 para el eval (gated RUN_COCO_FETCH). HTTPS.

Trae ~50 imágenes de val2017 + ``instances_val2017.json`` al caché (``.eval_cache/`` del directorio actual o
``TALOS_EVAL_CACHE``). SOLO val2017 — jamás train (los pesos YOLOX se entrenaron en train ⇒ train
sobre-acredita). Anota procedencia + sha256. Sin el gate o sin cache → SKIP limpio aguas arriba.

Licencia: imágenes COCO = términos Flickr/COCO (uso de investigación/interno); anotaciones CC-BY-4.0.
HTTPS-only (A8/P10): cocodataset soporta https; se exige (cierra el vector file://).
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.request
import zipfile
from pathlib import Path

_ANN_URL = "https://images.cocodataset.org/annotations/annotations_trainval2017.zip"
_IMG_BASE = "https://images.cocodataset.org/val2017/"
_HEADERS = {"User-Agent": "talosbrowser-eval/0.1 (subset COCO val2017)"}
_TIMEOUT = 120.0
_CHUNK = 1 << 20


def cache_dir() -> Path:
    """Directorio de caché del eval (fuera del repo por defecto)."""
    env = os.environ.get("TALOS_EVAL_CACHE", "").strip()
    if env:
        return Path(env)
    return Path.cwd() / ".eval_cache"


def _exigir_https(url: str) -> None:
    if not url.lower().startswith("https://"):
        raise RuntimeError(f"esquema no permitido (solo HTTPS): {url!r}")


def _descargar(url: str, destino: Path) -> str:
    _exigir_https(url)
    destino.parent.mkdir(parents=True, exist_ok=True)
    tmp = destino.with_suffix(destino.suffix + ".parcial")
    h = hashlib.sha256()
    peticion = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(peticion, timeout=_TIMEOUT) as r, open(tmp, "wb") as f:  # nosec B310
        while bloque := r.read(_CHUNK):
            f.write(bloque)
            h.update(bloque)
    os.replace(tmp, destino)
    return h.hexdigest()


def fetch_subset(n_imgs: int = 50) -> dict:
    """Baja anotaciones + las primeras ``n_imgs`` imágenes que tengan alguna clase COCO cubierta.

    Devuelve ``{"images": [...], "ann_path": ..., "img_dir": ...}``. Idempotente (no re-baja).
    Requiere que el llamador ya haya decidido correr (gate RUN_COCO_FETCH).
    """
    from talos.captcha.classmap import _VEHICULOS  # clases con las que el detector puede acreditar

    cache = cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    ann_dir = cache / "annotations"
    ann_path = ann_dir / "instances_val2017.json"
    if not ann_path.exists():
        zip_path = cache / "annotations_trainval2017.zip"
        if not zip_path.exists():
            _descargar(_ANN_URL, zip_path)
        with zipfile.ZipFile(zip_path) as z:
            z.extract("annotations/instances_val2017.json", cache)

    data = json.loads(ann_path.read_text(encoding="utf-8"))
    # id_coco (1-based del dataset) → nombre; y a id contiguo 0..79 vía orden de categorías.
    cats = sorted(data["categories"], key=lambda c: c["id"])
    coco_id_to_contig = {c["id"]: i for i, c in enumerate(cats)}
    cubiertas = {1} | set(_VEHICULOS) | {8, 9, 10, 12}   # bicycle+vehículos+boat+traffic light+hydrant+meter
    # imágenes que tienen al menos una anotación de una clase cubierta (no crowd)
    por_img: dict[int, list[dict]] = {}
    for ann in data["annotations"]:
        if ann.get("iscrowd"):
            continue
        cid = coco_id_to_contig.get(ann["category_id"])
        if cid is None or cid not in cubiertas:
            continue
        por_img.setdefault(ann["image_id"], []).append({"cls": cid, "bbox": ann["bbox"]})

    img_meta = {im["id"]: im for im in data["images"]}
    elegidas = sorted(por_img)[:n_imgs]
    img_dir = cache / "val2017"
    img_dir.mkdir(parents=True, exist_ok=True)
    salida: list[dict] = []
    for img_id in elegidas:
        im = img_meta[img_id]
        fname = im["file_name"]
        destino = img_dir / fname
        if not destino.exists():
            _descargar(_IMG_BASE + fname, destino)
        salida.append({
            "file": str(destino), "width": im["width"], "height": im["height"],
            "anns": por_img[img_id],
        })
    manifest = {"origen": "cocodataset.org/val2017", "licencia_imgs": "Flickr/COCO (interno)",
                "licencia_anns": "CC-BY-4.0", "n": len(salida)}
    (cache / "MANIFEST-eval.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                              encoding="utf-8")
    return {"images": salida, "ann_path": str(ann_path), "img_dir": str(img_dir)}


def cache_disponible() -> bool:
    """True si ya hay anotaciones e imágenes en el caché (permite correr sin re-descargar)."""
    cache = cache_dir()
    return (cache / "annotations" / "instances_val2017.json").exists() and \
           any((cache / "val2017").glob("*.jpg")) if (cache / "val2017").exists() else False
