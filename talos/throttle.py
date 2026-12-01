"""Rate-limiter cortés (anti-burst) para no martillar los portales.

Dos piezas complementarias:

- :class:`RateLimiter`: garantiza un intervalo mínimo entre peticiones (opcionalmente
  por dominio) más un *jitter* aleatorio, para que el patrón temporal no parezca un
  bot disparando ráfagas. Es thread-safe mediante un lock simple.
- :func:`polite_sleep`: pausa puntual basada en la ventana ``[min_delay_ms, max_delay_ms]``
  de la configuración, útil entre acciones dentro de una misma página.

Ejemplo::

    from talos.throttle import RateLimiter, polite_sleep

    limiter = RateLimiter(400, 1500)
    limiter.wait("https://example.com/...")            # respeta el ritmo por dominio
    ...
    polite_sleep(config)  # pausa cortés entre clics
"""
from __future__ import annotations

import random
import threading
import time
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlsplit

if TYPE_CHECKING:  # pragma: no cover - solo para type hints, evita import circular
    from .config import Config


# Cota LRU del estado por-dominio (``_next_allowed`` y ``_risk``). Un proceso Talos de larga vida (servidor) reusa la
# MISMA instancia de limitador vía ``talos._rate_limiter`` y va acumulando una entrada por cada host distinto que
# jamás se evicta (reset() no se llama en ningún flujo normal) → el mapa crecería monotónicamente con el nº de
# dominios vistos durante toda la vida del proceso. Con este tope, cada mapa se comporta como una caché LRU: al
# insertar/usar un dominio se mueve al final y, si se excede la cota, se descarta el MENOS usado recientemente. El
# universo objetivo (unos pocos portales) es pequeño, así que en la práctica nunca se toca; solo acota el peor caso.
_MAX_TRACKED_DOMAINS = 4096


def _touch_and_cap(store: dict, key: str, value: float) -> None:
    """Inserta/actualiza ``key`` moviéndola al FINAL (pop+set = orden LRU) y, si el mapa excede la cota, evicta la
    entrada menos usada recientemente (la primera en orden de inserción). El caller debe tener el lock tomado."""
    store.pop(key, None)                       # quita el orden viejo para reinsertar al final (recién usado)
    store[key] = value
    if len(store) > _MAX_TRACKED_DOMAINS:
        store.pop(next(iter(store)))           # evicta el dominio menos usado recientemente


def _domain(url: Optional[str]) -> str:
    """Extrae el HOST normalizado de una URL para usarlo como clave de ritmo.

    Normaliza igual que ``corpus._host_of`` (minúsculas, descarta userinfo, puerto y el prefijo ``www.``) para
    que el MISMO host físico caiga SIEMPRE en el mismo cubo: sin esto, ``x.example.org``, ``x.example.org:443``,
    ``www.x.example.org`` y ``user@x.example.org`` tendrían cubos distintos → hasta 2-3x el ritmo por dominio pretendido
    (anti-burst parcialmente desactivado). Si la URL es ``None``/vacía/sin host → clave global ``""``.
    """
    if not url:
        return ""
    try:
        netloc = urlsplit(url).netloc.lower()
        host = netloc.split("@")[-1].split(":", 1)[0]     # descarta credenciales y puerto
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


class RateLimiter:
    """Limitador de ritmo con intervalo mínimo por dominio más jitter aleatorio.

    Cada llamada a :meth:`wait` bloquea —si hace falta— hasta que haya pasado un
    intervalo mínimo aleatorio (tomado de ``[min_ms, max_ms]``) desde la última
    petición al mismo dominio. Esto reparte las peticiones en el tiempo y evita
    ráfagas que delatan automatización.

    Args:
        min_ms: Límite inferior del intervalo mínimo entre peticiones, en milisegundos.
        max_ms: Límite superior del intervalo mínimo entre peticiones, en milisegundos.
            Si es menor que ``min_ms`` se ajusta a ``min_ms`` (intervalo fijo).
        per_domain: Si es ``True`` (por defecto) el ritmo se contabiliza de forma
            independiente por dominio; si es ``False`` se comparte una única cola
            global para todas las URLs.

    Nota:
        Es thread-safe: un único :class:`threading.Lock` protege el estado interno.
        El ``sleep`` se hace **fuera** del lock para no serializar a hilos que
        apuntan a dominios distintos.
    """

    def __init__(self, min_ms: int, max_ms: int, per_domain: bool = True) -> None:
        self.min_ms = max(0, int(min_ms))
        self.max_ms = max(self.min_ms, int(max_ms))
        self.per_domain = per_domain
        self._lock = threading.Lock()
        # Marca de tiempo (monotónica) del próximo instante permitido por dominio.
        self._next_allowed: dict[str, float] = {}

    def _interval_s(self) -> float:
        """Devuelve un intervalo mínimo aleatorio (con jitter) en segundos."""
        return random.uniform(self.min_ms, self.max_ms) / 1000.0

    def wait(self, url: Optional[str] = None) -> float:
        """Bloquea hasta respetar el intervalo mínimo (con jitter) para el dominio.

        Args:
            url: URL de la petición que se va a realizar. Se usa solo para derivar
                el dominio cuando ``per_domain`` es ``True``; si es ``None`` o no
                tiene host, se cae a la clave global.

        Returns:
            Segundos realmente dormidos (``0.0`` si no hubo que esperar). Útil para
            logging/observabilidad.
        """
        key = _domain(url) if self.per_domain else ""
        now = time.monotonic()
        interval = self._interval_s()

        with self._lock:
            next_allowed = self._next_allowed.get(key, 0.0)
            start = max(now, next_allowed)
            # Reservamos ya el siguiente turno para que hilos concurrentes se encolen
            # en serie en lugar de colapsar sobre el mismo instante. _touch_and_cap reinserta la clave al final
            # (LRU) y acota el mapa para que no crezca sin límite en un proceso de larga vida.
            _touch_and_cap(self._next_allowed, key, start + interval)
            sleep_for = start - now

        if sleep_for > 0:
            time.sleep(sleep_for)
        return max(0.0, sleep_for)

    def reset(self, url: Optional[str] = None) -> None:
        """Olvida el ritmo acumulado de un dominio (o de todos si ``url`` es ``None``).

        Args:
            url: Si se indica, limpia solo el cubo de ese dominio; si es ``None``,
                reinicia el limitador por completo.
        """
        with self._lock:
            if url is None:
                self._next_allowed.clear()
            else:
                # MISMA derivación de clave que wait(): con per_domain=False el cubo vive bajo "" (global), así que
                # un reset por-URL debe apuntar a "" — antes usaba _domain(url) crudo y NO limpiaba nada.
                self._next_allowed.pop(_domain(url) if self.per_domain else "", None)


class AdaptiveRateLimiter:
    """Ritmo por dominio que se PAGA solo cuando un detector lo justifica (velocidad, L2).

    El problema: un retardo fijo de 400-1500 ms por petición se le cobra a TODOS los dominios, incluidos los que
    no tienen detección de bots (muchos portales públicos/internos). Eso es pagar un seguro contra una amenaza
    que a menudo no está — y es justo lo que hace lento "actuar como persona".

    Este limitador mantiene un **riesgo** por dominio en ``[0, 1]`` que ESCALA el retardo entre un piso rápido
    (``floor_ms``) y la ventana cortés completa (``[min_ms, max_ms]``):

        riesgo 0  → ~``floor_ms``            (rápido: el dominio no ha mostrado detección)
        riesgo 1  → ``[min_ms, max_ms]``     (cortés completo: como el ``RateLimiter`` clásico)

    Dinámica **asimétrica** (reacciona rápido al peligro, se relaja despacio, estilo AIMD): :meth:`penalize`
    sube el riesgo de golpe cuando el runner observa un bloqueo/captcha/reto; :meth:`reward` lo baja de a poco
    con cada petición limpia. La POLÍTICA (riesgo inicial, cuánto sube/baja) la fija el caller; esta clase es el
    mecanismo. Thread-safe (un lock; el ``sleep`` va fuera del lock).
    """

    def __init__(self, min_ms: int, max_ms: int, *, floor_ms: int = 0, initial_risk: float = 1.0,
                 per_domain: bool = True) -> None:
        self.min_ms = max(0, int(min_ms))
        self.max_ms = max(self.min_ms, int(max_ms))
        self.floor_ms = max(0, min(int(floor_ms), self.min_ms))     # el piso no puede superar el mínimo cortés
        self.initial_risk = _clamp01(initial_risk)
        self.per_domain = per_domain
        self._lock = threading.Lock()
        self._risk: dict[str, float] = {}
        self._next_allowed: dict[str, float] = {}

    def _key(self, url: Optional[str]) -> str:
        return _domain(url) if self.per_domain else ""

    def risk(self, url: Optional[str] = None) -> float:
        """Riesgo actual del dominio (``initial_risk`` si nunca se ajustó)."""
        with self._lock:
            return self._risk.get(self._key(url), self.initial_risk)

    def penalize(self, url: Optional[str] = None, amount: float = 0.5) -> float:
        """Sube el riesgo del dominio (bloqueo/captcha/reto observado). Devuelve el nuevo riesgo."""
        return self._nudge(url, +abs(amount))

    def reward(self, url: Optional[str] = None, amount: float = 0.05) -> float:
        """Baja el riesgo del dominio (petición limpia). Devuelve el nuevo riesgo."""
        return self._nudge(url, -abs(amount))

    def _nudge(self, url: Optional[str], delta: float) -> float:
        key = self._key(url)
        with self._lock:
            r = _clamp01(self._risk.get(key, self.initial_risk) + delta)
            _touch_and_cap(self._risk, key, r)   # LRU + cota: el riesgo por-dominio no crece sin límite
            return r

    def window_ms(self, url: Optional[str] = None) -> tuple[float, float]:
        """Ventana ``(eff_min, eff_max)`` en ms para el dominio, escalada por su riesgo. Determinista (sin jitter)
        → es el punto de prueba del mecanismo."""
        r = self.risk(url)
        eff_min = self.floor_ms + r * (self.min_ms - self.floor_ms)
        eff_max = self.floor_ms + r * (self.max_ms - self.floor_ms)
        return (eff_min, eff_max)

    def _interval_s(self, url: Optional[str]) -> float:
        eff_min, eff_max = self.window_ms(url)
        return random.uniform(eff_min, eff_max) / 1000.0

    def wait(self, url: Optional[str] = None) -> float:
        """Bloquea hasta respetar el intervalo (escalado por riesgo) desde la última petición al dominio.
        Devuelve los segundos dormidos (0.0 si no hubo que esperar)."""
        key = self._key(url)
        now = time.monotonic()
        interval = self._interval_s(url)
        with self._lock:
            start = max(now, self._next_allowed.get(key, 0.0))
            _touch_and_cap(self._next_allowed, key, start + interval)   # LRU + cota (ver RateLimiter.wait)
            sleep_for = start - now
        if sleep_for > 0:
            time.sleep(sleep_for)
        return max(0.0, sleep_for)

    def reset(self, url: Optional[str] = None) -> None:
        """Olvida ritmo Y riesgo de un dominio (o de todos si ``url`` es ``None``)."""
        with self._lock:
            if url is None:
                self._next_allowed.clear()
                self._risk.clear()
            else:
                k = self._key(url)                        # respeta per_domain (con False, el cubo/riesgo vive en "")
                self._next_allowed.pop(k, None)
                self._risk.pop(k, None)


def make_rate_limiter(config: "Config"):
    """Construye el limitador de ritmo a partir de la config (adaptativo si ``adaptive_throttle``, clásico si no).
    Fábrica ÚNICA para que el runner y el ejecutor paralelo produzcan el MISMO limitador — y para poder COMPARTIR
    una sola instancia thread-safe entre los N workers de :class:`talos.concurrent.ParallelBatch`, de modo que el
    espaciado por dominio y el riesgo adaptativo se contabilicen GLOBALMENTE entre navegadores (sin esto, N Talos
    con N limitadores independientes disparan ~Nx el ritmo mínimo por dominio y no comparten el freno adaptativo)."""
    md = int(getattr(config, "min_delay_ms", 0) or 0)
    mx = int(getattr(config, "max_delay_ms", md) or md)
    if getattr(config, "adaptive_throttle", False):
        return AdaptiveRateLimiter(md, mx, floor_ms=int(getattr(config, "throttle_floor_ms", 0) or 0),
                                   initial_risk=float(getattr(config, "throttle_initial_risk", 1.0)))
    return RateLimiter(md, mx)


def _clamp01(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else float(x)


def polite_sleep(config: "Config") -> float:
    """Pausa cortés puntual basada en la ventana de retardo de la configuración.

    Duerme ``random.uniform(config.min_delay_ms, config.max_delay_ms) / 1000``
    segundos. Pensada para insertar entre acciones (clics, llenado de campos)
    dentro de una misma página, donde no aplica el ritmo por dominio.

    Args:
        config: Configuración de Talos; se leen ``min_delay_ms`` y ``max_delay_ms``.

    Returns:
        Segundos dormidos.
    """
    low = max(0, int(config.min_delay_ms))
    high = max(low, int(config.max_delay_ms))
    seconds = random.uniform(low, high) / 1000.0
    time.sleep(seconds)
    return seconds
