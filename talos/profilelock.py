"""Candado de perfil por identidad: UN navegador por ``user-data-dir`` a la vez, entre hilos y entre procesos.

Por qué existe. Antes de lanzar, :meth:`talos.browser.TalosBrowser.context` borra los candados rancios de Chromium
(``SingletonLock``/``SingletonCookie``/``SingletonSocket`` en POSIX, ``lockfile`` en Windows) que deja un Chromium
muerto a mitad (watchdog). Borrarlos solo es seguro si NADIE más usa el perfil, y nada lo garantizaba:

* **Carrera que evita** («dos dueños del mismo perfil»): el hilo/proceso B abre la identidad mientras A la tiene
  abierta. En POSIX, B borraba el ``SingletonLock`` del Chromium VIVO de A y quedaban dos Chromium escribiendo el
  mismo perfil (cookies/leveldb corruptos). En Windows, B reventaba con ``TargetClosedError`` de Playwright sin
  decir que el perfil estaba ocupado. Con este candado, B recibe :class:`ProfileInUseError` (o espera, opt-in) y
  solo el DUEÑO del candado toca los candados de Chromium: si el SO le dio el candado, el dueño anterior murió.

Diseño:

* **Bloqueo del SO**, no archivo PID: ``msvcrt.locking`` en Windows (``LockFile``, por handle) y ``fcntl.flock`` en
  POSIX (por descripción de archivo abierta). El SO lo suelta solo cuando el proceso muere, así que no hay que
  adivinar si un PID sigue vivo (los PID se reciclan). El PID que se escribe en el archivo es SOLO diagnóstico.
* **Registro en proceso** (``_HELD``): excluye a otro HILO del mismo proceso aunque el bloqueo del SO no lo haga
  (``fcntl.lockf``/``F_SETLK`` son por proceso; ``flock`` sobre NFS se emula con ellos). También detecta la
  reentrada: el MISMO hilo que abre dos veces la misma identidad falla de inmediato, porque esperar a uno mismo es
  un interbloqueo seguro.
* **El archivo ``.talos.lock`` nunca se borra.** Borrarlo al soltar abre la carrera clásica del candado por archivo:
  A tiene el candado sobre el inodo 1; B abre la ruta (inodo 1) y espera; A suelta y borra; C crea la ruta de nuevo
  (inodo 2) y la bloquea; B bloquea el inodo 1 → B y C se creen dueños a la vez.
* En Windows se bloquea 1 byte en un desplazamiento lejano (``_LOCK_OFFSET``, más allá del contenido): los bloqueos
  de Windows son OBLIGATORIOS sobre los bytes bloqueados, y así otro proceso puede leer el PID diagnóstico.
* **Espera justa** (``fair=True``, opt-in): turno FIFO entre hilos y procesos (:class:`FairQueue`). Sin él, el que
  espera sondea con espera creciente y el que llega (o el que acaba de soltar y vuelve a pedir) prueba ya y se cuela
  («se cuela el que llega»: medido). En un perfil de identidad, los
  turnos van en ``<padre>/.<carpeta>.cola``, fuera de la carpeta (:func:`fair_queue_path`).
* **Candado hermano** (``swap_guard=True``, el de todo perfil de identidad): ``<padre>/.<carpeta>.cambio``, fuera de la
  carpeta. ``import_profile(overwrite=True)`` lo tiene mientras cambia la carpeta de sitio (dos renombres); quien abre
  un perfil lo tiene un instante, mientras crea la carpeta y prueba ``.talos.lock``. Carrera que evita («el hueco»):
  entre los dos renombres la carpeta no existe y otro proceso que abría la identidad la creaba vacía y corría sin la
  sesión de la cuenta. Con él, ese proceso espera a que termine el cambio (dentro de su ``wait_s`` y, con menos, hasta
  ``_CAMBIO_PISO_S``) y abre el perfil nuevo. Con el hermano tomado
  se termina además un cambio que un corte del proceso dejó a medias (:func:`recover_swap`). Si el padre no deja crearlo
  (de solo lectura, con la carpeta montada aparte), quien abre sigue sin él y lo avisa una vez: ahí el import tampoco
  puede tomarlo, así que no hay cambio ni hueco.
"""
from __future__ import annotations

import errno
import os
import re
import secrets
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Callable, Optional

from ._hilo import hilo_id, proceso_id
from .errors import TalosError
from .metrics import identity_label  # sin ciclo: metrics solo depende de stdlib

LOCK_NAME = ".talos.lock"
_LOCK_OFFSET = 1 << 20          # 1 MiB: muy por encima del contenido (un PID); Windows permite bloquear tras EOF
_POLL_FIRST_S = 0.05            # sondeo con espera: arranca en 50 ms…
_POLL_MAX_S = 0.5               # …y se duplica hasta un TOPE de 500 ms (no martillar el disco, reaccionar rápido)
_BUSY_ERRNOS = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
                getattr(errno, "EDEADLK", 36), getattr(errno, "EDEADLOCK", 36)}

_REGISTRY_LOCK = threading.Lock()
_HELD: dict[str, int] = {}      # ruta normalizada del candado → hilo dueño (``hilo_id``; exclusión ENTRE HILOS)
_TOMADOS: "weakref.WeakSet[ProfileLock]" = weakref.WeakSet()    # los que tienen el descriptor (para el fork)


def _olvidar_en_hijo() -> None:
    """Tras un ``fork`` (POSIX) el hijo no es dueño de ningún perfil. Heredaba ``_HELD`` (un perfil que el padre
    soltara después le seguía pareciendo ocupado, o «reentrante») y el descriptor con el ``flock``, que es de la
    descripción de archivo COMPARTIDA: un ``release()`` en el hijo (``LOCK_UN``) le quitaba el candado al padre con su
    Chromium vivo, y otro proceso podía abrir el mismo perfil. Cerrar la copia del hijo no suelta el del padre."""
    global _REGISTRY_LOCK
    _REGISTRY_LOCK = threading.Lock()   # otro hilo del padre pudo tenerlo tomado al hacer fork
    _HELD.clear()
    for lk in list(_TOMADOS):
        fd, lk._fd = lk._fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    _TOMADOS.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_olvidar_en_hijo)


class ProfileInUseError(TalosError, RuntimeError):
    """El perfil de ``identity`` lo tiene abierto otro navegador (otro hilo, otro proceso o el mismo hilo).

    Atributos: ``identity``; ``waited_s`` (cuánto se esperó); ``holder_pid`` (PID que el dueño escribió en el
    candado, solo diagnóstico y best-effort: puede ser ``None``; en un contenedor es el de SU espacio de PIDs);
    ``same_process`` (el dueño es otro hilo de este proceso, por la identidad que dejó en el candado y no por el PID);
    ``reason``: ``"locked"`` (otro dueño del candado), ``"reentrant"`` (el mismo hilo ya lo tiene abierto) o
    ``"chromium_alive"`` (el candado de Talos estaba libre pero un Chromium huérfano sigue con el perfil abierto)."""

    def __init__(self, identity: str, *, waited_s: float = 0.0, holder_pid: Optional[int] = None,
                 reason: str = "locked", same_process: bool = False):
        self.identity = identity
        self.waited_s = waited_s
        self.holder_pid = holder_pid
        self.same_process = same_process
        self.reason = reason
        # «De este proceso» no sale de comparar PIDs: dos contenedores con un volumen compartido suelen tener el mismo
        # (r12: el de otro contenedor salía como «otro hilo de este proceso» y sin su PID).
        detalle = {
            "locked": ("otro hilo de este proceso lo tiene abierto" if same_process
                       else "otro navegador (hilo o proceso) lo tiene abierto"),
            "reentrant": "este mismo hilo ya lo tiene abierto (esperar sería un interbloqueo)",
            "chromium_alive": "un Chromium huérfano sigue usándolo",
        }.get(reason, reason)
        quien = f"; dueño pid={holder_pid}" if holder_pid and not same_process else ""
        espera = f" tras esperar {waited_s:.1f} s" if waited_s > 0 else ""
        # Con Config.hide_identity el mensaje (que acaba en logs, RunResult.error y la DLQ) nombra el alias;
        # el atributo ``identity`` sigue siendo la de quien llamó.
        super().__init__(f"el perfil de la identidad {identity_label(identity)!r} está en uso: {detalle}{espera}{quien}. "
                         "Use otra identidad, cierre el otro contexto o suba Config.identity_wait_s.")


def _os_trylock(fd: int) -> bool:
    """Intenta el bloqueo EXCLUSIVO del SO sin esperar. ``True`` = obtenido; ``False`` = lo tiene otro."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in _BUSY_ERRNOS:
            return False
        raise


def _os_unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


COLA_DIR = ".talos.cola"
_COLA_VIVO_S = 0.5      # un turno refrescado hace menos de esto cuenta sin más (los vivos refrescan cada <= 0,1 s)…
_COLA_RANCIO_S = 2.0    # …entre 0,5 y 2 s se mira su candado del SO (muerto → se borra) y pasado esto no cuenta
_COLA_TURNO_S = 0.02    # quien tiene turno prueba el candado cada 20 ms (traspaso rápido)…
_COLA_ESPERA_S = 0.1    # …y quien no, refresca su turno y mira la cola cada 100 ms


_LLEGADA_MU = threading.Lock()
_ULTIMA_LLEGADA = [0]


def _reloj_de_pared_ns() -> Callable[[], int]:
    """``time.time_ns``, salvo en Windows con Python < 3.13: ahí lee ``GetSystemTimeAsFileTime``, que avanza a saltos de
    ~15,6 ms, y dos procesos que pedían turno con 1 ms de diferencia empataban y los ordenaba el PID (medido: el que
    llegó después quedaba delante en 2 a 18 de 40). Se lee entonces ``GetSystemTimePreciseAsFileTime``, el reloj que
    usa ``time.time_ns`` desde 3.13: la misma época y la misma fuente, así que los turnos de un 3.12 y un 3.13 en la
    misma carpeta se ordenan bien entre sí."""
    if sys.platform != "win32" or sys.version_info >= (3, 13):
        return time.time_ns
    try:
        import ctypes
        f = ctypes.WinDLL("kernel32").GetSystemTimePreciseAsFileTime
    except (OSError, AttributeError):
        return time.time_ns
    f.argtypes = [ctypes.POINTER(ctypes.c_uint64)]    # FILETIME: 100 ns desde 1601, dos DWORD en little-endian
    f.restype = None

    def ns() -> int:
        ft = ctypes.c_uint64()
        f(ctypes.byref(ft))
        return (ft.value - 116444736000000000) * 100
    return ns


_RELOJ_NS = _reloj_de_pared_ns()


def _marca_llegada() -> int:
    """Nanosegundos de pared ESTRICTAMENTE crecientes en el proceso (con el reloj fino de :func:`_reloj_de_pared_ns`):
    dos turnos del mismo proceso no empatan aunque el reloj no haya avanzado. Entre procesos, dos llegadas en el mismo
    tic del reloj (100 ns en Windows) quedan en un orden arbitrario (cuentan como simultáneas)."""
    with _LLEGADA_MU:
        t = max(_RELOJ_NS(), _ULTIMA_LLEGADA[0] + 1)
        _ULTIMA_LLEGADA[0] = t
        return t


class FairQueue:
    """Turno FIFO entre hilos y procesos para una espera sobre candados del SO (opt-in: ``fair=True``).

    Carrera que evita («se cuela el que llega»): sin turno, quien espera duerme cada vez más (hasta el tope del
    sondeo) y quien llega, o el que acaba de soltar y vuelve a pedir, prueba YA y gana; la espera de los que llevan
    más tiempo crece sin cota propia (solo la corta su plazo). Con turno, cada espera deja un archivo
    ``<carpeta>/.talos.cola/<ns>-<pid>-<hilo>-<azar>`` (el nombre ordena por llegada) y solo prueba si tiene menos de
    ``capacity`` turnos vivos delante. **La exclusión la sigue dando el candado del SO**: la cola solo decide quién
    PRUEBA, así que un fallo de la cola cuesta orden, nunca dos dueños. ``queue_dir`` pone la cola en otra carpeta (la
    de un perfil de identidad va fuera de él: :func:`fair_queue_path`).

    * Vivo: cada espera reescribe su marca de tiempo en cada vuelta. Refrescado hace menos de ``_COLA_VIVO_S``:
      cuenta. Entre eso y ``_COLA_RANCIO_S``: se prueba su candado del SO (lo toma el turno al crearse y el SO lo
      suelta si el proceso muere): libre = dueño muerto → se borra; tomado = vivo pero lento (CPU cargada) → cuenta.
      Más viejo: no cuenta (proceso suspendido): nadie queda detrás de un turno parado más de ``_COLA_RANCIO_S``.
    * El turno se borra al salir (``close``, en un ``finally``); si no se deja borrar queda rancio y lo barre otro.
    """

    def __init__(self, folder: "str | Path", capacity: int = 1, *, queue_dir: "str | Path | None" = None):
        self.dir = Path(queue_dir) if queue_dir is not None else Path(folder) / COLA_DIR
        self.capacity = max(1, int(capacity))
        self.dir.mkdir(parents=True, exist_ok=True)
        self.name = f"{_marca_llegada():020d}-{proceso_id()}-{threading.get_ident()}-{secrets.token_hex(3)}"
        self.path = self.dir / self.name
        self._fd: Optional[int] = None
        fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            _os_trylock(fd)                     # marca de vida: archivo nuevo, nadie más lo tiene
        except BaseException:
            os.close(fd)
            self._unlink()
            raise
        self._fd = fd
        self.refresh()

    def refresh(self) -> None:
        """Reescribe la marca de tiempo del turno (ancho fijo: sin truncar)."""
        if self._fd is None:
            return
        try:
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, f"{time.time():020.3f}\n".encode("ascii"))
        except OSError:
            pass

    def ahead(self) -> int:
        """Turnos vivos anteriores al propio (barre los de procesos muertos)."""
        try:
            nombres = os.listdir(self.dir)
        except OSError:
            return 0                            # sin cola legible se prueba (como sin turno)
        ahora = time.time()
        n = 0
        for nombre in nombres:
            if nombre >= self.name:
                continue
            p = self.dir / nombre
            try:
                with open(p, "rb") as f:
                    txt = f.read(64)
            except FileNotFoundError:
                continue
            except OSError:                     # Windows: lo están borrando o escribiendo → cuenta (conservador)
                n += 1
                continue
            try:
                edad = ahora - float(txt.split()[0])
            except (ValueError, IndexError):
                # Sin marca: recién creado o roto. Entre crear el archivo (O_EXCL) y tomar su candado el turno nuevo
                # está vacío y SIN candado: mirar el candado lo daba por muerto (se borraba o no contaba). Su edad la
                # da el archivo: el recién creado cuenta; el que murió así envejece y lo decide su candado.
                try:
                    edad = ahora - os.stat(p).st_mtime
                except FileNotFoundError:
                    continue
                except OSError:
                    edad = _COLA_VIVO_S
                if edad < -_COLA_RANCIO_S:      # reloj del archivo adelantado (disco de red): que decida su candado
                    edad = _COLA_VIVO_S
            if edad < _COLA_VIVO_S:
                n += 1
            elif edad <= _COLA_RANCIO_S:
                if not self._barrer(p, nombre):
                    n += 1
            else:
                self._barrer(p, nombre)
        return n

    def _barrer(self, p: Path, nombre: str) -> bool:
        """``True`` si el dueño del turno ``p`` murió (su candado del SO está libre); entonces lo borra."""
        partes = nombre.split("-")
        if len(partes) >= 3 and partes[1] == proceso_id():
            return False                        # de este proceso: lo borra su hilo al salir (finally). Por el PID
                                                # solo, el de otro contenedor con el mismo no se barría nunca
        try:
            fd = os.open(str(p), os.O_RDWR)
        except OSError:
            return False
        try:
            if not _os_trylock(fd):
                return False
            try:
                _os_unlock(fd)
            except OSError:
                pass
        except OSError:
            return False
        finally:
            os.close(fd)
        try:
            p.unlink()
        except OSError:
            pass
        return True

    def _unlink(self) -> None:
        for _ in range(20):
            try:
                self.path.unlink()
                return
            except FileNotFoundError:
                return
            except PermissionError:             # Windows: otro lo está leyendo en este instante
                time.sleep(0.005)
            except OSError:
                return

    def close(self) -> None:
        """Deja la cola (idempotente)."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _os_unlock(fd)
        except OSError:
            pass
        finally:
            os.close(fd)
        self._unlink()


class ProfileLock:
    """Candado exclusivo de un perfil (``<perfil>/.talos.lock``). Uso::

        lock = ProfileLock(perfil, "mi_id").acquire(wait_s=0)   # ProfileInUseError si está ocupado
        try: ...
        finally: lock.release()

    También es context manager (``with ProfileLock(...)``: adquiere sin espera).

    ``swap_guard=True`` (el perfil de una identidad: navegador e ``import_profile``): cada intento se hace con el
    candado hermano tomado (ver el docstring del módulo), y ``prepare`` (si se da) crea la carpeta en ese momento, no
    antes; con el candado de dentro obtenido se limpian los restos de un cambio cortado (:func:`recover_swap`)."""

    def __init__(self, profile_dir: "str | Path", identity: str, *, swap_guard: bool = False,
                 prepare: Optional[Callable[[], object]] = None):
        self.identity = identity
        self.path = Path(profile_dir) / LOCK_NAME
        self._key = os.path.normcase(os.path.abspath(str(self.path)))
        self._fd: Optional[int] = None
        self._swap_guard = bool(swap_guard)
        self._prepare = prepare
        self._hasta_cambio: Optional[float] = None    # hasta cuándo se espera al hermano en este acquire (monotonic)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, wait_s: float = 0.0, *, fair: bool = False, clock: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep) -> "ProfileLock":
        """Toma el candado. Ocupado → reintenta con sondeo (50 ms duplicando hasta 500 ms) hasta ``wait_s`` y luego
        lanza :class:`ProfileInUseError`. ``wait_s=0`` = un solo intento. La reentrada del mismo hilo falla YA.
        ``fair=True`` (opt-in, con ``wait_s > 0``): espera por turno FIFO entre hilos y procesos (:class:`FairQueue`).

        Con ``swap_guard``, a un cambio de carpeta en curso (el candado hermano tomado) se le espera dentro de ``wait_s``
        y, con menos, hasta ``_CAMBIO_PISO_S``, lo que tarda un cambio de verdad: así quien abre en el hueco abre el
        perfil nuevo en vez de fallar. Pasado eso, ``ProfileInUseError`` con ese motivo. Hasta r11 se le esperaba hasta
        10 s en cada intento, también con ``wait_s=0``, y fuera de ``wait_s`` (un ``wait_s=30`` llegaba a 40 s)."""
        if self._fd is not None:
            raise ProfileInUseError(self.identity, reason="reentrant")
        wait_s = max(0.0, float(wait_s or 0.0))
        self._hasta_cambio = time.monotonic() + max(wait_s, _CAMBIO_PISO_S)
        if fair and wait_s > 0:
            return self._acquire_fair(wait_s, clock, sleep)
        t0 = clock()
        delay = _POLL_FIRST_S
        while True:
            estado = self._try_acquire()
            if estado == "ok":
                return self
            if estado == "self":
                raise ProfileInUseError(self.identity, reason="reentrant")
            restante = wait_s - (clock() - t0)
            if restante <= 0 or (estado == "cambio" and time.monotonic() >= self._hasta_cambio):
                raise self._ocupado(estado, wait_s)
            sleep(min(delay, restante))
            delay = min(delay * 2, _POLL_MAX_S)

    def _ocupado(self, estado: str, wait_s: float) -> ProfileInUseError:
        if estado == "cambio":
            plazo = max(wait_s, _CAMBIO_PISO_S)
            return ProfileInUseError(self.identity, waited_s=plazo,
                                     reason="otro proceso está cambiando la carpeta del perfil")
        pid, dueño = self._dueño()
        return ProfileInUseError(self.identity, waited_s=wait_s, holder_pid=pid,
                                 same_process=dueño is not None and dueño == proceso_id())

    def _acquire_fair(self, wait_s: float, clock: Callable[[], float],
                      sleep: Callable[[float], None]) -> "ProfileLock":
        with _REGISTRY_LOCK:                    # la reentrada falla YA, sin hacer cola detrás de uno mismo
            if _HELD.get(self._key) == hilo_id():
                raise ProfileInUseError(self.identity, reason="reentrant")
        t0 = clock()
        cola = self._cola(wait_s)
        estado = "busy"
        try:
            while True:
                cola.refresh()
                pausa = _COLA_ESPERA_S
                if cola.ahead() < cola.capacity:
                    estado = self._try_acquire()
                    if estado == "ok":
                        return self
                    if estado == "self":
                        raise ProfileInUseError(self.identity, reason="reentrant")
                    pausa = _COLA_TURNO_S
                restante = wait_s - (clock() - t0)
                if restante <= 0:
                    raise self._ocupado(estado, wait_s)
                sleep(min(pausa, restante))
        finally:
            cola.close()

    def _cola(self, wait_s: float) -> FairQueue:
        """El turno de la espera justa. En un perfil de identidad (``swap_guard``) va FUERA de la carpeta, junto al
        hermano (:func:`fair_queue_path`): un turno es un archivo abierto, y en Windows uno dentro impedía renombrarla, así
        que el import con ``overwrite`` fallaba justo porque alguien esperaba a que terminara (hasta r11; en POSIX no).
        Si el padre no la deja crear (de solo lectura, con la carpeta montada aparte, donde tampoco hay cambio de carpeta),
        va dentro como antes, creada con el hermano tomado (si no, se creaba la carpeta en el hueco de un cambio)."""
        if not self._swap_guard:
            return FairQueue(self.path.parent)
        try:
            return FairQueue(self.path.parent, queue_dir=fair_queue_path(self.path.parent))
        except OSError as exc:
            if exc.errno not in _SIN_PADRE_ERRNOS:
                raise
        cambio = _tomar_cambio(self.path.parent, self.identity, ocupado_es_none=True,
                               espera_s=self._hasta_cambio - time.monotonic())
        if cambio is None:
            raise self._ocupado("cambio", wait_s)
        try:
            recover_swap(self.path.parent, self.identity, _con_hermano=True)
            if self._prepare is not None:
                self._prepare()
            return FairQueue(self.path.parent)
        finally:
            cambio.release()

    def _try_acquire(self) -> str:
        """Un intento sin espera: ``"ok"``, ``"busy"``, ``"cambio"`` (el hermano no se soltó a tiempo) o ``"self"``
        (reentrada). Con ``swap_guard``, con el candado hermano tomado: la carpeta no se crea ni se abre en el hueco de un
        cambio, y lo que un cambio cortado dejó se termina antes (sin carpeta) o se limpia después (con el candado de
        dentro ya tomado, fuera del hermano). Al hermano se le espera lo que le queda a ``acquire``."""
        if not self._swap_guard:
            return self._try_acquire_os()
        espera = self._hasta_cambio - time.monotonic() if self._hasta_cambio is not None else None
        cambio = _tomar_cambio(self.path.parent, self.identity, ocupado_es_none=True, espera_s=espera)
        if cambio is None:
            return "cambio"                     # un cambio que no termina en el plazo (proceso suspendido): ocupado
        sobrantes: list = []
        try:
            recover_swap(self.path.parent, self.identity, _con_hermano=True)
            estado = self._try_acquire_os()
            if estado == "ok":
                try:
                    sobrantes = _sobrantes(self.path.parent, self.identity)
                except BaseException:
                    self.release()
                    raise
        finally:
            cambio.release()
        if sobrantes:
            try:
                _borrar_sobrantes(self.path.parent, sobrantes)
            except BaseException:               # Ctrl+C a mitad del borrado: no quedarse con el candado sin devolverlo
                self.release()
                raise
        return estado

    def _try_acquire_os(self) -> str:
        tid = hilo_id()                         # no get_ident(): Linux lo reutiliza y un hilo nuevo era «reentrante»
        with _REGISTRY_LOCK:
            dueño = _HELD.get(self._key)
            if dueño is not None:
                return "self" if dueño == tid else "busy"
            _HELD[self._key] = tid              # reservar ANTES del SO: cierra la carrera entre hilos del proceso
        fd = None
        try:
            if self._prepare is not None:       # crea (y valida) la carpeta del perfil: con swap_guard, bajo el hermano
                self._prepare()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path), os.O_RDWR | os.O_CREAT, 0o600)   # no heredable (PEP 446)
            if not _os_trylock(fd):
                os.close(fd)
                fd = None
                self._unregister()
                return "busy"
        except BaseException:
            if fd is not None:
                os.close(fd)
            self._unregister()
            raise
        self._fd = fd
        _TOMADOS.add(self)
        try:                                    # solo diagnóstico (ProfileInUseError), best-effort: «pid proceso_id»
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()} {proceso_id()}\n".encode("ascii"))
        except OSError:
            pass
        return "ok"

    def _unregister(self) -> None:
        """Deshace la reserva propia (solo la llama el hilo que la hizo, antes de que nadie más pudiera entrar)."""
        with _REGISTRY_LOCK:
            _HELD.pop(self._key, None)

    def holder_pid(self) -> Optional[int]:
        """PID que escribió el dueño actual (diagnóstico; ``None`` si no se pudo leer). NUNCA decide vitalidad."""
        return self._dueño()[0]

    def _dueño(self) -> "tuple[Optional[int], Optional[str]]":
        """``(pid, proceso_id)`` que dejó el dueño actual; ``None`` lo que no se pudo leer (un candado de antes de r12
        solo trae el PID). Para el diagnóstico y el plazo del inicio de sesión (account): NUNCA decide vitalidad."""
        try:
            partes = self.path.read_text(encoding="ascii", errors="ignore").split()
        except OSError:
            return None, None
        pid = int(partes[0]) if partes and partes[0].isdigit() else None
        return pid, (partes[1] if pid is not None and len(partes) > 1 else None)

    def release(self) -> None:
        """Suelta el candado (idempotente). Primero el SO y luego el registro: cuando el registro queda libre, el
        bloqueo del SO también lo está (otro hilo que entre justo entonces no ve un «ocupado» falso)."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        _TOMADOS.discard(self)
        try:
            try:
                _os_unlock(fd)
            except OSError:
                pass                            # cerrar el descriptor suelta el bloqueo igual
            finally:
                os.close(fd)
        finally:
            with _REGISTRY_LOCK:
                _HELD.pop(self._key, None)

    def __enter__(self) -> "ProfileLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()

    @classmethod
    def _en_archivo(cls, path: "str | Path", identity: str) -> "ProfileLock":
        """El mismo candado sobre otro archivo (el hermano ``.<carpeta>.cambio``)."""
        lk = cls(Path(path).parent, identity)
        lk.path = Path(path)
        lk._key = os.path.normcase(os.path.abspath(str(lk.path)))
        return lk


# ---- el cambio de carpeta de import_profile(overwrite=True) ---------------------------------------------------------
# ``session._reemplazar_carpeta`` arma la carpeta nueva en ``.<carpeta>.imp-<marca>``, aparta la vieja a
# ``.<carpeta>.viejo-<marca>``, pone la nueva en su sitio y borra la vieja. Dentro de la nueva deja ``.talos.imp-<marca>``
# (se va con ella en el segundo renombre, que es atómico): así se sabe que ``<carpeta>`` es la que salió de ese cambio y
# no una que otro creó después. Lo que un import descarta pasa por ``.<carpeta>.descarte-<marca>`` antes de borrarse.
SWAP_MARK = ".talos.imp-"
# Ficha al azar que cada import deja en la carpeta que llena (la nueva de un cambio, o la de una identidad nueva) y que
# se queda en ella: con el inodo dice si la carpeta de una ruta es la misma que antes (:func:`_id_carpeta`). No viaja en
# el zip ni se extrae de él.
GEN_NAME = ".talos.gen"
_SWAP_SUFFIX = ".cambio"
_SWAP_PARTS = ("imp", "viejo", "descarte")
_MARCA_RE = re.compile(r"[0-9a-f]{8}")
_CAMBIO_ESPERA_S = 10.0         # tope de espera del hermano: lo tienen instantes (dos renombres, o un mkdir y un intento)
# Quien abre (ProfileLock.acquire) espera al hermano dentro de su wait_s y, con menos, hasta esto: lo que tarda un cambio
# de verdad. En Windows, sus dos renombres reintentan un PermissionError hasta 2 s cada uno
# (session._RENOMBRE_ESPERA_S, un antivirus); en POSIX son un intento. Más 2 s de margen (fsync, máquina cargada).
_CAMBIO_PISO_S = 6.0 if os.name == "nt" else 2.0
_COLA_SUFFIX = ".cola"
# El padre no deja crear la cola del perfil a su lado: de solo lectura (la carpeta montada aparte) o un archivo con ese
# nombre. Entonces va dentro, como antes de r11 (ProfileLock._cola).
_SIN_PADRE_ERRNOS = {errno.EROFS, errno.EACCES, errno.EPERM, errno.EEXIST, errno.ENOTDIR}
_AVISADOS: set = set()          # restos raros ya avisados en este proceso (una vez por perfil y combinación)


def swap_lock_path(profile_dir: "str | Path") -> Path:
    """``<padre>/.<carpeta>.cambio``: el candado hermano del perfil (no se borra nunca, como ``.talos.lock``)."""
    p = Path(profile_dir)
    return p.parent / f".{p.name}{_SWAP_SUFFIX}"


def fair_queue_path(profile_dir: "str | Path") -> Path:
    """``<padre>/.<carpeta>.cola``: los turnos de la espera justa de un perfil de identidad (desde r11), fuera de la
    carpeta para que el import pueda renombrarla mientras alguien espera. Queda, vacía, como el hermano. Un proceso de
    antes de r11 deja los suyos en ``<carpeta>/.talos.cola``: con los dos a la vez no se ordenan entre sí (la exclusión
    la sigue dando el candado del SO)."""
    p = Path(profile_dir)
    return p.parent / f".{p.name}{_COLA_SUFFIX}"


def swap_sibling(profile_dir: "str | Path", part: str, marca: str) -> Path:
    """``<padre>/.<carpeta>.<part>-<marca>`` (``part``: ``imp``, ``viejo`` o ``descarte``)."""
    p = Path(profile_dir)
    return p.parent / f".{p.name}.{part}-{marca}"


def _largo(p: "str | Path") -> Path:
    from .session import _largo as largo    # perezoso: session importa este módulo
    return largo(p)


def fsync_dir(d: "str | Path") -> None:
    """POSIX: lleva al disco las entradas de ``d`` (un renombre que sobreviva a un corte de luz). En Windows, nada."""
    if os.name == "nt":
        return
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _id_carpeta(p: "str | Path") -> Optional[tuple]:
    """``(st_dev, st_ino, ficha)`` de la carpeta ``p``: cambia si otra carpeta toma su sitio (los renombres de
    ``import_profile(overwrite=True)``). La ficha es el contenido de :data:`GEN_NAME` (``b""`` si no hay), que cada
    cambio escribe al azar en la nueva: el inodo solo no basta, porque POSIX reutiliza el de la carpeta que se borró y
    dos cambios seguidos le devolvían a la ruta el inodo de antes. ``None`` si no existe. Sin inodo (0: FAT, algunos
    montajes de red) la distingue la ficha: todo import deja una, también el que llena una identidad nueva (r10: antes
    era ``None`` sin ficha y no se comparaba)."""
    raiz = _largo(p)
    try:
        st = os.stat(raiz)
    except OSError:
        return None
    try:
        with open(raiz / GEN_NAME, "rb") as f:
            ficha: Optional[bytes] = f.read(64)
    except FileNotFoundError:
        ficha = b""
    except OSError:
        ficha = None                      # no se pudo leer: nunca igual a una leída (a lo sumo, un cambio que no fue)
    return (st.st_dev, st.st_ino, ficha)


class _SinHermano:
    """El hermano no se puede crear (``storage_dir`` de solo lectura con la carpeta del perfil montada aparte, o un
    nombre ocupado por una carpeta): ahí tampoco hay cambio de carpeta posible (el import no crea sus hermanas ni toma
    el hermano), así que quien abre sigue como antes de i4. Se avisa una vez."""

    def release(self) -> None:
        pass


def _tomar_cambio(profile_dir: "str | Path", identity: str, *, ocupado_es_none: bool = False,
                  espera_s: Optional[float] = None) -> "Optional[ProfileLock]":
    """Toma el candado hermano esperando hasta ``_CAMBIO_ESPERA_S`` (sondeo de 2 a 50 ms: lo tienen instantes), o hasta
    ``espera_s`` si es menos (lo que le queda a ``ProfileLock.acquire``; 0 = un intento). Sin obtenerlo: ``None`` con
    ``ocupado_es_none`` (quien abre), si no :class:`ProfileInUseError` (el import). Si no se puede crear: quien abre
    sigue sin él (:class:`_SinHermano`) y al import le sube el ``OSError``; si existe y no se puede abrir en todo el
    plazo (``_CAMBIO_ESPERA_S``: es un error, no un «ocupado»), a los dos les sube el ``OSError``."""
    lk = ProfileLock._en_archivo(swap_lock_path(profile_dir), identity)
    ahora = time.monotonic()
    fin = ahora + _CAMBIO_ESPERA_S
    fin_ocupado = fin if espera_s is None else ahora + max(0.0, min(espera_s, _CAMBIO_ESPERA_S))
    pausa = 0.002
    while True:
        try:
            estado = lk._try_acquire_os()
        except OSError as exc:
            if os.path.isfile(_largo(lk.path)):
                # Existe y no se abre ahora (antivirus, sin descriptores libres): no se sigue sin él; se reintenta en el
                # plazo y, si no, sube el error de verdad (no un «ocupado» que no es).
                if time.monotonic() >= fin:
                    raise
                estado = "error"
            elif not ocupado_es_none:
                raise
            else:
                estado, error = "sin_hermano", type(exc).__name__
        if estado == "sin_hermano":
            clave = ("sin_hermano", lk._key)
            if clave not in _AVISADOS:
                _AVISADOS.add(clave)
                import logging

                from .metrics import get_logger, log_kv
                log_kv(get_logger("talos.session"), logging.WARNING, "profile_swap_lock_unavailable",
                       identity=identity_label(identity), entries=lk.path.name, error=error)
            return _SinHermano()  # type: ignore[return-value]
        if estado == "ok":
            return lk
        if estado == "self":                # nadie lo pide con él tomado: sería un error de Talos, no esperar
            raise ProfileInUseError(identity, reason="reentrant")
        if estado == "busy" and time.monotonic() >= fin_ocupado:
            if ocupado_es_none:
                return None
            raise ProfileInUseError(identity, waited_s=_CAMBIO_ESPERA_S,
                                    reason="otro proceso está cambiando la carpeta del perfil")
        resto = (fin_ocupado if estado == "busy" else fin) - time.monotonic()
        time.sleep(max(0.0, min(pausa, resto)))
        pausa = min(pausa * 2, 0.05)


def _hermanas(profile_dir: Path) -> dict:
    """``marca → {partes}`` de las carpetas hermanas que deja un cambio (``.<carpeta>.imp-<marca>``, ...)."""
    pre = f".{profile_dir.name}."
    try:
        with os.scandir(_largo(profile_dir.parent)) as it:
            nombres = [e.name for e in it if e.name.startswith(pre)]
    except OSError:
        return {}
    out: dict = {}
    for n in nombres:
        parte, _, marca = n[len(pre):].partition("-")
        if parte in _SWAP_PARTS and _MARCA_RE.fullmatch(marca):
            out.setdefault(marca, set()).add(parte)
    return out


def _log_cambio(nivel: int, evento: str, identity: str, nombres) -> None:
    from .metrics import get_logger, log_kv
    log_kv(get_logger("talos.session"), nivel, evento, identity=identity_label(identity),
           entries=",".join(sorted(nombres)))


def _avisar_restos(profile_dir: Path, identity: str, grupos: dict, motivo: str) -> None:
    """Restos que no se sabe interpretar: no se tocan (RN-02). Aviso con los NOMBRES (sin contenido), una vez."""
    import logging
    nombres = sorted(f".{profile_dir.name}.{p}-{m}" for m, partes in grupos.items() for p in partes)
    clave = (os.path.normcase(os.path.abspath(str(profile_dir))), tuple(nombres), motivo)
    if clave in _AVISADOS:
        return
    _AVISADOS.add(clave)
    from .metrics import get_logger, log_kv
    log_kv(get_logger("talos.session"), logging.WARNING, "profile_swap_leftovers", identity=identity_label(identity),
           entries=",".join(nombres), reason=motivo)


def _poner_marca(carpeta: Path, marca: str) -> None:
    fd = os.open(str(_largo(carpeta / f"{SWAP_MARK}{marca}")), os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0),
                 0o600)
    os.close(fd)


def recover_swap(profile_dir: "str | Path", identity: str, *, _con_hermano: bool = False) -> None:
    """Termina un cambio de carpeta que un corte del proceso dejó a medias, si falta ``<carpeta>``. Con el candado
    hermano tomado (lo toma si no se dice ``_con_hermano``): así ningún cambio está en marcha, porque el que cambia lo
    tiene durante los dos renombres.

    * ``.viejo-<m>`` y ``.imp-<m>``: el corte fue entre los dos renombres; la nueva está entera (el primer renombre solo
      ocurre después de armarla) → se pone en su sitio, y la vieja se borra (con la marca). También si hay además otras
      ``.viejo-`` sin su ``.imp-``: son restos de cambios anteriores que no se pudieron borrar y no se tocan (antes, con
      ellas se abría un perfil vacío).
    * Solo ``.viejo-<m>``: falló la vuelta atrás → la vieja vuelve a su sitio.
    * Varias ``.viejo-`` sin un único par: no se adivina. Aviso ``profile_swap_leftovers`` (nombres, sin contenido).
    * Sin ``.viejo-`` (solo ``.imp-`` o ``.descarte-``): copias del zip; se borran cuando haya carpeta.

    Lo que sobra con ``<carpeta>`` se borra con el candado del perfil tomado: en ``ProfileLock`` con ``swap_guard`` al
    abrir y aquí (export, import) tras terminar un cambio, si se obtiene sin esperar. Si un renombre falla,
    :class:`ProfileInUseError` (antes que abrir un perfil vacío)."""
    prof = Path(profile_dir)
    if not _con_hermano:
        if not _hermanas(prof) or os.path.lexists(_largo(prof)):
            # Nada que terminar: no se toma el hermano (ni se crea storage_dir: un import que falla después, por la
            # clave, no deja nada; ni se abre para escribir en un storage_dir de solo lectura, donde export_profile
            # esperaba 10 s y fallaba con OSError). Con la carpeta en su sitio lo que sobra lo limpia quien abre. Un
            # cambio que empiece ahora lo ordena el candado de quien llama.
            return
        cambio = _tomar_cambio(prof, identity, ocupado_es_none=True)
        if cambio is None:
            raise ProfileInUseError(identity, waited_s=_CAMBIO_ESPERA_S,
                                    reason="otro proceso está cambiando la carpeta del perfil")
        dentro, sobrantes = None, []
        try:
            recover_swap(prof, identity, _con_hermano=True)
            if os.path.lexists(_largo(prof)) and _hermanas(prof):
                lk = ProfileLock(prof, identity)
                if lk._try_acquire_os() == "ok":
                    dentro = lk
                    sobrantes = _sobrantes(prof, identity)
        except BaseException:
            if dentro is not None:
                dentro.release()
            raise
        finally:
            cambio.release()
        if dentro is not None:
            try:
                _borrar_sobrantes(prof, sobrantes)
            finally:
                dentro.release()
        return
    raiz = _largo(prof)
    if os.path.lexists(raiz):
        return
    grupos = _hermanas(prof)
    viejas = [m for m, partes in grupos.items() if "viejo" in partes]
    if not viejas:
        return
    pares = [m for m in viejas if "imp" in grupos[m]]
    if len(pares) == 1:
        m = pares[0]            # el cambio cortado entre los renombres; otras .viejo- (restos que no se borraron) quedan
    elif len(viejas) == 1:
        m = viejas[0]
    else:
        _avisar_restos(prof, identity, grupos, "sin carpeta y con varias .viejo-")
        return
    import logging
    try:
        if "imp" in grupos[m]:
            nueva = swap_sibling(prof, "imp", m)
            _poner_marca(_largo(nueva), m)          # (un import de antes de i4 no la dejaba) la vieja se borrará al abrir
            os.replace(str(_largo(nueva)), str(raiz))
            fsync_dir(prof.parent)
            _log_cambio(logging.WARNING, "profile_swap_completed", identity, [nueva.name])
        else:
            vieja = swap_sibling(prof, "viejo", m)
            os.replace(str(_largo(vieja)), str(raiz))
            fsync_dir(prof.parent)
            _log_cambio(logging.WARNING, "profile_swap_rolled_back", identity, [vieja.name])
    except OSError as exc:
        raise ProfileInUseError(identity, reason="no se pudo terminar un cambio de carpeta cortado a mitad "
                                                 f"({type(exc).__name__}); vuelva a intentarlo") from None


def _sobrantes(profile_dir: Path, identity: str) -> list:
    """Con ``<carpeta>`` y su candado tomado: lo que sobra de cambios terminados o cortados, para borrar.

    * ``.imp-<m>`` sin ``.viejo-<m>``: el cambio no llegó a hacerse; es una copia del zip (nada único) → se borra.
    * ``.viejo-<m>`` sin ``.imp-<m>`` y con ``<carpeta>/.talos.imp-<m>``: el cambio terminó → se borra la vieja.
    * ``.descarte-<m>``: lo que un import ya descartaba → se borra.
    * ``<carpeta>/.talos.imp-<m>`` sin ``.viejo-<m>``: la vieja ya se borró (corte antes de quitar la marca) → se quita.
    * ``.viejo-<m>`` sin la marca (la carpeta la creó otro, p. ej. en el hueco de un Talos de antes de i4) o con
      ``.imp-<m>`` a la vez: no se adivina; aviso y se deja (la vieja puede ser la única copia de la cuenta)."""
    grupos = _hermanas(profile_dir)
    out, raros = [], {}
    try:
        with os.scandir(_largo(profile_dir)) as it:
            marcas = [e.name[len(SWAP_MARK):] for e in it if e.name.startswith(SWAP_MARK)]
    except OSError:
        marcas = []
    out.extend(("marca", m) for m in marcas if "viejo" not in grupos.get(m, ()))
    for m, partes in grupos.items():
        if "descarte" in partes:
            out.append(("descarte", m))
        cambio = partes & {"imp", "viejo"}
        if cambio == {"imp"}:
            out.append(("imp", m))
        elif cambio == {"viejo"} and m in marcas:
            out.append(("viejo", m))
        elif cambio:
            raros[m] = cambio
    if raros:
        _avisar_restos(profile_dir, identity, raros, "con carpeta")
    return out


def _borrar_sobrantes(profile_dir: Path, sobrantes: list) -> None:
    """Borra lo que dio :func:`_sobrantes`. La marca de una vieja se quita DESPUÉS, y solo si la vieja ya no está: con la
    vieja a medio borrar, la marca sigue diciendo que se puede borrar."""
    import shutil
    for parte, m in sobrantes:
        if parte == "marca":
            try:
                os.unlink(str(_largo(profile_dir / f"{SWAP_MARK}{m}")))
            except OSError:
                pass
            continue
        d = _largo(swap_sibling(profile_dir, parte, m))
        shutil.rmtree(d, ignore_errors=True)
        if parte == "viejo" and not os.path.lexists(d):
            try:
                os.unlink(str(_largo(profile_dir / f"{SWAP_MARK}{m}")))
            except OSError:
                pass
