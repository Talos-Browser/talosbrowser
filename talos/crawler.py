"""crawl: sitio COMPLETO en una llamada = map_site (descubrir) → RecipeBatchRunner (extraer) →
change-tracking (versionar). Composición DELGADA de piezas que ya existen (crawl = lo mínimo).

Firecrawl ``/crawl`` recorre un dominio y devuelve el contenido de cada página. Aquí: se descubren las URLs
(sitemap+índice+enlaces, robots-aware), se aplica UNA receta a cada una reusando el navegador con breaker+
watchdog+alerta del ``RecipeBatchRunner``, y —opcional— se versiona cada registro (``change_store``) para el
objetivo real: estar más al día que un portal de datos abiertos. Egreso/ robots / throttle se heredan del punto único de egreso, el descubrimiento y el runner.

Contrato de la receta: su URL objetivo debe ser ``"{query}"`` (cada URL descubierta entra como ``query``).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterable, List, Optional

from .sitemap import SiteMapResult, map_site

if TYPE_CHECKING:
    from .recipe import Recipe
    from .talos import Talos

log = logging.getLogger("talos.crawler")


def _derive_make_talos(talos, cfg) -> Callable[[], "Talos"]:
    """Fabrica un ``make_talos()`` por defecto a partir del ``talos`` ya construido, para el ejecutor PARALELO.

    ``ParallelBatch`` exige una FÁBRICA que devuelva un :class:`~talos.talos.Talos` NUEVO por hilo (Playwright sync
    NO es thread-safe y el estado por-instancia —``_rate_limiter``/``_robots_checker``/…— no puede compartirse). Aquí
    reconstruimos un Talos equivalente al del llamante replicando SUS parámetros públicos de construcción (mismo
    ``config`` —y por tanto misma identidad/perfil, egreso y throttle—, mismos modelos, mismo OCR y misma política de
    evidencia). ``config``/modelos/OCR se COMPARTEN entre hilos a propósito (son inmutables o thread-safe por diseño);
    lo que NUNCA se comparte es el Talos ni sus objetos de Playwright, que nacen frescos por hilo. Si el llamante
    quiere otro control (p.ej. no compartir el modelo), pasa su propio ``make_talos`` al entry-point ``crawl``."""
    from .talos import Talos
    model = getattr(talos, "model", None)
    sources = list(getattr(talos, "_sources", {}).values())
    return lambda: Talos(
        model=model,
        sources=sources,
        config=cfg,
        capture_evidence=getattr(talos, "capture_evidence", True),
        extract_model=getattr(talos, "extract_model", None),
        captcha_model=getattr(talos, "captcha_model", None),
        ocr=getattr(talos, "ocr", None),
    )


@dataclass
class CrawlResult:
    entries: SiteMapResult                        # lo descubierto (URLs + truncated + errors)
    results: list = field(default_factory=list)   # un RunResult por URL (los no intentados, con meta['batch_status'])
    changed: list = field(default_factory=list)   # los RunResult cuyo registro CAMBIÓ (si hubo change_store)


def crawl(talos: "Talos", url: str, recipe: "Recipe", *, limit: int = 1000, include: Optional[List[str]] = None,
          exclude: Optional[List[str]] = None, follow_links: bool = False, max_depth: int = 1,
          change_store: Any = None, change_log: Any = None, change_ignore: Iterable[str] = (), dlq: Any = None,
          portal: Optional[str] = None,
          breaker_threshold: int = 3, item_budget_s: float = 180, prefer_http: bool = True,
          throttle: bool = True, respect_robots: bool = True, strict_robots: bool = True,
          make_talos: Optional[Callable[[], "Talos"]] = None, uniform_results: bool = True, **run_kw: Any) -> CrawlResult:
    """Recorre el sitio de ``url`` aplicando ``recipe`` a cada URL descubierta. ``change_store`` (SnapshotStore)
    activa el change-tracking por registro; ``CrawlResult.changed`` lista los que cambiaron. El proxy/require_proxy
    salen de ``talos.config`` (fail-closed heredado). ``throttle``/``respect_robots`` ON por defecto (gov).

    Ejecución de LOTE (serial vs. PARALELO):
        Por defecto (``config.parallel_workers == 0``) la extracción de las URLs descubiertas es SERIAL vía
        :class:`~talos.pool.RecipeBatchRunner` (un navegador por ítem, con circuit-breaker POR PORTAL, watchdog y
        heartbeat: el camino resiliente para escritura desatendida). Si ``config.parallel_workers > 0`` se enruta por
        :class:`~talos.concurrent.ParallelBatch` (un Talos/Chromium por hilo, hasta ``parallel_workers`` navegadores
        casi simultáneos) para throughput cuando el cuello es la LATENCIA de red.

        TRADE-OFF (por qué el paralelo es OPT-IN y sólo para lotes de LECTURA): ``ParallelBatch`` NO trae el
        circuit-breaker por-portal ni el heartbeat del runner serial, y CADA hilo tiene su PROPIO rate-limiter —el
        portal ve hasta ``parallel_workers`` peticiones casi a la vez, y un portal caído ya no "corta" el lote (cada
        ítem falla por su cuenta). Por eso en ESCRITURA desatendida conviene el serial (o hacer sharding por portal y
        un ``crawl`` paralelo por shard). Ante CUALQUIER fallo al montar/lanzar el paralelo se DEGRADA al serial (el
        resultado del run principal nunca depende de esta ruta auxiliar).

        ``make_talos``: fábrica opcional ``() -> Talos`` que ``ParallelBatch`` invoca UNA vez por hilo (Playwright
        sync no es thread-safe → un Talos NUEVO por hilo, jamás compartido). Si es ``None`` se deriva del ``talos``
        recibido (:func:`_derive_make_talos`). Ignorado en el camino serial (``parallel_workers == 0``).

    ``uniform_results`` (camino serial): ``True`` (defecto) → los ítems no intentados o que lanzaron salen como
    ``RunResult`` (``ok=False``, ``meta["batch_status"]``); ``False`` → ``dict`` como antes."""
    from .pool import RecipeBatchRunner
    from .runner import _guarda_ssrf
    cfg = getattr(talos, "config", None)
    entries = map_site(url, limit=limit, include=include, exclude=exclude, follow_links=follow_links,
                       max_depth=max_depth, proxy=getattr(cfg, "proxy", None),
                       require_proxy=getattr(cfg, "require_proxy", False), strict_robots=strict_robots,
                       rate=getattr(talos, "_rate_limiter", None), **_guarda_ssrf(cfg))   # SSRF: la del Config
    urls = [e.url for e in entries.entries]
    if not urls:
        return CrawlResult(entries=entries)

    # OPT-IN: si config.parallel_workers>0, extraer las URLs en PARALELO por hilos (ParallelBatch). Best-effort y
    # aislado del run principal: si el montaje/lanzamiento del paralelo falla por cualquier motivo, results queda en
    # None y se cae al SERIAL de siempre (RecipeBatchRunner) sin cambiar el resultado. Con parallel_workers==0 esta
    # rama ni se toca → comportamiento IDÉNTICO al histórico.
    results = None
    workers = int(getattr(cfg, "parallel_workers", 0) or 0)
    if workers > 0:
        try:
            from .concurrent import ParallelBatch
            factory = make_talos or _derive_make_talos(talos, cfg)
            batch = ParallelBatch(factory, max_workers=workers)
            # NOTA: ``portal`` es concepto del breaker SERIAL (no existe en el paralelo) → NO se reenvía. El resto de
            # kwargs viajan igual que en run_many: cada uno acaba en RecipeRunner.run vía Talos.run_recipe. Sin
            # ``params_for`` porque en crawl cada URL descubierta ES la query (la receta apunta a "{query}").
            results = batch.run(recipe, urls, item_budget_s=item_budget_s, dlq=dlq,
                                change_store=change_store, change_log=change_log, change_ignore=change_ignore,
                                prefer_http=prefer_http, throttle=throttle, respect_robots=respect_robots, **run_kw)
        except Exception:  # noqa: BLE001 — feature auxiliar: si el paralelo no arranca, se degrada al serial
            log.warning("crawl paralelo (parallel_workers=%d) falló al montarse; se degrada al serial",
                        workers, exc_info=True)
            results = None

    if results is None:
        runner = RecipeBatchRunner(talos, breaker_threshold=breaker_threshold, uniform_results=uniform_results)
        results = runner.run_many(recipe, urls, dlq=dlq, portal=portal, item_budget_s=item_budget_s,
                                  change_store=change_store, change_log=change_log, change_ignore=change_ignore,
                                  prefer_http=prefer_http, throttle=throttle, respect_robots=respect_robots, **run_kw)
    changed = []
    if change_store is not None:
        for r in results:
            meta = getattr(r, "meta", None)               # con uniform_results=False los no intentados son dicts (sin .meta)
            if isinstance(meta, dict) and (meta.get("change") or {}).get("status") == "changed":
                changed.append(r)
    return CrawlResult(entries=entries, results=results, changed=changed)
