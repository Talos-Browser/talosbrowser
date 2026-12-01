"""Ejecutor de LOTE PARALELO por HILOS — throughput sin reescribir el motor a async.

Problema que resuelve
---------------------
El :class:`talos.pool.RecipeBatchRunner` corre las consultas de una receta EN SERIE (una tras otra, con
circuit-breaker y watchdog): resiliente, pero un solo hilo de trabajo. Cuando el cuello de botella es la
LATENCIA de red del portal (segundos por página, la CPU local ociosa esperando), correr N ítems a la vez
multiplica el throughput casi linealmente hasta saturar la red/el portal.

Por qué UN Talos por HILO (y no uno compartido)
-----------------------------------------------
Playwright **sync** NO es thread-safe: sus objetos (browser/context/page, y el greenlet del driver) están
atados al hilo que los creó; tocarlos desde otro hilo revienta. Además una instancia :class:`talos.talos.Talos`
acumula estado MUTABLE entre corridas (``_rate_limiter``, ``_robots_checker``, ``_prov_ledger``…) que dos hilos
pisarían a la vez. Por eso este ejecutor NO comparte un Talos: recibe una FÁBRICA ``make_talos()`` y construye
**un Talos propio por hilo de trabajo** (perezoso, vía ``threading.local`` — se crea la primera vez que ese hilo
toma una consulta y se reutiliza para el resto de sus consultas). Así ningún objeto de Playwright cruza de hilo
y el estado por-instancia queda aislado.

Se compone sobre la fachada PÚBLICA ``Talos.run_recipe`` (que delega en :class:`talos.runner.RecipeRunner`): no
edita ni hereda de Talos ni del runner. Un ítem que revienta JAMÁS tumba el lote (se aísla en un
:class:`talos.runner.RunResult` ``ok=False``); el orden de ENTRADA se preserva en la salida.

Aislamiento del PERFIL EN DISCO (no sólo del objeto Talos)
----------------------------------------------------------
``threading.local`` aísla el objeto Talos por hilo, pero eso NO basta: todos los ítems de una receta comparten
``recipe.identity``, y ese escalar mapea a UN único user-data-dir (``<storage_dir>/<identity>/``). Con
``max_workers>=2`` habría N Chromium lanzados contra el MISMO perfil persistente — Chromium lo prohíbe (los
leveldb de Cookies/Local Storage quedan bloqueados en exclusiva por el primer proceso → los demás fallan o
corrompen la sesión) y, peor, la limpieza de locks de ``browser.py`` borraría el ``SingletonLock`` del Chromium
VIVO de otro hilo (data-race). Por eso cada worker corre contra su PROPIO perfil: el worker 0 usa la identidad
base; los workers 1..N usan un CLON aislado ``<identity>#w<n>`` (sembrado una vez desde el base, caliente y con el
mismo fingerprint anclado). Así se restaura la invariante "un navegador por perfil" y desaparece la data-race.
LÍMITE honesto: la sesión que cada worker aprende (nuevas cookies) queda en SU clon; no se re-fusiona al base al
terminar (fuera de alcance de v1 — usar :func:`talos.session.export_profile`/``import_profile`` si se desea).

LÍMITE honesto
--------------
Esto es **sync-por-hilo, NO async**. No hay un event-loop multiplexando I/O: cada hilo es un intérprete de
Playwright sync bloqueante de verdad, y **cada hilo paga su PROPIO arranque de navegador** (un launch de
Chromium por hilo la primera vez que trabaja). Por eso conviene con **lotes GRANDES** (el costo fijo de arranque
se amortiza sobre muchas consultas) y con un ``max_workers`` MODERADO (cada worker es un Chromium entero: RAM y,
sobre todo, presión contra el portal — subirlo dispara el riesgo de bloqueo de cuenta/IP). Para pocas consultas,
o si necesitas el circuit-breaker POR PORTAL / heartbeat, usa el ``RecipeBatchRunner`` serial: este ejecutor
cambia esa resiliencia de lote por throughput crudo.

Uso
---
    from talos import Talos
    from talos.concurrent import ParallelBatch

    def make_talos():                       # UNA fábrica; el ejecutor la llama 1 vez por hilo
        return Talos(config=cfg, model=modelo)

    batch = ParallelBatch(make_talos, max_workers=4)
    resultados = batch.run(receta, ["c1", "c2", "c3"], params_for=lambda q: {"cedula": q},
                           on_result=lambda r: print(r.query, r.ok))
    # resultados[i] corresponde a queries[i] (orden preservado), cada uno un RunResult.
"""
from __future__ import annotations

import itertools
import logging
import os
import re
import shutil
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Callable, Iterable, List, Optional

from ._hilo import proceso_id
from ._rutas import resolver
from .runner import RunResult

if TYPE_CHECKING:  # solo para type hints; evita cualquier import en runtime (y todo riesgo de ciclo)
    from .recipe import Recipe
    from .talos import Talos

log = logging.getLogger("talos.concurrent")

# Archivos/carpetas del perfil de Chromium que NO se clonan a un perfil de worker: locks (los recrea Chromium) y
# cachés volátiles (pesan y no son sesión). El resto —cookies, localStorage, login, fp.json anclado— SÍ viaja, de
# modo que el worker arranca CALIENTE y con el MISMO fingerprint que la identidad base (continuidad de identidad).
_PROFILE_SKIP = ("Singleton*", "lockfile", "LOCK", "Cache", "Code Cache", "GPUCache",
                 "ShaderCache", "GrShaderCache", "DawnCache", "component_crx_cache", "extensions_crx_cache",
                 "BrowserMetrics", ".talos.cola",
                 ".talos_learned",      # lo aprendido: el worker usa el almacén de su base (talos.learned)
                 # cachés de GPU (Dawn/Graphite): se regeneran solas y traen las rutas más hondas del perfil
                 "GPUPersistentCache", "DawnGraphiteCache", "DawnWebGPUCache", "TalosResourceCache")


def _ruta_extendida(p: Path) -> str:
    r"""La ruta absoluta con el prefijo ``\\?\`` en Windows (``\\?\UNC\`` si es de red). Sin ``LongPathsEnabled``,
    Windows corta en 260 caracteres y la copia del perfil fallaba con ``WinError 206`` cuando ``storage_dir`` era
    largo: el temporal ``<id>.tmp-<proceso_id>`` alarga cada ruta del perfil. Con el prefijo, el límite es ~32 000."""
    s = str(p.resolve())
    if os.name != "nt" or s.startswith("\\\\?\\"):
        return s
    return "\\\\?\\UNC\\" + s[2:] if s.startswith("\\\\") else "\\\\?\\" + s


# Marca de vida de una siembra: ``<temporal>.lock``, con el candado del SO tomado desde antes de crear el temporal hasta
# después de publicarlo o borrarlo (el SO lo suelta si el proceso muere). Un temporal sin marca es de antes de r12.
# A diferencia del ``.talos.lock`` de un perfil, la marca se borra, así que en POSIX quien la toma comprueba que su inodo
# sigue en la ruta, y solo se borra con el candado tomado: si no, quien barre podía bloquear una marca ya borrada, o la
# nueva antes de que la bloqueara su dueño, y borrar la copia de una siembra viva. En Windows un archivo abierto no se
# deja borrar. ``_SIEMBRAS`` registra las de este proceso: en NFS ``flock`` se emula con candados por proceso, que no
# separan hilos, y quien barre nunca abre la marca de su propio proceso.
_SIEMBRA_RANCIA_S = 600.0              # un temporal sin marca más viejo que esto es un residuo (nadie copia 10 min)
_SIEMBRA_ESPERA_S = 10.0               # lo que espera quien siembra a que suelte su marca otro proceso que barre
_SIEMBRAS: set = set()                 # rutas de las marcas que tiene este proceso
_SIEMBRAS_MU = threading.Lock()


def _en(storage: Path, nombre: str) -> str:
    """``nombre`` dentro de ``storage``, sin resolver ese último tramo: un enlace con nombre de temporal o de marca no
    lleva a nadie fuera de ``storage`` (``_ruta_extendida`` resuelve, y el ``rmtree`` borraba el destino del enlace)."""
    return os.path.join(_ruta_extendida(storage), nombre)


def _carpeta_de_verdad(ruta: str) -> Optional[os.stat_result]:
    """El ``lstat`` de ``ruta`` si es una carpeta y no un enlace ni una unión de Windows; ``None`` si no."""
    try:
        st = os.lstat(ruta)
    except OSError:
        return None
    return st if stat.S_ISDIR(st.st_mode) and not getattr(st, "st_reparse_tag", 0) else None


def _abrir_marca(ruta: str, crear: bool) -> int:
    banderas = os.O_RDWR | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    return os.open(ruta, banderas | (os.O_CREAT if crear else 0), 0o600)


def _misma_marca(fd: int, ruta: str) -> bool:
    """¿El inodo de ``fd`` sigue en ``ruta``? En Windows siempre: nadie borra un archivo que otro tiene abierto."""
    if os.name == "nt":
        return True
    try:
        a, b = os.fstat(fd), os.lstat(ruta)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _borrar(ruta: str) -> None:
    try:
        os.unlink(ruta)
    except OSError:
        pass                           # Windows: otro proceso la está mirando; la barre la siembra siguiente


def _quitar(ruta: str) -> None:
    """Quita el enlace, la unión o el archivo ``ruta`` sin tocar su destino (``rmdir`` quita una unión de Windows y
    falla con una carpeta de verdad que tenga algo)."""
    try:
        os.unlink(ruta)
    except OSError:
        try:
            os.rmdir(ruta)
        except OSError:
            pass


def _marcar_siembra(storage: Path, tmp: str, identity: str) -> int:
    """Toma la marca de vida del temporal ``tmp`` (un nombre en ``storage``) y devuelve su descriptor.
    ``ProfileInUseError`` si la tiene otro hilo de este proceso (el nombre es suyo) o si otro proceso que barre no la
    suelta en ``_SIEMBRA_ESPERA_S``."""
    from .profilelock import ProfileInUseError, _os_trylock, _os_unlock
    ruta = _en(storage, f"{tmp}.lock")
    clave = os.path.normcase(ruta)
    with _SIEMBRAS_MU:
        if clave in _SIEMBRAS:
            raise ProfileInUseError(identity, reason="otro hilo de este proceso siembra el mismo perfil")
        _SIEMBRAS.add(clave)
    try:
        fin = time.monotonic() + _SIEMBRA_ESPERA_S
        while True:
            fd = _abrir_marca(ruta, crear=True)
            try:
                if _os_trylock(fd):
                    if _misma_marca(fd, ruta):
                        return fd
                    _os_unlock(fd)     # la borró quien barre entre el open y el candado: se crea otra
            except BaseException:
                os.close(fd)
                raise
            os.close(fd)
            if time.monotonic() > fin:
                raise ProfileInUseError(identity, reason="otro proceso barre la siembra de este perfil")
            time.sleep(0.05)
    except BaseException:
        with _SIEMBRAS_MU:
            _SIEMBRAS.discard(clave)
        raise


def _soltar_siembra(storage: Path, tmp: str, fd: int) -> None:
    """Suelta y borra la marca de ``tmp``. En POSIX se borra con el candado tomado (quien la abrió antes ve otro inodo
    y no barre); en Windows, que no deja borrarla abierta, después de cerrarla."""
    from .profilelock import _os_unlock
    ruta = _en(storage, f"{tmp}.lock")
    try:
        if os.name != "nt":
            _borrar(ruta)
        try:
            _os_unlock(fd)
        except OSError:
            pass
        os.close(fd)
        if os.name == "nt":
            _borrar(ruta)
    finally:
        with _SIEMBRAS_MU:
            _SIEMBRAS.discard(os.path.normcase(ruta))


def _barrer_siembras(storage: Path, nombre: str) -> None:
    """Borra los temporales de siembra de la carpeta ``nombre`` cuyo dueño murió (SIGKILL, OOM o un corte a mitad de
    la copia): su marca se deja tomar y su inodo sigue en la ruta. Uno sin marca, solo si pasa de
    ``_SIEMBRA_RANCIA_S``. Nunca los de este proceso, ni un enlace con forma de temporal. Hasta r12 el residuo lo
    borraba el intento siguiente que tuviera el mismo PID (en un contenedor se repite); con el ``proceso_id`` el nombre
    no se repite y la copia del perfil quedaba para siempre."""
    from .profilelock import _os_trylock, _os_unlock
    patron = re.compile(re.escape(nombre) + r"\.tmp-[0-9]+(?:\.[0-9a-f]{16})?")
    propio = f".tmp-{proceso_id()}"
    try:
        entradas = set(os.listdir(storage))
    except OSError:
        return
    for e in sorted(entradas):
        t = e[:-5] if e.endswith(".lock") else e
        if not patron.fullmatch(t) or (t != e and t in entradas) or t.endswith(propio):
            continue                   # no es de esta carpeta, se mira con su temporal, o es de este proceso
        tmp, marca = _en(storage, t), _en(storage, f"{t}.lock")
        try:
            fd = _abrir_marca(marca, crear=False)
        except FileNotFoundError:
            fd = None
        except OSError:
            continue                   # no se abre (Windows: la están borrando; POSIX: es un enlace): no es residuo
        if fd is None:
            st = _carpeta_de_verdad(tmp) if t == e else None
            if st is not None and time.time() - st.st_mtime >= _SIEMBRA_RANCIA_S:
                shutil.rmtree(tmp, ignore_errors=True)
            continue
        try:
            if not _os_trylock(fd):
                continue               # su dueño sigue copiando
            if not _misma_marca(fd, marca):
                _os_unlock(fd)         # la soltó y la borró su dueño, o la barrió otro: ya no es la de esta ruta
                continue
            if _carpeta_de_verdad(tmp) is not None:
                shutil.rmtree(tmp, ignore_errors=True)
            if os.name != "nt":
                _borrar(marca)         # con el candado tomado, como su dueño
            _os_unlock(fd)
        except OSError:
            continue
        finally:
            os.close(fd)
        if os.name == "nt":
            _borrar(marca)


def _seed_worker_profile(storage: Path, base: str, worker_identity: str, config=None) -> None:
    """Clona (UNA vez) el perfil de la identidad ``base`` a ``<storage>/<worker_identity>/`` para que el worker
    tenga su PROPIO user-data-dir. No-op si el destino ya existe o el base no está en disco (Chromium lo creará
    fresco). Se excluyen locks y cachés volátiles (``_PROFILE_SKIP``).

    Con ``Config.seal_profile`` (``config``, fuera de Windows) no se copia: el sellado de la base va atado a SU carpeta
    y el worker daría «otra identidad». Se re-sella para la carpeta del worker (:func:`talos.sealedprofile.seed_copy`:
    sin claro en disco y sin tomar candados, así que no hay orden de candados que pueda interbloquear).

    ATÓMICO: se copia a un temporal ``<dst>.tmp-<proceso_id>`` y solo se publica con ``os.replace`` si la copia terminó
    COMPLETA. Antes, un ``copytree`` que fallaba A MITAD (p.ej. un ``.ldb`` de Local Storage abierto por el
    Chromium VIVO del base, o compactado/borrado durante el escaneo) dejaba ``dst`` PARCIAL en disco; el guard
    ``if dst.exists()`` lo congelaba para siempre → cada corrida posterior reutilizaba un perfil corrupto que
    Chromium puede rechazar o WIPEAR (pérdida silenciosa de la sesión aprendida)."""
    from .browser import _safe_identity, rechazar_carpeta_confundida
    src = storage / _safe_identity(base)
    dst = storage / _safe_identity(worker_identity)
    if config is not None and getattr(config, "hide_identity", False):     # carpetas con nombre derivado
        from .browser import profile_path_for
        src, dst = profile_path_for(config, base), profile_path_for(config, worker_identity)
    rechazar_carpeta_confundida(storage, src.name, base)     # 'cuenta' no se siembra con el perfil de 'Cuenta'
    # Defensa en profundidad: nunca sembrar/copiar FUERA de storage (una identity con '..' no debe escapar).
    base_res, dst_res = resolver(storage), resolver(dst)
    if base_res != dst_res and base_res not in dst_res.parents:
        return
    from .profilelock import ProfileInUseError, _tomar_cambio, recover_swap
    # Un import_profile(overwrite=True) del worker cortado entre sus dos renombres deja la carpeta fuera: se termina
    # antes de mirar si existe (si no, se sembraba encima y su perfil quedaba apartado en .<carpeta>.viejo-<n>).
    recover_swap(dst, worker_identity)
    _barrer_siembras(storage, dst.name)             # lo que dejó una siembra cortada
    if dst.exists() or not src.is_dir():
        return
    # El temporal se deriva del MISMO nombre SANEADO que dst (no del worker_identity CRUDO): con una recipe.identity
    # con '..'/separadores ('../evil#w1'), un tmp crudo escribiría copytree/rmtree FUERA de storage_dir. _safe_identity
    # nunca contiene separadores ni '..' → tmp queda garantizado dentro de storage (misma invariante que el guard de dst).
    # El temporal lleva el proceso_id, no el PID: dos contenedores con el mismo PID que siembran el mismo worker en un
    # volumen compartido usaban el mismo temporal, y cada uno borraba la copia a medias del otro.
    tmp = storage / f"{dst.name}.tmp-{proceso_id()}"        # dst.name = _safe_identity(worker_identity) o su alias
    src_x, tmp_x, dst_x = _ruta_extendida(src), _en(storage, tmp.name), _ruta_extendida(dst)
    marca = _marcar_siembra(storage, tmp.name, worker_identity)
    try:
        if _carpeta_de_verdad(tmp_x) is not None:       # residuo de un intento previo abortado → limpiar y reintentar
            shutil.rmtree(tmp_x, ignore_errors=True)
        elif os.path.lexists(tmp_x):                    # un enlace (o una unión) con su nombre: solo él, nunca su
            _quitar(tmp_x)                              # destino (hasta r12, el rmtree resolvía y borraba el destino)
        sellado = False
        if config is not None:
            from .sealedprofile import applies
            sellado = applies(config)
        try:
            if sellado:
                from .sealedprofile import seed_copy
                os.mkdir(tmp_x, 0o700)
                if seed_copy(src, Path(tmp_x), dst.name, key=getattr(config, "seal_key", None)) is None:
                    shutil.rmtree(tmp_x, ignore_errors=True)   # nada sellado que sembrar: el worker empieza de cero
                    return
            else:
                shutil.copytree(src_x, tmp_x, ignore=shutil.ignore_patterns(*_PROFILE_SKIP))
                # browser_model='shared': el estado sellado del base está atado a SU carpeta; se resella para el clon
                # (si no se abre, se borra la copia y el clon arranca en frío). Sin .talos_state no hace nada.
                from .shared_state import reseal_clone
                reseal_clone(tmp_x, source=src.name, target=dst.name, key=getattr(config, "seal_key", None))
                # .talos_session con DPAPI va atado a la carpeta del base como con el AES: se re-sella para el clon
                # (en Windows el worker sigue con la sesión de su base). AES o en claro: no se toca.
                from .session_cookies import reseal_clone_dpapi
                reseal_clone_dpapi(tmp_x, source=src.name, target=dst.name)
            # Se publica con el candado hermano del worker tomado (profilelock): no en el hueco de un import que
            # cambia su carpeta (el segundo renombre del import fallaba y su perfil quedaba en .viejo-<n>), y tras
            # terminar uno cortado.
            cambio = _tomar_cambio(dst, worker_identity, ocupado_es_none=True)
            if cambio is None:
                raise ProfileInUseError(worker_identity, reason="otro proceso está cambiando la carpeta del perfil")
            try:
                recover_swap(dst, worker_identity, _con_hermano=True)
                if os.path.lexists(dst_x):             # ya tiene perfil (el del cambio, u otro worker lo sembró antes)
                    shutil.rmtree(tmp_x, ignore_errors=True)
                    return
                os.replace(tmp_x, dst_x)               # publica el clon COMPLETO de golpe (nunca parcial)
            finally:
                cambio.release()
        except BaseException:                            # también Ctrl-C/SIGINT: si no, queda el perfil copiado a medias
            shutil.rmtree(tmp_x, ignore_errors=True)     # copia incompleta → borrar el temporal para reintentar limpio
            raise                                        # el caller (_worker_identity) ya degrada a perfil fresco aislado
    finally:
        _soltar_siembra(storage, tmp.name, marca)      # después de publicar o borrar el temporal, nunca antes


def _drain_http_pools(ex: ThreadPoolExecutor, workers: int) -> None:
    """Cierra de forma DETERMINISTA los clientes HTTP thread-local (``curl_cffi.Session``/``httpx.Client``) que cada
    hilo worker de ``ex`` abrió en :mod:`talos.http`, ANTES de que el ``ThreadPoolExecutor`` destruya esos hilos.

    Por qué: el pool HTTP (F-transporte) es ``threading.local`` — se cachea POR HILO. Cuando ``run_recipe`` usa el
    fast-path/transporte aprendido, el worker abre una Session/Client que se REUSA entre sus consultas (pooling de
    conexiones). Al cerrar el ``with ThreadPoolExecutor`` los hilos mueren y su almacenamiento thread-local queda
    inalcanzable SIN que nadie cerrara los sockets → solo los libera el GC no determinista (descriptores en
    CLOSE_WAIT acumulándose en un servidor de larga vida; ``ResourceWarning`` de httpx). ``close_pool()`` DEBE
    correr EN cada hilo worker (toca SU thread-local), no en el hilo llamante.

    Cómo se fuerza uno-por-hilo: se somete una tarea de cierre por CADA hilo vivo del executor y cada una espera en
    una ``Barrier`` de ese mismo tamaño; como cada tarea BLOQUEA hasta que todas llegan, el executor no puede
    reutilizar un hilo para dos tareas → cada hilo ejecuta EXACTAMENTE una y cierra su propio pool. Best-effort: si
    la barrera expira o algo falla, a lo sumo se filtra un socket (el comportamiento previo), nunca cuelga el lote."""
    try:
        from . import http as _http
    except Exception:  # noqa: BLE001 — sin el módulo http no hay pool que cerrar
        return
    # Nº REAL de hilos que el executor llegó a crear (``_threads`` es un set de Thread); puede ser < ``workers`` si
    # las consultas terminaron rápido y un mismo hilo atendió varias. Usar el conteo real hace que la barrera calce
    # justo (party count == tareas == hilos) y no se cuelgue esperando a hilos que nunca existieron.
    nthreads = len(getattr(ex, "_threads", None) or ()) or workers
    if nthreads < 1:
        return
    barrier = threading.Barrier(nthreads)

    def _cerrar_uno() -> None:
        try:
            barrier.wait(timeout=10)         # sincroniza a todos los hilos para que cada tarea caiga en uno distinto
        except Exception:  # noqa: BLE001 — BrokenBarrier/timeout: cerramos igual el pool de ESTE hilo
            pass
        try:
            _http.close_pool()
        except Exception:  # noqa: BLE001 — el cierre es best-effort, jamás propaga
            pass
        # El driver compartido de ``Config.reuse_driver`` también es thread-local (``talos.browser._SHARED``): sin
        # esto cada lote dejaba vivo el ``node`` de cada worker (~92 MB c/u) hasta que el GC soltara la tubería, y un
        # servidor que corre lotes seguidos los acumulaba (medido: 8 de 8 tras un lote; ver
        # docs/DISENO.md §7). Idempotente y no-op sin reuse_driver.
        try:
            from .browser import shutdown_shared_driver
            shutdown_shared_driver()
        except Exception:  # noqa: BLE001
            pass

    try:
        cierres = [ex.submit(_cerrar_uno) for _ in range(nthreads)]
        for f in cierres:
            try:
                f.result(timeout=15)
            except Exception:  # noqa: BLE001 — un cierre que no completó no debe tumbar el lote
                pass
    except Exception:  # noqa: BLE001 — el executor ya no acepta trabajo, etc.: el GC recuperará los sockets
        pass


class ParallelBatch:
    """Corre las consultas de UNA receta en paralelo por hilos, cada hilo con su propio Talos.

    Args:
        make_talos: callable SIN argumentos que devuelve una instancia :class:`~talos.talos.Talos` NUEVA. Se
            invoca **una vez por hilo de trabajo** (no una por consulta): cada hilo cachea el Talos que crea y lo
            reutiliza para todas las consultas que le tocan. Debe crear un Talos independiente en cada llamada
            (config/modelo compartibles entre hilos son cosa tuya; los objetos de Playwright NUNCA se comparten).
        max_workers: tope de hilos concurrentes (= tope de navegadores simultáneos). Por defecto 4. Modéralo:
            cada worker es un Chromium entero y súbelo presiona más al portal.

    El ejecutor es SIN estado entre llamadas a :meth:`run` (los Talos por-hilo viven y mueren dentro de cada
    ``run``), así que una misma instancia ``ParallelBatch`` se puede reutilizar para varios lotes.
    """

    def __init__(self, make_talos: Callable[[], "Talos"], *, max_workers: int = 4):
        if not callable(make_talos):
            raise TypeError("make_talos debe ser un callable que cree un Talos NUEVO por hilo")
        if int(max_workers) < 1:
            raise ValueError("max_workers debe ser >= 1")
        self._make_talos = make_talos
        self.max_workers = int(max_workers)

    @staticmethod
    def _worker_identity(talos, recipe, widx: int) -> Optional[str]:
        """Identidad (perfil en disco) que usará ESTE worker. Devuelve un override para ``run_recipe`` o ``None``.

        Modelo de aislamiento: dos Chromium sobre el MISMO user-data-dir se corrompen/fallan (Chromium lo prohíbe)
        y borrarían el lock del navegador vivo del otro (data-race). Por eso cada worker corre contra su PROPIO
        perfil: el worker 0 usa la identidad BASE tal cual (``None`` → sin override, conserva la sesión aprendida);
        los workers 1..N usan un CLON aislado ``<base>#w<n>`` (sembrado una vez desde el base, caliente y con el
        mismo fp anclado). Así se RESTAURA la invariante "un navegador por perfil" que browser.py asume para su
        limpieza de locks — ya no hay dos hilos tocando el mismo user-data-dir.

        Best-effort: si no hay perfil en disco que aislar (un Talos de test sin ``config.storage_dir``) devuelve
        ``None`` → comportamiento previo. Si el clon falla, igual devuelve la identidad aislada (Chromium creará
        un perfil FRESCO ahí): mejor frío-pero-aislado que compartir y corromper."""
        base = getattr(recipe, "identity", None)
        cfg = getattr(talos, "config", None)
        storage = getattr(cfg, "storage_dir", None) if cfg is not None else None
        if storage is None:
            return None                                  # sin perfil en disco que aislar → sin override (p.ej. tests)
        if widx == 0:
            return None                                  # el 1er worker corre sobre el perfil base (sin clon)
        # Una identity FALSY (None o "" — p.ej. ``"identity": null`` en el JSON de la receta) NO desactiva el
        # aislamiento: sin override, ``browser.context(identity=None)`` resuelve para los N workers el MISMO
        # perfil ('default', o el stem hasheado de "") → N Chromium sobre UN user-data-dir, exactamente la
        # corrupción/data-race que este módulo existe para impedir (leveldb bloqueado + limpieza de SingletonLock
        # del Chromium VIVO de otro worker). Se deriva la semilla desde el MISMO nombre de carpeta que usará el
        # worker 0 (``_safe_identity(base)``: 'default' para None, stem hasheado para ""), de modo que el clon se
        # siembra desde el perfil REAL del base y los workers 1..N siempre reciben un user-data-dir propio.
        from .browser import _safe_identity
        seed = base if base else _safe_identity(base)
        worker_identity = f"{seed}#w{widx}"
        try:
            # La base se nombra por la identidad (no por su carpeta): la carpeta «id_…» de "" ya no es la de la
            # identidad «id_…» (browser._NOMBRES_DE_TALOS).
            _seed_worker_profile(Path(storage), base, worker_identity, config=cfg)
        except Exception:  # noqa: BLE001 — clonado best-effort: si falla, perfil fresco aislado (no compartido)
            from .metrics import identity_label
            log.warning("no se pudo sembrar el perfil del worker %d (identidad=%r); se usará fresco aislado",
                        widx, identity_label(worker_identity), exc_info=True)
        return worker_identity

    def run(self, recipe: "Recipe", queries: Iterable[str], *, params_for: Optional[Callable[[str], Optional[dict]]] = None,
            on_result: Optional[Callable[[RunResult], None]] = None, **run_kwargs: Any) -> List[RunResult]:
        """Ejecuta ``recipe`` para cada consulta de ``queries`` en paralelo y devuelve un ``RunResult`` por
        consulta, EN EL MISMO ORDEN de entrada.

        Args:
            recipe: la :class:`~talos.recipe.Recipe` a aplicar a cada consulta (se pasa tal cual a
                ``Talos.run_recipe``; el runner ya la copia por corrida, así que los hilos no se pisan la receta).
            queries: iterable de consultas (se materializa a lista). Vacío → devuelve ``[]``.
            params_for: opcional ``query -> dict`` de parámetros extra por consulta (los ``recipe.params``
                declarados). Se evalúa DENTRO del worker; si lanza para una consulta, ESA consulta se aísla en un
                ``RunResult`` ``ok=False`` (no tumba el lote). ``None`` → sin params por consulta.
            on_result: callback opcional ``(RunResult) -> None`` invocado UNA vez por resultado, a medida que van
                terminando (en orden de FINALIZACIÓN, no de entrada) — sirve para progreso/heartbeat. Se ejecuta
                en el HILO LLAMANTE (no en los workers), así que NO necesita ser thread-safe. Best-effort: si el
                callback lanza, se registra y se ignora (jamás tumba el lote).
            **run_kwargs: se reenvían tal cual a ``Talos.run_recipe`` para TODAS las consultas (p.ej.
                ``submit_ledger=...``, ``dlq=...``, ``notify=...``, ``prefer_http=True``, ``dry_run=True``).
                OJO: se COMPARTEN entre hilos — pasa aquí solo objetos thread-safe o inmutables (ver ``risks``).

        Returns:
            ``list[RunResult]`` con ``len == len(queries)``; ``resultados[i]`` es el de ``queries[i]``.
        """
        queries = list(queries)
        n = len(queries)
        if n == 0:
            return []
        # Reserva por índice → escribir cada slot desde su worker preserva el orden de ENTRADA sin importar en qué
        # orden terminen las consultas (una lenta no reordena a las que la adelantan).
        results: List[Optional[RunResult]] = [None] * n
        rname = getattr(recipe, "name", "") or ""

        # Talos POR HILO (perezoso): threading.local da a cada hilo del pool su propia ranura. La primera consulta
        # que cae en un hilo construye su Talos (paga el arranque del navegador) Y le asigna su PROPIO perfil en
        # disco (ver _worker_identity); las siguientes reutilizan ambos.
        tls = threading.local()
        worker_counter = itertools.count()
        counter_lock = threading.Lock()
        # Limitador de ritmo COMPARTIDO y thread-safe entre TODOS los workers: se asigna a cada Talos recién
        # construido para que el anti-burst por dominio y el riesgo adaptativo se cuenten GLOBALMENTE (los N
        # navegadores del mismo host se espacian entre sí), en vez de que cada Talos cree el suyo y disparen ~Nx
        # el ritmo mínimo — justo cuando el paralelismo más presiona al portal (riesgo de quemar la cuenta/IP).
        shared_lim: dict = {"lim": None}
        shared_lock = threading.Lock()

        def _worker() -> "tuple[Talos, Optional[str]]":
            ctx = getattr(tls, "ctx", None)
            if ctx is None:
                with counter_lock:                       # índice de worker único y estable por hilo
                    widx = next(worker_counter)
                talos = self._make_talos()
                try:                                     # inyectar el limitador compartido (thread-safe; espacia por dominio)
                    from .throttle import make_rate_limiter
                    with shared_lock:
                        if shared_lim["lim"] is None:
                            shared_lim["lim"] = make_rate_limiter(getattr(talos, "config", None))
                    talos._rate_limiter = shared_lim["lim"]
                except Exception:  # noqa: BLE001 — si no se puede compartir, cada Talos usa el suyo (comportamiento previo)
                    log.warning("no se pudo compartir el limitador de ritmo entre workers", exc_info=True)
                # La base del clon es la identidad con la que correría run_recipe: el override ``identity=`` del
                # caller si lo dio (runner: ``identity or recipe.identity``), si no la de la receta. Sin esto, los
                # workers 1..N corrían sobre ``<recipe.identity>#wN``, sembrado desde el perfil de OTRA cuenta.
                fuente = recipe
                if run_kwargs.get("identity"):
                    fuente = SimpleNamespace(identity=run_kwargs["identity"])
                identity_override = self._worker_identity(talos, fuente, widx)
                ctx = tls.ctx = (talos, identity_override)
            return ctx

        def _trabajo(idx: int, query) -> "tuple[int, RunResult]":
            """Corre UNA consulta con AISLAMIENTO total: nunca propaga (una query mala ⇒ RunResult ok=False)."""
            # 1) params por consulta (puede lanzar: p.ej. una clave ausente en el dict del caller).
            try:
                params = params_for(query) if params_for is not None else None
            except Exception as exc:  # noqa: BLE001 — el fallo de params_for se aísla, no tumba el lote
                return idx, RunResult(rname, query, ok=False,
                                      error=f"params_for lanzó: {type(exc).__name__}: {exc}",
                                      meta={"batch_error": "params_for"})
            # 2) ejecución de la receta sobre el Talos de ESTE hilo (fachada pública run_recipe). Cada worker corre
            #    contra su PROPIO perfil (identity_override) para no compartir user-data-dir con otro Chromium vivo.
            try:
                talos, identity_override = _worker()
                call_kwargs = dict(run_kwargs)
                if identity_override is not None:
                    # IMPONER (no setdefault) el perfil por-worker: un 'identity' presente en run_kwargs (kwarg público
                    # y COMPARTIDO entre hilos) haría que setdefault NO lo sobrescriba → los N workers correrían contra
                    # el MISMO user-data-dir, rompiendo EN SILENCIO la invariante "un navegador por perfil" (leveldb
                    # bloqueado/corrupto + la limpieza de SingletonLock borrando el lock del Chromium vivo de otro
                    # worker). El aislamiento por-worker manda sobre cualquier identity global del caller.
                    call_kwargs["identity"] = identity_override
                res = talos.run_recipe(recipe, query, params=params, **call_kwargs)
            except Exception as exc:  # noqa: BLE001 — incluye el fallo al CONSTRUIR el Talos del hilo
                return idx, RunResult(rname, query, ok=False,
                                      error=f"{type(exc).__name__}: {exc}",
                                      meta={"batch_error": "run_recipe"})
            # Correcto-o-se-abstiene: si run_recipe devuelve None no inventamos éxito → ok=False explícito.
            if res is None:
                res = RunResult(rname, query, ok=False,
                                error="run_recipe devolvió None (nada que reportar)",
                                meta={"batch_error": "none_result"})
            return idx, res

        # No más hilos que consultas (arrancar 8 workers para 3 ítems solo desperdicia arranques de navegador).
        workers = min(self.max_workers, n)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="talos-batch") as ex:
            futuros = [ex.submit(_trabajo, i, q) for i, q in enumerate(queries)]
            # as_completed: consumimos según van terminando (progreso en tiempo real por on_result), pero cada
            # resultado se coloca por su índice ⇒ el orden de la lista final es el de ENTRADA.
            try:
                for fut in as_completed(futuros):
                    idx, res = fut.result()   # _trabajo NUNCA relanza (solo un BaseException —Ctrl-C— pasaría, y debe)
                    results[idx] = res
                    if on_result is not None:
                        try:
                            on_result(res)
                        except Exception:  # noqa: BLE001 — el callback del caller jamás tumba el lote
                            log.warning("on_result lanzó para query=%r (ignorado)",
                                        getattr(res, "query", None), exc_info=True)
            except BaseException:
                # Cancelación (Ctrl-C, SIGINT del contenedor): el ``with`` espera a TODO lo encolado, así que sin esto un
                # lote cortado seguía lanzando un navegador por cada consulta pendiente. Solo se descartan las que aún
                # no empezaron; las que están en vuelo terminan (su cierre limpia el Chromium).
                ex.shutdown(wait=False, cancel_futures=True)
                raise
            # Cierre DETERMINISTA de los clientes HTTP thread-local de cada worker ANTES de que el executor destruya
            # sus hilos (si no, sus sockets solo los libera el GC → CLOSE_WAIT acumulándose / ResourceWarning). Se
            # hace aquí, dentro del ``with``, con los hilos aún vivos. Best-effort: jamás altera los resultados.
            _drain_http_pools(ex, workers)
        # Invariante: se sometieron n futuros con índices únicos en [0, n) y as_completed los agotó todos → no
        # queda ningún None. El cast es seguro.
        return results  # type: ignore[return-value]
