"""Bloqueo de recursos (velocidad L3, opt-in: ``Config.block_resources`` o ``TalosBrowser.context(block_resources=)``).

Aborta los tipos de recurso indicados (``image``/``media``/``font``) y deja pasar el resto con ``route.fallback()``
para componer con otras rutas. Se instala a nivel de CONTEXTO (``context.route``), así cubre todas las pestañas y
los popups. Lleva la cuenta de lo bloqueado (``blocked`` por tipo y ``total``) para que el bloqueo no sea
silencioso: si el dato no aparece, quien llama puede ver que hubo recursos abortados.

Medido con Playwright 1.61 + Chromium (``tests/test_browser_real.py``):

* **Activar ``route`` desactiva la caché HTTP** de todo el contexto (o la página), con cualquier patrón: con la ruta
  puesta, una hoja de estilos y un script con ``Cache-Control: max-age=3600`` se piden de nuevo en CADA carga; sin
  ruta se piden una vez. Por eso bloquear puede EMPEORAR páginas ligeras con recursos cacheables, y sigue opt-in.
* Las rutas de PÁGINA corren antes que las del contexto, y una ruta de página que llama ``continue_()`` esconde la
  petición al bloqueador de contexto (solo ``fallback()`` la deja seguir).
"""
from __future__ import annotations

import threading
from typing import Iterable


def normalize_types(types) -> tuple[str, ...]:
    """``("Image", "font")`` → ``("image", "font")``; un str suelto vale como un solo tipo; ``None``/vacío → ``()``."""
    if not types:
        return ()
    if isinstance(types, str):
        types = (types,)
    out: list[str] = []
    for t in types:
        s = str(t).strip().lower()
        if s and s not in out:
            out.append(s)
    return tuple(out)


class ResourceBlocker:
    """Handler de ``route`` que aborta ``types`` y cuenta lo abortado. Es invocable: ``ctx.route("**/*", blocker)``."""

    def __init__(self, types: Iterable[str]):
        self.types = frozenset(normalize_types(tuple(types or ())))
        self.blocked: dict[str, int] = {}
        self._lock = threading.Lock()

    @property
    def total(self) -> int:
        with self._lock:
            return sum(self.blocked.values())

    def snapshot(self) -> dict[str, int]:
        """Copia de la cuenta por tipo (``{"image": 3}``)."""
        with self._lock:
            return dict(self.blocked)

    def __call__(self, route) -> None:
        try:
            rtype = (getattr(route.request, "resource_type", "") or "").lower()
            if rtype in self.types:
                route.abort()
                with self._lock:
                    self.blocked[rtype] = self.blocked.get(rtype, 0) + 1
            else:
                route.fallback()
        except Exception:  # noqa: BLE001 — nunca colgar la navegación desde una ruta
            try:
                route.fallback()
            except Exception:  # noqa: BLE001
                pass
