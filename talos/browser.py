from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

# Lo que Talos guarda junto a los perfiles, en ``storage_dir``: una identidad con ese nombre usaría esa carpeta como
# perfil (``export_profile(".talos_accounts")`` empaquetaba los almacenes de las demás cuentas).
_CARPETAS_INTERNAS = frozenset(("http_cache", "resource_cache"))   # y todo lo que empieza por ".talos" (.talos_accounts,
                                                                 # .talos_learned, .talos_names)
# Nombres que Talos mismo pone en ``storage_dir``: el stem hasheado de otra identidad (``id_`` + 16 hex: la identidad
# «id_d6b96a97d147daaa» abría la carpeta de «../x») y el temporal con el que se siembra un worker
# (``<carpeta>.tmp-<pid>``, y desde r12 ``<carpeta>.tmp-<pid>.<16 hex>`` con su marca de vida ``….lock``, que se borra
# con rmtree). Una identidad con esa forma va también al stem hasheado. Lo mismo
# las hermanas del cambio de carpeta de import_profile(overwrite=True) (``.<carpeta>.imp-<marca>``, ``.viejo-``,
# ``.descarte-`` y el candado ``.<carpeta>.cambio``, en profilelock): la identidad «.a.viejo-<marca>» abría el perfil
# anterior de «a», y la recuperación de «a» podía mover o borrar la carpeta de esa otra identidad. Y la cola de la
# espera justa, ``.<carpeta>.cola``: la identidad «.a.cola» tendría por perfil los turnos de «a».
_NOMBRES_DE_TALOS = re.compile(
    r"(?i)id_[0-9a-f]{16}|.*\.tmp-[0-9]+(?:\.[0-9a-f]{16}(?:\.lock)?)?"
    r"|\..+\.(?:cambio|cola|(?:imp|viejo|descarte)-[0-9a-f]{8})")


def _safe_identity(identity: str) -> str:
    """Nombre de carpeta SEGURO para una identidad (que es DATO no confiable). Una identidad 'limpia' (letras,
    dígitos, ``-_.#``) se conserva tal cual (p.ej. 'default', 'base#w1'); cualquiera con separadores de ruta,
    '..' u otros caracteres se mapea a un stem hasheado estable → nunca escapa ``storage_dir``. También van al stem
    hasheado los nombres de las carpetas internas de ``storage_dir`` (sin distinguir mayúsculas), los que tienen la
    forma de un nombre que pone Talos (``_NOMBRES_DE_TALOS``) y, en Windows, los que acaban en punto (Windows lo
    quita: «foo.» abriría la carpeta de «foo»)."""
    s = str(identity if identity is not None else "default")
    if (s and s not in (".", "..") and re.fullmatch(r"[A-Za-z0-9._#\-]+", s) and ".." not in s
            and s.casefold() not in _CARPETAS_INTERNAS and not s.casefold().startswith(".talos")
            and not _NOMBRES_DE_TALOS.fullmatch(s)
            and not (os.name == "nt" and s.endswith("."))):
        return s
    return "id_" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def profile_path(storage_dir: "Path", identity: str) -> "Path":
    """Ruta ABSOLUTA del perfil de una identidad bajo ``storage_dir``, SIN crear la carpeta. Fuente única de la
    verdad del path (la usan :meth:`TalosBrowser.profile_dir` y el watchdog del runner para computar el marcador
    del user-data-dir sin instanciar el navegador). Nunca escapa ``storage_dir``: ante una identidad no
    representable (separadores/'..') cae a un stem hasheado seguro (igual criterio que ``_safe_identity``)."""
    base = resolver(storage_dir)
    nombre = _safe_identity(identity)
    d = resolver(base / nombre)
    if base != d and base not in d.parents:              # defensa en profundidad: nunca fuera de storage_dir
        nombre = "id_" + hashlib.sha256(str(identity).encode("utf-8")).hexdigest()[:16]
        d = resolver(base / nombre)
    rechazar_carpeta_confundida(base, nombre, identity)
    return d


def _nombre_confundido(base: "Path", nombre: str) -> "str | None":
    """Si ``base/nombre`` existe pero ninguna entrada de ``base`` se llama EXACTAMENTE ``nombre``, el sistema de
    archivos lo confunde con otra cosa: no distingue mayúsculas (Windows, macOS, montajes de Docker Desktop, ext4 con
    casefold), recorta el punto final (Windows) o es un nombre reservado (``NUL``). Devuelve con qué lo confunde (la
    entrada, o ``"?"`` si no se ve); ``None`` si no hay confusión o no se pudo mirar (no existe todavía, sin permiso)."""
    try:
        if not os.path.lexists(os.path.join(base, nombre)):
            return None
        entradas = os.listdir(base)
    except OSError:
        return None
    if nombre in entradas:
        return None
    clave = nombre.rstrip(". ").casefold()
    return next((e for e in entradas if e.rstrip(". ").casefold() == clave), "?")


def rechazar_carpeta_confundida(base: "Path", nombre: str, identity: Any) -> None:
    """``ValueError`` si la carpeta ``nombre`` de ``identity`` es, en este sistema de archivos, la de OTRA entrada
    (p. ej. ``Cuenta`` y ``cuenta`` en Windows): las dos identidades compartirían perfil, cookies, sesión y candado.
    No mueve ni renombra nada: donde el sistema sí las distingue (Linux con ext4), cada una sigue con su carpeta."""
    otro = _nombre_confundido(Path(base), nombre)
    if otro is None:
        return
    con = f"con la carpeta existente {otro!r}" if otro != "?" else "con otra cosa (¿un nombre reservado como NUL?)"
    raise ValueError(f"la identidad {str(identity)!r} no tiene carpeta propia: este sistema de archivos confunde "
                     f"{nombre!r} {con} (no distingue mayúsculas o recorta el punto final) y compartirían perfil, "
                     "cookies y sesión. Usa exactamente ese nombre si es la misma cuenta, u otro si es otra")

# Quick win de reputación: Patchright es un drop-in de Playwright que cierra la fuga CDP
# `Runtime.enable` (delator #1 de Playwright frente a reCAPTCHA). Si está instalado, se usa AUTOMÁTICO
# (incluso sobre el Chromium bundled ya cierra la fuga, que es el 90 % del beneficio); si no, cae a
# Playwright sin romper nada. Instalar Patchright + su navegador es un paso OPERATIVO con consentimiento
# (en una máquina compartida): ver la sección de plataformas de docs/GUIA.md.
# ``TALOS_DRIVER=playwright`` usa Playwright aunque patchright esté instalado (``talos/_driver.py``).
from ._cierre import cerrar_pestana as _cerrar_pestana
from ._driver import elegido as _driver_elegido

if _driver_elegido() == "patchright":
    from patchright.sync_api import BrowserContext, sync_playwright  # type: ignore
    _STEALTH_DRIVER = "patchright"
else:
    from playwright.sync_api import BrowserContext, sync_playwright
    _STEALTH_DRIVER = "playwright"

from . import _pwint
from . import hostgate as _hostgate
from . import jobobject as _jobobject
from . import sitecookies as _sitecookies
from ._hilo import hilo_id
from ._rutas import resolver
from .config import Config, Headless, validar_browser_model
from .metrics import get_logger, log_kv  # sin ciclo: metrics solo depende de stdlib
from .profilelock import ProfileInUseError, ProfileLock  # noqa: F401 — ProfileInUseError se re-exporta aquí
from .resource_block import ResourceBlocker, normalize_types
from .session_cookies import SessionCookieKeeper

# ---- driver de Playwright compartido (Config.reuse_driver, opt-in) -------------------------------------------------
# ``sync_playwright().start()`` lanza el proceso node del driver (≈0,6 s medidos con ``bench/perfil.py``) y cada
# ``TalosBrowser.start()`` lo repetía, p. ej. una vez por ``RecipeRunner.run``. Con ``reuse_driver`` el driver vive
# POR HILO (la API sync de Playwright está atada al hilo que la arrancó): el primer ``start()`` lo lanza y los
# siguientes lo reusan; ``stop()`` solo suelta la referencia. Se detiene al salir el hilo principal (atexit) o con
# :func:`shutdown_shared_driver`. En hilos efímeros NO conviene (el driver de un hilo que muere queda vivo hasta que
# sale el proceso): úselo en el hilo que corre muchas tareas.
_SHARED = threading.local()
_ATEXIT_PUESTO = False


def shutdown_shared_driver() -> None:
    """Detiene el driver compartido DE ESTE HILO (si lo hay). Idempotente; no toca los navegadores abiertos con
    ``reuse_driver`` apagado."""
    pw = getattr(_SHARED, "pw", None)
    job = getattr(_SHARED, "job", None)
    _SHARED.pw = None
    _SHARED.job = None
    _SHARED.users = 0
    if pw is not None:
        try:
            pw.stop()
        except Exception:  # noqa: BLE001 — al cerrar no se enmascara nada
            pass
    if job is not None:
        _jobobject.cerrar_job(job)     # con KILL_ON_JOB_CLOSE mata lo que haya sobrevivido al stop() del driver


def _driver_vivo(pw) -> bool:
    """¿La conexión con el driver sigue abierta? Cuando muere el proceso node, Playwright (1.61) lo anota en el
    ``on_error_future`` del transporte («Connection closed while reading from the driver») y, tras ``stop``, en
    ``_closed_error``. Sin forma de saberlo (otra versión) se asume vivo, como antes."""
    con = getattr(getattr(pw, "_impl_obj", None), "_connection", None)
    if con is None:
        return True
    if getattr(con, "_closed_error", None) is not None:
        return False
    transporte = _pwint.transporte(pw)
    try:
        fut = getattr(transporte, "on_error_future", None)
        if fut is not None and fut.done():
            return False
        proc = getattr(transporte, "_proc", None)
        return proc is None or proc.returncode is None
    except Exception:  # noqa: BLE001 — sin certeza, vivo (no se descarta un driver que otros usan)
        return True


def _arrancar_driver(config=None):
    """Arranca un driver de Playwright. Con ``Config.kill_on_close`` / ``memory_limit_mb`` lo mete en un Job Object
    justo después de arrancarlo y ANTES de que se lance Chromium (los hijos heredan el job). Devuelve ``(pw, job)``;
    ``job`` es ``None`` si no se pidió o falló (queda avisado una vez en el log); en POSIX es el vigía de
    ``talos/_vigia.py``, que hace de Job Object."""
    if config is None or not getattr(config, "job_object", False):
        return sync_playwright().start(), None
    with _jobobject.arranque_mu:       # un hilo a la vez: así el único ``node`` nuevo es el de ESTE arranque
        antes = _jobobject.instantanea_drivers() if _jobobject.disponible() else set()
        pw = sync_playwright().start()
        pid = _jobobject.pid_driver_nuevo(antes, pw) if _jobobject.disponible() else None
        job = _jobobject.poner_driver_en_job(pid, bool(config.kill_on_close or config.memory_limit_mb),
                                             config.memory_limit_mb)
    return pw, job


def _driver_compartido(config=None):
    global _ATEXIT_PUESTO
    pw = getattr(_SHARED, "pw", None)
    if pw is not None and not _driver_vivo(pw):   # el driver del hilo murió: se descarta y se lanza otro
        shutdown_shared_driver()
        pw = None
    if pw is None:
        pw, job = _arrancar_driver(config)
        _SHARED.pw = pw
        _SHARED.job = job              # un job por driver compartido: se cierra en shutdown_shared_driver()
        _SHARED.users = 0
        if not _ATEXIT_PUESTO and threading.current_thread() is threading.main_thread():
            import atexit
            atexit.register(shutdown_shared_driver)
            _ATEXIT_PUESTO = True
    _SHARED.users = getattr(_SHARED, "users", 0) + 1
    return pw


_AVISO_JOB_PUENTE = False


def _puente_playwright(config):
    """``Config.browser_model='driver'`` o ``'shared'``: un manejador sobre el driver ÚNICO del proceso
    (``talos.puente``); su ``stop()`` cierra lo que abrió este navegador, no el driver. Sin Job Object:
    ``kill_on_close``/``memory_limit_mb`` no aplican (se avisa una vez)."""
    global _AVISO_JOB_PUENTE
    from . import puente as _puente
    if getattr(config, "job_object", False) and not _AVISO_JOB_PUENTE:
        _AVISO_JOB_PUENTE = True
        log_kv(get_logger("talos.browser"), logging.WARNING, "job_object_not_applied",
               browser_model=getattr(config, "browser_model", "driver"))
    return _puente.start_playwright()


# Opciones de ``launch_persistent_context`` que en ``browser_model='shared'`` son del Chromium (``launch``), no del
# contexto: eligen con qué Chromium compartido se abre la identidad.
_LANZAMIENTO = ("headless", "channel", "args", "chromium_sandbox", "env", "downloads_path",  # al launch
                "traces_dir")

# Candados de Chromium que deja un navegador muerto a mitad. ``lockfile`` es el de Windows (medido por el caso 02).
_CHROMIUM_LOCKS = ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile")


@dataclass
class _ContextState:
    """Lo que Talos sabe de un contexto que abrió (por ``id(ctx)`` mientras está abierto)."""
    identity: str
    owner_thread: int
    keeper: "SessionCookieKeeper | None"
    state: Any = None          # browser_model='shared': su SharedStateKeeper (storage_state sellado)
    sealed: Any = None         # Config.seal_profile: su SealedProfile (la traza se sella con su clave)


_CHROMIUM_EXIT_GRACE_S = 3.0   # un Chromium recién matado (watchdog) tarda unos ms en soltar su lockfile
# Esperas antes de cada relanzamiento tras un Chromium que salió con RESULT_CODE_PROFILE_IN_USE (21).
_REINTENTOS_PERFIL_EN_USO_S = (0.5, 1.5)
_PERFIL_EN_USO = re.compile(r"exitCode=21\b")


def _perfil_en_uso(exc: BaseException) -> bool:
    """¿El Chromium salió con ``RESULT_CODE_PROFILE_IN_USE`` (21)? Playwright lo deja en el registro del error
    (``<process did exit: exitCode=21, signal=null>``)."""
    return bool(_PERFIL_EN_USO.search(str(exc)))


def _limpiar_browsermetrics(prof: Path) -> int:
    """Borra los ``BrowserMetrics/*.pma`` que Chrome con ventana deja en el perfil (4 MiB por lanzamiento).
    SOLO lo llama el dueño del :class:`ProfileLock` con el navegador ya cerrado. Un archivo que no se deja borrar
    (lo usa un Chromium vivo) se omite. Devuelve cuántos borró."""
    n = 0
    try:
        for f in (prof / "BrowserMetrics").glob("*.pma"):
            try:
                f.unlink()
                n += 1
            except OSError:
                pass
    except OSError:
        pass
    return n


_CACHE_PERFIL = ("Cache", "Code Cache", "GPUCache", "DawnWebGPUCache", "DawnGraphiteCache")


def _carpetas_cache_perfil(prof: Path) -> list:
    """Carpetas de caché HTTP/código/GPU que existen en ``Default`` y ``Profile N`` del perfil."""
    try:
        subs = [d for d in prof.iterdir() if d.is_dir() and (d.name == "Default" or d.name.startswith("Profile "))]
    except OSError:
        return []
    return [sub / nombre for sub in subs for nombre in _CACHE_PERFIL if (sub / nombre).is_dir()]


def _bytes_carpeta(d: Path) -> int:
    n = 0
    try:
        for f in d.rglob("*"):
            try:
                if f.is_file():
                    n += f.stat().st_size
            except OSError:
                pass
    except OSError:          # una subcarpeta que desaparece a mitad del recorrido (3.10/3.11 lanzan aquí)
        pass
    return n


def _limpiar_cache_perfil(prof: Path) -> int:
    """Borra la caché HTTP/código/GPU de Chromium (``Default/Cache``, ``Code Cache``, ``GPUCache`` y las de Dawn) del
    perfil. NO toca cookies, ``Local Storage``, IndexedDB ni ``Service Worker`` (eso es sesión/estado del sitio). SOLO
    lo llama el dueño del :class:`ProfileLock` con el navegador ya cerrado. Devuelve los bytes liberados."""
    import shutil
    n = 0
    for d in _carpetas_cache_perfil(prof):
        n += _bytes_carpeta(d)
        shutil.rmtree(d, ignore_errors=True)
    return n


def _acotar_cache_perfil(prof: Path, tope_bytes: int) -> int:
    """Si la caché del perfil pasa de ``tope_bytes`` la borra entera (como :func:`_limpiar_cache_perfil`); si no, no
    toca nada. Entera y no por entradas: el formato en disco de Chromium cambia por SO (blockfile en Windows, simple
    cache en Linux) y quitar archivos sueltos deja referencias colgando. Mismas reglas de candado. Devuelve los bytes
    liberados (0 si estaba por debajo)."""
    if sum(_bytes_carpeta(d) for d in _carpetas_cache_perfil(prof)) <= tope_bytes:
        return 0
    return _limpiar_cache_perfil(prof)


def _clear_stale_chromium_locks(prof: Path, identity: str, *, grace_s: float | None = None) -> None:
    """Borra los candados rancios de Chromium. SOLO lo llama el dueño del :class:`ProfileLock`: si el SO le dio el
    candado de Talos, el navegador de Talos que tenía el perfil murió. En Windows, un ``lockfile`` que no se deja
    borrar (violación de uso compartido; medido en ``test_browser_real``) es la prueba de que un Chromium sigue vivo
    con el perfil: se reintenta durante ``grace_s`` (el que mató el watchdog termina de morir) y, si sigue, es un
    HUÉRFANO; lanzar otro reventaría con ``TargetClosedError``, así que se falla con un error propio y claro."""
    grace_s = _CHROMIUM_EXIT_GRACE_S if grace_s is None else grace_s
    for lock in _CHROMIUM_LOCKS:
        deadline = time.monotonic() + grace_s
        while True:
            try:
                (prof / lock).unlink()
            except FileNotFoundError:
                pass
            except PermissionError:
                if os.name == "nt" and lock == "lockfile":
                    if time.monotonic() < deadline:
                        time.sleep(0.1)
                        continue
                    raise ProfileInUseError(identity, reason="chromium_alive") from None
            except OSError:
                pass
            break

# Hace que la página SIEMPRE se crea visible/enfocada, para sitios que condicionan
# su JS a la Page Visibility API o document.hasFocus().
_INIT_SCRIPT = """
Object.defineProperty(document, 'visibilityState', {get: () => 'visible'});
Object.defineProperty(document, 'hidden', {get: () => false});
document.hasFocus = () => true;
"""


_AVISO_PATCHRIGHT_VENTANA = True    # una vez por proceso


def _avisar_patchright_con_ventana(config: Any) -> None:
    """Con patchright y una ventana (INVISIBLE/VISIBLE) una página con iframes no llega a ``load``: patchright inyecta
    los ``add_init_script`` (el de visibilidad de Talos va siempre) reescribiendo cada documento por una ruta, y con
    ventana el ``load`` del marco principal no vuelve (medido con patchright 1.64.1 / Chromium 149; con
    ``Headless.NEW`` y ``OLD`` sí). Solo avisa en el log; no cambia nada."""
    global _AVISO_PATCHRIGHT_VENTANA
    if _STEALTH_DRIVER != "patchright" or not _AVISO_PATCHRIGHT_VENTANA:
        return
    if getattr(config, "headless", None) in (Headless.INVISIBLE, Headless.VISIBLE):
        _AVISO_PATCHRIGHT_VENTANA = False
        log_kv(get_logger("talos.browser"), logging.WARNING, "patchright_ventana_iframes",
               headless=str(getattr(config.headless, "value", config.headless)),
               detalle="con patchright y ventana, una pagina con iframes de otro sitio puede no llegar a 'load'; "
                       "use Headless.NEW/OLD, wait_until='domcontentloaded' o TALOS_DRIVER=playwright")


def _instalar_cache_recursos(ctx: "BrowserContext", cache: Any) -> Any:
    """Caché inyectada (``Config.resource_cache``): registrada ANTES que el bloqueador y la guarda para que corra la
    última (lo abortado no llega a ella). Devuelve la caché si quedó puesta (para quitarla de un contexto ajeno)."""
    if cache is not None:
        try:
            cache.instalar(ctx)
            return cache
        except Exception as exc:  # noqa: BLE001 — sin caché se navega igual
            log_kv(get_logger("talos.browser"), logging.WARNING, "resource_cache_not_installed",
                   error=type(exc).__name__)
    return None


# Guarda SSRF y WebRTC: sin esto WebRTC manda UDP (STUN, comprobaciones ICE) a cualquier IP, por fuera del proxy y de la
# ruta. Con la política solo sale por el proxy (TCP, por el GuardProxy, que revisa el destino): sin UDP ni candidatos
# locales. Medido con el Chromium 1248 de Playwright 1.61 (``tests/test_netguard_salida.py``; ahí
# ``--force-webrtc-ip-handling-policy`` no hace nada); los builds 1228 y 1234 y Chrome 155 traen el mismo nombre.
_WEBRTC_GUARDA = "--webrtc-ip-handling-policy=disable_non_proxied_udp"


def _entorno_chromium(config) -> "dict | None":
    """El entorno de Chromium sin las variables de ``Config.browser_env_scrub`` (la clave de sellado, las API keys).
    Sin ``env`` Playwright le pasa a Chromium el entorno entero del driver, y cada proceso de Chromium, renderers
    incluidos, lleva la clave en su memoria (medido en Linux leyendo ``/proc/<pid>/mem``; ``/proc/<pid>/environ`` no
    lo muestra porque Chromium reescribe esa zona con su título de proceso): un renderer comprometido por una página
    hostil la leería aun con el sandbox puesto. ``None`` si no hay nada que quitar: Chromium hereda el entorno del
    driver, como siempre. Si no, recibe el entorno ACTUAL de Python sin esas variables."""
    import fnmatch
    pats = getattr(config, "browser_env_scrub", ()) or ()
    if isinstance(pats, str):
        pats = (pats,)
    win = os.name == "nt"                      # en Windows los nombres no distinguen mayúsculas (os.environ: MAYÚS)
    pats = [p.upper() if win else p for p in pats if p]
    quitar = {k for k in os.environ if any(fnmatch.fnmatchcase(k.upper() if win else k, p) for p in pats)}
    if not quitar:
        return None
    return {k: v for k, v in os.environ.items() if k not in quitar}


def _instalar_guarda(ctx: "BrowserContext", guard: Any) -> Any:
    """Guarda SSRF en el contexto (``Config.block_private_networks``): ruta que aborta destinos internos, registrada
    DESPUÉS de las demás rutas del contexto para que corra primero (lo permitido sigue con ``fallback()``). Devuelve
    el manejador de la ruta, o ``None``."""
    if guard is None:
        return None
    from .netguard import RouteGuard
    manejador = RouteGuard(guard)
    ctx.route("**/*", manejador)
    ctx.talos_netguard = guard
    return manejador


def _quitar_de_contexto_ajeno(ctx: "BrowserContext", deshacer: list) -> None:
    """``cdp_default_context``: el contexto sobrevive a Talos, así que se quita todo lo que Talos le puso (rutas y
    oyentes), en orden inverso. Sin esto se acumulaban en cada ``context()`` y seguían atendiendo las pestañas del
    dueño después de salir."""
    for quitar in reversed(deshacer):
        try:
            quitar()
        except Exception:  # noqa: BLE001 — contexto cerrado o ya quitado
            pass


def playwright_proxy(url: "str | None") -> "dict | None":
    """Config de proxy de Playwright desde ``"http://user:pass@host:port"``.

    Chromium NO autentica con credenciales embebidas en ``server`` (falla con ``ERR_INVALID_AUTH_CREDENTIALS``):
    hay que pasarlas aparte como ``username``/``password``. Se decodifican (percent-decoding) porque en una URL un
    ``@``/``:``/``/`` dentro de la clave va escapado. Sin credenciales, ``{"server": url}`` igual que antes."""
    if not url:
        return None
    from urllib.parse import unquote, urlsplit
    try:
        u = urlsplit(url)
        host, port = u.hostname, u.port
    except ValueError:
        return {"server": url}
    if not (u.username or u.password) or not host or not u.scheme:
        return {"server": url}
    hostpart = f"[{host}]" if ":" in host else host         # IPv6 literal
    cfg = {"server": f"{u.scheme}://{hostpart}" + (f":{port}" if port else ""),
           "username": unquote(u.username or "")}
    if u.password is not None:
        cfg["password"] = unquote(u.password)
    return cfg


def trace_path(config: Config, label: str) -> Path:
    """Ruta del .zip de trace de ``label`` dentro de ``evidence_dir`` (label saneado: es DATO)."""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(label))[:40] or "trace"
    tdir = Path(config.evidence_dir)
    tzip = resolver(tdir / f"{safe}_trace.zip")
    if resolver(tdir) not in tzip.parents:                  # defensa en profundidad: nunca fuera de evidence_dir
        raise ValueError("trace path fuera de evidence_dir")
    return tzip


def _detener_traza(ctx, tzip: Path, sellado=None) -> Path:
    """Cierra la traza de ``ctx`` en ``tzip`` y devuelve dónde quedó. Con el perfil sellado (``sellado``) el ``.zip``
    se escribe en la RAM del perfil, se sella con su clave en ``tzip`` + ``.sealed`` y el claro se borra: la traza
    lleva capturas, el DOM y las cabeceras con ``Cookie`` de la cuenta (``sealedprofile.open_trace`` la abre). Si el
    sellado falla, no queda nada en claro en el disco (la excepción sube)."""
    if sellado is None:
        ctx.tracing.stop(path=str(tzip))
        return tzip
    claro = sellado.traces_dir() / f"{os.getpid()}-{uuid.uuid4().hex[:12]}-{tzip.name}"   # único: dos a la vez
    ctx.tracing.stop(path=str(claro))
    return sellado.seal_trace(claro, tzip)


def profile_path_for(config: Config, identity: str) -> "Path":
    """Como :func:`profile_path`, pero con ``Config.hide_identity`` (opt-in) la carpeta lleva un nombre derivado de la
    identidad (:mod:`talos.identityalias`) en vez de la identidad misma."""
    if getattr(config, "hide_identity", False):
        from .identityalias import alias
        from .metrics import register_identity_alias
        base = resolver(config.storage_dir)
        # Se deriva del mismo nombre que tendría la carpeta sin el flag (None → 'default'), así que los workers de
        # run_concurrent (concurrent._seed_worker_profile) y el navegador eligen la misma carpeta.
        nombre = alias(base, _safe_identity(identity), getattr(config, "seal_key", None))
        register_identity_alias(str(identity), nombre)
        return base / nombre
    return profile_path(config.storage_dir, identity)


def _atomic_write_text(path: Path, text: str) -> None:
    """Escritura atómica (``tmp`` + ``os.replace``): un lector ve el archivo viejo COMPLETO o el nuevo COMPLETO."""
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _fingerprint_to_dict(fp) -> dict:
    """Serializa un :class:`talos.fingerprint.Fingerprint` a dict JSON-able (tuplas → listas)."""
    from dataclasses import asdict
    return asdict(fp)


def _fingerprint_from_dict(data: dict):
    """Reconstruye un :class:`talos.fingerprint.Fingerprint` desde ``fp.json``. Coacciona a tupla los campos que
    lo son y descarta claves desconocidas (robustez ante versiones distintas del dataclass)."""
    from .fingerprint import Fingerprint
    fields = set(Fingerprint.__dataclass_fields__)
    d = {k: v for k, v in dict(data).items() if k in fields}
    for k in ("languages", "screen", "viewport"):
        if isinstance(d.get(k), list):
            d[k] = tuple(d[k])
    return Fingerprint(**d)


# Playwright deja tras cada contexto/página un grafo de objetos con ciclos (padre↔hijo, emisores de eventos con su
# candado). Los libera el recolector cíclico, pero solo en la generación 2, que casi nunca corre en un proceso con
# un montón estable: medido, cada ciclo de contexto deja ~17 semáforos del SO (un ``threading.Lock`` es un semáforo
# en Windows) hasta que corre una recolección completa; una hora de uso llegó a 1500 handles retenidos. Se fuerza una
# al cerrar un contexto o el navegador, como mucho una cada ``_GC_CADA_S`` s para no gravar a quien abre cientos.
_GC_CADA_S = 2.0
_gc_mu = threading.Lock()
_gc_ultima = 0.0


def _recolectar_ciclos(forzar: bool = False) -> bool:
    global _gc_ultima
    ahora = time.monotonic()
    with _gc_mu:
        if not forzar and ahora - _gc_ultima < _GC_CADA_S:
            return False
        _gc_ultima = ahora
    gc.collect()
    return True


_CDP_LOCAL = ("127.0.0.1", "localhost", "::1")


def validar_cdp_url(url: str, allow_remote: bool = False) -> str:
    """Valida ``Config.cdp_url``: esquema http/https/ws/wss y, salvo ``allow_remote``, host de este equipo. CDP da
    control TOTAL del navegador (cookies, sesiones, ejecutar JS): apuntarlo a un host ajeno sin decirlo es un error."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(str(url))
        host = u.hostname
        u.port  # noqa: B018 — fuerza la validación del puerto
    except ValueError as exc:
        raise ValueError(f"cdp_url inválida: {exc}") from None
    if u.scheme not in ("http", "https", "ws", "wss") or not host:
        raise ValueError("cdp_url debe ser http(s)://host:puerto o ws(s)://host:puerto/...")
    if host.lower() not in _CDP_LOCAL and not allow_remote:
        raise ValueError(f"cdp_url apunta a un host remoto ({host}); solo 127.0.0.1/localhost por defecto. "
                         "Si es a propósito: Config(cdp_allow_remote=True)")
    return str(url)


def _cdp_partes_secretas(url: str) -> list:
    """Lo de ``cdp_url`` que puede ser una credencial de un servicio remoto: usuario y clave, la ruta
    (``/devtools/browser/<id>``), la query (``?token=``) y el fragmento. De la más larga a la más corta."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(str(url))
    except ValueError:
        return [str(url)]
    partes = [u.netloc.rsplit("@", 1)[0] + "@"] if "@" in u.netloc else []
    partes += [p for p in (u.path if u.path not in ("", "/") else "", u.query, u.fragment) if p]
    return sorted(partes, key=len, reverse=True)


def _cdp_sin_secretos(texto: str, url: str) -> str:
    """``texto`` (la URL misma, o el mensaje de un error de Playwright, que la repite) sin esas partes."""
    for p in _cdp_partes_secretas(url):
        texto = texto.replace(p, "…")
    return texto


class TalosBrowser:
    """Chromium con PERFIL PERSISTENTE por identidad.

    Cada identidad tiene su propio ``user-data-dir`` en disco
    (``<storage_dir>/<identity>/``), así que **cookies, historial, caché,
    localStorage y la sesión se acumulan entre ejecuciones**. El navegador se va
    viendo "usado", no recién instalado — y esa confianza acumulada es justo lo que
    premian sistemas como reCAPTCHA v2-checkbox (cada interacción ayuda a la próxima).

    Para asociar una cuenta (p. ej. Google) basta loguearse UNA vez en ese perfil
    (ver ``talos login <identity>``); la sesión queda guardada en el perfil.

    Driver de Playwright: con ``Config.browser_model="persistent"`` (defecto) cada ``start()`` lanza su propio
    proceso ``node`` (o el del hilo con ``reuse_driver``); con ``"driver"`` todos los ``TalosBrowser`` del proceso
    comparten UNO (``talos.puente``) y cada identidad sigue con su Chromium persistente real. Ver ``talos/puente.py``.

    Es un context manager:

        with TalosBrowser(Config()) as browser:
            with browser.context("mi_sitio") as ctx:
                page = ctx.new_page()
                ...
    """

    def __init__(self, config: Config | None = None):
        self.config = config or Config()
        self._pw: Any = None
        self._pw_compartido = False   # True: ``_pw`` es el driver compartido del hilo (Config.reuse_driver)
        self._job = None              # handle del Job Object del driver propio (kill_on_close/memory_limit_mb)
        self.last_trace: Path | None = None   # .zip del último trace escrito por context(trace_label=...)
        self._driver_logged = False   # observabilidad: se loguea el driver (patchright/playwright) 1 sola vez
        self._states: dict[int, _ContextState] = {}   # id(ctx) → estado Talos, solo mientras el contexto está abierto
        self._cdp: Any = None         # Browser ajeno conectado por ``Config.cdp_url`` (nunca se cierra: solo se suelta)

    def _cdp_url(self) -> "str | None":
        return getattr(self.config, "cdp_url", None) or None

    def _conectar_cdp(self) -> None:
        url = validar_cdp_url(self._cdp_url(), getattr(self.config, "cdp_allow_remote", False))
        cfg = self.config
        ignoradas = [n for n, v in (("extra_args", cfg.extra_args), ("headless", cfg.headless != Config().headless),
                                    ("low_end_device_mode", cfg.low_end_device_mode),
                                    ("chromium_sandbox", getattr(cfg, "chromium_sandbox", False)),
                                    ("kill_on_close", cfg.kill_on_close), ("memory_limit_mb", cfg.memory_limit_mb),
                                    ("persist_session_cookies", cfg.persist_session_cookies),
                                    ("spoof_fingerprint", cfg.spoof_fingerprint),
                                    ("learned_state", getattr(cfg, "learned_state", None) == "identity"),
                                    ("TALOS_BROWSER_CHANNEL", os.environ.get("TALOS_BROWSER_CHANNEL", "").strip()))
                     if v]
        log_kv(get_logger("talos.browser"), logging.INFO, "browser_connect_cdp",
               cdp_url=_cdp_sin_secretos(url, url), default_context=bool(getattr(cfg, "cdp_default_context", False)),
               ignored_options=",".join(ignoradas) or "-")
        try:
            self._cdp = self._pw.chromium.connect_over_cdp(url, timeout=cfg.nav_timeout_ms)
        except Exception as exc:
            self.stop()                       # no dejar el driver vivo si no hay a quién conectarse
            # Playwright repite la URL en el mensaje (clave, ruta con el id, ?token=): llegaría a RunResult.error,
            # la DLQ y el diario. Mismo tipo de excepción, sin el original encadenado (lo mostraría la traza).
            limpio = _cdp_sin_secretos(str(exc), url)
            if limpio == str(exc):
                raise
            try:
                nuevo = type(exc)(limpio)
            except Exception:  # noqa: BLE001 — un tipo que no se construye con un texto
                nuevo = RuntimeError(limpio)
            raise nuevo from None

    def start(self) -> "TalosBrowser":
        # Config.browser_model='driver'/'shared' (opt-in): un driver por PROCESO (talos.puente) en vez de uno por start().
        puente = validar_browser_model(getattr(self.config, "browser_model", "persistent")) in ("driver", "shared")
        if not getattr(self, "_senales", False):     # Config.graceful_signals: Ctrl+C/SIGTERM cierran en orden
            from . import _senales
            self._senales = _senales.instalar(self.config)
        if self._cdp_url():
            validar_cdp_url(self._cdp_url(), getattr(self.config, "cdp_allow_remote", False))   # falla ANTES del driver
            if puente:
                self._pw = _puente_playwright(None)
                self._pw_compartido = False
            elif getattr(self.config, "reuse_driver", False):
                self._pw = _driver_compartido(None)       # sin Job Object: el navegador no es nuestro
                self._pw_compartido = True
            else:
                self._pw, self._job = _arrancar_driver(None)
                self._pw_compartido = False
            self._conectar_cdp()
            return self
        if puente:
            self._pw = _puente_playwright(self.config)
            self._pw_compartido = False
        elif getattr(self.config, "reuse_driver", False):
            self._pw = _driver_compartido(self.config)
            self._pw_compartido = True
        else:
            self._pw, self._job = _arrancar_driver(self.config)
            self._pw_compartido = False
        return self

    def _mitm_crudo(self, guard, ignore_https_errors: bool):
        """:class:`~talos.mitm.MitmProxy` ya arrancado para UN contexto con ``Config.evidence_warc`` y
        ``Config.evidence_warc_raw`` (opt-in); ``None`` apagado. Revisa con la guarda (si está) y encadena a
        ``Config.proxy``; quien lo pide lo cierra al cerrar el contexto."""
        cfg = self.config
        if not (getattr(cfg, "evidence_warc", False) and getattr(cfg, "evidence_warc_raw", False)):
            return None
        from .mitm import MitmProxy
        return MitmProxy(guard, upstream=getattr(cfg, "proxy", None) or None,
                         verify=not ignore_https_errors).start()

    def _guarda_red(self, proxy_local: bool = True):
        """``(NetGuard, proxy de Playwright)`` con ``Config.block_private_networks``; ``(None, proxy de Config)``
        apagado (idéntico a antes). El navegador sale por un :class:`~talos.netguard.GuardProxy` local (uno por
        TalosBrowser, se cierra en :meth:`stop`): la ruta de Playwright no ve los saltos de una redirección ni el DNS
        de Chromium. Con ``Config.proxy`` (``http://``, ``https://``, SOCKS: :func:`~talos.netguard.upstream_supported`)
        el GuardProxy encadena a él tras revisar con el DNS local y le pide el túnel a la IP revisada; con un esquema que
        no sabe encadenar queda solo la ruta (con aviso). ``<-loopback>`` quita la excepción implícita de Chromium para
        loopback (si no, 127.0.0.1 iría directo, sin pasar por la guarda). ``proxy_local=False`` (el modo crudo: el
        proxy MITM revisa con la misma guarda) no arranca el GuardProxy y devuelve ``(NetGuard o None, None)``."""
        cfg = self.config
        if not getattr(cfg, "block_private_networks", False):
            return None, (playwright_proxy(cfg.proxy) if proxy_local else None)
        from .netguard import GuardProxy, NetGuard, upstream_supported
        guard = getattr(self, "_netguard", None)
        if guard is None:
            guard = self._netguard = NetGuard(getattr(cfg, "private_network_allow", ()) or (),
                                              proxy_dns=True if getattr(cfg, "block_private_proxy_dns", False)
                                              else None)
        guard.blocked.clear()                         # el error claro es el de ESTE contexto
        if not proxy_local:
            return guard, None
        if cfg.proxy and not upstream_supported(cfg.proxy):     # esquema que GuardProxy no encadena: solo la ruta
            logging.getLogger("talos.netguard").warning(
                "block_private_networks con un proxy %s:// que el proxy local de la guarda no sabe encadenar: el "
                "navegador queda solo con la ruta de contexto (no ve los saltos de una redirección)",
                str(cfg.proxy).split(":", 1)[0])
            return guard, playwright_proxy(cfg.proxy)
        gp = getattr(self, "_guard_proxy", None)
        if gp is None:                                # con Config.proxy encadena a él (nunca sale directo)
            gp = self._guard_proxy = GuardProxy(guard, upstream=cfg.proxy or None, auth=True).start()
        pw = {"server": gp.url, "bypass": "<-loopback>"}
        if gp.credentials:                            # credencial de esta instancia (ver GuardProxy)
            pw["username"], pw["password"] = gp.credentials
        return guard, pw

    def stop(self) -> None:
        try:
            self._parar()
        finally:
            if getattr(self, "_senales", False):
                from . import _senales
                self._senales = False
                _senales.soltar(True)

    def _parar(self) -> None:
        gp, self._guard_proxy = getattr(self, "_guard_proxy", None), None
        if gp is not None:
            gp.close()
        cdp, self._cdp = self._cdp, None
        if cdp is not None:
            try:
                cdp.close()      # en una conexión CDP solo SUELTA la conexión: el Chrome ajeno sigue vivo
            except Exception:  # noqa: BLE001 — si ya se cortó, nada que soltar
                pass
        if self._pw:
            if getattr(self, "_pw_compartido", False):
                self._pw = None                       # el driver compartido sigue vivo para el próximo start()
                _SHARED.users = max(0, getattr(_SHARED, "users", 1) - 1)
            else:
                try:
                    self._pw.stop()
                finally:
                    self._pw = None
                    job, self._job = self._job, None
                    _jobobject.cerrar_job(job)   # handle del job propio: se cierra al parar su driver
            _recolectar_ciclos(forzar=True)
        if getattr(self.config, "seal_profile", False):
            # Soltar la clave de sellado de la caché del proceso: cuando nadie más la usa (otro navegador abierto la
            # conserva) su clave derivada se pone a cero (talos.seal.SealKey). La siguiente apertura relee el archivo.
            from . import seal as _seal
            _seal.forget_keys()

    def __enter__(self) -> "TalosBrowser":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def _cache_recursos(self, identity: str, *, ajeno: bool = False, datos: "Path | None" = None,
                        rutas: bool = True):
        """La :class:`~talos.resourcecache.ResourceCache` de este contexto, o ``None`` (apagada o sin poder abrirse:
        sin caché se navega igual). ``datos`` es el ``--user-data-dir`` de Chromium (la carpeta en RAM con
        ``seal_profile``); ``rutas`` dice si Talos ya pone otra ruta en el contexto (``resource_cache_mode="auto"``
        solo inyecta entonces: con una ruta Chromium pierde su caché HTTP, sin ellas la nativa es más rápida). Con
        patchright siempre la hay: el script de visibilidad de Talos va por ``add_init_script`` y patchright lo inyecta
        reescribiendo cada documento por una ruta (medido: sin la caché inyectada, cada ``fetch`` cacheable va al
        servidor).

        Con el perfil sellado y alcance ``identity`` la carpeta ``TalosResourceCache`` va dentro de la carpeta en RAM
        de la identidad (fuera del sellado, se borra al cerrar): nada en claro en el disco. Con ``browser_model=
        "shared"`` el perfil sellado no se abre (Chromium no usa la carpeta), así que esa caché es solo RAM."""
        cfg = self.config
        valor = getattr(cfg, "resource_cache", None)
        if not valor:
            return None
        if ajeno and valor is True:
            return None                      # por CDP el perfil no es de Talos (no se crea carpeta de identidad): nada por defecto, solo con una ruta
        if getattr(cfg, "resource_cache_mode", "always") == "auto" and not rutas and _STEALTH_DRIVER != "patchright":
            return None                      # sin rutas de Talos, la caché nativa de Chromium (con patchright siempre
                                             # hay una: inyecta los add_init_script por una ruta y Chromium pierde la suya)
        from .resourcecache import ResourceCache, resolver_carpeta
        scope = getattr(cfg, "resource_cache_scope", "shared")
        if valor is not True:
            scope = "shared"                 # una ruta propia es una carpeta compartida
        disco_mb = int(cfg.resource_cache_max_mb)
        sellado = False
        if scope == "identity":
            from .sealedprofile import applies
            sellado = applies(cfg)
            if sellado and getattr(cfg, "browser_model", "persistent") == "shared":
                disco_mb = 0                 # el perfil de disco iría en claro: solo RAM caliente
        try:
            perfil = datos if datos is not None else self.profile_dir(identity)
            carpeta = resolver_carpeta(valor, cfg.storage_dir, scope=scope, profile_dir=perfil)
            cache = ResourceCache.para(carpeta, disco_mb * 2**20, int(cfg.resource_cache_ram_mb) * 2**20,
                                       compartida=scope == "shared")
            cache.efimera = sellado          # se olvida al cerrar el contexto (la carpeta en RAM se borra)
            return cache
        except Exception as exc:  # noqa: BLE001
            log_kv(get_logger("talos.browser"), logging.WARNING, "resource_cache_unavailable", identity=identity,
                   error=type(exc).__name__)
            return None

    def profile_dir(self, identity: str) -> Path:
        """Carpeta de perfil persistente para una identidad (se crea si no existe).

        ``identity`` es DATO (puede venir del corpus/retrieval o de una receta compartida), así que se SANITIZA
        antes de usarla como nombre de carpeta: sin esto, una identidad con separadores/'..'
        (``'../../Users/Public/evil'``) escaparía ``storage_dir`` (unlink de locks, copytree y escritura de fp.json
        FUERA del sandbox). Se rechazan los componentes de ruta; ante una identidad no representable se cae a un
        stem hasheado seguro, igual que ``corpus._recipe_id``/``SnapshotStore._path``. Con ``Config.hide_identity``
        el nombre es derivado (:func:`profile_path_for`)."""
        d = profile_path_for(self.config, identity)
        d.mkdir(parents=True, exist_ok=True)
        # Otra vez, ya creada: si dos identidades que el sistema de archivos confunde la crearon a la vez, una sola
        # se llama así en el disco y la otra se rechaza aquí (antes de abrir nada en ella).
        profile_path_for(self.config, identity)
        return d

    def stop_trace(self, ctx, tzip: "str | Path") -> Path:
        """Cierra la traza de un contexto abierto por este navegador en ``tzip`` y devuelve dónde quedó: ``tzip``, o
        ``tzip`` + ``.sealed`` si el perfil está sellado (``Config.seal_profile``). La usa el runner de recetas."""
        st = self._states.get(id(ctx))
        return _detener_traza(ctx, Path(tzip), self._sellador_trazas(getattr(st, "sealed", None),
                                                                     getattr(st, "identity", None)))

    def _sellador_trazas(self, sellado, identity):
        """Quién sella las trazas de un contexto: su :class:`SealedProfile`; con ``seal_profile`` pero sin perfil
        abierto en RAM (``browser_model='shared'``, ``cdp_url``), un :class:`~talos.sealedprofile.TraceSealer`; si no,
        nadie (la traza en claro, como siempre)."""
        if sellado is not None:
            return sellado
        from .sealedprofile import TraceSealer, applies
        return TraceSealer(self.config, identity) if applies(self.config) else None

    def _fingerprint_for(self, profile_dir: Path, identity: str):
        """Fingerprint ANCLADO al perfil. La 1ª vez lo genera coherente con la geo del ``config`` y lo
        guarda en ``<profile_dir>/fp.json``; después lo REUSA tal cual.

        Por qué anclarlo: si se regenerara desde ``config`` en cada corrida, activar el spoof —o cambiar
        ``config.locale`` (que entra en la semilla de ``generate``)— mutaría el UA/OS/GPU de un perfil que YA
        acumuló cookies con otro UA. El servidor vería la misma sesión saltar de SO de golpe (device-binding roto)
        y un detector de continuidad marcaría el salto. Una identidad debe verse IGUAL en el tiempo, así que el
        primer fp elegido queda fijado al perfil mientras exista. Devuelve ``None`` si no logra un fp coherente."""
        from .fingerprint import LOCALE_TZ, generate, is_coherent
        fp_path = profile_dir / "fp.json"
        # 1) Reusar el fp ya anclado (device-binding estable) si existe y parsea.
        if fp_path.exists():
            try:
                return _fingerprint_from_dict(json.loads(fp_path.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001 — fp.json ilegible → regenerar (best-effort)
                pass
        # 2) Primera vez. Aviso si el perfil ya traía estado (cookies/Default) SIN fp anclado: activar el spoof
        #    ahora cambia el UA de un perfil ya "usado" con otro (continuidad de identidad en riesgo). Se procede
        #    igual (el operador optó por el flag), pero se deja rastro observable.
        try:
            if any((profile_dir / n).exists() for n in ("Default", "Cookies", "Network")):
                log_kv(get_logger("talos.browser"), logging.WARNING, "fingerprint_anchor_on_used_profile",
                       identity=identity)
        except Exception:  # noqa: BLE001 — el aviso es best-effort
            pass
        # Si el timezone del config es un valor que NO casa con el locale (p.ej. el default 'UTC' con 'en-US'),
        # pasar None → generate elige un tz plausible del locale (coherencia geo). Un tz explícito coherente se
        # respeta. Locale no mapeado → no se puede juzgar: se respeta el tz dado.
        tz = self.config.timezone
        loc = self.config.locale
        if loc in LOCALE_TZ and tz not in LOCALE_TZ[loc]:
            tz = None
        try:
            fp = generate(identity, locale=loc, timezone=tz)
        except Exception:  # noqa: BLE001 — generación fallida → nativo
            return None
        if not is_coherent(fp):
            return None
        # 3) Anclar (best-effort: si no se puede escribir, se usa igual esta corrida). Con Config.hide_identity el
        #    archivo lleva el alias, no el nombre de la cuenta (nadie lee ``fp.identity`` del anclado).
        guardar = fp
        if getattr(self.config, "hide_identity", False):
            import dataclasses
            from .metrics import identity_label
            guardar = dataclasses.replace(fp, identity=str(identity_label(identity)))
        try:
            _atomic_write_text(fp_path, json.dumps(_fingerprint_to_dict(guardar), ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
        return fp

    def save_session(self, ctx) -> int:
        """Guarda YA las cookies de sesión de ``ctx`` en su perfil (además del guardado automático al cerrar). Úsalo
        tras un inicio de sesión exitoso para que sobreviva a una caída del proceso. Devuelve cuántas guardó.

        Requiere ``Config.persist_session_cookies=True`` (o ``browser_model='shared'``) y debe llamarse desde el HILO
        que abrió el contexto: Playwright síncrono ata el contexto a ese hilo (medido en 1.61: desde otro hilo lanza
        ``greenlet.error`` y deja una devolución de llamada rota en el bucle de eventos). Por eso Talos no guarda en
        segundo plano. Con ``browser_model='shared'`` guarda además el ``storage_state`` sellado de la identidad (sus
        cookies duraderas, localStorage e IndexedDB solo llegan al disco al cerrar o aquí)."""
        st = self._states.get(id(ctx))
        if st is None:
            raise ValueError("ese contexto no lo abrió este TalosBrowser o ya se cerró")
        if st.keeper is None and st.state is None:
            raise ValueError("persist_session_cookies está apagado: no hay dónde reponer la sesión guardada")
        if hilo_id() != st.owner_thread:           # no get_ident(): Linux lo reutiliza al terminar el hilo dueño
            raise RuntimeError("save_session debe llamarse desde el hilo que abrió el contexto (Playwright síncrono)")
        if st.state is not None:
            st.state.save(ctx)
        return st.keeper.save(ctx) if st.keeper is not None else 0

    def blocked_resources(self, ctx) -> dict:
        """Cuenta de recursos abortados por ``block_resources`` en ``ctx`` (``{"image": 3}``); ``{}`` si no bloquea."""
        blk = getattr(ctx, "talos_resource_blocker", None)
        return blk.snapshot() if blk is not None else {}

    def _egress_tag(self):
        """``(Config.proxy, Config.require_proxy)`` o ``None`` si Config no fija egreso (ver ``talos_egress``)."""
        from .cookiesession import egress_tag
        return egress_tag((getattr(self.config, "proxy", None), getattr(self.config, "require_proxy", False)))

    def account(self, name: str, **kw):
        """La cuenta ``name`` vista desde ESTE navegador (:class:`talos.account.Account`): ``lease()`` abre un perfil
        del grupo de la cuenta con la sesión lista y ``ensure_login()`` inicia sesión una sola vez entre hilos y
        procesos. El dueño de la sesión (:class:`talos.account.SessionHost`) es UNO por cuenta y proceso: los hilos
        que usen cada uno su ``TalosBrowser`` (Playwright síncrono es por hilo) comparten el mismo. ``kw`` son los
        parámetros de :class:`~talos.account.SessionHost` (``check_url``, ``login_when``, ``login``, …).

        Egreso: la comprobación HTTP y el latido de la cuenta usan ``Config.proxy`` (un ``proxy=`` en ``kw`` manda) y
        ``Config.require_proxy`` (un ``require_proxy=False`` en ``kw`` NO lo afloja: se suman). Exigido y sin proxy →
        :class:`EgressError` aquí, antes de crear nada."""
        from .account import Account, SessionHost
        from .http import resolve_egress
        proxy = kw.pop("proxy", None) or getattr(self.config, "proxy", None)
        req = bool(kw.pop("require_proxy", False)) or bool(getattr(self.config, "require_proxy", False))
        resolve_egress(proxy, require_proxy=req)          # EgressError si exige y no hay (fail-closed)
        if getattr(self.config, "seal_key", None) is not None:
            kw.setdefault("seal_key", self.config.seal_key)   # sellado del almacén de la cuenta (talos.seal)
        if getattr(self.config, "account_browser_mark", False) is True:
            kw.setdefault("browser_mark", True)           # la marca también en el navegador (talos._marca_cuenta)
        if getattr(self.config, "hide_identity", False):
            # el alias (anotado para los logs) también nombra la carpeta de la cuenta: <storage>/.talos_accounts/h_…
            kw.setdefault("folder_name", profile_path_for(self.config, name).name)
        return Account(SessionHost.shared(name, storage_dir=self.config.storage_dir, proxy=proxy,
                                          require_proxy=req, **kw), self)

    @contextmanager
    def context(self, identity: str = "default", *, service_workers: str = "allow",
                ignore_https_errors: bool = False, block_resources=None,
                identity_wait_s: float | None = None,
                trace_label: str | None = None) -> Iterator[BrowserContext]:
        """Abre el perfil persistente de ``identity``. Todo el estado (cookies,
        historial, login de cuentas) se conserva en disco entre ejecuciones.

        ``service_workers='block'`` desactiva los service workers del contexto: el harness de testeo lo usa para
        que NINGUNA petición escape a ``page.route`` (un SW puede servir requests que el route no ve → el 'condón
        de red' tendría agujeros). Default ``'allow'`` = comportamiento normal de Playwright (sin cambio para prod).

        Un perfil lo usa UN navegador a la vez: si otro hilo o proceso lo tiene abierto, lanza
        :class:`ProfileInUseError` tras ``identity_wait_s`` (default ``Config.identity_wait_s``, 0 = sin espera).
        El contexto lleva ``ctx.talos_identity = identity``: una cuenta (:class:`~talos.account.SessionHost`) no le
        presta su sesión si es de otra identidad.

        ``block_resources`` (``None`` = el de ``Config``; ``()`` = ninguno) aborta esos tipos en TODO el contexto
        (``context.route``: pestañas y popups); la cuenta queda en ``ctx.talos_resource_blocker`` y en
        :meth:`blocked_resources`. Con ``Config.persist_session_cookies`` repone las cookies de sesión guardadas
        antes de devolver el contexto y las guarda al cerrarlo (ver :mod:`talos.session_cookies`).

        ``require_proxy=True`` sin ``config.proxy`` -> :class:`EgressError` ANTES de abrir nada (fail-closed: el
        navegador jamas sale por la IP directa). Con proxy o ``require_proxy`` el contexto lleva
        ``ctx.talos_egress`` y lo HTTP que nace de él (``TalosSession.from_context``, ``check_http``, ``fetch_file``)
        sale por el mismo proxy. ``trace_label`` (con ``config.trace=True``) graba un trace de
        Playwright que se escribe al cerrar el contexto en ``evidence_dir/<label>_trace.zip`` (ruta en
        ``self.last_trace``). Sin ``trace_label`` no se traza aqui (el runner de recetas tiene su propio trace)."""
        if not self._pw:
            raise RuntimeError("Navegador no iniciado; usa start() o 'with TalosBrowser(...)'.")
        if self._cdp is not None:
            # Navegador ajeno: ni ProfileLock ni limpieza de candados ni carpeta de perfil (no es nuestro).
            blk = normalize_types(getattr(self.config, "block_resources", ()) if block_resources is None
                                  else block_resources)
            with self._open_context_cdp(service_workers=service_workers, ignore_https_errors=ignore_https_errors,
                                        blk_types=blk, trace_label=trace_label, identity=identity) as ctx:
                yield ctx
            return
        from .http import resolve_egress
        resolve_egress(getattr(self.config, "proxy", None),
                       require_proxy=getattr(self.config, "require_proxy", False))   # EgressError si exige y no hay
        wait_s = getattr(self.config, "identity_wait_s", 0.0) if identity_wait_s is None else identity_wait_s
        blk_types = normalize_types(getattr(self.config, "block_resources", ()) if block_resources is None
                                    else block_resources)
        prof = profile_path_for(self.config, identity)
        # Candado de Talos ANTES de tocar nada del perfil (carrera «dos dueños del mismo perfil»: ver profilelock). La
        # carpeta se crea con el candado hermano tomado (swap_guard): no en el hueco de un import_profile(overwrite=True)
        # que la está cambiando, y un cambio cortado a mitad se termina antes de abrir (nunca un perfil vacío).
        plock = ProfileLock(prof, identity, swap_guard=True, prepare=lambda: self.profile_dir(identity))
        if getattr(self.config, "identity_fair_wait", False):            # opt-in: turno FIFO (profilelock.FairQueue)
            plock.acquire(wait_s, fair=True)
        else:
            plock.acquire(wait_s)
        datos, sellado = prof, None          # datos = el --user-data-dir de Chromium (en RAM con seal_profile)
        try:
            from .sealedprofile import open_for as _abrir_sellado
            if getattr(self.config, "browser_model", "persistent") == "shared":
                # shared: Chromium no usa la carpeta del perfil (contexto nuevo con storage_state); lo que se guarda es
                # .talos_state, sellado por talos.shared_state. Con seal_profile se exige igual la clave: sin ella, el
                # estado iría en claro y seal_profile promete lo contrario.
                from .sealedprofile import applies as _sella
                if _sella(self.config):
                    from . import seal as _seal
                    if _seal.resolve_key(getattr(self.config, "seal_key", None)) is None:
                        raise _seal.SealKeyError("seal_profile=True necesita una clave de sellado (también con "
                                                 "browser_model='shared'): define TALOS_SEAL_KEY, TALOS_SEAL_KEY_FILE "
                                                 "o Config.seal_key")
                    from .sealedprofile import _avisar_tmp_en_disco
                    _avisar_tmp_en_disco()       # sin perfil en RAM, descargas y trazas van al temporal de Playwright
            else:
                sellado = _abrir_sellado(self.config, prof, identity)   # None si no aplica; sin clave → error claro
                if sellado is not None:
                    datos = sellado.dir
            with self._open_context(identity, prof, service_workers=service_workers,
                                    ignore_https_errors=ignore_https_errors, blk_types=blk_types,
                                    trace_label=trace_label, datos=datos,
                                    descargas=sellado.downloads_dir() if sellado is not None else None,
                                    sellado=sellado) as ctx:
                yield ctx
        finally:
            try:
                if getattr(self.config, "clean_browser_metrics", False):
                    _limpiar_browsermetrics(datos)
                tope_mb = getattr(self.config, "profile_cache_max_mb", None)
                if getattr(self.config, "clean_profile_cache", False):
                    _limpiar_cache_perfil(datos)
                elif tope_mb:
                    libres = _acotar_cache_perfil(datos, int(tope_mb) * 2**20)
                    if libres:
                        log_kv(get_logger("talos.browser"), logging.INFO, "profile_cache_capped", identity=identity,
                               freed_mb=round(libres / 2**20, 1), max_mb=tope_mb)
            except Exception as exc:  # noqa: BLE001 — higiene: ni tapa el resultado ni deja el candado tomado
                log_kv(get_logger("talos.browser"), logging.WARNING, "profile_cleanup_failed", identity=identity,
                       error=type(exc).__name__)
            finally:
                try:
                    if sellado is not None:  # sellar ANTES de soltar el candado: el siguiente dueño abre lo nuevo
                        sellado.close()
                except Exception as exc:  # noqa: BLE001 — el claro queda solo en RAM (con su marca) y se recupera
                    log_kv(get_logger("talos.browser"), logging.ERROR, "profile_seal_failed", identity=identity,
                           error=type(exc).__name__)
                finally:
                    plock.release()          # también si el navegador murió o el lanzamiento reventó

    @contextmanager
    def _open_context_cdp(self, *, service_workers: str, ignore_https_errors: bool, blk_types: tuple,
                          trace_label: str | None, identity: str) -> Iterator[BrowserContext]:
        """Contexto sobre un Chrome ajeno (``Config.cdp_url``). Por defecto uno NUEVO (aislado, se cierra al terminar);
        con ``cdp_default_context`` el contexto por defecto del navegador (no se cierra: solo las páginas que abrió
        Talos). Nunca cierra el navegador ni páginas ajenas."""
        from .http import resolve_egress
        resolve_egress(getattr(self.config, "proxy", None), require_proxy=getattr(self.config, "require_proxy", False))
        cfg = self.config
        if getattr(cfg, "evidence_warc", False) and getattr(cfg, "evidence_warc_raw", False):
            raise RuntimeError("evidence_warc_raw con cdp_url: el navegador ajeno ya está lanzado sin la CA efímera del "
                               "proxy MITM (--ignore-certificate-errors-spki-list); el WARC crudo necesita un Chromium "
                               "lanzado por Talos (o evidence_warc_raw=False: WARC reconstruido)")
        guard, proxy_pw = self._guarda_red()
        propio = not getattr(cfg, "cdp_default_context", False)
        if guard is not None and not propio:         # fail-closed: el contexto por defecto ya tiene su proxy
            raise RuntimeError("block_private_networks con cdp_default_context=True: el contexto por defecto del "
                               "navegador ajeno no sale por el proxy local de la guarda (solo quedaría la ruta, que no "
                               "ve los saltos de una redirección); use cdp_default_context=False")
        if guard is not None and not getattr(self, "_aviso_webrtc_cdp", False):
            self._aviso_webrtc_cdp = True
            logging.getLogger("talos.netguard").warning(
                "block_private_networks con cdp_url: WebRTC depende de cómo se lanzó ese navegador (Talos no le pasa "
                "%s); sin ese switch, WebRTC puede mandar UDP a redes internas", _WEBRTC_GUARDA)
        if propio:
            ctx = self._cdp.new_context(
                locale=cfg.locale, timezone_id=cfg.timezone,
                viewport={"width": cfg.viewport[0], "height": cfg.viewport[1]},
                proxy=proxy_pw, accept_downloads=True,
                service_workers=service_workers, ignore_https_errors=ignore_https_errors)
        else:
            if not self._cdp.contexts:
                raise RuntimeError("cdp_default_context=True pero el navegador no tiene contexto por defecto "
                                   "(¿se abrió sin ventanas?); use cdp_default_context=False")
            ctx = self._cdp.contexts[0]
        abiertas: list = []
        tracing = False
        deshacer: list = []                                  # lo que Talos le pone al contexto; se quita si es ajeno
        try:
            if propio:                                       # el por defecto es del navegador ajeno: sin marca
                ctx.talos_identity = identity                # SessionHost.lease: ver _open_context
            def anotar(pg) -> None:                          # solo estas se cierran al terminar en el contexto ajeno
                abiertas.append(pg)
            ctx.on("page", anotar)                           # (una función: Playwright le cuelga su envoltorio)
            deshacer.append(lambda: ctx.remove_listener("page", anotar))
            ret_script = ctx.add_init_script(_INIT_SCRIPT)   # None en Playwright viejo; un Disposable en el nuevo
            # ``close`` existe en todas las versiones con Disposable; ``dispose`` se quitó del API de Python en 1.62
            quitar_script = getattr(ret_script, "close", None) or getattr(ret_script, "dispose", None)
            if callable(quitar_script):
                deshacer.append(quitar_script)
            ctx.set_default_navigation_timeout(cfg.nav_timeout_ms)
            ctx.set_default_timeout(cfg.nav_timeout_ms)
            claves = _sitecookies.keys(_sitecookies.configured(cfg))
            if claves:                                       # Config.site_cookies (opt-in): antes de navegar
                previas = [] if propio else _sitecookies.previous(ctx, claves)
                _sitecookies.install(ctx, cfg)
                ctx.talos_site_cookies = claves              # la cuenta (SessionHost) y TalosSession.save no las guardan
                if not propio:                               # el contexto ajeno vuelve a quedar como estaba

                    def devolver_cookies() -> None:
                        ctx.talos_site_cookies = frozenset()
                        _sitecookies.remove(ctx, claves)
                        if previas:
                            ctx.add_cookies(previas)
                    deshacer.append(devolver_cookies)
            cache = _instalar_cache_recursos(ctx, self._cache_recursos(identity, ajeno=True,
                                                                       rutas=bool(blk_types) or guard is not None))
            if cache is not None:
                deshacer.append(lambda: cache.desinstalar(ctx))
            if blk_types:
                blocker = ResourceBlocker(blk_types)
                ctx.route("**/*", blocker)
                ctx.talos_resource_blocker = blocker
                deshacer.append(lambda: ctx.unroute("**/*", blocker))
            guarda_ruta = _instalar_guarda(ctx, guard)
            if guarda_ruta is not None:
                deshacer.append(lambda: ctx.unroute("**/*", guarda_ruta))
            eg = self._egress_tag()
            if eg is not None:
                ctx.talos_egress = eg
            if _hostgate.instalar(ctx, cfg) is not None:         # Config.host_gate: las respuestas alimentan el alto
                oyente = getattr(ctx, "talos_host_gate_listener", None)
                if oyente is not None:
                    deshacer.append(lambda: ctx.remove_listener("response", oyente))
            if trace_label and getattr(cfg, "trace", False):
                self.last_trace = None
                try:
                    ctx.tracing.start(screenshots=True, snapshots=True, sources=True)
                    tracing = True
                except Exception:  # noqa: BLE001
                    tracing = False
            self._states[id(ctx)] = _ContextState(identity=identity, owner_thread=hilo_id(), keeper=None)
            yield ctx
        finally:
            self._states.pop(id(ctx), None)
            if tracing:
                try:
                    tzip = trace_path(cfg, trace_label)
                    tzip.parent.mkdir(parents=True, exist_ok=True)
                    self.last_trace = _detener_traza(ctx, tzip, self._sellador_trazas(None, identity))
                except Exception:  # noqa: BLE001
                    pass
            if propio:
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
            else:
                _quitar_de_contexto_ajeno(ctx, deshacer)   # el contexto ajeno sobrevive: no dejar nada nuestro puesto
                for pg in abiertas:
                    _cerrar_pestana(pg)
            _recolectar_ciclos()

    def _lanzar(self, identity: str, lanzar: dict, datos: "Path | None" = None):
        """``launch_persistent_context`` del perfil de ``identity`` (en ``datos`` si se da: la carpeta en RAM de un
        perfil sellado)."""
        udd = str(datos if datos is not None else self.profile_dir(identity))
        try:
            return self._pw.chromium.launch_persistent_context(udd, **lanzar)
        except Exception:
            # reuse_driver: si el driver compartido del hilo murió (node caído), se lanza otro y se reintenta UNA vez.
            # Solo si su conexión está cerrada: ante otro fallo no se toca el driver (otros TalosBrowser del hilo lo
            # usan) y el error sube tal cual.
            if not (getattr(self, "_pw_compartido", False) and not _driver_vivo(self._pw)):
                raise
            log_kv(get_logger("talos.browser"), logging.WARNING, "shared_driver_relaunch")   # el anterior murió
            self._pw = _driver_compartido(self.config)
            return self._pw.chromium.launch_persistent_context(udd, **lanzar)

    def _lanzar_compartido(self, lanzar: dict, estado) -> "BrowserContext":
        """``browser_model='shared'``: un contexto NUEVO en un Chromium compartido (``talos.puente``) con el
        ``storage_state`` sellado de la identidad. Las opciones de lanzamiento de ``lanzar`` (``headless``, ``channel``,
        ``args``, ``chromium_sandbox``, ``env``, ``downloads_path``) eligen el Chromium; el resto (geo, UA, viewport,
        proxy, …) va al contexto."""
        lz = {k: v for k, v in lanzar.items() if k in _LANZAMIENTO and v is not None}
        cx = {k: v for k, v in lanzar.items() if k not in _LANZAMIENTO and v is not None}
        st = estado.load()
        if st is not None:
            cx["storage_state"] = st
        return self._pw.chromium.new_shared_context(
            lz, cx, contexts_per_browser=int(getattr(self.config, "shared_contexts_per_browser", 4)))

    def _lanzar_con_perfil_libre(self, identity: str, prof: Path, lanzar: dict):
        """:meth:`_lanzar`, y si el Chromium sale con ``exitCode=21`` (``RESULT_CODE_PROFILE_IN_USE``), espera y
        relanza, acotado por ``_REINTENTOS_PERFIL_EN_USO_S``. Pasa cuando el Chromium anterior del perfil, de otro
        proceso que ya soltó el :class:`ProfileLock`, todavía no termina de salir (con ``browser_model='driver'``, 3
        de 160 lanzamientos medidos; ver ``docs/DISENO.md`` §7). Quien llega aquí tiene el candado,
        así que nadie más puede estar lanzando con el perfil. Cualquier otro fallo sube tal cual; si tras los
        reintentos sigue en uso → :class:`ProfileInUseError` con ``reason="chromium_alive"``."""
        try:
            return self._lanzar(identity, lanzar, prof)
        except Exception as exc:
            if not _perfil_en_uso(exc):
                raise
            ultimo = exc
        for espera in _REINTENTOS_PERFIL_EN_USO_S:
            log_kv(get_logger("talos.browser"), logging.WARNING, "profile_in_use_relaunch", identity=identity,
                   wait_s=espera)
            time.sleep(espera)
            _clear_stale_chromium_locks(prof, identity)       # un lockfile tomado espera ahí (o chromium_alive)
            try:
                return self._lanzar(identity, lanzar, prof)
            except Exception as exc:
                if not _perfil_en_uso(exc):
                    raise
                ultimo = exc
        raise ProfileInUseError(identity, reason="chromium_alive") from ultimo

    @contextmanager
    def _open_context(self, identity: str, prof: Path, *, service_workers: str, ignore_https_errors: bool,
                      blk_types: tuple, trace_label: str | None = None,
                      datos: "Path | None" = None, descargas: "Path | None" = None,
                      sellado=None) -> Iterator[BrowserContext]:
        """Cuerpo de :meth:`context` ya con el candado del perfil tomado. ``datos`` es el ``--user-data-dir`` (la
        carpeta en RAM con ``seal_profile``; por defecto ``prof``); ``.talos_session`` sigue en ``prof``.
        ``descargas`` (con ``seal_profile``) es el ``downloads_path`` de Chromium; ``None`` = el temporal de
        Playwright. ``sellado`` (con ``seal_profile``): el :class:`~talos.sealedprofile.SealedProfile` abierto; las
        trazas de Playwright van a su RAM y se sellan al cerrarlas (:meth:`stop_trace`)."""
        datos = prof if datos is None else datos
        # Canal del navegador OPCIONAL (env TALOS_BROWSER_CHANNEL, p.ej. "chrome"): usa un Chrome REAL
        # instalado en el equipo en vez del Chromium bundled (señales aún más de "navegador de verdad").
        # Requiere que ese Chrome exista → queda APAGADO por defecto (None = bundled). No romper prod.
        channel = os.environ.get("TALOS_BROWSER_CHANNEL", "").strip() or None
        # Observabilidad (cierra la brecha: _STEALTH_DRIVER no tenía consumidores → ops no sabía si
        # Patchright está ACTIVO o si cayó al fallback Playwright). Una línea estructurada por instancia
        # de navegador, gateada para no repetirse. Sin cambio de comportamiento.
        if not self._driver_logged:
            log_kv(get_logger("talos.browser"), logging.INFO, "browser_launch",
                   driver=_STEALTH_DRIVER, channel=(channel or "bundled"),
                   headless=self.config.playwright_headless)
            self._driver_logged = True
            _avisar_patchright_con_ventana(self.config)
        # Limpiar locks HUÉRFANOS del perfil ANTES de lanzar: un watchdog que mató Chromium a mitad deja un
        # SingletonLock que haría fallar el lanzamiento del SIGUIENTE ítem (visto en servidores de uso intensivo). Es
        # seguro porque quien llega aquí tiene el candado de Talos del perfil (ProfileLock): nadie más lo usa.
        _clear_stale_chromium_locks(datos, identity)
        # --- Fingerprint COHERENTE por identidad (sigilo, opt-in) ---------------------------------------
        # Si el flag está ON, se ANCLA un fingerprint DETERMINISTA al perfil (se genera y guarda la 1ª vez, luego
        # se REUSA — ver _fingerprint_for). El init script de coherencia (navigator.platform/WebGL/userAgentData)
        # se construye AQUÍ, en el MISMO bloque protegido que el fp y ANTES del launch: es TODO-O-NADA. Si generar
        # el fp, validarlo o construir el JS falla, se degrada a fp=None → NO se aplican tampoco las opciones
        # NATIVAS (user_agent/viewport/screen/tz del fp) → contexto nativo COHERENTE. Aplicar el UA del fp sin su
        # init script (o viceversa) dejaría una incoherencia MÁS fuerte que con el spoof apagado (RN-02).
        fp = None
        init_js = None
        if getattr(self.config, "spoof_fingerprint", False):
            try:
                from .fingerprint import is_coherent
                from .fingerprint_inject import build_init_script
                fp = self._fingerprint_for(datos, identity)
                # Coherencia dura: un fp que el propio validador marca incoherente (p.ej. locale/timezone que no
                # casan) NO se aplica — se degrada a nativo en vez de estrenar una identidad delatora.
                if fp is not None and not is_coherent(fp):
                    fp = None
                if fp is not None:
                    init_js = build_init_script(fp)   # si esto lanza, el except degrada TODO a nativo
            except Exception:  # noqa: BLE001 — el sigilo NUNCA tumba el run principal
                fp = None
                init_js = None
        if fp is not None:
            user_agent = fp.user_agent
            ctx_locale = fp.locale                # el fp manda la geo (locale+timezone coherentes entre sí)
            ctx_timezone = fp.timezone            # NO config.timezone: evita el UTC-con-en-US incoherente
            viewport = {"width": fp.viewport[0], "height": fp.viewport[1]}
            screen = {"width": fp.screen[0], "height": fp.screen[1]}
            device_scale_factor = fp.device_scale_factor
        else:
            user_agent = None
            ctx_locale = self.config.locale
            ctx_timezone = self.config.timezone
            viewport = {"width": self.config.viewport[0], "height": self.config.viewport[1]}
            screen = None
            device_scale_factor = None
        crudo = bool(getattr(self.config, "evidence_warc", False) and getattr(self.config, "evidence_warc_raw", False))
        guard, proxy_pw = self._guarda_red(proxy_local=not crudo)
        mitm = self._mitm_crudo(guard, ignore_https_errors) if crudo else None
        extra_args = []
        if mitm is not None:              # Config.evidence_warc_raw: sale por el MITM de ESTE contexto (revisa y encadena)
            proxy_pw = mitm.playwright_proxy()
            extra_args = mitm.chromium_args()
        lanzar = dict(
            headless=self.config.playwright_headless,
            channel=channel,
            args=self.config.launch_args() + ([_WEBRTC_GUARDA] if guard is not None else []) + extra_args,
            chromium_sandbox=bool(getattr(self.config, "chromium_sandbox", False)),
            locale=ctx_locale,
            timezone_id=ctx_timezone,
            user_agent=user_agent,
            viewport=viewport,
            screen=screen,
            device_scale_factor=device_scale_factor,
            proxy=proxy_pw,
            accept_downloads=True,
            service_workers=service_workers,
            ignore_https_errors=ignore_https_errors,
        )
        entorno = _entorno_chromium(self.config)        # Config.browser_env_scrub: sin la clave de sellado
        if entorno is not None:
            lanzar["env"] = entorno
        if descargas is not None:     # perfil sellado: las descargas en la RAM, no en el temporal (disco) de Playwright
            lanzar["downloads_path"] = str(descargas)
        if sellado is not None:       # perfil sellado: la traza (capturas, DOM, cabeceras) se graba en la RAM
            lanzar["traces_dir"] = str(sellado.traces_dir())
        estado = None
        if getattr(self.config, "browser_model", "persistent") == "shared":
            from .shared_state import SharedStateKeeper
            estado = SharedStateKeeper(prof, identity, seal_key=getattr(self.config, "seal_key", None))
            lanzador = lambda: self._lanzar_compartido(lanzar, estado)          # noqa: E731
        else:
            lanzador = lambda: self._lanzar_con_perfil_libre(identity, datos, lanzar)  # noqa: E731
        try:
            ctx = lanzador()
        except BaseException:
            if mitm is not None:
                mitm.close()
            raise
        if mitm is not None:
            ctx.talos_mitm = mitm         # NavRecorder.install lo encuentra en page.context
        ctx.talos_identity = identity     # SessionHost.lease no le pone la sesión de otra cuenta (ForeignContextError)
        keeper = None
        tracing = False
        blocker = None
        cache = None
        propias: frozenset = frozenset()     # claves de Config.site_cookies puestas en ctx (vacío = apagado)
        try:            # desde aquí, todo fallo CIERRA el Chromium: no quedar vivo con el perfil tras soltar el candado
            ctx.add_init_script(_INIT_SCRIPT)
            # Coherencia JS del fingerprint: sincroniza navigator.{platform,hardwareConcurrency,deviceMemory,
            # languages}, navigator.userAgentData.platform y el GPU (WebGL 37445/37446) con el UA fijado arriba.
            # init_js ya se construyó y validó JUNTO al fp (todo-o-nada); aquí sólo se aplica, sin except que
            # oculte una incoherencia.
            if init_js is not None:
                ctx.add_init_script(init_js)
            ctx.set_default_navigation_timeout(self.config.nav_timeout_ms)
            # También el timeout POR DEFECTO de acciones/esperas (locator waits, wait_for_load_state('networkidle')…):
            # sin esto, una espera podría colgar más allá del nav_timeout. Acota TODA llamada Playwright.
            ctx.set_default_timeout(self.config.nav_timeout_ms)
            # Cookies de SESIÓN (opt-in): reponerlas ANTES de devolver el contexto = antes de la primera navegación.
            if getattr(self.config, "persist_session_cookies", False):
                keeper = SessionCookieKeeper(prof, identity,
                                             max_age_s=getattr(self.config, "session_cookies_max_age_s", None),
                                             seal_key=getattr(self.config, "seal_key", None))
                try:
                    keeper.restore(ctx)
                except Exception as exc:  # noqa: BLE001 — reponer es best-effort: sin sesión se re-inicia sesión
                    log_kv(get_logger("talos.browser"), logging.WARNING, "session_restore_failed",
                           identity=identity, error=type(exc).__name__)
            # Cookies del sitio (opt-in, talos.sitecookies): después de reponer la sesión, así ganan. Ni el guardián
            # de la sesión ni el estado compartido las guardan, y se quitan antes de cerrar.
            propias = _sitecookies.install(ctx, self.config)
            if propias:
                ctx.talos_site_cookies = propias      # la cuenta (SessionHost) y TalosSession.save no las guardan
                for guardian in (keeper, estado):
                    if guardian is not None:
                        guardian.exclude = propias
            # Caché inyectada (opt-in): antes que el bloqueador y la guarda, así corre la última.
            cache = self._cache_recursos(identity, datos=datos, rutas=bool(blk_types) or guard is not None)
            _instalar_cache_recursos(ctx, cache)
            # Bloqueo de recursos a nivel de CONTEXTO (cubre pestañas y popups). El runner lo encuentra en el
            # atributo y no lo reinstala.
            if blk_types:
                blocker = ResourceBlocker(blk_types)
                ctx.route("**/*", blocker)
                ctx.talos_resource_blocker = blocker
            _instalar_guarda(ctx, guard)                  # guarda SSRF (opt-in): después del bloqueador, corre antes
            # Egreso de Config pegado al contexto: lo que nazca de él por HTTP (TalosSession.from_context,
            # check_http, fetch_file, make_fetcher(session=...)) sale por el mismo proxy y respeta require_proxy.
            eg = self._egress_tag()
            if eg is not None:
                ctx.talos_egress = eg
            _hostgate.instalar(ctx, self.config)                 # Config.host_gate: las respuestas alimentan el alto
            if trace_label and getattr(self.config, "trace", False):
                self.last_trace = None
                try:
                    ctx.tracing.start(screenshots=True, snapshots=True, sources=True)
                    tracing = True
                except Exception:  # noqa: BLE001 - sin tracing no es fatal
                    tracing = False
            self._states[id(ctx)] = _ContextState(identity=identity, owner_thread=hilo_id(),
                                                  keeper=keeper, state=estado, sealed=sellado)
            yield ctx
        finally:
            self._states.pop(id(ctx), None)
            if cache is not None:          # lo que la caché bajó de la red y aún se está guardando (ver drenar)
                try:
                    cache.drenar(ctx)
                except Exception:  # noqa: BLE001 — nunca impide cerrar
                    pass
            # Guardar la sesión ANTES de cerrar y con el candado aún tomado (un solo escritor). Si el navegador ya
            # murió, cookies() lanza y la foto anterior queda intacta (nunca se escribe una vacía por un muerto).
            if keeper is not None:
                try:
                    keeper.save(ctx)
                except Exception as exc:  # noqa: BLE001 — no enmascarar el resultado del caller
                    log_kv(get_logger("talos.browser"), logging.WARNING, "session_save_failed",
                           identity=identity, error=type(exc).__name__)
            if estado is not None:                   # shared: el estado de la identidad, también con el candado
                try:
                    estado.save(ctx)
                except Exception as exc:  # noqa: BLE001 — contexto muerto: queda el estado anterior
                    log_kv(get_logger("talos.browser"), logging.WARNING, "shared_state_save_failed",
                           identity=identity, error=type(exc).__name__)
            if tracing:
                try:
                    tzip = trace_path(self.config, trace_label)
                    tzip.parent.mkdir(parents=True, exist_ok=True)
                    self.last_trace = _detener_traza(ctx, tzip, self._sellador_trazas(sellado, identity))
                except Exception:  # noqa: BLE001 - el trace nunca rompe el run
                    pass
            if propias:                    # que el perfil no se quede con ellas aunque el sitio las haya renovado
                try:
                    _sitecookies.remove(ctx, propias)
                except Exception:  # noqa: BLE001 — navegador muerto: nada que guardar
                    pass
            # El estado se persiste solo en el user-data-dir. ctx.close() se ENVUELVE: si el navegador ya murió
            # (p.ej. el watchdog mató Chromium), close() revienta en el unwind del `with` y REEMPLAZARÍA el
            # RunResult ya construido por el runner (que retorna DESDE dentro del `with`). Tragarlo preserva el resultado.
            try:
                ctx.close()
            except Exception:  # noqa: BLE001 — navegador ya cerrado/muerto: no enmascarar el resultado del caller
                pass
            if cache is not None and getattr(cache, "efimera", False):
                cache.olvidar()           # perfil sellado: su carpeta en RAM se borra al cerrar (ver context())
            elif cache is not None:
                cache.soltar()            # el índice de esta identidad no queda abierto hasta salir del proceso
            if mitm is not None:          # después del navegador: nada sale ya por él
                mitm.close()
            _recolectar_ciclos()
