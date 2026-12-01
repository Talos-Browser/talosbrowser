"""TalosBrowser — automatización de navegador para scraping y verificación: recetas con runtime determinista,
extracción por escalera (LLM opcional), captcha de texto, sesión navegador↔HTTP y evidencia; el sigilo es opt-in.

Uso mínimo:

    from talos import Talos, Config, Headless
    from talos.sources.base import Source            # define tu fuente (ver examples/quickstart.py)

    class MiFuente(Source):
        name = "mi_fuente"; start_url = "https://example.com"
        def navigate(self, page, query): page.goto(self.start_url)
        def extract(self, page): return page.title()

    talos = Talos(sources=[MiFuente()])              # model= solo si el sitio tiene captcha
    res = talos.run("mi_fuente", "consulta")
"""
from .config import Config, Headless
from .result import Result, Evidence
from .talos import Talos
from .sources.base import Source
from .pool import BatchRunner
from .throttle import RateLimiter, polite_sleep
from .extract import page_to_markdown, extract_to
from .metrics import Metrics, get_logger, log_kv
from .healing import heal_fill, heal_click, resolve_selector
from .recipe import Recipe, Step, Field
from .journal import Journal
from .runner import RecipeRunner, RunResult
from .ladder import extract_fields, extract_tables
from .session import export_profile, import_profile, is_logged_in
# Sesión de una CUENTA (casos 08 y 09): comprobación por HTTP, latido y un solo inicio de sesión entre hilos/procesos.
from .sessioncheck import check_http, keepalive, Heartbeat
from .account import (SessionHost, Account, Lease, LoginError, LoginRequiredError, LoginTimeoutError, LeaseTimeoutError,
                      ForeignContextError)
from .record import record, assemble_recipe
from .agent import explore, repair, failure_from, ExploreResult, RepairResult, ReadOnlyViolation
from .readable import to_markdown, harvest_links, page_metadata, MarkdownDoc
from .reader import ReadResult
from .http import http_capture, make_fetcher, resolve_egress, EgressError
from .changes import SnapshotStore, ChangeSet, ChangeLog, track, symmetric_diff, to_json_patch
from .ocr_legere import LegereOcr
from .proxypool import ProxyPool, ProxyEndpoint
from .sitemap import map_site, MapEntry, SiteMapResult
from .survey import SiteManual      # la función es talos.survey.survey (no se exporta: taparía al módulo)
from .crawler import crawl, CrawlResult      # módulo crawler.py (evita colisión con la función talos.crawl)
# Sigilo: fingerprint COHERENTE por identidad + inyección de coherencia por JS (opt-in vía Config.spoof_fingerprint).
from .fingerprint import Fingerprint, DeviceProfile, generate, check_coherence, is_coherent
from .fingerprint_inject import build_init_script
# Humanización conductual pura (opt-in vía Config.humanize; la aplica el runner).
from . import human
from .human import mouse_path, type_delays, scroll_steps
# Lote PARALELO por hilos (opt-in vía Config.parallel_workers): un Talos/Chromium por hilo.
from .concurrent import ParallelBatch
# Ejecución DURABLE (opt-in): at-most-once genérico + reintento con backoff + saga de compensación.
from .durable import IdempotencyLedger, with_retry, run_with_compensation, sleep_ms, SagaError
# CORPUS de recetas auto-mejorable (opt-in vía Config.corpus_dir): prior/few-shot para autorar portales nuevos.
from .corpus import RecipeCorpus, recipe_signature
# Raíz común de las excepciones propias de Talos (cada una conserva además su base de siempre).
from .errors import TalosError

__all__ = [
    "TalosError", "Talos", "Config", "Headless", "Result", "Evidence", "Source",
    "BatchRunner", "RateLimiter", "polite_sleep",
    "page_to_markdown", "extract_to",
    "Metrics", "get_logger", "log_kv",
    "heal_fill", "heal_click", "resolve_selector",
    # Recetas (Fase 0): el artefacto de datos + runner determinista + escalera de extracción.
    "Recipe", "Step", "Field", "Journal", "RecipeRunner", "RunResult",
    "extract_fields", "extract_tables",
    # Sesión/identidad (Fase 2): portabilidad de perfiles + testigo de sesión.
    "export_profile", "import_profile", "is_logged_in",
    "check_http", "keepalive", "Heartbeat", "SessionHost", "Account", "Lease",
    "LoginError", "LoginRequiredError", "LoginTimeoutError", "LeaseTimeoutError", "ForeignContextError",
    # Modo GRABAR (Fase 3): autoría manual de recetas.
    "record", "assemble_recipe",
    # Modo AGENTE (Fase 4): autoría automática (explorar) + reparación de recetas.
    "explore", "repair", "failure_from", "ExploreResult", "RepairResult", "ReadOnlyViolation",
    # read(): cualquier URL → markdown/links/metadata (Firecrawl /scrape, self-hosted + determinista).
    "to_markdown", "harvest_links", "page_metadata", "MarkdownDoc", "ReadResult",
    "http_capture", "make_fetcher", "resolve_egress", "EgressError",
    # change-tracking: diff por-registro determinista (detectar qué registros cambiaron).
    "SnapshotStore", "ChangeSet", "ChangeLog", "track", "symmetric_diff", "to_json_patch",
    # OCR baterías-incluidas (opcional): LegereOCR vía el seam ocr=.
    "LegereOcr",
    # Pool de proxies: egreso sticky-por-identidad + salud/cooldown + IP institucional + fail-closed.
    "ProxyPool", "ProxyEndpoint",
    # map_site: descubrimiento de URLs (sitemap + índice + enlaces) → alimenta RecipeBatchRunner.
    "map_site", "MapEntry", "SiteMapResult", "SiteManual",
    # crawl: sitio completo en una llamada = map → extraer (RecipeBatchRunner) → change-tracking.
    "crawl", "CrawlResult",
    # Sigilo: identidades coherentes + inyección de coherencia por JS (opt-in Config.spoof_fingerprint).
    "Fingerprint", "DeviceProfile", "generate", "check_coherence", "is_coherent", "build_init_script",
    # Humanización conductual (opt-in Config.humanize).
    "human", "mouse_path", "type_delays", "scroll_steps",
    # Lote paralelo por hilos (opt-in Config.parallel_workers).
    "ParallelBatch",
    # Ejecución durable (opt-in): idempotencia genérica + retry + saga.
    "IdempotencyLedger", "with_retry", "run_with_compensation", "sleep_ms", "SagaError",
    # Corpus de recetas auto-mejorable (opt-in Config.corpus_dir).
    "RecipeCorpus", "recipe_signature",
]
__version__ = "0.2.0"
