"""Traspaso VIVO navegador ↔ HTTP: :class:`LiveSession`, una :class:`~talos.cookiesession.TalosSession` ligada a un
contexto de Playwright ABIERTO (véase ``docs/DISENO.md`` §5).

``TalosSession.from_context`` copia las cookies UNA vez y la vuelta es manual (``to_context``): lo que el navegador
renueva después no llega al HTTP y lo que el HTTP renueva no vuelve solo. Aquí, mientras el contexto está abierto:

  - **navegador → HTTP**: antes de cada petición explícita del hilo dueño se lee ``ctx.cookies()`` y lo que el
    navegador creó, renovó o borró pasa al jar. Con ``pull_every_s > 0`` (opt-in, más barato) solo se lee si el
    contexto recibió alguna respuesta desde la última lectura (evento ``response``), si hay algo pendiente de
    devolver o si pasó ese plazo: lo que el navegador cambie SIN una respuesta de red (``document.cookie``) se ve a lo
    sumo ``pull_every_s`` después.
  - **HTTP → navegador**: lo que un ``Set-Cookie`` cambia vuelve al contexto en cuanto se procesa (hilo dueño) o en
    la próxima sincronización del dueño (otros hilos). Con el ámbito de ``TalosSession`` (host, ruta, ``Secure``,
    ``SameSite``, partición): el mismo camino que ``to_context``, que conserva las marcas de la cookie reemplazada.

**Hilos.** Playwright síncrono ata el contexto a su hilo (medido en 1.61: desde otro lanza ``greenlet.error`` y deja
roto el bucle de eventos). Por eso SOLO el hilo dueño toca el contexto, y Talos lo sabe sin tocarlo: el dueño es el
hilo de la fibra del despachador de Playwright (``ctx._dispatcher_fiber``; con un doble sin fibra, el hilo que creó la
sesión). Cualquier hilo puede usar la sesión para HTTP (``make_fetcher(session=live)``, ``check_http``,
``download``): un hilo que no es el dueño usa la última INSTANTÁNEA del navegador (``version`` cuenta las lecturas que
cambiaron algo) y lo que su HTTP renueva queda en COLA hasta que el dueño sincroniza: en su próxima petición, con
:meth:`sync` o mientras corre :meth:`serve` (que despierta en cuanto llega algo a la cola). Nadie espera al dueño: un
hilo ajeno nunca se bloquea por el navegador. :meth:`sync`, :meth:`serve` y :meth:`close` desde otro hilo lanzan
:class:`LiveSessionError` ANTES de tocar el contexto.

**Quién gana (sin pérdidas en silencio).** Cada cookie del navegador lleva una GENERACIÓN: cuántos cambios del
navegador se observaron en ella. Una renovación del HTTP recuerda la generación que había cuando SU petición salió y
se devuelve al navegador solo si sigue siendo la misma (compare-and-set). Si el navegador cambió esa cookie entretanto
(renovación, alta o borrado: un cierre de sesión en el navegador cuenta), **gana el navegador**: el jar toma su valor y
la renovación del HTTP queda en :attr:`conflicts` (nombre, dominio, ruta y el registro perdido en ``lost``), se cuenta
en ``stats["conflicts"]`` y se avisa con un ``WARNING`` sin valores. Mismo criterio que
``TalosSession.storage_to_context`` para el almacenamiento web. Si los dos llegaron al mismo valor no hay conflicto.
Sin cambio concurrente, gana la última en procesarse (como dos pestañas). Un empuje que el navegador rechaza queda en
el jar y se cuenta en ``stats["rejected"]``; si lo descarta sin error (p. ej. ``SameSite=None`` sin ``Secure``), en
``stats["not_kept"]``. Contabilidad: cada cambio del HTTP termina en UNO de ``pushed``, ``superseded`` (otro cambio
del HTTP lo reemplazó antes de entregarse), ``conflicts``, ``converged``, ``rejected`` o sigue en :attr:`pending`.

Coste (``bench/livesession.py``, 127.0.0.1, CPU compartida): leer el navegador es una ida y vuelta al driver (7–10 ms
con 13 cookies) por petición; una renovación suma la lectura del compare-and-set y la escritura. Con
``pull_every_s>0`` y sin renovaciones, el coste queda en el de la base; a cambio, el oyente ``response`` encarece
una navegación de 31 recursos ×1,1–1,3. La vigía (abajo) no agrega idas y vueltas si no hay carrera: en 3 rondas
alternadas con y sin ella, por cliente y modo, las medianas por petición cambiaron entre −0,2 y +1,6 ms, dentro del
ruido entre rondas. Con carrera, la sincronización que repara pide los ``Set-Cookie`` de esa respuesta, relee y
escribe: 23–34 ms contra 8–10. Tras una escritura, el oyente ``response`` queda puesto hasta la primera
sincronización pasados 30 s.

**La ventana del compare-and-set (vigía de escrituras).** El protocolo del navegador no tiene un «fijar si sigue
igual»: entre la lectura y la escritura de una sincronización hay una ida y vuelta al driver, y si el navegador guarda
ahí otro valor de LA MISMA cookie, la escritura lo pisa. Retener las respuestas no sirve (medido con ``Fetch`` de CDP:
con la respuesta en pausa la cookie ya está guardada), así que se detecta y se repara. Cada escritura abre una
VENTANA (de antes de la lectura en que se basó a después de la respuesta del driver) y, mientras haya alguna, se
escucha ``response`` (el aviso al driver no espera respuesta). Una respuesta del sitio de la cookie cuyas cabeceras
llegaron dentro de la ventana (``request.timing``, local) es sospechosa: en la sincronización siguiente se piden sus
``Set-Cookie`` (solo de esas) y, si lo que fijó ya no está y en su lugar quedó lo escrito, **gana el navegador**: se
vuelve a fijar (``stats["repaired"]``), se cuenta en ``stats["overwritten"]`` y la renovación del HTTP pasa de
``pushed`` a ``conflicts`` (con ``detected="after_write"``). El evento puede llegar segundos tarde si la página está
ocupada (medido: la cookie ya está guardada y el evento espera al hilo principal); cada ventana se vigila 30 s.

No se repara, solo se cuenta, si hay duda: dos escrituras de la misma cookie a menos de unos 50 ms (no se sabe cuál
la pisó), una cookie particionada (el ``Set-Cookie`` no dice en qué partición la guardó el navegador) o una renovación
del HTTP cuya petición salió después (o casi a la vez) de la del navegador, que manda. Lo que no se puede ver se
cuenta UNA vez por escritura en ``stats["unverified"]``: ``document.cookie`` y ``cookieStore`` no dejan rastro, así que
cuenta toda escritura de una cookie sin ``HttpOnly`` con un marco o un service worker de su sitio abierto; también una
respuesta ilegible, un navegador que siguió cambiando la cookie o una ventana soltada antes de tiempo. Fuera de la
vigía queda lo que el navegador fije sin que Playwright emita ``response`` y un evento que llegue después de 30 s
(página colgada); eso no se midió.

**Préstamos** (:class:`~talos.account.SessionHost`): ``with host.lease(b) as ls, LiveSession(ls.ctx) as live: …``. Lo
que el HTTP renueva vuelve a ``ls.ctx`` y, al devolver el préstamo, ``Lease.sync`` lo sube al almacén de la cuenta.
Cierre la sesión viva ANTES de devolver el préstamo (el ``with`` anidado lo hace): lo que quede en cola sin un dueño
que lo entregue no llega al almacén (``pending`` lo dice).

Opt-in: un objeto nuevo; ``TalosSession``, ``make_fetcher`` y el resto no cambian. Nada se registra con valores.
"""
from __future__ import annotations

import inspect
import logging
import threading
import time
import weakref
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .cookiesession import (TalosSession, _borrar_en_contexto, _clave_cookie, _clave_nav, _otra_particion,
                            _para_add_cookies, _vence_igual, cookie_from_record, egress_tag, record_from_cookie,
                            records_from_context)
from .errors import TalosError

log = logging.getLogger("talos.livesession")

_MAX_CONFLICTOS = 100
_NADA = object()
# Vigía de escrituras (ver «La ventana del compare-and-set» en el módulo).
_DESFASE_S = 0.05        # desfase admitido entre el reloj del navegador (timing de Playwright) y time.time() (medido ≤5 ms)
_VIGIA_S = 30.0          # cuánto se vigila una escritura: el evento ``response`` llega tarde si la página está ocupada
_MAX_VENTANAS = 1024     # ventanas vigiladas a la vez (todas las cookies); la que sale antes de tiempo se cuenta
_RELOJ_S = 0.02          # margen para decir que una petición del HTTP salió DESPUÉS del Set-Cookie del navegador
#                          (desfase ≤5 ms + resolución de time.time() en Windows antes de 3.13, ~15 ms)


class LiveSessionError(TalosError, RuntimeError):
    """Operación que toca el contexto pedida desde un hilo que no es su dueño, o contexto ilegible al crearla."""


# ---- dueño del contexto ------------------------------------------------------------------------------------
def _fibra(ctx: Any) -> Any:
    """La fibra (greenlet) del despachador de Playwright síncrono, o ``None``. Se mira en ``__dict__`` para no
    disparar el ``__getattr__`` de un doble (un ``MagicMock`` inventa cualquier atributo)."""
    try:
        import greenlet
    except Exception:  # noqa: BLE001 — sin greenlet no hay Playwright síncrono
        return None
    for obj in (ctx, getattr(ctx, "_impl_obj", None)):
        try:
            f = vars(obj).get("_dispatcher_fiber") if obj is not None else None
        except TypeError:
            f = None
        if isinstance(f, greenlet.greenlet):
            return f
    return None


class _Llave:
    """Llave de la fibra de un hilo cuando no hay greenlet (sin Playwright síncrono)."""


_LLAVES = threading.local()


def _fibra_actual() -> Any:
    """La fibra (greenlet) actual, o una llave propia del hilo si no hay greenlet: dueña del salto en curso."""
    try:
        import greenlet
        return greenlet.getcurrent()
    except Exception:  # noqa: BLE001
        k = getattr(_LLAVES, "k", None)
        if k is None:
            k = _LLAVES.k = _Llave()
        return k


def _raiz(g: Any) -> Any:
    while g.parent is not None:
        g = g.parent
    return g


def _cerrado(exc: BaseException) -> bool:
    """¿La excepción dice que el contexto (o el navegador) ya no existe?"""
    t = type(exc).__name__
    m = str(exc).lower()
    return "targetclosed" in t.lower() or "has been closed" in m or "closed" in t.lower() or "greenlet" in t.lower()


class _Crudas:
    def __init__(self, crudas: list):
        self._c = crudas

    def cookies(self) -> list:
        return self._c


def _igual(a: Optional[dict], b: Optional[dict]) -> bool:
    if a is None or b is None:
        return a is b
    return a.get("value") == b.get("value") and _vence_igual(a.get("expires"), b.get("expires"))


def _clave_jar(bk: tuple) -> Optional[tuple]:
    """Clave del jar ``(nombre, dominio del jar, ruta, partición)`` de una clave del navegador."""
    c = cookie_from_record({"name": bk[0], "value": "", "domain": bk[1], "path": bk[2], "partitionKey": bk[3]})
    return _clave_cookie(c) if c is not None else None


def _valor(r: Optional[dict]) -> Optional[str]:
    return None if r is None else r.get("value")


def _momentos(resp: Any) -> Tuple[Optional[float], Optional[float]]:
    """``(inicio, cabeceras)`` de una respuesta de Playwright en segundos de reloj de pared (``None`` si no se sabe):
    cuándo salió la petición y cuándo llegaron sus cabeceras, que es cuando el navegador guarda sus ``Set-Cookie``.
    Sin ida y vuelta al driver (``request.timing`` viene con el evento)."""
    try:
        tm = resp.request.timing
        st = float(tm.get("startTime", -1))
        rs = float(tm.get("responseStart", -1))
    except Exception:  # noqa: BLE001 — un doble o una respuesta sin timing
        return None, None
    if st <= 0:
        return None, None
    return st / 1000.0, ((st + rs) / 1000.0 if rs >= 0 else None)


def _host_en(host: str, dominios: Any) -> bool:
    return any(host == d or host.endswith("." + d) for d in dominios)


def _encaja(w: dict, inicio: Optional[float], cab: Optional[float]) -> bool:
    """¿Pudo el navegador guardar en la ventana ``w`` lo que trae esta respuesta?"""
    if cab is not None:
        return w["lo"] <= cab <= w["hi"] + _DESFASE_S
    return inicio is None or inicio <= w["hi"] + _DESFASE_S     # salió antes de terminar la escritura


# ---- la sesión viva ----------------------------------------------------------------------------------------
class LiveSession(TalosSession):
    """Sesión HTTP ligada a un contexto de Playwright síncrono abierto (ver el módulo).

    Uso típico (un hilo)::

        with LiveSession(ctx) as live:
            _n, get = make_fetcher(session=live)
            page.goto(url_portal)          # el navegador renueva
            get(url_api)                   # lleva lo renovado; lo que el servidor renueve vuelve a ``ctx``

    Con hilos: los trabajadores usan ``make_fetcher(session=live)``; el dueño corre ``live.serve(stop)`` (o llama
    :meth:`sync` antes de su trabajo con el navegador) para entregar lo que ellos renuevan.

    ``pull_every_s`` (0 = leer el navegador antes de cada petición del dueño, siempre fresco). Debe crearse en el hilo
    dueño del contexto; si no, :class:`LiveSessionError` sin tocarlo."""

    def __init__(self, ctx: Any, *, pull_every_s: float = 0.0):
        if inspect.iscoroutinefunction(getattr(ctx, "cookies", None)):
            raise TypeError("LiveSession es para Playwright síncrono (este contexto es asíncrono)")
        super().__init__()
        self._ctx = ctx
        self._fib = _fibra(ctx)
        self._raiz_fib = _raiz(self._fib) if self._fib is not None else None
        self._hilo = threading.get_ident()
        if not self.is_owner():
            raise LiveSessionError("LiveSession debe crearse en el hilo dueño del contexto (Playwright síncrono)")
        self._cond = threading.Condition(self._lock)
        self._pull_every_s = max(0.0, float(pull_every_s or 0.0))
        self._vistos: Dict[tuple, dict] = {}             # última foto de cada cookie del navegador
        self._gen: Dict[tuple, int] = {}                 # cambios del navegador observados por cookie
        self._base: Dict[tuple, Tuple[tuple, int, float]] = {}  # cambio pendiente del HTTP → (clave nav, generación base, instante)
        self._sin_confirmar: Dict[tuple, Optional[str]] = {}   # empujado y aún no visto: valor (None = borrado)
        # Generaciones e instante al armar la cabecera del salto en curso, POR FIBRA (greenlet): las corrutinas de
        # ``make_async_fetcher`` corren ``httpflow.send`` en greenlets del mismo hilo, y con ``threading.local`` la
        # base de una petición la pisaba la de otra que salió después (carrera «base ajena»).
        self._hop: "weakref.WeakKeyDictionary[Any, Tuple[Dict[tuple, int], float]]" = weakref.WeakKeyDictionary()
        self._en_sync = False
        self._desligada: Optional[str] = None
        self._sucio = False
        self._t_lectura = 0.0
        self._conflictos: List[dict] = []
        self.version = 0
        # Vigía de escrituras (solo el hilo dueño): ventanas de lo que se escribió en el navegador y respuestas del
        # navegador que pudieron caer en alguna (se miran en la próxima sincronización).
        self._ventanas: Dict[tuple, List[dict]] = {}
        self._n_ventanas = 0
        self._dom_vigia: frozenset = frozenset()
        self._hi_max = 0.0                            # fin de la ventana más reciente: lo posterior se descarta ya
        self._candidatas: list = []
        self._capturando = False
        self._sin_eventos = False
        self._oyente_resp: Any = None
        # Cada cambio del HTTP termina en UNO de: pushed, superseded (otro cambio del HTTP lo reemplazó antes de
        # entregarse), conflicts, converged (el navegador llegó al mismo valor), rejected, o sigue en ``pending``:
        # http_changes == pushed + superseded + conflicts + converged + rejected + pending (sin pérdidas en silencio).
        # Un empuje que resulta haber pisado un cambio del navegador pasa de pushed a conflicts (``overwritten``,
        # ``repaired``); lo que no se puede verificar se cuenta en ``unverified``.
        self._stats = {"pulls": 0, "pulls_skipped": 0, "browser_changes": 0, "http_changes": 0, "pushed": 0,
                       "superseded": 0, "conflicts": 0, "converged": 0, "rejected": 0, "not_kept": 0,
                       "overwritten": 0, "repaired": 0, "unverified": 0}
        self.talos_egress = egress_tag(getattr(ctx, "talos_egress", None))
        self.talos_netguard = getattr(ctx, "talos_netguard", None)
        self.talos_site_cookies = getattr(ctx, "talos_site_cookies", None) or frozenset()   # save() no las guarda
        try:
            crudas = list(ctx.cookies() or [])
        except Exception as exc:  # noqa: BLE001
            raise LiveSessionError(f"no se pudo leer el contexto ({type(exc).__name__})") from None
        self._sincronizar(crudas)
        self.version = 0                                  # la importación inicial es la línea base
        self._stats.update(pulls=0, browser_changes=0)
        self._oyente_cierre = self._al_cerrar
        self._oyente_resp = self._al_responder if self._pull_every_s > 0 else None
        try:
            ctx.on("close", self._oyente_cierre)
            if self._oyente_resp is not None:
                ctx.on("response", self._oyente_resp)
        except Exception:  # noqa: BLE001 — un doble sin eventos: sin aviso de cierre (se nota al leer)
            self._oyente_resp = None
            if self._pull_every_s > 0:
                self._pull_every_s = 0.0              # sin eventos no hay modo barato: leer siempre

    @classmethod
    def from_context(cls, ctx: Any, *, url: Optional[str] = None, web_storage: bool = False,
                     pull_every_s: float = 0.0, indexed_db: bool = False) -> "LiveSession":
        """Igual que ``LiveSession(ctx)``. ``url`` no se admite: la sesión viva refleja TODO el contexto (el jar ya
        manda a cada host solo lo que le aplica).

        ``web_storage`` captura ``localStorage``/``sessionStorage`` una vez (:meth:`capture_storage`). ``indexed_db``
        (apagado = idéntico a antes; exige ``web_storage=True``, como en :meth:`TalosSession.from_context`) captura
        además IndexedDB (:meth:`bind_indexeddb_header`) y la MANTIENE en cada :meth:`sync` (y en la última de
        :meth:`serve`): primero devuelve al navegador lo que el HTTP renovó (``storage_to_context``: compare-and-set,
        gana el navegador si cambió) y luego vuelve a leer el almacenamiento web del navegador, conservando lo que
        quedó pendiente. No corre en las sincronizaciones de cada petición (leer IndexedDB cuesta mucho más que las
        cookies): el dato se refresca con ``sync()`` o ``serve()``. El resultado va en ``sync()["storage"]``."""
        if url is not None:
            raise ValueError("LiveSession refleja todo el contexto: url= no aplica")
        if indexed_db and not web_storage:
            raise ValueError("indexed_db=True exige web_storage=True")
        s = cls(ctx, pull_every_s=pull_every_s)
        if web_storage:
            s.capture_storage(ctx, indexed_db=indexed_db)
            s._idb_vivo = bool(indexed_db)
        return s

    _idb_vivo = False                 # solo con from_context(indexed_db=True): sync() mantiene el almacenamiento web

    def _sync_almacenamiento(self) -> Optional[dict]:
        """Devuelve al navegador lo renovado por el HTTP y relee el almacenamiento web (solo con ``indexed_db``).
        Nunca rompe la sincronización de cookies: un fallo se avisa (sin valores) y se devuelve ``None``."""
        if not self._idb_vivo or self._desligada is not None:
            return None
        try:
            r = self.storage_to_context(self._ctx)
            self.capture_storage(self._ctx, indexed_db=True)
            return r
        except Exception as exc:  # noqa: BLE001
            log.warning("talos_livesession_storage_sync_failed error=%s", type(exc).__name__)
            return None

    @classmethod
    def load(cls, path: Any, *, allow_plaintext: bool = False) -> "TalosSession":  # type: ignore[override]
        raise TypeError("una LiveSession no se carga de disco: usa TalosSession.load (sin contexto)")

    # -- estado ----------------------------------------------------------------------------------------------
    def is_owner(self) -> bool:
        """¿El hilo actual es el dueño del contexto (el único que puede tocarlo)?"""
        if self._raiz_fib is not None:
            import greenlet
            return _raiz(greenlet.getcurrent()) is self._raiz_fib
        return threading.get_ident() == self._hilo

    @property
    def attached(self) -> bool:
        """¿Sigue ligada al contexto? (``False`` tras :meth:`close`, al cerrarse el contexto o si dejó de responder)."""
        return self._desligada is None

    @property
    def detached_reason(self) -> Optional[str]:
        return self._desligada

    @property
    def pending(self) -> int:
        """Cambios del HTTP aún no entregados al navegador."""
        with self._lock:
            return len(self._cambios)

    @property
    def conflicts(self) -> list:
        """Renovaciones del HTTP que perdieron frente a un cambio concurrente del navegador (las últimas 100). Las que
        la vigía descubrió DESPUÉS de escribirlas llevan ``detected="after_write"`` y ``repaired``."""
        with self._lock:
            return [{**c, "lost": dict(c["lost"])} for c in self._conflictos]

    @property
    def stats(self) -> dict:
        with self._lock:
            return dict(self._stats)

    def __repr__(self) -> str:
        return (f"LiveSession(cookies={len(self)}, pending={self.pending}, version={self.version}, "
                f"attached={self.attached})")

    def __enter__(self) -> "LiveSession":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- eventos del contexto (hilo dueño; nunca llaman a Playwright) -----------------------------------------
    def _al_responder(self, resp: Any = None, *_a: Any) -> None:
        self._sucio = True
        if resp is not None and (self._capturando or self._dom_vigia):
            try:
                inicio, cab = _momentos(resp)
                if self._capturando or self._encaja_alguna(resp, inicio, cab):
                    self._candidatas.append((resp, inicio, cab, False))
            except Exception:  # noqa: BLE001 — un evento raro no rompe el despachador de Playwright
                pass

    def _encaja_alguna(self, resp: Any, inicio: Optional[float], cab: Optional[float]) -> bool:
        """¿Pudo esta respuesta del navegador fijar, DURANTE una escritura nuestra, una cookie escrita? Solo mira la
        URL y el timing (locales): sus ``Set-Cookie`` se piden después, y solo de estas. Mientras Talos lee o
        escribe (``_capturando``) se anota toda respuesta: su ventana aún no existe."""
        tarde = cab if cab is not None else inicio
        if tarde is not None and tarde > self._hi_max + _DESFASE_S:
            return False                                       # posterior a toda escritura (lo común al navegar)
        host = (urlsplit(str(resp.url)).hostname or "").lower()
        if not _host_en(host, self._dom_vigia):
            return False
        return any(_encaja(w, inicio, cab) for vs in self._ventanas.values() for w in vs)

    def _al_cerrar(self, *_a: Any) -> None:
        self._desligar("contexto cerrado", quitar_oyentes=False)

    def _desligar(self, motivo: str, *, quitar_oyentes: bool = True) -> None:
        if self._desligada is not None:
            return
        self._desligada = motivo
        ctx, self._ctx = self._ctx, None
        self._candidatas = []                         # sin contexto no hay nada que vigilar ni reparar
        self._dom_vigia = frozenset()
        if quitar_oyentes and ctx is not None:
            for evento, fn in (("close", getattr(self, "_oyente_cierre", None)),
                               ("response", getattr(self, "_oyente_resp", None))):
                if fn is None:
                    continue
                try:
                    ctx.remove_listener(evento, fn)
                except Exception:  # noqa: BLE001
                    pass
        with self._lock:
            pendientes = len(self._cambios)
            self._cond.notify_all()
        if pendientes:
            log.warning("LiveSession desligada (%s) con %d cambio(s) del HTTP sin entregar al navegador", motivo,
                        pendientes)
        else:
            log.info("LiveSession desligada (%s)", motivo)

    def _exigir_dueno(self, que: str) -> None:
        if not self.is_owner():
            raise LiveSessionError(f"{que} debe llamarse desde el hilo dueño del contexto (Playwright síncrono)")

    # -- ganchos de TalosSession (los usa httpflow.send en cada salto, desde cualquier hilo) ---------------------
    def _puede_sincronizar(self) -> bool:
        return self._desligada is None and not self._en_sync and self.is_owner()

    def _toca_leer(self) -> bool:
        if self._pull_every_s <= 0 or self._sucio or self._cambios:
            return True
        return (time.monotonic() - self._t_lectura) >= self._pull_every_s

    def cookie_header(self, url: str, *, explicit: bool = True) -> Optional[str]:
        if explicit and self._puede_sincronizar():
            if self._toca_leer():
                self._sincronizar()
            else:
                with self._lock:
                    self._stats["pulls_skipped"] += 1
        with self._lock:
            # Base de lo que ESTE salto traiga y cuándo salió (lo nuevo del HTTP es posterior).
            self._hop[_fibra_actual()] = (dict(self._gen), time.time())
            return super().cookie_header(url, explicit=explicit)

    def extract(self, url: str, set_cookies: Any) -> bool:
        with self._lock:
            gens, t_hop = self._hop.pop(_fibra_actual(), None) or (None, None)
            previos = dict(self._cambios)
            cambio = super().extract(url, set_cookies)
            nuevos = 0
            for jk, ent in self._cambios.items():
                if previos.get(jk) is ent:
                    continue
                nuevos += 1
                if jk in previos:                          # el pendiente anterior queda superado por este
                    self._stats["superseded"] += 1
                if jk in self._base:                       # ya pendiente: conserva la base de su primer cambio
                    continue
                bk = _clave_nav(record_from_cookie(ent[1]))
                g = gens.get(bk, 0) if gens is not None else self._gen.get(bk, 0)
                self._base[jk] = (bk, g, t_hop if t_hop is not None else time.time())
            if nuevos:
                self._stats["http_changes"] += nuevos
                self._cond.notify_all()                    # despierta a serve()
        if cambio and self._puede_sincronizar():
            self._sincronizar()
        return cambio

    def to_context(self, ctx: Any, *, reset: bool = True) -> dict:
        """Con el contexto ligado: :meth:`sync` (compare-and-set). Con OTRO contexto: copia lo pendiente sin darlo
        por entregado (el contexto ligado aún debe recibirlo)."""
        if ctx is not None and ctx is self._ctx:
            r = self.sync()
            return {"added": 0, "updated": r["pushed"], "deleted": 0, "unchanged": 0}
        return super().to_context(ctx, reset=False)

    # -- sincronización (solo el hilo dueño) ----------------------------------------------------------------
    def sync(self) -> dict:
        """Lee el navegador, entrega lo pendiente del HTTP (compare-and-set) y pasa al jar lo que cambió el navegador.
        Devuelve ``{"pulled", "pushed", "conflicts", "rejected", "attached"}`` (conteos de esta llamada)."""
        self._exigir_dueno("sync")
        r = self._sincronizar()
        r["attached"] = self.attached
        if self._idb_vivo:
            r["storage"] = self._sync_almacenamiento()
        return r

    def serve(self, stop: threading.Event, *, every_s: float = 0.5) -> None:
        """Bucle del hilo dueño mientras otros hilos usan la sesión: sincroniza al llegar un cambio del HTTP a la
        cola y, si no, cada ``every_s``; vuelve con ``stop`` puesto (tras una última sincronización) o si el
        contexto se cierra. ``stop`` se nota a lo sumo ~50 ms después (la espera va en tramos)."""
        self._exigir_dueno("serve")
        cada = max(0.01, float(every_s))
        while not stop.is_set() and self._desligada is None:
            self._sincronizar()
            limite = time.monotonic() + cada
            with self._cond:
                while not self._cambios and not stop.is_set() and self._desligada is None:
                    resta = limite - time.monotonic()
                    if resta <= 0:
                        break
                    self._cond.wait(timeout=min(resta, 0.05))
        if self._desligada is None:
            self._sincronizar()
            self._sync_almacenamiento()

    def close(self) -> None:
        """Entrega lo pendiente y suelta el contexto (idempotente). La sesión sigue sirviendo para HTTP, sin
        navegador; lo que no se pudo entregar queda en :meth:`changes`."""
        if self._desligada is not None:
            return
        self._exigir_dueno("close")
        self._sincronizar()
        self._sync_almacenamiento()
        self._desligar("cerrada")

    def _sincronizar(self, crudas: Optional[list] = None) -> dict:
        res = {"pulled": 0, "pushed": 0, "conflicts": 0, "rejected": 0, "repaired": 0}
        if self._en_sync or self._desligada is not None:
            return res
        self._en_sync = True
        try:
            t0 = time.time()
            if crudas is None:
                if self._cambios:
                    self._vigilar()                         # ANTES de leer: lo que el navegador fije desde aquí se ve
                self._capturando = self._oyente_resp is not None and bool(self._cambios or self._ventanas)
                self._sucio = False                         # antes de leer: una respuesta DURANTE la lectura la ensucia
                try:
                    crudas = list(self._ctx.cookies() or [])
                except Exception as exc:  # noqa: BLE001 — contexto cerrado o roto
                    self._desligar(f"no se pudo leer el contexto ({type(exc).__name__})", quitar_oyentes=False)
                    return res
            self._t_lectura = time.monotonic()
            nav = {_clave_nav(r): r for r in records_from_context(_Crudas(crudas))}
            if self._candidatas:
                nav, t0 = self._verificar(nav, t0, res)
                if self._desligada is not None:
                    return res
            with self._lock:
                self._stats["pulls"] += 1
                plan = self._planear(nav, res)
            if plan:
                hechos, rechazados = self._empujar(plan, nav)
                with self._lock:
                    self._asentar(hechos, rechazados, res, nav, t0)
            self._podar()
            return res
        finally:
            self._en_sync = False
            self._capturando = False

    def _planear(self, nav: Dict[tuple, dict], res: dict) -> list:
        """(bajo el candado) Observa lo que cambió en el navegador, decide cada cambio pendiente del HTTP
        (compare-and-set por generación) y deja en el jar lo del navegador. Devuelve lo que hay que empujar."""
        cambiados: Dict[tuple, Optional[dict]] = {}
        solo_vence: Dict[tuple, dict] = {}
        for bk in set(nav) | set(self._vistos) | set(self._sin_confirmar):
            cur, vieja = nav.get(bk), self._vistos.get(bk)
            esperado = self._sin_confirmar.pop(bk, _NADA)
            if esperado is not _NADA:
                if cur is None and esperado is not None:   # se empujó un alta y el navegador no la guardó
                    res["rejected"] += 1
                    self._stats["not_kept"] += 1
                    self._vistos.pop(bk, None)
                    continue
                if (cur is None and esperado is None) or (cur is not None and cur.get("value") == esperado):
                    if cur is None:                        # confirmado (el vencimiento puede venir recortado)
                        self._vistos.pop(bk, None)
                    else:
                        self._vistos[bk] = cur
                    continue
            elif _igual(cur, vieja):
                if cur is not None:
                    self._vistos[bk] = cur
                continue
            elif cur is not None and vieja is not None and cur.get("value") == vieja.get("value"):
                # Solo cambió el vencimiento (sesión deslizante): el jar lo toma, pero NO es un cambio de valor y
                # no compite con una renovación del HTTP (no mueve la generación).
                self._vistos[bk] = cur
                solo_vence[bk] = cur
                continue
            self._gen[bk] = self._gen.get(bk, 0) + 1        # cambio del navegador (valor, alta o borrado)
            cambiados[bk] = cur
            if cur is None:
                self._vistos.pop(bk, None)
            else:
                self._vistos[bk] = cur
        plan = []
        for jk, ent in list(self._cambios.items()):
            tipo, c = ent
            bk, g0 = (self._base.get(jk) or (_clave_nav(record_from_cookie(c)), None))[:2]
            if g0 is None:                                 # sin base (no debería pasar): la de antes de esta lectura
                g0 = self._gen.get(bk, 0) - (1 if bk in cambiados else 0)
                self._base[jk] = (bk, g0, time.time())
            if self._gen.get(bk, 0) == g0:
                plan.append((jk, ent, bk))                 # el navegador no la tocó: se entrega
                continue
            cur = nav.get(bk)
            del self._cambios[jk]
            self._base.pop(jk, None)
            convergen = (cur is None) if tipo == "del" else (cur is not None and cur.get("value") == c.value)
            if not convergen:
                self._anotar_conflicto(tipo, c, bk)
                res["conflicts"] += 1
            else:
                self._stats["converged"] += 1
            cambiados[bk] = cur                            # gana el navegador: el jar toma lo suyo
        for bk, cur in solo_vence.items():
            if bk not in cambiados and _clave_jar(bk) not in self._cambios:
                nueva = cookie_from_record(cur)
                if nueva is not None:
                    self.jar.set_cookie(nueva)
        for bk, cur in cambiados.items():
            clave = _clave_jar(bk)
            if cur is None:
                previa = self._buscar(clave) if clave is not None else None
                if previa is not None:
                    self._quitar(previa)
            else:
                nueva = cookie_from_record(cur)
                if nueva is None:
                    continue
                self._ceder_sin_ambito(nueva)
                self.jar.set_cookie(nueva)
            res["pulled"] += 1
        if cambiados:
            self._stats["browser_changes"] += len(cambiados)
            self.version += 1
        return plan

    def _anotar_conflicto(self, tipo: str, c: Any, bk: tuple, **extra: Any) -> None:
        perdido = record_from_cookie(c)
        if tipo == "del":
            perdido["value"], perdido["deleted"] = "", True
        self._conflictos.append({"name": bk[0], "domain": bk[1], "path": bk[2], "winner": "browser",
                                 "lost": perdido, "at": time.time(), **extra})
        del self._conflictos[:-_MAX_CONFLICTOS]
        self._stats["conflicts"] += 1
        if extra:
            log.warning("LiveSession: una escritura del HTTP pisó un cambio del navegador en la cookie %r de %s "
                        "(visto después: %s)", bk[0], bk[1], "reparado" if extra.get("repaired") else "sin reparar")
        else:
            log.warning("LiveSession: la cookie %r de %s cambió a la vez en el navegador y por HTTP: gana el "
                        "navegador", bk[0], bk[1])

    def _empujar(self, plan: list, nav: Dict[tuple, dict]) -> Tuple[list, list]:
        """(fuera del candado: E/S con el navegador) Entrega el plan. Devuelve ``(hechos, rechazados)``; si el
        contexto se cierra a mitad, lo no entregado sigue pendiente. Cada hecho lleva cuándo terminó su escritura
        (``None`` si el navegador ya lo tenía y no se escribió) y lo escrito, para la vigía."""
        ctx = self._ctx
        hechos: list = []
        rechazados: list = []
        altas: list = []
        for jk, ent, bk in plan:
            tipo, c = ent
            actual = nav.get(bk)
            if tipo == "del":
                t1 = None
                if actual is not None:
                    try:
                        _borrar_en_contexto(ctx, actual, exacta=_otra_particion(nav, bk))
                        t1 = time.time()
                    except Exception as exc:  # noqa: BLE001
                        if _cerrado(exc):
                            self._desligar(f"contexto cerrado al entregar ({type(exc).__name__})")
                            return hechos, rechazados
                        rechazados.append((jk, ent))
                        continue
                hechos.append((jk, ent, bk, None, t1, actual))
                continue
            reg = record_from_cookie(c)
            if actual is not None and _igual(actual, reg):
                hechos.append((jk, ent, bk, reg["value"], None, None))   # el navegador ya lo tiene
                continue
            altas.append((jk, ent, bk, _para_add_cookies(reg, actual), reg["value"]))
        if altas:
            try:
                ctx.add_cookies([a[3] for a in altas])
                t1 = time.time()
                hechos.extend((jk, ent, bk, v, t1, una) for jk, ent, bk, una, v in altas)
            except Exception as exc:  # noqa: BLE001
                if _cerrado(exc):
                    self._desligar(f"contexto cerrado al entregar ({type(exc).__name__})")
                    return hechos, rechazados
                for jk, ent, bk, una, v in altas:          # una inválida no tumba a las demás
                    try:
                        ctx.add_cookies([una])
                        hechos.append((jk, ent, bk, v, time.time(), una))
                    except Exception as exc2:  # noqa: BLE001
                        if _cerrado(exc2):
                            self._desligar(f"contexto cerrado al entregar ({type(exc2).__name__})")
                            return hechos, rechazados
                        rechazados.append((jk, ent))
        return hechos, rechazados

    def _asentar(self, hechos: list, rechazados: list, res: dict, nav: Dict[tuple, dict], t0: float) -> None:
        """(bajo el candado) Da por entregado lo empujado. Un cambio que llegó DURANTE el empuje no se pierde: sigue
        pendiente con su base (el empuje no es un cambio del navegador, no mueve la generación). Lo que se escribió
        abre su ventana en la vigía."""
        for jk, ent, bk, valor, t1, escrito in hechos:
            self._sin_confirmar[bk] = valor
            res["pushed"] += 1
            contado = self._cambios.get(jk) is ent
            if contado:                                    # si no, ya contó como superado
                del self._cambios[jk]
                self._base.pop(jk, None)
                self._stats["pushed"] += 1
            if t1 is not None:
                self._abrir_ventana(bk, t0, t1, _valor(nav.get(bk)), valor, escrito, ent if contado else None)
        for jk, ent in rechazados:
            res["rejected"] += 1
            if self._cambios.get(jk) is ent:
                del self._cambios[jk]
                self._base.pop(jk, None)
                self._stats["rejected"] += 1
            log.debug("LiveSession: el navegador rechazó una cookie del HTTP (queda solo en el jar)")

    # -- vigía de escrituras (solo el hilo dueño) ------------------------------------------------------------
    def _vigilar(self) -> None:
        """Escucha las respuestas del contexto (una vez). Sin ida y vuelta: Playwright avisa al driver sin esperar
        respuesta, y el aviso sale ANTES de la lectura que sigue."""
        if self._oyente_resp is not None or self._sin_eventos or self._ctx is None:
            return
        try:
            self._ctx.on("response", self._al_responder)
            self._oyente_resp = self._al_responder
        except Exception:  # noqa: BLE001 — un doble sin eventos: sus escrituras quedan sin verificar (se cuentan)
            self._sin_eventos = True

    def _abrir_ventana(self, bk: tuple, t0: float, t1: float, leido: Optional[str], escrito: Optional[str],
                       reg: Optional[dict], ent: Any) -> None:
        """(bajo el candado) Vigila una escritura nuestra en ``bk``. El navegador la aplicó dentro de ``[t0, t1]``
        (de antes de la lectura en que se basó a después de la respuesta del driver): lo que él fijó ahí lo pisó.
        ``ent`` es el cambio del HTTP que se contó como ``pushed`` (``None`` en una reparación)."""
        w = {"lo": t0 - _DESFASE_S, "hi": t1, "leido": leido, "escrito": escrito, "http": ent,
             "t": time.monotonic(), "perdida": False, "contada": False}
        if self._oyente_resp is None or self._expuesta_a_scripts(bk, reg):
            self._sin_verificar(w)
        self._ventanas.setdefault(bk, []).append(w)
        self._n_ventanas += 1
        self._dom_vigia = self._dom_vigia | {str(bk[1]).lstrip(".")}
        self._hi_max = max(self._hi_max, t1)

    def _expuesta_a_scripts(self, bk: tuple, reg: Optional[dict]) -> bool:
        """¿Pudo un script cambiar esta cookie durante la ventana sin dejar rastro observable? Sí si no es
        ``HttpOnly`` y hay abierto un marco o un service worker de su sitio (``document.cookie``/``cookieStore`` no
        emiten ningún evento). Solo mira propiedades locales de Playwright."""
        if reg is not None and reg.get("httpOnly"):
            return False
        d = (str(bk[1]).lstrip("."),)
        try:
            urls = [f.url for p in list(getattr(self._ctx, "pages", None) or ()) for f in list(p.frames or ())]
            urls += [sw.url for sw in list(getattr(self._ctx, "service_workers", None) or ())]
            return any(_host_en((urlsplit(str(u)).hostname or "").lower(), d) for u in urls)
        except Exception:  # noqa: BLE001 — no se puede saber: se cuenta
            return True

    def _sin_verificar(self, w: dict) -> None:
        """(bajo el candado) Una ventana que no se pudo verificar del todo se cuenta UNA vez en ``unverified``."""
        if not w["contada"]:
            w["contada"] = True
            self._stats["unverified"] += 1

    def _podar(self) -> None:
        """Suelta las ventanas vencidas (o las más viejas si hay demasiadas: esas, si aún no vencían, se cuentan sin
        verificar); sin ninguna, y sin ``pull_every_s``, deja de escuchar las respuestas."""
        lim = time.monotonic() - _VIGIA_S
        with self._lock:
            sobran = self._n_ventanas - _MAX_VENTANAS
            # Cada lista va en orden de apertura: si su primera no venció, ninguna (lo común: no se reconstruye).
            if sobran > 0 or any(vs[0]["t"] <= lim for vs in self._ventanas.values()):
                self._podar_ya(lim, sobran)
        if not self._ventanas:
            self._candidatas = []
            if self._pull_every_s <= 0 and self._oyente_resp is not None and self._ctx is not None:
                try:
                    self._ctx.remove_listener("response", self._oyente_resp)
                except Exception:  # noqa: BLE001
                    pass
                self._oyente_resp = None

    def _podar_ya(self, lim: float, sobran: int) -> None:
        """(bajo el candado) Reconstruye las ventanas sin las vencidas ni las ``sobran`` más viejas."""
        fuera: set = set()
        if sobran > 0:
            todas = sorted((w["t"], id(w)) for vs in self._ventanas.values() for w in vs)
            fuera = {i for _t, i in todas[:sobran]}
        for bk in list(self._ventanas):
            quedan = []
            for w in self._ventanas[bk]:
                if id(w) in fuera and w["t"] > lim:
                    self._sin_verificar(w)
                if w["t"] > lim and id(w) not in fuera:
                    quedan.append(w)
            if quedan:
                self._ventanas[bk] = quedan
            else:
                del self._ventanas[bk]
        self._n_ventanas = sum(len(vs) for vs in self._ventanas.values())
        self._dom_vigia = frozenset(str(bk[1]).lstrip(".") for bk in self._ventanas)
        self._hi_max = max((w["hi"] for vs in self._ventanas.values() for w in vs), default=0.0)

    def _sin_verificar_resp(self, inicio: Optional[float], cab: Optional[float]) -> None:
        with self._lock:
            for vs in self._ventanas.values():
                for w in vs:
                    if _encaja(w, inicio, cab):
                        self._sin_verificar(w)

    def _verificar(self, nav: Dict[tuple, dict], t0: float, res: dict) -> Tuple[Dict[tuple, dict], float]:
        """Mira los ``Set-Cookie`` de las respuestas del navegador que cayeron en una ventana de escritura y, si una
        escritura nuestra pisó lo que el navegador acababa de fijar, lo devuelve (gana el navegador) y lo cuenta.
        Devuelve la foto con la que seguir (releída si hizo falta) y el instante previo a esa lectura."""
        cands, self._candidatas = self._candidatas, []
        quedan: list = []
        try:
            return self._verificar_ya(cands, quedan, nav, t0, res)
        finally:
            if quedan and self._desligada is None:
                self._candidatas[:0] = quedan

    def _verificar_ya(self, cands: list, quedan: list, nav: Dict[tuple, dict], t0: float,
                      res: dict) -> Tuple[Dict[tuple, dict], float]:
        sospechas: Dict[tuple, Dict[int, tuple]] = {}
        for orden, (resp, inicio, cab, guardada) in enumerate(cands):
            try:
                if not self._encaja_alguna(resp, inicio, cab):
                    # Fuera de toda ventana. Si llegó con la lectura de esta sincronización, pudo fijarse DESPUÉS de
                    # la foto: se guarda una vez para la ventana de la escritura que sigue (aún no existe).
                    t = cab if cab is not None else inicio
                    if not guardada and (t is None or t >= t0 - _DESFASE_S):
                        quedan.append((resp, inicio, cab, True))
                    continue
                url = str(resp.url)
                vals = [str(v) for v in (resp.header_values("set-cookie") or []) if v]
            except Exception:  # noqa: BLE001 — respuesta recogida o página cerrada: no se sabe qué fijó
                self._sin_verificar_resp(inicio, cab)
                continue
            if self._desligada is not None:
                return nav, t0
            if not vals:
                continue
            tmp = TalosSession()                               # mismo cálculo de ámbito que un Set-Cookie del HTTP
            try:
                tmp.extract(url, vals)
            except Exception:  # noqa: BLE001
                self._sin_verificar_resp(inicio, cab)
                continue
            momento = cab if cab is not None else (inicio or 0.0)
            for tipo, c in tmp._cambios.values():
                rec = record_from_cookie(c)
                valor = None if tipo == "del" else rec["value"]
                k3 = (rec["name"], str(rec["domain"]).lower(), rec["path"])
                for bk, vs in self._ventanas.items():
                    if bk[:3] != k3:
                        continue
                    dentro = [i for i, w in enumerate(vs) if _encaja(w, inicio, cab)]
                    if cab is None:
                        dentro = dentro[-1:]                   # sin hora de cabeceras: la última que pudo ser
                    if (not dentro or valor == vs[dentro[-1]]["leido"]
                            or any(valor == vs[i]["escrito"] for i in dentro)):
                        continue                               # nada que se pierda (ya leído, o el mismo valor)
                    j = dentro[-1]
                    # Dudosa (se cuenta, no se repara): dos ventanas solapadas (no se sabe cuál de las dos lo pisó),
                    # sin hora de cabeceras y pudo ser de antes de la lectura, o cookie particionada (CHIPS: el
                    # Set-Cookie no dice en qué partición la guardó el navegador).
                    if bk[3] is not None:
                        dudosa = "particion"
                    elif cab is None and (inicio is None or inicio < vs[j]["lo"]):
                        dudosa = "hora"
                    else:
                        dudosa = "solape" if len(dentro) > 1 else ""
                    previa = sospechas.setdefault(bk, {}).get(j)
                    if previa is None or (momento, orden) >= previa[:2]:
                        sospechas[bk][j] = (momento, orden, valor, rec, dudosa, dentro[0])
        if not sospechas:
            return nav, t0
        releida = False
        for bk, por_ventana in sospechas.items():
            vs = self._ventanas.get(bk) or []
            ultima = len(vs) - 1
            for j in sorted(por_ventana):
                momento, _o, valor, rec, dudosa, i = por_ventana[j]
                w, culpable = vs[j], vs[i]
                if culpable["perdida"]:
                    continue
                if j < ultima:
                    visto = vs[j + 1]["leido"]                 # la lectura previa a nuestra escritura siguiente
                else:
                    if not releida:                            # ¿sigue el navegador con lo nuestro? (solo aquí)
                        t0 = time.time()
                        try:
                            crudas = list(self._ctx.cookies() or [])
                        except Exception as exc:  # noqa: BLE001
                            self._desligar(f"no se pudo leer el contexto ({type(exc).__name__})",
                                           quitar_oyentes=False)
                            return nav, t0
                        nav = {_clave_nav(r): r for r in records_from_context(_Crudas(crudas))}
                        releida = True
                    visto = _valor(nav.get(bk))
                if visto == valor:
                    continue                                   # el navegador lo tiene (o lo tuvo): no se perdió
                if visto != w["escrito"]:
                    with self._lock:                           # siguió por su lado: no se sabe si lo pisamos
                        self._sin_verificar(w)
                    continue
                # Lo que el navegador fijó llegó (su evento) ANTES de esa lectura y ya no estaba: lo pisó una
                # escritura nuestra. Solo se repara si es inequívoco y no hubo otra escritura después.
                if dudosa in ("particion", "hora"):            # pudo no ser una pérdida: se cuenta y ya
                    with self._lock:
                        self._sin_verificar(culpable)
                    continue
                reparada = False
                if j == ultima and not dudosa:
                    jk = _clave_jar(bk)
                    with self._lock:                           # los trabajadores escriben _cambios y _base
                        base = self._base.get(jk)
                        nuevo_http = (jk in self._cambios and base is not None and len(base) > 2
                                      and base[2] > momento - _RELOJ_S)
                    # Si el HTTP trae algo posterior (o tan cercano que no se sabe), manda eso: no se repara y la
                    # pérdida queda contada.
                    if not nuevo_http:
                        reparada = self._reparar(bk, valor, rec, nav, t0, res)
                        if self._desligada is not None:
                            return nav, t0
                self._perdida(bk, culpable, reparada, res)
        return nav, t0

    def _perdida(self, bk: tuple, w: dict, reparada: bool, res: dict) -> None:
        """Cuenta un cambio del navegador que una escritura nuestra pisó. Si esa escritura era un cambio del HTTP
        contado como ``pushed``, pasa a ``conflicts`` (gana el navegador): la contabilidad sigue cuadrando."""
        with self._lock:
            w["perdida"] = True
            self._stats["overwritten"] += 1
            if reparada:
                self._stats["repaired"] += 1
                res["repaired"] += 1
            if w["http"] is not None:
                tipo, c = w["http"]
                self._stats["pushed"] -= 1
                res["conflicts"] += 1
                self._anotar_conflicto(tipo, c, bk, detected="after_write", repaired=reparada)
            else:
                log.warning("LiveSession: una reparación pisó otro cambio del navegador en la cookie %r de %s (%s)",
                            bk[0], bk[1], "reparado" if reparada else "sin reparar")

    def _reparar(self, bk: tuple, valor: Optional[str], rec: dict, nav: Dict[tuple, dict], t0: float,
                 res: dict) -> bool:
        """Vuelve a fijar en el navegador lo que él había fijado (o borrado) y la escritura pisó. Es un cambio del
        navegador visto tarde: mueve la generación (un cambio pendiente del HTTP anterior a él pierde) y el jar lo
        toma. La reparación es otra escritura: abre su propia ventana."""
        ctx = self._ctx
        actual = nav.get(bk)
        una: Any
        try:
            if valor is None:
                if actual is not None:
                    _borrar_en_contexto(ctx, actual, exacta=_otra_particion(nav, bk))
                una = actual
            else:
                una = _para_add_cookies(rec, actual)
                ctx.add_cookies([una])
            t1 = time.time()
        except Exception as exc:  # noqa: BLE001
            if _cerrado(exc):
                self._desligar(f"contexto cerrado al reparar ({type(exc).__name__})")
            else:
                log.debug("LiveSession: el navegador rechazó la reparación de una cookie")
            return False
        nuevo: Optional[dict] = None
        if valor is not None:
            nuevo = {**rec, "domain": bk[1], "path": bk[2], "httpOnly": bool(una.get("httpOnly")),
                     "secure": bool(una.get("secure"))}
            if una.get("sameSite"):
                nuevo["sameSite"] = una["sameSite"]
            nuevo.pop("partitionKey", None)
            if bk[3] is not None:
                nuevo["partitionKey"] = bk[3]
        clave = _clave_jar(bk)
        with self._lock:
            self._gen[bk] = self._gen.get(bk, 0) + 1
            self._sin_confirmar[bk] = valor
            if nuevo is None:
                nav.pop(bk, None)
                self._vistos.pop(bk, None)
                previa = self._buscar(clave) if clave is not None else None
                if previa is not None:
                    self._quitar(previa)
            else:
                nav[bk] = nuevo
                self._vistos[bk] = nuevo
                ck = cookie_from_record(nuevo)
                if ck is not None:
                    self._ceder_sin_ambito(ck)
                    self.jar.set_cookie(ck)
            self._stats["browser_changes"] += 1
            self.version += 1
            res["pulled"] += 1
            self._abrir_ventana(bk, t0, t1, _valor(actual), valor, una, None)
        return True
