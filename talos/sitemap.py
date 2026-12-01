"""map_site: descubrimiento de URLs — ``sitemap.xml`` + índice recursivo + (opt-in) grafo de enlaces.

Complementa a ``runner._crawl_pages`` (que pagina DENTRO de una página de resultados): ``map_site`` recorre el
ESPACIO de URLs de un sitio. Alimenta ``RecipeBatchRunner`` (``SiteMapResult.entries`` → queries/params).

Estándares: sitemaps.org (índices + ``<lastmod>`` = PISTA, nunca saltar un fetch por un lastmod viejo; caps
50k/50MB defensivos). Egreso por el punto único de egreso (proxy-aware) y robots **strict**
(5xx/red = fail-closed) para el fetch MASIVO. Degrada limpio: los errores van a ``errors``, nunca lanza.

Cortado (prematuro para 1-3 portales gov): SERP (necesita API de búsqueda externa), subdominios, descubrimiento
de enlaces por navegador (si el listado es JS-only, eso ya es una receta con paginación).
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, List, Optional, Sequence
from urllib.parse import urlsplit

from .http import _DEFAULT_UA, make_fetcher, resolve_egress
from .readable import harvest_links

if TYPE_CHECKING:
    from .robots import RobotsChecker

log = logging.getLogger("talos.sitemap")

_MAX_BYTES = 50 * 1024 * 1024        # 50MB por documento (sitemaps.org) — anti entity-bomb / OOM
_MAX_PER_SITEMAP = 50_000            # 50k URLs por sitemap (sitemaps.org)
_MAX_SITEMAP_DEPTH = 3               # profundidad de índices anidados (anti-ciclo, además del `seen`)


@dataclass
class MapEntry:
    url: str
    lastmod: Optional[str] = None
    source: str = ""                  # "sitemap" | "index" | "robots" | "links"
    disallowed: bool = False          # robots.txt PROHÍBE esta URL (``crawl`` la rechazaría); se lista igual


@dataclass
class SiteMapResult:
    entries: List[MapEntry] = field(default_factory=list)
    truncated: bool = False           # se alcanzó `limit` → hay más URLs sin listar (no es "todo")
    errors: List[str] = field(default_factory=list)


def _gunzip_capped(data: bytes, cap: int) -> Optional[bytes]:
    """Descomprime gzip de forma INCREMENTAL con tope de SALIDA. ``gzip.decompress(data)[:cap]` materializaba TODO
    el flujo en memoria ANTES del recorte → una bomba de descompresión (50MB de ceros → ~50GB) tumbaba el proceso
    (OOM). Aquí se acumula en un bucle y se ABORTA en cuanto la salida supera ``cap`` (registra y devuelve None)."""
    dec = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)     # 16+ = cabecera gzip
    out = bytearray()
    try:
        chunk = dec.decompress(data, cap + 1)              # tope duro de salida en la 1ª pasada
        out += chunk
        while dec.unconsumed_tail and len(out) <= cap:     # resto del input pendiente (por el límite de salida)
            out += dec.decompress(dec.unconsumed_tail, cap + 1 - len(out))
    except Exception:  # noqa: BLE001 — flujo gzip corrupto
        return None
    if len(out) > cap:                                     # excedió el tope → bomba de descompresión → rechazar
        return None
    return bytes(out)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]     # nombre local sin namespace ({...}url → url)


def _child_text(el, name: str) -> Optional[str]:
    for c in el:
        if _local(c.tag) == name and c.text:
            return c.text.strip()
    return None


def _same_host(a: str, b: str) -> bool:
    return urlsplit(a).netloc.lower() == urlsplit(b).netloc.lower()


def _passes(url: str, include, exclude) -> bool:
    if include and not any(re.search(p, url) for p in include):
        return False
    if exclude and any(re.search(p, url) for p in exclude):
        return False
    return True


def map_site(url: str, *, limit: int = 1000, include: Optional[List[str]] = None,
             exclude: Optional[List[str]] = None, follow_links: bool = False, max_depth: int = 1,
             proxy: Optional[str] = None, require_proxy: bool = False, robots: Optional["RobotsChecker"] = None,
             strict_robots: bool = True, rate: Optional[Any] = None, same_host: bool = True,
             timeout: float = 15.0, user_agent: str = _DEFAULT_UA,
             exclude_disallowed: bool = False, block_private: bool = False, allow_hosts: Sequence[str] = (),
             proxy_dns: Optional[bool] = None) -> SiteMapResult:
    """Descubre URLs de ``url`` vía sitemaps (+ enlaces opt-in). Devuelve :class:`SiteMapResult` (nunca lanza,
    salvo ``EgressError`` si ``require_proxy`` sin proxy → fail-closed).

    Las URL que robots.txt prohíbe se listan con ``MapEntry.disallowed=True`` (no se piden); con
    ``exclude_disallowed=True`` se omiten del resultado. Si robots no es evaluable y ``strict_robots``, se
    marcan como prohibidas (fail-closed).

    ``block_private`` (apagado = idéntico a antes; ``crawl`` lo toma de ``Config.block_private_networks``): guarda SSRF
    de :mod:`talos.netguard` en cada petición (la semilla, ``robots.txt``, los sitemaps y los enlaces, cada salto de
    sus redirecciones): un destino interno no se pide y queda en ``errors``. ``allow_hosts`` y ``proxy_dns`` como en
    :func:`~talos.http.make_fetcher`. Un ``robots`` que pase quien llama sale por su propio egreso."""
    out = SiteMapResult()
    proxy = resolve_egress(proxy, require_proxy=require_proxy)      # fail-closed si se exige proxy y no hay
    guarda = ({"block_private": True, "allow_hosts": tuple(allow_hosts or ()), "proxy_dns": proxy_dns}
              if block_private else {})
    fetch = make_fetcher(user_agent, proxy=proxy, **guarda)
    if fetch is None:
        out.errors.append("sin cliente HTTP (falta el extra [fast])")
        return out
    _name, get = fetch
    # Lectura ACOTADA en streaming con la misma sesión, egreso y guarda: ``resp.content[:_MAX_BYTES]`` recortaba DESPUÉS
    # de que el cliente leyera todo el cuerpo (y lo descomprimiera por ``Content-Encoding``): un sitemap hostil de unos
    # KB con ``Content-Encoding: gzip`` inflaba GB en memoria. Un fetcher sin ``.session`` (un doble) va como antes.
    acotado = None
    if getattr(get, "session", None) is not None:
        from .http import make_requester
        acotado = make_requester(user_agent, proxy=proxy, session=get.session, stream=True, **guarda)
    if robots is None:
        from .robots import RobotsChecker
        robots = RobotsChecker(user_agent=user_agent, strict=strict_robots, proxy=proxy, guard=guarda or None)

    def _get_bytes(u: str):
        if rate is not None:
            try:
                rate.wait(u)
            except Exception as _exc:  # noqa: BLE001
                log.debug("el limitador de ritmo falló; se sigue sin esperar (%s)", type(_exc).__name__)
                pass
        try:
            resp = (acotado[1]("GET", u, lang="en-US,en;q=0.9", timeout=timeout) if acotado is not None
                    else get(u, "en-US,en;q=0.9", timeout))
        except Exception as exc:  # noqa: BLE001
            out.errors.append(f"fetch {u}: {str(exc)[:80]}")
            return None
        if acotado is not None:
            from .http import close_response, iter_body
            try:
                if getattr(resp, "status_code", 0) >= 400:
                    out.errors.append(f"fetch {u}: status {resp.status_code}")
                    return None
                buf = bytearray()
                for trozo in iter_body(resp):
                    buf += trozo
                    if len(buf) >= _MAX_BYTES:                # como el recorte de antes, sin leer el resto
                        break
                data = bytes(buf[:_MAX_BYTES])
            except Exception:  # noqa: BLE001
                return None
            finally:
                close_response(resp)
        else:
            if getattr(resp, "status_code", 0) >= 400:
                out.errors.append(f"fetch {u}: status {resp.status_code}")
                return None
            try:
                data = resp.content[:_MAX_BYTES]
            except Exception:  # noqa: BLE001
                return None
        if u.lower().endswith(".gz") or data[:2] == b"\x1f\x8b":
            data = _gunzip_capped(data, _MAX_BYTES)        # incremental + tope de SALIDA (anti bomba de descompresión)
            if data is None:
                out.errors.append(f"gzip {u}: corrupto o excede el tope de {_MAX_BYTES} bytes descomprimidos")
                return None
        return data

    seen_sitemaps: set = set()
    seen_urls: set = set()

    def _add(u: str, lastmod, source: str) -> bool:
        """Agrega una URL si pasa host/filtros/no-dup. Devuelve False si se llenó (limit) → cortar."""
        if len(out.entries) >= limit:
            out.truncated = True
            return False
        if same_host and not _same_host(u, url):
            return True
        if u in seen_urls or not _passes(u, include, exclude):
            return True
        try:
            blocked = not robots.can_fetch(u)
        except Exception:  # noqa: BLE001 — robots no evaluable: en strict se trata como prohibida
            blocked = bool(strict_robots)
        seen_urls.add(u)
        if blocked and exclude_disallowed:
            return True
        out.entries.append(MapEntry(url=u, lastmod=lastmod, source=source, disallowed=blocked))
        return True

    def _process_sitemap(sm_url: str, depth: int) -> None:
        if sm_url in seen_sitemaps or depth > _MAX_SITEMAP_DEPTH or len(out.entries) >= limit:
            return
        seen_sitemaps.add(sm_url)
        data = _get_bytes(sm_url)
        if not data:
            return
        try:
            root = ET.fromstring(data)                    # ElementTree NO expande entidades externas (seguro)
        except Exception as exc:  # noqa: BLE001
            out.errors.append(f"xml {sm_url}: {str(exc)[:60]}")
            return
        kind = _local(root.tag)
        if kind == "sitemapindex":
            children = [c for c in root if _local(c.tag) == "sitemap"][:_MAX_PER_SITEMAP]
            for sm in children:
                loc = _child_text(sm, "loc")
                if not loc:
                    continue
                # SSRF: el <loc> de un índice lo controla el sitio objetivo (no confiable). Aplicar el MISMO
                # same_host que a las URLs finales ANTES de fetchear el sitemap anidado — sin esto, un
                # sitemapindex malicioso hace que el crawler haga GET a hosts arbitrarios (metadata interna, etc.).
                if same_host and not _same_host(loc, url):
                    continue
                if strict_robots:
                    try:
                        if not robots.can_fetch(loc):
                            continue
                    except Exception:  # noqa: BLE001 — strict: robots no evaluable → no entrar
                        continue
                _process_sitemap(loc, depth + 1)          # índice recursivo (cap por depth + seen)
        elif kind == "urlset":
            for entry in list(root)[:_MAX_PER_SITEMAP]:
                if _local(entry.tag) != "url":
                    continue
                loc = _child_text(entry, "loc")
                if not loc:
                    continue
                if not _add(loc, _child_text(entry, "lastmod"), "sitemap"):
                    return

    # 1) Sitemaps declarados en robots.txt (Sitemap:) + 2) el convencional /sitemap.xml
    seeds: List[str] = []
    try:
        seeds.extend(robots.sitemaps(url))
    except Exception:  # noqa: BLE001
        pass
    parts = urlsplit(url)
    seeds.append(f"{parts.scheme}://{parts.netloc}/sitemap.xml")
    for sm in dict.fromkeys(seeds):                        # dedup preservando orden
        # SSRF: un «Sitemap:» de robots.txt también lo controla el sitio objetivo; mismo same_host que a los hijos de un índice
        if same_host and not _same_host(sm, url):
            continue
        _process_sitemap(sm, 0)

    # 3) Grafo de enlaces (opt-in): BFS somero desde la URL, robots-aware, por el seam (proxy)
    if follow_links and len(out.entries) < limit:
        frontier = [url]
        depth = 0
        visited_pages: set = set()
        while frontier and depth < max_depth and len(out.entries) < limit:
            nxt: List[str] = []
            for page in frontier:
                if page in visited_pages:
                    continue
                visited_pages.add(page)
                try:
                    if not robots.can_fetch(page):        # strict: 5xx robots → no entrar 
                        continue
                except Exception as exc:  # noqa: BLE001 — robots no evaluable: en strict NO se entra (como arriba)
                    if strict_robots:
                        log.debug("sitemap: robots no evaluable para una página (%s); no se entra",
                                  type(exc).__name__)
                        continue
                data = _get_bytes(page)
                if not data:
                    continue
                try:
                    html = data.decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    continue
                for link in harvest_links(html, page):
                    if same_host and not _same_host(link, url):
                        continue
                    if not _add(link, None, "links"):
                        return out
                    # Solo SEGUIR (fetchear + cosechar) los enlaces que pasan los filtros: _add devuelve True también
                    # cuando SALTÓ el link por 'exclude' o duplicado, así que encolar sin re-chequear hacía que un
                    # endpoint EXCLUIDO (p.ej. /logout) se fetcheara igual (efecto de lado) y se listaran sus
                    # descendientes — 'exclude' quedaba anulado para el grafo de enlaces.
                    if _passes(link, include, exclude) and link not in visited_pages:
                        nxt.append(link)
            frontier = nxt
            depth += 1
    return out
