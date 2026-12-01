from __future__ import annotations

from typing import Protocol, Type, TypeVar, runtime_checkable

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


@runtime_checkable
class VisionModel(Protocol):
    """Cualquier modelo capaz de leer una imagen (captcha, documento)."""

    def read_captcha(self, image: bytes, hint: str | None = None) -> str:
        ...


@runtime_checkable
class FieldVisionModel(Protocol):
    """Modelo que lee el valor de un CAMPO en una imagen sin alterar el texto (≠ captcha). Opcional: la
    escalera cae a ``read_captcha`` si el modelo no lo implementa."""

    def read_field(self, image: bytes, description: str) -> str:
        ...


@runtime_checkable
class ExtractionModel(Protocol):
    """Cualquier modelo capaz de extraer datos estructurados a un schema Pydantic."""

    def extract(self, content: str, schema: Type[T], instruction: str | None = None) -> T:
        ...
