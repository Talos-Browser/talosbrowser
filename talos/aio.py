"""API ASYNC de Talos sobre un grupo de HILOS DEDICADOS (``await at.run_recipe(...)``, ``async for ... run_many``).

Problema que resuelve
---------------------
Un programa asyncio (un servidor, un orquestador) no puede llamar a ``Talos.run_recipe``/``read`` dentro del event
loop: son bloqueantes (Playwright **sync** + HTTP sync) y congelarían el loop segundos por consulta. Y no se pueden
pasar a ``asyncio.to_thread`` sin más: el executor por defecto reparte las llamadas entre hilos cualesquiera, y los
objetos de Playwright sync (browser/context/page y el greenlet del driver) están ATADOS al hilo que los creó.

Diseño
------
- **Un grupo de N hilos dedicados**, cada uno dueño de SU :class:`~talos.talos.Talos` (fábrica ``make_talos``, como
  :class:`talos.concurrent.ParallelBatch`) y de SU perfil en disco. Los hilos nacen perezosamente (no más hilos que
  trabajos en vuelo) y viven hasta :meth:`AsyncTalos.aclose`.
- **Ningún objeto de Playwright cruza de hilo.** A un hilo solo entran datos (receta, consulta, kwargs) y solo salen
  resultados (``RunResult``/``ReadResult``: datos, rutas de evidencia y textos). Un fallo de un ítem vuelve como
  resultado ``ok=False`` con el texto del error (como ``ParallelBatch``), nunca como una excepción con su traceback
  (cuyos frames retienen la ``page`` del hilo). En :meth:`AsyncTalos.call` la excepción del llamable sí sube, pero sin
  traceback (ver :func:`_sin_traceback`).
- **Perfiles**: el hilo 0 usa la identidad base; el hilo n usa el clon ``<identidad>#w<n>``. Es la MISMA función de
  ``ParallelBatch`` (:meth:`ParallelBatch._worker_identity`), aplicada por trabajo: ``run_recipe`` toma la identidad
  de ``identity=`` o de la receta; ``read`` la de ``identity=`` (``"default"`` por defecto, la de ``reader.read``).
  Así dos hilos nunca abren el mismo user-data-dir (Chromium lo prohíbe y la limpieza de candados de ``browser.py``
  borraría el del navegador vivo del otro). LÍMITE (el mismo de ``ParallelBatch``): dos instancias (o una y un
  ``ParallelBatch``) con la misma identidad a la vez en un proceso eligen los mismos clones; el candado del perfil
  (``ProfileInUseError``) lo frena, pero no lo evita: use una instancia por identidad.
- **Estado compartido** igual que en ``ParallelBatch``: un solo limitador de ritmo (``make_rate_limiter``) para todos
  los hilos de la instancia, de modo que el espaciado por dominio se cuenta globalmente; el registro de evidencia
  serializa ``append`` con un candado por archivo entre las instancias de ``EvidenceLedger`` de cada Talos; la
  :class:`~talos.account.SessionHost` se comparte entre hilos como siempre (úsela dentro de :meth:`AsyncTalos.call`,
  NUNCA en el loop: ``lease``/``ensure_login`` bloquean).

Cancelación y cierre (lo que se garantiza)
-------------------------------------------
- Cancelar la tarea que espera un ítem **que todavía no empezó** lo retira: ese ítem no corre nunca (importa en
  una receta de escritura: no se envía nada).
- Un ítem **en vuelo** NO se interrumpe desde fuera (tocar la ``page`` desde otro hilo rompe Playwright): termina y
  su resultado se descarta. Su duración la acota el tope de la receta, ``item_budget_s`` (el watchdog del runner
  mata SU Chromium al vencer); ``AsyncTalos(item_budget_s=...)`` lo pone por defecto a cada ``run_recipe``.
- :meth:`AsyncTalos.aclose` (idempotente; también ``async with``): retira lo que no empezó, deja terminar lo que
  está en vuelo, y cada hilo, al salir, cierra SUS clientes HTTP (``talos.http.close_pool``) y SU driver compartido
  de ``Config.reuse_driver`` (``shutdown_shared_driver``, que es por hilo). Cada ``run_recipe``/``read`` cierra su
  Chromium al terminar, así que tras ``aclose`` no queda ni hilo ni proceso de Talos vivo. Excepción: con
  ``Config(browser_model="driver")`` el ``node`` y los hilos de ``talos.puente`` son de TODO el proceso y siguen
  hasta :func:`talos.puente.shutdown_bridge` o la salida (sin ningún Chromium).
- Sin ``aclose`` (instancia olvidada, loop cerrado, proceso saliendo): al recolectar la instancia, o al terminar el
  hilo principal (``threading._register_atexit``, el gancho de ``concurrent.futures``), se retira lo pendiente y se
  despide a los hilos; terminan su ítem en vuelo y salen. Los hilos no esperan nada del loop: entregan el resultado
  en un ``concurrent.futures.Future`` y, si el loop ya cerró, se descarta. Sin ese gancho (otro intérprete) los
  hilos son ``daemon``.

Uso
---
    from talos import Talos
    from talos.aio import AsyncTalos

    async with AsyncTalos(lambda: Talos(config=cfg), max_workers=4, item_budget_s=120) as at:
        r = await at.run_recipe(receta, "c1", params={"cedula": "c1"})
        async for r in at.run_many(receta, ["c2", "c3"], params_for=lambda q: {"cedula": q}):
            print(r.query, r.ok)                     # en el orden de entrada
        rr = await at.read("https://example.com")
        n = await at.call(lambda w: w.talos.config.storage_dir)   # cualquier cosa bloqueante, en un hilo del grupo
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import contextvars
import itertools
import logging
import queue
import threading
import time
import weakref
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Iterable, List, Optional

from .http import MAX_BODY_BYTES as _MAX_BODY_BYTES
from .runner import RunResult

if TYPE_CHECKING:  # solo type hints (sin ciclo en runtime)
    from .reader import ReadResult
    from .recipe import Recipe
    from .talos import Talos

log = logging.getLogger("talos.aio")

_FIN = None   # centinela de la cola: el hilo que lo saca sale


def _sin_traceback(exc: BaseException) -> BaseException:
    """Quita el traceback de ``exc`` y de su cadena (``__cause__``/``__context__``): sus frames retienen los locales
    del hilo del grupo (una ``page`` de Playwright, p. ej.) y no deben viajar al hilo del loop."""
    vistos = set()
    e: Optional[BaseException] = exc
    while e is not None and id(e) not in vistos:
        vistos.add(id(e))
        e.__traceback__ = None
        e = e.__cause__ or e.__context__
    return exc


class Worker:
    """Lo que un trabajo ve de SU hilo del grupo. Vive y se usa solo dentro de ese hilo.

    * ``index``: 0..N-1, estable durante la vida del hilo.
    * ``talos``: el Talos de este hilo (se construye la primera vez, con ``make_talos``, dentro del hilo).
    * ``identity(base)``: la identidad aislada de este hilo para ``base`` (``base`` en el hilo 0, ``base#w<n>`` en
      los demás; ver :meth:`talos.concurrent.ParallelBatch._worker_identity`)."""

    def __init__(self, grupo: "_Grupo", index: int):
        self._grupo = grupo
        self.index = index
        self._talos: Optional["Talos"] = None

    @property
    def talos(self) -> "Talos":
        if self._talos is None:
            t = self._grupo.make_talos()
            self._grupo.compartir_limitador(t)
            self._talos = t
        return self._talos

    def identity(self, base: Optional[str]) -> Optional[str]:
        """Identidad que este hilo debe usar para ``base``; ``None`` = sin cambio (hilo 0 o Talos sin
        ``storage_dir``: no hay perfil en disco que aislar)."""
        from .concurrent import ParallelBatch
        return ParallelBatch._worker_identity(self.talos, SimpleNamespace(identity=base), self.index)


def _cerrar_recursos_del_hilo() -> None:
    """Lo que es POR HILO y no se cierra solo: clientes HTTP (``threading.local`` de ``talos.http``) y el driver
    compartido de ``Config.reuse_driver`` (``threading.local`` de ``talos.browser``). Corre EN el hilo que muere."""
    try:
        from . import http as _http
        _http.close_pool()
    except Exception:  # noqa: BLE001 — cierre best-effort
        log.debug("close_pool falló al cerrar un hilo del grupo", exc_info=True)
    try:
        from .browser import shutdown_shared_driver
        shutdown_shared_driver()
    except Exception:  # noqa: BLE001
        log.debug("shutdown_shared_driver falló al cerrar un hilo del grupo", exc_info=True)


def _bucle(grupo: "_Grupo", index: int, fin: cf.Future) -> None:
    """Cuerpo de un hilo del grupo: toma trabajos de la cola hasta el centinela. Nunca deja escapar una excepción
    (un hilo muerto dejaría colgados los trabajos que esperan en la cola)."""
    w = Worker(grupo, index)
    try:
        while True:
            item = grupo.cola.get()
            if item is _FIN:
                break
            fut, fn = item
            res = err = None
            libre = False
            try:
                if fut.set_running_or_notify_cancel():    # False: se canceló antes de empezar → no corre nunca
                    try:
                        res = fn(w)
                    except BaseException as exc:  # noqa: BLE001 — se entrega al que espera, sin traceback
                        err = _sin_traceback(exc)
                    # Ocioso ANTES de entregar: quien espera puede mandar el siguiente trabajo en cuanto lo recibe y
                    # debe ver este hilo libre (si no, lanzaría otro hilo para un trabajo que este toma enseguida).
                    grupo.libre.release()
                    libre = True
                    if err is None:
                        fut.set_result(res)
                    else:
                        fut.set_exception(err)
            except Exception:  # noqa: BLE001 — p. ej. InvalidStateError: jamás tumbar el hilo
                log.warning("hilo %d del grupo: no se pudo entregar un resultado", index, exc_info=True)
            finally:
                if not libre:
                    grupo.libre.release()
                item = fut = fn = res = err = None        # no retener el último resultado hasta el próximo trabajo
    finally:
        w._talos = None
        _cerrar_recursos_del_hilo()
        try:
            fin.set_result(None)
        except Exception:  # noqa: BLE001 — ya resuelto/cancelado
            pass


class _Grupo:
    """Estado que comparten los hilos. No referencia a :class:`AsyncTalos` (así la instancia se puede recolectar y
    su finalizador despide a los hilos)."""

    def __init__(self, make_talos: Callable[[], "Talos"], max_workers: int, prefijo: str):
        self.make_talos = make_talos
        self.max_workers = max_workers
        self.prefijo = prefijo
        self.cola: "queue.SimpleQueue[Any]" = queue.SimpleQueue()
        # RLock: el finalizador (``apagar``) lo puede disparar el GC en cualquier hilo y en cualquier asignación,
        # incluso con ``mu`` tomado por ese mismo hilo; con un Lock simple eso sería un deadlock.
        self.mu = threading.RLock()
        self.libre = threading.Semaphore(0)      # hilos ociosos (como ThreadPoolExecutor._idle_semaphore)
        self.hilos: List[threading.Thread] = []
        self.fines: List[cf.Future] = []
        self.pendientes: "set[cf.Future]" = set()
        self.cerrado = False
        self._lim: Any = None
        self._lim_mu = threading.Lock()

    # -- limitador compartido (mismo criterio que ParallelBatch) --------------------------------------------------
    def compartir_limitador(self, talos: Any) -> None:
        try:
            from .throttle import make_rate_limiter
            with self._lim_mu:
                if self._lim is None:
                    self._lim = make_rate_limiter(getattr(talos, "config", None))  # type: ignore[arg-type]
            talos._rate_limiter = self._lim
        except Exception:  # noqa: BLE001 — si no se puede compartir, cada Talos usa el suyo (como ParallelBatch)
            log.warning("no se pudo compartir el limitador de ritmo entre hilos", exc_info=True)

    # -- envío ------------------------------------------------------------------------------------------------------
    def _olvidar(self, fut: cf.Future) -> None:
        with self.mu:
            self.pendientes.discard(fut)

    def enviar(self, fn: Callable[[Worker], Any]) -> cf.Future:
        fut: cf.Future = cf.Future()
        with self.mu:
            if self.cerrado:
                raise RuntimeError("AsyncTalos cerrado: no admite trabajos nuevos")
            self.pendientes.add(fut)
            self.cola.put((fut, fn))
            self._ajustar()
        fut.add_done_callback(self._olvidar)     # fuera de mu: si ya terminó, el callback corre aquí mismo
        return fut

    def _ajustar(self) -> None:
        """Bajo ``mu``. Si hay un hilo ocioso, él toma el trabajo; si no, se lanza otro hasta ``max_workers``."""
        if self.libre.acquire(blocking=False):
            return
        if len(self.hilos) >= self.max_workers:
            return
        _asegurar_gancho_de_salida()
        index = len(self.hilos)
        fin: cf.Future = cf.Future()
        h = threading.Thread(target=_bucle, args=(self, index, fin), name=f"{self.prefijo}-{index}",
                             daemon=not _GANCHO["ok"])
        self.hilos.append(h)
        self.fines.append(fin)
        _VIVOS.add(self)
        h.start()

    # -- cierre -----------------------------------------------------------------------------------------------------
    def apagar(self, cancelar: bool = True) -> List[cf.Future]:
        """Idempotente y sin bloquear: no admite más trabajos, retira (si ``cancelar``) los que no empezaron y manda
        un centinela por hilo. Devuelve los futuros de fin de cada hilo."""
        with self.mu:
            primera = not self.cerrado
            self.cerrado = True
            pend = list(self.pendientes)
            fines = list(self.fines)
            n = len(self.hilos)
        if cancelar:
            for f in pend:
                f.cancel()                            # solo cancela lo PENDIENTE; lo que corre sigue
        if primera:
            for _ in range(n):
                self.cola.put(_FIN)
        return fines


# Grupos vivos, para despedirlos al terminar el hilo principal sin que el intérprete espere para siempre.
_VIVOS: "weakref.WeakSet[_Grupo]" = weakref.WeakSet()
_GANCHO = {"puesto": False, "ok": False}
_GANCHO_MU = threading.Lock()


def _al_salir() -> None:
    for g in list(_VIVOS):
        try:
            g.apagar(cancelar=True)
        except Exception:  # noqa: BLE001
            pass


def _asegurar_gancho_de_salida() -> None:
    """``threading._register_atexit`` corre ANTES de que el intérprete espere a los hilos no-daemon (lo usa
    ``concurrent.futures``); ``atexit`` corre después y llegaría tarde. Si no está o ya no se puede registrar, los
    hilos nacen ``daemon``."""
    with _GANCHO_MU:
        if _GANCHO["puesto"]:
            return
        _GANCHO["puesto"] = True
        reg = getattr(threading, "_register_atexit", None)
        if reg is None:
            return
        try:
            reg(_al_salir)
            _GANCHO["ok"] = True
        except Exception:  # noqa: BLE001 — RuntimeError: el intérprete ya está cerrando
            pass


def _resultado_fallido(recipe: Any, query: Any, error: str, motivo: str) -> RunResult:
    return RunResult(getattr(recipe, "name", "") or "", query, ok=False, error=error, meta={"batch_error": motivo})


def _trabajo_receta(recipe: Any, query: Any, kw: dict, params_for: Optional[Callable] = None,
                    item_budget_s: Optional[float] = None) -> Callable[[Worker], RunResult]:
    """Trabajo de UNA consulta con aislamiento total (nunca lanza): mismo contrato que ``ParallelBatch._trabajo``."""
    def fn(w: Worker) -> RunResult:
        call_kw = dict(kw)
        if params_for is not None:
            try:
                call_kw["params"] = params_for(query)
            except Exception as exc:  # noqa: BLE001
                return _resultado_fallido(recipe, query, f"params_for lanzó: {type(exc).__name__}: {exc}",
                                          "params_for")
        if item_budget_s is not None:
            call_kw.setdefault("item_budget_s", item_budget_s)
        try:
            talos = w.talos
            base = call_kw.get("identity") or getattr(recipe, "identity", None)
            propia = w.identity(base)
            if propia is not None:
                call_kw["identity"] = propia          # el perfil del hilo manda (como en ParallelBatch)
            res = talos.run_recipe(recipe, query, **call_kw)
        except Exception as exc:  # noqa: BLE001 — incluye el fallo al CONSTRUIR el Talos del hilo
            return _resultado_fallido(recipe, query, f"{type(exc).__name__}: {exc}", "run_recipe")
        if res is None:                               # RN-02: nada que reportar no es un éxito
            return _resultado_fallido(recipe, query, "run_recipe devolvió None (nada que reportar)", "none_result")
        return res
    return fn


def _trabajo_lectura(url: str, kw: dict) -> Callable[[Worker], "ReadResult"]:
    def fn(w: Worker) -> "ReadResult":
        from .reader import ReadResult
        call_kw = dict(kw)
        try:
            talos = w.talos
            propia = w.identity(call_kw.get("identity", "default"))
            if propia is not None:
                call_kw["identity"] = propia
            return talos.read(url, **call_kw)
        except Exception as exc:  # noqa: BLE001
            return ReadResult(url=url, final_url=url, ok=False, error=f"{type(exc).__name__}: {exc}",
                              meta={"batch_error": "read"})
    return fn


class AsyncTalos:
    """Fachada async de Talos sobre ``max_workers`` hilos dedicados (ver el módulo).

    Args:
        make_talos: callable SIN argumentos que devuelve un Talos NUEVO. Se llama una vez por hilo, dentro del hilo.
        max_workers: tope de hilos (= de navegadores simultáneos). Por defecto 4.
        item_budget_s: tope por ítem que se pasa a cada ``run_recipe`` que no traiga el suyo (watchdog del runner).
            ``None`` (por defecto) = el comportamiento de ``run_recipe`` sin tope.
    """

    def __init__(self, make_talos: Callable[[], "Talos"], *, max_workers: int = 4,
                 item_budget_s: Optional[float] = None, thread_name_prefix: str = "talos-aio"):
        if not callable(make_talos):
            raise TypeError("make_talos debe ser un callable que cree un Talos NUEVO por hilo")
        if int(max_workers) < 1:
            raise ValueError("max_workers debe ser >= 1")
        self.max_workers = int(max_workers)
        self.item_budget_s = item_budget_s
        self._grupo = _Grupo(make_talos, self.max_workers, thread_name_prefix)
        # Instancia olvidada sin aclose → al recolectarla se despide a los hilos (sin esperar: puede ser el GC).
        self._fin = weakref.finalize(self, self._grupo.apagar, True)

    # -- inspección -------------------------------------------------------------------------------------------------
    @property
    def threads(self) -> tuple:
        """Hilos que el grupo llegó a lanzar (vivos o ya terminados)."""
        with self._grupo.mu:
            return tuple(self._grupo.hilos)

    @property
    def closed(self) -> bool:
        return self._grupo.cerrado

    # -- trabajo ----------------------------------------------------------------------------------------------------
    async def _esperar(self, fut: cf.Future) -> Any:
        # wrap_future: si la tarea se cancela, intenta ``fut.cancel()`` (éxito solo si no empezó).
        return await asyncio.wrap_future(fut)

    async def run_recipe(self, recipe: "Recipe", query: str = "", **kw) -> RunResult:
        """``Talos.run_recipe(recipe, query, **kw)`` en un hilo del grupo, con el perfil de ese hilo. Un fallo del
        ítem vuelve como ``RunResult(ok=False, meta={"batch_error": ...})``, como en ``ParallelBatch``."""
        return await self._esperar(self._grupo.enviar(
            _trabajo_receta(recipe, query, kw, item_budget_s=self.item_budget_s)))

    async def read(self, url: str, **kw) -> "ReadResult":
        """``Talos.read(url, **kw)`` en un hilo del grupo, con el perfil de ese hilo (identidad ``"default"`` o la
        de ``identity=``). Un fallo vuelve como ``ReadResult(ok=False, meta={"batch_error": "read"})``."""
        return await self._esperar(self._grupo.enviar(_trabajo_lectura(url, kw)))

    async def call(self, fn: Callable[..., Any], *args, **kwargs) -> Any:
        """Corre ``fn(worker, *args, **kwargs)`` en un hilo del grupo (``worker``: :class:`Worker`, con ``.talos``,
        ``.index`` e ``.identity(base)``). Para lo bloqueante que no es ``run_recipe``/``read``: ``SessionHost``,
        ``download``, un ``TalosBrowser`` propio. Lo que ``fn`` devuelve sale del hilo: que no sea un objeto de
        Playwright. Si ``fn`` lanza, la excepción sube aquí sin traceback."""
        return await self._esperar(self._grupo.enviar(lambda w: fn(w, *args, **kwargs)))

    async def run_many(self, recipe: "Recipe", queries, *, params_for: Optional[Callable[[Any], Optional[dict]]] = None,
                       **kw) -> AsyncIterator[RunResult]:
        """Un ``RunResult`` por consulta, EN EL ORDEN DE ENTRADA, a medida que se pueden entregar. Un ítem que falla
        no corta el resto (``ok=False``). ``params_for(query)`` se evalúa en el hilo; si lanza, solo ESE ítem falla.

        Si el consumidor deja de iterar (``break``) o su tarea se cancela, lo que no empezó se retira; para que
        ocurra en el acto y no al recolectar el generador, itere con ``contextlib.aclosing(at.run_many(...))``."""
        queries = list(queries)
        futs: List[cf.Future] = []
        try:
            for q in queries:
                futs.append(self._grupo.enviar(
                    _trabajo_receta(recipe, q, kw, params_for=params_for, item_budget_s=self.item_budget_s)))
            for f in futs:
                yield await asyncio.wrap_future(f)
        finally:
            for f in futs:
                f.cancel()                            # no-op en lo que ya corrió o corre

    # -- cierre -----------------------------------------------------------------------------------------------------
    async def aclose(self, *, cancel_pending: bool = True) -> None:
        """Cierra el grupo (idempotente). ``cancel_pending=True`` retira lo que no empezó; lo que está en vuelo
        termina (acotado por ``item_budget_s``). Vuelve cuando cada hilo cerró sus recursos y salió. Cancelar esta
        espera no deja nada a medias: los hilos ya recibieron la orden y salen solos."""
        fines = self._grupo.apagar(cancel_pending)
        for f in fines:
            await asyncio.shield(asyncio.wrap_future(f))
        self._unir(timeout=1.0)

    def close(self, *, cancel_pending: bool = True, timeout: Optional[float] = None) -> bool:
        """Versión sync de :meth:`aclose` (para código sin loop). Devuelve True si todos los hilos salieron dentro
        de ``timeout``."""
        fines = self._grupo.apagar(cancel_pending)
        cf.wait(fines, timeout=timeout)
        return self._unir(timeout=1.0 if timeout is None else max(0.0, timeout))

    def _unir(self, timeout: float) -> bool:
        vivos = False
        for h in self.threads:
            if h is not threading.current_thread():
                h.join(timeout)                       # tras su futuro de fin, el hilo ya solo está volviendo
            vivos = vivos or h.is_alive()
        return not vivos

    async def __aenter__(self) -> "AsyncTalos":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()


# ==== HTTP async nativo: make_async_fetcher ==========================================================================
# La E/S va por ``curl_cffi.AsyncSession`` en el loop (sin hilos). Las redirecciones, las cookies con ámbito de la
# ``TalosSession``, el autoenvío SSO y el reintento de GET son EXACTAMENTE los de la versión sync: se reusan
# ``httpflow.send`` y ``http._con_reintento`` tal cual, corriéndolos en un greenlet (dependencia de Playwright) cuyo
# salto, en vez de bloquear, cede al loop la corrutina de curl y recibe la respuesta (el patrón de SQLAlchemy async).
# Así no hay una segunda copia del bucle de redirecciones que pueda divergir.
#
# ``TalosSession`` entre tareas del MISMO loop: segura. Sus métodos son síncronos y cortos (con su RLock) y el
# greenlet solo cede el control DENTRO del salto, nunca con el candado tomado; entre hilos la protege el RLock como
# siempre. Dos tareas que comparten sesión ven el mismo orden que dos hilos: la última cookie que llega gana.

_APOOL: "weakref.WeakKeyDictionary[Any, dict]" = weakref.WeakKeyDictionary()   # loop → {proxy: AsyncSession}
_APOOL_MU = threading.Lock()
_GREENLET: dict = {}
# Guarda SSRF: las opciones que fijan la IP revisada del salto en curso (CURLOPT_RESOLVE y, por proxy, CONNECT_TO),
# POR TAREA (cada Task de asyncio tiene su contexto). La lee la ``curl_options`` de :func:`_clase_sesion_guardada`;
# nunca es un atributo de la sesión compartida.
_RESOLVE_TAREA: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar("talos_aio_resolve", default=None)


def _clase_hijo():
    """Subclase de greenlet que marca los greenlets de Talos (perezosa: greenlet viene con Playwright)."""
    c = _GREENLET.get("hijo")
    if c is None:
        import greenlet

        class _Hijo(greenlet.greenlet):
            pass
        c = _GREENLET["hijo"] = _Hijo
    return c


def _ceder(aw):
    """Desde el greenlet hijo: entrega ``aw`` al padre (la corrutina del loop), que lo espera y devuelve el valor."""
    import greenlet
    g = greenlet.getcurrent()
    if not isinstance(g, _clase_hijo()):
        if hasattr(aw, "close"):
            aw.close()
        raise RuntimeError("salto async fuera de make_async_fetcher")
    return g.parent.switch(aw)


def _dormir_en_loop(segundos: float) -> None:
    """La espera del alto (:mod:`talos.hostgate`) desde el greenlet: cede ``asyncio.sleep`` al loop, no lo bloquea."""
    import greenlet
    if isinstance(greenlet.getcurrent(), _clase_hijo()):
        _ceder(asyncio.sleep(segundos))
    else:                                         # el contexto llegó a otro hilo/greenlet: ahí sí se puede dormir
        time.sleep(segundos)


def _io_en_hilo(fn: Callable[[], Any]) -> Any:
    """La E/S del archivo compartido del alto (:mod:`talos.hostgate`, ``shared_file``) desde el greenlet: va a un hilo
    y el loop sigue libre (el bloqueo del SO puede esperar hasta ~5 s)."""
    import greenlet
    if not isinstance(greenlet.getcurrent(), _clase_hijo()):     # otro hilo/greenlet: ahí se puede bloquear
        return fn()
    ctx = contextvars.copy_context()
    return _ceder(asyncio.get_running_loop().run_in_executor(None, ctx.run, fn))


_N_PETICION = itertools.count(1)
_N_MU = threading.Lock()


async def _en_greenlet(fn: Callable, *args, **kw) -> Any:
    """Corre ``fn`` (sync) en un greenlet; cada ``_ceder(aw)`` que haga se espera aquí, en el loop. Una excepción del
    ``await`` (también la cancelación) se lanza dentro del greenlet, en el punto del salto.

    El greenlet corre en una COPIA del contexto de la tarea que llama (como una ``Task``): sin ella arrancaba vacío y
    no veía ``hostgate.use``/``Config.host_gate`` ni ``Config.otel`` de quien llama (la vía async no obedecía el alto
    que la sync sí). En esa copia va además cómo espera el alto aquí (:func:`_dormir_en_loop`) y un dueño de la prueba
    del *half-open* propio de ESTA petición (las tareas del loop comparten hilo)."""
    import sys
    from . import hostgate as _hostgate
    hijo = _clase_hijo()(fn)
    ctx = contextvars.copy_context()
    with _N_MU:
        n = next(_N_PETICION)
    ctx.run(_hostgate._espera_async.set, (_dormir_en_loop, f"{_hostgate._yo()}:a{n}"))
    ctx.run(_hostgate._io_async.set, _io_en_hilo)
    hijo.gr_context = ctx
    pendiente = hijo.switch(*args, **kw)
    while not hijo.dead:
        try:
            valor = await pendiente
        except BaseException:  # noqa: BLE001 — incluye CancelledError: viaja al salto y sube por send
            pendiente = hijo.throw(*sys.exc_info())
        else:
            pendiente = hijo.switch(valor)
    return pendiente


def _clase_sesion_guardada():
    """Subclase de ``AsyncSession`` para la guarda SSRF cuya ``curl_options`` se lee POR TAREA (perezosa).

    curl_cffi lee ``self.curl_options`` al armar cada petición, justo DESPUÉS de ``await pool.get()``. Con la opción
    en la sesión compartida, una corrutina que espera turno (pool agotado: más de ``max_clients`` a la vez) leería la
    que puso OTRA: la petición a X saldría con la entrada RESOLVE de Y, es decir sin la suya, y curl resolvería X por su
    cuenta (rebinding abierto). Aquí la entrada viene de ``_RESOLVE_TAREA``, que es de la tarea que pide."""
    c = _GREENLET.get("sesion_guardada")
    if c is None:
        from curl_cffi.const import CurlOpt
        from curl_cffi.requests import AsyncSession

        class _AsyncSessionGuardada(AsyncSession):
            @property
            def curl_options(self):
                opts = dict(self.__dict__.get("_talos_opts") or {})
                for op in (CurlOpt.RESOLVE, CurlOpt.CONNECT_TO, CurlOpt.HTTPPROXYTUNNEL):
                    opts.pop(op, None)
                fija = _RESOLVE_TAREA.get()
                if fija:                          # RESOLVE y, por un proxy que resuelve, CONNECT_TO (http._opciones_fijar)
                    opts.update(fija)
                return opts

            @curl_options.setter
            def curl_options(self, valor):
                self.__dict__["_talos_opts"] = dict(valor or {})
        c = _GREENLET["sesion_guardada"] = _AsyncSessionGuardada
    return c


def _curl_async_session(proxy: Optional[str], max_clients: int, guard: bool = False, py: bool = False,
                        exentos: Iterable[str] = ()):
    """``AsyncSession`` de curl_cffi para ESTE loop y este proxy (keep-alive, impersonate Chrome). Como en la sync, su
    jar no es la sesión: ``discard_cookies`` y se limpia en cada obtención. La guarda usa SU sesión (como en la sync):
    la de siempre no hereda ninguna IP fijada ni la caché de DNS con esas entradas. ``py``: sesión aparte con la
    decodificación de ``Content-Encoding`` de libcurl apagada (la hace Python, ver :func:`talos.http._Cadena`); la
    opción va en la sesión, no por petición, porque la comparten las tareas del loop."""
    from curl_cffi.requests import AsyncSession
    loop = asyncio.get_running_loop()
    clave = ("py|" if py else "") + ("guard|" if guard else "") + (proxy or "")
    clave += "".join("\n" + h for h in sorted(exentos))      # cada juego de exentos, su sesión (como en la sync)
    with _APOOL_MU:                               # varios loops en varios hilos comparten el diccionario
        cache = _APOOL.get(loop)
        if cache is None:
            cache = _APOOL[loop] = {}
            _vigilar_cierre(loop)
        sess = cache.get(clave)
        if sess is None:
            clase = _clase_sesion_guardada() if guard else AsyncSession
            if py:
                from curl_cffi.const import CurlOpt
                sess = clase(impersonate="chrome", max_clients=max_clients,
                             curl_options={CurlOpt.HTTP_CONTENT_DECODING: 0})
            else:
                sess = clase(impersonate="chrome", max_clients=max_clients)
            if proxy:
                sess.proxies = {"http": proxy, "https": proxy}
            cache[clave] = sess
    try:
        sess.cookies.clear()
    except Exception as _exc:  # noqa: BLE001
        log.warning("no se pudieron limpiar las cookies de la sesión curl async (%s)", type(_exc).__name__)
    return sess


def _salto_curl_async(proxy: Optional[str], max_clients: int, guard: Any = None,
                      any_scheme: bool = False, max_body: Optional[int] = None, strict: bool = False) -> Callable:
    """El salto con la firma sync de ``httpflow.send`` (``one(method, url, headers, body, timeout)``) cuya E/S es
    ``await AsyncSession.request`` cedida al loop. ``timeout`` es el tope TOTAL del salto, como en la sync.

    Con ``guard`` (:class:`~talos.netguard.NetGuard`) el salto se revisa (el DNS va a un hilo: no bloquea el loop) y
    conecta a la IP revisada con opciones de ESTA tarea (ver :func:`_clase_sesion_guardada`): RESOLVE sin proxy (o
    con ``socks5``/``socks4``) y, por un proxy que resolvería el nombre, ``CONNECT_TO`` a esa IP, como en la sync
    (:func:`talos.http._plan_guarda`). Sin proxy, tras la respuesta se comprueba que la conexión fue a una IP revisada
    (``primary_ip``); si no, se cierra y se lanza ``BlockedDestinationError`` sin entregar el contenido (fail-closed
    si curl_cffi dejara de leer la opción).

    ``max_body``/``strict`` (los de :func:`talos.http.make_fetcher`): el cuerpo YA descomprimido va a un buffer con tope
    (``content_callback``) y al pasarlo sube :class:`~talos.http.BodyTooLargeError`; con ``strict`` un ``Content-Encoding``
    desconocido o un cuerpo corrupto dan :class:`~talos.http.ContentDecodingError`."""
    from . import http as _http
    py = _http._curl_decodifica_en_python(strict)       # libcurl no descomprime: lo hace Python y avisa del truncado

    async def _pedir(sess, method, url, **kw):
        acotado = None
        if py or max_body is not None:
            holgura = (max_body >> 6) + (64 << 10) if (py and max_body is not None) else 0
            acotado = kw["content_callback"] = _http._CuerpoAcotado(max_body, holgura)
        try:
            resp = await sess.request(method, url, discard_cookies=True, **kw)
        except Exception as exc:  # noqa: BLE001
            propio = _http._error_de_cuerpo_curl(exc, acotado, strict)
            if propio is None:
                raise
            raise propio from (None if isinstance(propio, _http.BodyTooLargeError) else exc)
        if py:
            resp.content = _http._contenido_curl_python(resp, acotado, strict)
        elif acotado is not None:
            resp.content = acotado.valor()
        return resp

    async def _peticion(method, url, headers, body, timeout):
        if guard is None and not any_scheme:              # solo http(s), como la sync (talos.http._exigir_web)
            _http._exigir_web(url)
        fija = tunel = None
        directo = False
        if guard is not None:
            fija, tunel, directo = await asyncio.get_running_loop().run_in_executor(
                None, _http._plan_guarda, guard, url, proxy)
        sess = _curl_async_session(proxy, max_clients, guard is not None, py,
                                   () if guard is None else guard.allow_hosts)
        kw: dict = dict(headers=headers, timeout=timeout, allow_redirects=False)
        if body is not None:
            kw["data"] = body
        # discard_cookies es obligatorio aquí (make_async_fetcher lo exige): la AsyncSession la comparten TODAS las
        # tareas del loop, y un jar vivo dejaría que la cookie de la respuesta de una tarea viajara en la petición de
        # otra antes de limpiarlo (fuga entre sesiones/identidades). En la sync la Session es por hilo.
        if guard is None:
            return await _pedir(sess, method, url, **kw)
        host, port, ips = fija if fija else (None, None, ())
        if fija and host != _http._hostname(url):        # host no ASCII o IPv4 no canónica: como la sync, curl recibe
            url = _http._con_host(url, host)             # el nombre fijado (su IDN o el punto final no casaban RESOLVE)
        entrada = _http._opciones_fijar(fija, tunel) if fija else None   # viva hasta que termina la petición
        marca = _RESOLVE_TAREA.set(entrada)
        try:
            resp = await _pedir(sess, method, url, **kw)
        finally:
            _RESOLVE_TAREA.reset(marca)
        if fija and directo and not _ip_revisada(getattr(resp, "primary_ip", ""), ips):   # con proxy es la del proxy
            _http.close_response(resp)
            from .netguard import BlockedDestinationError
            raise BlockedDestinationError(host, "la conexión no fue a la IP revisada")
        return resp

    def one(method, url, headers, body, timeout):
        return _ceder(_peticion(method, url, headers, body, timeout))
    return _http._con_reintento(one)


def make_async_fetcher(user_agent: Optional[str] = None, *,
                       proxy: Optional[str] = None,
                       cookies: Any = None,
                       session: Any = None,
                       follow_autopost: bool = False,
                       autopost_hosts=(),
                       max_redirects: Optional[int] = None,
                       require_proxy: bool = False,
                       max_clients: int = 10,
                       block_private: bool = False,
                       allow_hosts=(),
                       proxy_dns: Optional[bool] = None,
                       any_scheme: bool = False,
                       max_body_bytes: Optional[int] = _MAX_BODY_BYTES,
                       strict_decoding: bool = True):
    """``(nombre, aget)`` con ``aget(url, lang, timeout)`` → ``await`` de la respuesta NATIVA de curl_cffi (con
    ``.talos``), o ``None`` si no hay ``curl_cffi``, si su versión no admite ``discard_cookies`` (la ``AsyncSession``
    del loop es compartida: sin eso se filtrarían cookies entre tareas) o si ``TALOS_HTTP_CLIENT=httpx``: no hay respaldo httpx
    async; use :func:`talos.http.make_fetcher` dentro de :meth:`AsyncTalos.call`.

    Mismo contrato que :func:`talos.http.make_fetcher` (sesión de quien llama o privada en ``aget.session``, cookies
    con ámbito, redirecciones propias, ``follow_autopost``, egreso fail-closed con ``require_proxy``, reintento UNA
    vez de un GET ante una conexión cerrada, ``timeout`` = tope total por salto). ``max_clients``: transferencias
    simultáneas de la ``AsyncSession`` compartida del loop (las demás esperan turno). Cierre: :func:`aclose_http`.

    ``block_private`` (apagado = idéntico a antes): guarda SSRF de :mod:`talos.netguard` en CADA salto, como
    :func:`talos.http.make_fetcher`: destino interno → ``BlockedDestinationError`` sin conectar; sin proxy (o con
    ``socks5://``/``socks4://``) la conexión va a la IP revisada aunque muchas corrutinas compartan la
    ``AsyncSession`` (entrada por tarea).
    ``allow_hosts`` quedan exentos (``aget.guard``). Solo ``http``/``https`` salvo ``any_scheme=True``
    (:class:`talos.http.SchemeNotAllowedError`), como en la sync.

    ``max_body_bytes`` (por defecto 64 MiB, ``Config.http_max_body_mb``; ``None`` = sin tope) y ``strict_decoding``
    (``Config.http_strict_decoding``) como en :func:`talos.http.make_fetcher`: el cuerpo ya descomprimido pasa el tope →
    :class:`~talos.http.BodyTooLargeError` (nunca un cuerpo cortado); un ``Content-Encoding`` desconocido o un cuerpo
    corrupto → :class:`~talos.http.ContentDecodingError`. Un cuerpo comprimido truncado también se detecta con curl_cffi (descomprime Python, no libcurl).
    ``max_body_bytes=None, strict_decoding=False`` = lo de antes. Desde un ``Config``: ``**body_options(cfg)``.

    En Windows conviene ``asyncio.WindowsSelectorEventLoopPolicy()``: con el Proactor por defecto curl_cffi monta un
    hilo selector aparte (``CurlCffiWarning``) y, sin latencia, rinde un 8–30 % menos (medido; ver docs/GUIA.md)."""
    from . import http as _http
    from .httpflow import MAX_REDIRECTS, send
    max_body_bytes = _http._validar_tope_cuerpo(max_body_bytes)
    sess = _http._sesion(cookies, session)
    proxy = _http.egress_for(proxy, sess, require_proxy=require_proxy)
    if "curl_cffi" not in _http._clientes():
        return None
    try:
        import curl_cffi.requests  # noqa: F401
        _clase_hijo()
    except ImportError:
        return None
    if not _http._curl_admite_discard():          # sin discard_cookies la AsyncSession compartida filtraría cookies
        log.warning("make_async_fetcher: esta versión de curl_cffi no admite discard_cookies; sin vía async")
        return None
    ua = user_agent if user_agent is not None else _http._DEFAULT_UA
    ua_override = ua if (ua and ua != _http._DEFAULT_UA) else None
    flujo = dict(max_redirects=MAX_REDIRECTS if max_redirects is None else max_redirects,
                 follow_autopost=bool(follow_autopost), autopost_hosts=tuple(autopost_hosts or ()))
    from .netguard import NetGuard
    block_private, allow_hosts = _http._guarda_heredada(sess, block_private, allow_hosts)   # la de la sesión, como sync
    guard = NetGuard(allow_hosts, proxy_dns=_http._proxy_dns_de(sess, proxy_dns)) if block_private else None
    one = _salto_curl_async(proxy, int(max_clients), guard, any_scheme, max_body_bytes, bool(strict_decoding))

    async def aget(url, lang="en-US,en;q=0.9", timeout=15.0):
        hdrs = {"Accept-Language": lang}
        if ua_override:                           # impersonate pone la UA de Chrome; una explícita se honra encima
            hdrs["User-Agent"] = ua_override
        return await _en_greenlet(send, one, sess, "GET", url, headers=hdrs, timeout=timeout, **flujo)
    aget.session = sess  # type: ignore[attr-defined]
    aget.guard = guard  # type: ignore[attr-defined]
    return ("curl_cffi", aget)


def _ip_revisada(ip: str, revisadas) -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(str(ip).split("%", 1)[0]) in {ipaddress.ip_address(x) for x in revisadas}
    except ValueError:                            # sin primary_ip (o ilegible): no se puede verificar → no
        return False


# Carrera que evita («el loop se cierra sin aclose_http»): cada AsyncSession guarda una referencia FUERTE a su loop, así
# que la entrada de ``_APOOL`` (WeakKeyDictionary) nunca se recolecta y su handle multi de curl nunca se limpia. Medido
# con 8 ``asyncio.run`` seguidos sin ``aclose_http``: 8 loops, 8 sockets keep-alive ESTABLISHED y, con el Proactor
# (defecto en Windows), 8 hilos selector de curl_cffi vivos hasta salir del proceso. Un generador async por loop, que el
# loop cierra en ``shutdown_asyncgens()`` (lo llama ``asyncio.run`` antes de cerrar el loop), cierra ahí sus sesiones.
_VIGIAS: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()   # loop → generador vigía (suspendido)


async def _vigia_de_cierre(loop):
    try:
        yield
    finally:
        await _cerrar_sesiones(loop)


def _vigilar_cierre(loop) -> None:
    """Bajo ``_APOOL_MU``, en el hilo del loop. Arranca (hasta su ``yield``) el vigía de ``loop`` si no hay uno
    suspendido; arrancarlo lo registra en ``loop._asyncgens`` (gancho ``firstiter`` de asyncio). Best-effort."""
    previo = _VIGIAS.get(loop)
    if previo is not None and previo.ag_frame is not None:       # suspendido: ya cubre las sesiones nuevas
        return
    gen = _vigia_de_cierre(loop)
    try:
        gen.__anext__().send(None)                # corre hasta el yield: síncrono, sin tarea
    except StopIteration:
        _VIGIAS[loop] = gen
    except Exception:  # noqa: BLE001 — sin vigía queda el cierre explícito con aclose_http
        log.debug("no se pudo vigilar el cierre del loop", exc_info=True)


async def _cerrar_sesiones(loop) -> None:
    with _APOOL_MU:
        cache = _APOOL.pop(loop, None) or {}
    for sess in cache.values():
        try:
            r = sess.close()
            if asyncio.iscoroutine(r):
                await r
        except Exception:  # noqa: BLE001 — cierre best-effort
            log.debug("no se pudo cerrar una AsyncSession", exc_info=True)


async def aclose_http() -> None:
    """Cierra las ``AsyncSession`` que :func:`make_async_fetcher` abrió en el loop ACTUAL (idempotente). Si se olvida,
    se cierran igual al apagar el loop con ``asyncio.run`` (``shutdown_asyncgens``); con un loop propio que se cierra
    sin ``shutdown_asyncgens`` quedan abiertas hasta salir del proceso."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    await _cerrar_sesiones(loop)
