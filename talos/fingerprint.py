"""Identidades coherentes: fingerprints internamente consistentes y acordes a la geo del egreso.

Los detectores modernos no atrapan un campo suelto: atrapan la INCOHERENCIA entre campos. Un User-Agent de
Windows con ``navigator.platform = "MacIntel"``, un ``Accept-Language: es-CO`` con timezone ``America/New_York``,
un viewport más grande que la pantalla — cada contradicción es una señal. Este módulo genera **paquetes de
fingerprint coherentes por construcción** (se elige un PERFIL de dispositivo real y todas las sub-elecciones
salen de él) y ofrece un **validador** que verifica la consistencia.

Propiedades de diseño:

- **Determinista por identidad.** ``generate("acme", ...)`` da SIEMPRE el mismo fingerprint: una identidad debe
  verse igual a lo largo del tiempo (cambiar de huella entre sesiones es, en sí, una señal).
- **Acorde a la geo.** ``locale``/``timezone`` (que el operador fija según su proxy/pool) se respetan y se
  validan entre sí — la coherencia con el egreso es la parte que más se descuida.
- **Solo opciones NATIVAS de Playwright al aplicar** (``context_options``): user_agent, locale, timezone_id,
  viewport, screen, device_scale_factor. NO se inyectan overrides de ``navigator``/WebGL vía JS aquí: un override
  mal hecho es a su vez un delator (deja rastros detectables). Esa capa, hecha con cuidado, es el paso siguiente.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import List, Optional, Tuple


@dataclass(frozen=True)
class DeviceProfile:
    """Perfil de dispositivo COHERENTE: todo lo de aquí casa entre sí (SO, UA, GPU, pantallas típicas)."""
    key: str
    user_agent: str
    platform: str                       # navigator.platform
    ua_platform: str                    # UA-CH "Windows" | "macOS" | "Linux"
    os_token: str                       # substring que el UA DEBE contener (coherencia UA↔plataforma)
    screens: Tuple[Tuple[int, int], ...]
    gpus: Tuple[Tuple[str, str], ...]   # (webgl_vendor, webgl_renderer)


# Perfiles reales y compactos (Chrome estable). Cada uno es internamente consistente.
DEVICE_PROFILES: Tuple[DeviceProfile, ...] = (
    DeviceProfile(
        key="win10-chrome",
        user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        platform="Win32", ua_platform="Windows", os_token="Windows NT 10.0",
        screens=((1920, 1080), (1366, 768), (1536, 864), (2560, 1440)),
        gpus=(("Google Inc. (NVIDIA)",
               "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
              ("Google Inc. (Intel)",
               "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)")),
    ),
    DeviceProfile(
        key="mac-chrome",
        user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        platform="MacIntel", ua_platform="macOS", os_token="Mac OS X",
        screens=((1440, 900), (1512, 982), (1728, 1117), (2560, 1440)),
        gpus=(("Google Inc. (Apple)", "ANGLE (Apple, Apple M2, OpenGL 4.1 Metal - 83.1)"),),
    ),
    DeviceProfile(
        key="linux-chrome",
        user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        platform="Linux x86_64", ua_platform="Linux", os_token="Linux x86_64",
        screens=((1920, 1080), (1366, 768)),
        gpus=(("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics (CML GT2), OpenGL 4.6)"),),
    ),
)

# locale → timezones plausibles (coherencia geo). Si el locale no está mapeado, no se puede juzgar la geo.
LOCALE_TZ = {
    "en-US": ("America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"),
    "en-GB": ("Europe/London",),
    "es-CO": ("America/Bogota",),
    "es-MX": ("America/Mexico_City",),
    "es-ES": ("Europe/Madrid",),
    "es-AR": ("America/Argentina/Buenos_Aires",),
    "pt-BR": ("America/Sao_Paulo",),
    "fr-FR": ("Europe/Paris",),
}

_CONCURRENCY = (4, 8, 8, 12, 16)
# Chrome CAPA navigator.deviceMemory a 8 por privacidad (valores reales expuestos: 0.5,1,2,4,8). Reportar 16 es
# EN SI un delator (ningun Chrome real lo hace) → el pool se limita a {4,8}; ver check_coherence.
_MEMORY = (4, 8, 8)


@dataclass(frozen=True)
class Fingerprint:
    """Paquete de fingerprint coherente para una identidad."""
    identity: str
    user_agent: str
    platform: str
    ua_platform: str
    locale: str
    languages: Tuple[str, ...]
    timezone: str
    screen: Tuple[int, int]
    viewport: Tuple[int, int]
    device_scale_factor: float
    hardware_concurrency: int
    device_memory: int
    webgl_vendor: str
    webgl_renderer: str
    color_depth: int = 24
    profile_key: str = ""

    def context_options(self) -> dict:
        """Opciones NATIVAS de Playwright para ``browser.new_context`` (no delatoras). Excluye a propósito los
        overrides por JS (WebGL/hardwareConcurrency), que se aplican en otra capa hecha con cuidado."""
        return {
            "user_agent": self.user_agent,
            "locale": self.locale,
            "timezone_id": self.timezone,
            "viewport": {"width": self.viewport[0], "height": self.viewport[1]},
            "screen": {"width": self.screen[0], "height": self.screen[1]},
            "device_scale_factor": self.device_scale_factor,
        }


def _languages(locale: str) -> Tuple[str, ...]:
    base = locale.split("-")[0]
    langs = [locale]
    if base != locale:
        langs.append(base)
    if "en" not in (base, locale):          # el inglés como secundario es lo habitual y no delata
        langs.append("en")
    return tuple(langs)


def generate(identity: str, *, locale: str = "en-US", timezone: Optional[str] = None,
             profile_key: Optional[str] = None) -> Fingerprint:
    """Fingerprint COHERENTE y DETERMINISTA para ``identity``. ``locale``/``timezone`` los fija el operador según
    su egreso; si no se da timezone, se elige uno coherente con el locale (o UTC si el locale no está mapeado)."""
    rng = random.Random(f"{identity}|{locale}|{profile_key or ''}")
    pool = [p for p in DEVICE_PROFILES if profile_key is None or p.key == profile_key]
    if not pool:
        raise ValueError(f"profile_key desconocido: {profile_key!r}")
    prof = rng.choice(pool)

    screen = rng.choice(prof.screens)
    chrome_h = rng.choice((79, 111, 120, 139))          # alto del cromo del navegador (barra + pestañas)
    viewport = (screen[0], max(400, screen[1] - chrome_h))
    device_scale = 2.0 if (prof.key == "mac-chrome" and rng.random() < 0.7) else 1.0

    if timezone is None:
        timezone = rng.choice(LOCALE_TZ[locale]) if locale in LOCALE_TZ else "UTC"
    vendor, renderer = rng.choice(prof.gpus)

    return Fingerprint(
        identity=identity, user_agent=prof.user_agent, platform=prof.platform, ua_platform=prof.ua_platform,
        locale=locale, languages=_languages(locale), timezone=timezone,
        screen=screen, viewport=viewport, device_scale_factor=device_scale,
        hardware_concurrency=rng.choice(_CONCURRENCY), device_memory=rng.choice(_MEMORY),
        webgl_vendor=vendor, webgl_renderer=renderer, profile_key=prof.key,
    )


def check_coherence(fp: Fingerprint) -> List[str]:
    """Lista de INCOHERENCIAS del fingerprint (vacía = coherente). Es lo que un detector intentaría explotar."""
    problems: List[str] = []

    if fp.platform == "Win32" and "Windows" not in fp.user_agent:
        problems.append("platform Win32 pero el UA no dice Windows")
    if fp.platform == "MacIntel" and "Mac OS X" not in fp.user_agent:
        problems.append("platform MacIntel pero el UA no dice Mac OS X")
    if fp.platform.startswith("Linux") and "Linux" not in fp.user_agent:
        problems.append("platform Linux pero el UA no dice Linux")

    if not fp.languages or not fp.languages[0].lower().startswith(fp.locale.split("-")[0].lower()):
        problems.append("Accept-Language no empieza por el idioma del locale")

    if fp.locale in LOCALE_TZ and fp.timezone not in LOCALE_TZ[fp.locale]:
        problems.append(f"timezone {fp.timezone} no casa con el locale {fp.locale} (geo incoherente)")

    if fp.viewport[0] > fp.screen[0] or fp.viewport[1] > fp.screen[1]:
        problems.append("viewport más grande que la pantalla")

    if not (2 <= fp.hardware_concurrency <= 64):
        problems.append(f"hardware_concurrency implausible: {fp.hardware_concurrency}")
    if fp.device_memory not in (2, 4, 8):        # Chrome capa deviceMemory a 8; >8 no lo reporta ningun Chrome real
        problems.append(f"device_memory implausible o sin capar a 8: {fp.device_memory}")

    if not fp.webgl_vendor or not fp.webgl_renderer:
        problems.append("WebGL vendor/renderer vacío")

    return problems


def is_coherent(fp: Fingerprint) -> bool:
    return not check_coherence(fp)
