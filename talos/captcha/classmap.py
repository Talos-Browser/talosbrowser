"""Mapa palabra-del-reto → clase(s) COCO — PURO (sin red, sin modelo, sin numpy).

El detector self-hosted (``objectdet.ObjectDetector``, YOLOX/ONNX) razona en las **80 clases
COCO contiguas** (0..79). La mayoría de las clases del reCAPTCHA v2 de imágenes SON clases COCO
estándar (car, bus, truck, motorcycle, bicycle, traffic light, fire hydrant, boat, ...): para esas,
detectar cajas sobre la grilla COMPLETA y mapear caja→celda RESUELVE el 4x4 de SEGMENTACIÓN que el
clasificador por-celda no puede (muro matemático 0.85^16 ≈ 7 %).

Este módulo traduce el texto del reto (ES/EN, con o sin acentos, singular/plural) al conjunto de
ids COCO que hay que buscar. Contrato canónico (Decisión de integración #1):

    classes_for_instruction(instr) -> set[int] | None

- ``set[int]``  → hay clase(s) COCO soportada(s): el runtime intenta el detector (Tier-1).
- ``None``      → clase NO-COCO (crosswalk/stairs/chimney/bridge/palm tree/mountain/tractor) o
                  instrucción desconocida → el runtime NO usa el detector y cae a Qwen Set-of-Mark
                  (preserva el fallback; jamás inventa celdas → RN-02 intacto).

``recaptcha_classes`` es un alias del mismo callable (lo consume el harness de eval). ``COCO_CLASSES``
exporta los 80 nombres en el orden contiguo de YOLOX (para traducir int→nombre al reportar).
"""
from __future__ import annotations

import unicodedata

# --------------------------------------------------------------------------- #
# 80 clases COCO en el orden CONTIGUO de YOLOX (coco_classes.py de Megvii).
# El índice de la lista == el id de clase que emite el detector (0..79).
# --------------------------------------------------------------------------- #
COCO_CLASSES: tuple[str, ...] = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat",
    "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack",
    "umbrella", "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball",
    "kite", "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket",
    "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair",
    "couch", "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator",
    "book", "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
)

# ids útiles (legibilidad)
_BICYCLE, _CAR, _MOTORCYCLE, _BUS, _TRUCK, _BOAT = 1, 2, 3, 5, 7, 8
_TRAFFIC_LIGHT, _FIRE_HYDRANT, _STOP_SIGN, _PARKING_METER = 9, 10, 11, 12

# Unión "vehículos" — reCAPTCHA "vehicles"/"vehículos" pide TODO lo que rueda a motor.
_VEHICULOS = frozenset({_CAR, _MOTORCYCLE, _BUS, _TRUCK})

# --------------------------------------------------------------------------- #
# Frases MULTI-palabra (se buscan como subcadena sobre el texto normalizado).
# Orden: no importa (se UNEN todas las que casen).
# --------------------------------------------------------------------------- #
_PHRASES: tuple[tuple[str, frozenset[int]], ...] = (
    ("traffic light", frozenset({_TRAFFIC_LIGHT})),
    ("fire hydrant", frozenset({_FIRE_HYDRANT})),
    ("boca de incendio", frozenset({_FIRE_HYDRANT})),
    ("bocas de incendio", frozenset({_FIRE_HYDRANT})),
    ("parking meter", frozenset({_PARKING_METER})),
    ("stop sign", frozenset({_STOP_SIGN})),
    ("senal de pare", frozenset({_STOP_SIGN})),
    ("senales de pare", frozenset({_STOP_SIGN})),
    ("senal de alto", frozenset({_STOP_SIGN})),
)

# --------------------------------------------------------------------------- #
# Palabras SUELTAS (forma singular canónica → ids). El lookup prueba el token
# exacto y, si no está, el token sin 's' y sin 'es' (plural español/inglés).
# Se enumeran las raíces; NO se incluye ninguna clase no soportada a propósito
# (p.ej. NO 'cebra'/'zebra': "paso de cebra" = crosswalk, NO el animal → None).
# --------------------------------------------------------------------------- #
_WORDS: dict[str, frozenset[int]] = {
    # bicicleta
    "bicicleta": frozenset({_BICYCLE}), "bici": frozenset({_BICYCLE}),
    "bicycle": frozenset({_BICYCLE}), "bike": frozenset({_BICYCLE}),
    # coche/carro (NO camión)
    "coche": frozenset({_CAR}), "carro": frozenset({_CAR}), "auto": frozenset({_CAR}),
    "automovil": frozenset({_CAR}), "car": frozenset({_CAR}), "taxi": frozenset({_CAR}),
    # motocicleta
    "moto": frozenset({_MOTORCYCLE}), "motocicleta": frozenset({_MOTORCYCLE}),
    "motorcycle": frozenset({_MOTORCYCLE}), "motorbike": frozenset({_MOTORCYCLE}),
    # bus (exacto para no colisionar con 'auto' dentro de 'autobus')
    "bus": frozenset({_BUS}), "autobus": frozenset({_BUS}), "omnibus": frozenset({_BUS}),
    "colectivo": frozenset({_BUS}),
    # camión
    "camion": frozenset({_TRUCK}), "truck": frozenset({_TRUCK}),
    # barco/bote
    "barco": frozenset({_BOAT}), "bote": frozenset({_BOAT}), "boat": frozenset({_BOAT}),
    "lancha": frozenset({_BOAT}), "ship": frozenset({_BOAT}),
    # semáforo (traffic light va también como frase)
    "semaforo": frozenset({_TRAFFIC_LIGHT}),
    # hidrante (fire hydrant va también como frase)
    "hidrante": frozenset({_FIRE_HYDRANT}),
    # parquímetro
    "parquimetro": frozenset({_PARKING_METER}),
    # señal de pare (token suelto)
    "pare": frozenset({_STOP_SIGN}),
    # vehículos (unión)
    "vehiculo": _VEHICULOS, "vehicle": _VEHICULOS,
}


def _normalizar(texto: str) -> str:
    """minúsculas + sin acentos + espacios colapsados. PURA, nunca lanza."""
    if not texto:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(texto).lower())
    sin_acentos = "".join(c for c in nfkd if not unicodedata.combining(c))
    return " ".join(sin_acentos.split())


def _tokens(norm: str) -> list[str]:
    """Palabras alfanuméricas del texto normalizado (separa por cualquier no-alfanumérico)."""
    out: list[str] = []
    actual: list[str] = []
    for ch in norm:
        if ch.isalnum():
            actual.append(ch)
        elif actual:
            out.append("".join(actual))
            actual = []
    if actual:
        out.append("".join(actual))
    return out


def _lookup_token(token: str) -> frozenset[int] | None:
    """Busca un token: exacto, luego sin 's', luego sin 'es' (plural)."""
    if token in _WORDS:
        return _WORDS[token]
    if len(token) > 1 and token.endswith("s"):
        base = token[:-1]
        if base in _WORDS:
            return _WORDS[base]
    if len(token) > 2 and token.endswith("es"):
        base = token[:-2]
        if base in _WORDS:
            return _WORDS[base]
    return None


def classes_for_instruction(instr: str) -> set[int] | None:
    """Traduce la instrucción del reto al conjunto de ids COCO a buscar, o ``None``.

    PURA y tolerante. ``None`` = NO hay clase COCO soportada (clase no-COCO o desconocida) →
    el runtime NO usa el detector y cae a Qwen Set-of-Mark (preserva el fallback, RN-02).
    """
    norm = _normalizar(instr)
    if not norm:
        return None
    encontrados: set[int] = set()
    # 1) Frases multi-palabra (subcadena).
    for frase, ids in _PHRASES:
        if frase in norm:
            encontrados |= ids
    # 2) Palabras sueltas (token exacto / plural).
    for token in _tokens(norm):
        ids_tok = _lookup_token(token)
        if ids_tok:
            encontrados |= ids_tok
    return encontrados or None


# Alias para el harness de eval (Decisión de integración #1: una sola fuente de verdad).
recaptcha_classes = classes_for_instruction
