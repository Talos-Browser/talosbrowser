"""Puente síncrono sobre ``playwright.async_api``: UN hilo dueño corre el event loop (un driver node, un Chromium
por juego de opciones de lanzamiento y un contexto por identidad) y N hilos workers usan PROXIES síncronos.

PROTOTIPO de ``bench/``: no es API de Talos y nada de ``talos/`` lo importa. Ver ``docs/DISENO.md``.

Uso como sustituto de ``sync_playwright`` (lo que hace ``bench/puente_async_plugin.py`` para las pruebas)::

    import puente_async
    puente_async.instalar()          # talos.browser y playwright.sync_api pasan a usar el puente
    ...                              # TalosBrowser, RecipeRunner, ParallelBatch: sin cambios
    puente_async.cerrar_global()

Reglas del puente
-----------------
- **Toda** operación sobre un objeto de Playwright (método o propiedad) corre EN EL HILO DEL LOOP: el worker la manda
  con ``asyncio.run_coroutine_threadsafe`` y espera. Si devuelve un awaitable, se espera en el loop.
- Lo que vuelve se envuelve en proxy, y el mismo objeto da siempre el mismo proxy (``ctx.pages[0] is ctx.pages[0]``).
  Las listas y los dicts solo se recorren si traen objetos de Playwright, así que un ``evaluate`` grande no paga
  nada extra.
- ``with page.expect_popup() as info`` se traduce a ``async with``, e ``info.value`` se espera en el loop.
- Los **handlers** (``on``/``once``/``route``/``expose_*``/``add_locator_handler``) NUNCA corren en el hilo del loop,
  porque llamarían a proxies y eso es un deadlock. En el modo ``'dueno'`` (el de defecto), si el hilo que registró el
  handler está esperando una llamada del puente, el handler corre EN ESE HILO antes de que la llamada vuelva. Es el
  orden de la API sync, donde los handlers corren en el greenlet del dueño mientras este espera. Si el dueño no
  está esperando, el handler va a un executor. En el modo ``'executor'`` siempre va al executor (los de ``on`` y
  ``once`` en serie por handler, para no desordenar los eventos).
- Los **predicados** (``expect_*(predicate=)``, ``wait_for_url(callable)``, un url-matcher callable) la API async los
  quiere síncronos y los llama en el loop. Corren en el hilo del loop, pueden leer propiedades de proxies (se
  resuelven en línea), pero una llamada asíncrona desde ahí lanza ``RuntimeError`` en vez de colgar. Un predicado
  que BLOQUEA bloquea el loop entero: lo registra el monitor de lag (``stats['lag_max_ms']``).
- **Errores:** ``playwright._impl._errors`` es el mismo módulo en sync y en async, así que ``TimeoutError`` y
  ``Error`` llegan tal cual al worker.
- **Plazo de seguridad** opcional ``call_timeout_s``: si vence, se cancela la tarea en el loop y el worker recibe un
  ``TimeoutError`` de Playwright. El loop nunca espera a un worker.
- **Cierre:** ``close()`` cierra los navegadores y el driver y para el loop. Una llamada en vuelo recibe ``Error`` (no
  se queda colgada) y una nueva llamada recibe ``Error('puente cerrado')``.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import functools
import inspect
import json
import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from playwright._impl._async_base import AsyncBase, AsyncEventContextManager, AsyncEventInfo
from playwright._impl._errors import Error as PwError
from playwright._impl._errors import TimeoutError as PwTimeoutError

log = logging.getLogger("talos.bench.puente")

# Archivo donde el modelo compartido guarda el estado de una identidad (cookies + localStorage [+ IndexedDB]) dentro de
# la MISMA carpeta de perfil que usaría el modelo persistente (así ProfileLock sigue protegiendo el nombre).
ESTADO = "talos_storage_state.json"

# Opciones de launch_persistent_context que son del NAVEGADOR; el resto son del contexto. ``proxy`` va al contexto
# (Chromium admite proxy por contexto), así dos identidades con proxies distintos comparten el Chromium.
_LAUNCH_KEYS = frozenset({
    "executable_path", "channel", "args", "ignore_default_args", "handle_sigint", "handle_sigterm", "handle_sighup",
    "timeout", "env", "headless", "devtools", "downloads_path", "slow_mo", "traces_dir", "chromium_sandbox",
    "firefox_user_prefs"})

# método -> (posición, nombre kw, en_serie_en_modo_executor) del callable que es HANDLER (no predicado).
_HANDLER_POS = {
    "on": (1, "f", True), "once": (1, "f", True), "remove_listener": (1, "f", True),
    "route": (1, "handler", False), "unroute": (1, "handler", False), "route_web_socket": (1, "handler", False),
    "expose_function": (1, "callback", False), "expose_binding": (1, "callback", False),
    "add_locator_handler": (1, "handler", False),
}

_ESCALARES = (str, int, float, bool, bytes)
_DESPIERTA = object()   # ficha en la cola del hilo: «tu llamada (u otra) terminó, vuelve a mirar»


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


def _escribir_atomico(ruta: Path, texto: str) -> None:
    tmp = ruta.with_name(f"{ruta.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(texto, encoding="utf-8", newline="\n")
    os.replace(tmp, ruta)


class _Hilo:
    """Estado del puente para UN hilo que llama: su buzón (fichas de despertar y handlers que le tocan) y cuántas
    llamadas tiene en espera (>0 = puede correr handlers ya; las llamadas anidadas desde un handler suman)."""
    __slots__ = ("q", "depth", "lock", "ident")

    def __init__(self) -> None:
        self.q: "queue.SimpleQueue[Any]" = queue.SimpleQueue()
        self.depth = 0
        self.lock = threading.Lock()
        self.ident = threading.get_ident()


class Puente:
    """Un event loop en un hilo propio con UN ``async_playwright`` y proxies síncronos para los demás hilos.

    Args:
        call_timeout_s: plazo de seguridad por llamada (None = sin plazo propio; mandan los de Playwright).
        handlers: ``'dueno'`` (defecto) o ``'executor'`` (ver el docstring del módulo).
        handler_workers: hilos del executor de handlers.
        initial_page: ``launch_persistent_context`` emulado abre una pestaña como el persistente real.
        indexed_db: guardar también IndexedDB en el ``storage_state`` de la identidad (Playwright >= 1.51).
        keep_session_cookies: guardar también las cookies de sesión (el perfil persistente NO lo hace).
        modelo: ``'compartido'`` (un Chromium, un contexto por identidad con ``storage_state``) o ``'persistente'``
            (``launch_persistent_context`` real por identidad, todos sobre el driver único).
    """

    def __init__(self, *, call_timeout_s: Optional[float] = None, handlers: str = "dueno", handler_workers: int = 32,
                 initial_page: bool = True, indexed_db: bool = False, keep_session_cookies: bool = False,
                 lag_monitor: bool = True, modelo: str = "compartido") -> None:
        if handlers not in ("dueno", "executor"):
            raise ValueError("handlers debe ser 'dueno' o 'executor'")
        if modelo not in ("compartido", "persistente"):
            raise ValueError("modelo debe ser 'compartido' o 'persistente'")
        self.modelo = modelo
        self.call_timeout_s = call_timeout_s
        self.handlers = handlers
        self.initial_page = initial_page
        self.indexed_db = indexed_db
        self.keep_session_cookies = keep_session_cookies
        self._attr = f"_talos_puente_{id(self):x}"
        self._tls = threading.local()
        self._wrap_lock = threading.Lock()
        self._launch_lock = threading.Lock()
        self._browsers: dict = {}
        self._hpool = cf.ThreadPoolExecutor(handler_workers, thread_name_prefix="puente-handler")
        self._closed = False
        self.stats = {"llamadas": 0, "handlers_dueno": 0, "handlers_executor": 0, "lag_max_ms": 0.0,
                      "lag_mayor_100ms": 0, "lanzamientos": 0, "contextos": 0}
        self._lag = lag_monitor
        self._loop = asyncio.new_event_loop()
        self._loop_tid: Optional[int] = None
        listo = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(listo,), name="talos-puente-loop", daemon=True)
        self._thread.start()
        listo.wait()
        from playwright.async_api import async_playwright
        self._apw = self.call(lambda: async_playwright().start())

    # ---- loop ------------------------------------------------------------------------------------------------------
    def _run(self, listo: threading.Event) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop_tid = threading.get_ident()
        if self._lag:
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
        """Lag del loop: cuánto llega tarde un sleep de 50 ms. Un predicado o un callback que bloquea el loop sale aquí."""
        paso = 0.05
        while True:
            t0 = time.perf_counter()
            await asyncio.sleep(paso)
            lag = (time.perf_counter() - t0 - paso) * 1000.0
            if lag > self.stats["lag_max_ms"]:
                self.stats["lag_max_ms"] = lag
            if lag > 100:
                self.stats["lag_mayor_100ms"] += 1

    def _hilo(self) -> _Hilo:
        st = getattr(self._tls, "st", None)
        if st is None:
            st = self._tls.st = _Hilo()
        return st

    # ---- llamada cruzada -------------------------------------------------------------------------------------------
    def call(self, fn: Callable, *a: Any, **k: Any) -> Any:
        """Ejecuta ``fn(*a, **k)`` en el hilo del loop (y espera el awaitable que devuelva). Mientras espera, este hilo
        corre los handlers que le tocan (modo 'dueno')."""
        if self._closed:
            raise PwError("puente cerrado")
        if threading.get_ident() == self._loop_tid:
            r = fn(*a, **k)
            if inspect.isawaitable(r):
                if inspect.iscoroutine(r):
                    r.close()
                raise RuntimeError("puente: llamada asíncrona de Playwright desde el hilo del loop (predicado o callback "
                                   "que corre en el loop); esperarla ahí sería un deadlock")
            return r

        async def _go() -> Any:
            r = fn(*a, **k)
            if inspect.isawaitable(r):
                r = await r
            return r

        st = self._hilo()
        coro = _go()
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except RuntimeError as exc:                     # loop cerrado
            coro.close()
            raise PwError(f"puente cerrado: {exc}") from None
        self.stats["llamadas"] += 1
        with st.lock:
            st.depth += 1
        try:
            fut.add_done_callback(lambda _f: st.q.put(_DESPIERTA))
            return self._esperar(st, fut)
        finally:
            with st.lock:
                st.depth -= 1
                resto = self._drenar(st) if st.depth == 0 else []
            for item in resto:                          # handlers que llegaron justo al terminar: corren aquí, ya
                self._correr_handler(item)

    def _esperar(self, st: _Hilo, fut: "cf.Future[Any]") -> Any:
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
            raise PwError("puente: la llamada se canceló (puente cerrado)") from None

    @staticmethod
    def _drenar(st: _Hilo) -> list:
        items = []
        while True:
            try:
                it = st.q.get_nowait()
            except queue.Empty:
                return items
            if it is not _DESPIERTA:
                items.append(it)

    def _correr_handler(self, item) -> None:
        h, pa, fut = item
        try:
            r = h(*pa)
        except BaseException as exc:  # noqa: BLE001 — un handler que lanza no tumba al worker ni al loop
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
        if isinstance(v, _NavegadorVirtual):
            return v._b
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
                a.append(self._envolver_handler(v, pos[2]))
            else:
                a.append(self._desenvolver(v))
        k = {}
        for key, v in kwargs.items():
            if pos is not None and key == pos[1] and callable(v):
                k[key] = self._envolver_handler(v, pos[2])
            else:
                k[key] = self._desenvolver(v)
        return a, k

    def _envolver_predicado(self, fn: Callable) -> Callable:
        n = _n_args(fn)
        br = self

        def pred(*args: Any) -> Any:                    # corre en el hilo del loop
            pa = [br.wrap(x) for x in args]
            return fn(*(pa if n is None else pa[:n]))
        return pred

    def _envolver_handler(self, h: Callable, serie: bool) -> Callable:
        """Wrapper coroutine del handler ``h`` (cacheado sobre ``h`` por hilo, para que ``remove_listener``/``unroute``
        encuentren el mismo). Al dispararse: buzón del hilo dueño si está esperando, si no executor."""
        dueno = self._hilo()
        clave = f"{self._attr}_h{'s' if serie else 'p'}_{dueno.ident}"
        if inspect.ismethod(h):
            holder, nombre = h.__self__, f"{clave}_{h.__func__.__name__}"
        else:
            holder, nombre = h, clave
        w = getattr(holder, nombre, None)
        if w is not None:
            return w
        n = _n_args(h)
        br = self
        candado = asyncio.Lock() if serie else None     # 3.10+: se ata al loop en el primer uso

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
            if br.handlers == "dueno":
                fut = asyncio.get_running_loop().create_future()
                with dueno.lock:
                    encolado = dueno.depth > 0
                    if encolado:
                        dueno.q.put((h, pa, fut))
                if encolado:
                    br.stats["handlers_dueno"] += 1
                    return await fut
            br.stats["handlers_executor"] += 1
            loop = asyncio.get_running_loop()
            if candado is not None:
                async with candado:
                    return await loop.run_in_executor(br._hpool, _seguro, pa)
            return await loop.run_in_executor(br._hpool, _seguro, pa)

        try:
            setattr(holder, nombre, w)
        except (AttributeError, TypeError):             # objeto sin __dict__: remove_listener no hallará el mismo
            pass
        return w

    # ---- navegadores e identidades -----------------------------------------------------------------------------------
    def navegador(self, lanzar: dict) -> Any:
        """El ``Browser`` async compartido para estas opciones de lanzamiento (se lanza la primera vez o si murió)."""
        clave = json.dumps(lanzar, sort_keys=True, default=str)
        with self._launch_lock:
            b = self._browsers.get(clave)
            if b is not None and self.call(b.is_connected):
                return b
            b = self.call(lambda: self._apw.chromium.launch(**lanzar))
            self._browsers[clave] = b
            self.stats["lanzamientos"] += 1
            return b

    def contexto_identidad(self, user_data_dir: str, **kw: Any) -> "_ContextoIdentidad":
        """Emula ``launch_persistent_context(user_data_dir, **kw)`` con un contexto del Chromium compartido cuyo estado
        (cookies + localStorage [+ IndexedDB]) se carga de ``<user_data_dir>/ESTADO`` y se guarda al cerrar."""
        lanzar = {k: v for k, v in kw.items() if k in _LAUNCH_KEYS and v is not None}
        ctxkw = {k: self._desenvolver(v) for k, v in kw.items() if k not in _LAUNCH_KEYS}
        b = self.navegador(lanzar)
        udd = Path(user_data_dir)
        udd.mkdir(parents=True, exist_ok=True)
        estado = udd / ESTADO
        if estado.is_file():
            try:
                ctxkw["storage_state"] = json.loads(estado.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001 — estado ilegible: identidad en frío (como un perfil nuevo)
                log.warning("estado ilegible en %s (%s): contexto en frío", estado, type(exc).__name__)
        actx = self.call(b.new_context, **ctxkw)
        with self._wrap_lock:
            p = _ContextoIdentidad(self, actx, estado)
            setattr(actx, self._attr, p)
        self.stats["contextos"] += 1
        if self.initial_page:
            self.call(actx.new_page)
        return p

    def persistente(self, user_data_dir: str, **kw: Any) -> Any:
        """``launch_persistent_context`` REAL (un Chromium por perfil en disco) pero sobre el driver único del puente:
        ahorra los N-1 drivers node sin tocar el modelo de almacenamiento (perfil, SW, caché, lockfile)."""
        kw = {k: self._desenvolver(v) for k, v in kw.items()}
        actx = self.call(lambda: self._apw.chromium.launch_persistent_context(user_data_dir, **kw))
        self.stats["lanzamientos"] += 1
        self.stats["contextos"] += 1
        return self.wrap(actx)

    # ---- cierre ------------------------------------------------------------------------------------------------------
    def close(self, timeout: float = 30.0) -> None:
        if self._closed:
            return

        async def _apagar() -> None:
            t0 = time.perf_counter()
            for b in list(self._browsers.values()):
                try:
                    await asyncio.wait_for(b.close(), 15)
                except Exception as exc:  # noqa: BLE001
                    self.stats["cierre_error"] = f"browser.close: {type(exc).__name__}"
            t1 = time.perf_counter()
            try:
                await asyncio.wait_for(self._apw.stop(), 15)
            except Exception as exc:  # noqa: BLE001
                self.stats["cierre_error"] = f"playwright.stop: {type(exc).__name__}"
            self.stats["cierre_navegadores_s"] = t1 - t0
            self.stats["cierre_driver_s"] = time.perf_counter() - t1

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
        tipo = _clasificar(type(obj), nombre)
        if tipo == "metodo":
            return _Metodo(br, obj, nombre)
        if tipo == "prop":
            return br.wrap(br.call(getattr, obj, nombre))
        return br.wrap(getattr(obj, nombre))            # atributo de instancia (_impl_obj, _loop…): crudo

    def __enter__(self) -> Any:
        return self._p_br.wrap(self._p_br.call(self._p_obj.__aenter__))

    def __exit__(self, et, ev, tb) -> bool:
        self._p_br.call(self._p_obj.__aexit__, et, ev, tb)
        return False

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
        return br.wrap(br.call(getattr(self._obj, self._nombre), *a, **k))

    def __repr__(self) -> str:
        return f"<puente método {self._nombre} de {self._obj!r}>"


class _EventoCM:
    """``with page.expect_X() as info`` sobre el ``AsyncEventContextManager``."""

    def __init__(self, br: Puente, acm: AsyncEventContextManager) -> None:
        self._br, self._acm = br, acm

    def __enter__(self) -> "_EventoInfo":
        return _EventoInfo(self._br, self._br.call(self._acm.__aenter__))

    def __exit__(self, et, ev, tb) -> bool:
        self._br.call(self._acm.__aexit__, et, ev, tb)
        return False


class _EventoInfo:
    def __init__(self, br: Puente, info: AsyncEventInfo) -> None:
        self._br, self._info = br, info

    @property
    def value(self) -> Any:
        return self._br.wrap(self._br.call(lambda: self._info.value))

    def is_done(self) -> bool:
        return bool(self._br.call(self._info.is_done))


class _ContextoIdentidad(_Proxy):
    """Contexto de una identidad en el Chromium compartido: al cerrarse vuelca ``storage_state`` a su carpeta."""
    __slots__ = ("_estado", "_cerrado")

    def __init__(self, br: Puente, obj: Any, estado: Path) -> None:
        super().__init__(br, obj)
        self._estado = estado
        self._cerrado = False

    def guardar_estado(self) -> None:
        """Vuelca el estado. Paridad con el perfil persistente: Chromium NO guarda en disco las cookies de SESIÓN
        (sin ``expires``) al cerrar, y ``storage_state`` sí las exporta; se descartan salvo ``keep_session_cookies``
        (las de sesión las repone ``SessionCookieKeeper`` cuando ``Config.persist_session_cookies`` está encendido)."""
        br = self._p_br
        kw = {"indexed_db": True} if br.indexed_db else {}
        st = br.call(self._p_obj.storage_state, **kw)
        if not br.keep_session_cookies:
            st["cookies"] = [c for c in st.get("cookies", []) if c.get("expires", -1) not in (-1, None)]
        _escribir_atomico(self._estado, json.dumps(st))

    def close(self, **kw: Any) -> None:
        if not self._cerrado:
            self._cerrado = True
            try:
                self.guardar_estado()
            except Exception as exc:  # noqa: BLE001 — contexto muerto: queda el estado anterior (no se escribe vacío)
                log.debug("no se guardó el estado de %s (%s)", self._estado.parent.name, type(exc).__name__)
        self._p_br.call(self._p_obj.close, **kw)

    def __exit__(self, et, ev, tb) -> bool:
        self.close()
        return False


class _NavegadorVirtual:
    """Lo que devuelve ``chromium.launch()`` bajo el puente: una vista del Chromium compartido que solo cierra los
    contextos que abrió ella (cerrarla no tumba a las demás identidades)."""

    def __init__(self, br: Puente, lanzar: dict) -> None:
        self._br = br
        self._b = br.navegador(lanzar)
        self._ctxs: list = []

    def new_context(self, **kw: Any) -> Any:
        _, k = self._br._preparar("new_context", (), kw)
        c = self._br.wrap(self._br.call(self._b.new_context, **k))
        self._ctxs.append(c)
        return c

    def new_page(self, **kw: Any) -> Any:
        return self.new_context(**kw).new_page()

    @property
    def contexts(self) -> list:
        return list(self._ctxs)

    def is_connected(self) -> bool:
        return bool(self._br.call(self._b.is_connected))

    def close(self, **kw: Any) -> None:
        for c in self._ctxs:
            try:
                c.close()
            except Exception:  # noqa: BLE001
                pass
        self._ctxs.clear()

    def __enter__(self) -> "_NavegadorVirtual":
        return self

    def __exit__(self, *e: Any) -> bool:
        self.close()
        return False

    def __getattr__(self, nombre: str) -> Any:
        if nombre.startswith("__"):
            raise AttributeError(nombre)
        return getattr(self._br.wrap(self._b), nombre)


class _ChromiumPuente:
    def __init__(self, br: Puente, pw: "_PlaywrightPuente") -> None:
        self._br, self._pw = br, pw

    def launch(self, **kw: Any) -> _NavegadorVirtual:
        nv = _NavegadorVirtual(self._br, {k: v for k, v in kw.items() if v is not None})
        self._pw._abiertos.append(nv)
        return nv

    def launch_persistent_context(self, user_data_dir: Any, **kw: Any) -> Any:
        if self._br.modelo == "persistente":
            c = self._br.persistente(str(user_data_dir), **kw)
        else:
            c = self._br.contexto_identidad(str(user_data_dir), **kw)
        self._pw._abiertos.append(c)
        return c

    def __getattr__(self, nombre: str) -> Any:
        if nombre.startswith("__"):
            raise AttributeError(nombre)
        return getattr(self._br.wrap(self._br._apw).chromium, nombre)


class _PlaywrightPuente:
    """Lo que devuelve ``sync_playwright().start()``: ``stop()`` cierra lo que abrió ESTA instancia, no el driver."""

    def __init__(self, br: Puente) -> None:
        self._br = br
        self._abiertos: list = []
        self.chromium = _ChromiumPuente(br, self)

    def stop(self) -> None:
        for o in reversed(self._abiertos):
            try:
                o.close()
            except Exception:  # noqa: BLE001 — ya cerrado
                pass
        self._abiertos.clear()

    def __enter__(self) -> "_PlaywrightPuente":
        return self

    def __exit__(self, *e: Any) -> bool:
        self.stop()
        return False

    def __getattr__(self, nombre: str) -> Any:
        if nombre.startswith("__"):
            raise AttributeError(nombre)
        return getattr(self._br.wrap(self._br._apw), nombre)


class _SyncPlaywrightPuente:
    def __init__(self, br: Puente) -> None:
        self._br = br
        self._pw: Optional[_PlaywrightPuente] = None

    def start(self) -> _PlaywrightPuente:
        self._pw = _PlaywrightPuente(self._br)
        return self._pw

    def __enter__(self) -> _PlaywrightPuente:
        return self.start()

    def __exit__(self, *e: Any) -> bool:
        if self._pw is not None:
            self._pw.stop()
        return False


# ---- instancia global y parche ----------------------------------------------------------------------------------------
_GLOBAL: Optional[Puente] = None
_GLOBAL_LOCK = threading.Lock()


def puente_global(**kw: Any) -> Puente:
    """El puente del proceso (se crea la primera vez). Opciones por entorno: PUENTE_HANDLERS, PUENTE_TIMEOUT_S."""
    global _GLOBAL
    with _GLOBAL_LOCK:
        if _GLOBAL is None or _GLOBAL._closed:
            if not kw:
                kw = {"handlers": os.environ.get("PUENTE_HANDLERS", "dueno"),
                      "modelo": os.environ.get("PUENTE_MODELO", "compartido")}
                if os.environ.get("PUENTE_TIMEOUT_S"):
                    kw["call_timeout_s"] = float(os.environ["PUENTE_TIMEOUT_S"])
            _GLOBAL = Puente(**kw)
        return _GLOBAL


def cerrar_global() -> None:
    global _GLOBAL
    with _GLOBAL_LOCK:
        if _GLOBAL is not None:
            _GLOBAL.close()
            _GLOBAL = None


def sync_playwright() -> _SyncPlaywrightPuente:
    """Sustituto de ``playwright.sync_api.sync_playwright`` que va por el puente global."""
    return _SyncPlaywrightPuente(puente_global())


def instalar() -> tuple:
    """Parchea ``talos.browser.sync_playwright`` y ``playwright.sync_api.sync_playwright``. Devuelve los originales."""
    import playwright.sync_api as sa

    import talos.browser as tb
    orig = (sa.sync_playwright, tb.sync_playwright)
    sa.sync_playwright = sync_playwright
    tb.sync_playwright = sync_playwright
    return orig


def desinstalar(orig: tuple) -> None:
    import playwright.sync_api as sa

    import talos.browser as tb
    sa.sync_playwright, tb.sync_playwright = orig
