from __future__ import annotations


import logging
from typing import Callable, Optional, Protocol, runtime_checkable

from ..models.base import VisionModel


# Tope de una respuesta de captcha de texto: los reales son de 3 a ~12 caracteres; una «respuesta» de cientos (el
# volcado de un OCR sobre una imagen sucia, la disculpa de un modelo) no es un captcha leído.
MAX_RESPUESTA = 32


def respuesta_valida(answer: object) -> Optional[str]:
    """La respuesta de un solver ya limpia, o ``None`` si no puede ser la lectura de un captcha de texto (RN-02: un
    captcha no leído nunca se convierte en éxito). Válida: ``str``, sin espacios en los extremos, de 1 a
    ``MAX_RESPUESTA`` caracteres, todos imprimibles (un salto de línea, un carácter de control o un espacio de ancho
    cero no son parte de un captcha). El espacio ASCII sí vale: hay captchas de dos palabras, y una frase corta del
    modelo solo cuesta un intento, porque el éxito lo decide la página."""
    if not isinstance(answer, str):
        return None
    a = answer.strip()
    if not a or len(a) > MAX_RESPUESTA:
        return None
    if any(not ch.isprintable() or (ch.isspace() and ch != " ") for ch in a):
        return None
    return a


@runtime_checkable
class CaptchaSolver(Protocol):
    """Un peldaño de la escalera de resolución."""
    name: str
    def handles(self, kind: str) -> bool: ...
    def solve(self, image: bytes, kind: str) -> Optional[str]: ...


class OcrSolver:
    """OCR clásico (Tesseract + OpenCV). Sin LLM: gratis, local, instantáneo.
    Sirve para captcha de texto LIMPIO; falla con mucho ruido (ahí cae al siguiente peldaño)."""
    name = "ocr"

    def __init__(self, lang: str = "eng"):
        self.lang = lang

    def handles(self, kind: str) -> bool:
        return kind == "texto"

    def solve(self, image: bytes, kind: str) -> Optional[str]:
        try:
            import cv2
            import numpy as np
            import pytesseract
        except ImportError:
            return None  # extra [ocr] no instalado -> se salta este peldaño
        try:
            arr = np.frombuffer(image, np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_GRAYSCALE)
            img = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
            img = cv2.medianBlur(img, 3)
            whitelist = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
            txt = pytesseract.image_to_string(
                img, lang=self.lang,
                config=f"--psm 8 -c tessedit_char_whitelist={whitelist}")
            txt = "".join(txt.split())
            return txt or None
        except Exception as _exc:
            logging.getLogger("talos.captcha.solvers").debug("solver OCR falló (%s)", type(_exc).__name__)
            return None


class VisionSolver:
    """Resuelve captcha de texto con un modelo de visión (Qwen local, etc.)."""
    name = "vision"

    def __init__(self, model: VisionModel):
        self.model = model

    def handles(self, kind: str) -> bool:
        return kind == "texto"

    def solve(self, image: bytes, kind: str) -> Optional[str]:
        try:
            return self.model.read_captcha(image) or None
        except Exception as _exc:
            logging.getLogger("talos.captcha.solvers").debug("solver de visión falló (%s)", type(_exc).__name__)
            return None


class HumanSolver:
    """Último recurso (human-in-the-loop): delega a un callback que muestra la
    imagen y devuelve lo que el humano escribió. Solo se invoca con captchas de TEXTO (imagen que se transcribe):
    para reCAPTCHA/hCaptcha el motor devuelve ``requiere_servicio`` ANTES de llamar a ningún solver, así que
    este callback no llega a ver esos desafíos."""
    name = "human"

    def __init__(self, callback: Callable[[bytes, str], str]):
        self.callback = callback

    def handles(self, kind: str) -> bool:
        return True  # acepta cualquier tipo

    def solve(self, image: bytes, kind: str) -> Optional[str]:
        try:
            return self.callback(image, kind) or None
        except Exception as _exc:
            logging.getLogger("talos.captcha.solvers").debug("solver humano falló (%s)", type(_exc).__name__)
            return None
