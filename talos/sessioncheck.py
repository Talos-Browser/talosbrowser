"""Comprobación BARATA de la sesión por HTTP y latido (caso 09 de las mejoras 2026-10-06).

Por qué existe. El inicio de sesión bajo demanda del runner navegaba a ``start_url`` en CADA corrida solo para mirar
el selector testigo: una página entera (en el portal medido, unas 120 peticiones) para saber si la sesión sirve. Y
nadie mantenía viva una sesión ociosa: tras unos minutos sin tareas el portal la cerraba y la siguiente tarea volvía
a iniciar sesión aunque la identidad nunca se hubiera cerrado.

* :func:`check_http` hace UNA petición por el egreso de Talos (:func:`talos.http.make_fetcher`, jar con ámbito) y
  responde ``True`` (sirve), ``False`` (manda al inicio de sesión) o ``None`` (no se sabe). ``False`` SOLO si la URL
  final o el contenido casan ``login_when``; ``None`` ante un freno (403/429/5xx, página de WAF), un error, un
  autoenvío federado sin seguir (WS-Fed/SAML, ver caso 05) o cualquier otra duda (3xx sin destino, 4xx).
* **Política**: solo el «sí» ahorra el navegador. Un «no» o un ``None`` nunca inician sesión por sí solos: quien
  llama confirma con la página (ver ``Recipe.session_check`` en el runner y :class:`talos.account.SessionHost`).
* **Lo renovado vuelve al contexto SOLO con un «sí».** Ante un «no» o una duda no se toca el navegador: si el
  servidor borró la sesión en una respuesta dudosa (un freno, un formulario federado a medias), aplicarlo mataría
  una sesión que el navegador aún podría salvar; el navegador confirma con su propia petición.
* :class:`Heartbeat` es el latido: un hilo que, mientras nadie usa la cuenta, llama a la comprobación cada N s.
  Se pausa con tareas en curso, NUNCA inicia sesión y se detiene limpio. :func:`keepalive` lo arma sobre una
  :class:`~talos.cookiesession.TalosSession`; :class:`talos.account.SessionHost` lo integra con su almacén.

Módulo sin dependencias nuevas; los mensajes y registros nunca llevan cookies ni contenido (solo conteos y motivos).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter, deque
from typing import Any, Callable, Iterable, Optional, Sequence, Union

from .cookiesession import TalosSession

log = logging.getLogger("talos.sessioncheck")

LoginWhen = Union[str, Sequence[str], Callable[[str, str], bool]]
_MAX_TEXTO = 262_144            # se mira el contenido hasta 256 KB (un login no esconde su formulario más abajo)
_LANG = "es-CO,es;q=0.9,en;q=0.8"


def login_matcher(login_when: LoginWhen) -> Callable[[str, str], bool]:
    """Función ``(url_final, contenido) -> bool`` que dice si una respuesta ES la página de inicio de sesión.

    ``login_when`` acepta: una expresión regular (sin distinguir mayúsculas) que se busca en la URL final O en el
    contenido; con prefijo ``url:`` solo en la URL y con ``text:`` solo en el contenido; una lista de ellas (basta
    una); o una función ``(url, texto) -> bool`` que se usa tal cual. Vacío → ``ValueError`` (una expresión vacía
    casaría con todo y cualquier respuesta parecería el inicio de sesión)."""
    if login_when is None:
        raise ValueError("login_when es obligatorio: sin él no se puede decir que la sesión NO sirve")
    if callable(login_when):
        return login_when
    patrones = [login_when] if isinstance(login_when, str) else list(login_when)
    compilados = []
    for p in patrones:
        p = str(p or "")
        tipo, sep, resto = p.partition(":")
        donde = tipo.strip().lower() if sep and tipo.strip().lower() in ("url", "text") else "any"
        expr = resto if donde != "any" else p
        if not expr.strip():
            raise ValueError("login_when tiene una expresión vacía (casaría con todo)")
        compilados.append((donde, re.compile(expr, re.IGNORECASE)))
    if not compilados:
        raise ValueError("login_when vacío: pasa al menos una expresión (p. ej. 'url:/login' o 'text:Iniciar sesión') que reconozca la página de inicio de sesión")

    def _casa(url: str, texto: str) -> bool:
        for donde, rx in compilados:
            if donde in ("url", "any") and rx.search(url or ""):
                return True
            if donde in ("text", "any") and rx.search((texto or "")[:_MAX_TEXTO]):
                return True
        return False
    return _casa


def _texto(resp: Any) -> str:
    try:
        t = resp.text
    except Exception:  # noqa: BLE001 — cuerpo binario o no decodificable
        return ""
    return t[:_MAX_TEXTO] if isinstance(t, str) else ""


def check_http(ctx_or_session: Any, url: str, *, login_when: LoginWhen, timeout: float = 15.0,
               proxy: Optional[str] = None, user_agent: Optional[str] = None, lang: str = _LANG,
               follow_autopost: bool = False, autopost_hosts: Iterable[str] = (),
               waf_signatures: Optional[Sequence[str]] = None, detail: Optional[dict] = None,
               require_proxy: bool = False) -> Optional[bool]:
    """¿Sirve la sesión? UNA petición GET a ``url`` por el egreso de Talos con las cookies de ``ctx_or_session``.

    ``ctx_or_session``: un contexto de navegador (se copian sus cookies CON ámbito; lo que el servidor renueve vuelve
    al contexto solo si la respuesta es ``True``, y debe llamarse desde el hilo del contexto) o una
    :class:`~talos.cookiesession.TalosSession` (se usa tal cual: lo que el servidor fije queda en ella, como en un
    navegador). Devuelve:

    * ``True``: respuesta 2xx que NO casa ``login_when`` (ni es un freno ni un autoenvío pendiente);
    * ``False``: la URL final o el contenido casan ``login_when`` (el portal mandó al inicio de sesión);
    * ``None``: freno (403/429/5xx o página de WAF), error de red, sin cliente HTTP, autoenvío federado sin seguir
      (con ``follow_autopost`` se sigue, ver :mod:`talos.httpflow`), 3xx sin destino u otro 4xx. Ante la duda, ``None``.

    ``detail`` (un ``dict``) recibe el diagnóstico: ``reason`` (``ok``, ``login``, ``freno``, ``autoenvio``,
    ``error``, ``estado``, ``redireccion``, ``sin_cliente``), ``status``, ``renewed`` y ``hops``. Nunca valores de
    cookies ni contenido.

    Egreso: ``proxy`` si se da; si no, el de ``ctx_or_session`` (``talos_egress``: un contexto de
    :class:`~talos.browser.TalosBrowser` con ``Config.proxy``, o una sesión que nació de uno o de una cuenta).
    ``require_proxy=True`` (o exigido por el contexto/sesión) sin proxy → :class:`~talos.http.EgressError` ANTES de
    cualquier petición: no es una duda (``None``) sino un egreso prohibido."""
    from .http import make_fetcher
    from .httpflow import classify_failure, detect_autopost, is_waf_block

    casa = login_matcher(login_when)            # antes de la red: un login_when inválido es un error de quien llama
    info = detail if detail is not None else {}
    info.clear()
    ctx = None
    if isinstance(ctx_or_session, TalosSession):
        sess = ctx_or_session
    else:
        ctx = ctx_or_session
        try:
            sess = TalosSession.from_context(ctx)
        except Exception as exc:  # noqa: BLE001 — contexto cerrado o sin cookies(): no se sabe
            info.update(reason="error", error=type(exc).__name__)
            return None
    kw: dict = dict(proxy=proxy, session=sess, follow_autopost=bool(follow_autopost),
                    autopost_hosts=tuple(autopost_hosts or ()), require_proxy=bool(require_proxy))
    r = make_fetcher(user_agent, **kw) if user_agent else make_fetcher(**kw)
    if r is None:
        info.update(reason="sin_cliente")
        return None
    _cliente, get = r
    try:
        resp = get(url, lang, timeout)
    except Exception as exc:  # noqa: BLE001 — red, TLS, bucle de redirecciones: duda, nunca «no»
        info.update(reason="error", error=type(exc).__name__)
        return None
    traza = getattr(resp, "talos", None)
    status = getattr(resp, "status_code", None)
    info.update(status=status, renewed=bool(getattr(traza, "renewed", False)),
                hops=len(getattr(traza, "urls", []) or []))
    final = str(getattr(resp, "url", "") or "") or ((getattr(traza, "urls", None) or [url])[-1])
    if getattr(traza, "autopost_pending", None):
        info["reason"] = "autoenvio"
        return None
    if not isinstance(status, int):
        info["reason"] = "error"
        return None
    if status >= 400:
        transitorio, _ra = classify_failure(resp, waf_signatures=waf_signatures)
        info["reason"] = "freno" if transitorio else "estado"
        return None
    if status >= 300:
        info["reason"] = "redireccion"
        return None
    texto = _texto(resp)
    if not follow_autopost and detect_autopost(texto, final) is not None:
        info["reason"] = "autoenvio"             # renovación federada que el HTTP no completa: decide el navegador
        return None
    if is_waf_block(texto, waf_signatures):
        info["reason"] = "freno"
        return None
    if casa(final, texto):
        info["reason"] = "login"
        return False
    info["reason"] = "ok"
    if ctx is not None and sess.renewed:
        try:
            sess.to_context(ctx)
        except Exception as exc:  # noqa: BLE001 — la sesión sirve igual; solo no se pudo devolver la renovación
            log.warning("check_http: no se pudo devolver la renovación al contexto (%s)", type(exc).__name__)
    return True


class Heartbeat:
    """Latido: un hilo que cada ``every_s`` llama a ``beat()`` (``True``/``False``/``None``) mientras NADIE usa la
    cuenta. Nunca inicia sesión: solo comprueba, y lo que la comprobación renueve lo guarda quien la arma.

    * ``is_busy()`` → ``True`` = hay tareas: el latido de ese turno se SALTA (cuenta ``pausado``).
    * ``guard`` (un candado opcional) se toma durante cada latido completo (mirar ``is_busy`` + la petición): quien
      empieza una tarea bajo el mismo candado nunca se cruza con un latido en vuelo. Carrera que evita: tarea y
      latido usando a la vez una sesión que el portal rota en cada petición.
    * ``gate`` (opcional): fábrica de un *context manager* que se abre tras ``is_busy`` y dura todo el latido. Si
      entrega una etiqueta (``str``), el latido se SALTA y la cuenta con ella; si entrega ``None``, se late dentro.
      :class:`talos.account.SessionHost` lo usa con ``machine_wide`` para coordinar procesos (``cedido``: otro
      proceso es el que late; ``pausado``: hay préstamos o un inicio de sesión en otro proceso).
    * ``on_exit`` (opcional): se llama en el hilo del latido al terminar su bucle (soltar lo que el latido tomó).
    * :meth:`stop` despierta al hilo (no espera a que venza el intervalo) y lo une; un latido en vuelo termina.
    * ``counts``: ``vivo`` / ``muerto`` / ``incierto`` / ``pausado`` / ``error`` (y las etiquetas de ``gate``);
      ``history``: los últimos ``(epoch, resultado)``. Un ``beat`` que lanza cuenta ``error`` y vale ``None`` (el
      hilo sigue)."""

    def __init__(self, beat: Callable[[], Optional[bool]], every_s: float, *,
                 is_busy: Optional[Callable[[], bool]] = None, guard: Optional[Any] = None,
                 gate: Optional[Callable[[], Any]] = None, on_exit: Optional[Callable[[], Any]] = None,
                 name: str = "talos-latido", history: int = 64):
        every = float(every_s)
        if not every > 0:
            raise ValueError("every_s debe ser > 0")
        self.every_s = every
        self._beat = beat
        self._is_busy = is_busy or (lambda: False)
        self._guard = guard
        self._gate = gate
        self._on_exit = on_exit
        self._name = name
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._mu = threading.Lock()
        self.counts: Counter = Counter()
        self.history: deque = deque(maxlen=max(1, int(history)))

    @property
    def running(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def start(self) -> "Heartbeat":
        with self._mu:
            if self.running and not self._stop.is_set():
                return self
            # Carrera «rearranque perdido»: tras ``stop(timeout)`` con un latido en vuelo el hilo viejo sigue vivo
            # hasta terminarlo y luego sale. El nuevo lleva su propio evento y espera a que el viejo termine (un latido
            # a la vez; el ``on_exit`` del viejo corre antes del primer latido del nuevo).
            viejo = self._thread if self.running else None
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._loop, args=(self._stop, viejo), name=self._name,
                                            daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: Optional[float] = None) -> bool:
        """Para el latido. ``True`` si el hilo terminó dentro de ``timeout`` (``None`` = esperar lo que dure el
        latido en vuelo). Idempotente; llamado desde el propio hilo del latido no se une a sí mismo."""
        self._stop.set()
        t = self._thread
        if t is None or t is threading.current_thread():
            return True
        t.join(timeout)
        return not t.is_alive()

    def _loop(self, stop: Optional[threading.Event] = None, viejo: Optional[threading.Thread] = None) -> None:
        stop = self._stop if stop is None else stop
        if viejo is not None:
            viejo.join()
        try:
            while not stop.wait(self.every_s):
                self.tick()
        finally:
            if self._on_exit is not None:
                try:
                    self._on_exit()
                except Exception as exc:  # noqa: BLE001 — soltar es best-effort; el hilo termina igual
                    log.warning("latido: on_exit lanzó %s", type(exc).__name__)

    def tick(self) -> str:
        """Un latido ahora (lo usa el hilo; también sirve en pruebas). Devuelve ``vivo``, ``muerto``, ``incierto``,
        ``pausado`` o ``error``."""
        if self._guard is None:
            return self._tick()
        with self._guard:
            return self._tick()

    def _tick(self) -> str:
        if self._stop.is_set():
            return "pausado"
        try:
            ocupado = bool(self._is_busy())
        except Exception:  # noqa: BLE001 — ante la duda, no molestar a una tarea
            ocupado = True
        if ocupado:
            self.counts["pausado"] += 1
            return "pausado"
        if self._gate is None:
            return self._latir()
        try:
            with self._gate() as motivo:
                if motivo:
                    self.counts[str(motivo)] += 1
                    return str(motivo)
                return self._latir()
        except Exception as exc:  # noqa: BLE001 — la compuerta falló: ante la duda no se late
            log.warning("latido: la compuerta lanzó %s", type(exc).__name__)
            self.counts["error"] += 1
            return "error"

    def _latir(self) -> str:
        try:
            r = self._beat()
            etiqueta = "vivo" if r is True else "muerto" if r is False else "incierto"
        except Exception as exc:  # noqa: BLE001 — un latido roto no tumba el hilo
            log.warning("latido: la comprobación lanzó %s", type(exc).__name__)
            r, etiqueta = None, "error"
        self.counts[etiqueta] += 1
        self.history.append((time.time(), r))
        return etiqueta

    def __enter__(self) -> "Heartbeat":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def keepalive(session: TalosSession, url: str, *, login_when: LoginWhen, every_s: float,
              is_busy: Optional[Callable[[], bool]] = None,
              on_renew: Optional[Callable[[TalosSession], Any]] = None, **check_kw: Any) -> Heartbeat:
    """Latido YA ARRANCADO sobre una :class:`~talos.cookiesession.TalosSession`: cada ``every_s`` (si
    ``is_busy`` no dice lo contrario) hace :func:`check_http` con ella; lo que el servidor renueve queda en la sesión
    y, si el resultado es ``True`` y hubo renovación, se llama ``on_renew(session)`` (p.ej. para guardarla). Nunca
    inicia sesión. Pare con ``hb.stop()``. ``check_kw`` va a :func:`check_http` (``proxy``, ``require_proxy``…): el
    egreso se valida AQUÍ, así que exigir proxy sin tenerlo lanza :class:`~talos.http.EgressError` sin arrancar el
    hilo (en el hilo solo contaría ``error`` en cada latido)."""
    if not isinstance(session, TalosSession):
        raise TypeError("keepalive necesita una TalosSession (para una cuenta use SessionHost.start_heartbeat)")
    login_matcher(login_when)                   # validar ya, no en el hilo
    from .http import egress_for
    egress_for(check_kw.get("proxy"), session, require_proxy=bool(check_kw.get("require_proxy", False)))

    def _beat() -> Optional[bool]:
        r = check_http(session, url, login_when=login_when, **check_kw)
        if r is True and on_renew is not None and session.renewed:
            on_renew(session)
        return r
    return Heartbeat(_beat, every_s, is_busy=is_busy).start()
