"""Cierre de pestañas que no se cuelga.

Medido (Chromium de Playwright 1.61, conectado por ``cdp_url``, py3.10 y 3.12): si la pestaña acaba de fallar una
navegación y queda en ``chrome-error://``, Chromium IGNORA un ``Target.closeTarget`` pedido en ese instante (la
pestaña sigue viva en ``/json/list``) y ``page.close()`` espera sin plazo un cierre que no llega. Con el navegador
lanzado por Playwright no pasa. Pasado un instante (0,3 s bastan) el mismo cierre sí funciona, y
``page.close(run_before_unload=True)`` no espera el cierre, así que se repite con plazo hasta ver la pestaña cerrada.
Una página de error de Chromium no tiene manejadores ``beforeunload``: usarlo ahí no deja diálogos pendientes.
"""
from __future__ import annotations

from time import monotonic
from typing import Any

PLAZO_CIERRE_S = 10.0     # tope para ver cerrada una pestaña de error; vencido, se deja y no se espera más


def _en_pagina_de_error(page: Any) -> bool:
    try:
        url = page.url
    except Exception:  # noqa: BLE001 — pestaña o navegador muertos
        return False
    return isinstance(url, str) and url.startswith("chrome-error:")


def cerrar_pestana(page: Any, plazo_s: float = PLAZO_CIERRE_S) -> None:
    """Cierra ``page`` sin lanzar y sin colgarse. Una pestaña normal se cierra como siempre (``page.close()``); una en
    ``chrome-error://`` se cierra con reintentos y un plazo (ver el módulo). Si el plazo vence, la pestaña queda
    abierta en el navegador: un hueco en el navegador ajeno, no un cuelgue del préstamo."""
    if not _en_pagina_de_error(page):
        try:
            page.close()
        except Exception:  # noqa: BLE001 — cerrar es best-effort (navegador muerto)
            pass
        return
    fin = monotonic() + max(0.0, plazo_s)
    while True:
        try:
            page.close(run_before_unload=True)
            page.wait_for_timeout(250)          # deja correr el bucle de Playwright y a Chromium asentar la página
            if page.is_closed():
                return
        except Exception:  # noqa: BLE001 — TargetClosedError al cerrarse, o navegador muerto: no hay nada que esperar
            return
        if monotonic() >= fin:
            return
