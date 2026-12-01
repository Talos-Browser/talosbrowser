"""Cortesía: respetar ``robots.txt`` (transversal del plan).

Una librería de scraping seria respeta ``robots.txt`` por reputación y por exposición legal — sobre todo
si la usa una entidad pública. Esto es OPT-IN (el caller decide): por defecto NO bloquea nada (compatibilidad
hacia atrás), pero expone un checker fácil de cablear en el runner/crawler.

Sin dependencias nuevas: usa ``urllib.robotparser`` (stdlib). Cachea por host (una lectura por dominio).

**Polaridad (RFC 9309 §2.3.1):** ``4xx`` (típico 404 = sin robots) → **fail-OPEN** (permitir); ``5xx``/red/
timeout/parse-fail → depende de ``strict``: por defecto **fail-OPEN** (histórico de scrapers, retrocompatible
para el uso opt-in de LECTURA de 1-3 portales), pero con ``strict=True`` → **fail-CLOSED** (DISALLOW ALL: un
robots que responde 503 dice "no sé si puedo, no entres"). El crawler/map masivo usa ``strict=True``.
"""
from __future__ import annotations

import logging
import urllib.error
import urllib.request
from collections import OrderedDict
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

log = logging.getLogger("talos.robots")

DEFAULT_UA = "TalosBrowser"
_FETCH_TIMEOUT_S = 5.0
# Tope de LECTURA del cuerpo de robots.txt (host NO confiable): un robots legítimo son unos pocos KB; 1MB es holgado.
# Sin tope, un servidor hostil podía responder un cuerpo enorme / un stream continuo (cada chunk dentro del socket-
# timeout, que es por-recv, no un deadline total) → ``resp.read()`` bufferizaba TODO en memoria → OOM del proceso.
# Paridad con el fetch hermano de sitemap (que ya capa a ``_MAX_BYTES``).
_MAX_ROBOTS_BYTES = 1024 * 1024
_MAX_HOSTS = 256      # tope LRU del caché de parsers: un crawl largo no acumula un parser por host visitado
_DENY_ALL = object()   # sentinela: "no sé → prohibir todo" (fail-closed). Distinto de None (= fail-open).


class _GuardedBody:
    """La respuesta en streaming de :meth:`RobotsChecker._open_guarded` con la forma que usa ``_parser_for``."""

    def __init__(self, resp, trozos, cerrar):
        self._resp, self._trozos, self._cerrar = resp, trozos, cerrar

    def __enter__(self) -> "_GuardedBody":
        return self

    def __exit__(self, *exc) -> None:
        self._cerrar(self._resp)

    def read(self, n: int) -> bytes:
        buf = bytearray()
        for trozo in self._trozos(self._resp):
            buf += trozo
            if len(buf) >= n:
                break
        return bytes(buf[:n])


class RobotsChecker:
    """Verifica permisos de ``robots.txt`` por host, cacheando la lectura.

    Uso::

        rc = RobotsChecker(user_agent="MiBot")            # fail-open (default, retrocompatible)
        rc = RobotsChecker(user_agent="MiBot", strict=True)  # fail-closed ante 5xx/red (crawl gov)
        if rc.can_fetch("https://sitio.com/ruta"):
            ...   # permitido
        delay = rc.crawl_delay("https://sitio.com/ruta")   # segundos o None
    """

    def __init__(self, user_agent: str = DEFAULT_UA, *, timeout: float = _FETCH_TIMEOUT_S,
                 strict: bool = False, proxy: str | None = None, guard: dict | None = None):
        self.user_agent = user_agent or DEFAULT_UA
        self.timeout = timeout
        self.strict = strict
        self.proxy = proxy                    # egreso por proxy también para robots.txt (no fugar la IP en map masivo)
        # Guarda SSRF (opt-in; ``None`` = urllib como antes): los kwargs de :func:`talos.http.make_requester`
        # (``block_private``, ``allow_hosts``, ``proxy_dns``). Con ella robots.txt sale por el egreso de Talos: cada
        # salto revisado (urllib seguía una redirección a 127.0.0.1 o a 169.254.169.254) y conexión a la IP revisada.
        self.guard = dict(guard) if guard else None
        self._cache: "OrderedDict[str, object]" = OrderedDict()   # LRU de ``_MAX_HOSTS``; host -> RobotFileParser | None (fail-open) | _DENY_ALL (fail-closed)

    def _robots_url(self, url: str) -> str:
        parts = urlsplit(url)
        return urljoin(f"{parts.scheme}://{parts.netloc}", "/robots.txt")

    def _open(self, req):
        """Abre la petición, por el proxy si se configuró (ProxyHandler) → robots.txt tampoco sale por la IP cruda."""
        if self.guard:
            return self._open_guarded(req.full_url)
        if self.proxy:
            handler = urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
            return urllib.request.build_opener(handler).open(req, timeout=self.timeout)
        return urllib.request.urlopen(req, timeout=self.timeout)   # nosec B310 — HTTP(S) público

    def _open_guarded(self, url: str) -> "_GuardedBody":
        """``GET`` de robots.txt con la guarda (``self.guard``) y en streaming: ``read(n)`` lee a lo sumo ``n`` bytes.
        Un estado ``>= 400`` se lanza como ``HTTPError`` (la misma polaridad que urllib); un destino bloqueado, como
        :class:`~talos.netguard.BlockedDestinationError` (= red: fail-closed en ``strict``)."""
        from .http import close_response, iter_body, make_requester
        par = make_requester(self.user_agent, proxy=self.proxy, stream=True, **self.guard)
        if par is None:
            raise RuntimeError("sin cliente HTTP para la guarda (falta el extra [fast])")
        resp = par[1]("GET", url, timeout=self.timeout)
        status = int(getattr(resp, "status_code", 0) or 0)
        if status >= 400:
            close_response(resp)
            raise urllib.error.HTTPError(url, status, "robots.txt", None, None)
        return _GuardedBody(resp, iter_body, close_response)

    def _unreadable(self, robots_url: str, why: str, *, status: int | None = None) -> object:
        """Política ante robots.txt ILEGIBLE. 4xx (client error/404) SIEMPRE fail-open (no hay reglas que aplicar).
        5xx/red/timeout/parse-fail → fail-CLOSED si ``strict`` (no sé = no entro), fail-open si no."""
        client_err = status is not None and 400 <= status < 500
        if client_err or not self.strict:
            log.debug("robots %s ilegible (%s, status=%s) → fail-open", robots_url, why, status)
            return None
        log.warning("robots %s ilegible (%s, status=%s) → fail-CLOSED (strict)", robots_url, why, status)
        return _DENY_ALL

    def _parser_for(self, url: str) -> object:
        host = urlsplit(url).netloc
        if host in self._cache:
            self._cache.move_to_end(host)
            return self._cache[host]
        robots_url = self._robots_url(url)
        result: object
        try:
            req = urllib.request.Request(robots_url, headers={"User-Agent": self.user_agent})
            with self._open(req) as resp:                # por el proxy si está configurado (no fuga la IP)
                # LEER ACOTADO: pedir a lo sumo el tope+1 (``read(N)`` devuelve tras N bytes aunque el host siga
                # enviando) → memoria acotada aunque el host sea hostil. Si supera el tope, robots ILEGIBLE (respeta
                # la polaridad strict/fail-open de ``_unreadable``); un robots real jamás llega a 1MB.
                raw = resp.read(_MAX_ROBOTS_BYTES + 1)
                if len(raw) > _MAX_ROBOTS_BYTES:
                    result = self._unreadable(robots_url, "demasiado grande", status=None)
                else:
                    parser = RobotFileParser()
                    parser.parse(raw.decode("utf-8", errors="replace").splitlines())
                    result = parser
        except urllib.error.HTTPError as exc:                # urllib LANZA para 4xx Y 5xx
            result = self._unreadable(robots_url, "HTTP", status=getattr(exc, "code", None))
        except Exception as exc:  # noqa: BLE001 — red/timeout/DNS/parse (sin status) → 5xx-equivalente
            result = self._unreadable(robots_url, str(exc)[:80], status=None)
        self._cache[host] = result
        self._cache.move_to_end(host)
        while len(self._cache) > _MAX_HOSTS:
            self._cache.popitem(last=False)              # el host menos reciente se vuelve a leer si regresa
        return result

    def can_fetch(self, url: str) -> bool:
        """¿``robots.txt`` permite a nuestro UA pedir ``url``? True si no hay robots (fail-open); False si
        ``strict`` y el robots fue ilegible por 5xx/red (fail-closed)."""
        p = self._parser_for(url)
        if p is _DENY_ALL:
            return False
        if p is None:
            return True
        try:
            return p.can_fetch(self.user_agent, url)          # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 — no evaluable: fail-open salvo en modo estricto (fail-closed)
            log.debug("robots: can_fetch no evaluable (%s)", type(exc).__name__)
            return not self.strict

    def sitemaps(self, url: str) -> list:
        """URLs de ``Sitemap:`` declaradas en robots.txt (RobotFileParser.site_maps, stdlib ≥3.8). [] si no hay."""
        p = self._parser_for(url)
        if p is None or p is _DENY_ALL:
            return []
        try:
            sm = p.site_maps()                            # type: ignore[attr-defined]
            return list(sm) if sm else []
        except Exception:  # noqa: BLE001
            return []

    def crawl_delay(self, url: str) -> float | None:
        """Retardo de rastreo declarado para nuestro UA (segundos), o None si no hay."""
        p = self._parser_for(url)
        if p is None or p is _DENY_ALL:
            return None
        try:
            d = p.crawl_delay(self.user_agent)                # type: ignore[attr-defined]
            return float(d) if d is not None else None
        except Exception:  # noqa: BLE001
            return None

    def clear(self) -> None:
        self._cache.clear()
