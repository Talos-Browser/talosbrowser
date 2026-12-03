from __future__ import annotations

import functools
import os
import re
import warnings
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class Headless(str, Enum):
    """Modo de ejecución del navegador."""
    INVISIBLE = "invisible"  # headed REAL fuera de pantalla (recomendado: UA normal, sin throttling)
    NEW = "new"              # --headless=new (sin ventana, render moderno)
    OLD = "old"              # headless clásico (NO recomendado: UA "HeadlessChrome" delator). Con Playwright 1.61
                             # ``headless=True`` lanza ``chrome-headless-shell`` (comprobado en el cmdline/ruta del
                             # ejecutable), no el Chrome completo: −27 % de USS medido (71 vs 98 MB, 4 procesos
                             # frente a 7), a cambio de sigilo (otro binario, sin extensiones; ver
                             # docs/DISENO.md §10). Es la base de ``Config.lean()``.
    VISIBLE = "visible"      # ventana visible (debug)


# Flags que matan el throttling de ventana invisible y desactivan la detección de oclusión
# en Windows (CalculateNativeWinOcclusion) — la causa real de "funciona visible pero no invisible".
INVISIBLE_ARGS = [
    "--window-position=-32000,-32000",
    "--window-size=1920,1080",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion",
    "--disable-blink-features=AutomationControlled",
]


# --- --disable-features / --enable-features fusionados ---------------------------------------------------------
# Chromium se queda con la ÚLTIMA aparición de cada switch. Playwright pone su propio
# ``--disable-features=<~16 funciones>`` y los args de Talos/usuario van DESPUÉS: un segundo
# ``--disable-features`` anula la lista de Playwright (medido: una función que Playwright apaga volvía a estar
# encendida en INVISIBLE). ``Config.launch_args`` fusiona todo en uno solo. No aplica con ``cdp_url``: ahí no se
# lanza nada (se conecta a un Chrome ajeno) y ``launch_args`` no se usa.
#
# Copia fija de ``disabledFeatures`` de ``chromiumSwitches`` de Playwright 1.61 (packages/playwright-core/src/
# server/chromium/chromiumSwitches.ts, driver 1.61.0). Solo se usa si el driver instalado no se puede leer; una
# prueba comprueba que coincide con el driver 1.61 cuando ese es el instalado.
PLAYWRIGHT_DISABLED_FEATURES_1_61 = (
    "AvoidUnnecessaryBeforeUnloadCheckSync", "BoundaryEventDispatchTracksNodeRemoval", "DestroyProfileOnBrowserClose",
    "DialMediaRouteProvider", "GlobalMediaControls", "HttpsUpgrades", "LensOverlay", "MediaRouter", "PaintHolding",
    "ThirdPartyStoragePartitioning", "Translate", "AutoDeElevate", "RenderDocument", "OptimizationHints",
    "msForceBrowserSignIn", "msEdgeUpdateLaunchServicesPreferredVersion",
)
PLAYWRIGHT_ENABLED_FEATURES_1_61 = ("CDPScreenshotNewSurface",)   # salvo PLAYWRIGHT_LEGACY_SCREENSHOT


def parsear_features_del_driver(texto: str) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """(disabled, enabled) leídas del JS de ``chromiumSwitches`` del driver; ``None`` si no se reconoce el formato."""
    m = re.search(r"disabledFeatures\s*=\s*\[(.*?)\]\s*\.filter\(Boolean\)", texto, re.S)
    if not m:
        return None
    cuerpo = " ".join(ln for ln in m.group(1).splitlines() if not ln.strip().startswith("//"))
    disabled = tuple(re.findall(r'"([^"]+)"', cuerpo))
    if not disabled:
        return None
    enabled: tuple[str, ...] = ()
    if not os.environ.get("PLAYWRIGHT_LEGACY_SCREENSHOT"):
        e = re.search(r'"--enable-features=([^"]+)"', texto)
        if e:
            enabled = tuple(x for x in e.group(1).split(",") if x)
    return disabled, enabled


@functools.lru_cache(maxsize=1)
def playwright_features() -> tuple[tuple[str, ...], tuple[str, ...], str]:
    """(disabled, enabled, origen) del driver que usa Talos (``talos/_driver.py``: patchright si está, salvo
    ``TALOS_DRIVER=playwright``); si no se puede leer, la copia fija de 1.61 con origen ``"copia-1.61"``."""
    from ._driver import elegido
    paquete = elegido()
    try:
        mod = __import__(f"{paquete}._impl._driver", fromlist=["compute_driver_executable"])
        res = mod.compute_driver_executable()
        cli = Path(res[-1] if isinstance(res, (tuple, list)) else res)
        lib = cli.parent / "lib"
        candidatos = [lib / "coreBundle.js", lib / "server" / "chromium" / "chromiumSwitches.js"]
        candidatos += sorted(lib.rglob("chromiumSwitches.js"))
        for f in candidatos:
            if f.is_file():
                r = parsear_features_del_driver(f.read_text(encoding="utf-8", errors="replace"))
                if r:
                    return r[0], r[1], f"{paquete}:{f.name}"
    except Exception:  # noqa: BLE001 — sin driver legible (o no instalado): copia fija
        pass
    enabled = () if os.environ.get("PLAYWRIGHT_LEGACY_SCREENSHOT") else PLAYWRIGHT_ENABLED_FEATURES_1_61
    return PLAYWRIGHT_DISABLED_FEATURES_1_61, enabled, "copia-1.61"


def fusionar_features(args: list[str], switch: str, base_playwright: tuple[str, ...]) -> list[str]:
    """Una sola ``--<switch>=`` con la unión (sin duplicados, orden estable: Playwright, luego Talos, luego usuario).
    Si ``args`` no trae ninguna, se devuelve igual (Playwright pone la suya). Conserva la posición de la primera."""
    pref = f"--{switch}="
    idx = [i for i, a in enumerate(args) if a.startswith(pref)]
    if not idx:
        return args
    union: list[str] = []
    for f in list(base_playwright) + [x for i in idx for x in args[i][len(pref):].split(",")]:
        if f and f not in union:
            union.append(f)
    out: list[str] = []
    for i, a in enumerate(args):
        if i == idx[0]:
            out.append(pref + ",".join(union))
        elif i not in idx:
            out.append(a)
    return out


BROWSER_MODELS = ("persistent", "driver", "shared")


def validar_browser_model(valor: str) -> str:
    """``Config.browser_model`` válido o ``ValueError`` claro."""
    if valor in BROWSER_MODELS:
        return valor
    raise ValueError(f"browser_model debe ser uno de {BROWSER_MODELS}, no {valor!r}")


class ConfigWarning(UserWarning):
    """Un valor de ``Config`` que construye pero no tiene sentido (``Config(strict_config=True)`` lo vuelve ``ValueError``)."""


_LOCALE_RE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*")
# Tiempos, topes y contadores que no pueden ser negativos (None vale donde el campo admite None).
_NO_NEGATIVOS = ("nav_timeout_ms", "min_delay_ms", "max_delay_ms", "throttle_floor_ms", "throttle_initial_risk",
                 "identity_wait_s", "human_handoff_timeout_s", "human_handoff_port", "session_cookies_max_age_s", "memory_limit_mb", "provenance_tsa_every",
                 "parallel_workers")
_LISTAS_DE_TEXTO = ("extra_args", "block_resources", "browser_env_scrub", "private_network_allow", "secret_params",
                    "human_handoff_allowed_hosts")
_RUTAS = ("storage_dir", "evidence_dir")
_RUTAS_O_NONE = ("provenance_ledger", "provenance_key", "corpus_dir")
# Las de ``explore(observation=...)`` y ``Config.explore_observation``: classic = la de antes · indexed = índices +
# contexto de ubicación + campos por índice · indexed_ctx = sin campos por índice · indexed_basic = solo índices (estas
# dos últimas existen para medir el efecto de cada parte).
OBSERVACIONES_EXPLORE = ("classic", "indexed", "indexed_ctx", "indexed_basic")
_TEXTO_O_NONE = ("proxy", "cdp_url", "seal_profile_dir", "provenance_tsa_url")
_BOOL_O_RUTA = ("http_cache", "resource_cache", "render_predictor")


def _es_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def _es_ruta(v: Any) -> bool:
    return isinstance(v, (str, os.PathLike))


def _problemas_de_valores(cfg: "Config") -> list[str]:
    """Lo que ``cfg`` trae sin sentido, como textos «campo: lo que se esperaba (es …)». No lanza ni cambia nada."""
    import dataclasses
    out: list[str] = []
    v: Any
    for f in dataclasses.fields(cfg):
        n = f.name
        v = getattr(cfg, n)
        if f.type == "bool" and not (isinstance(v, bool) or (isinstance(v, int) and v in (0, 1))):
            out.append(f"{n}: se esperaba un bool (es {v!r}); un texto como 'false' contaría como True")
        elif n in _NO_NEGATIVOS:
            if v is None and n in ("session_cookies_max_age_s", "memory_limit_mb"):
                continue
            if not _es_num(v):
                out.append(f"{n}: se esperaba un número (es {v!r})")
            elif v < 0:
                out.append(f"{n}: se esperaba un número >= 0 (es {v!r})")
        elif n in _LISTAS_DE_TEXTO:
            if n == "browser_env_scrub" and isinstance(v, str):
                continue                            # un solo nombre o patrón como texto vale (browser._entorno_chromium)
            if isinstance(v, (str, bytes)) or not isinstance(v, (list, tuple, set, frozenset)):
                out.append(f"{n}: se esperaba una lista o tupla de textos (es {v!r}); un texto suelto se recorre "
                           "letra a letra")
            elif any(not isinstance(x, str) for x in v):
                out.append(f"{n}: se esperaban solo textos (es {v!r})")
        elif n in _TEXTO_O_NONE and v is not None and not isinstance(v, str):
            # proxy va fuera del repr (credenciales): un dict {"server", "username", "password"} tampoco sale aquí
            es = repr(v) if f.repr else f"un {type(v).__name__}; el valor no se muestra"
            out.append(f"{n}: se esperaba un texto o None (es {es})")
        elif n in _RUTAS and not _es_ruta(v):
            out.append(f"{n}: se esperaba una ruta (texto o Path) (es {v!r})")
        elif n in _RUTAS_O_NONE and v is not None and not _es_ruta(v):
            out.append(f"{n}: se esperaba una ruta (texto o Path) o None (es {v!r})")
        elif n in _BOOL_O_RUTA and v is not None and not isinstance(v, bool) and not _es_ruta(v):
            out.append(f"{n}: se esperaba un bool, una ruta o None (es {v!r})")
    h = cfg.headless
    if not isinstance(h, Headless) and h not in [m.value for m in Headless]:
        out.append(f"headless: se esperaba un Headless, uno de {[m.value for m in Headless]} o True/False "
                   f"(es {h!r})")
    vp = cfg.viewport
    if (not isinstance(vp, (tuple, list)) or len(vp) != 2
            or any(not _es_num(x) or x <= 0 for x in vp)):
        out.append(f"viewport: se esperaba (ancho, alto) con dos números > 0 (es {vp!r})")
    for n in ("locale", "timezone"):
        v = getattr(cfg, n)
        if not isinstance(v, str) or not v.strip():
            out.append(f"{n}: se esperaba un texto no vacío (es {v!r})")
    if isinstance(cfg.locale, str) and cfg.locale.strip() and not _LOCALE_RE.fullmatch(cfg.locale):
        out.append(f"locale: se esperaba una etiqueta BCP 47 como 'es-CO' (es {cfg.locale!r}); 'es_CO' no vale")
    if _es_num(cfg.human_handoff_port) and cfg.human_handoff_port > 65535:
        out.append(f"human_handoff_port: se esperaba un puerto entre 0 y 65535 (es {cfg.human_handoff_port!r})")
    if _es_num(cfg.throttle_initial_risk) and cfg.throttle_initial_risk > 1:   # el limitador lo recorta a 1 sin decirlo
        out.append(f"throttle_initial_risk: se esperaba un número entre 0 y 1 (es {cfg.throttle_initial_risk!r})")
    if _es_num(cfg.min_delay_ms) and _es_num(cfg.max_delay_ms) and cfg.min_delay_ms > cfg.max_delay_ms:
        out.append(f"min_delay_ms: se esperaba <= max_delay_ms (es {cfg.min_delay_ms!r} > {cfg.max_delay_ms!r})")
    from .sitecookies import problems
    out.extend(problems(cfg.site_cookies))           # una cookie del sitio que viajaría en claro
    return out


def validar_config(cfg: "Config") -> None:
    """Avisa (:class:`ConfigWarning`) de cada valor sin sentido de ``cfg``; con ``cfg.strict_config`` lanza un único
    ``ValueError`` que los lista todos. Se llama desde ``Config.__post_init__``."""
    problemas = _problemas_de_valores(cfg)
    if not problemas:
        return
    if cfg.strict_config:
        raise ValueError("Config inválida (strict_config=True):\n  - " + "\n  - ".join(problemas))
    for p in problemas:
        warnings.warn(f"Config.{p}", ConfigWarning, stacklevel=5)   # validar_config → __post_init__ → __init__ → _init_con_sugerencia


def headless_por_defecto() -> "Headless":
    """``INVISIBLE`` (ventana fuera de pantalla) donde hay pantalla; en Linux sin ``DISPLAY`` ni ``WAYLAND_DISPLAY`` (servidor,
    contenedor) esa ventana no puede abrirse, así que cae a ``NEW`` (sin ventana). Un ``headless=`` explícito manda siempre."""
    import sys
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return Headless.NEW
    return Headless.INVISIBLE


@dataclass
class Config:
    headless: Headless = field(default_factory=lambda: headless_por_defecto())
    storage_dir: Path = Path("./.talos/profiles")    # sesiones persistentes por identidad
    evidence_dir: Path = Path("./.talos/evidence")   # screenshots + hash (prueba legal)
    locale: str = "en-US"             # neutral por defecto (librería general); fíjalo a la geo de tu proxy
    timezone: str = "UTC"             # coherencia de fingerprint: locale + timezone deben casar con el egreso
    viewport: tuple[int, int] = (1920, 1080)
    nav_timeout_ms: int = 30_000
    wait_frame_navigation: bool = True                # un click/press DENTRO de un iframe que lo hace navegar espera
                                                      # a que el documento nuevo del iframe cargue (click() de
                                                      # Playwright no espera la navegación de un iframe; sin esto la
                                                      # escalera leía el documento viejo). False = como antes.
    wait_click_xhr: bool = True                       # un click/press que dispara XHR/fetch (SPA) espera a que esas
                                                      # respuestas terminen antes del paso siguiente y de la
                                                      # extracción (click() no las espera: el dato salía None).
                                                      # Sin petición, solo una gracia de 0,5 s. False = como antes.
    proxy: str | None = field(default=None, repr=False)   # "http://user:pass@host:port" (credenciales con %-escape;
                                                      # Chromium las recibe aparte). Fuera del repr: lleva la clave.
    require_proxy: bool = False                        # egreso HTTP sin proxy → fail-closed (no IP directa). Para
                                                      # gov: TODO sale por la IP institucional/pool o no sale.
    min_delay_ms: int = 400                           # throttling cortés (anti-burst)
    max_delay_ms: int = 1500
    extra_args: list[str] = field(default_factory=list)
    merge_disable_features: bool = True               # por defecto: UN solo
                                                      # ``--disable-features=`` (y ``--enable-features=`` si hay) con la
                                                      # unión de la lista de Playwright + la de Talos + las de
                                                      # ``extra_args``. Antes la de Talos/usuario ANULABA la de Playwright
                                                      # (Chromium toma la última). False = args como antes. Con
                                                      # ``cdp_url`` no aplica (no se lanza nada).
    trace: bool = False                               # Playwright tracing → .zip abrible en el trace viewer
                                                      # (`playwright show-trace <archivo>`); depuración de recetas
    learn_transport: bool = True                       # velocidad: en un run de navegador OK, aprende el XHR que
                                                      # trae el dato y lo cachea (recipe.transport) para reejecutarlo
                                                      # SIN navegador después. Ver :mod:`talos.transport`.
    embedded_json: bool = False                        # velocidad (opt-in): si la página trae el dato en JSON dentro del
                                                      # HTML (JSON-LD, __NEXT_DATA__, window.__X__ = {...}), la corrida de
                                                      # navegador aprende la ruta (recipe.embedded) y con ``prefer_http``
                                                      # un GET la reutiliza sin Chromium. Ver :mod:`talos.embedded`.
    learn_structural_selectors: bool = False           # escalera (opt-in): si el LLM halló un valor sin ancla de texto
                                                      # ni id estable, aprender una ruta tag:nth-of-type para no
                                                      # re-pagar el LLM. Frágil ante otra maquetación: usar con
                                                      # Field.pattern (RN-02). Ver talos.ladder._learn_selector.
    ground_llm: bool = True                            # RN-02: un valor del peldaño LLM solo se acepta si aparece en el texto
                                                      # visible de la página (normalizado). False = acepta lo que diga el
                                                      # LLM (comportamiento previo). Exención por campo: Field.derived.
    prefer_http: bool = False                          # velocidad (opt-in): ``run()`` intenta primero la vía HTTP (el
                                                      # transporte aprendido y el fast-path) y solo lanza Chromium si
                                                      # no aplica. Es el valor por defecto del kwarg ``prefer_http``.
    adaptive_throttle: bool = False                    # velocidad L2 (opt-in): el retardo humano se paga por
                                                      # dominio SOLO según el riesgo observado (bloqueo/captcha lo
                                                      # suben; cada petición limpia lo baja). Ver AdaptiveRateLimiter.
    throttle_floor_ms: int = 0                          # piso rápido cuando el riesgo del dominio es 0 (adaptativo)
    throttle_initial_risk: float = 1.0                  # riesgo inicial por dominio: 1.0 = arranca cortés y gana
                                                      # velocidad con historial limpio; bájalo para ser más agresivo
    block_resources: tuple[str, ...] = ()              # velocidad L3: tipos de recurso a NO descargar cuando solo
                                                      # se quiere el dato, p.ej. ("image","media","font"). Vacío=off.
                                                      # NO incluyas script/stylesheet/document (condicionan el render).
                                                      # Vale en TODO contexto de TalosBrowser.context() (context.route:
                                                      # pestañas y popups); context(block_resources=) lo cambia por
                                                      # contexto. Medido (Playwright 1.61): con la ruta puesta Chromium
                                                      # NO usa la caché HTTP (css/js cacheables se piden en cada carga).
    identity_wait_s: float = 0.0                       # candado de perfil: si OTRO navegador (hilo o proceso) tiene la
                                                      # identidad abierta, cuánto esperar antes de ProfileInUseError.
                                                      # 0 = fallar YA: una espera oculta convierte un error de diseño
                                                      # (dos dueños del perfil) en latencia que se acumula en cola.
    identity_fair_wait: bool = False                    # opt-in: con identity_wait_s, el perfil se reparte por turno
                                                      # FIFO entre hilos y procesos (ProfileLock.acquire(fair=True)):
                                                      # el que suelta y vuelve a pedir no se cuela. False = como antes
    strict_locators: bool = False                       # opt-in (RN-02): si tras preferir la coincidencia exacta y la
                                                      # firma cacheada del paso siguen VARIOS elementos candidatos,
                                                      # el paso se abstiene (error que nombra las candidatas) en vez
                                                      # de actuar sobre .first; y la firma cacheada veta también si
                                                      # la etiqueta difiere mucho (delata permutas de id+name; una
                                                      # traducción total de la etiqueta también veta). Off = como antes.
    heal_fingerprint: bool = True                       # ENCENDIDO por defecto desde 2026-10-22 (False = como antes). Autorreparación sin LLM: al acertar un paso guarda en
                                                      # la receta una huella estructural compacta del elemento (tag,
                                                      # type, name, clases, texto/etiqueta, ancestros, posición; nunca
                                                      # valores escritos). Si fallan a la vez el selector cacheado y el
                                                      # semántico, puntúa el DOM vivo con umbral Y margen ANTES del LLM
                                                      # (source 'fingerprint'; sin ganadora clara se abstiene). También
                                                      # busca en los iframes hijos si el paso no declara ``frame`` y
                                                      # hay UNA sola coincidencia (lo cachea). Off = como antes.
    heal_fingerprint_lists: bool = True                 # ENCENDIDO por defecto desde 2026-10-23 (False = como antes). Necesita heal_fingerprint: la huella por
                                                      # campo cubre también los campos de lista (``many``) y los grupos
                                                      # de filas: guarda la del contenedor común de los ítems, la ruta
                                                      # de tags hasta ellos, la columna y el texto de su encabezado <th>
                                                      # (modo de heal_fingerprint_text); si el selector no da nada elige
                                                      # el contenedor por la huella (umbral 0,62 y margen 0,06) y lee
                                                      # sus ítems por la ruta y la columna. Se abstiene (None) con dos
                                                      # contenedores parecidos sin margen, con el encabezado ausente o
                                                      # si un ítem ya lo lee otro campo. No cachea un selector (cada
                                                      # corrida vuelve a puntuar); lo curado va a meta['healings']. La
                                                      # huella se aprende una vez; luego no cuesta nada mientras el
                                                      # selector dé filas.
    heal_label_strict: bool = True                      # ENCENDIDO por defecto (2026-10-24; False = como antes). Necesita
                                                      # heal_fingerprint. La huella de un campo no toma una candidata
                                                      # cuya etiqueta difiere de la guardada en una palabra que las
                                                      # distingue («Fecha de fin» por «Fecha de inicio», 0,89 de
                                                      # parecido de cadenas): sin otra candidata, el campo queda None.
    heal_fingerprint_text: str = "plain"                # qué se guarda del TEXTO visible en la huella (hasta 40
                                                      # caracteres de enlaces y botones, p. ej. «Cuenta 4471»): "plain" =
                                                      # el texto (lo de siempre); "hashed" = solo un conjunto de hashes
                                                      # de palabras, comparado por Jaccard (el texto no queda legible en
                                                      # la receta, útil si se comparte entre cuentas o se publica);
                                                      # "none" = nada de texto.
    learned_state: str | None = "identity"              # DÓNDE se guarda lo que aprende una receta al correr (selector
                                                      # cacheado, huella, frame hallado, paginación, transporte): el
                                                      # runner nunca escribe la receta. "identity" (defecto, desde
                                                      # 2026-10-22) = en el perfil de la identidad
                                                      # (<perfil>/.talos_learned/<structural_hash>.json): sirve con
                                                      # recetas :ro y lo de una cuenta no llega a otra; "shared" = un
                                                      # almacén para todas en <storage_dir>/.talos_learned; None =
                                                      # como antes (solo vive en RunResult.updated_recipe).
                                                      # Con cdp_url, "identity" no guarda (el perfil no es de
                                                      # Talos); "shared" sí.
    heal_deep_enum: bool = False                        # opt-in: la lista de elementos que ve el LLM al autorrepararse
                                                      # atraviesa Shadow DOM abierto, sirve con iframes y lista también
                                                      # los que no tienen id/name/testid/aria-label (rol+nombre o nth).
    strict_guards: bool = True                          # ENCENDIDO por defecto (2026-10-24; False = como antes). Una guarda
                                                      # de receta (when, until de repeat, expect_before) de forma
                                                      # desconocida (una errata como «visibel:#x») falla el paso, o
                                                      # cuarentena el envío, en vez de contar como verdadera. Un
                                                      # param_patterns que no compila marca el parámetro malformado.
    kv_ambiguous_none: bool = True                      # ENCENDIDO por defecto (2026-10-24; False = como antes). En el
                                                      # peldaño clave-valor, una etiqueta repetida con valores
                                                      # distintos (una lista de registros) da None y el campo sigue la
                                                      # escalera, en vez de tomar la primera fila como el dato.
    kv_short_keys_none: bool = True                     # ENCENDIDO por defecto (2026-10-24; False = como antes). En el
                                                      # peldaño clave-valor, una clave de una sola palabra («Estado:
                                                      # Vigente») no la toma un campo más largo («Estado civil»): None
                                                      # y el campo sigue la escalera.
    heal_frame: bool = True                             # ENCENDIDO por defecto desde 2026-10-23 (False = como antes). Cura el ``frame`` de un paso o campo cuando
                                                      # el propio <iframe> cambia de id o clases. Guarda una huella del
                                                      # <iframe> (ancestros, name, title, ruta de src sin query,
                                                      # posición, encabezado) y, si el selector declarado no aparece,
                                                      # elige entre los iframes del MISMO ORIGEN por la huella (umbral y
                                                      # margen), o el único donde el paso resuelve, o el único que hay;
                                                      # si no, se abstiene. Un iframe de otro origen nunca es candidato.
    verify_llm_heal: bool = False                       # opt-in (RN-02): un selector que propuso el LLM al autorrepararse
                                                      # (source 'healed') solo se acepta si pasa una verificación barata
                                                      # y determinista: tipo compatible con la acción (fill->texto,
                                                      # select->select/combobox, click->clicable, check->casilla) y,
                                                      # si el paso tenía firma, mismo tag/type. Si no pasa se descarta,
                                                      # se prueba el siguiente candidato o el paso se abstiene; el motivo
                                                      # queda en meta['healings']. Si además el paso trae ``expect`` y
                                                      # falla tras actuar, el selector sanado no se cachea. Off = como antes.
    ground_llm_evidence: bool = False                   # opt-in (RN-02): el peldaño LLM de la extracción pide por campo
                                                      # {"value","evidence"} y solo acepta el valor si la cita existe
                                                      # en el texto visible, contiene el valor y, en ella o en su
                                                      # línea/bloque, aparece la etiqueta o un término de la descripción
                                                      # del campo. Si no, el campo queda en None con su procedencia.
                                                      # Off = como antes.
    llm_compact_schema: bool = True                     # por defecto: el peldaño LLM de la extracción manda
                                                      # el schema al modelo en forma COMPACTA (menos tokens de entrada; ver
                                                      # docs/DISENO.md §3.3). False = el JSON-schema
                                                      # completo de Pydantic, byte a byte como antes.
    persist_session_cookies: bool = False              # opt-in: guarda al cerrar (y en TalosBrowser.save_session) las
                                                      # cookies de SESIÓN completas en el perfil (DPAPI en Windows, 0600
                                                      # en POSIX) y las repone al reabrir, antes de navegar. Off = nada.
    session_cookies_max_age_s: float | None = 12 * 3600   # no reponer una cookie de sesión cuyo valor lleva más que
                                                      # esto (una sesión SSO típica dura 8-10 h; más vieja casi seguro
                                                      # murió en el servidor). None = sin tope.
    site_cookies: list[dict] = field(default_factory=list, repr=False)
                                                      # opt-in: cookies de TU sitio ({"name", "value", "url"} o
                                                      # "domain") que Talos manda solo a ese sitio, en el navegador y por
                                                      # HTTP, para que una regla del WAF o el backend lo dejen pasar sin
                                                      # captcha (talos.sitecookies). Nunca se guardan en el perfil.
                                                      # Fuera del repr: el valor es un secreto.
    seal_key: str | bytes | None = field(default=None, repr=False)   # clave de sellado sin DPAPI (base64 de 32
                                                      # bytes, o los 32 bytes): AES-256-GCM para .talos_session,
                                                      # .talos_account y http_cache (talos.seal). None = TALOS_SEAL_KEY
                                                      # o TALOS_SEAL_KEY_FILE; sin ninguna, en claro 0600 como antes.
                                                      # En Windows manda DPAPI. Fuera del repr: es la clave.
    seal_profile: bool = False                         # opt-in, fuera de Windows: el perfil de Chromium queda en disco
                                                      # solo como <perfil>/.talos_profile, sellado con la clave de
                                                      # sellado (sin clave → SealKeyError), y en claro solo en RAM
                                                      # (tmpfs) mientras el navegador está abierto
                                                      # (talos.sealedprofile). En Windows no cambia nada (DPAPI ya
                                                      # protege Cookies). Off = como antes.
    seal_profile_dir: str | None = None                # carpeta en RAM del perfil abierto con seal_profile. None =
                                                      # /dev/shm o $XDG_RUNTIME_DIR, solo si son tmpfs (si no, error).
    hide_identity: bool = False                        # opt-in: la carpeta del perfil de cada identidad se llama
                                                      # h_<HMAC de la identidad> (sal en <storage_dir>/.talos_names,
                                                      # sellada si hay clave) y los logs de Talos muestran ese alias,
                                                      # no la identidad (talos.identityalias). False = carpeta con el
                                                      # nombre de la identidad, como antes. No mueve perfiles ya creados.
    graceful_signals: bool = True                      # True: con el navegador arrancado en el hilo principal,
                                                      # Ctrl+C y SIGTERM (docker stop) cierran en orden: se guardan
                                                      # las cookies, se sella el perfil, se cierra Chromium y se sale
                                                      # (KeyboardInterrupt; SIGTERM → código 143). Antes Ctrl+C a mitad
                                                      # de una espera dejaba el proceso girando al 100 % y SIGTERM
                                                      # mataba sin guardar. False: como antes (talos._senales)
    reuse_driver: bool = False                         # velocidad (opt-in): el driver de Playwright (proceso node,
                                                      # ≈0,6 s) se lanza una vez POR HILO y los TalosBrowser.start()
                                                      # siguientes lo reusan; stop() lo suelta sin detenerlo. Se
                                                      # detiene al salir el proceso (o talos.browser.
                                                      # shutdown_shared_driver()). Off = un driver por start().
    browser_model: str = "persistent"                  # recursos (opt-in): "persistent" (defecto) = un driver de
                                                      # Playwright (node) por TalosBrowser/hilo, como siempre. "driver"
                                                      # = UN driver por PROCESO para N hilos (talos.puente), cada
                                                      # identidad con su Chromium persistente real (mismo perfil,
                                                      # ProfileLock y watchdog): −40 % de RAM con 8 hilos y el mismo
                                                      # ritmo (docs/GUIA.md). Si ese node muere caen las llamadas en vuelo de
                                                      # todos los hilos (DriverDiedError) y el siguiente start() lanza
                                                      # otro. Manda sobre reuse_driver; sin Job Object (kill_on_close/
                                                      # memory_limit_mb no aplican). "shared" = el mismo driver y un
                                                      # Chromium por cada shared_contexts_per_browser identidades, un
                                                      # contexto nuevo por identidad con su storage_state SELLADO
                                                      # (cookies, localStorage, IndexedDB) en el perfil: 8 identidades
                                                      # en 679 MB frente a 985 (driver) y 1635 (persistent), pero sin
                                                      # historial, caché ni service workers del perfil (docs/GUIA.md,
                                                      # «Modelos de navegador»).
    shared_contexts_per_browser: int = 4               # browser_model="shared": contextos abiertos a la vez por
                                                      # Chromium; al llenarse todos se lanza otro. Un Chromium hace en
                                                      # UN hilo de su proceso de navegador las capturas de página
                                                      # completa de todas sus páginas: más contextos por Chromium =
                                                      # menos RAM y menos ritmo en lote con páginas largas (docs/GUIA.md).
    chromium_sandbox: bool = False                     # seguridad (opt-in): el sandbox de Chromium. Playwright pone
                                                      # ``--no-sandbox`` mientras sea False (su valor por defecto); True
                                                      # lo quita (se pasa a launch como ``chromium_sandbox``) y un
                                                      # renderer comprometido ya no corre con los permisos del
                                                      # usuario. En Windows no cambia la RAM (+0,5 MB medidos). En
                                                      # Linux/Docker puede exigir user namespaces (``--cap-add
                                                      # SYS_ADMIN`` o ``kernel.unprivileged_userns_clone=1``); si
                                                      # Chromium no arranca ahí, déjalo en False.
    browser_env_scrub: tuple[str, ...] = ("TALOS_SEAL_KEY", "TALOS_SEAL_KEY_FILE", "TALOS_API_KEY",
                                          "FIREWORKS_API_KEY")
                                                      # seguridad (por defecto): variables de entorno (nombre exacto o
                                                      # patrón fnmatch, p. ej. "*_TOKEN") que Chromium NO hereda. Sin
                                                      # esto cada proceso de Chromium, renderers incluidos, lleva la
                                                      # clave de sellado en su memoria (medido en Linux). () = hereda
                                                      # todo, como antes. Solo cambia el entorno de Chromium, no el de
                                                      # Python ni el del driver.
    low_end_device_mode: bool = False                  # recursos (opt-in): añade ``--enable-low-end-device-mode``
                                                      # (−11 % de USS medido: menos cachés/decodificación). OJO, es
                                                      # una señal que la página lee: ``navigator.deviceMemory`` baja
                                                      # (ver docs/GUIA.md). Pierde algo de velocidad de render.
    kill_on_close: bool = False                        # recursos (opt-in): si Python muere a la fuerza, el árbol del
                                                      # navegador muere. Windows: mete el driver de Playwright en un
                                                      # Job Object con KILL_ON_JOB_CLOSE justo tras arrancarlo y
                                                      # antes de lanzar Chromium (los hijos lo heredan). Linux/macOS:
                                                      # un vigía (proceso aparte, ``talos/_vigia.py``) mata el árbol
                                                      # al recibir EOF de un pipe (macOS sin probar). Uno por driver
                                                      # (con ``reuse_driver``, uno por driver compartido: manda la
                                                      # config del primer ``start()`` del hilo). Si falla, no hace
                                                      # nada y avisa una vez en el log.
    memory_limit_mb: int | None = None                 # recursos (opt-in): tope de memoria del árbol del navegador
                                                      # (driver + Chromium, no Python) en MB; implica
                                                      # ``kill_on_close``. Windows: tope de COMMIT del job; al
                                                      # superarlo la reserva falla dentro de la página
                                                      # (``RangeError``) y el navegador sigue vivo. Linux/macOS:
                                                      # aplicación BLANDA, el vigía mide el RSS anónimo cada 0,2 s
                                                      # y mata el proceso más grande (la pestaña cae con el evento
                                                      # ``crash``; una llamada en vuelo contra ella no vuelve; el
                                                      # navegador sigue). Dimensione con
                                                      # holgura (en Windows Chromium reserva commit de sobra:
                                                      # ~1,5-2 GB para un solo navegador).
    cdp_url: str | None = field(default=None, repr=False)   # conexión a un Chrome YA ABIERTO (opt-in), p.ej.
                                                      # ``http://127.0.0.1:9222`` (``connect_over_cdp``). None = lanza
                                                      # su propio Chromium como siempre. Con valor: Talos no lanza, no
                                                      # toma ``ProfileLock`` ni limpia candados (el perfil no es suyo)
                                                      # y al terminar NO cierra el navegador: solo lo que él abrió.
                                                      # NO aplican: launch_args/extra_args/headless/low_end_device_mode,
                                                      # chromium_sandbox, TALOS_BROWSER_CHANNEL, kill_on_close/
                                                      # memory_limit_mb (Job Object) y el perfil por identidad (se
                                                      # avisa en el log).
                                                      # Fuera del repr (y del log y del error): un servicio
                                                      # remoto pone ahí su token.
    cdp_allow_remote: bool = False                     # sin esto ``cdp_url`` solo admite 127.0.0.1/localhost/::1 (CDP
                                                      # da control total del navegador: un host remoto es otro dueño).
    block_private_networks: bool = False               # guarda SSRF (opt-in; ver talos.netguard): read, fast-path y
                                                      # navegador no salen a loopback/privadas/link-local/CGNAT/ULA/
                                                      # reservadas (todas las IP del DNS, cada salto). Fallo = ok=False
    block_private_proxy_dns: bool = False              # con la guarda y un proxy de salida, que el PROXY resuelva el
                                                      # nombre (para uno que niega CONNECT a una IP); el rebinding en
                                                      # su DNS queda abierto. True gana; False = TALOS_NETGUARD_PROXY_DNS
    private_network_allow: tuple[str, ...] = ()        # hosts exentos de esa guarda (nombre exacto; p.ej. la intranet
                                                      # que el operador escribió en una receta; host:puerto = solo ese)
    upload_any_path: bool = False                      # True: un ``upload`` acepta cualquier ruta que escriba la receta
                                                      # (absoluta, con '..', oculta, dentro de los perfiles), como antes.
                                                      # False: solo relativa y fuera de storage/evidencia
    goto_any_scheme: bool = False                      # True: un ``goto`` de receta o del LLM de ``explore`` navega a
                                                      # cualquier esquema (``file:``, ``view-source:``, ``chrome:``…),
                                                      # como antes. False: solo http, https, data y about:blank
    fail_on_http_error: bool = True                    # True: un ``goto`` de receta que recibe 5xx o 401/403/407/429 falla
                                                      # el paso (RN-02: la página de error no es el dato; antes un
                                                      # selector que casaba con su <h1> daba ok=True). Con login,
                                                      # blocked_when, captcha o human_handoff declarados el goto sigue
                                                      # y decide el estado del documento final. En read() por el
                                                      # navegador, un >= 400 da ok=False; en una fuente (Source), un
                                                      # documento final de error da ok=False. False: como antes.
                                                      # Un 404/410 no cuenta (puede ser el «no existe»)
    http_cache: str | bool | None = None                # opt-in: GET condicional (ETag/Last-Modified) en la vía HTTP
                                                      # (read, fast-path, make_fetcher). Una carpeta, o True =
                                                      # <storage_dir>/http_cache. Clave por identidad (cookies); sellada
                                                      # como las cookies de sesión. Un 304 reusa el cuerpo guardado y
                                                      # lo marca revalidated. None = como antes (ver talos.httpcache)
    http_max_body_mb: int | float | None = 64          # por defecto desde 2026-10-24: tope del cuerpo YA descomprimido de
                                                      # cada salto en la vía HTTP sin navegador (fast-path, JSON
                                                      # embebido, read). Se corta al leer: una bomba gzip de 40 KB ya
                                                      # no se infla a 40 MB; pasarlo da BodyTooLargeError, nunca un
                                                      # cuerpo cortado. None = sin tope (lo de antes)
    http_strict_decoding: bool = True                  # por defecto desde 2026-10-24: un Content-Encoding desconocido o un
                                                      # gzip/deflate truncado dan ContentDecodingError con los dos
                                                      # clientes (httpx entregaba los bytes crudos o el cuerpo a medias;
                                                      # con curl_cffi descomprime Python, no libcurl). False = lo de antes
    read_denoise: bool = False                         # opt-in: read()/to_markdown hacen una segunda pasada sin los bloques de
                                                      # comentarios/«relacionados» de dentro de <main>; se adopta solo si
                                                      # no se pierde contenido. False = salida idéntica (ver readable.py)
    render_predictor: bool | str = False               # opt-in: recuerda por (host, patrón de ruta) si el intento HTTP
                                                      # de read()/fast-path falló y, con historia, salta directo al
                                                      # navegador (muestreo 10 % para re-verificar). True = <storage_dir>/
                                                      # render_predictor.json, o una ruta. Solo elige la vía (ver
                                                      # talos.renderpredict). False = como antes
    cdp_default_context: bool = False                  # False (defecto) = contexto NUEVO aislado (no ve las cookies
                                                      # del navegador ajeno; se cierra al terminar). True = el contexto
                                                      # por defecto del navegador (su sesión real; no se cierra, solo
                                                      # las páginas que abrió Talos). Las opciones de contexto
                                                      # (locale, UA, proxy, viewport…) solo aplican al contexto nuevo.
    account_browser_mark: bool = False                 # opt-in: la cuenta (TalosBrowser.account) deja su marca también
                                                      # en el navegador (cookie en talos-cuenta.invalid, que no sale a
                                                      # la red) y la lee al comprobar: otra conexión CDP al mismo
                                                      # navegador ve su contexto como ajeno. False = la marca solo en el
                                                      # objeto de Python, como antes (talos._marca_cuenta)
    clean_browser_metrics: bool = True                 # higiene (por defecto desde 2026-10-21): Chrome
                                                      # con ventana (INVISIBLE/VISIBLE) deja en el perfil un
                                                      # ``BrowserMetrics/BrowserMetrics-<pid>.pma`` de 4 MiB por lanzamiento
                                                      # que nunca borra (medido: 50 lanzamientos = 50 archivos, 206 MB; en
                                                      # NEW y headless-shell no aparecen). Se borran al cerrar el contexto;
                                                      # son métricas internas de Chrome: ni Talos ni la sesión las usan.
                                                      # False = no se toca nada.
    clean_profile_cache: bool = False                  # higiene (opt-in): borra la caché HTTP/código/GPU del perfil
                                                      # (``Default/Cache``, ``Code Cache``, ``GPUCache``) al cerrar el
                                                      # contexto. NO toca cookies ni storage. Medido en WSL2: sin ella
                                                      # el perfil crece ~4,8 MB por lanzamiento con un recurso cacheable
                                                      # de 4 MiB y la caché de páginas de la VM lo retiene; con ella queda
                                                      # plano. Coste: cada visita vuelve a bajar los recursos. Off = nada.
    profile_cache_max_mb: int | None = 64              # tope de esa misma caché (por defecto desde 2026-10-21): al cerrar
                                                      # el contexto, si pasa de este tamaño se borra entera (la sesión no
                                                      # se toca); por debajo se conserva y la próxima visita la usa.
                                                      # Chromium no trae un tope usable: ``--disk-cache-size`` no acota
                                                      # el total (tope 4 MiB: 31,6 MB en 6 lanzamientos), solo rechaza
                                                      # entradas de más de 1/8 del tope; headless-shell lo ignora
                                                      # (medido, ``bench/cache_tope.py``). Se mira al cerrar: durante
                                                      # una sesión puede pasarse por lo que esa sesión descargue. None o 0
                                                      # = sin tope (lo de antes). Con ``clean_profile_cache`` manda esa.
    resource_cache: str | bool | None = True           # caché de subrecursos INYECTADA por Talos (talos.resourcecache),
                                                      # ENCENDIDA por defecto desde 2026-10-21: script/css/imagen/
                                                      # fuente se sirven con route.fulfill desde RAM caliente o disco,
                                                      # con tope LRU. True = carpeta por defecto (ver
                                                      # resource_cache_scope); texto/ruta = esa carpeta, compartida.
                                                      # Con la ruta puesta Chromium no usa su propia caché. None o
                                                      # False = apagada (Chromium usa la suya, más rápida con un solo
                                                      # navegador). Conectado por CDP (cdp_url) solo se pone si se
                                                      # pide con una ruta (el perfil no es de Talos).
    resource_cache_scope: str = "identity"             # "identity" (por defecto): una por identidad dentro de su perfil
                                                      # (como sus cookies), tope por identidad; con varias cuentas en
                                                      # el mismo sitio, lo de A no se sirve a B. "shared": una caché
                                                      # para TODOS los navegadores (<storage_dir>/resource_cache), tope
                                                      # global, solo lo que una caché compartida puede guardar.
    resource_cache_mode: str = "auto"                 # cuándo se inyecta (con la caché encendida): "auto" (defecto
                                                      # desde 2026-10-22) = solo donde Talos ya
                                                      # pone otra ruta (block_resources, block_private_networks) o con
                                                      # patchright, porque con una ruta Playwright deja a Chromium sin
                                                      # su caché HTTP; sin rutas de Talos, la caché nativa de Chromium
                                                      # (más rápida). "always" = en todo contexto (lo de antes).
    resource_cache_max_mb: int = 64                    # tope del disco (global con shared, por identidad con identity)
    resource_cache_ram_mb: int = 16                    # tope de la RAM caliente: UNO por proceso para todas las cachés
                                                      # y navegadores. 0 = sin RAM (solo disco).
    provenance_ledger: Path | None = None              # provenance grado-tribunal: registro JSONL ENCADENADO de
                                                      # evidencia (append-only, verificable por un tercero). None=off.
    provenance_key: Path | None = None                 # clave privada Ed25519 (PEM) para FIRMAR la evidencia; None =
                                                      # cadena sin firma (igual detecta manipulación, pero no autoría).
    provenance_tsa_url: str | None = field(default=None, repr=False)   # sello de tiempo RFC 3161 (opt-in, extra
                                                      # [tsa]): URL de la TSA; fuera del repr (puede llevar usuario:clave@).
                                                      # Un token sobre la cabeza ancla toda la cadena previa a una
                                                      # fecha verificable por terceros. None = off. Sale por el egreso
                                                      # de Talos (proxy/require_proxy de esta config).
    provenance_tsa_every: int = 0                      # sellar solo cada N entradas de evidencia (0 = solo a pedido,
                                                      # talos.provenance.seal_timestamp). Un fallo de la TSA no tumba
                                                      # la corrida: queda en el log y como intento en la cadena.
    evidence_warc: bool = False                        # vía HTTP (fast-path): además del cuerpo, un WARC/1.1 con la
                                                      # petición y la respuesta (cabeceras y cuerpo) cuyo sha256 se
                                                      # sella en la cadena (extra [warc]). Off = idéntico a antes.
    evidence_warc_secrets: bool = False                # en ese WARC, conservar los VALORES de Cookie/Set-Cookie/
                                                      # Authorization/Proxy-Authorization. Off = censurados.
    evidence_warc_xhr: bool = False                    # con evidence_warc y la vía del navegador: además los XHR/fetch de
                                                      # la página (reconstruidos, mismas censuras; topes de número y
                                                      # tamaño en talos.warc; sin cuerpo y con aviso si no caben). Off =
                                                      # WARC idéntico.
    evidence_warc_raw: bool = False                    # con evidence_warc y la vía del navegador: el navegador sale por
                                                      # un proxy MITM local (talos.mitm; CA efímera aceptada solo por
                                                      # ESE Chromium; valida el certificado del servidor) y el WARC
                                                      # lleva los bytes CRUDOS de cada intercambio HTTP/1.1, con
                                                      # WARC-IP-Address y Talos-Capture: raw (mismas censuras). Sin
                                                      # HTTP/2. Off = idéntico.
    secret_params: tuple[str, ...] = ()             # opt-in: nombres de parámetros de receta cuyo valor es secreto
                                                      # (p.ej. ("password",)): se tapan en RunResult.meta (rastro de lo
                                                      # tecleado), RunResult.error y los WARC (navegador y vía HTTP:
                                                      # URL, cabeceras, cuerpo de la petición). data no se toca. Ver
                                                      # talos.secretos. Vacío = como antes (meta lleva lo tecleado).
    host_gate: object = False                          # opt-in (caso 07): alto compartido por grupo de hosts ante un
                                                      # freno del servidor (403/429/503, Retry-After): el runner, la
                                                      # vía HTTP y el navegador esperan y reanudan con UNA petición de
                                                      # prueba. True = talos.hostgate.HostGate.shared(); una ruta = el
                                                      # mismo alto entre procesos con ese archivo; o un HostGate. Obedece
                                                      # el freno: no rota IP/proxy/cuenta. False = idéntico a antes.
    otel: bool = False                                 # opt-in: spans OpenTelemetry run_recipe → paso → fetch (extra
                                                      # [otel]; sin datos sensibles, ver talos.otel). Off = cero
                                                      # imports y cero costo.
    spoof_fingerprint: bool = False                    # sigilo (opt-in): genera un fingerprint COHERENTE por
                                                      # identidad (talos.fingerprint.generate) y sincroniza las
                                                      # señales del runtime (navigator.platform/hardwareConcurrency/
                                                      # deviceMemory/languages + GPU WebGL) con el UA vía
                                                      # add_init_script. Off = comportamiento nativo actual. El
                                                      # wiring fija ADEMÁS user_agent/viewport/screen del fp para no
                                                      # crear una incoherencia nueva (platform Mac + UA Windows).
    humanize: bool = False                             # sigilo conductual (opt-in, en el runner): trayectoria de ratón
                                                      # de talos.human (Bézier + jitter) antes de cada clic, y cadencia
                                                      # humana al teclear SOLO en pasos mode='type' (un FILL normal
                                                      # sigue siendo fill). Off = movimientos "secos" de Playwright.
                                                      # Cada uso va en try/except (best-effort).
    humanize_seed: int | None = None                   # semilla de la humanización: fija = misma trayectoria siempre;
                                                      # None = identidad + un salt aleatorio por corrida.
    parallel_workers: int = 0                           # 0 = lote SERIAL (comportamiento actual); >0 activa el ejecutor
                                                      # por hilos talos.concurrent.ParallelBatch (un Chromium por hilo).
                                                      # Cambia el circuit-breaker POR PORTAL del serial por throughput.
    corpus_dir: Path | None = None                     # None = off. Directorio del CORPUS de recetas resueltas
                                                      # (talos.corpus.RecipeCorpus): prior/few-shot para autorar un
                                                      # portal nuevo casi sin ejemplos. Escritor/lector best-effort.
    explore_observation: str = "indexed"               # ENCENDIDO por defecto desde 2026-10-23: cómo ve
                                                      # la página el agente de explore() si la llamada no pasa
                                                      # ``observation``. "indexed" = controles y campos por número, con su
                                                      # ubicación sacada del DOM, también en iframes y Shadow DOM (27 de
                                                      # 27 recetas buenas con qwen y con mimo en los 9 portales del
                                                      # banco); "classic" = como antes (solo los controles de un <form>);
                                                      # "indexed_ctx" e "indexed_basic" son variantes para medir.
    human_handoff: str | None = None                   # opt-in: relevo humano (talos.handoff). None = apagado (la corrida falla
                                                      # como siempre ante un captcha sin resolver). "remote" = una página
                                                      # en 127.0.0.1 muestra el navegador de la cuenta y deja resolverlo
                                                      # con ratón y teclado (sin ventana, sirve en Docker); "window" = con
                                                      # ventana (headless=VISIBLE) y se trae al frente.
    human_handoff_on_blocked: bool = False             # opt-in (con human_handoff): si blocked_when está visible, se pide el
                                                      # relevo (hasta que deje de verse) en vez de fallar de una. Off: un
                                                      # freno por ráfaga no lo despeja una persona; no vale esperar 10 min
    human_handoff_timeout_s: float = 600.0             # cuánto espera al humano; vencido = ok=False (RN-02)
    human_handoff_host: str = "127.0.0.1"              # dónde escucha el modo remoto. Dentro de Docker "0.0.0.0" (y se
                                                      # publica -p 127.0.0.1:P:P); si no es loopback avisa en el log
    human_handoff_port: int = 0                        # 0 = puerto libre; fíjelo para publicarlo desde Docker
    human_handoff_allowed_hosts: list[str] = field(default_factory=list)
                                                      # "host:puerto" que también se aceptan en Host, tal cual (contra
                                                      # DNS rebinding): el puerto que Docker publica en el host
                                                      # (-p 127.0.0.1:9000:8765 → ["127.0.0.1:9000"]); el primero es el
                                                      # de la URL del aviso
    on_handoff: Callable[..., Any] | None = field(default=None, repr=False, compare=False)
                                                      # callable(HandoffNotice): se llama al pedir un relevo con la URL
                                                      # (lleva el token), la identidad, el motivo y el vencimiento
    strict_config: bool = False                        # False = un valor sin sentido (min_delay_ms=-1, proxy=5, min > max…)
                                                      # construye y avisa con ConfigWarning; True = ValueError con todos.
    # Nota: `talos.durable` (IdempotencyLedger / with_retry / run_with_compensation) es una API STANDALONE, SIN
    # flags aquí a propósito: el flujo de escritura del runner ya trae at-most-once DURABLE (SubmitLedger,
    # obligatorio para recetas con submit) y reintento por paso (`on_fail='retry'`), así que auto-cablearla sería
    # redundante y arriesgado en la ruta del submit. Úsala directo en TUS flujos de escritura propios.

    def __post_init__(self) -> None:
        if isinstance(self.headless, bool):     # la costumbre de Playwright: True = sin ventana, False = con ventana
            self.headless = Headless.NEW if self.headless else Headless.VISIBLE     # (antes True abría ventana)
        validar_browser_model(self.browser_model)
        if self.human_handoff not in (None, "remote", "window"):
            raise ValueError(f"human_handoff debe ser None, 'remote' o 'window' (es {self.human_handoff!r})")
        if self.human_handoff_allowed_hosts and isinstance(self.human_handoff_allowed_hosts, (list, tuple, str)):
            from .handoff import hosts_aceptados
            hosts_aceptados(0, self.human_handoff_allowed_hosts)      # 'host:puerto' mal formado → ValueError
        n = self.shared_contexts_per_browser
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError(f"shared_contexts_per_browser debe ser un entero >= 1 (es {n!r})")
        if self.site_cookies:
            from .sitecookies import normalize
            normalize(self.site_cookies)                     # mal formadas → ValueError ya (sin el valor)
        if self.seal_key is not None:
            from .seal import coerce_key
            coerce_key(self.seal_key, "Config.seal_key")     # mal formada → SealKeyError ya (sin el valor)
        tope = self.profile_cache_max_mb
        if tope is not None and (isinstance(tope, bool) or not isinstance(tope, int) or tope < 0):
            raise ValueError(f"profile_cache_max_mb debe ser un entero >= 0 o None (es {tope!r})")
        mb = self.http_max_body_mb
        if mb is not None and (isinstance(mb, bool) or not isinstance(mb, (int, float)) or not mb > 0):
            raise ValueError(f"http_max_body_mb debe ser un número > 0 o None (es {mb!r})")
        if self.resource_cache_scope not in ("shared", "identity"):
            raise ValueError(f"resource_cache_scope debe ser 'shared' o 'identity' (es {self.resource_cache_scope!r})")
        if self.heal_fingerprint_text not in ("plain", "hashed", "none"):
            raise ValueError(f"heal_fingerprint_text debe ser 'plain', 'hashed' o 'none' (es {self.heal_fingerprint_text!r})")
        if self.explore_observation not in OBSERVACIONES_EXPLORE:
            raise ValueError(f"explore_observation debe ser uno de {OBSERVACIONES_EXPLORE} (es {self.explore_observation!r})")
        if self.learned_state not in (None, "identity", "shared"):
            raise ValueError(f"learned_state debe ser 'identity', 'shared' o None (es {self.learned_state!r})")
        if self.resource_cache_mode not in ("always", "auto"):
            raise ValueError(f"resource_cache_mode debe ser 'always' o 'auto' (es {self.resource_cache_mode!r})")
        for nombre in ("resource_cache_max_mb", "resource_cache_ram_mb"):
            v = getattr(self, nombre)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{nombre} debe ser un entero >= 0 (es {v!r})")
        validar_config(self)

    def launch_args(self) -> list[str]:
        if self.headless == Headless.INVISIBLE:
            base = list(INVISIBLE_ARGS)
        elif self.headless == Headless.NEW:
            base = ["--headless=new", "--disable-blink-features=AutomationControlled"]
        else:  # VISIBLE u OLD
            base = ["--disable-blink-features=AutomationControlled"]
        if self.low_end_device_mode and "--enable-low-end-device-mode" not in self.extra_args:
            base.append("--enable-low-end-device-mode")
        args = base + self.extra_args
        if self.merge_disable_features:
            dis, ena, _ = playwright_features()
            args = fusionar_features(args, "disable-features", dis)
            args = fusionar_features(args, "enable-features", ena)
        return args

    @property
    def job_object(self) -> bool:
        """¿Se pide un Job Object para el driver? ``memory_limit_mb`` implica ``kill_on_close``."""
        return bool(self.kill_on_close or self.memory_limit_mb)

    @property
    def playwright_headless(self) -> bool:
        # Solo el modo OLD usa el headless de Playwright; el resto se controla por flags
        # lanzando el Chromium completo (headed) para conservar UA y señales normales.
        return self.headless == Headless.OLD

    # --- Presets de conveniencia (para no tener que RECORDAR encender lo bueno) -------------------------
    # El default de Config es CONSERVADOR a propósito: viene encendido solo lo que no cambia el resultado o lo protege
    # (learn_transport, ground_llm, la autorreparación sin LLM, la higiene del perfil...; lista en docs/opciones.md,
    # «Encendido por defecto»). Lo que trae un COMPROMISO real (medido), como prefer_http, es opt-in.
    # Estos presets encienden combos sensatos en UNA línea. Se combinan con overrides: Config.stealth(proxy=...).

    @classmethod
    def fast(cls, **kw: Any) -> "Config":
        """VELOCIDAD para objetivos NO hostiles (lectura): ``prefer_http`` (reejecuta el transporte aprendido o el
        fast-path SIN lanzar Chromium; es lo que de verdad ahorra tiempo) + ``learn_transport`` (ya on) +
        ``adaptive_throttle`` (paga el retardo cortés SOLO bajo riesgo observado y se relaja con corridas limpias).
        NO enciende ``block_resources`` (medido: solo ayuda en páginas con assets pesados por red; en las ligeras
        EMPEORA) ni la concurrencia (fija ``parallel_workers`` según tu lote)."""
        kw.setdefault("prefer_http", True)
        kw.setdefault("adaptive_throttle", True)         # setdefault: un override del llamador no choca con el del preset
        return cls(**kw)

    @classmethod
    def stealth(cls, **kw: Any) -> "Config":
        """SIGILO: ``spoof_fingerprint`` (fingerprint por identidad) + ``humanize`` (ratón antes de cada clic;
        tecleo humano solo en pasos ``mode='type'``) + ``adaptive_throttle``. La humanización AÑADE latencia a
        propósito. Límites medidos (UA frente a ``sec-ch-ua``, Workers con los valores reales, señales de CDP sin
        patchright; docs/GUIA.md resume los límites). Combínalo con ``proxy=`` y fija
        ``locale``/``timezone`` acordes a la geo del proxy."""
        for k in ("spoof_fingerprint", "humanize", "adaptive_throttle"):
            kw.setdefault(k, True)                       # setdefault: un override del llamador no choca con el del preset
        return cls(**kw)

    @classmethod
    def lean(cls, **kw: Any) -> "Config":
        """MEMORIA MÍNIMA para objetivos NO hostiles (lectura): ``Headless.OLD`` (``chrome-headless-shell`` con
        Playwright 1.61: −27 % de USS), ``low_end_device_mode`` (−11 % en el modo completo) y ``reuse_driver`` (un
        solo ``node`` por hilo en vez de uno por ``start()``). ADVERTENCIA: el shell es otro binario con UA
        «HeadlessChrome» y menos señales de «Chrome de verdad», y ``navigator.deviceMemory`` baja: NO es para
        objetivos que detectan automatización. Cada valor se puede sobrescribir con ``kw``. Medición en docs/GUIA.md."""
        kw.setdefault("headless", Headless.OLD)
        kw.setdefault("low_end_device_mode", True)
        kw.setdefault("reuse_driver", True)
        return cls(**kw)


# --- Campo mal escrito: el TypeError de Python no sugiere nada; este sí (mismo tipo, misma firma) ------------------
_init_dataclass = Config.__init__
_SOBRANTE_RE = re.compile(r"unexpected keyword argument '([^']+)'")


@functools.wraps(_init_dataclass)
def _init_con_sugerencia(self: "Config", *args: Any, **kw: Any) -> None:
    try:
        _init_dataclass(self, *args, **kw)
    except TypeError as exc:
        m = _SOBRANTE_RE.search(str(exc))
        if m is None or m.group(1) not in kw:
            raise                                  # otro TypeError (sobran posicionales, o uno de dentro de __post_init__)
        import difflib
        import dataclasses
        mal = m.group(1)
        campos = [f.name for f in dataclasses.fields(Config)]
        cerca = difflib.get_close_matches(mal, campos, n=1, cutoff=0.6)
        pista = (f"¿Quiso decir {cerca[0]!r}?" if cerca
                 else "Los campos válidos, con qué hace cada uno, están en docs/opciones.md")
        raise TypeError(f"Config no tiene el campo {mal!r}. {pista}") from None


Config.__init__ = _init_con_sugerencia             # type: ignore[method-assign]
