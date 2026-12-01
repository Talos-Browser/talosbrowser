"""Alto compartido por GRUPO de hosts ante los frenos del servidor (caso 07): obedecer el freno, nunca esquivarlo.

Un WAF que limita por IP responde 403 (o 429/503) a TODO durante unos segundos tras una ráfaga (medido en el caso 07:
ventanas de 8–17 s, también para recursos y peticiones sin sesión). :class:`HostGate` convierte esa señal en un
**alto** que respetan todos los hilos (y, con ``shared_file``, todos los procesos) que salen hacia ese grupo::

    gate = HostGate.shared()                 # uno por proceso (Config(host_gate=True) usa este)
    gate.wait(url)                           # bloquea mientras haya un alto vigente para el grupo de la URL
    gate.report(url, status, headers, resource_type="xhr", via="browser")   # decide si es freno
    gate.hold(url, 30, reason="mantenimiento")                             # alto manual
    gate.blocked_until(url)                  # epoch en que termina el alto, o None

Qué NO hace, a propósito: no rota IP, proxy, cuenta ni huella, y la clave del alto **no** incluye el egreso: cambiar
de proxy no abre un alto. Tampoco reintenta por su cuenta: solo hace esperar a quien iba a pedir.

Carreras que evita (cada una con su prueba en ``tests/test_hostgate.py``):

1. **Renovar la ventana.** En algunos WAF cada 403 dentro de la ventana la alarga. Si solo esperara el hilo que
   recibió el 403, los demás seguirían pidiendo. :meth:`wait` detiene a TODOS los hilos del grupo.
2. **Estampida al reanudar** (*half-open*, como un circuit breaker). Al vencer el alto pasa UNA petición de prueba
   (un hilo; entre procesos también, con ``shared_file``); los demás esperan su resultado. Si vuelve freno, alto
   mayor; si no (un 200, pero también un 404 o un 500: el servidor atiende), se abre. Si el dueño de la prueba no informa (murió, su petición lanzó), la prueba vence a los
   ``probe_timeout_s`` y la toma otro.
3. **Dos escritores del archivo compartido.** Leer, decidir y escribir van bajo un bloqueo exclusivo del SO
   (``msvcrt.locking``/``fcntl.flock``, el mismo de :mod:`talos.profilelock`) sobre ``<archivo>.lock``; el estado va
   en dos ranuras con número de secuencia y sha256 que se alternan (:class:`_Archivo`): un lector sin bloqueo nunca
   toma uno a medias. El bloqueo lo suelta el SO cuando el proceso muere, también si muere con el bloqueo tomado.
4. **Esperar dentro del manejador del navegador.** :meth:`listener` (para ``context.on("response")``) solo registra:
   no duerme; si el bloqueo del archivo está ocupado, el aviso queda pendiente en memoria (los hilos del proceso ya
   lo obedecen) y lo publica un hilo en segundo plano (o antes, el siguiente :meth:`wait`/:meth:`report`).
5. **Ranura ocupada por otro programa** (en Windows, un antivirus o un indexador abre el archivo sin compartir). Una
   operación bloqueante reintenta hasta ``publish_retry_s`` (0,25 s) sin soltar el turno del proceso, pero sí el
   bloqueo del SO entre intentos (los demás procesos no esperan por ella); si aun así no publica, el aviso queda
   pendiente, :meth:`report_detail` lo dice (``deferred``) y UN hilo por :class:`HostGate` lo publica apenas la ranura
   se libera (hasta ``background_publish_s``), sin esperar a que este proceso vuelva a llamar a :meth:`wait`. Antes
   esperaba a ese :meth:`wait`: un proceso que confirmaba la reanudación y terminaba su trabajo dejaba a los demás
   parados hasta que vencía la prueba. Los avisos se publican en el orden en que llegaron (cada uno con su hora; un
   alto viejo no pisa una reanudación nueva), todos bajo el mismo turno del proceso que :meth:`wait` y
   :meth:`report`. El hilo termina solo cuando no queda nada pendiente, con :meth:`close` y al salir del proceso
   (``atexit`` publica lo pendiente durante 2 s como mucho); en el hijo de un ``fork`` no se hereda.

Política de uso respetuoso (frenar ante 403/429/503). Freno = estado en ``throttle_status`` (403, 429, 503).
``Retry-After`` presente (segundos o fecha HTTP) → se obedece, acotado a ``retry_after_max_s``. Si no, ``base_s``
(10 s); ×``factor`` (1,5) si el siguiente freno llega en una petición hecha DESPUÉS de esperar; tope ``max_s``
(60 s); vuelve a la base tras ``calm_s`` (120 s) sin frenos. Se suma un *jitter* de ``[0, jitter_s]`` (nunca se
resta: no se acorta lo que pidió el servidor). Una respuesta que sale de algo enviado ANTES de que terminara el alto
(una petición en vuelo, un recurso de la página que el navegador no pasa por el alto) alarga el alto, pero no escala.

Un 403 no siempre es freno (puede ser "no autorizado"). Con ``forbidden="heuristic"`` (por defecto) cuenta como
freno si: (a) trae ``Retry-After``; (f) el grupo frenó hace menos de ``calm_s`` (la prueba del *half-open* que
vuelve con 403 es el mismo freno, no "no autorizado": tomarla así soltaría la estampida); (b) la misma URL (esquema, host y ruta, sin query) respondió bien hace menos de
``recent_ok_s``; (d) el cuerpo coincide con una firma de WAF (:data:`talos.httpflow.WAF_SIGNATURES`); o (e) en
``burst_403[1]`` segundos llegan 403 de ``burst_403[0]`` URLs distintas del grupo. ``"always"`` = todo 403 frena (lo
que hace un consumidor con su portal); ``"never"`` = un 403 nunca frena.

Desviaciones del diseño, justificadas:

- La señal (c) del diseño ("fallan también las peticiones SIN sesión") no se implementa aparte: saber si una
  petición del navegador llevaba sesión exige leer sus cabeceras (una ida y vuelta al driver dentro del manejador).
  La reemplaza (e): el caso 07 midió que el freno responde 403 "a todo" a la vez (página, scripts, XHR, archivos),
  mientras que un 403 de autorización es de UN recurso.
- Un éxito del navegador solo abre un *half-open* si es un ``document``: los subrecursos pueden salir de la caché de
  Chromium con estado 200 sin tocar el servidor, y abrirían el alto sin prueba real.
- Ni el presupuesto aprendido por ventana ni la cuarentena del transporte aprendido están aquí (siguen abiertos).

Agrupación: :func:`registrable_domain` (con la lista pública de sufijos de :mod:`talos.psl`: ``a.portal.co.uk`` y
``idp.portal.co.uk`` → ``portal.co.uk``; ``a.x.github.io`` y ``b.x.github.io`` → ``x.github.io``, pero ``x.github.io``
e ``y.github.io`` son grupos distintos; la heurística de antes sigue en :func:`heuristic_registrable_domain`, que se
pasa como ``group_by=`` para volver a ella); ``groups={"login.idp.com": "portal-x", ...}`` une hosts de un mismo
portal; ``group_by=`` la reemplaza; ``group=`` en cada llamada manda sobre todo.

Integración (todo opt-in, ``Config.host_gate``; apagado, cada gancho solo lee una variable de contexto vacía): :func:`activar` en
:meth:`talos.runner.RecipeRunner.run`; :func:`antes`/:func:`despues` en cada salto de :func:`talos.httpflow.send`;
:func:`antes` antes de cada ``page.goto`` del runner; :func:`instalar` en los contextos de
:class:`talos.browser.TalosBrowser`; :func:`aplicar` pone ``RunResult.blocked``/``retry_after_s`` (RN-02: un freno
sobre un recurso de datos nunca sale como éxito)."""
from __future__ import annotations

import atexit
import contextvars
import hashlib
import ipaddress
import json
import logging
import os
import random
import threading
import time
import weakref
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from ._hilo import hilo_id, proceso_id
from .errors import TalosError

log = logging.getLogger(__name__)

DATA_RESOURCE_TYPES = frozenset({"document", "script", "xhr", "fetch"})   # lo que trae el dato (caso 07, punto 5)
_MAX_GRUPOS = 4096                     # cota LRU del estado por grupo y de las URLs con éxito reciente
_MAX_URLS_OK = 8192
_FORMATO = 1
# Un éxito cuya petición salió más de esto ANTES del fin del alto no es la prueba del half-open. La holgura cubre la
# diferencia entre el reloj de Chromium (``request.timing.startTime``) y ``time.time()``: la prueba sale justo al
# vencer el alto y no debe parecer «de antes» por milisegundos.
_HOLGURA_RELOJ_S = 0.5
# Publicación de los avisos pendientes en segundo plano: espera entre intentos (crece ×1,5 hasta el tope), cuánto
# junta una ráfaga del manejador del navegador antes de escribir (el alto ya está publicado: no hay prisa, y no se
# escribe el archivo por cada 403) y cuánto publica lo pendiente un proceso que sale.
_PUB_ESPERA_MIN_S = 0.01
_PUB_ESPERA_MAX_S = 0.1
_PUB_JUNTAR_S = 1.0
_PUB_PLAZO_SALIDA_S = 2.0
_PUB_PLAZO_JOIN_S = 5.0                # un intento dura ~1 s como mucho (``_Archivo.escribir`` reintenta 50 veces)

# Sufijos de dos etiquetas bajo los que se registra un dominio (sin depender de la lista pública de sufijos). Cubre
# los de los portales objetivo; lo que no está aquí cae en la regla general de :func:`registrable_domain`.
_SUFIJOS_2 = frozenset({
    "gov.co", "com.co", "edu.co", "org.co", "net.co", "mil.co", "nom.co",
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.br", "gov.br", "org.br", "com.mx", "gob.mx", "org.mx", "edu.mx",
    "com.ar", "gob.ar", "gov.ar", "com.pe", "gob.pe", "gob.cl", "com.ec", "gob.ec", "gob.ve", "com.ve", "gob.bo",
    "com.uy", "gub.uy", "com.py", "gov.py", "gob.pa", "go.cr", "gob.do", "gob.gt", "gob.hn", "gob.sv", "gob.ni",
    "com.au", "gov.au", "co.jp", "co.nz", "co.za", "gov.za", "co.in", "gov.in", "com.cn", "gov.cn", "com.es",
    "gob.es",
})
_SEGUNDO_NIVEL = frozenset({"com", "gov", "gob", "gub", "edu", "org", "net", "mil", "nom", "co", "ac", "go", "or",
                            "ne"})


class HostBlocked(TalosError, RuntimeError):
    """El alto del grupo dura más de lo que quien llama acepta esperar (``timeout``/``max_wait_s``).

    Atributos: ``group``, ``until`` (epoch en que termina el alto; en *half-open*, cuando vence la prueba en curso),
    ``retry_after_s`` (cuánto falta), ``waited_s`` (cuánto se esperó ya), ``status`` y ``reason`` del freno. El
    mensaje no lleva URLs (pueden llevar datos de la consulta)."""

    def __init__(self, group: str, until: float, *, waited_s: float = 0.0, status: int = 0, reason: str = "",
                 now: Optional[float] = None):
        self.group = group
        self.until = until
        self.retry_after_s = max(0.0, until - (time.time() if now is None else now))
        self.waited_s = waited_s
        self.status = status
        self.reason = reason
        super().__init__(f"alto vigente para el grupo {group!r} ({reason or 'freno'}"
                         f"{', ' + str(status) if status else ''}): faltan {self.retry_after_s:.1f} s"
                         f"{f' tras esperar {waited_s:.1f} s' if waited_s > 0 else ''}")


@dataclass
class _Grupo:
    """Estado de UN grupo (lo que va al archivo compartido: números y nombres, nunca URLs)."""
    until: float = 0.0          # fin del último alto (epoch); en el pasado = venció
    level: float = 0.0          # espera vigente sin jitter (s); 0 = sin historial
    last_brake: float = 0.0     # epoch del último freno
    half_open: bool = False     # venció el alto y falta la prueba que confirme que el servidor ya atiende
    probe_owner: str = ""       # "<proceso_id>:<hilo>" del hilo que tiene la prueba
    probe_until: float = 0.0    # si su dueño no informa antes, la prueba vence y la toma otro
    status: int = 0
    reason: str = ""

    @classmethod
    def desde(cls, d: Any) -> "_Grupo":
        if not isinstance(d, dict):
            return cls()
        nombres = {f.name for f in fields(cls)}
        try:
            return cls(**{k: v for k, v in d.items() if k in nombres})
        except TypeError:
            return cls()


@dataclass(frozen=True)
class ReportResult:
    """Lo que hizo :meth:`HostGate.report_detail` con una respuesta. ``bool(r)`` es ``r.brake``, como el ``bool``
    de :meth:`HostGate.report`.

    - ``brake``: la respuesta fue freno (puso o alargó el alto).
    - ``deferred``: el aviso de ESTA respuesta (un freno, o la reanudación que cierra la prueba del *half-open*) aún
      no está en el archivo compartido: los demás procesos todavía no lo ven. Lo publica el hilo en segundo plano
      apenas el archivo se libera (o :meth:`HostGate.flush`). ``False`` = publicado, o no había nada que publicar (sin
      archivo compartido, siempre ``False``).
    - ``pending``: avisos de este :class:`HostGate` sin publicar tras la llamada (de esta y de otras)."""
    brake: bool
    deferred: bool = False
    pending: int = 0

    def __bool__(self) -> bool:
        return self.brake


def _sin_cambio(grupos: Dict[str, _Grupo], ahora: float) -> None:
    """La mutación vacía: solo publica los avisos pendientes."""
    return None


# ---- agrupación --------------------------------------------------------------------------------------------
def _host(url_or_host: str) -> str:
    s = str(url_or_host or "").strip()
    if "://" in s:
        try:
            s = urlsplit(s).hostname or ""
        except ValueError:
            return ""
    else:
        s = s.split("/", 1)[0].split("@")[-1]
        if s.startswith("["):
            s = s[1:].split("]", 1)[0]
        elif s.count(":") == 1:
            s = s.split(":", 1)[0]
    return s.lower().rstrip(".")


def registrable_domain(url_or_host: str) -> str:
    """Dominio registrable de una URL o host, por la lista pública de sufijos (:mod:`talos.psl`, la de Chromium,
    con los sufijos privados): ``a.b.co.uk`` → ``b.co.uk``; ``x.ejemplo.com`` → ``ejemplo.com``; ``a.x.github.io`` →
    ``x.github.io``. Una IP, ``localhost`` o un host que ES un sufijo público se devuelven tal cual. Sin el archivo
    de la lista, cae a :func:`heuristic_registrable_domain`. Para otro criterio, pasa ``group_by=`` o ``groups=`` a
    :class:`HostGate`."""
    host = _host(url_or_host)
    if not host:
        return ""
    from . import psl
    return psl.registrable_domain(host) or host


def heuristic_registrable_domain(url_or_host: str) -> str:
    """Dominio registrable por heurística, SIN lista pública de sufijos (la de antes de :mod:`talos.psl`):
    ``a.b.co.uk`` → ``b.co.uk``; ``x.ejemplo.com`` → ``ejemplo.com``; una IP o ``localhost`` se devuelven tal cual.
    No ve los sufijos privados (``github.io``). Es el «apagado»: ``HostGate(group_by=heuristic_registrable_domain)``."""
    host = _host(url_or_host)
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    partes = [p for p in host.split(".") if p]
    if len(partes) <= 2:
        return ".".join(partes)
    if ".".join(partes[-2:]) in _SUFIJOS_2 or (len(partes[-1]) == 2 and partes[-2] in _SEGUNDO_NIVEL):
        return ".".join(partes[-3:])
    return ".".join(partes[-2:])


def _clave_url(url: str) -> str:
    """Esquema + host + ruta (sin query ni fragmento), resumida: identifica "la misma URL" sin guardar la consulta."""
    try:
        p = urlsplit(str(url or ""))
        base = f"{p.scheme}://{(p.hostname or '').lower()}:{p.port or ''}{p.path or '/'}"
    except ValueError:
        base = str(url or "")
    return hashlib.sha1(base.encode("utf-8", "replace")).hexdigest()[:16]


def _cabecera(headers: Any, nombre: str) -> Optional[str]:
    if headers is None:
        return None
    try:
        v = headers.get(nombre)
        if v is None and hasattr(headers, "items"):
            n = nombre.lower()
            v = next((val for k, val in headers.items() if str(k).lower() == n), None)
        return None if v is None else str(v)
    except Exception:  # noqa: BLE001
        return None


def _yo() -> str:
    """Identidad de este hilo para «dueño de la prueba»: ``<proceso_id>:n`` con un ``n`` propio de cada hilo. NO se usa
    ``threading.get_ident()``: Linux reutiliza el identificador cuando un hilo termina, y un hilo nuevo heredaba la
    prueba de uno muerto (dejaba pasar más de una petición de prueba). Ni el PID solo: dos contenedores con el
    archivo del grupo en un volumen compartido suelen tener el mismo, y los dos se creían dueños de la prueba."""
    return f"{proceso_id()}:{hilo_id()}"


# ---- archivo compartido entre procesos ---------------------------------------------------------------------
class _Archivo:
    """``{grupo: _Grupo}`` compartido entre procesos, en DOS ranuras que se alternan (``<ruta>.0``/``<ruta>.1``).

    Cada ranura lleva una cabecera ``talos-hostgate <formato> <seq> <largo> <sha256>`` y el JSON. Quien escribe
    (bajo el bloqueo del SO sobre ``<ruta>.lock``, que nunca se borra: ver :mod:`talos.profilelock`) reescribe la
    ranura VIEJA con ``seq + 1``; quien lee no toma bloqueo y se queda con la ranura válida de mayor ``seq``. Una
    escritura a medias (o un proceso que muere escribiendo) solo estropea la ranura que se estaba escribiendo: la otra
    sigue completa. Medido en Windows: ``os.replace`` sobre un destino que otro tiene abierto falla con
    «Access denied» aunque el lector lo abra con ``FILE_SHARE_DELETE``, así que publicar por temporal y reemplazo deja
    al escritor sin turno ante lectores frecuentes (7 escrituras en 1,5 s frente a 3 lectores); con las ranuras no se
    reemplaza ni se borra nada."""

    def __init__(self, path: "str | os.PathLike", lock_timeout_s: float = 5.0):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.ranuras = (self.path.with_name(self.path.name + ".0"), self.path.with_name(self.path.name + ".1"))
        self.lock_timeout_s = float(lock_timeout_s)
        self._avisado = False

    def _ranura(self, p: Path) -> Tuple[str, int, Optional[Dict[str, _Grupo]]]:
        """``("falta"|"rota"|"ok"|"ocupada", seq, grupos)``."""
        try:
            raw = p.read_bytes()
        except FileNotFoundError:
            return "falta", 0, None
        except PermissionError:
            return "ocupada", 0, None
        cab, _, cuerpo = raw.partition(b"\n")
        partes = cab.split(b" ")
        try:
            if len(partes) != 5 or partes[0] != b"talos-hostgate" or int(partes[1]) != _FORMATO:
                return "rota", 0, None
            seq, largo = int(partes[2]), int(partes[3])
            if len(cuerpo) != largo or hashlib.sha256(cuerpo).hexdigest()[:32].encode("ascii") != partes[4]:
                return "rota", 0, None
            doc = json.loads(cuerpo.decode("utf-8"))
            return "ok", seq, {str(k): _Grupo.desde(v) for k, v in (doc.get("groups") or {}).items()}
        except (ValueError, AttributeError):
            return "rota", 0, None

    def leer_seq(self) -> Tuple[int, Optional[Dict[str, _Grupo]]]:
        """``(seq, grupos)`` de la ranura válida más nueva; ``grupos=None`` si ahora no se pudo leer (reintentar)."""
        for intento in range(3):
            vistas = [self._ranura(p) for p in self.ranuras]
            buenas = [(seq, g) for estado, seq, g in vistas if estado == "ok"]
            if buenas:
                return max(buenas, key=lambda x: x[0])
            if all(estado == "falta" for estado, _, _ in vistas):
                return 0, {}
            if any(estado == "ocupada" for estado, _, _ in vistas) or intento < 2:
                time.sleep(0.001 * (intento + 1))   # una escribiéndose y la otra aún no existe/ocupada
                continue
        if all(estado in ("rota", "falta") for estado, _, _ in vistas):
            if any(estado == "rota" for estado, _, _ in vistas) and all(e != "falta" for e, _, _ in vistas):
                if not self._avisado:
                    self._avisado = True
                    log.warning("host_gate: archivo compartido ilegible (%s); se toma como vacío", self.path.name)
            return 0, {}
        return 0, None

    def leer(self) -> Optional[Dict[str, _Grupo]]:
        return self.leer_seq()[1]

    def escribir(self, grupos: Dict[str, _Grupo], seq: int) -> None:
        """Publica ``grupos`` con ``seq`` en la ranura ``seq % 2`` (la vieja). Solo con el bloqueo tomado."""
        cuerpo = json.dumps({"groups": {k: asdict(g) for k, g in grupos.items()}},
                            separators=(",", ":"), sort_keys=True).encode("utf-8")
        cab = b"talos-hostgate %d %d %d %s\n" % (_FORMATO, seq, len(cuerpo),
                                                  hashlib.sha256(cuerpo).hexdigest()[:32].encode("ascii"))
        destino = self.ranuras[seq % 2]
        for intento in range(50):
            try:
                with open(destino, "wb") as f:
                    f.write(cab + cuerpo)
                return
            except PermissionError:                 # Windows: un antivirus/indexador con el archivo abierto
                time.sleep(0.002 * min(intento + 1, 10))
        raise PermissionError(f"host_gate: no se pudo escribir {destino.name}")

    @contextmanager
    def bloqueo(self, blocking: bool) -> Iterator[bool]:
        """Bloqueo EXCLUSIVO del SO. ``blocking=False`` = un solo intento (manejador del navegador)."""
        from .profilelock import _os_trylock, _os_unlock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        tomado = False
        try:
            t0 = time.monotonic()
            espera = 0.001
            while True:
                if _os_trylock(fd):
                    tomado = True
                    break
                if not blocking or time.monotonic() - t0 > self.lock_timeout_s:
                    break
                time.sleep(espera)
                espera = min(espera * 2, 0.05)
            yield tomado
        finally:
            if tomado:
                try:
                    _os_unlock(fd)
                except OSError:
                    pass                        # cerrar el descriptor lo suelta igual
            os.close(fd)


# ---- el alto ----------------------------------------------------------------------------------------------
_COMPARTIDOS: Dict[Optional[str], "HostGate"] = {}
_COMPARTIDOS_LOCK = threading.Lock()
_CON_ARCHIVO: "weakref.WeakSet[HostGate]" = weakref.WeakSet()   # para rehacer sus candados en el hijo de un fork
_CON_HILO: "weakref.WeakSet[HostGate]" = weakref.WeakSet()      # los que arrancaron el hilo: se cierran al salir


class HostGate:
    """Alto compartido por grupo de hosts. Ver el docstring del módulo para la política y las carreras que evita.

    Parámetros (todos con el valor del diseño por defecto): ``base_s``, ``factor``, ``max_s``, ``calm_s``,
    ``jitter_s``; ``retry_after_max_s`` (tope de un ``Retry-After``); ``throttle_status``; ``forbidden``
    (``"heuristic"``/``"always"``/``"never"``); ``recent_ok_s``; ``burst_403=(n, ventana_s)`` (``None`` = sin regla de
    ráfaga); ``waf_signatures``; ``probe_timeout_s``; ``max_wait_s`` (``None`` = esperar lo que dure el alto; si no,
    :class:`HostBlocked` al pasarlo); ``group_by``/``groups``; ``shared_file`` (entre procesos) y ``poll_s`` (cada
    cuánto relee el archivo quien espera); ``clock`` (epoch; inyectable en pruebas) y ``rng``.

    Con ``shared_file``, si otro programa tiene el archivo abierto: ``publish_retry_s`` (0,25 s) es cuánto reintenta
    publicar una operación bloqueante (:meth:`report`, :meth:`hold`, :meth:`release`, la prueba de :meth:`wait`);
    ``0`` = un solo intento, como antes. ``background_publish_s`` (30 s) es cuánto reintenta el hilo en segundo plano
    publicar un aviso que quedó pendiente; ``0`` = sin hilo (lo publica el próximo :meth:`wait`/:meth:`report`, como
    antes). :meth:`close` (o ``with HostGate(...) as gate``) publica lo pendiente y termina el hilo."""

    def __init__(self, *, base_s: float = 10.0, factor: float = 1.5, max_s: float = 60.0, calm_s: float = 120.0,
                 jitter_s: float = 1.0, retry_after_max_s: float = 600.0,
                 throttle_status: Sequence[int] = (403, 429, 503), forbidden: str = "heuristic",
                 recent_ok_s: float = 600.0, burst_403: Optional[Tuple[int, float]] = (3, 10.0),
                 waf_signatures: Optional[Sequence[str]] = None, probe_timeout_s: float = 30.0,
                 max_wait_s: Optional[float] = None, group_by: Optional[Callable[[str], str]] = None,
                 groups: Optional[Mapping[str, str]] = None, shared_file: "str | os.PathLike | None" = None,
                 poll_s: float = 0.25, clock: Callable[[], float] = time.time,
                 rng: Optional[random.Random] = None, publish_retry_s: float = 0.25,
                 background_publish_s: float = 30.0):
        if forbidden not in ("heuristic", "always", "never"):
            raise ValueError("forbidden debe ser 'heuristic', 'always' o 'never'")
        self.base_s, self.factor, self.max_s = float(base_s), max(1.0, float(factor)), float(max_s)
        self.calm_s, self.jitter_s = float(calm_s), max(0.0, float(jitter_s))
        self.retry_after_max_s = float(retry_after_max_s)
        self.throttle_status = frozenset(int(s) for s in throttle_status)
        self.forbidden = forbidden
        self.recent_ok_s = float(recent_ok_s)
        self.burst_403 = (max(1, int(burst_403[0])), float(burst_403[1])) if burst_403 else None
        self.waf_signatures = waf_signatures
        self.probe_timeout_s = float(probe_timeout_s)
        self.max_wait_s = None if max_wait_s is None else max(0.0, float(max_wait_s))
        self._group_by = group_by or registrable_domain
        self._groups = {str(k).lower().lstrip("."): str(v) for k, v in (groups or {}).items()}
        self.poll_s = max(0.01, float(poll_s))
        self._clock = clock
        self._rng = rng or random.Random()
        self._cond = threading.Condition()
        self._grupos: "OrderedDict[str, _Grupo]" = OrderedDict()      # sin archivo: la verdad; con archivo: caché
        self._ok: "OrderedDict[str, float]" = OrderedDict()            # clave de URL → último éxito (solo memoria)
        self._r403: Dict[str, Deque[Tuple[float, str]]] = {}
        self._archivo = _Archivo(shared_file) if shared_file is not None else None
        self._io = threading.Lock()                                      # una operación de archivo a la vez
        self._pendientes: List[Tuple] = []                               # avisos sin publicar (bloqueo ocupado)
        self._capa: Dict[str, float] = {}                                # alto local de esos avisos (grupo → hasta)
        self.stats = {"brakes": 0, "waits": 0, "waited_s": 0.0, "probes": 0, "forbidden": 0, "timeouts": 0}
        self.publish_retry_s = max(0.0, float(publish_retry_s))
        self.background_publish_s = max(0.0, float(background_publish_s))
        # El hilo que publica lo pendiente. Orden de candados: ``_io`` → ``_pub_cv`` → ``_cond`` (nunca al revés).
        self._pub_cv = threading.Condition()
        self._pub_hilo: Optional[threading.Thread] = None
        self._pub_proximo = float("inf")                                 # monotonic del próximo intento
        self._pub_hasta = 0.0                                            # monotonic en que se rinde
        self._cerrado = False
        self._avisado_pendiente = False
        if self._archivo is not None:
            _CON_ARCHIVO.add(self)

    def __enter__(self) -> "HostGate":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---- construcción ------------------------------------------------------------------------------------
    @classmethod
    def shared(cls, shared_file: "str | os.PathLike | None" = None, **kw: Any) -> "HostGate":
        """El alto del proceso (uno por ``shared_file``). Los parámetros solo cuentan en la PRIMERA llamada."""
        clave = None if shared_file is None else os.path.normcase(os.path.abspath(os.fspath(shared_file)))
        with _COMPARTIDOS_LOCK:
            g = _COMPARTIDOS.get(clave)
            if g is None:
                g = _COMPARTIDOS[clave] = cls(shared_file=shared_file, **kw)
            return g

    @property
    def shared_file(self) -> Optional[Path]:
        return self._archivo.path if self._archivo is not None else None

    def group_of(self, url: str, group: Optional[str] = None) -> str:
        if group:
            return str(group)
        host = _host(url)
        for suf, nombre in self._groups.items():
            if host == suf or host.endswith("." + suf):
                return nombre
        try:
            return str(self._group_by(url) or host or "")
        except Exception:  # noqa: BLE001 — una agrupación del usuario que falla no tumba la petición
            return host

    # ---- estado ------------------------------------------------------------------------------------------
    def _refrescar(self) -> None:
        """Con archivo: trae lo publicado a la caché (sin bloqueo; NUNCA con ``_cond`` tomado: es E/S)."""
        leido = _en_hilo(self._archivo.leer) if self._archivo is not None else None
        if leido is not None:
            with self._cond:
                self._grupos = OrderedDict(leido)

    def _local(self, g: str) -> Optional[_Grupo]:
        """Copia del estado del grupo en la caché, más el alto local de los avisos sin publicar. Con ``_cond``."""
        st = self._grupos.get(g)
        st = replace(st) if st is not None else None
        capa = self._capa.get(g, 0.0)
        if capa > self._clock():
            st = st or _Grupo()
            if capa > st.until:
                st.until, st.half_open = capa, True
        return st

    def _ver(self, g: str) -> Optional[_Grupo]:
        """Estado vigente del grupo (con archivo: lo publicado, más el alto local de los avisos pendientes)."""
        self._refrescar()
        with self._cond:
            return self._local(g)

    def _mutar(self, fn: Callable[[Dict[str, _Grupo], float], Any], *, blocking: bool = True,
               pendiente: Optional[Tuple] = None, solo_pendientes: bool = False) -> Tuple[bool, Any]:
        """Con archivo, desde la vía async (:mod:`talos.aio`), la E/S va a un hilo (ver :func:`_en_hilo`): el bloqueo
        del SO puede esperar hasta ``lock_timeout_s`` y no debe congelar el loop. Ver :meth:`_mutar_sync`."""
        if self._archivo is None:
            return self._mutar_sync(fn, blocking=blocking, pendiente=pendiente)
        return _en_hilo(lambda: self._mutar_sync(fn, blocking=blocking, pendiente=pendiente,
                                                 solo_pendientes=solo_pendientes))

    def _mutar_sync(self, fn: Callable[[Dict[str, _Grupo], float], Any], *, blocking: bool = True,
                    pendiente: Optional[Tuple] = None, solo_pendientes: bool = False) -> Tuple[bool, Any]:
        """Aplica ``fn(grupos, ahora)`` de forma atómica. ``(hecho, resultado)``; con archivo y el bloqueo ocupado
        (``blocking=False``, o más de ``lock_timeout_s``) o las ranuras ocupadas más de ``publish_retry_s``, no se
        hace y, si se da ``pendiente``, queda para luego. ``solo_pendientes``: si no hay avisos pendientes, no
        escribe (publicar lo pendiente sin gastar una escritura en vano)."""
        if self._archivo is None:
            with self._cond:
                r = fn(self._grupos, self._clock())
                while len(self._grupos) > _MAX_GRUPOS:
                    self._grupos.popitem(last=False)
                self._cond.notify_all()
            return True, r
        if not self._io.acquire(blocking=blocking):
            return self._diferir(pendiente)
        try:
            # Ranuras ocupadas por otro programa (Windows: antivirus, indexador): se liberan en decenas de ms. Se
            # reintenta SIN soltar ``_io``: si el hilo de fondo publicara entretanto avisos más nuevos, este, más
            # viejo, quedaría escrito después. Sí se suelta el bloqueo del SO: los demás procesos no esperan por él.
            fin = time.monotonic() + (self.publish_retry_s if blocking else 0.0)
            espera = 0.005
            while True:
                hecho, r = self._intentar(fn, blocking, solo_pendientes)
                if hecho:
                    return True, r
                if hecho is None or time.monotonic() + espera > fin:
                    return self._diferir(pendiente)                  # con ``_io`` tomado: nadie publica antes
                time.sleep(espera)
                espera = min(espera * 2, 0.05)
        finally:
            self._io.release()

    def _intentar(self, fn: Callable[[Dict[str, _Grupo], float], Any], blocking: bool,
                  solo_pendientes: bool) -> Tuple[Optional[bool], Any]:
        """UN intento, con ``_io`` tomado. ``(True, r)`` hecho; ``(False, None)`` ranuras ocupadas (vale reintentar);
        ``(None, None)`` el bloqueo del SO no se tomó (con ``blocking`` ya se esperaron ``lock_timeout_s``)."""
        assert self._archivo is not None
        with self._archivo.bloqueo(blocking) as tomado:
            if not tomado:
                return None, None
            seq, grupos = self._archivo.leer_seq()
            if grupos is None:
                return False, None
            with self._cond:
                pend, self._pendientes = self._pendientes, []
            if solo_pendientes and not pend:
                return True, None
            # En el orden en que llegaron (cada aviso lleva su hora; ``sort`` es estable): quien se rinde tras
            # reintentar deja su aviso DETRÁS de los que otros hilos difirieron mientras tanto, aunque sea anterior,
            # y un alto viejo aplicado después de una reanudación nueva volvería a cerrar el grupo.
            pend.sort(key=lambda ev: ev[2])
            try:
                ahora = self._clock()
                for ev in pend:
                    self._aplicar_evento(grupos, ev)
                r = fn(grupos, ahora)
                for k in [k for k, st in grupos.items()
                          if not st.half_open and st.until < ahora - self.calm_s
                          and st.last_brake < ahora - self.calm_s]:
                    del grupos[k]                                     # sin historial útil: el archivo no crece
                self._archivo.escribir(grupos, seq + 1)
            except BaseException as exc:
                with self._cond:
                    self._pendientes = pend + self._pendientes        # nada se pierde: vuelven delante
                if not isinstance(exc, OSError):
                    raise
                log.warning("host_gate: no se pudo publicar el estado (%s)", type(exc).__name__)
                return False, None
            with self._cond:
                self._grupos = OrderedDict(grupos)
                # La capa local de un freno publicado ya sobra, salvo que quede OTRO freno del grupo sin publicar.
                quedan = {ev[1] for ev in self._pendientes if ev[0] == "freno"}
                for ev in pend:
                    if ev[0] == "freno" and ev[1] not in quedan:
                        self._capa.pop(ev[1], None)
                self._cond.notify_all()
            return True, r

    def _diferir(self, pendiente: Optional[Tuple], *, retraso: float = 0.0,
                 ocupado: bool = True) -> Tuple[bool, Any]:
        """Deja ``pendiente`` para publicarlo luego y avisa al hilo de fondo (en ``retraso`` s). ``ocupado=False``:
        se difiere a propósito (ráfaga del manejador con el alto ya publicado), no porque el archivo no se pudiera
        escribir: no se avisa en el log."""
        if pendiente is None:
            return False, None
        with self._cond:
            self._pendientes.append(pendiente)
            n = len(self._pendientes)
            if pendiente[0] == "freno":
                _, g, ahora, ra = pendiente[:4]
                w = ra if ra is not None else ((self._grupos.get(g) or _Grupo()).level or self.base_s)
                self._capa[g] = max(self._capa.get(g, 0.0), ahora + w)
            avisar = ocupado and not self._avisado_pendiente
            if avisar:
                self._avisado_pendiente = True
            self._cond.notify_all()
        if avisar:
            log.warning("host_gate: el archivo compartido %s está ocupado (bloqueo u otro programa con la ranura "
                        "abierta): %d aviso(s) sin publicar; %s", self.shared_file.name if self.shared_file else "",
                        n, "los publica un hilo en segundo plano" if self.background_publish_s > 0
                        else "los publica el próximo wait()/report()")
        self._avisar_publicador(retraso)
        return False, None

    # ---- publicación en segundo plano -------------------------------------------------------------------
    @property
    def pending(self) -> int:
        """Avisos (frenos o reanudaciones) de este proceso que aún no están en el archivo compartido: los hilos de
        este proceso ya los obedecen, los demás procesos todavía no los ven. Solo lectura; 0 sin archivo."""
        with self._cond:
            return len(self._pendientes)

    def _avisar_publicador(self, retraso: float) -> None:
        """Pide al hilo de fondo un intento dentro de ``retraso`` s; lo arranca si no corre."""
        if self._archivo is None or self.background_publish_s <= 0:
            return
        with self._pub_cv:
            if self._cerrado:
                return
            ahora = time.monotonic()
            self._pub_proximo = min(self._pub_proximo, ahora + max(0.0, retraso))
            self._pub_hasta = ahora + self.background_publish_s
            if self._pub_hilo is not None:          # vive y aún no decidió salir (lo decide con ``_pub_cv``)
                self._pub_cv.notify_all()
                return
            hilo = threading.Thread(target=self._publicar_en_fondo, name="talos-hostgate-publica", daemon=True)
            try:
                hilo.start()
            except RuntimeError:                    # el intérprete se está cerrando: queda para close()/wait()
                return
            self._pub_hilo = hilo
            _CON_HILO.add(self)

    def _publicar_en_fondo(self) -> None:
        """Hilo de fondo: publica lo pendiente apenas el archivo se libera. Sale cuando no queda nada, con
        :meth:`close` o tras ``background_publish_s`` sin un aviso nuevo. Decide salir con ``_pub_cv`` tomado y
        mirando ``_pendientes`` en el mismo paso: un aviso que llega justo entonces arranca otro hilo, no se pierde."""
        espera = _PUB_ESPERA_MIN_S
        yo = threading.current_thread()
        try:
            while True:
                with self._pub_cv:
                    while True:
                        with self._cond:
                            hay = len(self._pendientes)
                        ahora = time.monotonic()
                        if self._cerrado or not hay or ahora >= self._pub_hasta:
                            if hay and not self._cerrado:
                                log.warning("host_gate: %d aviso(s) sin publicar tras %.0f s con el archivo "
                                            "compartido ocupado; los publica el próximo wait()/report()/flush()",
                                            hay, self.background_publish_s)
                            if self._pub_hilo is yo:
                                self._pub_hilo = None
                            self._pub_proximo = float("inf")
                            self._pub_cv.notify_all()
                            return
                        if ahora >= self._pub_proximo:
                            break
                        self._pub_cv.wait(min(self._pub_proximo, self._pub_hasta) - ahora)
                hecho, _ = self._mutar_sync(_sin_cambio, blocking=False, solo_pendientes=True)
                espera = _PUB_ESPERA_MIN_S if hecho else min(espera * 1.5, _PUB_ESPERA_MAX_S)
                with self._pub_cv:
                    self._pub_proximo = time.monotonic() + espera
        except BaseException:  # noqa: BLE001 — un fallo del hilo no tumba nada: lo pendiente sigue en memoria
            log.warning("host_gate: el hilo que publica los avisos pendientes falló", exc_info=True)
            with self._pub_cv:
                if self._pub_hilo is yo:
                    self._pub_hilo = None
                self._pub_proximo = float("inf")
                self._pub_cv.notify_all()

    def flush(self, timeout: Optional[float] = None) -> bool:
        """Publica YA los avisos pendientes, reintentando hasta ``timeout`` s (``None`` = ``lock_timeout_s`` del
        archivo, 5 s). ``True`` si no queda ninguno sin publicar. Sin archivo compartido, ``True``."""
        if self._archivo is None:
            return True
        plazo = self._archivo.lock_timeout_s if timeout is None else max(0.0, float(timeout))
        fin = time.monotonic() + plazo
        espera = _PUB_ESPERA_MIN_S
        while self.pending:
            self._mutar(_sin_cambio, blocking=False, solo_pendientes=True)
            resta = fin - time.monotonic()
            if not self.pending or resta <= 0:
                break
            time.sleep(min(espera, resta))
            espera = min(espera * 1.5, _PUB_ESPERA_MAX_S)
        return not self.pending

    def close(self, timeout: float = _PUB_PLAZO_SALIDA_S) -> bool:
        """Publica lo pendiente (hasta ``timeout`` s) y termina el hilo de fondo; no arranca otro. ``True`` si no quedó
        nada sin publicar. Idempotente. El :class:`HostGate` sigue sirviendo: lo que quede pendiente después lo
        publica el próximo :meth:`wait`/:meth:`report`, como sin hilo. Se llama solo al salir del proceso."""
        vacio = self.flush(timeout)
        with self._pub_cv:
            self._cerrado = True
            hilo = self._pub_hilo
            self._pub_cv.notify_all()
        if hilo is not None and hilo is not threading.current_thread():
            hilo.join(_PUB_PLAZO_JOIN_S)
        _CON_HILO.discard(self)
        return vacio

    def _tras_fork(self) -> None:
        """En el hijo de un ``fork`` solo vive el hilo que lo hizo: un candado que tenía otro hilo (el de fondo, por
        ejemplo) quedaría tomado para siempre. Los avisos pendientes son del padre: los publica él."""
        self._io = threading.Lock()
        self._cond = threading.Condition()
        self._pub_cv = threading.Condition()
        self._pub_hilo = None
        self._pub_proximo = float("inf")
        self._pendientes = []

    def _aplicar_evento(self, grupos: Dict[str, _Grupo], ev: Tuple) -> None:
        """Publica un aviso que quedó pendiente, con la hora en que llegó (no la de ahora)."""
        if ev[0] == "freno":
            _, g, cuando, ra, sent_at, status, reason = ev
            self._freno(grupos, g, cuando, ra, sent_at, status, reason)
        elif ev[0] == "ok":
            self._exito(grupos, ev[1], ev[2], ev[3] if len(ev) > 3 else None)

    def _freno(self, grupos: Dict[str, _Grupo], g: str, ahora: float, ra: Optional[float],
               sent_at: Optional[float], status: int, reason: str) -> float:
        st = grupos.get(g) or _Grupo()
        enviado = ahora if sent_at is None else min(float(sent_at), ahora)
        if ahora < st.until or enviado < st.until:
            nivel = st.level or self.base_s          # salió antes de que terminara el alto: alarga, no escala
        elif st.level and st.last_brake and ahora - st.last_brake < self.calm_s:
            nivel = min(st.level * self.factor, self.max_s)   # freno en una petición hecha DESPUÉS de esperar
        else:
            nivel = self.base_s                      # primer freno, o tras calm_s de calma
        w = float(ra) if ra is not None else nivel
        if w > 0 and self.jitter_s > 0:
            w += self._rng.uniform(0.0, self.jitter_s)
        st.level = nivel
        st.until = max(st.until, ahora + w)
        st.half_open = True
        st.probe_owner, st.probe_until = "", 0.0
        st.last_brake = max(st.last_brake, ahora)
        st.status, st.reason = int(status or 0), reason
        grupos[g] = st
        if isinstance(grupos, OrderedDict):
            grupos.move_to_end(g)
        return st.until

    @staticmethod
    def _exito(grupos: Dict[str, _Grupo], g: str, ahora: float, sent_at: Optional[float] = None) -> bool:
        st = grupos.get(g)
        if st is None or not st.half_open or ahora < st.until:
            return False                              # durante el alto un éxito no lo abre (venía de antes)
        if sent_at is not None and float(sent_at) < st.until - _HOLGURA_RELOJ_S:
            return False                              # salió ANTES de que terminara el alto: no es la prueba
        st.half_open, st.probe_owner, st.probe_until = False, "", 0.0
        return True

    # ---- API ---------------------------------------------------------------------------------------------
    def blocked_until(self, url: str, *, group: Optional[str] = None) -> Optional[float]:
        """Epoch en que termina el alto vigente del grupo de ``url``, o ``None`` si no hay alto."""
        st = self._ver(self.group_of(url, group))
        return st.until if st is not None and st.until > self._clock() else None

    def hold(self, url: str, seconds: float, *, reason: str = "manual", group: Optional[str] = None) -> float:
        """Alto manual de ``seconds`` (se suma al vigente si dura más). Al vencer, reanuda con prueba. → hasta."""
        g = self.group_of(url, group)

        def fn(grupos: Dict[str, _Grupo], ahora: float) -> float:
            st = grupos.get(g) or _Grupo()
            st.until = max(st.until, ahora + max(0.0, float(seconds)))
            st.half_open, st.probe_owner, st.probe_until = True, "", 0.0
            st.reason = reason
            grupos[g] = st
            return st.until
        hecho, hasta = self._mutar(fn)
        if not hecho:
            raise OSError("host_gate: no se pudo publicar el alto manual (bloqueo del archivo ocupado)")
        log.warning("host_gate: alto manual de %.1f s para el grupo %s (%s)", float(seconds), g, reason)
        return float(hasta)

    def release(self, url: str, *, group: Optional[str] = None) -> None:
        """Termina YA el alto vigente del grupo (decisión del operador). La reanudación sigue siendo con UNA petición
        de prueba: no abre de golpe."""
        g = self.group_of(url, group)

        def fn(grupos: Dict[str, _Grupo], ahora: float) -> None:
            st = grupos.get(g)
            if st is not None and st.until > ahora:
                st.until = ahora
        self._mutar(fn)
        with self._cond:
            self._capa.pop(g, None)

    def wait(self, url: str, *, group: Optional[str] = None, timeout: Optional[float] = None,
             sleep: Optional[Callable[[float], Any]] = None, owner: Optional[str] = None) -> float:
        """Bloquea mientras haya un alto vigente (o una prueba en curso) para el grupo de ``url``. Devuelve los
        segundos esperados. Si el alto pasa de ``timeout`` (o ``max_wait_s``) → :class:`HostBlocked`, sin esperar
        en vano cuando ya se sabe que no alcanza. ``timeout=0`` = no esperar nunca.

        ``sleep``/``owner`` (la vía async, :func:`talos.aio.make_async_fetcher`): cada espera es ``sleep(s)``, SIN el
        candado tomado (cede el loop en vez de dormir el hilo, cada ``poll_s`` como mucho), y la prueba del
        *half-open* es de ``owner``: todas las tareas del loop comparten hilo, y con el dueño por hilo salían juntas."""
        g = self.group_of(url, group)
        limite = self.max_wait_s if timeout is None else max(0.0, float(timeout))
        yo = owner or _yo()
        t0 = self._clock()
        while True:
            if self._archivo is not None:
                if self._pendientes:                                  # publica los avisos pendientes, sin esperar
                    self._mutar(_sin_cambio, blocking=False, solo_pendientes=True)   # el bloqueo (sondeo/hilo)
                self._refrescar()
            reclamar = False
            dormir: Optional[float] = None
            with self._cond:                                          # sin archivo: mirar y dormir es atómico
                st = self._local(g)
                ahora = self._clock()
                if st is None or (not st.half_open and ahora >= st.until):
                    return self._esperado(t0, ahora)
                conocido = ahora < st.until
                if not conocido and (not st.probe_owner or st.probe_until <= ahora or st.probe_owner == yo):
                    reclamar = True                                   # venció: me toca la prueba (half-open)
                else:
                    hasta = st.until if conocido else st.probe_until
                    transcurrido = ahora - t0
                    if limite is None or (transcurrido < limite and not (conocido
                                                                         and hasta - ahora > limite - transcurrido)):
                        dt = hasta - ahora if limite is None else min(hasta - ahora, limite - transcurrido)
                        tope = self.poll_s if (self._archivo is not None or not conocido or sleep) else 1.0
                        if sleep is None:
                            self._cond.wait(min(max(dt, 0.001), tope))
                            continue
                        dormir = min(max(dt, 0.001), tope)            # fuera del candado (abajo)
                    else:
                        self.stats["timeouts"] += 1
            if dormir is not None:
                sleep(dormir)                                         # type: ignore[misc]
                continue
            if reclamar:
                hecho, r = self._mutar(lambda grupos, a: self._tomar_prueba(grupos, g, a, yo))
                if hecho and r:
                    if r == "prueba":
                        with self._cond:
                            self.stats["probes"] += 1
                        log.info("host_gate: grupo %s, pasa la petición de prueba", g)
                    return self._esperado(t0, self._clock())
                continue
            _evento({"kind": "timeout", "group": g, "status": st.status, "reason": st.reason, "until": hasta,
                     "data_resource": True, "via": "gate", "t": ahora})
            raise HostBlocked(g, hasta, waited_s=transcurrido, status=st.status, reason=st.reason, now=ahora)

    def _tomar_prueba(self, grupos: Dict[str, _Grupo], g: str, ahora: float, yo: str) -> Any:
        """Dentro de la operación atómica: ¿puedo salir? ``"prueba"`` (soy la prueba), ``"abierto"`` o ``None``."""
        st = grupos.get(g)
        if st is None or (not st.half_open and ahora >= st.until):
            return "abierto"
        if ahora < st.until:
            return None
        if st.probe_owner and st.probe_until > ahora and st.probe_owner != yo:
            return None
        nueva = st.probe_owner != yo
        st.probe_owner, st.probe_until = yo, ahora + self.probe_timeout_s
        return "prueba" if nueva else "abierto"

    def _esperado(self, t0: float, ahora: float) -> float:
        w = max(0.0, ahora - t0)
        if w > 0.0005:
            with self._cond:
                self.stats["waits"] += 1
                self.stats["waited_s"] += w
        return w

    def classify(self, url: str, status: Optional[int], headers: Any = None, *, body: Any = None,
                 group: Optional[str] = None) -> Tuple[bool, str]:
        """``(es_freno, motivo)`` de una respuesta, sin registrar nada."""
        return self._clasificar(url, status, headers, body, group, registrar=False)

    def _clasificar(self, url: str, status: Optional[int], headers: Any, body: Any, group: Optional[str], *,
                    registrar: bool) -> Tuple[bool, str]:
        if status not in self.throttle_status:
            return False, ""
        if status != 403:
            return True, f"{status}"
        if self.forbidden == "never":
            return False, "403-forbidden"
        if self.forbidden == "always":
            return True, "403"
        if _cabecera(headers, "retry-after") is not None:
            return True, "403-retry-after"
        ahora = self._clock()
        clave = _clave_url(url)
        g = self.group_of(url, group)
        with self._cond:
            ok = self._ok.get(clave)
            st = self._grupos.get(g)
        if st is not None and st.last_brake and ahora - st.last_brake < self.calm_s:
            return True, "403-after-brake"
        if ok is not None and ahora - ok <= self.recent_ok_s:
            return True, "403-worked-recently"
        if body:
            from .httpflow import is_waf_block
            if is_waf_block(body, self.waf_signatures):
                return True, "403-waf"
        if self.burst_403 is not None:
            n, ventana = self.burst_403
            with self._cond:
                cola = self._r403.get(g)
                vistas = [(t, k) for t, k in (cola or ()) if t >= ahora - ventana]
                if registrar:
                    if cola is None:
                        cola = self._r403[g] = deque(maxlen=64)
                        if len(self._r403) > _MAX_GRUPOS:
                            self._r403.pop(next(iter(self._r403)))
                    cola.append((ahora, clave))
                distintas = len({k for _, k in vistas} | {clave})
            if distintas >= n:
                return True, "403-burst"
        return False, "403-forbidden"

    def report(self, url: str, status: Optional[int], headers: Any = None, *, resource_type: Optional[str] = None,
               via: str = "http", body: Any = None, sent_at: Optional[float] = None, group: Optional[str] = None,
               blocking: bool = True, sink: Optional[list] = None) -> bool:
        """Alimenta el alto con una respuesta. ``True`` si fue freno (y puso o alargó el alto).

        ``resource_type`` (del navegador) decide si el freno toca un recurso de DATOS (document/script/xhr/fetch;
        ``None`` = petición HTTP directa, que es de datos); ``sent_at`` = epoch en que salió la petición (si salió
        antes de que terminara el alto, no escala). ``blocking=False``: nunca espera el bloqueo del archivo.

        ``False`` solo dice que no fue freno. Si además hace falta saber si el aviso (el freno, o la reanudación que
        cierra la prueba) ya llegó a los demás procesos o quedó pendiente, :meth:`report_detail`."""
        return self.report_detail(url, status, headers, resource_type=resource_type, via=via, body=body,
                                  sent_at=sent_at, group=group, blocking=blocking, sink=sink).brake

    def report_detail(self, url: str, status: Optional[int], headers: Any = None, *,
                      resource_type: Optional[str] = None, via: str = "http", body: Any = None,
                      sent_at: Optional[float] = None, group: Optional[str] = None, blocking: bool = True,
                      sink: Optional[list] = None) -> ReportResult:
        """Como :meth:`report`, pero devuelve un :class:`ReportResult`: si fue freno (``brake``), si su aviso quedó sin
        publicar en el archivo compartido (``deferred``: «no se pudo publicar todavía», distinto de «no fue freno») y
        cuántos avisos quedan pendientes (``pending``)."""
        if status is None:
            return ReportResult(False, False, self.pending)
        g = self.group_of(url, group)
        es, motivo = self._clasificar(url, status, headers, body, group, registrar=True)
        ahora = self._clock()
        datos = resource_type is None or str(resource_type) in DATA_RESOURCE_TYPES
        if not es:
            # Cualquier respuesta que no es freno es el resultado de la prueba del half-open: el servidor atiende. Un
            # 404/500 (o un 403 que no frena) no es un dato limpio (ni «funcionó hace poco» ni evento ``ok``), pero
            # tampoco «la prueba no informó»: antes no la cerraba y los demás hilos esperaban ``probe_timeout_s``
            # (30 s) aunque la prueba ya había vuelto.
            abre = via != "browser" or resource_type in (None, "document")
            exito = status < 400
            with self._cond:
                if status == 403:
                    self.stats["forbidden"] += 1
                if exito:
                    k = _clave_url(url)
                    self._ok.pop(k, None)
                    self._ok[k] = ahora
                    if len(self._ok) > _MAX_URLS_OK:
                        self._ok.popitem(last=False)
                st = self._grupos.get(g)
                cerrar = (abre and st is not None and st.half_open and ahora >= st.until
                          and (sent_at is None or sent_at >= st.until - _HOLGURA_RELOJ_S))
            if exito and abre and datos:
                _evento({"kind": "ok", "group": g, "status": int(status), "via": via,
                         "resource_type": resource_type, "key": _clave_url(url), "t": ahora}, sink)
            diferido = False
            if cerrar:
                hecho, _ = self._mutar(lambda grupos, a: self._exito(grupos, g, a, sent_at), blocking=blocking,
                                       pendiente=("ok", g, ahora, sent_at))
                diferido = not hecho
            return ReportResult(False, diferido, self.pending)
        from .httpflow import parse_retry_after
        ra = parse_retry_after(_cabecera(headers, "retry-after"), now=ahora, cap=self.retry_after_max_s)
        pendiente = ("freno", g, ahora, ra, sent_at, int(status), motivo)
        if not blocking and self._archivo is not None:
            with self._cond:
                st = self._grupos.get(g)
                en_alto = st is not None and st.until > ahora
            if en_alto:
                # Ráfaga de 403 de subrecursos con el alto ya publicado: no escribir el archivo por cada una (≈27 ms
                # por escritura medidos en la máquina de pruebas, dentro del manejador del navegador). Quedan pendientes y
                # el hilo de fondo las publica en UNA escritura tras juntarlas ``_PUB_JUNTAR_S`` (o antes el próximo
                # wait()); el proceso ya las obedece por la capa local.
                self._diferir(pendiente, retraso=_PUB_JUNTAR_S, ocupado=False)
                assert st is not None                      # en_alto lo implica
                with self._cond:
                    hasta = max(self._capa.get(g, ahora), st.until)
                self._frenado(g, ahora, hasta, ra, motivo, status, datos, via, resource_type, url, sink)
                return ReportResult(True, True, self.pending)
        hecho, hasta = self._mutar(lambda grupos, a: self._freno(grupos, g, a, ra, sent_at, int(status), motivo),
                                   blocking=blocking, pendiente=pendiente)
        if not hecho:
            with self._cond:
                hasta = self._capa.get(g, ahora)
        self._frenado(g, ahora, hasta, ra, motivo, status, datos, via, resource_type, url, sink)
        return ReportResult(True, not hecho, self.pending)

    def _frenado(self, g: str, ahora: float, hasta: float, ra: Optional[float], motivo: str, status: int,
                 datos: bool, via: str, resource_type: Optional[str], url: str, sink: Optional[list]) -> bool:
        with self._cond:
            self.stats["brakes"] += 1
        log.warning("host_gate: freno %s en el grupo %s (%s, %s): alto de %.1f s", status, g,
                    resource_type or via, motivo, max(0.0, float(hasta) - ahora))
        _evento({"kind": "brake", "group": g, "status": int(status), "reason": motivo, "until": float(hasta),
                 "retry_after_s": ra, "data_resource": datos, "via": via, "resource_type": resource_type,
                 "key": _clave_url(url), "t": ahora}, sink)
        return True

    def listener(self, sink: Optional[list] = None) -> Callable[[Any], None]:
        """Manejador para ``context.on("response", ...)``/``page.on("response", ...)``: SOLO registra (no duerme, no
        lee el cuerpo, no espera el bloqueo del archivo). Los eventos van a ``sink`` o al recolector de la corrida
        activa al crear el manejador."""
        col = _recolector.get() if sink is None else sink
        from .resourcecache import es_acierto

        def _on_response(resp: Any) -> None:
            try:
                if es_acierto(resp):
                    return                    # servida por la caché inyectada de Talos: el servidor no la vio
                req = resp.request
                rtype = getattr(req, "resource_type", None)
                sent_at = None
                try:
                    st = float((getattr(req, "timing", None) or {}).get("startTime") or 0)
                    sent_at = st / 1000.0 if st > 0 else None
                except Exception:  # noqa: BLE001
                    sent_at = None
                self.report(resp.url, resp.status, getattr(resp, "headers", None), resource_type=rtype,
                            via="browser", sent_at=sent_at, blocking=False, sink=col)
            except Exception as exc:  # noqa: BLE001 — un manejador que lanza no debe romper el navegador
                log.debug("host_gate: respuesta no registrada (%s)", type(exc).__name__)
        return _on_response


def _al_salir() -> None:
    """``atexit``: cada :class:`HostGate` que arrancó el hilo de fondo publica lo pendiente (2 s como mucho) y lo
    termina. Corre antes que ``logging.shutdown`` (``atexit`` va en orden inverso y ``logging`` se importó antes)."""
    for gate in list(_CON_HILO):
        try:
            gate.close(_PUB_PLAZO_SALIDA_S)
        except Exception:  # noqa: BLE001 — al salir, un fallo de uno no frena a los demás
            pass


def _tras_fork_en_hijo() -> None:
    for gate in list(_CON_ARCHIVO):
        gate._tras_fork()


atexit.register(_al_salir)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_tras_fork_en_hijo)


# ---- integración opt-in -------------------------------------------------------------------------------------
_activo: contextvars.ContextVar = contextvars.ContextVar("talos_host_gate", default=None)
_recolector: contextvars.ContextVar = contextvars.ContextVar("talos_host_gate_eventos", default=None)
# ``(sleep, owner)`` de la petición en curso de la vía async (lo pone :func:`talos.aio._en_greenlet` en el contexto
# del greenlet): :func:`antes` espera cediendo el loop, con la prueba del half-open a nombre de esa petición.
_espera_async: contextvars.ContextVar = contextvars.ContextVar("talos_host_gate_espera_async", default=None)
# ``runner(fn)`` de la vía async (lo pone :func:`talos.aio._en_greenlet`): corre ``fn`` (sync) en un hilo cediendo el
# loop mientras tanto. Sin él (vía sync) ``fn`` corre en el sitio.
_io_async: contextvars.ContextVar = contextvars.ContextVar("talos_host_gate_io_async", default=None)


def _en_hilo(fn: Callable[[], Any]) -> Any:
    """Corre ``fn`` (la E/S del archivo compartido) en el sitio, o en un hilo si se llama desde la vía async."""
    runner = _io_async.get()
    return fn() if runner is None else runner(fn)


class _Eventos(list):
    """Eventos de UNA corrida. Un éxito solo se guarda si antes hubo un freno (sirve para saber si se superó)."""
    frenos = 0


def _evento(ev: dict, sink: Optional[list] = None) -> None:
    col = _recolector.get() if sink is None else sink
    if col is None:
        return
    if isinstance(col, _Eventos):
        if ev.get("kind") == "ok" and not col.frenos:
            return
        if ev.get("kind") != "ok":
            col.frenos += 1
    col.append(ev)


def current() -> Optional[HostGate]:
    """El alto activo en este contexto (lo pone :func:`activar`), o ``None``."""
    return _activo.get()


def from_config(cfg: Any) -> Optional[HostGate]:
    """``Config.host_gate``: ``False``/``None`` → apagado; ``True`` → :meth:`HostGate.shared`; una ruta → el
    compartido entre procesos con ese archivo; un :class:`HostGate` → ese."""
    v = getattr(cfg, "host_gate", None) if not isinstance(cfg, HostGate) else cfg
    if v is None or v is False:
        return None
    if isinstance(v, HostGate):
        return v
    if v is True:
        return HostGate.shared()
    if isinstance(v, (str, os.PathLike)):
        return HostGate.shared(shared_file=v)
    raise TypeError("Config.host_gate debe ser bool, una ruta o un HostGate")


@contextmanager
def activar(cfg_or_gate: Any) -> Iterator[Optional[list]]:
    """Activa el alto de ``cfg_or_gate`` en este contexto y recolecta sus eventos (lista; ``None`` si apagado)."""
    gate = from_config(cfg_or_gate) if cfg_or_gate is not None else None
    if gate is None:
        yield None
        return
    eventos = _Eventos()
    t1, t2 = _activo.set(gate), _recolector.set(eventos)
    try:
        yield eventos
    finally:
        _recolector.reset(t2)
        _activo.reset(t1)


@contextmanager
def use(gate: Optional[HostGate]) -> Iterator[Optional[list]]:
    """Activa ``gate`` para lo HTTP de Talos que corra en este contexto (``make_fetcher``, ``make_requester``...)."""
    with activar(gate) as ev:
        yield ev


def antes(url: str) -> Optional[float]:
    """Gancho ANTES de una petición: espera el alto del grupo. Devuelve el epoch de salida (o ``None`` si apagado)."""
    gate = _activo.get()
    if gate is None:
        return None
    espera = _espera_async.get()
    if espera is None:
        gate.wait(url)
    else:
        gate.wait(url, sleep=espera[0], owner=espera[1])
    return gate._clock()


def despues(url: str, resp: Any, sent_at: Optional[float]) -> None:
    """Gancho DESPUÉS de un salto HTTP: informa la respuesta al alto (``sent_at`` = lo que devolvió :func:`antes`)."""
    gate = _activo.get()
    if gate is None or sent_at is None:
        return
    status = getattr(resp, "status_code", None)
    body = None
    if status == 403:
        from .httpflow import _en_memoria, _texto
        body = _texto(resp) if _en_memoria(resp) else None
    gate.report(url, status, getattr(resp, "headers", None), via="http", body=body, sent_at=sent_at)


def instalar(ctx: Any, cfg: Any) -> Optional[HostGate]:
    """En un contexto de Playwright recién abierto: ``ctx.on("response", gate.listener())`` si hay alto (el de
    ``cfg`` o el activo). Lo deja en ``ctx.talos_host_gate``."""
    gate = from_config(cfg) or _activo.get()
    if gate is None:
        return None
    oyente = gate.listener()
    ctx.on("response", oyente)
    try:
        ctx.talos_host_gate = gate
        ctx.talos_host_gate_listener = oyente        # para quitarlo de un contexto ajeno (cdp_default_context)
    except Exception:  # noqa: BLE001
        pass
    return gate


def aplicar(result: Any, eventos: Optional[list]) -> Any:
    """Pone ``result.blocked``/``retry_after_s`` con los frenos vistos en la corrida. RN-02: si un freno tocó un
    recurso de DATOS y no lo superó una lectura limpia posterior (un ``document`` del navegador, o la misma URL por
    HTTP), la corrida no es un éxito: ``ok=False`` y el error lo dice (freno ≠ "no hay datos")."""
    if result is None or not eventos:
        return result
    frenos = [e for e in eventos if e.get("kind") in ("brake", "timeout")]
    if not frenos:
        return result
    oks = [e for e in eventos if e.get("kind") == "ok"]

    def superado(e: dict) -> bool:
        if e.get("kind") != "brake" or e.get("via") != "http":
            return False
        return any(o["t"] > e["t"] and o.get("group") == e.get("group")
                   and ((o.get("via") == "browser" and o.get("resource_type") == "document")
                        or (o.get("via") == "http" and o.get("key") == e.get("key"))) for o in oks)
    invalidan = [e for e in frenos if e.get("data_resource") and not superado(e)]
    ultimo = frenos[-1]
    hasta = max(float(e.get("until") or 0.0) for e in frenos)
    bloqueo = {"group": ultimo.get("group"), "status": ultimo.get("status") or None,
               "reason": ultimo.get("reason") or "", "until": hasta, "data_resource": bool(invalidan),
               "count": len(frenos)}
    try:
        result.blocked = bloqueo
        result.retry_after_s = round(max(0.0, hasta - time.time()), 3)
        meta = getattr(result, "meta", None)
        if isinstance(meta, dict):
            meta["host_gate"] = dict(bloqueo)
        sello = (meta or {}).get("submit_outcome") if isinstance(meta, dict) else None
        if invalidan and sello not in ("committed", "already_done"):
            if isinstance(meta, dict) and getattr(result, "error", None):
                meta["host_gate"]["error_previo"] = result.error
            result.ok = False
            result.error = (f"frenado por el servidor ({ultimo.get('status') or 'alto'}) en un recurso de datos del "
                            f"grupo {ultimo.get('group')}: reintentar tras retry_after_s (no leer como vacío)")
    except Exception as exc:  # noqa: BLE001 — un resultado congelado no tumba la corrida
        log.debug("host_gate: no se pudo anotar el resultado (%s)", type(exc).__name__)
    return result
