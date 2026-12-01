"""Detector de objetos self-hosted (YOLOX / ONNX Runtime, CPU) — Tier-1 del grid reCAPTCHA.

POR QUÉ: el clasificador por-celda (Qwen Set-of-Mark) tiene un muro matemático en el 4x4 de
SEGMENTACIÓN — exact-match de 16 celdas ≈ 0.85^16 ≈ 7 %. Un detector COCO sobre la GRILLA COMPLETA
saca cajas (una bici cruza varias celdas) y "esta celda cumple" = "una caja de la clase-objetivo
solapa la celda" (IoA, ver ``gridmark.cells_for_boxes``). Eso resuelve la segmentación que el
clasificador no puede (ETH 2024, arXiv:2409.08831). Las clases reCAPTCHA que SÍ son COCO (car, bus,
truck, motorcycle, bicycle, traffic light, fire hydrant, boat, ...) las cubre el detector; las que NO
(crosswalk/stairs/chimney/bridge/palm tree/mountain) caen a Qwen (``classmap`` decide).

CONTRATO CANÓNICO (Decisión de integración #1 — runtime y eval comparten ESTE módulo):
    ObjectDetector.detect(png, target_ids: set[int]|None=None) -> DetectResult
      DetectResult(boxes=list[(x0,y0,x1,y1,score,cls_int)], width, height)
      target_ids=None  → devuelve TODAS las cajas (lo usa la sanity mAP por clase)
      target_ids={...}  → filtra a esas clases (camino runtime, más barato)
    get_default_detector() -> ObjectDetector | None   (None si falta onnxruntime/cv2 o los pesos)
    ensure_weights(key)   -> Path                       (descarga verificada; sha256 FIJADO en código)

DEGRADACIÓN LIMPIA (RN-02): si falta onnxruntime/cv2/numpy o los pesos, ``get_default_detector`` →
``None`` y el solver usa Qwen; el detector JAMÁS fabrica un CUMPLE (el veredicto de antecedentes lo
da el portal POST-captcha) — solo ayuda a abrir el acceso.

RECETA YOLOX (frágil — un error tanquea el mAP EN SILENCIO; la sanity Tier-B lo atrapa):
  * ``cv2.imdecode(..., IMREAD_COLOR)`` da **BGR** = la convención de entrenamiento de YOLOX ⇒
    NO invertir canales, NO dividir /255.
  * letterbox: pad a 114, r=min(insz/h, insz/w), INTER_LINEAR, HWC→CHW, float32 contiguo.
  * decode del grafo crudo: strides (8,16,32); xy=(xy+grid)*stride; wh=exp(wh)*stride; xywh→xyxy;
    /=r; score = obj * cls. NMS por clase (IoU 0.45).
"""
from __future__ import annotations

from ..errors import TalosError

import hashlib
import os
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path

# Import TOLERANTE: sin estos, el detector no existe y el solver cae a Qwen (degradación limpia).
try:
    import numpy as np
except Exception:  # noqa: BLE001 — numpy es del extra 'detector'
    np = None  # type: ignore
try:
    import cv2
except Exception:  # noqa: BLE001
    cv2 = None  # type: ignore
try:
    import onnxruntime as ort
except Exception:  # noqa: BLE001
    ort = None  # type: ignore


# --------------------------------------------------------------------------- #
# Registro de pesos — sha256 FIJADO EN CÓDIGO (cadena de suministro; no el del espejo)
# --------------------------------------------------------------------------- #
_RELEASE = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/"


@dataclass(frozen=True)
class _Peso:
    archivo: str
    bytes_esperados: int
    sha256: str
    input_size: int  # lado esperado (se usa solo como sanity; el real se LEE de la sesión)


_PESOS: dict[str, _Peso] = {
    "yolox_s": _Peso("yolox_s.onnx", 35_858_002,
                     "c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063", 640),
    "yolox_tiny": _Peso("yolox_tiny.onnx", 20_219_662,
                        "427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7", 416),
    "yolox_nano": _Peso("yolox_nano.onnx", 3_659_407,
                        "c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d", 416),
}

_DEFAULT_MODEL = "yolox_s"          # CALIDAD > velocidad; 26 ms/inf CPU ≪ TTL 90s
_CHUNK = 1 << 20
_TIMEOUT_SOCKET = 60.0
_HEADERS = {"User-Agent": "talosbrowser/0.1 (descarga de pesos YOLOX ONNX)"}


def _weights_dir() -> Path:
    """Carpeta de pesos RESUELTA relativa al paquete (NO al CWD — Ingesta puede correr en otro CWD).

    ``TALOS_WEIGHTS_DIR`` la fuerza. Si el paquete está instalado en un ``site-packages`` de solo lectura (instalación
    del sistema, imagen de contenedor) la carpeta del paquete no admite la descarga: se usa la caché del usuario."""
    forzada = os.environ.get("TALOS_WEIGHTS_DIR")
    if forzada:
        return Path(forzada)
    junto = Path(__file__).resolve().parent / "_weights"
    if junto.is_dir() or os.access(junto.parent, os.W_OK):
        return junto
    base = os.environ.get("LOCALAPPDATA") if os.name == "nt" else os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "talosbrowser" / "weights"


# --------------------------------------------------------------------------- #
# Descarga verificada (sha256 fijado en código + HTTPS-only + escritura atómica)
# --------------------------------------------------------------------------- #
class ErrorPeso(TalosError, RuntimeError):
    """Fallo al descargar/verificar un peso del detector."""


def _sha256_archivo(ruta: Path) -> str:
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        while bloque := f.read(_CHUNK):
            h.update(bloque)
    return h.hexdigest()


def _exigir_https(url: str) -> None:
    if not url.lower().startswith("https://"):
        raise ErrorPeso(f"esquema no permitido (solo HTTPS): {url!r}")


def _cargable_ort(ruta: Path) -> None:
    """Verifica que ORT abre el .onnx (carga real antes de publicar)."""
    if ort is None:
        return
    opciones = ort.SessionOptions()
    opciones.log_severity_level = 3
    ort.InferenceSession(ruta.read_bytes(), sess_options=opciones,
                         providers=["CPUExecutionProvider"])


def ensure_weights(key: str = _DEFAULT_MODEL, *, dir_destino: Path | None = None) -> Path:
    """Garantiza el peso ``key`` en disco, verificado por sha256 FIJADO EN CÓDIGO.

    Si el archivo ya existe y su sha coincide, lo reutiliza. Si no, descarga de la release OFICIAL de
    Megvii (HTTPS), a un temporal, verifica sha256 + carga real con ORT y publica atómicamente
    (``os.replace``). Lanza ``ErrorPeso`` si no se puede materializar un binario legítimo.
    """
    if key not in _PESOS:
        raise KeyError(f"peso desconocido: {key!r}. Válidos: {sorted(_PESOS)}")
    peso = _PESOS[key]
    carpeta = dir_destino or _weights_dir()
    carpeta.mkdir(parents=True, exist_ok=True)
    final = carpeta / peso.archivo

    if final.exists():
        try:
            if _sha256_archivo(final) == peso.sha256:
                return final
        except OSError:
            pass  # relee/re-descarga abajo

    url = _RELEASE + peso.archivo
    _exigir_https(url)
    tmp = carpeta / (peso.archivo + ".parcial")
    try:
        peticion = urllib.request.Request(url, headers=_HEADERS)
        h = hashlib.sha256()
        # _exigir_https ya restringió el esquema a HTTPS (no file:/ftp:).
        with urllib.request.urlopen(peticion, timeout=_TIMEOUT_SOCKET) as r, open(tmp, "wb") as f:  # nosec B310
            while bloque := r.read(_CHUNK):
                f.write(bloque)
                h.update(bloque)
        sha = h.hexdigest()
        if sha != peso.sha256:
            raise ErrorPeso(f"{peso.archivo}: sha256 {sha[:12]}... ≠ fijado {peso.sha256[:12]}... "
                            f"— posible peso manipulado, se rechaza")
        _cargable_ort(tmp)  # carga real antes de publicar
        os.replace(tmp, final)  # atómico: el destino solo aparece ya verificado
        return final
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------- #
# Resultado y detector
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DetectResult:
    boxes: list[tuple[float, float, float, float, float, int]]  # (x0,y0,x1,y1,score,cls_int)
    width: int
    height: int


class ObjectDetector:
    """YOLOX sobre ONNX Runtime (CPU). Sesión ORT ÚNICA por instancia (``run`` es thread-safe) —
    NO crear sesión por hilo. ``input_size`` se LEE de la sesión."""

    def __init__(self, session, input_name: str, input_size: tuple[int, int],
                 *, score_thr: float = 0.05, nms_thr: float = 0.45):
        # score_thr aquí es un PISO bajo (para no tirar recall antes de tiempo); el umbral operativo
        # lo aplica el caller (RecaptchaV2Solver.det_score_thr, fijado por el sweep de COCO-synth).
        self._session = session
        self._input_name = input_name
        self.input_size = input_size            # (H, W)
        self.score_thr = score_thr
        self.nms_thr = nms_thr

    # ---- preprocesado PURO (letterbox YOLOX; BGR, sin /255) ---------------- #
    @staticmethod
    def _preproc(img_bgr, input_size: tuple[int, int]):
        """``img_bgr`` HWC uint8 BGR → (tensor CHW float32 [3,H,W], ratio r). PURA (usa cv2/numpy)."""
        ih, iw = input_size
        h, w = img_bgr.shape[:2]
        r = min(ih / h, iw / w)
        nh, nw = int(h * r), int(w * r)          # truncación (idéntico a YOLOX preproc)
        padded = np.ones((ih, iw, 3), dtype=np.uint8) * 114
        if nh > 0 and nw > 0:
            resized = cv2.resize(img_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR).astype(np.uint8)
            padded[:nh, :nw] = resized
        chw = padded.transpose(2, 0, 1)          # HWC → CHW
        return np.ascontiguousarray(chw, dtype=np.float32), r

    # ---- decode del grafo crudo PURO (grid + strides) --------------------- #
    @staticmethod
    def _demo_postprocess(outputs, input_size: tuple[int, int]):
        """``outputs`` (num_anchors, 85) del grafo → mismas filas con xywh en px de ENTRADA.

        None si el nº de anclas no casa con strides (8,16,32) (p.ej. un modelo p6) → degradar. PURA.
        """
        strides = (8, 16, 32)
        grids = []
        expanded = []
        for stride in strides:
            hsize = input_size[0] // stride
            wsize = input_size[1] // stride
            xv, yv = np.meshgrid(np.arange(wsize), np.arange(hsize))
            grid = np.stack((xv, yv), 2).reshape(-1, 2)
            grids.append(grid)
            expanded.append(np.full((grid.shape[0], 1), stride))
        grid_all = np.concatenate(grids, 0)
        stride_all = np.concatenate(expanded, 0)
        if grid_all.shape[0] != outputs.shape[0]:
            return None
        out = outputs.astype(np.float32, copy=True)
        out[:, :2] = (out[:, :2] + grid_all) * stride_all
        out[:, 2:4] = np.exp(out[:, 2:4]) * stride_all
        return out

    # ---- NMS PURO (IoU) --------------------------------------------------- #
    @staticmethod
    def _nms(boxes, scores, nms_thr: float) -> list[int]:
        """NMS clásico por IoU. Devuelve índices (en el orden de entrada) a conservar. PURA."""
        n = boxes.shape[0]
        if n == 0:
            return []
        x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
        areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
        order = scores.argsort()[::-1]
        keep: list[int] = []
        while order.size > 0:
            i = int(order[0])
            keep.append(i)
            if order.size == 1:
                break
            rest = order[1:]
            xx1 = np.maximum(x1[i], x1[rest])
            yy1 = np.maximum(y1[i], y1[rest])
            xx2 = np.minimum(x2[i], x2[rest])
            yy2 = np.minimum(y2[i], y2[rest])
            inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
            iou = inter / (areas[i] + areas[rest] - inter + 1e-9)
            order = rest[np.where(iou <= nms_thr)[0]]
        return keep

    # ---- inferencia ------------------------------------------------------- #
    def detect(self, png: bytes, target_ids: set[int] | None = None) -> DetectResult:
        """PNG (screenshot de la grilla) → cajas. Filtra a ``target_ids`` si se dan. Nunca lanza."""
        if cv2 is None or np is None:
            return DetectResult([], 0, 0)
        try:
            arr = np.frombuffer(png, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)  # BGR (convención YOLOX). None si bytes malos.
            if img is None:
                return DetectResult([], 0, 0)
            h, w = int(img.shape[0]), int(img.shape[1])
            tensor, r = self._preproc(img, self.input_size)
            out = self._session.run(None, {self._input_name: tensor[None, :, :, :]})[0]
            decoded = self._demo_postprocess(np.asarray(out)[0], self.input_size)
            if decoded is None:
                return DetectResult([], w, h)
            xywh = decoded[:, :4]
            scores_all = decoded[:, 4:5] * decoded[:, 5:]      # obj * cls → (num, 80)
            xyxy = np.empty_like(xywh)
            xyxy[:, 0] = xywh[:, 0] - xywh[:, 2] / 2.0
            xyxy[:, 1] = xywh[:, 1] - xywh[:, 3] / 2.0
            xyxy[:, 2] = xywh[:, 0] + xywh[:, 2] / 2.0
            xyxy[:, 3] = xywh[:, 1] + xywh[:, 3] / 2.0
            xyxy /= r
            cls_ids = scores_all.argmax(axis=1)
            cls_scores = scores_all.max(axis=1)
            keep = cls_scores >= self.score_thr
            if target_ids is not None:
                want = np.array(sorted(target_ids), dtype=np.int64)
                keep &= np.isin(cls_ids, want)
            boxes: list[tuple[float, float, float, float, float, int]] = []
            if keep.any():
                b, s, c = xyxy[keep], cls_scores[keep], cls_ids[keep]
                for cid in np.unique(c):
                    m = c == cid
                    bm, sm = b[m], s[m]
                    for j in self._nms(bm, sm, self.nms_thr):
                        x0, y0, x1, y1 = bm[j]
                        boxes.append((
                            float(max(0.0, min(x0, w))), float(max(0.0, min(y0, h))),
                            float(max(0.0, min(x1, w))), float(max(0.0, min(y1, h))),
                            float(sm[j]), int(cid),
                        ))
            boxes.sort(key=lambda t: t[4], reverse=True)
            return DetectResult(boxes, w, h)
        except Exception:  # noqa: BLE001 — degradación limpia: el caller cae a Qwen
            return DetectResult([], 0, 0)


# --------------------------------------------------------------------------- #
# Singleton perezoso por proceso
# --------------------------------------------------------------------------- #
_LOCK = threading.Lock()
_DEFAULT: ObjectDetector | None = None
_DEFAULT_INTENTADO = False


def _construir_default(allow_download: bool = True) -> ObjectDetector | None:
    if ort is None or cv2 is None or np is None:
        return None
    key = (os.environ.get("TALOS_DETECTOR_MODEL", "").strip() or _DEFAULT_MODEL)
    if key not in _PESOS:
        key = _DEFAULT_MODEL
    ruta_env = os.environ.get("TALOS_DETECTOR_WEIGHTS", "").strip()
    try:
        if ruta_env:
            ruta = Path(ruta_env)
            if not ruta.exists():
                return None
        else:
            ruta = _weights_dir() / _PESOS[key].archivo
            if ruta.exists():
                # Un archivo ya presente se carga SOLO si su sha256 es el fijado en código (antes se abría sin
                # comprobar: un peso cambiado o corrupto en la carpeta entraba a ORT sin que nadie lo notara).
                try:
                    if _sha256_archivo(ruta) != _PESOS[key].sha256:
                        raise ErrorPeso(f"{ruta.name}: sha256 distinto del fijado")
                except (OSError, ErrorPeso):
                    if not allow_download:
                        return None
                    ruta = ensure_weights(key)       # lo vuelve a bajar y verificar (publica atómicamente)
            else:
                if not allow_download:          # egreso con política (proxy/require_proxy): urllib no la honra
                    return None
                # Materializa (descarga verificada) SOLO si falta; si no hay red, degrada a None.
                ruta = ensure_weights(key)
        opciones = ort.SessionOptions()
        opciones.log_severity_level = 3
        session = ort.InferenceSession(str(ruta), sess_options=opciones,
                                       providers=["CPUExecutionProvider"])
        entrada = session.get_inputs()[0]
        forma = entrada.shape  # [1,3,H,W]
        ih = forma[2] if isinstance(forma[2], int) and forma[2] > 0 else _PESOS[key].input_size
        iw = forma[3] if isinstance(forma[3], int) and forma[3] > 0 else _PESOS[key].input_size
        return ObjectDetector(session, entrada.name, (int(ih), int(iw)))
    except Exception:  # noqa: BLE001 — cualquier fallo (red, ORT, peso) → sin detector
        return None


def get_default_detector(*, force_reload: bool = False, allow_download: bool = True) -> ObjectDetector | None:
    """Detector por defecto (singleton perezoso). ``None`` si falta ORT/cv2/pesos → el solver usa Qwen.

    Thread-safe. Cachea el resultado (éxito o None) para no reintentar red en cada consulta.
    ``allow_download=False``: si los pesos no están en disco NO los descarga (la descarga es ``urllib`` directo, sin
    el proxy de Talos) y devuelve ``None`` SIN cachearlo (otro llamador sin esa restricción puede descargarlos).
    """
    global _DEFAULT, _DEFAULT_INTENTADO
    with _LOCK:
        if force_reload:
            _DEFAULT = None
            _DEFAULT_INTENTADO = False
        if not _DEFAULT_INTENTADO:
            det = _construir_default(allow_download)
            if det is None and not allow_download:
                return None
            _DEFAULT = det
            _DEFAULT_INTENTADO = True
        return _DEFAULT
