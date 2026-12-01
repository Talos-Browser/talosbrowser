"""Verifica si un modelo (via endpoint OpenAI-compatible) realmente LEE imágenes.
Renderiza un texto conocido con Playwright y le pide al modelo que lo lea.
La API key se lee de entorno; NO se hardcodea."""
import os

from talos import Config
from talos.browser import TalosBrowser
from talos.models.openai_compat import OpenAICompatModel

KEY = os.environ["FIREWORKS_API_KEY"]
BASE = os.environ.get("FIREWORKS_BASE_URL", "https://api.fireworks.ai/inference/v1")
MODEL = os.environ.get("FIREWORKS_MODEL", "accounts/fireworks/models/qwen3p6-plus")

SECRET = "R7K9Qm"
HTML = (
    "<html><body style='margin:0'>"
    f"<div id='t' style='font:bold 64px monospace;letter-spacing:10px;"
    f"padding:40px;color:#111;background:#e8e8e8'>{SECRET}</div></body></html>"
)

with TalosBrowser(Config()) as b:
    with b.context("vischeck") as ctx:
        page = ctx.new_page()
        page.set_content(HTML)
        img = page.locator("#t").screenshot()

print(f"modelo: {MODEL}")
model = OpenAICompatModel(model=MODEL, base_url=BASE, api_key=KEY)
try:
    got = model.read_captcha(img)
    ok = got.strip().upper() == SECRET.upper()
    veredicto = "VISION OK ✔" if ok else "respondió pero NO coincide (¿no es de visión?)"
    print(f"esperado={SECRET!r}  leído={got!r}  -> {veredicto}")
except Exception as e:
    print(f"ERROR: {type(e).__name__}: {str(e)[:300]}")
