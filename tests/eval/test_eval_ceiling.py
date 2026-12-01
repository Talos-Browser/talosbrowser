"""Eval del TECHO de captcha (percepción) — pytest GATED. Una corrida normal NO gasta red ni tokens.

Gates (opt-in):
  * RUN_DETECTOR_EVAL=1  → detector-only + YOLO-hybrid(parity) sobre fixtures reales (+ COCO-synth si
                           hay cache) + sweep. CERO tokens (ONNX local). Correr seguido.
  * RUN_VISION_EVAL=1    → añade Qwen-SoM y per-tile (gastan Fireworks; requiere FIREWORKS_API_KEY).
  * RUN_COCO_FETCH=1     → descarga única subset COCO val2017 → COCO-synth + sanity Tier-B (mAP@0.5).

DISCLAIMER (cabecera de todo reporte): esto mide PERCEPCIÓN, NO reputación (cookies/historial/IP/
timing). Un lift de exact-match NO es una "tasa de pase" — el efecto real solo lo confirma un run
controlado por el operador con IP institucional (fuera de este harness). COCO-synth SOBRE-acredita
(limpio, in-distribution); las 2 fixtures reales SUB-potencian (N diminuto, etiqueta incierta): el
número honesto vive en la banda entre ambas.
"""
from __future__ import annotations

import io
import os

import pytest

from . import harness
from .harness import Agg, Fixture, run_method

_DET = os.environ.get("RUN_DETECTOR_EVAL", "").strip().lower() in ("1", "true", "yes")
_VIS = os.environ.get("RUN_VISION_EVAL", "").strip().lower() in ("1", "true", "yes")
_COCO = os.environ.get("RUN_COCO_FETCH", "").strip().lower() in ("1", "true", "yes")

_DISCLAIMER = (
    "\n[DISCLAIMER] percepción != reputación; exact-match != tasa-de-pase. COCO-synth sobre-acredita, "
    "reales (N pequeño) sub-potencian. El efecto real lo confirma el operador con IP institucional.\n"
    "Cobertura COCO: se cubren car/bus/truck/motorcycle/bicycle/traffic light/fire hydrant/boat; "
    "NO-COCO (crosswalk/stairs/chimney/bridge/palm tree/mountain) -> Qwen. El 4x4 real es N~1 -> el peso "
    "lo lleva COCO-synth (over) acotado por la fixture real (under). El detector es INSURANCE para el "
    "caso de grilla (reputacion baja), no ganancia sobre el checkbox-pass.\n")


def _prep_stdout() -> None:
    """La consola de Windows puede ser cp1252: degradar caracteres raros en vez de romper el print."""
    import sys
    for flujo in (sys.stdout, sys.stderr):
        try:
            flujo.reconfigure(errors="replace")
        except (AttributeError, OSError):
            pass


def _solid_png(w: int, h: int, color=(180, 180, 180)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.skipif(not _DET, reason="eval opt-in: exporta RUN_DETECTOR_EVAL=1 (ONNX local, 0 tokens)")
def test_detector_ceiling() -> None:
    from talos.captcha import objectdet
    detector = objectdet.get_default_detector()
    if detector is None:
        pytest.skip("detector no disponible (falta onnxruntime/cv2 o los pesos YOLOX)")

    _prep_stdout()
    print(_DISCLAIMER)

    reales = harness.load_fixtures()
    if not reales:
        pytest.skip("faltan las capturas etiquetadas de tests/fixtures/recaptcha/ (no se publican)")

    # --- Métodos OFFLINE (0 tokens) ---
    metodos = [
        harness.DetectorOnly(detector, conf=0.30, ioa=0.06),   # 4x4-friendly
        harness.YoloHybridParity(detector),                    # camino de PRODUCCIÓN exacto
    ]
    modelo = _maybe_model()
    if modelo is not None:
        # Qwen-only + per-tile (líneas base) + las FUSIONES (A1: replace vs union vs Qwen-only, para
        # elegir el punto operativo sin desplegar una regresión en el subconjunto cubierto).
        metodos += [harness.QwenSoM(modelo), harness.PerTile(modelo),
                    harness.YoloReplaceElseQwen(detector, modelo),
                    harness.YoloUnionQwen(detector, modelo)]

    print("=" * 100)
    print("FIXTURES REALES (N={}, direccional; etiqueta humana ruidosa)".format(len(reales)))
    print("-" * 100)
    for m in metodos:
        agg, filas = run_method(m, reales)
        print(harness.formato_tabla(m.name, agg))
        for f in filas:
            print("   {file:26} {rows}x{cols} dyn={dynamic!s:5} deleg={delegado!s:5} "
                  "truth={truth} pred={pred} P={precision} R={recall} exact={exact}".format(**f))
    print("=" * 100)

    # --- RN-02: un reto NO-COCO debe DELEGAR (el detector NO inventa celdas) ---
    no_coco = Fixture(file="_synthetic_escaleras", word="escaleras", rows=4, cols=4,
                      dynamic=False, truth=set(), png=_solid_png(400, 400),
                      instr="Selecciona todas las imágenes con escaleras")
    parity = harness.YoloHybridParity(detector)
    assert parity.predict(no_coco).cells is None, "el detector NO debe actuar en clases no-COCO (RN-02)"

    # --- COCO-synth (defensible) si hay dataset ---
    from . import coco_synth
    if coco_synth.disponible():
        synth = harness.load_fixtures(coco_synth.labels_path())
        if synth:
            print("COCO-SYNTH (N={}, verdad PROGRAMÁTICA; el lift honesto vive aquí)".format(len(synth)))
            print("-" * 100)
            for m in metodos:
                agg, _ = run_method(m, synth)
                print(harness.formato_tabla(m.name, agg))
            print("SWEEP detector-only (conf × cover_frac) — elegir punto SOLO aquí (held-out: reales):")
            for fila in harness.sweep_detector(detector, synth):
                print("   conf={conf} cover={cover_frac} P={precision} R={recall} "
                      "F1={f1} exact={exact_rate} (grids={grids})".format(**fila))
            print("=" * 100)
    else:
        print("[COCO-synth ausente: correr con RUN_COCO_FETCH=1 para el número defendible]")


@pytest.mark.skipif(not _COCO, reason="descarga COCO opt-in: exporta RUN_COCO_FETCH=1")
def test_coco_fetch_synth_y_sanity() -> None:
    from talos.captcha import objectdet
    detector = objectdet.get_default_detector()
    if detector is None:
        pytest.skip("detector no disponible")

    _prep_stdout()
    from . import coco_detector_sanity, coco_fetch, coco_synth
    ds = coco_fetch.fetch_subset(n_imgs=int(os.environ.get("COCO_EVAL_N", "50")))
    imgs = ds["images"]
    assert imgs, "no se descargó ninguna imagen COCO"

    # Sanity Tier-B: mAP@0.5 (gate GRUESO — acredita que los pesos cargan/decodifican).
    print(_DISCLAIMER)
    sanidad = coco_detector_sanity.evaluar(detector, imgs)
    print("SANITY detector (COCO val subset, IoU0.5): mAP@0.5 =", sanidad["mAP@0.5"])
    from talos.captcha.classmap import COCO_CLASSES
    for cls, v in sorted(sanidad["por_clase"].items()):
        print("   cls {:2d} {:14} recall={:.3f} ap={:.3f} (n_gt={})".format(
            cls, COCO_CLASSES[cls], v["recall"], v["ap"], v["n_gt"]))
    # Gate grueso: un preprocesado ROTO daría mAP ~0. YOLOX-s publicado ~0.59; con subset pequeño y
    # matcher casero se exige un piso conservador (roto-vs-ok, NO validación precisa de ~0.59).
    assert sanidad["mAP@0.5"] > 0.15, (
        f"mAP@0.5={sanidad['mAP@0.5']} sospechosamente bajo -> posible receta de preprocesado rota")

    # Materializa COCO-synth para el test_detector_ceiling.
    path = coco_synth.build_dataset(imgs)
    print("COCO-synth escrito en", path)
    assert path.exists()


def _maybe_model():
    """Modelo Qwen SOLO si RUN_VISION_EVAL=1 y hay clave (gasta tokens). None si no."""
    if not _VIS:
        return None
    key = os.environ.get("FIREWORKS_API_KEY", "").strip()
    if not key:
        return None
    from talos.models.openai_compat import OpenAICompatModel
    return OpenAICompatModel(
        model=os.environ.get("TALOS_VISION_MODEL", "accounts/fireworks/models/qwen3p7-plus"),
        base_url=os.environ.get("TALOS_VISION_BASE", "https://api.fireworks.ai/inference/v1"),
        api_key=key,
    )
