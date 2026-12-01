"""Tests del detector self-hosted (``talos.captcha.objectdet``) y su mapeo a celdas. OFFLINE.

Tres capas, todas sin red ni portales:
  * PURAS (siempre corren): ``classmap`` (palabra→clase COCO), ``gridmark.ioa``/``cells_for_boxes``
    (caja→celda) y la RECETA YOLOX pura (``_preproc``/``_demo_postprocess``/``_nms``) — validan la
    matemática del decode sin cargar pesos.
  * INTEGRACIÓN con detector FALSO (siempre corre): ``RecaptchaV2Solver._detect_cells`` usa el
    detector para clases COCO y DELEGA (``None``) en clases no-COCO — preserva el fallback (RN-02).
  * SANITY con pesos reales (SKIP si faltan onnxruntime/cv2 o el .onnx): corre YOLOX-s sobre la
    fixture de bicicletas y exige ≥1 caja ``bicycle`` (cls=1) con score≥0.5. Es el gate anti-bug de
    preprocesado: si alguien invierte BGR↔RGB o mete un /255, el score se desploma y ESTE test falla.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from talos.captcha import classmap, gridmark, objectdet

_FIX = Path(__file__).resolve().parent / "fixtures" / "recaptcha"

np = objectdet.np      # None si el extra 'detector' no está
cv2 = objectdet.cv2


# --------------------------------------------------------------------------- #
# classmap — palabra del reto → clase(s) COCO (PURO)
# --------------------------------------------------------------------------- #
class TestClassmap:
    @pytest.mark.parametrize("instr, esperado", [
        ("Selecciona todas las imágenes con bicicletas", {1}),
        ("Select all images with a bicycle", {1}),
        ("selecciona todas las imágenes con coches", {2}),
        ("Select all squares with cars", {2}),
        ("imágenes con autobuses", {5}),      # 'autobus' NO cae en 'auto' (token exacto)
        ("Select all buses", {5}),
        ("todas con camiones", {7}),
        ("todas con motocicletas", {3}),
        ("todas con semáforos", {9}),
        ("select all traffic lights", {9}),
        ("todas con hidrantes", {10}),
        ("fire hydrants", {10}),
        ("barcos", {8}),
        ("selecciona los vehículos", {2, 3, 5, 7}),
        ("select all vehicles", {2, 3, 5, 7}),
    ])
    def test_clases_cubiertas(self, instr, esperado):
        assert classmap.classes_for_instruction(instr) == esperado

    @pytest.mark.parametrize("instr", [
        "pasos de cebra", "paso de cebra", "crosswalks",   # crosswalk ≠ zebra: NO mapear
        "escaleras", "stairs", "puentes", "bridge",
        "montañas", "palmeras", "chimeneas", "tractores",
        "", "   ", "selecciona todas las imágenes",
    ])
    def test_no_coco_delega(self, instr):
        assert classmap.classes_for_instruction(instr) is None

    def test_alias_y_coco_classes(self):
        assert classmap.recaptcha_classes is classmap.classes_for_instruction
        assert len(classmap.COCO_CLASSES) == 80
        assert classmap.COCO_CLASSES[1] == "bicycle"
        assert classmap.COCO_CLASSES[2] == "car"
        assert classmap.COCO_CLASSES[9] == "traffic light"
        assert classmap.COCO_CLASSES[10] == "fire hydrant"


# --------------------------------------------------------------------------- #
# gridmark.ioa / cells_for_boxes — caja → celda (PURO)
# --------------------------------------------------------------------------- #
class TestCajaCelda:
    def test_ioa_cobertura_total_y_parcial(self):
        cells = gridmark.cell_boxes(300, 300, 3, 3)   # celdas 100x100
        assert gridmark.ioa((0, 0, 100, 100), cells[0]) == pytest.approx(1.0)
        assert gridmark.ioa((0, 0, 50, 100), cells[0]) == pytest.approx(0.5)   # media celda
        assert gridmark.ioa((0, 0, 50, 50), cells[0]) == pytest.approx(0.25)   # un cuarto
        assert gridmark.ioa((200, 200, 300, 300), cells[0]) == 0.0             # sin solape

    def test_ioa_tolera_caja_con_score_y_clase(self):
        cells = gridmark.cell_boxes(300, 300, 3, 3)
        # las cajas del detector son (x0,y0,x1,y1,score,cls): ioa ignora los extras
        assert gridmark.ioa((0, 0, 100, 100, 0.9, 1), cells[0]) == pytest.approx(1.0)

    def test_ioa_celda_degenerada_es_cero(self):
        assert gridmark.ioa((0, 0, 100, 100), (5, 5, 5, 5)) == 0.0

    def test_cells_for_boxes_row_major(self):
        # una caja en la esquina sup-izq de un 3x3 → solo celda 1
        assert gridmark.cells_for_boxes([(0, 0, 100, 100)], 300, 300, 3, 3, 0.5) == {1}
        # una caja que cubre TODA la grilla → las 9
        assert gridmark.cells_for_boxes([(0, 0, 300, 300)], 300, 300, 3, 3, 0.5) == set(range(1, 10))

    def test_cells_for_boxes_umbral_filtra(self):
        # caja que cubre 20% de la celda 2 → entra a thr 0.15, no a thr 0.25
        boxes = [(100, 0, 120, 100)]   # celda 2 = x[100,200]; cubre 20/100 de ancho, todo el alto
        assert gridmark.cells_for_boxes(boxes, 300, 300, 3, 3, 0.15) == {2}
        assert gridmark.cells_for_boxes(boxes, 300, 300, 3, 3, 0.25) == set()

    def test_cells_for_boxes_union_de_varias_cajas(self):
        boxes = [(0, 0, 100, 100), (200, 200, 300, 300)]   # celdas 1 y 9
        assert gridmark.cells_for_boxes(boxes, 300, 300, 3, 3, 0.5) == {1, 9}


# --------------------------------------------------------------------------- #
# RECETA YOLOX PURA — _preproc / _demo_postprocess / _nms (necesitan numpy; _preproc cv2)
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(np is None, reason="numpy ausente (extra 'detector')")
class TestRecetaPura:
    def test_preproc_letterbox_sin_normalizar(self):
        if cv2 is None:
            pytest.skip("cv2 ausente")
        # imagen BGR 100(alto)x50(ancho) con valor 200 → letterbox a 64x64
        img = np.full((100, 50, 3), 200, dtype=np.uint8)
        tensor, r = objectdet.ObjectDetector._preproc(img, (64, 64))
        assert tensor.shape == (3, 64, 64)         # CHW
        assert tensor.dtype == np.float32
        assert r == pytest.approx(min(64 / 100, 64 / 50))   # 0.64
        # NO /255: el valor de píxel se conserva (~200, no ~0.78). La región redimensionada
        # ocupa nw=int(50*0.64)=32 de ancho, nh=int(100*0.64)=64 de alto (arriba-izquierda).
        assert tensor[0, 0, 0] == pytest.approx(200.0, abs=1.0)
        # el padding es 114 (esquina inferior-derecha, fuera de la imagen redimensionada)
        assert tensor[0, 63, 63] == pytest.approx(114.0)

    def test_demo_postprocess_decodifica_grid_y_strides(self):
        # input 64x64 → strides (8,16,32) → 8*8 + 4*4 + 2*2 = 84 anclas
        outputs = np.zeros((84, 85), dtype=np.float32)
        dec = objectdet.ObjectDetector._demo_postprocess(outputs, (64, 64))
        assert dec is not None and dec.shape == (84, 85)
        # ancla 0: grid (0,0) stride 8 → xy=(0,0), wh=exp(0)*8=(8,8)
        assert tuple(dec[0, :4]) == pytest.approx((0.0, 0.0, 8.0, 8.0))
        # ancla 63 (última del bloque 8x8, orden y*8+x): grid (7,7) → xy=(56,56)
        assert tuple(dec[63, :2]) == pytest.approx((56.0, 56.0))
        # ancla 64 (primera del bloque stride-16): xy=(0,0), wh=(16,16)
        assert tuple(dec[64, :4]) == pytest.approx((0.0, 0.0, 16.0, 16.0))
        # ancla 80 (primera del bloque stride-32): wh=(32,32)
        assert tuple(dec[80, 2:4]) == pytest.approx((32.0, 32.0))

    def test_demo_postprocess_exp_en_wh(self):
        import math
        outputs = np.zeros((84, 85), dtype=np.float32)
        outputs[0, 2] = math.log(2.0)   # raw w → exp(log2)=2 → *stride 8 = 16
        dec = objectdet.ObjectDetector._demo_postprocess(outputs, (64, 64))
        assert dec[0, 2] == pytest.approx(16.0)

    def test_demo_postprocess_mismatch_devuelve_none(self):
        # nº de anclas que NO casa con strides(8,16,32) para 64x64 → None (degradar, no romper)
        outputs = np.zeros((100, 85), dtype=np.float32)
        assert objectdet.ObjectDetector._demo_postprocess(outputs, (64, 64)) is None

    def test_nms_suprime_solapadas_y_conserva_disjuntas(self):
        boxes = np.array([
            [0, 0, 100, 100],       # A
            [10, 10, 110, 110],     # B ~ solapa mucho con A
            [500, 500, 600, 600],   # C disjunta
        ], dtype=np.float32)
        scores = np.array([0.9, 0.8, 0.7], dtype=np.float32)
        keep = objectdet.ObjectDetector._nms(boxes, scores, 0.45)
        assert 0 in keep            # A (score alto) se conserva
        assert 1 not in keep        # B suprimida por A
        assert 2 in keep            # C disjunta se conserva

    def test_nms_vacio(self):
        assert objectdet.ObjectDetector._nms(np.zeros((0, 4), dtype=np.float32),
                                             np.zeros((0,), dtype=np.float32), 0.45) == []


# --------------------------------------------------------------------------- #
# INTEGRACIÓN — _detect_cells con detector FALSO (sin pesos, sin red, sin navegador)
# --------------------------------------------------------------------------- #
class _FakeDetector:
    """Devuelve cajas prefijadas; imita el contrato ObjectDetector.detect."""

    def __init__(self, boxes, width=300, height=300):
        self._boxes = boxes
        self.width = width
        self.height = height
        self.calls = 0

    def detect(self, png, target_ids=None):
        self.calls += 1
        boxes = self._boxes
        if target_ids is not None:
            boxes = [b for b in boxes if b[5] in target_ids]
        return objectdet.DetectResult(boxes, self.width, self.height)


class _NoModel:
    """Modelo sin classify_grid/ask_image — el detector no depende de él."""


class TestDetectCellsIntegracion:
    def _solver(self, detector, **kw):
        from talos.captcha.recaptcha import RecaptchaV2Solver
        return RecaptchaV2Solver(_NoModel(), detector=detector, **kw)

    def test_clase_cubierta_usa_detector(self):
        # una caja 'car' (cls=2) cubriendo la celda 1 de un 3x3 → {1}
        det = _FakeDetector([(0, 0, 100, 100, 0.9, 2)])
        solver = self._solver(det)
        cells = solver._detect_cells(b"png", "selecciona todas las imágenes con coches", 3, 3)
        assert cells == {1}
        assert det.calls == 1

    def test_clase_no_coco_delega_en_qwen(self):
        # 'pasos de cebra' → classmap None → _detect_cells None, NI siquiera llama al detector (RN-02)
        det = _FakeDetector([(0, 0, 300, 300, 0.9, 2)])
        solver = self._solver(det)
        assert solver._detect_cells(b"png", "selecciona los pasos de cebra", 3, 3) is None
        assert det.calls == 0

    def test_sin_cajas_devuelve_none(self):
        det = _FakeDetector([])   # el detector no encontró nada → None (Qwen 2ª opinión)
        solver = self._solver(det)
        assert solver._detect_cells(b"png", "todas con coches", 3, 3) is None

    def test_score_bajo_filtrado(self):
        # caja de score 0.10 < det_score_thr 0.30 → se descarta → None
        det = _FakeDetector([(0, 0, 100, 100, 0.10, 2)])
        solver = self._solver(det)
        assert solver._detect_cells(b"png", "todas con coches", 3, 3) is None

    def test_umbral_ioa_por_tipo_de_grilla(self):
        # 4x4 (celdas 75px): una caja que llena la celda 1 entra con det_ioa_seg (0.06).
        s4 = self._solver(_FakeDetector([(0, 0, 75, 75, 0.9, 2)], width=300, height=300))
        assert s4._detect_cells(b"png", "coches", 4, 4) == {1}
        # 3x3 (celdas 100px): una caja que cubre solo el 20% de la celda 2 NO llega al umbral
        # cls (0.25) → None (más conservador en clasificación que en segmentación).
        s3 = self._solver(_FakeDetector([(100, 0, 120, 100, 0.9, 2)]))
        assert s3._detect_cells(b"png", "coches", 3, 3) is None

    def test_detector_none_preserva_fallback(self):
        solver = self._solver(None)
        assert solver._detect_cells(b"png", "todas con coches", 3, 3) is None

    def test_use_detector_false_apaga(self):
        det = _FakeDetector([(0, 0, 100, 100, 0.9, 2)])
        solver = self._solver(det, use_detector=False)
        assert solver._detect_cells(b"png", "todas con coches", 3, 3) is None
        assert det.calls == 0

    def test_env_kill_switch(self, monkeypatch):
        monkeypatch.setenv("TALOS_USE_DETECTOR", "0")
        det = _FakeDetector([(0, 0, 100, 100, 0.9, 2)])
        solver = self._solver(det)              # se relee el env en __init__
        assert solver.use_detector is False
        assert solver._detect_cells(b"png", "todas con coches", 3, 3) is None


# --------------------------------------------------------------------------- #
# SANITY con pesos reales — gate anti-bug de preprocesado (SKIP si faltan)
# --------------------------------------------------------------------------- #
class TestSanityPesosReales:
    def test_bicicleta_detectada_con_score_alto(self):
        det = objectdet.get_default_detector()
        if det is None:
            pytest.skip("detector no disponible (falta onnxruntime/cv2 o los pesos YOLOX)")
        fix = _FIX / "rejilla_bicicletas_44.png"
        if not fix.exists():
            pytest.skip("fixture rejilla_bicicletas_44.png ausente")
        res = det.detect(fix.read_bytes(), classmap.classes_for_instruction("bicicletas"))
        bicis = [b for b in res.boxes if b[5] == 1]
        assert bicis, "el detector no halló ninguna bicicleta (¿preprocesado BGR/255 roto?)"
        assert max(b[4] for b in bicis) >= 0.5, (
            "score de bicicleta < 0.5 — señal de receta de preprocesado rota (BGR↔RGB o /255)")

    def test_dimensiones_del_resultado(self):
        det = objectdet.get_default_detector()
        if det is None:
            pytest.skip("detector no disponible")
        fix = _FIX / "rejilla_bicicletas_44.png"
        if not fix.exists():
            pytest.skip("fixture ausente")
        res = det.detect(fix.read_bytes(), None)
        assert res.width > 0 and res.height > 0
        # todas las cajas dentro de la imagen y con clase COCO válida
        for x0, y0, x1, y1, score, cls in res.boxes:
            assert 0 <= x0 <= x1 <= res.width
            assert 0 <= y0 <= y1 <= res.height
            assert 0 <= cls < 80 and 0.0 <= score <= 1.0
