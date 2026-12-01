"""Raíz común de las excepciones propias de Talos.

``except TalosError`` atrapa cualquier error que Talos lance a propósito (cuenta, perfil, egreso HTTP, evidencia,
libro de envíos...). Cada excepción propia hereda de ``TalosError`` ADEMÁS de su base de siempre
(``RuntimeError``, ``TimeoutError``...), de modo que ningún ``except`` existente cambia de comportamiento.
"""
from __future__ import annotations


class TalosError(Exception):
    """Base de todas las excepciones propias de Talos."""
