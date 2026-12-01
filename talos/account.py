"""Una cuenta, una sesión: :class:`SessionHost` es el dueño de la sesión de UNA cuenta en la máquina (caso 08).

Por qué existe. El inicio de sesión bajo demanda no tenía coordinación: si dos hilos o procesos con la misma cuenta
encontraban la sesión vencida a la vez, los dos iniciaban sesión, y en un portal con una sesión por usuario el último
tumbaba a los demás (medido en un portal real: un bucle de un navegador por contrato hizo unos 10 inicios). Aquí:

* :meth:`SessionHost.ensure_login` es de UN SOLO VUELO entre hilos (un ``_Flight`` en memoria) y entre procesos (el
  candado del SO de :mod:`talos.profilelock` en ``<cuenta>/login``). Quien llega con un inicio en curso ESPERA su
  resultado: si salió bien adopta la sesión nueva; si falló recibe :class:`LoginError` (no lanza otro: con una
  contraseña mala, N reintentos bloquean la cuenta). Quien obtiene el candado tras esperar RE-COMPRUEBA antes de
  iniciar sesión: si la sesión cambió mientras esperaba (otro proceso inició sesión), la prueba primero.
* **Política «el no dudoso no inicia sesión»**: la comprobación barata (:func:`talos.sessioncheck.check_http`) solo
  puede decir que la sesión SIRVE. Un «no» o un ``None`` pasan al navegador (:meth:`_confirm`, en la página) y solo
  un «no» del navegador lleva al inicio de sesión. Sin navegador nunca se inicia sesión (:class:`LoginRequiredError`).
* :meth:`SessionHost.lease` entrega un contexto y una pestaña con la sesión, con un TOPE de tareas simultáneas.
  Con un :class:`~talos.browser.TalosBrowser` abre un perfil del grupo de la cuenta (``<cuenta>#s0``, ``#s1``…):
  cada perfil lo usa un navegador a la vez también entre procesos, así que el grupo topa la cuenta en la máquina.
* **Reparto de la sesión renovada**: la sesión vive en un almacén por cuenta (``<cuenta>/.talos_account``, cifrado
  con DPAPI en Windows como :mod:`talos.session_cookies` y, sin DPAPI, con AES-256-GCM atado al nombre de la cuenta
  si hay clave de sellado (:mod:`talos.seal`); escritura atómica). Cada préstamo, al terminar o con
  :meth:`Lease.sync`, sube lo que SU contexto cambió y baja lo que cambiaron los demás. Playwright síncrono ata el
  contexto a su hilo, así que nadie empuja cookies a un contexto ajeno: cada uno sincroniza en su hilo.
* **Latido** (:meth:`SessionHost.start_heartbeat`): mientras no hay tareas ni inicio en curso, una petición HTTP
  cada N s con la sesión guardada; lo renovado va al almacén. Nunca inicia sesión.
* **Plazo del inicio** (``login_timeout_s``): el líder tiene ese plazo desde que toma el candado de inicio. Con
  Playwright, todo plazo de las operaciones de la pestaña del inicio (los por defecto y los explícitos, ``0``
  incluido) se recorta a lo que queda (:class:`_TopePlazo`): una operación colgada lanza al vencer, el inicio se
  abandona, se anota como fallo (``LoginTimeoutError``) y se suelta el candado. Un ``login`` que vuelve tarde NO se
  guarda. Quien espera recibe :class:`LoginTimeoutError` a lo sumo ``_GRACIA_S`` tras el plazo del líder (en este
  proceso por el vuelo; en otros, por ``<cuenta>/login/plazo``). Lo que no se puede cortar: Python puro en el hilo
  del líder (un ``time.sleep``, un bucle) y las esperas fijas (``wait_for_timeout``): ese hilo retiene el candado
  hasta que vuelve, aunque nadie lo espere ni se guarde lo que traiga.
* **En toda la máquina** (``machine_wide=True``, opt-in): cada préstamo toma un puesto con candado del SO
  (``<cuenta>/slots/s<i>``), así que el tope vale entre procesos también con un contexto propio; a lo sumo UN
  proceso late por cuenta (``<cuenta>/beat``) y su latido se salta si hay préstamos o un inicio en OTRO proceso.
  Sin el flag todo es como antes: el tope con un contexto propio y el latido valen dentro de un proceso.

Carreras que evita (cada una con su prueba en ``tests/test_account.py``):

* «N inicios simultáneos»: hilos y procesos con la sesión vencida → un solo inicio.
* «llegué tarde al vuelo»: un hilo que vio la sesión vieja y entra cuando el inicio ya terminó no inicia otro: el
  almacén cambió (``rev``) y re-comprueba.
* «fusión vieja sobre sesión nueva»: un préstamo o un latido que renovó la sesión ANTERIOR a un inicio no la escribe
  encima de la nueva (cada fusión lleva su ``epoch`` y el almacén la descarta si cambió).
* «candado huérfano»: una excepción a mitad del inicio suelta el candado (``finally``) y despierta a los que
  esperan; un proceso que muere con el candado lo pierde (lo suelta el SO) y el siguiente re-comprueba e inicia.
* «interbloqueos»: el candado de una cuenta vive en SU carpeta (dos cuentas nunca se esperan); el que inicia sesión
  no pide otro préstamo (el inicio usa el contexto que ya tiene); la reentrada del mismo hilo falla de inmediato; toda
  espera tiene plazo (:class:`LoginTimeoutError`, :class:`LeaseTimeoutError`).
* «inicio colgado»: el líder abandona al vencer su plazo (Playwright) y los que esperan no se cuelgan con él.
* «dos procesos por encima del tope» y «dos latidos a la vez» (con ``machine_wide``): puestos y latido con candado
  del SO.

Orden de candados (siempre este, nunca al revés): puesto → ``_beat_lock`` → candado de inicio → candado del almacén.
El latido toma ``_beat_lock`` y luego puestos y candado de inicio SIN esperar (si alguno está tomado se salta): así
nunca espera con algo tomado y no hay ciclo. Nada se registra con valores de cookies: solo conteos, tipos de
excepción y motivos.
"""
from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import weakref
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, ContextManager, Dict, Iterable, Iterator, List, Optional, Tuple

from .cookiesession import (TalosSession, _clave_nav, _vence_igual, apply_records_to_context, egress_tag,
                            records_from_context)
from ._hilo import proceso_id
from .profilelock import _COLA_ESPERA_S, _COLA_TURNO_S, FairQueue, ProfileInUseError, ProfileLock
from .sessioncheck import Heartbeat, LoginWhen, check_http, login_matcher
from .errors import TalosError
from .sitecookies import is_site_cookie
from .metrics import identity_label as _ver   # Config.hide_identity: el alias en los logs
from . import _marca_cuenta as _MC
from ._cierre import cerrar_pestana as _cerrar_pestana

log = logging.getLogger("talos.account")

ACCOUNTS_DIR = ".talos_accounts"     # bajo storage_dir; el punto la separa de las carpetas de identidades
STORE_FILE = ".talos_account"
_VERSION = 1
_STORE_WAIT_S = 30.0                  # el candado del almacén se toma solo para leer-modificar-escribir (ms)
_REPLACE_RETRIES = 40                 # Windows: os.replace falla mientras otro proceso tiene el archivo abierto
_REPLACE_SLEEP_S = 0.025
_GRACIA_S = 1.0                       # tras el plazo del líder, margen para que lance y suelte antes de darlo por colgado
_PLAZO_FILE = "plazo"                 # <cuenta>/login/plazo: «proceso_id fin_epoch» del líder (otros procesos lo leen)
_SONDEO_S = 0.25                      # cada cuánto mira quien espera si el líder ya venció su plazo
_SONDEO_PUESTO_MAX_S = 0.2            # sondeo de un puesto libre en la máquina: 50 ms duplicando hasta 200 ms
_HOLGURA_S = 0.1                      # un error que llega a esta distancia del plazo es del plazo (Playwright lanzó)


class AccountError(TalosError, RuntimeError):
    """Error de la sesión de una cuenta. Los mensajes nunca llevan cookies ni credenciales."""


class LoginError(AccountError):
    """El inicio de sesión falló (en este hilo, o el inicio en curso que se esperaba, de otro hilo o proceso)."""


class LoginRequiredError(AccountError):
    """La sesión no está confirmada y no hay navegador (o ``login``) para confirmarla o iniciarla."""


class LoginTimeoutError(LoginError, TimeoutError):
    """Se venció un plazo del inicio de sesión: esperando el que está en curso (de otro hilo o proceso) o el del
    propio inicio (``login_timeout_s``). Es un :class:`LoginError`: un ``except LoginError`` lo sigue atrapando."""


class LeaseTimeoutError(AccountError, TimeoutError):
    """Se venció el plazo esperando un puesto libre de la cuenta (tope de tareas simultáneas)."""


class ForeignContextError(AccountError):
    """``lease(ctx)`` / ``ensure_login(ctx)`` / ``adopt_session(ctx)`` con un contexto que
    :class:`~talos.browser.TalosBrowser` abrió para OTRA identidad, o que otra cuenta ya usó (``ctx.talos_identity``):
    ponerle la sesión de esta cuenta la dejaría en el perfil de otra (y al devolver, lo de ese perfil subiría al
    almacén de esta). Se lanza antes de tocar el contexto o el almacén."""


@dataclass(frozen=True)
class AccountSnapshot:
    """Foto del almacén de una cuenta. ``records``: cookies en formato Playwright; ``rev`` sube con CADA escritura;
    ``epoch`` sube cuando la sesión se REEMPLAZA (inicio de sesión o adopción); ``logins`` y ``attempts`` cuentan
    inicios completados e intentos terminados; ``last_error`` es el TIPO de la excepción del último intento fallido."""
    records: Tuple[dict, ...] = ()
    rev: int = 0
    epoch: int = 0
    logins: int = 0
    attempts: int = 0
    last_error: Optional[str] = None
    saved_at: float = 0.0

    def session(self) -> TalosSession:
        """Una :class:`~talos.cookiesession.TalosSession` NUEVA con estas cookies (copia: no toca el almacén)."""
        return TalosSession([dict(r) for r in self.records])


_PROPOSITO = "account"


def _seal(b: bytes, *, context: str = "", key: Any = None, guard: Optional[Path] = None) -> bytes:
    """Como las cookies de sesión: atado al nombre de la cuenta, con DPAPI en Windows; sin DPAPI, con AES-256-GCM si hay
    clave de sellado (:mod:`talos.seal`), o en claro 0600 con aviso si no."""
    from .session_cookies import _seal as seal
    return seal(b, purpose=_PROPOSITO, context=context, key=key, guard=guard, what=STORE_FILE)


def _unseal(b: bytes, *, context: str = "", key: Any = None) -> bytes:
    from .session_cookies import _unseal as unseal
    return unseal(b, purpose=_PROPOSITO, context=context, key=key)


_PATH_MU = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}
# Lo que ``SessionHost._check_ctx`` lee como un puesto o un worker de la cuenta (dígitos ASCII, como allí).
_NOMBRE_DE_PUESTO = re.compile(r"#[sw][0-9]+\Z")
# ``SessionHost._check_ctx``: leer la marca de un contexto y ponérsela si no la tiene es UNA operación (carrera «dos
# cuentas a la vez sobre el mismo contexto sin marca»: sin él, las dos leían «sin marca» y le ponían su sesión). Solo
# cubre getattr/setattr del atributo: nada lento (ni el log) va dentro.
_MARCA_MU = threading.Lock()
# Marca de respaldo de un contexto que no admite el atributo (``__slots__``, un ``__setattr__`` propio): por identidad
# del objeto (no por su ``__eq__``) y sin retenerlo (referencia débil). Se lee y escribe bajo ``_MARCA_MU``; la entrada
# la quita la referencia débil al morir el objeto, sin el candado (puede llegar en un gc con el candado tomado).
_MARCAS_FUERA: Dict[int, Tuple["weakref.ref[Any]", str]] = {}


def _soltar_marca_fuera(k: int, ref: "weakref.ref[Any]") -> None:
    e = _MARCAS_FUERA.get(k)
    if e is not None and e[0] is ref:
        _MARCAS_FUERA.pop(k, None)


def _marca_de(ctx: Any) -> Any:
    """La marca de ``ctx`` (bajo ``_MARCA_MU``): ``ctx.talos_identity`` si es texto; si no, la de respaldo; si tampoco,
    lo que tenga el atributo (``None``, o algo que no es texto: sin marca)."""
    ident = getattr(ctx, "talos_identity", None)
    if isinstance(ident, str):
        return ident
    e = _MARCAS_FUERA.get(id(ctx))
    if e is not None and e[0]() is ctx:
        return e[1]
    return ident


def _poner_marca(ctx: Any, nombre: str) -> bool:
    """Marca ``ctx`` con ``nombre`` (bajo ``_MARCA_MU``): el atributo y, si no lo admite, la marca de respaldo.
    ``False`` si tampoco admite una referencia débil (no hay dónde marcarlo)."""
    try:
        ctx.talos_identity = nombre
        if getattr(ctx, "talos_identity", None) == nombre:
            return True
    except Exception:  # noqa: BLE001 — __slots__, un setattr propio: va la de respaldo
        pass
    k = id(ctx)
    try:
        ref = weakref.ref(ctx, lambda r, k=k: _soltar_marca_fuera(k, r))
    except TypeError:
        return False
    _MARCAS_FUERA[k] = (ref, nombre)
    return True


def _leer_marcas(ctx: Any) -> Dict[str, Tuple[str, dict]]:
    """Las marcas de cuenta en el navegador (``browser_mark``): nombre de la cookie → (ficha, registro). Lanza si el
    contexto no responde: sin leerlas no se puede saber de quién es (falla cerrado)."""
    try:
        crudas = ctx.cookies([_MC.URL])
    except TypeError:                                   # un contexto sin filtro por URL (dobles de prueba)
        crudas = ctx.cookies()
    out: Dict[str, Tuple[str, dict]] = {}
    for c in crudas or []:
        f = _MC.ficha_de(c.get("name")) if _MC.es_marca(c) else None
        if f is not None:
            out[str(c.get("name"))] = (f, c)
    return out


def _de_la_cuenta(marcas: Dict[str, Tuple[str, dict]], ficha: str, nombre: str) -> set:
    """Las marcas de ``marcas`` (:func:`_leer_marcas`) de la cuenta de ``ficha`` con otro nombre que ``nombre`` (otro
    proceso, otra conexión u otro objeto de contexto de la misma cuenta, o la marca de antes, sin sufijo)."""
    return {n for n, (f, _c) in marcas.items() if f == ficha and n != nombre}


def _marcas_navegador(ctx: Any) -> set:
    """Fichas de las cuentas que marcaron ``ctx`` en el navegador (sin el sufijo de cada instancia)."""
    return {f for f, _c in _leer_marcas(ctx).values()}


# browser_mark, carrera de entrada: cuánto relee la de menor ficha esperando a que se vayan las demás (las que pierden
# quitan la suya enseguida), y cada cuánto (10 ms duplicando hasta 50 ms). Solo se espera en una carrera.
_MARCA_ESPERA_S = 0.5
_MARCA_SONDEO_S = (0.01, 0.05)


class _MarcaNav:
    """``browser_mark``: lo que UNA instancia de :class:`SessionHost` sabe de su marca en UN objeto de contexto.
    ``sufijo`` va en el nombre de su cookie (quitarla nunca quita la de otro proceso, otra instancia u otra conexión de
    la misma cuenta, que puede estar usando el contexto por ella); ``paso``: pasó con ella y sigue puesta desde
    entonces; ``uso``: pasó con ella alguna vez (otro hilo puede estar usando el contexto por ella: no la quita nunca,
    tampoco si un jar vaciado se la llevó y la vuelve a poner); ``mu`` serializa el protocolo; ``recuerda=False`` (un
    contexto sin referencia débil): no puede recordar si pasó, así que no la quita nunca (falla cerrado, como antes).
    ``gen`` sube cada vez que la pone: la misma ``gen`` y la marca puesta = puesta sin parar desde entonces."""
    __slots__ = ("mu", "sufijo", "paso", "uso", "recuerda", "gen")

    def __init__(self, recuerda: bool = True):
        self.mu = threading.Lock()
        self.sufijo = os.urandom(8).hex()
        self.paso = False
        self.uso = False
        self.recuerda = recuerda
        self.gen = 0


def _soltar_de(reg: Dict[int, Any], k: int, ref: "weakref.ref[Any]") -> None:
    e = reg.get(k)
    if e is not None and e[0] is ref:
        reg.pop(k, None)


def _cookie_marca(nombre: str, valor: str, **extra: Any) -> dict:
    return dict({"name": nombre, "value": valor, "domain": _MC.HOST, "path": "/", "secure": True, "httpOnly": True,
                 "sameSite": "Strict"}, **extra)


def _quitar_marca(ctx: Any, nombre: str) -> bool:
    """Quita UNA marca sin tocar ninguna otra cookie; ``False`` si no se pudo. Como Playwright 1.61 por dentro de
    ``clear_cookies(name=...)``: la misma cookie con ``expires`` en el pasado, que Chromium aplica de una vez (medido,
    también desde otra conexión CDP). Nunca con ``clear_cookies``: en Playwright 1.50–1.60 (y patchright de esas
    versiones) ``clear_cookies(name=...)`` lee el jar, lo vacía ENTERO y vuelve a poner lo leído; en ese hueco otra
    conexión ve el jar sin la marca de la cuenta que ya pasó y entra (medido: r8)."""
    try:
        ctx.add_cookies([_cookie_marca(nombre, "", expires=1)])
    except Exception:  # noqa: BLE001 — se mira si se fue
        pass
    return nombre not in _leer_marcas(ctx)


class _AccountStore:
    """Almacén de la sesión de una cuenta: un archivo sellado + candado (hilos: ``threading.Lock`` por ruta; procesos:
    :class:`ProfileLock` en ``<cuenta>/store``) SOLO para leer-modificar-escribir. Leer no toma candado (la escritura
    es atómica: se ve la foto vieja completa o la nueva completa)."""

    def __init__(self, folder: Path, name: str, key: Any = None):
        self.folder = folder
        self.path = folder / STORE_FILE
        self.name = name
        self._key = key                     # SealKey o None (= TALOS_SEAL_KEY / TALOS_SEAL_KEY_FILE)
        clave = os.path.normcase(os.path.abspath(str(self.path)))
        with _PATH_MU:
            self._mu = _PATH_LOCKS.setdefault(clave, threading.Lock())

    def _confundida(self) -> Optional[str]:
        """¿La carpeta ya existe con OTRO nombre que el sistema de archivos confunde con este (otra cuenta que la
        creó entre que se armó este almacén y ahora)? Devuelve ese nombre; ``None`` si es propia o aún no existe."""
        from .browser import _nombre_confundido
        return _nombre_confundido(self.folder.parent, self.folder.name)

    def read(self, *, _con_candado: bool = False) -> AccountSnapshot:
        if self._confundida() is not None:
            log.warning("almacén de la cuenta %r: la carpeta es de otra cuenta que este sistema de archivos no "
                        "distingue; se trata como vacío", _ver(self.name))
            return AccountSnapshot()
        raw = None
        for _ in range(_REPLACE_RETRIES):
            try:
                with open(self.path, "rb") as f:
                    if os.name != "nt" and hasattr(os, "getuid") and os.fstat(f.fileno()).st_uid != os.getuid():
                        log.warning("almacén de la cuenta %r es de otro usuario: se ignora", _ver(self.name))
                        return AccountSnapshot()
                    raw = f.read()
                break
            except FileNotFoundError:
                return AccountSnapshot()
            except PermissionError:          # Windows: un os.replace de otro proceso en curso
                time.sleep(_REPLACE_SLEEP_S)
            except OSError as exc:
                log.warning("almacén de la cuenta %r ilegible (%s): se trata como vacío", _ver(self.name),
                            type(exc).__name__)
                return AccountSnapshot()
        if raw is None:
            log.warning("almacén de la cuenta %r ocupado demasiado tiempo: se trata como vacío", _ver(self.name))
            return AccountSnapshot()
        try:
            claro = _unseal(raw, context=self.name, key=self._key)
            doc = json.loads(claro.decode("utf-8"))
            if not isinstance(doc, dict) or doc.get("version") != _VERSION or not isinstance(doc.get("cookies"), list):
                raise ValueError("estructura")
            snap = AccountSnapshot(records=tuple(dict(r) for r in doc["cookies"] if isinstance(r, dict)),
                                   rev=int(doc.get("rev", 0)), epoch=int(doc.get("epoch", 0)),
                                   logins=int(doc.get("logins", 0)), attempts=int(doc.get("attempts", 0)),
                                   last_error=doc.get("last_error") or None,
                                   saved_at=float(doc.get("saved_at", 0.0)))
        except Exception as exc:  # noqa: BLE001 — sin contenido en el mensaje: es material de sesión
            from .session_cookies import SessionFileError
            causa = str(exc) if isinstance(exc, SessionFileError) else type(exc).__name__   # sus mensajes son seguros
            log.warning("almacén de la cuenta %r no se pudo leer (%s): se trata como vacío", _ver(self.name), causa)
            return AccountSnapshot()
        self._reatar(raw, claro, _con_candado)
        return snap

    def _reatar(self, raw: bytes, claro: bytes, con_candado: bool) -> None:
        """Un ``TSC1D`` (DPAPI de antes del atado) recién leído queda atado al nombre de la cuenta en esta misma
        lectura (:func:`talos.session_cookies.rebind_v1`), con el candado del almacén: dentro de :meth:`transact` ya
        está tomado; fuera se intenta SIN esperar (leer no espera a nadie, y quien lo tiene escribe ya atado). El
        contenido es el mismo: no cambia ``rev``."""
        from .session_cookies import _MAGIC_DPAPI_V1, rebind_v1
        if not raw.startswith(_MAGIC_DPAPI_V1):
            return
        if con_candado:
            rebind_v1(self.path, raw, claro, purpose=_PROPOSITO, context=self.name)
            return
        if not self._mu.acquire(blocking=False):
            return
        try:
            lk = ProfileLock(self.folder / "store", f"cuenta:{self.name}:almacen")
            try:
                lk.acquire(0)
            except ProfileInUseError:
                return
            except OSError as exc:      # el SO no deja (solo lectura, en borrado...): leer no falla por un extra
                log.warning("almacén de la cuenta %r: sin candado para atar el TSC1D (%s); lo ata el siguiente guardado",
                            _ver(self.name), type(exc).__name__)
                return
            try:
                rebind_v1(self.path, raw, claro, purpose=_PROPOSITO, context=self.name)
            finally:
                lk.release()
        finally:
            self._mu.release()

    def _write(self, snap: AccountSnapshot) -> None:
        doc = {"version": _VERSION, "rev": snap.rev, "epoch": snap.epoch, "logins": snap.logins,
               "attempts": snap.attempts, "last_error": snap.last_error, "saved_at": snap.saved_at,
               "cookies": [dict(r) for r in snap.records]}
        blob = _seal(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                     context=self.name, key=self._key, guard=self.path)
        self.folder.mkdir(parents=True, exist_ok=True)
        otro = self._confundida()
        if otro is not None:
            raise AccountError(f"la cuenta {self.name!r} no tiene carpeta propia: este sistema de archivos la confunde "
                               f"con {otro!r} (no distingue mayúsculas); no se escribe su sesión ahí")
        fd, tmp = tempfile.mkstemp(prefix=STORE_FILE + ".", suffix=".tmp", dir=str(self.folder))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            for i in range(_REPLACE_RETRIES):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError:
                    if i == _REPLACE_RETRIES - 1:
                        raise
                    time.sleep(_REPLACE_SLEEP_S)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _limpiar_temporales(self, viejo_s: float = 300.0) -> None:
        """Borra temporales de una escritura que un proceso muerto dejó a medias (con el candado tomado: nadie más
        escribe; solo los de más de ``viejo_s``, por si el reloj de archivos va desfasado)."""
        try:
            for t in self.folder.glob(STORE_FILE + ".*.tmp"):
                try:
                    if time.time() - t.stat().st_mtime > viejo_s:
                        t.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def migrar_v1(self) -> str:
        """Ata el ``TSC1D`` del almacén al nombre de la cuenta (migración explícita; ver
        :meth:`SessionHost.migrate_dpapi_v1`), con el candado del almacén tomado SIN esperar."""
        from .session_cookies import _es_enlace, migrate_file_v1
        if self._confundida() is not None:     # el almacén es de la otra cuenta: atarlo a este nombre se lo quitaría
            return "error: la carpeta es de otra cuenta (el sistema de archivos confunde el nombre)"
        if _es_enlace(self.folder) or _es_enlace(self.path):     # lo que se lee es de otra carpeta
            return "error: enlace (lo que se lee es de otra carpeta); no se ata"
        with self._mu:
            lk = ProfileLock(self.folder / "store", f"cuenta:{self.name}:almacen")
            try:
                lk.acquire(0)
            except ProfileInUseError:
                return "en uso"
            except OSError as exc:
                return f"error: {type(exc).__name__}"
            try:
                return migrate_file_v1(self.path, purpose=_PROPOSITO, context=self.name, key=self._key)
            finally:
                lk.release()

    def transact(self, fn: Callable[[AccountSnapshot], Optional[AccountSnapshot]]) -> AccountSnapshot:
        """Leer-modificar-escribir atómico entre hilos y procesos. ``fn`` devuelve la foto nueva o ``None`` (nada que
        escribir). Devuelve la foto vigente al terminar."""
        with self._mu:
            lk = ProfileLock(self.folder / "store", f"cuenta:{self.name}:almacen")
            try:
                lk.acquire(_STORE_WAIT_S)
            except ProfileInUseError:
                raise AccountError(f"el almacén de la cuenta {self.name!r} sigue ocupado tras "
                                   f"{_STORE_WAIT_S:.0f} s") from None
            try:
                self._limpiar_temporales()
                cur = self.read(_con_candado=True)
                new = fn(cur)
                if new is None or new == cur:
                    return cur
                self._write(new)
                return new
            finally:
                lk.release()


def _foto(records: Iterable[dict]) -> Dict[tuple, dict]:
    return {_clave_nav(r): dict(r) for r in records or [] if isinstance(r, dict) and r.get("name")}


def _diff(base: Dict[tuple, dict], cur: Iterable[dict]) -> Tuple[List[dict], List[dict]]:
    """Lo que cambió de ``base`` a ``cur``: (altas o cambios, bajas)."""
    curd = _foto(cur)
    altas = [r for k, r in curd.items()
             if k not in base or base[k].get("value") != r.get("value")
             or not _vence_igual(base[k].get("expires"), r.get("expires"))]
    bajas = [r for k, r in base.items() if k not in curd]
    return altas, bajas


def _split_changes(changes: Iterable[dict]) -> Tuple[List[dict], List[dict]]:
    altas: List[dict] = []
    bajas: List[dict] = []
    for r in changes or []:
        (bajas if r.get("deleted") else altas).append(r)
    return altas, bajas


class _Crudas:
    def __init__(self, crudas: list):
        self._crudas = crudas

    def cookies(self) -> list:
        return self._crudas


def _leer_contexto(ctx: Any, leidas: Optional[list] = None) -> List[dict]:
    """Cookies del contexto como registros. LANZA si el contexto no responde: ``records_from_context`` devuelve
    ``[]`` ante un contexto muerto, y leer ese ``[]`` como «el navegador borró todas las cookies» borraría la sesión
    de la cuenta para todos (carrera «contexto muerto al devolver el préstamo»). Sin las cookies de
    ``Config.site_cookies`` (``ctx.talos_site_cookies``): la cuenta no las guarda. ``leidas``: lo que ya devolvió
    ``ctx.cookies()`` (``SessionHost._leer_jar``, que mira la marca en esa misma lectura)."""
    propias = getattr(ctx, "talos_site_cookies", None) or frozenset()
    crudas = [c for c in ((ctx.cookies() if leidas is None else leidas) or []) if not is_site_cookie(c, propias)]
    return records_from_context(_Crudas(crudas))


def _close_quiet(obj: Any) -> None:
    try:
        obj.close()
    except Exception:  # noqa: BLE001 — cerrar es best-effort (navegador muerto)
        pass


def _is_browser(target: Any) -> bool:
    return callable(getattr(target, "context", None)) and callable(getattr(target, "profile_dir", None))


class _TopePlazo:
    """Reemplaza el ``TimeoutSettings`` interno de Playwright de la pestaña (y del contexto) del inicio de sesión:
    todo plazo que Playwright calcula —el por defecto y el EXPLÍCITO de cada llamada, ``0`` (= sin plazo) incluido—
    se recorta a lo que queda del plazo del líder. Playwright pide el plazo a este objeto en CADA operación (también
    las de ``Locator`` y ``Frame``), así que una operación que empieza tarde recibe lo que queda, no el plazo entero.
    Al terminar el inicio se desactiva (``activo = False``) y delega tal cual: una pestaña que el inicio abrió y sigue
    viva no queda con plazos de 1 ms. Si la versión de Playwright no tiene ese atributo, no se instala nada."""

    def __init__(self, orig: Any, deadline: float):
        self._orig = orig
        self._deadline = deadline
        self.activo = True

    def _tope(self, ms: float) -> float:
        if not self.activo:
            return ms
        resto = max(1.0, (self._deadline - time.monotonic()) * 1000.0)
        return resto if (not ms or ms > resto) else ms

    def timeout(self, timeout: Optional[float] = None) -> float:
        return self._tope(self._orig.timeout(timeout))

    def navigation_timeout(self, timeout: Optional[float] = None) -> float:
        return self._tope(self._orig.navigation_timeout(timeout))

    # Playwright >= 1.62: una ``TimeoutSettings`` hija pide el plazo del padre por estos nombres internos (en 1.61 era
    # ``timeout``/``navigation_timeout``); sin ellos la pestaña que el inicio abre saltaría el tope por ``__getattr__``.
    _timeout = timeout
    _navigation_timeout = navigation_timeout

    def __getattr__(self, nombre: str) -> Any:
        return getattr(self._orig, nombre)


@contextmanager
def _plazo_playwright(objs: Iterable[Any], deadline: float) -> Iterator[int]:
    """Instala :class:`_TopePlazo` en los objetos de Playwright (pestaña, contexto) mientras dura el bloque y lo quita
    al salir. Devuelve cuántos instaló (0 con dobles de prueba o un Playwright sin ese interno)."""
    puestos = []
    for o in objs:
        impl = getattr(o, "_impl_obj", None)
        ts = getattr(impl, "_timeout_settings", None) if impl is not None else None
        if ts is None or not callable(getattr(ts, "timeout", None)) or \
                not callable(getattr(ts, "navigation_timeout", None)):
            continue
        tope = _TopePlazo(ts, deadline)
        try:
            impl._timeout_settings = tope
        except Exception:  # noqa: BLE001 — sin el tope el inicio sigue con los plazos de siempre
            continue
        puestos.append((impl, ts, tope))
    try:
        yield len(puestos)
    finally:
        for impl, ts, tope in reversed(puestos):
            tope.activo = False
            try:
                if impl._timeout_settings is tope:
                    impl._timeout_settings = ts
            except Exception:  # noqa: BLE001
                pass


def _vencido(deadline: float) -> bool:
    return time.monotonic() >= deadline - _HOLGURA_S


class _Flight:
    """Un inicio de sesión en curso en ESTE proceso: el líder lo hace, los demás esperan ``done``. ``deadline``
    (monotónico) es el plazo del líder; ``None`` mientras aún espera el candado de inicio."""
    __slots__ = ("leader", "done", "snap", "error", "error_name", "deadline")

    def __init__(self, leader: int):
        self.leader = leader
        self.done = threading.Event()
        self.snap: Optional[AccountSnapshot] = None
        self.error: Optional[BaseException] = None
        self.error_name: Optional[str] = None
        self.deadline: Optional[float] = None


class Lease:
    """Préstamo de la cuenta: ``ctx`` (contexto con la sesión), ``page`` (pestaña nueva) y ``host``. Úselo en el hilo
    que lo pidió. :meth:`sync` sube lo que este contexto renovó y baja lo que renovaron los demás (también se hace
    solo al devolver el préstamo)."""

    def __init__(self, host: "SessionHost", ctx: Any, page: Any, snap: AccountSnapshot):
        self.host = host
        self.ctx = ctx
        self.page = page
        self._epoch = snap.epoch
        self._base = self._leer()

    def _leer(self) -> Dict[tuple, dict]:
        try:
            return _foto(_leer_contexto(self.ctx))
        except Exception as _exc:  # noqa: BLE001
            log.debug("no se pudo leer el contexto; la base queda vacía (%s)", type(_exc).__name__)
            return {}

    @property
    def session(self) -> TalosSession:
        """La sesión de este contexto como :class:`~talos.cookiesession.TalosSession` (copia, para HTTP). Lleva el
        egreso de la cuenta y del contexto (``talos_egress``): ``download``/``make_fetcher`` sin ``proxy=`` lo usan;
        y la guarda SSRF del contexto (``talos_netguard``), que ese HTTP hereda."""
        s = TalosSession(list(self._leer().values()))
        s.talos_egress = self.host._egreso_sesion(self.ctx)
        s.talos_netguard = getattr(self.ctx, "talos_netguard", None)
        return s

    def sync(self) -> AccountSnapshot:
        return self.host._sync(self)


class SessionHost:
    """Dueño de la sesión de la cuenta ``name`` (ver el módulo). Parámetros:

    * ``storage_dir``: la carpeta de perfiles (``Config.storage_dir``); la cuenta vive en
      ``<storage_dir>/.talos_accounts/<name>`` (o en ``accounts_dir/<name>``).
    * ``check_url`` y ``login_when``: la página que se pide para comprobar (por HTTP y en el navegador) y cómo se
      reconoce el inicio de sesión (ver :func:`talos.sessioncheck.login_matcher`).
    * ``login(page)``: hace el inicio de sesión en esa pestaña (llenar y enviar el formulario). Se llama en el hilo
      del contexto y SOLO cuando el navegador confirmó que la sesión no sirve. Tras él se confirma de nuevo: si la
      página sigue en el inicio de sesión es :class:`LoginError` (RN-02: nunca un éxito inventado).
    * ``confirm(page) -> bool`` (opcional): reemplaza la confirmación por defecto (ir a ``check_url`` y mirar
      ``login_when`` y, si se da, el selector testigo ``logged_in_when``).
    * ``max_concurrent``: tope de préstamos simultáneos (y tamaño del grupo de perfiles).
    * ``login_timeout_s`` / ``lease_timeout_s``: plazos de espera (inicio en curso; puesto libre). ``login_timeout_s``
      es además el plazo del inicio de sesión mismo, contado desde que el líder toma el candado (ver el módulo).
    * ``machine_wide=True`` (opt-in): el tope de préstamos y el latido valen en toda la máquina (candados del SO en
      la carpeta de la cuenta). Use el mismo ``max_concurrent`` en todos los procesos de la cuenta.
    * ``fair_wait=True`` (opt-in, con ``machine_wide``): la espera de un puesto va por turno FIFO entre hilos y
      procesos (:class:`~talos.profilelock.FairQueue` en ``<cuenta>/slots``). Sin él, el que acaba de devolver un
      puesto y vuelve a pedir se cuela delante de los que esperan (medido; ver ``docs/DISENO.md`` §7).
    * ``confirm_wait`` (``"networkidle"`` por defecto): qué espera la confirmación por defecto tras ir a ``check_url``.
      ``"load"`` (opt-in) no espera a que la red quede quieta (≥0,5 s fijos por confirmación, dos por cada inicio de
      sesión): úselo si el portal decide su redirección al inicio de sesión antes del evento ``load``.
    * ``http_check=False`` apaga la comprobación barata (todo lo decide el navegador).
    * ``heartbeat_s``: si se da, arranca el latido ya (ver :meth:`start_heartbeat`).
    * ``beat_while_busy=True`` (opt-in): el latido NO se pausa por los préstamos (sí por un inicio de sesión en
      curso). Sin él, un préstamo que retiene la sesión sin pedir nada al portal más que su inactividad la pierde
      (medido con puestos siempre ocupados: 10-11 inicios en 20 s; ver ``docs/DISENO.md`` §7).
      Úselo solo si el portal NO rota la sesión en cada petición: el latido cruza las peticiones de las tareas.
    * ``seal_key`` (``Config.seal_key`` vía ``TalosBrowser.account``): clave de sellado del almacén sin DPAPI
      (:mod:`talos.seal`); ``None`` = ``TALOS_SEAL_KEY`` / ``TALOS_SEAL_KEY_FILE``, y sin ninguna, en claro 0600.
    * ``proxy``, ``http_timeout_s``, ``follow_autopost``, ``autopost_hosts``: para :func:`check_http`. ``proxy`` y
      ``require_proxy`` son además el egreso de las sesiones que entrega (``Lease.session``, :meth:`ensure_login`).
    * ``require_proxy=True`` (opt-in): sin ``proxy`` → :class:`~talos.http.EgressError` al construir (fail-closed:
      ni la comprobación ni el latido salen por la IP directa).
    * ``reject_foreign_context`` (encendido): :meth:`lease`, :meth:`ensure_login` y :meth:`adopt_session` con un
      contexto que ``TalosBrowser`` abrió para otra identidad (``ctx.talos_identity`` que no es ``name``, ni un
      puesto ``<carpeta>#s<i>`` de la cuenta, ni un worker ``<name>#w<n>`` de ``run_concurrent``) →
      :class:`ForeignContextError`, sin tocar nada. Un contexto sin marca (creado fuera de Talos, p. ej. con
      Playwright propio) lo marca con ``name`` la PRIMERA cuenta que lo usa, justo antes de ponerle o leerle la
      sesión (con el puesto ya tomado: un préstamo o un inicio que vence esperando no lo marca): otra cuenta después
      → :class:`ForeignContextError` (dos a la vez: pasa una sola). Para cambiar de cuenta en el mismo navegador use
      un contexto nuevo (o ``reject_foreign_context=False``). Un objeto que no admite el atributo (``__slots__``)
      lleva la marca fuera de él (por identidad, sin retenerlo); uno que tampoco admite una referencia débil →
      :class:`ForeignContextError` (falla cerrado). Con él, un ``name`` que acaba como un puesto o un worker
      (``cuenta-a#w1``) da ``ValueError``: ``cuenta-a`` aceptaría el contexto de esa otra cuenta. ``False`` vuelve a
      lo de antes (ni marca ni comprobación: la sesión se le pone a cualquier contexto).
    * ``browser_mark=True`` (opt-in; ``Config.account_browser_mark`` vía ``TalosBrowser.account``): con
      ``reject_foreign_context``, la marca va también en el navegador, como una cookie en ``talos-cuenta.invalid``
      (``Secure``, ``HttpOnly``, ``SameSite=Strict``; ver :mod:`talos._marca_cuenta`), y se lee al comprobar: otra
      conexión al mismo navegador (otro ``TalosBrowser`` con ``cdp_url``, en este u otro proceso) ve el contexto de
      esta cuenta como ajeno. Talos la deja fuera de todo lo que lee o guarda de cookies. Si dos cuentas la ponen a la
      vez, pasa una (ver ``_marca_navegador``).

    Para compartir UNA instancia entre los hilos del proceso use :meth:`shared` (o ``TalosBrowser.account``)."""

    _REGISTRY: Dict[str, "SessionHost"] = {}
    _REGISTRY_MU = threading.Lock()

    def __init__(self, name: str, *, storage_dir: "str | Path", check_url: str, login_when: LoginWhen,
                 login: Optional[Callable[[Any], Any]] = None, confirm: Optional[Callable[[Any], bool]] = None,
                 logged_in_when: Optional[str] = None, max_concurrent: int = 4, login_timeout_s: float = 180.0,
                 lease_timeout_s: Optional[float] = None, http_check: bool = True,
                 heartbeat_s: Optional[float] = None, proxy: Optional[str] = None, http_timeout_s: float = 15.0,
                 follow_autopost: bool = False, autopost_hosts: Iterable[str] = (),
                 accounts_dir: "str | Path | None" = None, machine_wide: bool = False,
                 require_proxy: bool = False, confirm_wait: str = "networkidle", fair_wait: bool = False,
                 beat_while_busy: bool = False, seal_key: Any = None, folder_name: Optional[str] = None,
                 reject_foreign_context: bool = True, browser_mark: bool = False):
        if not name:
            raise ValueError("la cuenta necesita un nombre: pasa name='mi_cuenta' (es la identidad del perfil)")
        if reject_foreign_context and _NOMBRE_DE_PUESTO.search(str(name)):
            # «cuenta-a#w1» es el worker 1 de «cuenta-a» (y «a#s0» su puesto 0): _check_ctx de «cuenta-a» aceptaría el
            # contexto de esa otra cuenta y le pondría su sesión.
            raise ValueError(f"el nombre de cuenta {_ver(str(name))!r} acaba como un puesto (#s<n>) o un worker (#w<n>) "
                             "de otra cuenta y su contexto se confundiría con el de ella; use otro nombre o "
                             "reject_foreign_context=False")
        from .http import resolve_egress
        resolve_egress(proxy, require_proxy=bool(require_proxy))   # EgressError antes de crear nada (fail-closed)
        self.require_proxy = bool(require_proxy)
        self.egress = egress_tag((proxy, self.require_proxy))     # (proxy, require_proxy) o None: sin política
        if int(max_concurrent) < 1:
            raise ValueError("max_concurrent debe ser >= 1")
        self.name = str(name)
        self.check_url = check_url
        self.login_when = login_when
        self._casa = login_matcher(login_when)
        self._login = login
        self._confirm_fn = confirm
        if confirm_wait not in ("networkidle", "load"):
            raise ValueError("confirm_wait debe ser 'networkidle' o 'load'")
        self.confirm_wait = confirm_wait
        self.logged_in_when = logged_in_when
        self.max_concurrent = int(max_concurrent)
        self.login_timeout_s = float(login_timeout_s)
        self.lease_timeout_s = None if lease_timeout_s is None else float(lease_timeout_s)
        self.http_check = bool(http_check)
        self._http_kw = dict(proxy=proxy, require_proxy=self.require_proxy, timeout=float(http_timeout_s),
                             follow_autopost=bool(follow_autopost), autopost_hosts=tuple(autopost_hosts or ()))
        self.folder = self.account_folder(self.name, storage_dir, accounts_dir, folder_name)
        from .seal import coerce_key
        self._store = _AccountStore(self.folder, self.name, coerce_key(seal_key, "seal_key"))
        self._mu = threading.Lock()               # _flight, _free_idx, contadores
        self._flight: Optional[_Flight] = None
        self._beat_lock = threading.Lock()        # un latido completo vs la entrada de una tarea
        self._active = 0
        self._slots = threading.BoundedSemaphore(self.max_concurrent)
        self._free_idx = set(range(self.max_concurrent))
        self.logins = 0                           # inicios de sesión que hizo ESTE objeto (diagnóstico)
        self.last_check: Tuple[Optional[bool], Optional[str]] = (None, None)
        self.heartbeat: Optional[Heartbeat] = None
        self.machine_wide = bool(machine_wide)
        self.fair_wait = bool(fair_wait)
        self.beat_while_busy = bool(beat_while_busy)
        self.reject_foreign_context = bool(reject_foreign_context)
        self.browser_mark = bool(browser_mark)    # solo cuenta con reject_foreign_context (ver _check_ctx)
        # browser_mark: el estado de la marca por objeto de contexto (sin retenerlo) y el de uno sin referencia débil
        self._marcas_nav: Dict[int, Tuple["weakref.ref[Any]", _MarcaNav]] = {}
        self._marca_nav_fija = _MarcaNav(recuerda=False)
        self._beat_owner: Optional[ProfileLock] = None   # machine_wide: candado <cuenta>/beat (este proceso late)
        self._closed = False
        if heartbeat_s:
            self.start_heartbeat(heartbeat_s)

    # ---- construcción compartida -----------------------------------------------------------------------------
    @staticmethod
    def account_folder(name: str, storage_dir: "str | Path", accounts_dir: "str | Path | None" = None,
                       folder_name: Optional[str] = None) -> Path:
        """Carpeta de la cuenta (no la crea). El nombre es DATO: nunca escapa de la carpeta de cuentas.
        ``folder_name``: otro nombre para la carpeta (``TalosBrowser.account`` pone el alias con
        ``Config.hide_identity``); el almacén sigue atado a ``name``."""
        from .browser import profile_path
        base = Path(accounts_dir) if accounts_dir is not None else Path(storage_dir) / ACCOUNTS_DIR
        return profile_path(base, str(folder_name or name))

    @classmethod
    def shared(cls, name: str, *, storage_dir: "str | Path", **kw: Any) -> "SessionHost":
        """La instancia de ESTE proceso para la cuenta (la crea la primera vez). Otra configuración para la misma
        cuenta → ``ValueError`` (dos dueños con reglas distintas no serían un solo dueño).

        El egreso (``proxy``/``require_proxy``) se compara por su efecto: no darlo y dar ``proxy=None,
        require_proxy=False`` es lo mismo. Otro egreso → ``ValueError`` (el mensaje no lleva el proxy): nunca se
        reutiliza en silencio un dueño que sale directo cuando ahora se exige proxy, ni se le cambia el egreso a uno
        que otros hilos ya usan. Para cambiarlo, ``close()`` el anterior."""
        folder = cls.account_folder(name, storage_dir, kw.get("accounts_dir"), kw.get("folder_name"))
        clave = os.path.normcase(os.path.abspath(str(folder)))
        egreso = egress_tag((kw.get("proxy"), bool(kw.get("require_proxy", False))))
        from .seal import coerce_key
        sk = coerce_key(kw.pop("seal_key", None), "seal_key")    # SealKey (se compara por su id) o nada
        if sk is not None:
            kw["seal_key"] = sk
        resto = {k: v for k, v in kw.items() if k not in ("proxy", "require_proxy")}
        with cls._REGISTRY_MU:
            h = cls._REGISTRY.get(clave)
            if h is not None and not h._closed:
                if h.name != str(name):
                    # misma carpeta para otro nombre (``normcase``: Windows no distingue mayúsculas): sería prestarle
                    # a una cuenta la sesión de otra
                    raise ValueError(f"la cuenta {name!r} cae en la misma carpeta que la cuenta {h.name!r} (este "
                                     "sistema no distingue mayúsculas): usa el mismo nombre exacto u otro distinto")
                if h._cfg != resto:
                    raise ValueError(f"la cuenta {_ver(name)!r} ya tiene un SessionHost con otra configuración")
                if h.egress != egreso:
                    raise ValueError(f"la cuenta {_ver(name)!r} ya tiene un SessionHost con otro egreso (proxy o "
                                     "require_proxy); ciérrelo (close()) antes de crear otro")
                return h
            h = cls(name, storage_dir=storage_dir, **kw)
            h._cfg = resto
            h._reg_key = clave
            cls._REGISTRY[clave] = h
            return h

    _cfg: dict = {}
    _reg_key: Optional[str] = None

    def close(self) -> None:
        """Para el latido y saca la instancia del registro (idempotente). La primera vez fuerza una recolección de
        ciclos: lo que dejaron los préstamos (páginas y contextos de Playwright) retiene handles del SO hasta que corre
        una completa (medido en ``bench/soak.py``: +74 semáforos tras cerrar)."""
        primera = not self._closed
        self._closed = True
        self.stop_heartbeat()
        with self._REGISTRY_MU:
            if self._reg_key and self._REGISTRY.get(self._reg_key) is self:
                del self._REGISTRY[self._reg_key]
        if primera:
            gc.collect()

    def __enter__(self) -> "SessionHost":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"SessionHost({_ver(self.name)!r}, max_concurrent={self.max_concurrent}, logins={self.logins})"

    # ---- estado ----------------------------------------------------------------------------------------------
    def migrate_dpapi_v1(self) -> str:
        """Migración explícita del almacén de ESTA cuenta (``.talos_account``): si es un ``TSC1D`` de antes del atado
        (que por defecto no abre, ver ``TALOS_DPAPI_REJECT_V1``), lo re-ata al nombre de la cuenta. Quien la llama
        afirma que ese archivo es de esta cuenta. Devuelve ``"atado"``, ``"sin TSC1D"``, ``"en uso"`` o
        ``"error: <causa>"``. Desde la carpeta no se sabe el nombre de la cuenta (con ``hide_identity`` va el alias),
        por eso no hay CLI para el almacén: se llama desde el objeto, que ya conoce su nombre."""
        return self._store.migrar_v1()

    def snapshot(self) -> AccountSnapshot:
        """Foto actual del almacén (cookies incluidas: no la registre)."""
        return self._store.read()

    @property
    def busy(self) -> bool:
        """¿Hay tareas o un inicio de sesión en curso en este proceso? (lo que pausa el latido)."""
        return self._active > 0 or self._flight is not None

    def adopt_session(self, source: Any) -> AccountSnapshot:
        """Reemplaza la sesión guardada por la de ``source`` (un contexto de navegador o registros), p.ej. una
        sesión iniciada a mano. Sube ``epoch``: las fusiones pendientes de la sesión anterior se descartan.

        Con un contexto y ``reject_foreign_context``, la misma comprobación que :meth:`lease` antes de leerlo: el de
        otra identidad (o el que ya usó otra cuenta) → :class:`ForeignContextError` sin tocar el almacén; uno sin
        marca queda marcado con ``name``. Una lista o tupla de registros se guarda como antes."""
        if isinstance(source, (list, tuple)):
            regs = list(source)
        else:
            self._check_ctx(source)
            regs = self._leer_jar(source)

        def _fn(cur: AccountSnapshot) -> AccountSnapshot:
            return replace(cur, records=tuple(_foto(regs).values()), rev=cur.rev + 1, epoch=cur.epoch + 1,
                           saved_at=time.time())
        return self._store.transact(_fn)

    @contextmanager
    def _busy(self, deadline: Optional[float] = None, error: type = LeaseTimeoutError) -> Iterator[None]:
        """Marca una tarea en curso (pausa el latido). Espera a un latido en vuelo, pero a lo sumo hasta ``deadline``:
        luego ``error`` (la tarea no hereda la duración del latido; carrera «latido colgado bloquea las tareas»: con
        httpx una respuesta que gotea bytes no vence el plazo por lectura y el latido puede durar mucho más que
        ``http_timeout_s``)."""
        espera = -1 if deadline is None else max(0.0, deadline - time.monotonic())
        if not self._beat_lock.acquire(timeout=espera):
            raise error(f"la cuenta {self.name!r} tiene un latido en curso que no terminó dentro del plazo")
        try:
            self._active += 1
        finally:
            self._beat_lock.release()
        try:
            yield
        finally:
            with self._beat_lock:
                self._active -= 1

    @staticmethod
    def _deadline(timeout_s: Optional[float], default: float) -> float:
        return time.monotonic() + (default if timeout_s is None else max(0.0, float(timeout_s)))

    # ---- comprobaciones --------------------------------------------------------------------------------------
    def check(self) -> Optional[bool]:
        """Comprobación barata con la sesión guardada (``True``/``False``/``None``); lo renovado va al almacén."""
        return self._quick(self._store.read(), None)

    def _quick(self, snap: AccountSnapshot, ctx: Any, deadline: Optional[float] = None) -> Optional[bool]:
        """UNA petición HTTP con la sesión del almacén. Solo su «sí» cuenta; lo renovado (con «sí») va al almacén y
        al contexto. ``None`` si está apagada, no hay sesión guardada o ya no queda plazo (``deadline``: la petición
        nunca dura más que lo que queda)."""
        if not self.http_check or not snap.records or not self.check_url:
            return None
        kw: Dict[str, Any] = dict(self._http_kw)
        if deadline is not None:
            resto = deadline - time.monotonic()
            if resto <= 0:
                return None
            kw["timeout"] = min(float(kw["timeout"]), resto)
        sess = snap.session()
        info: dict = {}
        r = check_http(sess, self.check_url, login_when=self.login_when, detail=info, **kw)
        self.last_check = (r, info.get("reason"))
        if r is True and sess.renewed:
            altas, bajas = _split_changes(sess.changes())
            self._merge(altas, bajas, epoch=snap.epoch)
            if ctx is not None:
                self._adopt(ctx, sess.changes())
        return r

    def _confirm(self, page: Any) -> bool:
        """La palabra del NAVEGADOR: ``True`` = la sesión sirve. Solo un ``False`` de aquí lleva a iniciar sesión."""
        if self._confirm_fn is not None:
            return self._confirm_fn(page) is True
        page.goto(self.check_url)
        if self.confirm_wait != "load":           # con "load" no se espera más: goto ya esperó el evento load
            try:
                page.wait_for_load_state("networkidle", timeout=5000)
            except TypeError:
                try:
                    page.wait_for_load_state("networkidle")
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001 — una página que nunca queda quieta no es un «no»
                pass
        if self._casa(str(getattr(page, "url", "") or ""), page.content() or ""):
            return False
        if self.logged_in_when:
            from .session import is_logged_in
            return is_logged_in(page, self.logged_in_when)
        return True

    @staticmethod
    def _adopt(ctx: Any, records: Iterable[dict]) -> None:
        try:
            apply_records_to_context(ctx, list(records))
        except Exception as exc:  # noqa: BLE001 — el contexto confirmará por su cuenta
            log.warning("no se pudo aplicar la sesión al contexto (%s)", type(exc).__name__)

    def _merge(self, altas: List[dict], bajas: List[dict], *, epoch: int) -> Optional[AccountSnapshot]:
        """Fusiona cambios de la sesión de la época ``epoch``. Si hubo un inicio de sesión después (otra época), los
        descarta: son de una sesión que el portal ya invalidó. ``None`` si no se pudo escribir."""
        def _fn(cur: AccountSnapshot) -> Optional[AccountSnapshot]:
            if cur.epoch != epoch:
                return None
            recs = _foto(cur.records)
            cambio = False
            for r in altas:
                r2 = {k: v for k, v in r.items() if k != "deleted"}
                k = _clave_nav(r2)
                if recs.get(k) != r2:
                    recs[k] = r2
                    cambio = True
            for r in bajas:
                if recs.pop(_clave_nav(r), None) is not None:
                    cambio = True
            if not cambio:
                return None
            return replace(cur, records=tuple(recs.values()), rev=cur.rev + 1, saved_at=time.time())
        try:
            return self._store.transact(_fn)
        except Exception as exc:  # noqa: BLE001 — perder una renovación no tumba la tarea
            log.warning("cuenta %r: no se pudo guardar la renovación (%s)", _ver(self.name), type(exc).__name__)
            return None

    # ---- inicio de sesión de un solo vuelo -----------------------------------------------------------------
    def ensure_login(self, ctx: Any = None, *, timeout_s: Optional[float] = None) -> TalosSession:
        """Deja la sesión de la cuenta lista (en ``ctx`` si se da, llamando desde su hilo) y la devuelve como
        :class:`~talos.cookiesession.TalosSession`. Inicia sesión SOLO si el navegador confirma que no sirve, y una
        sola vez entre todos los hilos y procesos que la pidan a la vez. Ver el módulo."""
        self._check_ctx(ctx, marcar=False)        # se marca en _ensure, justo antes de tocarlo (no si vence antes)
        deadline = self._deadline(timeout_s, self.login_timeout_s)
        with self._busy(deadline, LoginTimeoutError):
            s = self._ensure(ctx, deadline).session()
        s.talos_egress = self._egreso_sesion(ctx)
        s.talos_netguard = getattr(ctx, "talos_netguard", None) if ctx is not None else None   # la guarda del contexto
        return s

    def _egreso_sesion(self, ctx: Any) -> Optional[Tuple[Optional[str], bool]]:
        """Egreso de una sesión que entrega la cuenta: el proxy de la cuenta (explícito o de ``Config``) y si no el
        del contexto; exige proxy si lo exige cualquiera de los dos. ``None`` = sin política (directo, como antes)."""
        c = egress_tag(getattr(ctx, "talos_egress", None)) if ctx is not None else None
        hp, hr = self.egress or (None, False)
        cp, cr = c or (None, False)
        return egress_tag((hp or cp, hr or cr))

    def _check_ctx(self, ctx: Any, *, marcar: bool = True, deadline: Optional[float] = None) -> None:
        """``reject_foreign_context``: un contexto marcado por ``TalosBrowser`` con otra identidad no recibe la sesión
        de esta cuenta (carrera que no es de tiempo sino de dueño: «la sesión de una cuenta en el perfil de otra»). Es
        de la cuenta si su identidad es ``name``, un puesto ``<carpeta>#s<i>`` (de cualquier ``max_concurrent``) o un
        worker ``<name>#w<n>`` de ``run_concurrent`` (un clon del perfil de la cuenta).

        ``marcar=False`` (al entrar a :meth:`lease` o :meth:`ensure_login`, antes de esperar): solo comprueba. Con
        ``marcar`` (justo antes de ponerle o leerle la sesión, ya con el puesto tomado), un contexto SIN marca (creado
        fuera de Talos, o una marca que no es texto) queda marcado con ``name``: la primera cuenta que lo usa es su
        dueña y otra después → :class:`ForeignContextError`. Así un préstamo o un inicio que vence esperando no deja
        el contexto como de esta cuenta. Leer y marcar van bajo ``_MARCA_MU`` (dos cuentas a la vez: pasa una sola).
        Un objeto que no admite el atributo (``__slots__``) lleva la marca fuera (``_MARCAS_FUERA``); uno que tampoco
        admite una referencia débil → :class:`ForeignContextError` (falla cerrado).

        ``browser_mark``: además la cookie de :mod:`talos._marca_cuenta` en el navegador, que ve otra conexión CDP. Va
        fuera de ``_MARCA_MU`` (es una llamada al navegador): primero solo se lee, ANTES de marcar el objeto (uno que es
        de otra cuenta en el navegador no queda marcado con esta), y DESPUÉS de marcarlo se pone la cookie y se vuelve a
        mirar si hay la de otra cuenta. Dos cuentas que la ponen a la vez no pasan las dos, y pasa una: la de menor
        ficha espera un momento y la otra quita la suya y falla (ver :meth:`_marca_navegador`). Con la de otra cuenta y
        también una de esta (de otro proceso u otra conexión), la primera lectura no decide: decide el protocolo.
        ``deadline``: la espera de la carrera no se pasa del plazo del préstamo o del inicio de sesión."""
        if ctx is None or not self.reject_foreign_context:
            return
        with _MARCA_MU:
            ident = _marca_de(ctx)
        if isinstance(ident, str):
            self._suya(ident)
        if self.browser_mark:                     # antes de marcar el objeto: uno ajeno en el navegador no se marca
            self._marca_navegador(ctx, False)
        if not marcar:
            return
        sin_sitio = False
        with _MARCA_MU:
            ident = _marca_de(ctx)
            if not isinstance(ident, str):
                sin_sitio = not _poner_marca(ctx, self.name)
                ident = self.name
        if sin_sitio:
            raise ForeignContextError(
                f"el contexto ({type(ctx).__name__}) no admite la marca de cuenta (ni el atributo talos_identity ni "
                f"una referencia débil): otra cuenta podría ponerle su sesión sin que se note. Use un contexto de "
                f"Playwright o de TalosBrowser, o reject_foreign_context=False")
        self._suya(ident)
        if self.browser_mark:
            self._marca_navegador(ctx, True, deadline)

    def _suya(self, ident: str) -> None:
        """``ForeignContextError`` si la identidad ``ident`` no es de esta cuenta (ver :meth:`_check_ctx`)."""
        if ident == self.name:
            return
        for pre in (self.folder.name + "#s", self.name + "#w"):
            n = ident[len(pre):]
            if ident.startswith(pre) and n.isascii() and n.isdigit():
                return
        raise ForeignContextError(f"el contexto es de otra identidad ({_ver(ident)!r}), no de la cuenta "
                                  f"{_ver(self.name)!r}: su sesión quedaría en el perfil de otra cuenta. Use "
                                  "lease(browser), un contexto nuevo o de la cuenta, o reject_foreign_context=False")

    def _ficha(self) -> str:
        """La ficha de la cuenta en la marca del navegador: 32 hex de SHA-256 del nombre de su carpeta (con
        ``Config.hide_identity``, el alias con sal: la cookie no dice qué cuenta es)."""
        return hashlib.sha256(b"talos-cuenta\0" + self.folder.name.encode("utf-8", "surrogatepass")).hexdigest()[:32]

    def _estado_marca(self, ctx: Any) -> _MarcaNav:
        """El estado de la marca de esta instancia en ``ctx`` (por identidad del objeto, sin retenerlo); el fijo, que
        no recuerda, si ``ctx`` no admite una referencia débil."""
        k = id(ctx)
        with _MARCA_MU:
            e = self._marcas_nav.get(k)
            if e is not None and e[0]() is ctx:
                return e[1]
            try:
                ref = weakref.ref(ctx, lambda r, k=k, reg=self._marcas_nav: _soltar_de(reg, k, r))
            except TypeError:
                return self._marca_nav_fija
            est = _MarcaNav()
            self._marcas_nav[k] = (ref, est)
            return est

    def _error_marca_ajena(self) -> ForeignContextError:
        return ForeignContextError(f"el contexto lo usa otra cuenta en este navegador (su marca está en el navegador, "
                                   f"quizá de otra conexión CDP), no la cuenta {_ver(self.name)!r}: su sesión quedaría "
                                   "en el jar de otra cuenta. Use un contexto nuevo o de la cuenta, o "
                                   "reject_foreign_context=False")

    def _marca_navegador(self, ctx: Any, anunciar: bool, deadline: Optional[float] = None) -> Optional[int]:
        """``browser_mark``: la marca de otra cuenta en el navegador → :class:`ForeignContextError`. Sin ``anunciar``
        (al entrar, antes de esperar) solo mira. Con ``anunciar``, el protocolo, bajo el candado del estado (un hilo a la
        vez por instancia y objeto de contexto; las llamadas al navegador, fuera de ``_MARCA_MU``):

        1. Leer. Si la mía (la de mi sufijo) sigue puesta y pasé con ella: paso (una lectura, como antes).
        2. Si no, lo de antes ya no vale (se fue con un jar vaciado). Con la marca de otra cuenta y ninguna de la mía
           con otro sufijo (de otro proceso u otra conexión de la misma cuenta): fallo sin poner nada.
        3. Poner la mía si no está y releer. Sin la de otra cuenta: paso, y desde entonces no la quito nunca.
        4. Con la de otra cuenta (carrera): si mi ficha no es la menor del conjunto, quito la mía y fallo. Si es la menor,
           releo durante ``_MARCA_ESPERA_S``, porque la que pierde quita la suya enseguida; si no se va (ya había
           pasado, es de una versión de antes o murió a mitad), quito la mía y fallo. «Quito la mía» es solo la de mi
           sufijo, y solo si nunca pasé con ella en este contexto: tras un jar vaciado, la que vuelve a ponerla y pierde
           la deja (otro hilo suyo puede seguir usando el contexto), y la otra cuenta no entra. Si salgo a mitad por una
           excepción sin haber pasado (el navegador no responde, Ctrl+C o SIGTERM mientras espero), también la quito.
           Si en la primera lectura (antes de poner la mía) ya había una de mi cuenta con otro sufijo, mientras siga
           puesta no cedo por ficha: espero hasta ``2 * _MARCA_ESPERA_S`` a que la ajena se vaya. Esa de mi cuenta o
           pasó (y la ajena, que la vio, se rinde en ``_MARCA_ESPERA_S`` como mucho) o está en la carrera; si se va,
           sigo la regla de la ficha. Antes la entrada nueva de la cuenta dueña fallaba mientras la de otra
           cuenta, que llegó tarde, esperaba en vano. La espera nunca pasa de ``deadline`` (el plazo del préstamo o del
           inicio de sesión, si lo hay).

        Seguridad: pasar exige una lectura L posterior al alta A de la mía que no ve ninguna de otra cuenta, y quien
        pasa no quita la suya. Si pasaran X e Y, de cuentas distintas, L_X no vería la de Y, que está desde A_Y, así
        que L_X < A_Y; igual, L_Y < A_X. Con A_X < L_X y A_Y < L_Y queda A_X < L_X < A_Y < L_Y < A_X: imposible. Vale
        con las marcas de antes (sin sufijo: pasaban igual y nunca se quitan) y entre procesos de la misma cuenta, porque
        cada uno quita solo la suya. A-p1 pasó y A-p2 pierde contra B: A-p2 quita solo la de A-p2, y B sigue viendo la de
        A-p1 y no pasa. Por eso, en el paso 1, mientras la mía siga puesta desde que pasé, ninguna de otra cuenta que se
        vea pudo pasar. El sufijo es por objeto de contexto y no solo por instancia: si la misma instancia entra por dos
        conexiones al mismo jar y pierde por una, quitar la de esa no quita la de la otra, con la que ya pasó. Un jar
        vaciado (o una cookie desalojada) queda fuera de esto; lo cubre :meth:`_marca_sigue` antes de guardar el jar.
        También queda fuera un jar que se vacía y se vuelve a llenar con lo que tenía (la mía vuelve sin que lo sepa): lo
        hace ``clear_cookies(name=...)`` en Playwright 1.50–1.60, y con él la cuenta de otra conexión entra en el hueco y
        el paso 1 deja pasar a las dos (medido en r8 con Chromium; por eso :func:`_quitar_marca` no lo usa nunca).

        En una carrera simétrica las dos ven las dos marcas; la de mayor ficha quita la suya y la de menor pasa al verla
        irse: el contexto ya no queda de nadie. Sigue quedando de nadie si el contexto no deja quitar una cookie concreta
        (entonces la marca se queda, como antes), si una de las dos muere a mitad sin poder quitarla (``kill -9``), o
        tras un jar vaciado si las dos ya habían pasado por ese objeto de contexto (``uso``: ninguna quita la suya)."""
        mia = self._ficha()
        est = self._estado_marca(ctx)
        if not anunciar:
            marcas = _leer_marcas(ctx)
            nombre = _MC.nombre(mia, est.sufijo)
            if est.paso and nombre in marcas:
                return None                       # la decisión es del protocolo (paso 1), ya con el puesto tomado
            if any(f != mia for f, _c in marcas.values()) and not _de_la_cuenta(marcas, mia, nombre):
                raise self._error_marca_ajena()
            return None
        with est.mu:
            self._protocolo_marca(ctx, est, mia, deadline)
            return est.gen                        # con la que pasó (ver _leer_jar)

    def _protocolo_marca(self, ctx: Any, est: _MarcaNav, mia: str, deadline: Optional[float] = None) -> None:
        """Los pasos 1 a 4 de :meth:`_marca_navegador` (con ``est.mu`` tomado)."""
        nombre = _MC.nombre(mia, est.sufijo)
        marcas = _leer_marcas(ctx)
        if est.paso and nombre in marcas:
            return
        est.paso = False
        respaldo = _de_la_cuenta(marcas, mia, nombre)   # de mi cuenta, puestas antes que la mía
        if not respaldo and any(f != mia for f, _c in marcas.values()):
            raise self._error_marca_ajena()
        resuelto = False                          # pasó, o ya quitó la suya: nada que deshacer al salir
        try:
            if nombre not in marcas:
                est.gen += 1
                ctx.add_cookies([_cookie_marca(nombre, mia)])
                marcas = _leer_marcas(ctx)
            ahora = time.monotonic()
            fin, fin_respaldo = ahora + _MARCA_ESPERA_S, ahora + 2 * _MARCA_ESPERA_S
            if deadline is not None:
                fin, fin_respaldo = min(fin, deadline), min(fin_respaldo, deadline)
            espera = _MARCA_SONDEO_S[0]
            while True:
                if nombre not in marcas:          # no la guardó, o un vaciado se la llevó: sin ella no hay paso
                    resuelto = True
                    raise ForeignContextError(f"la marca de la cuenta {_ver(self.name)!r} no quedó en el navegador "
                                              "(¿un jar vaciado a la vez?): sin ella otra cuenta podría entrar. Vuelva "
                                              "a intentarlo, o use un contexto nuevo")
                ajenas = {f for f, _c in marcas.values() if f != mia}
                if not ajenas:
                    est.paso = est.uso = est.recuerda
                    resuelto = True
                    return
                respaldo &= set(marcas)
                tope = fin_respaldo if respaldo else fin
                if time.monotonic() >= tope or (not respaldo and mia > min(ajenas)):
                    resuelto = True
                    self._retirar_marca(ctx, est, nombre)
                    raise self._error_marca_ajena()
                time.sleep(max(0.0, min(espera, tope - time.monotonic())))
                espera = min(espera * 2, _MARCA_SONDEO_S[1])
                marcas = _leer_marcas(ctx)
        except BaseException:
            # Salir a mitad (el navegador no respondió, Ctrl+C o SIGTERM con graceful_signals mientras espera) sin
            # haber pasado: la suya no se queda. Antes quedaba, y otra cuenta no entraba hasta cerrar el navegador.
            if not resuelto:
                self._retirar_marca(ctx, est, nombre)
            raise

    def _retirar_marca(self, ctx: Any, est: _MarcaNav, nombre: str) -> None:
        """La que no pasó quita la suya (solo la de su sufijo, y solo si nunca pasó con ella aquí). Si no se puede, se
        queda, como antes (falla cerrado)."""
        if est.uso or not est.recuerda:
            return
        try:
            quitada = _quitar_marca(ctx, nombre)
        except Exception:  # noqa: BLE001 — el contexto no responde: la marca se queda
            quitada = False
        if not quitada:
            log.warning("cuenta %r: no se pudo quitar su marca del navegador tras no pasar la entrada; el contexto "
                        "queda sin dueño hasta borrar sus cookies", _ver(self.name))

    def _marca_sigue(self, ctx: Any) -> Optional[int]:
        """``browser_mark``: justo antes de subir al almacén lo que hay en el jar (``Lease.sync``, el inicio de sesión
        y su confirmación). Un jar vaciado entero (``clear_cookies()``, un ``login=`` que empieza limpio, «borrar datos»
        en el Chrome ajeno) se lleva la marca, y otra cuenta pudo entrar por otra conexión: su marca sin la de esta →
        :class:`ForeignContextError` (ni se sube su sesión ni se le baja la de esta). Sin ninguna, se vuelve a poner con
        el mismo protocolo (:meth:`_marca_navegador`). Con la suya puesta desde que pasó, nadie más pudo entrar.
        Devuelve la ``gen`` con la que pasó (``None`` sin ``browser_mark``); quien guarda el jar usa :meth:`_leer_jar`."""
        if self.browser_mark and self.reject_foreign_context:
            return self._marca_navegador(ctx, True)
        return None

    def _leer_jar(self, ctx: Any) -> List[dict]:
        """Lo que hay en el jar de ``ctx``, para subirlo al almacén (``Lease.sync``, el inicio de sesión y su
        confirmación, ``adopt_session``). Con ``browser_mark``: :meth:`_marca_sigue` y luego la marca se mira en la
        MISMA lectura que la sesión. Antes se comprobaba y luego se leía (o al revés en ``Lease.sync``), y en ese
        hueco un jar vaciado y otra cuenta que entraba por otra conexión dejaban su sesión en lo leído, que se guardaba
        como de esta. Si en la lectura está la mía con la ``gen`` con la que pasé, estuvo puesta sin parar desde
        entonces (solo esta instancia la pone, y al ponerla sube ``gen``): ninguna otra cuenta pasó ni puso su sesión
        en medio. Si no, lo leído no vale: otra vuelta, y luego :class:`ForeignContextError`. Un contexto sin
        referencia débil no recuerda si pasó: como antes (comprobar y leer)."""
        if not (self.browser_mark and self.reject_foreign_context):
            return _leer_contexto(ctx)
        for _ in range(2):
            gen = self._marca_sigue(ctx)
            crudas = list(ctx.cookies() or [])
            est = self._estado_marca(ctx)
            if not est.recuerda:
                return _leer_contexto(ctx, crudas)
            nombre = _MC.nombre(self._ficha(), est.sufijo)
            with est.mu:
                seguida = est.paso and est.gen == gen
            if seguida and any(_MC.es_marca(c) and str(c.get("name")) == nombre for c in crudas):
                return _leer_contexto(ctx, crudas)
        raise ForeignContextError(f"el jar de la cuenta {_ver(self.name)!r} cambió mientras se leía (¿un jar vaciado "
                                  "y otra cuenta entrando por otra conexión?): lo leído podría ser de otra cuenta y no "
                                  "se guarda")

    def _ensure(self, ctx: Any, deadline: float) -> AccountSnapshot:
        with self._mu:
            en_curso = self._flight is not None
        seen: Optional[AccountSnapshot] = None
        if not en_curso:                          # con un inicio en curso no se gasta otra petición: se espera
            seen = self._store.read()
            if ctx is not None and seen.records:  # sin sesión guardada no hay nada que ponerle (ni que marcar)
                self._check_ctx(ctx, deadline=deadline)   # comprobar y marcar justo antes de ponerle la sesión
                self._adopt(ctx, seen.records)
            if self._quick(seen, ctx, deadline) is True:
                return self._store.read()
        yo = threading.get_ident()
        while True:
            with self._mu:
                fl = self._flight
                lider = fl is None
                if lider:
                    fl = self._flight = _Flight(yo)
            assert fl is not None                 # o es el vuelo de otro hilo o el que se acaba de crear
            if not lider:
                if fl.leader == yo:
                    raise AccountError(f"ensure_login reentrante en la cuenta {self.name!r} (el login= no puede "
                                       "pedir la misma cuenta: sería esperarse a sí mismo)")
                self._wait_flight(fl, deadline)
                if isinstance(fl.error, ForeignContextError):
                    continue                      # el contexto del líder era de otra cuenta: no es un inicio fallido
                if fl.error_name is not None:
                    if isinstance(fl.error, LoginTimeoutError):
                        raise LoginTimeoutError(f"el inicio de sesión en curso de la cuenta {self.name!r} venció "
                                                "su plazo") from fl.error
                    raise LoginError(f"el inicio de sesión en curso de la cuenta {self.name!r} falló "
                                     f"({fl.error_name})") from fl.error
                if fl.snap is None:               # el líder terminó sin foto (no debería): otra vuelta
                    continue
                if ctx is not None and fl.snap.records:
                    self._check_ctx(ctx, deadline=deadline)
                    self._adopt(ctx, fl.snap.records)
                return fl.snap
            try:
                snap = self._lead(ctx, seen, deadline, fl)
                fl.snap = snap
                return snap
            except BaseException as exc:
                fl.error, fl.error_name = exc, type(exc).__name__
                raise
            finally:
                with self._mu:
                    if self._flight is fl:
                        self._flight = None
                fl.done.set()                     # SIEMPRE: nadie queda esperando a un líder que ya salió

    def _wait_flight(self, fl: _Flight, deadline: float) -> None:
        """Espera el vuelo de otro hilo hasta SU plazo o hasta el del líder más ``_GRACIA_S`` (lo que llegue antes):
        un líder colgado en Python puro no arrastra a quienes lo esperan (ni a los que llegan después)."""
        while not fl.done.is_set():
            ahora = time.monotonic()
            if fl.deadline is not None and ahora >= fl.deadline + _GRACIA_S:
                raise LoginTimeoutError(f"el inicio de sesión en curso de la cuenta {self.name!r} venció su plazo "
                                        "y no responde (sigue en el hilo del líder)")
            if ahora >= deadline:
                raise LoginTimeoutError(f"venció el plazo esperando el inicio de sesión en curso de la cuenta "
                                        f"{self.name!r}")
            fl.done.wait(min(_SONDEO_S, deadline - ahora))

    def _plazo_path(self) -> Path:
        return self.folder / "login" / _PLAZO_FILE

    def _escribir_plazo(self, plazo: float) -> None:
        """Deja a la vista de los otros procesos el plazo del líder (``proceso_id fin``, ``fin`` en tiempo de época)."""
        p = self._plazo_path()
        txt = f"{proceso_id()} {time.time() + (plazo - time.monotonic()):.3f}\n".encode("ascii")
        try:
            fd, tmp = tempfile.mkstemp(prefix=_PLAZO_FILE + ".", suffix=".tmp", dir=str(p.parent))
            with os.fdopen(fd, "wb") as f:
                f.write(txt)
            for _ in range(_REPLACE_RETRIES):
                try:
                    os.replace(tmp, p)
                    return
                except PermissionError:
                    time.sleep(_REPLACE_SLEEP_S)
            os.unlink(tmp)
        except OSError as exc:              # sin el archivo los otros procesos esperan su propio plazo (lo de antes)
            log.warning("cuenta %r: no se pudo anotar el plazo del inicio (%s)", _ver(self.name), type(exc).__name__)

    def _borrar_plazo(self) -> None:
        for _ in range(_REPLACE_RETRIES):
            try:
                self._plazo_path().unlink()
                return
            except FileNotFoundError:
                return
            except PermissionError:          # Windows: otro proceso lo está leyendo
                time.sleep(_REPLACE_SLEEP_S)
            except OSError:
                return

    def _leer_plazo(self) -> Optional[Tuple[str, float]]:
        try:
            dueño, fin = self._plazo_path().read_text(encoding="ascii").split()
            return dueño, float(fin)
        except (OSError, ValueError):
            return None

    def _tomar_inicio(self, lock: ProfileLock, deadline: float) -> None:
        """Candado de inicio (entre procesos) hasta ``deadline``. Mientras espera mira el plazo que anotó el dueño: si
        venció hace más de ``_GRACIA_S`` (un líder colgado en Python puro en otro proceso), :class:`LoginTimeoutError`
        ya, sin agotar el plazo propio. El plazo anotado solo cuenta si es del proceso que tiene el candado ahora, por
        su ``proceso_id`` y no por el PID (r12: el plazo viejo de un contenedor muerto con el mismo PID pasaba por el
        del líder de ahora)."""
        tramo = 0.0                               # el primer intento no espera: mirar el plazo anotado YA
        while True:
            resto = deadline - time.monotonic()
            try:
                lock.acquire(max(0.0, min(resto, tramo)))
                return
            except ProfileInUseError as exc:
                tramo = _SONDEO_S * 2
                quien = f" (pid {exc.holder_pid})" if exc.holder_pid else ""
                if exc.reason == "reentrant" or time.monotonic() >= deadline:
                    raise LoginTimeoutError(f"venció el plazo: otro proceso{quien} sigue iniciando sesión en la "
                                            f"cuenta {self.name!r}") from None
                pl = self._leer_plazo()
                dueño = lock._dueño()[1] if pl is not None else None
                if pl is not None and dueño is not None and pl[0] == dueño and time.time() > pl[1] + _GRACIA_S:
                    raise LoginTimeoutError(f"el inicio de sesión en curso de la cuenta {self.name!r}{quien} venció "
                                            "su plazo y no responde") from None

    def _a_tiempo(self, plazo: float, motivo: str) -> None:
        if time.monotonic() >= plazo:
            raise LoginTimeoutError(f"venció el plazo del inicio de sesión de la cuenta {self.name!r} "
                                    f"({self.login_timeout_s:g} s): {motivo}")

    def _lead(self, ctx: Any, seen: Optional[AccountSnapshot], deadline: float,
              fl: Optional[_Flight] = None) -> AccountSnapshot:
        lock = ProfileLock(self.folder / "login", f"cuenta:{self.name}:inicio")
        self._tomar_inicio(lock, deadline)
        # El plazo del inicio corre desde que se tiene el candado: login_timeout_s para confirmar, iniciar y guardar.
        plazo = time.monotonic() + self.login_timeout_s
        if fl is not None:
            fl.deadline = plazo
        try:
            self._escribir_plazo(plazo)
            snap = self._store.read()
            if seen is None or (snap.rev, snap.epoch) != (seen.rev, seen.epoch):
                # La sesión cambió mientras se esperaba (otro hilo o proceso inició sesión o la renovó): probarla
                # ANTES de iniciar otra (la carrera «llegué tarde al vuelo»).
                if ctx is not None and snap.records:
                    self._check_ctx(ctx, deadline=plazo)
                    self._adopt(ctx, snap.records)
                if self._quick(snap, ctx, plazo) is True:
                    return self._store.read()
            elif snap.attempts != seen.attempts and snap.last_error:
                if snap.last_error == LoginTimeoutError.__name__:
                    raise LoginTimeoutError(f"el inicio de sesión de otro proceso para la cuenta {self.name!r} "
                                            "venció su plazo")
                raise LoginError(f"el inicio de sesión de otro proceso para la cuenta {self.name!r} falló "
                                 f"({snap.last_error})")
            if ctx is None:
                raise LoginRequiredError(f"la sesión de la cuenta {self.name!r} no está confirmada y no hay navegador "
                                         "para confirmarla: un «no» dudoso nunca inicia sesión")
            self._a_tiempo(plazo, "no quedó tiempo para confirmar con el navegador")
            self._check_ctx(ctx, deadline=plazo)
            page = ctx.new_page()
            try:
                with _plazo_playwright((page, ctx), plazo):
                    return self._lead_page(ctx, page, snap, plazo)
            finally:
                _cerrar_pestana(page)
        finally:
            self._borrar_plazo()
            lock.release()                        # también ante una excepción a mitad (y el SO si el proceso muere)

    def _lead_page(self, ctx: Any, page: Any, snap: AccountSnapshot, plazo: float) -> AccountSnapshot:
        """Confirmar con el navegador y, solo ante su «no», iniciar sesión; todo dentro de ``plazo``."""
        try:
            sirve = self._confirm(page)
        except Exception as exc:  # noqa: BLE001 — no se pudo confirmar: es duda, no «no»
            if _vencido(plazo):
                raise LoginTimeoutError(f"venció el plazo confirmando la sesión de la cuenta {self.name!r} "
                                        f"({type(exc).__name__})") from exc
            raise AccountError(f"no se pudo confirmar la sesión de la cuenta {self.name!r} con el navegador "
                               f"({type(exc).__name__})") from exc
        if sirve:                                 # el navegador dice que sirve: NO se inicia sesión
            try:
                altas, bajas = _diff(_foto(snap.records), self._leer_jar(ctx))
            except ForeignContextError:
                raise
            except Exception:  # noqa: BLE001 — sin lectura del contexto no se toca el almacén
                altas, bajas = [], []
            nueva = self._merge(altas, bajas, epoch=snap.epoch) if (altas or bajas) else None
            return nueva or self._store.read()
        if self._login is None:
            raise LoginRequiredError(f"la sesión de la cuenta {self.name!r} no sirve y no hay login=")
        log.info("cuenta %r: el navegador confirma que la sesión no sirve → inicio de sesión", _ver(self.name))
        try:
            self._login(page)
            self._a_tiempo(plazo, "el inicio volvió tarde y no se guarda")
            if not self._confirm(page):
                raise LoginError(f"tras iniciar sesión la cuenta {self.name!r} sigue en el inicio de sesión")
            self._a_tiempo(plazo, "la confirmación volvió tarde y no se guarda")
            return self._store_login(ctx)
        except BaseException as exc:
            if self.browser_mark and isinstance(exc, ForeignContextError):
                raise                             # el jar pasó a otra cuenta (_marca_sigue): no es un inicio fallido
            if isinstance(exc, Exception) and not isinstance(exc, LoginTimeoutError) and _vencido(plazo):
                # Una operación de Playwright lanzó porque el tope la cortó al vencer el plazo: es el plazo.
                err = LoginTimeoutError(f"venció el plazo del inicio de sesión de la cuenta {self.name!r} "
                                        f"({self.login_timeout_s:g} s, {type(exc).__name__}): se abandona")
                self._record_failure(err)
                raise err from exc
            self._record_failure(exc)             # los que esperan en otros procesos comparten este resultado
            if isinstance(exc, (LoginError, LoginTimeoutError)) or not isinstance(exc, Exception):
                raise
            raise LoginError(f"el inicio de sesión de la cuenta {self.name!r} falló "
                             f"({type(exc).__name__})") from exc

    def _record_failure(self, exc: BaseException) -> None:
        nombre = type(exc).__name__

        def _fn(cur: AccountSnapshot) -> AccountSnapshot:
            return replace(cur, attempts=cur.attempts + 1, last_error=nombre, saved_at=time.time())
        try:
            self._store.transact(_fn)
        except Exception as e2:  # noqa: BLE001
            log.warning("cuenta %r: no se pudo anotar el intento fallido (%s)", _ver(self.name), type(e2).__name__)

    def _store_login(self, ctx: Any) -> AccountSnapshot:
        try:
            regs = tuple(_foto(self._leer_jar(ctx)).values())   # browser_mark: no pasó a otra cuenta en el inicio
        except ForeignContextError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise LoginError(f"la cuenta {self.name!r} inició sesión pero su contexto no deja leer las cookies "
                             f"({type(exc).__name__})") from exc
        if not regs:                              # nada que repartir: los demás volverían a iniciar sesión sin fin
            raise LoginError(f"el inicio de sesión de la cuenta {self.name!r} no dejó cookies que compartir")

        def _fn(cur: AccountSnapshot) -> AccountSnapshot:
            return replace(cur, records=regs, rev=cur.rev + 1, epoch=cur.epoch + 1, logins=cur.logins + 1,
                           attempts=cur.attempts + 1, last_error=None, saved_at=time.time())
        with self._mu:
            self.logins += 1
        try:
            snap = self._store.transact(_fn)
        except Exception as exc:  # noqa: BLE001 — el inicio sirvió: los hilos de aquí lo reciben por el vuelo
            log.error("cuenta %r: inicio de sesión hecho pero NO se pudo guardar (%s); otros procesos no lo verán",
                      _ver(self.name), type(exc).__name__)
            snap = _fn(self._store.read())
        log.info("cuenta %r: inicio de sesión completado (inicios en el almacén: %d)", _ver(self.name), snap.logins)
        return snap

    # ---- préstamos -------------------------------------------------------------------------------------------
    def slot_identity(self, i: int) -> str:
        """Identidad (perfil) del puesto ``i`` del grupo de la cuenta."""
        return f"{self.folder.name}#s{int(i)}"

    @contextmanager
    def lease(self, target: Any, *, timeout_s: Optional[float] = None) -> Iterator[Lease]:
        """Préstamo con la sesión lista: ``with host.lease(browser) as ls: ls.page.goto(...)``. ``target`` es un
        :class:`~talos.browser.TalosBrowser` (abre un perfil libre del grupo y lo cierra al devolver) o un contexto
        ya abierto (se le aplica la sesión y se abre una pestaña). Espera un puesto hasta ``timeout_s`` (default
        ``lease_timeout_s`` o ``login_timeout_s``) y luego :class:`LeaseTimeoutError`. Con ``machine_wide`` el
        puesto es un candado del SO: el tope vale entre procesos también con un contexto propio. Un contexto que
        ``TalosBrowser`` abrió para otra identidad → :class:`ForeignContextError` (``reject_foreign_context``)."""
        if not _is_browser(target):
            self._check_ctx(target, marcar=False)   # se marca en _ensure, con el puesto tomado (no si vence antes)
        por_defecto = self.lease_timeout_s if self.lease_timeout_s is not None else self.login_timeout_s
        deadline = self._deadline(timeout_s, por_defecto)
        if not self._slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise LeaseTimeoutError(f"la cuenta {_ver(self.name)!r} tiene sus {self.max_concurrent} puestos ocupados")
        try:
            with ExitStack() as puesto:
                ctx = self._open_machine(target, puesto, deadline) if self.machine_wide else None
                with self._busy(deadline, LeaseTimeoutError), ExitStack() as stack:
                    if ctx is None:
                        ctx = self._open_slot(target, stack, deadline) if _is_browser(target) else target
                    snap = self._ensure(ctx, deadline)
                    self._check_ctx(ctx, deadline=deadline)   # marcado ya si _ensure le puso la sesión; si no, aquí
                    page = ctx.new_page()
                    stack.callback(_cerrar_pestana, page)
                    ls = Lease(self, ctx, page, snap)
                    try:
                        yield ls
                    finally:
                        try:
                            ls.sync()
                        except Exception as exc:  # noqa: BLE001 — no enmascarar el resultado de la tarea
                            log.warning("cuenta %r: no se pudo sincronizar al devolver (%s)", _ver(self.name),
                                        type(exc).__name__)
        finally:
            self._slots.release()

    def _slot_lock(self, i: int) -> ProfileLock:
        return ProfileLock(self.folder / "slots" / f"s{int(i)}", f"cuenta:{self.name}:puesto{int(i)}")

    def _open_machine(self, target: Any, stack: ExitStack, deadline: float) -> Any:
        """``machine_wide``: toma un puesto ``<cuenta>/slots/s<i>`` (candado del SO, sin esperar en cada uno) y lo
        suelta al cerrar ``stack``. Con un navegador abre el perfil de ESE puesto (si lo tiene alguien fuera de la
        cuenta, suelta el puesto y prueba el siguiente). Todos ocupados → sondea (50 ms duplicando hasta 200 ms)
        hasta ``deadline`` y luego :class:`LeaseTimeoutError`. Carrera que evita: «dos procesos por encima del
        tope» (cada proceso con su semáforo dejaba pasar ``max_concurrent``)."""
        es_nav = _is_browser(target)
        espera = 0.05
        # fair_wait: turno FIFO entre hilos y procesos; solo prueba quien tiene menos de max_concurrent turnos delante.
        cola = FairQueue(self.folder / "slots", self.max_concurrent) if self.fair_wait else None
        try:
            return self._probar_puestos(target, stack, deadline, es_nav, espera, cola)
        finally:
            if cola is not None:
                cola.close()

    def _probar_puestos(self, target: Any, stack: ExitStack, deadline: float, es_nav: bool, espera: float,
                        cola: Optional[FairQueue]) -> Any:
        while True:
            turno = cola is None
            if cola is not None:
                cola.refresh()
                turno = cola.ahead() < cola.capacity
            for i in (range(self.max_concurrent) if turno else ()):
                lk = self._slot_lock(i)
                try:
                    lk.acquire(0)
                except ProfileInUseError:                 # otro préstamo (de este u otro proceso) o el latido
                    continue
                sub = ExitStack()
                sub.callback(lk.release)                  # se suelta DESPUÉS de cerrar el contexto (LIFO)
                if not es_nav:
                    stack.enter_context(sub)
                    return target
                try:
                    ctx = sub.enter_context(target.context(self.slot_identity(i), identity_wait_s=0))
                except ProfileInUseError:
                    sub.close()
                    continue
                except BaseException:
                    sub.close()
                    raise
                stack.enter_context(sub)
                return ctx
            resto = deadline - time.monotonic()
            if resto <= 0:
                raise LeaseTimeoutError(f"la cuenta {_ver(self.name)!r} tiene sus {self.max_concurrent} puestos "
                                        "ocupados en la máquina (otros procesos incluidos)")
            if cola is not None:
                time.sleep(min(_COLA_TURNO_S if turno else _COLA_ESPERA_S, resto))
                continue
            time.sleep(min(espera, resto))
            espera = min(espera * 2, _SONDEO_PUESTO_MAX_S)

    def _open_slot(self, browser: Any, stack: ExitStack, deadline: float) -> Any:
        while True:
            with self._mu:
                libres = sorted(self._free_idx)
            for i in libres:
                with self._mu:
                    if i not in self._free_idx:
                        continue
                    self._free_idx.discard(i)
                sub = ExitStack()
                sub.callback(self._free_slot, i)          # se suelta DESPUÉS de cerrar el contexto (LIFO)
                try:
                    ctx = sub.enter_context(browser.context(self.slot_identity(i), identity_wait_s=0))
                except ProfileInUseError:                 # ese perfil lo tiene otro proceso: probar el siguiente
                    sub.close()
                    continue
                except BaseException:
                    sub.close()
                    raise
                stack.enter_context(sub)
                return ctx
            if time.monotonic() >= deadline:
                raise LeaseTimeoutError(f"todos los perfiles de la cuenta {_ver(self.name)!r} están en uso (otros "
                                        "procesos)")
            time.sleep(0.1)

    def _free_slot(self, i: int) -> None:
        with self._mu:
            self._free_idx.add(i)

    def _sync(self, ls: Lease) -> AccountSnapshot:
        """Sube lo que cambió en el contexto del préstamo (de SU época) y baja lo que cambió en el almacén."""
        try:
            cur = self._leer_jar(ls.ctx)          # browser_mark: el jar no pasó a otra cuenta durante el préstamo
        except ForeignContextError:
            raise
        except Exception:  # noqa: BLE001 — contexto muerto: nada que subir ni bajar (y nada se borra)
            return self._store.read()
        altas, bajas = _diff(ls._base, cur)
        if altas or bajas:
            snap = self._merge(altas, bajas, epoch=ls._epoch)
            if snap is None:                      # no se pudo escribir: no pisar lo vivo con lo viejo
                return self._store.read()
        else:
            snap = self._store.read()
        self._adopt(ls.ctx, snap.records)         # lo que renovaron otros (o la sesión nueva si cambió de época)
        ls._epoch = snap.epoch
        ls._base = ls._leer()
        return snap

    # ---- latido ----------------------------------------------------------------------------------------------
    def _beat(self) -> Optional[bool]:
        snap = self._store.read()
        if not snap.records:
            return None
        return self._quick(snap, None)

    def start_heartbeat(self, every_s: Optional[float] = None) -> Heartbeat:
        """Arranca el latido (idempotente): cada ``every_s`` s, si no hay tareas ni inicio en curso en este proceso,
        UNA comprobación HTTP con la sesión guardada; lo renovado va al almacén. Nunca inicia sesión: si la sesión
        murió la deja así y la próxima tarea la resuelve. Una tarea que empieza durante un latido espera a que
        termine, pero no más allá de SU plazo (luego :class:`LeaseTimeoutError` o :class:`LoginTimeoutError`).

        Con ``machine_wide``: a lo sumo UN proceso late por cuenta (el primero que toma ``<cuenta>/beat`` lo conserva
        hasta parar; los demás cuentan ``cedido`` y lo relevan si su proceso muere) y el latido se salta
        (``pausado``) si hay préstamos o un inicio de sesión en OTRO proceso. Mientras late conserva los puestos y
        el candado de inicio: un préstamo o un inicio de otro proceso que empieza entonces espera a que termine."""
        with self._mu:
            if self.heartbeat is not None and self.heartbeat.running:
                hb = self.heartbeat                   # también si se paró con un latido en vuelo: start() lo rearranca
                return hb.start()
            if not every_s:
                raise ValueError("start_heartbeat necesita every_s")
            extra: Dict[str, Any] = dict(gate=self._machine_gate, on_exit=self._release_beat_owner) if self.machine_wide else {}
            ocupado = (lambda: self._flight is not None) if self.beat_while_busy else (lambda: self.busy)
            self.heartbeat = Heartbeat(self._beat, every_s, is_busy=ocupado, guard=self._beat_lock,
                                       name=f"talos-latido-{self.folder.name}", **extra)
            hb = self.heartbeat
        return hb.start()

    def stop_heartbeat(self, timeout: Optional[float] = None) -> bool:
        hb = self.heartbeat
        ok = True if hb is None else hb.stop(timeout)
        if ok:                                    # si el latido sigue en vuelo, lo suelta su hilo al salir (on_exit)
            self._release_beat_owner()
        return ok

    def _release_beat_owner(self) -> None:
        with self._mu:
            lk, self._beat_owner = self._beat_owner, None
        if lk is not None:
            lk.release()

    @contextmanager
    def _machine_gate(self) -> Iterator[Optional[str]]:
        """Compuerta del latido con ``machine_wide`` (ver :meth:`start_heartbeat`). Solo intenta candados SIN esperar:
        si alguno está tomado se salta, así que nunca espera con algo tomado (no hay ciclo con préstamos ni inicios).
        Carreras que evita: «dos procesos latiendo a la vez» y «latido cruzado con una tarea de otro proceso» sobre
        una sesión que el portal rota en cada petición."""
        with self._mu:
            dueño = self._beat_owner
        if dueño is None or not dueño.held:
            lk = ProfileLock(self.folder / "beat", f"cuenta:{self.name}:latido")
            try:
                lk.acquire(0)
            except ProfileInUseError:
                yield "cedido"                    # otro proceso (u otro SessionHost de este) es el que late
                return
            with self._mu:
                self._beat_owner = lk
        tomados: List[ProfileLock] = []
        try:
            idx = set() if self.beat_while_busy else set(range(self.max_concurrent))
            try:                                  # también los puestos de procesos con otro max_concurrent
                if not self.beat_while_busy:      # beat_while_busy: los préstamos (de cualquier proceso) no pausan
                    idx |= {int(p.name[1:]) for p in (self.folder / "slots").glob("s*") if p.name[1:].isdigit()}
            except OSError:
                pass
            candados = [self._slot_lock(i) for i in sorted(idx)]
            candados.append(ProfileLock(self.folder / "login", f"cuenta:{self.name}:inicio"))
            for lk in candados:
                try:
                    lk.acquire(0)
                except ProfileInUseError:
                    yield "pausado"               # un préstamo o un inicio en curso (de este u otro proceso)
                    return
                tomados.append(lk)
            yield None
        finally:
            for lk in reversed(tomados):
                lk.release()


class Account:
    """La cuenta vista desde UN :class:`~talos.browser.TalosBrowser` (su hilo): ``lease()`` abre los perfiles del
    grupo en ese navegador. El :class:`SessionHost` (``.host``) es el mismo para todos los hilos del proceso."""

    def __init__(self, host: SessionHost, browser: Any):
        self.host = host
        self.browser = browser

    def lease(self, *, timeout_s: Optional[float] = None) -> ContextManager[Lease]:
        return self.host.lease(self.browser, timeout_s=timeout_s)

    def ensure_login(self, ctx: Any = None, *, timeout_s: Optional[float] = None) -> TalosSession:
        if ctx is not None:
            return self.host.ensure_login(ctx, timeout_s=timeout_s)
        with self.lease(timeout_s=timeout_s) as ls:
            return ls.session

    def __getattr__(self, nombre: str) -> Any:
        return getattr(self.host, nombre)

    def __repr__(self) -> str:
        return f"Account({_ver(self.host.name)!r})"
