"""Asistente de autoría: abre una URL, la inspecciona y REDACTA el borrador de un
Source. No lo hace solo — deja TODOs claros para que tú lo afines. 'Facilita mucho'."""
from __future__ import annotations

import re
from typing import Any

from .browser import TalosBrowser
from .config import Config
from .inspect import inspect_page

_TEMPLATE = '''from __future__ import annotations

from playwright.sync_api import Page

from talos import locators as L
from talos.sources.base import Source


class {cls}(Source):
    """{title}
    Borrador autogenerado por `talos draft`. Revisa los TODO.
    """
    name = "{name}"
    start_url = "{url}"
    identity = "{name}"

    def navigate(self, page: Page, query: str) -> None:
        page.goto(self.start_url)
        page.wait_for_load_state("networkidle")
{fills}

    def success_check(self):
        # TODO: ¿cómo sabes que la consulta fue aceptada? (ej. apareció un panel)
        return None

    def extract(self, page: Page):
        # TODO: parsear el resultado real (tabla, certificado, etc.)
        return {{"raw_text": page.inner_text("body")[:2000]}}
'''


def _classname(name: str) -> str:
    parts = [p for p in re.split(r"[^a-zA-Z0-9]", name) if p]
    return "".join(p.capitalize() for p in parts) or "MiFuente"


def _text_inputs(info: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    for form in info.get("forms", []):
        for i in form.get("inputs", []):
            if i.get("tag") != "input":
                continue
            if i.get("type") in ("hidden", "submit", "button", "checkbox", "radio"):
                continue
            lbl = i.get("label") or i.get("placeholder") or i.get("name") or i.get("id")
            if lbl:
                labels.append(lbl.strip())
    return labels


def draft_from_inspection(url: str, name: str, info: dict[str, Any]) -> str:
    """Genera el código del Source a partir de una inspección ya hecha (determinista)."""
    inputs = _text_inputs(info)
    lines: list[str] = []
    if inputs:
        lines.append(f'        L.smart_fill(page, "{inputs[0]}", query)  # campo de consulta')
        for extra in inputs[1:3]:
            lines.append(f'        # L.smart_fill(page, "{extra}", "...")  # TODO si aplica')
    else:
        lines.append("        # TODO: no se detectaron inputs de texto; ajusta a mano")
    # botón de envío sugerido
    btn = None
    for form in info.get("forms", []):
        for b in form.get("buttons", []):
            if b.get("text"):
                btn = b["text"].strip()
                break
        if btn:
            break
    if btn:
        lines.append('        # El captcha (si lo hay) se resuelve y envía solo.')
        lines.append('        # Si NO hay captcha, descomenta para enviar:')
        lines.append(f'        # L.smart_click(page, "{btn}")')
    cap = info.get("captcha", {})
    if cap.get("present"):
        lines.append(f'        # NOTA: captcha detectado ({cap.get("kind")}). Talos lo maneja automáticamente.')
    return _TEMPLATE.format(
        cls=_classname(name), name=name, url=url,
        title=info.get("title", "")[:80] or url,
        fills="\n".join(lines),
    )


def draft_source(url: str, name: str, config: Config | None = None) -> str:
    """Abre la URL en el navegador headed-invisible, la inspecciona y devuelve el
    código de un Source de borrador listo para pegar en talos/sources/."""
    config = config or Config()
    with TalosBrowser(config) as browser:
        with browser.context(name) as ctx:
            page = ctx.new_page()
            page.goto(url)
            page.wait_for_load_state("networkidle")
            info = inspect_page(page)
    return draft_from_inspection(url, name, info)
