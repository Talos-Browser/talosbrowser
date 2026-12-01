from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable, Optional

from playwright.sync_api import Page


class Source(ABC):
    """Contrato de una fuente verificable. Subclasea uno por portal.

    Flujo que Talos ejecuta por consulta:
        navigate(page, query)  -> ir a la página y llenar la consulta (NO enviar)
        [si hay captcha, Talos lo resuelve y lo envía automáticamente]
        submit(page)           -> enviar la consulta SOLO si no había captcha
        success_check()         -> (opcional) cómo validar que fue aceptada
        extract(page)          -> devolver el resultado
    """

    name: str = "source"
    start_url: str = ""
    identity: str = "default"  # qué sesión/perfil persistente reutilizar
    requires_captcha: bool = True  # False = portal sin captcha; Talos omite el detector
                                   # (evita falsos positivos del detector genérico)

    @abstractmethod
    def navigate(self, page: Page, query: str) -> None:
        """Navegar y llenar la consulta. No enviar todavía."""

    def submit(self, page: Page) -> None:
        """Enviar la consulta cuando NO hay captcha. Override si hace falta."""

    def success_check(self) -> Optional[Callable[[Page], bool]]:
        """Predicado opcional: ¿la consulta/captcha fue aceptada?"""
        return None

    @abstractmethod
    def extract(self, page: Page) -> Any:
        """Extraer el resultado de la página tras una consulta exitosa."""
