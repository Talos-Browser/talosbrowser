"""Ejemplo para el contenedor: UNA cuenta con su perfil persistente en /data.

El nombre de la cuenta llega por TALOS_CUENTA; el perfil (cookies, historial, cache) queda en
/data/.talos/profiles/<cuenta>/, que es el volumen de ESA cuenta: ninguna otra la ve.
Lo ejecuta docker-compose.yml; cambia la URL y los pasos por los de tu sitio.
"""
import os
import sys
from pathlib import Path

from talos import Config, Headless
from talos.browser import TalosBrowser

cuenta = os.environ.get("TALOS_CUENTA", "default")
url = os.environ.get("TALOS_URL", "data:text/html,<h1>hola</h1>")

cfg = Config(
    headless=Headless.INVISIBLE,                  # el entrypoint de la imagen levanta Xvfb
    storage_dir=Path("/data/.talos/profiles"),
    persist_session_cookies=True,                 # las cookies de sesion sobreviven al reinicio del contenedor
    seal_profile=True,                            # en el volumen, el perfil solo sellado (TALOS_SEAL_KEY_FILE); en
                                                  # claro solo en /dev/shm mientras corre (por eso shm_size en compose)
    chromium_sandbox=True,                        # el sandbox de Chromium: pide el seccomp-chromium.json del compose
    timezone=os.environ.get("TALOS_TZ", "America/Bogota"),   # TZ no llega a Chromium: va por Config
    locale=os.environ.get("TALOS_LOCALE", "es-CO"),
)
browser = TalosBrowser(cfg).start()
try:
    with browser.context(cuenta) as ctx:
        page = ctx.new_page()
        page.goto(url)
        print(f"cuenta={cuenta} titulo={page.title()!r} cookies={len(ctx.cookies())}")
finally:
    browser.stop()
sys.exit(0)
