"""Qué paquete de driver usa Talos: ``patchright`` si se puede importar, si no ``playwright``.

La variable de entorno ``TALOS_DRIVER`` lo fija: ``playwright`` usa Playwright aunque patchright esté instalado (con
patchright y ventana, una página con iframes no llega a ``load``; docs/GUIA.md,«Patchright»), ``patchright`` lo exige (si
no está, el import falla con su error) y vacío o ``auto`` es lo de siempre. Se lee una vez por proceso: la usan
``talos.browser``, ``talos.puente`` y ``config.playwright_features``, que deben coincidir."""

from __future__ import annotations

import functools
import os

DRIVERS = ("playwright", "patchright")


@functools.lru_cache(maxsize=1)
def elegido() -> str:
    """``"patchright"`` o ``"playwright"``. Un valor de ``TALOS_DRIVER`` que no sea uno de esos (ni ``auto``) da
    ``ValueError``: un error de escritura no debe caer en silencio al otro driver."""
    pedido = (os.environ.get("TALOS_DRIVER") or "").strip().lower()
    if pedido in DRIVERS:
        return pedido
    if pedido not in ("", "auto"):
        raise ValueError(f"TALOS_DRIVER={pedido!r} no es válido: use 'playwright', 'patchright' o 'auto' (o no la "
                         "defina)")
    try:
        import patchright.sync_api  # noqa: F401  # type: ignore
    except ImportError:
        return "playwright"
    return "patchright"
