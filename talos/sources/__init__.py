"""Fuentes verificables. Subclasea :class:`Source` (una por sitio) y regístralas en
``Talos(sources=[...])``.

TalosBrowser es una librería de **propósito general**: NO incluye fuentes concretas de ningún
dominio. Escribe la tuya heredando de :class:`Source`, o genera un borrador con
``talos draft <url> <nombre>``. Ver ``examples/`` para un ejemplo mínimo.
"""
from .base import Source

#: Fuentes incluidas con la librería. VACÍO a propósito: Talos es genérico; el dominio lo aportas tú
#: (o un paquete de fuentes aparte). ``talos sources`` lo lista.
BUILTIN_SOURCES: list = []

__all__ = ["Source", "BUILTIN_SOURCES"]
