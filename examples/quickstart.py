"""Ejemplo mínimo de TalosBrowser.

TalosBrowser es de PROPÓSITO GENERAL: no trae fuentes concretas — defines la tuya heredando de
`Source` (navigate → extract). En sitios CON captcha, Talos lo resuelve solo entre navigate() y
extract() si le pasas un modelo de visión (`model=`, p.ej. Qwen/Ollama). Aquí una demo SIN captcha
contra quotes.toscrape.com (un sitio hecho para practicar scraping).

Requisitos:
    pip install -e ".[vision]"
    playwright install chromium
"""
from playwright.sync_api import Page

from talos import Config, Headless, Talos
from talos.sources.base import Source


class MiFuente(Source):
    name = "mi_fuente"
    start_url = "https://quotes.toscrape.com/"
    requires_captcha = False  # sitio sin captcha; en uno con captcha, pásale model= a Talos

    def navigate(self, page: Page, query: str) -> None:
        page.goto(self.start_url)
        page.wait_for_load_state("networkidle")

    def extract(self, page: Page):
        return page.eval_on_selector_all(".quote .text", "els => els.map(e => e.textContent)")


talos = Talos(sources=[MiFuente()], config=Config(headless=Headless.INVISIBLE))
res = talos.run("mi_fuente", "")   # esta fuente no usa el query

print("ok:", res.ok, "| intentos captcha:", res.captcha_attempts)
print("data:", res.data)
if res.evidence:
    print("evidencia:", res.evidence.screenshot_path, "| sha256:", res.evidence.sha256)
