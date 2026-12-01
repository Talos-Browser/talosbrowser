"""Puente síncrono sobre ``playwright.async_api`` para ``Config(browser_model="driver")``.

UN driver de Playwright (proceso ``node``) por PROCESO sirve a N hilos. Cada identidad sigue teniendo su Chromium
persistente REAL (``launch_persistent_context`` sobre el mismo perfil en disco que el modelo ``persistent``), así que
no cambian el almacenamiento, ``ProfileLock``, el ``lockfile`` de Chromium, los service workers, IndexedDB, la caché
ni el watchdog del runner (sigue habiendo un Chromium por perfil, hijo del ``node`` del puente). Medido con 8 hilos y
8 identidades: −40 % de RAM con el mismo ritmo (``docs/DISENO.md`` §7).

Cómo funciona
-------------
- Un hilo dueño (``talos-puente-loop``, daemon) corre un event loop con ``async_playwright``. Todo objeto de
  Playwright vive ahí. Los hilos de Talos usan PROXIES síncronos: cada método o propiedad se manda al loop con
  ``asyncio.run_coroutine_threadsafe`` y el hilo espera. Lo que vuelve se envuelve en proxy, y el mismo objeto da
  siempre el mismo proxy (``ctx.pages[0] is page``). Las excepciones son las de la API sync
  (``playwright._impl._errors`` es el mismo módulo), así que ``except PwTimeout`` sigue funcionando.
- **Handlers** (``on``/``once``/``route``/``expose_*``/``add_locator_handler``): el evento se encola SIEMPRE en el
  buzón del hilo que registró el handler y corre EN ESE HILO, mientras espera una llamada del puente o al entrar en
  la siguiente. Es la semántica de la API sync: un handler nunca corre a la vez que el código de su hilo (no hay
  carrera ``lista.append`` frente a ``for``/``clear``) y un ``route`` de un hilo que está en código Python deja la
  petición en espera hasta su siguiente llamada, igual que hoy. Si el hilo dueño ya terminó, el handler corre en un
  executor (y lo encolado que dejó se barre ahí cada segundo).
- **Predicados** (``predicate=`` de ``expect_*``/``wait_for_event``, un url-matcher callable): Playwright los llama de
  forma síncrona en el loop. Corren en un hilo auxiliar mientras el loop espera, con un plazo
  (``predicate_timeout_s``, 5 s por defecto): un predicado que bloquea congela a TODOS los hilos como mucho ese
  plazo; al vencer cuenta como «no coincide» (``False``), se avisa en el log y ese predicado ya no puede tocar
  Playwright (su resultado se descarta). Pueden leer propiedades de los proxies; una llamada asíncrona desde ahí
  lanza ``RuntimeError`` en vez de colgar.
- **Driver muerto:** si el ``node`` muere, las llamadas en vuelo de ese driver fallan enseguida con
  :class:`DriverDiedError` (también las esperas que solo vigila el cliente) y el siguiente
  ``TalosBrowser.start()``/``context()`` lanza otro. Los objetos del driver muerto no reviven.
- **Plazo de seguridad** opcional ``call_timeout_s`` (apagado por defecto: mandan los de Playwright).
- **Modelo compartido** (``browser_model="shared"``, :meth:`Puente.compartido`): un ``Browser`` (Chromium) por cada
  ``shared_contexts_per_browser`` contextos abiertos a la vez con las mismas opciones de lanzamiento, y un contexto
  nuevo por identidad. Un Chromium sin contextos se cierra tras ``SHARED_IDLE_S`` s; uno que se cae sale del reparto
  (el siguiente contexto lanza otro).

API: :func:`start_playwright` (lo que usa ``TalosBrowser.start()``), :func:`get_bridge`, :func:`shutdown_bridge`.
El puente se cierra al salir el proceso (atexit) o con :func:`shutdown_bridge`.
"""
from __future__ import annotations

import asyncio
import atexit
import concurrent.futures as cf
import functools
import inspect
import itertools
import json
import logging
import os
import queue
import sys
import threading
import time
import weakref
from typing import Any, Callable, Optional

# El mismo paquete que elige ``talos.browser`` (``talos/_driver.py``: patchright si está, salvo
# ``TALOS_DRIVER=playwright``; el puente con patchright 1.64.1 está probado en ``tests/test_puente.py``).
from . import _pwint
from ._driver import elegido as _driver_elegido

if _driver_elegido() == "patchright":
    from patchright._impl._async_base import AsyncBase, AsyncEventContextManager, AsyncEventInfo  # type: ignore
    from patchright._impl._errors import Error as PwError  # type: ignore
    from patchright._impl._errors import TimeoutError as PwTimeoutError  # type: ignore
    from patchright.async_api import BrowserContext as _AsyncContext  # type: ignore
    from patchright.async_api import async_playwright  # type: ignore
else:
    from playwright._impl._async_base import AsyncBase, AsyncEventContextManager, AsyncEventInfo
    from playwright._impl._errors import Error as PwError
    from playwright._impl._errors import TimeoutError as PwTimeoutError
    from playwright.async_api import BrowserContext as _AsyncContext
    from playwright.async_api import async_playwright

from .errors import TalosError

log = logging.getLogger("talos.puente")

PREDICATE_TIMEOUT_S = 5.0     # plazo de un predicado que corre con el loop parado (ver docstring del módulo)
SHARED_IDLE_S = 30.0          # modelo compartido: un Chromium sin contextos se cierra tras esto (si nadie lo reusa)
# Modelo compartido: capturas de página COMPLETA a la vez por Chromium. Chromium hace el trabajo de cada captura en UN
# hilo de su proceso de navegador (~2 s de CPU por captura de 1265 x 54492 px en el banco), así que las de todos sus
# contextos van en fila, y mientras esperan retienen su imagen. Medido con async_api puro, 8 capturas a la vez en un
# Chromium (4 tandas por variante, máquina con otras cargas): sin tope, pico de 4,1-4,4 GB y 17-23 s por tanda; con 2, 1,5-1,7 GB y
# 18-20 s; con 1, 1,2 GB pero 22-25 s (se pierde el solape con el trabajo del proceso GPU).
SHARED_FULLPAGE_CAPTURES = 2

# método -> (posición, nombre kw) del callable que es HANDLER (no predicado).
_HANDLER_POS = {
    "on": (1, "f"), "once": (1, "f"), "remove_listener": (1, "f"),
    "route": (1, "handler"), "unroute": (1, "handler"), "route_web_socket": (1, "handler"),
    "expose_function": (1, "callback"), "expose_binding": (1, "callback"),
    "add_locator_handler": (1, "handler"),
}

_ESCALARES = (str, int, float, bool, bytes)
_DESPIERTA = object()   # ficha en el buzón del hilo: «una llamada terminó, vuelve a mirar»


class DriverDiedError(TalosError, PwError):
    """El proceso ``node`` del driver compartido murió con la llamada en vuelo. El siguiente
    ``TalosBrowser.start()``/``context()`` lanza otro driver; los objetos del muerto no reviven."""


def _n_args(fn: Callable) -> Optional[int]:
    """Cuántos posicionales acepta ``fn`` (None = *args). Es el mismo recorte que hace Playwright con sus handlers."""
    try:
        ps = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return None
    if any(p.kind == p.VAR_POSITIONAL for p in ps):
        return None
    return sum(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD) for p in ps)


@functools.lru_cache(maxsize=None)
def _clasificar(cls: type, nombre: str) -> str:
    """'metodo' | 'prop' | 'attr' para ``cls.nombre`` (por clase: se cachea)."""
    try:
        a = inspect.getattr_static(cls, nombre)
    except AttributeError:
        return "attr"
    if isinstance(a, property):
        return "prop"
    if callable(a) or isinstance(a, (staticmethod, classmethod)):
        return "metodo"
    return "attr"


@functools.lru_cache(maxsize=None)
def _es_corrutina(cls: type, nombre: str) -> bool:
    """¿``cls.nombre`` es ``async def``? Los que no (``locator``, ``on``, ``is_closed``, ``expect_*``...) son locales
    en la API sync: no entran en el loop ni corren handlers. Ante la duda, True (la llamada normal)."""
    try:
        a = inspect.getattr_static(cls, nombre)
    except AttributeError:
        return True
    f = a.__func__ if isinstance(a, (staticmethod, classmethod)) else a
    return not callable(f) or inspect.iscoroutinefunction(f)


class _Hilo:
    """Estado del puente para UN hilo que llama: su buzón (fichas de despertar y handlers que le tocan) y cuántas
    llamadas tiene en curso. Solo el propio hilo lee el buzón y toca ``depth``; el loop solo encola."""
    __slots__ = ("q", "depth", "hilo", "__weakref__")

    def __init__(self) -> None:
        self.q: "queue.SimpleQueue[Any]" = queue.SimpleQueue()
        self.depth = 0
        self.hilo = threading.current_thread()


class _Ficha:
    """Una invocación de predicado: tras vencer su plazo ya no puede tocar Playwright."""
    __slots__ = ("vencido",)

    def __init__(self) -> None:
        self.vencido = False


class _Entrega:
    """Quien espera un lanzamiento (driver, navegador, contexto persistente) y lo que el lanzamiento trae.

    Carrera que evita («recurso sin dueño»): el hilo deja de esperar con el lanzamiento en vuelo (vence
    ``call_timeout_s``, Ctrl+C) y el lanzamiento sigue en node; lo que creaba quedaba vivo sin nadie que lo cerrara
    (un Chromium con el perfil hasta salir del proceso; el siguiente lanzamiento del perfil sale con ``exitCode=21``).
    El candado decide quién llega segundo, el recurso o el abandono, y ese lo cierra."""
    __slots__ = ("cerrar", "_lock", "_abandonada", "_obj")

    def __init__(self, cerrar: Optional[Callable[[Any], Any]]) -> None:
        self.cerrar = cerrar                            # obj -> awaitable que lo cierra (None: no se cierra)
        self._lock = threading.Lock()
        self._abandonada = False
        self._obj: Any = None

    def llega(self, obj: Any) -> bool:
        """En el loop: ¿alguien lo espera todavía? False = nadie: hay que cerrarlo."""
        with self._lock:
            if self._abandonada:
                return False
            self._obj = obj
            return True

    def abandonar(self) -> Any:
        """En el hilo que esperaba y se va: lo que ya había llegado (hay que cerrarlo) o None."""
        with self._lock:
            self._abandonada = True
            obj, self._obj = self._obj, None
            return obj


class _HiloPredicados:
    """Hilo auxiliar (daemon) donde corren los predicados mientras el loop espera. Uno basta: el loop espera a cada
    predicado antes de seguir. Si uno vence, este hilo se retira y el puente crea otro."""

    def __init__(self, br: "Puente") -> None:
        self._br = br
        self.q: "queue.SimpleQueue[Any]" = queue.SimpleQueue()
        self.retirado = False
        threading.Thread(target=self._run, name="talos-puente-predicados", daemon=True).start()

    def _run(self) -> None:
        tls = self._br._tls
        self._br._marcar_auxiliar()
        while True:
            item = self.q.get()
            if item is None:
                return
            fut, fn, pa, ficha = item
            if not fut.set_running_or_notify_cancel():
                continue
            tls.ficha = ficha
            try:
                fut.set_result(fn(*pa))
            except BaseException as exc:  # noqa: BLE001 — se re-lanza en el loop, como si hubiera corrido ahí
                fut.set_exception(exc)
            finally:
                tls.ficha = None
            if self.retirado:
                return


class Puente:
    """Un event loop en un hilo propio con UN ``async_playwright`` y proxies síncronos para los demás hilos.

    Args:
        call_timeout_s: plazo de seguridad por llamada (None = sin plazo propio; mandan los de Playwright).
        predicate_timeout_s: plazo de un predicado (None = sin plazo: corre en el loop y puede congelarlo).
        handler_workers: hilos del executor para handlers cuyo hilo dueño ya terminó.
        lag_monitor: medir el retraso del loop (``stats['lag_max_ms']``).
    """

    def __init__(self, *, call_timeout_s: Optional[float] = None,
                 predicate_timeout_s: Optional[float] = PREDICATE_TIMEOUT_S, handler_workers: int = 8,
                 lag_monitor: bool = True) -> None:
        self.call_timeout_s = call_timeout_s
        self.predicate_timeout_s = predicate_timeout_s
        self._attr = f"_talos_puente_{id(self):x}"
        self._tls = threading.local()
        self._wrap_lock = threading.Lock()
        self._driver_lock = threading.RLock()
        self._hpool = cf.ThreadPoolExecutor(handler_workers, thread_name_prefix="talos-puente-handler",
                                            initializer=self._marcar_auxiliar)
        self._hp: Optional[_HiloPredicados] = None
        self._hilos: "weakref.WeakSet[_Hilo]" = weakref.WeakSet()
        self._hilos_lock = threading.Lock()   # WeakSet no admite add (otro hilo) durante la iteración (loop)
        self._closed = False
        self._apw: Any = None
        self._gen = 0                     # generación del driver (sube en cada relanzamiento)
        self._muertos: set = set()        # generaciones cuyo driver murió
        self._vuelo: dict = {}            # tarea en el loop -> generación (solo el hilo del loop lo toca)
        self._vivos: dict = {}            # contexto persistente async -> generación (solo el hilo del loop)
        self._relanzando = asyncio.Lock()  # un relanzamiento del driver a la vez (en el loop; ver _relanzar)
        # Modelo compartido (solo el hilo del loop): navegadores por clave de lanzamiento, contextos abiertos por
        # navegador, ficha del cierre por ocio pendiente y un candado por clave (elegir/lanzar sin carrera).
        self._navs: dict = {}
        self._carga: dict = {}
        self._ocioso: dict = {}
        self._puertas: dict = {}                        # Chromium compartido → asyncio.Semaphore de capturas completas
        self._ctx_nav: dict = {}                        # contexto compartido → su Chromium
        self._pool_mu: dict = {}
        self.stats = {"handlers_dueno": 0, "handlers_executor": 0, "lag_max_ms": 0.0, "lag_mayor_100ms": 0,
                      "lanzamientos": 0, "relanzamientos": 0, "predicados_vencidos": 0, "llamadas_cortadas": 0,
                      "navegadores_compartidos": 0, "contextos_compartidos": 0, "navegadores_caidos": 0}
        self._lag = lag_monitor
        # Proactor explícito en Windows: el driver es un subproceso y un SelectorEventLoop (política global de la
        # aplicación) no puede lanzarlo.
        self._loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        self._loop_tid: Optional[int] = None
        listo = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(listo,), name="talos-puente-loop", daemon=True)
        self._thread.start()
        listo.wait()
        if predicate_timeout_s is not None:
            self._hp = _HiloPredicados(self)
        try:
            self.asegurar_driver()
        except BaseException:
            self.close()
            raise

    # ---- loop ------------------------------------------------------------------------------------------------------
    def _run(self, listo: threading.Event) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop_tid = threading.get_ident()
        self._loop.create_task(self._monitor())
        self._loop.call_soon(listo.set)
        try:
            self._loop.run_forever()
        finally:
            try:
                pend = asyncio.all_tasks(self._loop)
                for t in pend:
                    t.cancel()
                if pend:
                    self._loop.run_until_complete(asyncio.gather(*pend, return_exceptions=True))
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            finally:
                self._loop.close()

    async def _monitor(self) -> None:
        """Cada 50 ms: retraso del loop (un predicado o callback que lo bloquea sale aquí) y, cada segundo, barrido de
        los buzones de hilos que terminaron con handlers sin correr (pasan al executor)."""
        paso = 0.05
        for i in itertools.count():
            t0 = time.perf_counter()
            await asyncio.sleep(paso)
            if self._lag:
                lag = (time.perf_counter() - t0 - paso) * 1000.0
                if lag > self.stats["lag_max_ms"]:
                    self.stats["lag_max_ms"] = lag
                if lag > 100:
                    self.stats["lag_mayor_100ms"] += 1
            if i % 20 == 19:
                self._barrer_buzones()

    def _barrer_buzones(self) -> None:
        with self._hilos_lock:
            hilos = list(self._hilos)
        for st in hilos:
            if st.hilo.is_alive():
                continue
            while True:
                try:
                    item = st.q.get_nowait()
                except queue.Empty:
                    break
                if item is not _DESPIERTA:
                    self.stats["handlers_executor"] += 1
                    self._hpool.submit(self._correr_handler, item)

    def _marcar_auxiliar(self) -> None:
        """En un hilo del propio puente (executor de handlers, hilo de predicados): nunca vuelve a esperar llamadas
        por su cuenta, así que no puede ser el dueño que corre un handler (ver ``_envolver_handler``)."""
        self._tls.auxiliar = True

    def _hilo(self) -> _Hilo:
        st = getattr(self._tls, "st", None)
        if st is None:
            st = self._tls.st = _Hilo()
            with self._hilos_lock:
                self._hilos.add(st)
        return st

    # ---- llamada cruzada -------------------------------------------------------------------------------------------
    def call(self, fn: Callable, *a: Any, **k: Any) -> Any:
        """Ejecuta ``fn(*a, **k)`` en el hilo del loop (y espera el awaitable que devuelva). Mientras espera, este hilo
        corre los handlers que le tocan; al entrar en una llamada de primer nivel corre antes los que llegaron
        mientras estaba fuera (semántica de la API sync)."""
        return self._llamar(fn, a, k, registrar=True)

    def call_local(self, fn: Callable, *a: Any, **k: Any) -> Any:
        """Como :meth:`call` para lo que en la API sync NO entra en el loop (propiedades, métodos no corrutina como
        ``locator``/``on``/``is_closed``): espera sin tocar el buzón, así que tampoco corre handlers, igual que allí."""
        return self._llamar(fn, a, k, registrar=True, local=True)

    def _inline(self, fn: Callable, a: tuple, k: dict) -> Any:
        r = fn(*a, **k)
        if inspect.isawaitable(r):
            if inspect.iscoroutine(r):
                r.close()
            raise RuntimeError("puente: llamada asíncrona de Playwright desde un predicado o callback que corre con "
                               "el loop parado; esperarla ahí sería un deadlock")
        return r

    def _llamar(self, fn: Callable, a: tuple, k: dict, *, registrar: bool, local: bool = False,
                entrega: Optional[_Entrega] = None) -> Any:
        if self._closed:
            raise PwError("puente cerrado")
        if threading.get_ident() == self._loop_tid:
            return self._inline(fn, a, k)
        ficha = getattr(self._tls, "ficha", None)
        if ficha is not None:                           # dentro de un predicado: el loop está parado esperándolo
            if ficha.vencido:
                raise PwError("puente: el predicado venció su plazo; ya no puede tocar Playwright")
            return self._inline(fn, a, k)

        # Generación del driver con la que CORRE la llamada (se fija en el loop, que serializa con _relanzar);
        # -1 = llamada interna (relanzar): ni se corta ni se traduce.
        gen = [-1]

        async def _go() -> Any:
            t = asyncio.current_task()
            if registrar:
                gen[0] = self._gen
                self._vuelo[t] = gen[0]
            try:
                r = fn(*a, **k)
                if inspect.isawaitable(r):
                    r = await (r if entrega is None else self._blindado(r, entrega))
                return r
            finally:
                self._vuelo.pop(t, None)

        if local:
            coro = _go()
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
            except RuntimeError as exc:                 # loop cerrado
                coro.close()
                raise PwError(f"puente cerrado: {exc}") from None
            return self._esperar(None, fut, gen)

        st = self._hilo()
        st.depth += 1
        try:
            if st.depth == 1:                           # lo que llegó mientras el hilo no estaba en Playwright
                for item in self._drenar(st):
                    self._correr_handler(item)
            coro = _go()
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
            except RuntimeError as exc:                 # loop cerrado
                coro.close()
                raise PwError(f"puente cerrado: {exc}") from None
            fut.add_done_callback(lambda _f: st.q.put(_DESPIERTA))
            return self._esperar(st, fut, gen)
        finally:
            st.depth -= 1
            if st.depth == 0:                           # handlers que llegaron justo al terminar: corren aquí, ya
                for item in self._drenar(st):
                    self._correr_handler(item)

    def _esperar(self, st: Optional[_Hilo], fut: "cf.Future[Any]", gen: list) -> Any:
        limite = None if self.call_timeout_s is None else time.monotonic() + self.call_timeout_s
        while not fut.done():
            if limite is None:
                espera = 1.0
            else:
                espera = min(1.0, limite - time.monotonic())
                if espera <= 0:
                    fut.cancel()                        # se propaga: cancela la tarea en el loop
                    if fut.done() and not fut.cancelled():
                        break                           # terminó justo a tiempo
                    raise PwTimeoutError(f"puente: la llamada no terminó en {self.call_timeout_s} s "
                                         "(tarea cancelada en el loop)")
            if st is None:                              # llamada local: sin buzón
                cf.wait((fut,), timeout=espera)
                if self._closed and not fut.done():
                    fut.cancel()
                    raise PwError("puente cerrado durante la llamada") from None
                continue
            try:
                item = st.q.get(timeout=espera)
            except queue.Empty:
                if self._closed and not fut.done():
                    fut.cancel()
                    raise PwError("puente cerrado durante la llamada") from None
                continue
            if item is not _DESPIERTA:
                self._correr_handler(item)
        try:
            return fut.result()
        except cf.CancelledError:
            if gen[0] in self._muertos:
                raise DriverDiedError(_MSG_MUERTO) from None
            raise PwError("puente: la llamada se canceló (puente cerrado)") from None
        except PwTimeoutError:
            raise
        except Exception as exc:
            if gen[0] in self._muertos and not isinstance(exc, DriverDiedError):
                raise DriverDiedError(f"{_MSG_MUERTO} ({type(exc).__name__}: {str(exc)[:200]})") from exc
            raise

    @staticmethod
    def _drenar(st: _Hilo) -> list:
        items: list = []
        while True:
            try:
                it = st.q.get_nowait()
            except queue.Empty:
                return items
            if it is not _DESPIERTA:
                items.append(it)

    def _correr_handler(self, item: Any) -> None:
        h, pa, fut = item
        try:
            r = h(*pa)
        except BaseException as exc:  # noqa: BLE001 — un handler que lanza no tumba al hilo ni al loop (como en sync)
            log.warning("handler %r lanzó %s: %s", h, type(exc).__name__, exc)
            r = None

        def _fijar() -> None:
            if not fut.done():
                fut.set_result(r)
        try:
            self._loop.call_soon_threadsafe(_fijar)
        except RuntimeError:                            # loop ya cerrado
            pass

    # ---- envolver / desenvolver ------------------------------------------------------------------------------------
    def wrap(self, v: Any) -> Any:
        if v is None or isinstance(v, _ESCALARES):
            return v
        if isinstance(v, AsyncBase):
            p = getattr(v, self._attr, None)
            if p is None:
                with self._wrap_lock:
                    p = getattr(v, self._attr, None)
                    if p is None:
                        p = _Proxy(self, v)
                        setattr(v, self._attr, p)
            return p
        if isinstance(v, AsyncEventContextManager):
            return _EventoCM(self, v)
        if isinstance(v, AsyncEventInfo):
            return _EventoInfo(self, v)
        if isinstance(v, list):
            return [self.wrap(x) for x in v] if v and isinstance(v[0], AsyncBase) else v
        if isinstance(v, dict) and v:
            return {k: self.wrap(x) for k, x in v.items()} if isinstance(next(iter(v.values())), AsyncBase) else v
        return v

    def _desenvolver(self, v: Any) -> Any:
        if isinstance(v, _Proxy):
            return v._p_obj
        if isinstance(v, list):
            return [self._desenvolver(x) for x in v]
        if isinstance(v, tuple):
            return tuple(self._desenvolver(x) for x in v)
        if isinstance(v, dict):
            return {k: self._desenvolver(x) for k, x in v.items()}
        if callable(v) and not isinstance(v, type):
            return self._envolver_predicado(v)
        return v

    def _preparar(self, nombre: str, args: tuple, kwargs: dict) -> "tuple[list, dict]":
        pos = _HANDLER_POS.get(nombre)
        a = []
        for i, v in enumerate(args):
            if pos is not None and i == pos[0] and callable(v):
                a.append(self._envolver_handler(v))
            else:
                a.append(self._desenvolver(v))
        k = {}
        for key, v in kwargs.items():
            if pos is not None and key == pos[1] and callable(v):
                k[key] = self._envolver_handler(v)
            else:
                k[key] = self._desenvolver(v)
        return a, k

    def _envolver_predicado(self, fn: Callable) -> Callable:
        n = _n_args(fn)
        br = self

        def pred(*args: Any) -> Any:                    # Playwright lo llama en el hilo del loop
            pa = [br.wrap(x) for x in args]
            if n is not None:
                pa = pa[:n]
            hp = br._hp
            if hp is None or threading.get_ident() != br._loop_tid:
                return fn(*pa)
            return br._predicado(hp, fn, pa)
        return pred

    def _predicado(self, hp: _HiloPredicados, fn: Callable, pa: list) -> Any:
        """Corre ``fn(*pa)`` en el hilo auxiliar con el loop parado esperándolo, como mucho ``predicate_timeout_s``."""
        ficha = _Ficha()
        fut: "cf.Future[Any]" = cf.Future()
        hp.q.put((fut, fn, pa, ficha))
        try:
            return fut.result(timeout=self.predicate_timeout_s)
        except cf.TimeoutError:
            ficha.vencido = True
            fut.cancel()
            hp.retirado = True
            hp.q.put(None)
            self._hp = _HiloPredicados(self)
            self.stats["predicados_vencidos"] += 1
            log.warning("puente: un predicado no respondió en %s s (congelaba el loop de todos los hilos); "
                        "cuenta como «no coincide» y su resultado se descarta", self.predicate_timeout_s)
            return False

    def _envolver_handler(self, h: Callable) -> Callable:
        """Wrapper corrutina del handler ``h`` (cacheado sobre ``h`` por hilo, para que ``remove_listener``/``unroute``
        encuentren el mismo). Al dispararse: buzón del hilo dueño; si ese hilo ya terminó, executor."""
        dueno = self._hilo()
        clave = f"{self._attr}_h_{id(dueno):x}"
        if inspect.ismethod(h):
            holder, nombre = h.__self__, f"{clave}_{h.__func__.__name__}"
        else:
            holder, nombre = h, clave
        previo = getattr(holder, nombre, None)
        if previo is not None:
            return previo
        n = _n_args(h)
        br = self
        # Registrado desde un hilo del puente (un handler que corre en el executor y registra otro): ese hilo sigue
        # vivo pero no vuelve a mirar su buzón, así que el handler se encolaba ahí y no corría nunca (un ``route`` dejaba
        # la petición colgada). Va siempre al executor, como el de un hilo que terminó.
        con_dueno = not getattr(self._tls, "auxiliar", False)

        def _seguro(pa: list) -> Any:
            try:
                return h(*pa)
            except BaseException as exc:  # noqa: BLE001
                log.warning("handler %r lanzó %s: %s", h, type(exc).__name__, exc)
                return None

        async def w(*args: Any) -> Any:                 # corre en el loop
            pa = [br.wrap(x) for x in args]
            if n is not None:
                pa = pa[:n]
            loop = asyncio.get_running_loop()
            if con_dueno and dueno.hilo.is_alive() and dueno.hilo.ident != br._loop_tid:
                fut = loop.create_future()
                dueno.q.put((h, pa, fut))
                br.stats["handlers_dueno"] += 1
                return await fut
            br.stats["handlers_executor"] += 1
            return await loop.run_in_executor(br._hpool, _seguro, pa)

        try:
            setattr(holder, nombre, w)
        except (AttributeError, TypeError):             # objeto sin __dict__: remove_listener no hallará el mismo
            pass
        return w

    # ---- driver ------------------------------------------------------------------------------------------------------
    def driver_vivo(self) -> bool:
        """¿El ``node`` del driver actual sigue vivo? (mismos internos que ``talos.browser._driver_vivo``)."""
        apw = self._apw
        if apw is None or self._gen in self._muertos:
            return False
        from .browser import _driver_vivo
        return _driver_vivo(apw)

    def driver_pid(self) -> Optional[int]:
        """Pid del ``node`` actual (internos de Playwright; None si no se puede saber)."""
        return _pwint.pid_driver(self._apw)

    def asegurar_driver(self) -> None:
        """Lanza el driver si no hay o si murió (un hilo a la vez; los demás esperan y reusan el nuevo)."""
        if self._apw is not None and self.driver_vivo():
            return
        with self._driver_lock:
            if self._apw is not None and self.driver_vivo():
                return
            # Blindado: si vence ``call_timeout_s``, el relanzamiento termina igual y su driver queda como el actual
            # (antes quedaba un ``node`` sin dueño, vivo aun después de ``close()``).
            self._llamar(self._relanzar, (self._apw,), {}, registrar=False, entrega=_Entrega(None))

    async def _relanzar(self, viejo: Any) -> None:
        # Un relanzamiento a la vez. Carrera que evita: el hilo que pidió uno deja de esperar (plazo), otro pide otro y
        # los dos drivers terminan; el primero quedaba sin dueño. El segundo, al entrar, ve que ya hay uno nuevo.
        async with self._relanzando:
            if self._apw is not viejo and self.driver_vivo():
                return
            await self._relanzar_sin_candado(viejo)

    async def _relanzar_sin_candado(self, viejo: Any) -> None:
        if viejo is not None:
            self._al_morir(self._gen)                   # por si el aviso del transporte aún no llegó
            for c in [c for c, g in self._vivos.items() if g == self._gen]:
                del self._vivos[c]
            self._navs.clear()                          # los Chromium compartidos murieron con su driver
            self._carga.clear()
            self._ocioso.clear()
            self._puertas.clear()
            self._ctx_nav.clear()
            try:
                await asyncio.wait_for(viejo.stop(), 5)
            except Exception:  # noqa: BLE001 — driver muerto: no hay nada que parar
                pass
            self.stats["relanzamientos"] += 1
            log.warning("puente: el driver de Playwright murió; se lanza otro")
        apw = await async_playwright().start()
        self._gen += 1
        self._apw = apw
        gen = self._gen
        fut = getattr(_pwint.transporte(apw), "on_error_future", None)
        if isinstance(fut, asyncio.Future):
            fut.add_done_callback(functools.partial(self._aviso_transporte, gen))

    def _aviso_transporte(self, gen: int, f: "asyncio.Future[Any]") -> None:
        if f.cancelled():
            return
        f.exception()                                   # leída: sin «Future exception was never retrieved» en el log
        self._al_morir(gen)

    def _al_morir(self, gen: int) -> None:
        """En el loop: el driver ``gen`` murió. Las llamadas en vuelo de esa generación se cortan YA (también las
        esperas que solo vigila el cliente, que si no esperarían a su propio timeout)."""
        if gen in self._muertos:
            return
        self._muertos.add(gen)
        for t, g in list(self._vuelo.items()):
            if g == gen and not t.done():
                t.cancel()
                self.stats["llamadas_cortadas"] += 1

    def persistente(self, user_data_dir: str, **kw: Any) -> Any:
        """``launch_persistent_context`` REAL (un Chromium por perfil en disco) sobre el driver único. Si el driver
        murió, lanza otro antes; si muere justo durante el lanzamiento, relanza y reintenta UNA vez."""
        kw = {k: self._desenvolver(v) for k, v in kw.items()}
        self.asegurar_driver()
        try:
            return self._lanzar_y_entregar(user_data_dir, kw)
        except Exception:
            if self.driver_vivo():
                raise
            self.asegurar_driver()
            return self._lanzar_y_entregar(user_data_dir, kw)

    def _lanzar_y_entregar(self, user_data_dir: str, kw: dict) -> Any:
        """El lanzamiento, ENTREGADO a quien llama (ver :class:`_Entrega`): si el hilo que espera sale por una
        excepción con el lanzamiento en vuelo (Ctrl+C, ``call_timeout_s``), el contexto se cierra en el loop en cuanto
        llega. Con el modelo ``persistent`` ``TalosBrowser.stop()`` para el driver y ese Chromium muere; aquí el driver
        sigue y el Chromium quedaba vivo con el perfil hasta salir del proceso."""
        return self.wrap(self._llamar_entregando(self._lanzar_persistente, (user_data_dir, kw), lambda c: c.close()))

    def _llamar_entregando(self, fn: Callable, a: tuple, cerrar: Optional[Callable[[Any], Any]], *,
                           registrar: bool = True) -> Any:
        """:meth:`_llamar` para un lanzamiento: la tarea que crea el recurso va blindada (sigue aunque se cancele la
        llamada) y, si este hilo deja de esperar, lo que traiga se cierra con ``cerrar`` (ver :class:`_Entrega`)."""
        entrega = _Entrega(cerrar)
        try:
            return self._llamar(fn, a, {}, registrar=registrar, entrega=entrega)
        except BaseException:
            obj = entrega.abandonar()
            if obj is not None:                         # ya había llegado: el abandono es el segundo y lo cierra
                self._cerrar_huerfano(entrega, obj)
            raise

    async def _blindado(self, aw: Any, entrega: _Entrega) -> Any:
        """En el loop: espera el lanzamiento ``aw`` en una tarea propia. Si la llamada se cancela (``call_timeout_s``
        o driver muerto), ``asyncio.shield`` deja que el lanzamiento termine y lo que traiga pasa por ``entrega``."""
        t = asyncio.ensure_future(aw)
        t.add_done_callback(functools.partial(self._llego, entrega))
        return await asyncio.shield(t)

    def _llego(self, entrega: _Entrega, f: "asyncio.Future[Any]") -> None:
        """En el loop, al terminar un lanzamiento: si quien lo esperaba ya se fue, se cierra lo que trajo. Si falló o
        se canceló, no hay nada que cerrar (la excepción queda leída: sin «never retrieved» en el log)."""
        if f.cancelled() or f.exception() is not None:
            return
        if not entrega.llega(f.result()):
            self._cerrar_huerfano(entrega, f.result())

    def _cerrar_huerfano(self, entrega: _Entrega, obj: Any) -> None:
        if entrega.cerrar is None:
            return

        async def _cerrar() -> None:
            try:
                await asyncio.wait_for(entrega.cerrar(obj), 10)
            except Exception:  # noqa: BLE001 — ya cerrado o driver muerto: nada que cerrar
                pass
        try:
            asyncio.run_coroutine_threadsafe(_cerrar(), self._loop)
            log.warning("puente: un lanzamiento terminó sin nadie que lo esperara; se cierra lo que abrió")
        except RuntimeError:                            # loop cerrado: el cierre del puente ya paró el driver
            pass

    async def _lanzar_persistente(self, user_data_dir: str, kw: dict) -> Any:
        actx = await self._apw.chromium.launch_persistent_context(user_data_dir, **kw)
        self._vivos[actx] = self._gen
        actx.on("close", lambda *_: self._vivos.pop(actx, None))
        self.stats["lanzamientos"] += 1
        return actx

    # ---- modelo compartido (browser_model='shared') --------------------------------------------------------------
    def compartido(self, lanzar: dict, contexto: dict, *, por_navegador: int) -> Any:
        """Un contexto NUEVO (``new_context(**contexto)``) en un Chromium compartido lanzado con ``lanzar``. Se usa el
        menos cargado de los que tienen menos de ``por_navegador`` contextos abiertos; si están todos llenos, se lanza
        otro. Si el driver murió, lanza otro antes; si muere justo durante la llamada, relanza y reintenta UNA vez."""
        lz = {k: self._desenvolver(v) for k, v in lanzar.items()}
        kw = {k: self._desenvolver(v) for k, v in contexto.items()}
        n = max(1, int(por_navegador))
        self.asegurar_driver()
        try:
            return self.wrap(self._llamar_entregando(self._nuevo_compartido, (lz, kw, n), lambda c: c.close()))
        except Exception:
            if self.driver_vivo():
                raise
            self.asegurar_driver()
            return self.wrap(self._llamar_entregando(self._nuevo_compartido, (lz, kw, n), lambda c: c.close()))

    def navegadores_compartidos(self) -> int:
        """Cuántos Chromium compartidos hay en el reparto ahora (para pruebas y mediciones)."""
        return int(self._llamar(lambda: sum(len(v) for v in self._navs.values()), (), {}, registrar=False,
                                local=True))

    async def _nuevo_compartido(self, lanzar: dict, kw: dict, por_navegador: int) -> Any:
        clave = json.dumps(lanzar, sort_keys=True, default=str)
        mu = self._pool_mu.get(clave)
        if mu is None:
            mu = self._pool_mu[clave] = asyncio.Lock()
        # Carrera que evita el candado: dos hilos ven un navegador con un hueco y los dos entran (pasa del tope), o lo
        # ven lleno y lanzan dos. El hueco se RESERVA (carga + 1) antes de soltar el candado.
        async with mu:
            navs = [b for b in self._navs.get(clave, []) if b.is_connected()]
            self._navs[clave] = navs
            libres = [b for b in navs if self._carga.get(b, 0) < por_navegador]
            if libres:
                nav = min(libres, key=lambda b: self._carga.get(b, 0))
            else:
                nav = await self._apw.chromium.launch(**lanzar)
                navs.append(nav)
                self._carga[nav] = 0
                self._puertas[nav] = asyncio.Semaphore(max(1, int(SHARED_FULLPAGE_CAPTURES)))
                nav.on("disconnected", functools.partial(self._nav_caido, clave, nav))
                self.stats["lanzamientos"] += 1
                self.stats["navegadores_compartidos"] += 1
            self._carga[nav] = self._carga.get(nav, 0) + 1
            self._ocioso.pop(nav, None)                 # un cierre por ocio pendiente ya no aplica
        try:
            actx = await nav.new_context(**kw)
        except BaseException:
            self._soltar(clave, nav)
            raise
        self._vivos[actx] = self._gen
        self._ctx_nav[actx] = nav
        actx.on("close", functools.partial(self._ctx_cerrado, clave, nav, actx))
        self.stats["contextos_compartidos"] += 1
        return actx

    def _ctx_cerrado(self, clave: str, nav: Any, actx: Any, *_: Any) -> None:
        self._vivos.pop(actx, None)
        self._ctx_nav.pop(actx, None)
        self._soltar(clave, nav)

    def _con_puerta(self, obj: Any, fn: Callable) -> Callable:
        """``page.screenshot(full_page=True)`` de una página de un contexto compartido: espera turno en la puerta de
        su Chromium (``SHARED_FULLPAGE_CAPTURES``). Corre en el loop; si se cancela mientras espera, suelta el turno.
        Una página de otro modelo (o de un Chromium que ya salió del reparto) pasa sin esperar."""
        async def _con_turno(*a: Any, **k: Any) -> Any:
            try:
                sem = self._puertas.get(self._ctx_nav.get(obj.context))
            except Exception:  # noqa: BLE001 — página cerrada: que la propia captura dé su error
                sem = None
            if sem is None:
                return await fn(*a, **k)
            async with sem:
                return await fn(*a, **k)
        return _con_turno

    def _soltar(self, clave: str, nav: Any) -> None:
        """En el loop: un contexto de ``nav`` se cerró. Sin contextos, se agenda su cierre por ocio."""
        n = self._carga.get(nav)
        if n is None:                                   # ya salió del reparto (caído, cerrado por ocio o driver muerto)
            return
        self._carga[nav] = n = max(0, n - 1)
        if n == 0:
            ficha = object()
            self._ocioso[nav] = ficha
            self._loop.call_later(SHARED_IDLE_S,
                                  lambda: asyncio.ensure_future(self._cerrar_ocioso(clave, nav, ficha)))

    async def _cerrar_ocioso(self, clave: str, nav: Any, ficha: object) -> None:
        mu = self._pool_mu.get(clave)
        if mu is None or self._ocioso.get(nav) is not ficha:
            return
        async with mu:
            if self._ocioso.get(nav) is not ficha or self._carga.get(nav, 0) > 0:
                return                                  # lo reusó otro contexto mientras tanto
            self._ocioso.pop(nav, None)
            self._carga.pop(nav, None)
            self._puertas.pop(nav, None)
            navs = self._navs.get(clave, [])
            if nav in navs:
                navs.remove(nav)
        try:
            await asyncio.wait_for(nav.close(), 15)
        except Exception:  # noqa: BLE001 — ya cerrado o caído
            pass

    def _nav_caido(self, clave: str, nav: Any, *_: Any) -> None:
        """En el loop: el Chromium compartido se desconectó. Si seguía en el reparto, se cayó (los cierres propios, por
        ocio o del puente, lo sacan antes de cerrarlo): sale del reparto y el siguiente contexto lanza otro. No se mira
        la carga: el ``close`` de sus contextos puede llegar antes que el ``disconnected`` del navegador."""
        navs = self._navs.get(clave, [])
        if nav in navs:
            navs.remove(nav)
            self.stats["navegadores_caidos"] += 1
            log.warning("puente: un Chromium compartido se cayó; el siguiente contexto lanza otro")
        self._carga.pop(nav, None)
        self._ocioso.pop(nav, None)
        self._puertas.pop(nav, None)

    # ---- cierre ------------------------------------------------------------------------------------------------------
    def close(self, timeout: float = 30.0) -> None:
        """Cierra los contextos que sigan abiertos y el driver, y para el loop. Una llamada en vuelo recibe ``Error``
        (no se queda colgada) y una nueva recibe ``Error('puente cerrado')``."""
        if self._closed:
            return

        async def _apagar() -> None:
            try:                                        # un relanzamiento en vuelo termina antes: si no, su node
                await asyncio.wait_for(self._relanzando.acquire(), 15)   # quedaba sin dueño (no se libera: cerrado)
            except Exception:  # noqa: BLE001
                pass
            for c in list(self._vivos):
                try:
                    await asyncio.wait_for(c.close(), 10)
                except Exception:  # noqa: BLE001
                    pass
            navs = [b for v in self._navs.values() for b in v]
            self._navs.clear()                          # antes de cerrarlos: un cierre propio no cuenta como caída
            for nav in navs:
                try:
                    await asyncio.wait_for(nav.close(), 10)
                except Exception:  # noqa: BLE001
                    pass
            if self._apw is not None:
                try:
                    await asyncio.wait_for(self._apw.stop(), 15)
                except Exception:  # noqa: BLE001
                    pass

        if self._thread.is_alive():
            try:
                asyncio.run_coroutine_threadsafe(_apagar(), self._loop).result(timeout)
            except Exception:  # noqa: BLE001 — se para el loop igual
                pass
        self._closed = True
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except RuntimeError:
            pass
        self._thread.join(timeout)
        self._hpool.shutdown(wait=False, cancel_futures=True)
        if self._hp is not None:
            self._hp.retirado = True
            self._hp.q.put(None)


_MSG_MUERTO = ("puente: el driver de Playwright (node) murió con la llamada en vuelo; el siguiente "
               "TalosBrowser.start()/context() lanza otro")


class _Proxy:
    """Vista síncrona de un objeto de ``playwright.async_api``. Atributos propios (``ctx.talos_egress = ...``) se
    guardan en el proxy, que es único por objeto."""
    __slots__ = ("_p_obj", "_p_br", "__dict__", "__weakref__")

    def __init__(self, br: Puente, obj: Any) -> None:
        self._p_obj = obj
        self._p_br = br

    def __getattr__(self, nombre: str) -> Any:
        if nombre.startswith("__"):
            raise AttributeError(nombre)
        obj, br = self._p_obj, self._p_br
        tipo = _clasificar(type(obj), nombre)  # type: ignore[arg-type]
        if tipo == "metodo":
            return _Metodo(br, obj, nombre)
        if tipo == "prop":
            return br.wrap(br.call_local(getattr, obj, nombre))
        return br.wrap(getattr(obj, nombre))            # atributo de instancia (_impl_obj, _loop…): crudo

    def __enter__(self) -> Any:
        return self._p_br.wrap(self._p_br.call(self._p_obj.__aenter__))

    def __exit__(self, et, ev, tb) -> None:
        self._p_br.call(self._p_obj.__aexit__, et, ev, tb)

    def __eq__(self, otro: object) -> bool:
        return self is otro or (isinstance(otro, _Proxy) and otro._p_obj is self._p_obj)

    def __hash__(self) -> int:
        return id(self._p_obj)

    def __repr__(self) -> str:
        return f"<puente {self._p_obj!r}>"

    def __str__(self) -> str:
        return str(self._p_obj)


class _Metodo:
    __slots__ = ("_br", "_obj", "_nombre")

    def __init__(self, br: Puente, obj: Any, nombre: str) -> None:
        self._br, self._obj, self._nombre = br, obj, nombre

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        br = self._br
        a, k = br._preparar(self._nombre, args, kwargs)
        fn = getattr(self._obj, self._nombre)
        if br._puertas and self._nombre == "screenshot" and k.get("full_page"):   # solo hay puertas con 'shared'
            fn = br._con_puerta(self._obj, fn)
        if _es_corrutina(type(self._obj), self._nombre):
            return br.wrap(br.call(fn, *a, **k))
        return br.wrap(br.call_local(fn, *a, **k))

    def __repr__(self) -> str:
        return f"<puente método {self._nombre} de {self._obj!r}>"


class _EventoCM:
    """``with page.expect_X() as info`` sobre el ``AsyncEventContextManager``."""

    def __init__(self, br: Puente, acm: AsyncEventContextManager) -> None:
        self._br, self._acm = br, acm

    def __enter__(self) -> "_EventoInfo":
        return _EventoInfo(self._br, self._br.call(self._acm.__aenter__))

    def __exit__(self, et, ev, tb) -> None:
        self._br.call(self._acm.__aexit__, et, ev, tb)


class _EventoInfo:
    def __init__(self, br: Puente, info: AsyncEventInfo) -> None:
        self._br, self._info = br, info

    @property
    def value(self) -> Any:
        return self._br.wrap(self._br.call(lambda: self._info.value))

    def is_done(self) -> bool:
        return bool(self._br.call(self._info.is_done))


class _ChromiumPuente:
    def __init__(self, br: Puente, pw: "PlaywrightPuente") -> None:
        self._br, self._pw = br, pw

    def launch_persistent_context(self, user_data_dir: Any, **kw: Any) -> Any:
        return self._anotar(self._br.persistente(str(user_data_dir), **kw))

    def new_shared_context(self, launch: dict, context: dict, *, contexts_per_browser: int) -> Any:
        """``browser_model='shared'``: un contexto nuevo en un Chromium compartido (ver :meth:`Puente.compartido`).
        ``stop()`` cierra el contexto, no el Chromium (lo comparten otras identidades)."""
        return self._anotar(self._br.compartido(launch, context, por_navegador=contexts_per_browser))

    def _anotar(self, c: Any) -> Any:
        vivos = self._br._vivos
        # Sin retener los contextos ya cerrados (un TalosBrowser largo abre muchos): solo los que siguen vivos.
        self._pw._abiertos = [o for o in self._pw._abiertos
                              if not isinstance(o, _Proxy) or o._p_obj in vivos or not _es_contexto(o)]
        self._pw._abiertos.append(c)
        return c

    def launch(self, **kw: Any) -> Any:
        br = self._br
        br.asegurar_driver()
        _, k = br._preparar("launch", (), kw)
        b = br.wrap(br._llamar_entregando(lambda: br._apw.chromium.launch(**k), (), lambda x: x.close()))
        self._pw._abiertos.append(b)
        return b

    def __getattr__(self, nombre: str) -> Any:
        if nombre.startswith("__"):
            raise AttributeError(nombre)
        return getattr(self._br.wrap(self._br._apw).chromium, nombre)


def _es_contexto(o: "_Proxy") -> bool:
    return isinstance(o._p_obj, _AsyncContext)


class PlaywrightPuente:
    """Lo que ``TalosBrowser.start()`` guarda en ``_pw`` con ``browser_model='driver'``: la misma cara que
    ``sync_playwright().start()``, pero ``stop()`` cierra solo lo que abrió ESTA instancia, no el driver."""

    def __init__(self, br: Puente) -> None:
        self._br = br
        self._abiertos: list = []
        self.chromium = _ChromiumPuente(br, self)

    def stop(self) -> None:
        for o in reversed(self._abiertos):
            try:
                o.close()
            except Exception:  # noqa: BLE001 — ya cerrado (o driver muerto)
                pass
        self._abiertos.clear()

    def __enter__(self) -> "PlaywrightPuente":
        return self

    def __exit__(self, *e: Any) -> None:
        self.stop()

    def __getattr__(self, nombre: str) -> Any:
        if nombre.startswith("__"):
            raise AttributeError(nombre)
        return getattr(self._br.wrap(self._br._apw), nombre)


# ---- instancia del proceso ------------------------------------------------------------------------------------------
_GLOBAL: Optional[Puente] = None
_GLOBAL_PID: Optional[int] = None
_GLOBAL_LOCK = threading.Lock()
_ATEXIT_PUESTO = False


def get_bridge() -> Puente:
    """El puente de ESTE proceso (se crea la primera vez, o de nuevo tras :func:`shutdown_bridge` o un ``fork``)."""
    global _GLOBAL, _GLOBAL_PID, _ATEXIT_PUESTO
    with _GLOBAL_LOCK:
        if _GLOBAL is None or _GLOBAL._closed or _GLOBAL_PID != os.getpid():
            _GLOBAL = Puente()
            _GLOBAL_PID = os.getpid()
            if not _ATEXIT_PUESTO:
                atexit.register(shutdown_bridge)
                _ATEXIT_PUESTO = True
        return _GLOBAL


def bridge_if_running() -> Optional[Puente]:
    """El puente del proceso si ya existe y está abierto (no lo crea)."""
    br = _GLOBAL
    return br if br is not None and not br._closed and _GLOBAL_PID == os.getpid() else None


def shutdown_bridge() -> None:
    """Cierra el puente del proceso (contextos abiertos, driver y loop). Idempotente. Los ``TalosBrowser`` que lo
    usaban reciben ``Error('puente cerrado')``; el siguiente ``start()`` crea otro."""
    global _GLOBAL
    with _GLOBAL_LOCK:
        br, _GLOBAL = _GLOBAL, None
    if br is not None and _GLOBAL_PID == os.getpid():
        br.close()


def start_playwright() -> PlaywrightPuente:
    """Equivalente a ``sync_playwright().start()`` sobre el driver único del proceso (lo relanza si murió)."""
    br = get_bridge()
    br.asegurar_driver()
    return PlaywrightPuente(br)
