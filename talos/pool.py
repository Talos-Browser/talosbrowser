"""Ejecución por lotes (pool) reutilizando UN solo navegador.

Problema que resuelve
---------------------
``Talos.run`` abre y cierra un ``TalosBrowser`` completo (un *launch* de Chromium)
por cada consulta. Para un lote de muchas consultas eso es lentísimo y desperdicia
la sesión persistente por identidad.

``BatchRunner`` lanza el navegador **una sola vez** y reutiliza la lógica por
consulta de ``Talos`` (motor de captcha, captura de evidencia, contratos de
``Source``) por **composición**: no edita ni hereda de ``Talos``, solo se apoya
en sus atributos/métodos públicos.

Política de reutilización de sesión
-----------------------------------
Se abre/cierra un ``BrowserContext`` por consulta (como hace ``Talos.run``), pero
sobre el **mismo** ``TalosBrowser``. Como el contexto usa ``storageState``
persistente por identidad (ver ``TalosBrowser.context``), la sesión —y por tanto
el ahorro de captcha— se conserva entre consultas de la misma identidad.

Uso
---
    from talos import Talos
    from talos.pool import BatchRunner
    from talos.sources.base import Source     # tu fuente (ver examples/quickstart.py)

    talos = Talos(sources=[MiFuente()])
    runner = BatchRunner(talos)
    resultados = runner.run_many("mi_fuente", ["c1", "c2", "c3"])
"""
from __future__ import annotations

import random
import time
from typing import TYPE_CHECKING, Optional

from .breaker import CircuitBreaker, is_systemic_failure
from .browser import TalosBrowser
from .dlq import redact, scrub_free_text
from .evidence import capture
from .result import Result

if TYPE_CHECKING:  # evita import circular en runtime
    from playwright.sync_api import BrowserContext

    from .sources.base import Source
    from .talos import Talos


class BatchRunner:
    """Ejecuta muchas consultas secuenciales reutilizando un único navegador.

    Trabaja por composición sobre una instancia ya configurada de :class:`Talos`:
    reaprovecha su ``config``, su motor de captcha (``captcha``) y su flag
    ``capture_evidence``, replicando el flujo por consulta de ``Talos.run`` pero
    sin relanzar Chromium en cada iteración.

    Args:
        talos: Fachada :class:`~talos.talos.Talos` ya construida (con sus fuentes,
            modelo y solvers registrados).
    """

    def __init__(self, talos: "Talos"):
        self._talos = talos
        self.config = talos.config

    def _get_source(self, source_name: str) -> Optional["Source"]:
        """Resolver el objeto ``Source`` registrado en el ``Talos`` compuesto.

        ``Talos`` solo expone públicamente la lista de nombres (``sources``), así
        que accedemos al registro interno de forma defensiva. Devuelve ``None`` si
        la fuente no está registrada (mismo comportamiento que ``Talos.run``).
        """
        registry = getattr(self._talos, "_sources", None)
        if isinstance(registry, dict):
            return registry.get(source_name)
        # Salvaguarda: si la implementación interna cambia pero el nombre existe,
        # no podemos recuperar el objeto sin el registro -> tratar como ausente.
        return None

    def _polite_delay(self) -> None:
        """Pausa cortés (anti-burst) entre consultas usando la config.

        Usa ``random.uniform`` entre ``min_delay_ms`` y ``max_delay_ms`` de la
        config para no disparar ráfagas idénticas contra el portal.
        """
        lo = self.config.min_delay_ms
        hi = self.config.max_delay_ms
        if hi < lo:  # config invertida: normalizar para no romper uniform()
            lo, hi = hi, lo
        if hi <= 0:
            return
        time.sleep(random.uniform(lo, hi) / 1000.0)

    def _run_one(self, browser: TalosBrowser, src: "Source",
                 source_name: str, query: str) -> Result:
        """Ejecutar UNA consulta sobre un navegador ya lanzado.

        Replica el cuerpo de ``Talos.run`` (navegar -> resolver captcha ->
        enviar -> extraer -> evidenciar) pero recibe el ``browser`` desde fuera,
        de modo que el *launch* de Chromium se comparte en todo el lote.
        """
        identity = getattr(src, "identity", "default")
        ctx: "BrowserContext"
        with browser.context(identity=identity) as ctx:
            page = ctx.new_page()
            try:
                src.navigate(page, query)
                page.wait_for_load_state("networkidle")

                from .talos import _solve_source_captcha   # misma garantía que Talos.run
                cap = _solve_source_captcha(self._talos.captcha, page, src, query)
                if cap.get("reason") == "sin_captcha":
                    src.submit(page)
                    page.wait_for_load_state("networkidle")

                data = src.extract(page)
                evidence = (capture(page, self.config.evidence_dir, source_name)
                            if self._talos.capture_evidence else None)
                return Result(
                    source=source_name, query=query,
                    ok=cap.get("solved") is True,
                    data=data, evidence=evidence,
                    captcha_attempts=int(cap.get("attempts", 0)),
                    meta={"captcha": cap},
                )
            except Exception as exc:  # noqa: BLE001
                evidence = (capture(page, self.config.evidence_dir, f"{source_name}_error")
                            if self._talos.capture_evidence else None)
                return Result(source=source_name, query=query, ok=False,
                              error=str(exc), evidence=evidence)

    def run_many(self, source_name: str, queries: list[str]) -> list[Result]:
        """Ejecutar una lista de consultas contra una fuente, reusando el navegador.

        Lanza ``TalosBrowser`` una sola vez y procesa todas las consultas de forma
        secuencial, aplicando una pausa cortés entre ellas. Si la fuente no está
        registrada, devuelve un ``Result`` de error por cada consulta (consistente
        con ``Talos.run``).

        Args:
            source_name: Nombre de la fuente registrada en el ``Talos`` compuesto.
            queries: Lista de consultas a ejecutar (en orden).

        Returns:
            Lista de :class:`~talos.result.Result`, uno por consulta y en el mismo
            orden de entrada.
        """
        src = self._get_source(source_name)
        if src is None:
            return [Result(source=source_name, query=q, ok=False,
                           error=f"fuente no registrada: {source_name} (pásala en Talos(sources=[...]))")
                    for q in queries]

        if not queries:
            return []

        results: list[Result] = []
        # Un único launch de Chromium para todo el lote (este es el ahorro clave).
        with TalosBrowser(self.config) as browser:
            for i, query in enumerate(queries):
                if i > 0:
                    self._polite_delay()  # solo ENTRE consultas, no antes de la 1.ª
                results.append(self._run_one(browser, src, source_name, query))
        return results


class RecipeBatchRunner:
    """Ejecuta muchas consultas de UNA receta con RESILIENCIA de lote (para el tool de ESCRITURA desatendido):

    - **circuit breaker POR PORTAL** (bulkhead): N fallos sistémicos → deja de intentar ESE portal; los ítems
      restantes quedan ``not_attempted`` (inocentes: ni failed ni cuarentena). Un portal caído no hunde el lote,
      y un lote de datos malos (cuarentena) NO abre el breaker.
    - **watchdog por ítem** (``item_budget_s`` → ``RecipeRunner.run`` mata Chromium si se pasa → nada cuelga).
    - **alerta best-effort**: heartbeat (ping por ítem completado, tipo healthchecks.io — su AUSENCIA avisa si el
      lote entero muere: OOM/kill/cuelgue del SO) + webhook (POST de eventos). Con ``require_alerting`` y una
      receta que ESCRIBE sin canal de alerta → fail-fast (una cuarentena silenciosa en un server = fail-un-loud).

    Reusa ``RecipeRunner.run`` por ítem (un navegador por ítem; el valor es breaker+watchdog+alerta, no el reuso).
    Un ítem que revienta NUNCA tumba el lote.

    ``run_many`` devuelve SIEMPRE ``RunResult`` (uno por consulta): los ítems no intentados (breaker abierto) o que
    lanzaron salen con ``ok=False``, ``error`` con el motivo y ``meta["batch_status"]`` = ``"not_attempted"`` |
    ``"error"``. Con ``uniform_results=False`` esos ítems son ``dict`` (``{"query", "status"[, "error"]}``), como antes.
    """

    def __init__(self, talos, *, breaker_threshold: int = 3, heartbeat_url=None, webhook=None,
                 require_alerting: bool = False, uniform_results: bool = True):
        self._talos = talos
        self.uniform_results = uniform_results
        self.breaker = CircuitBreaker(breaker_threshold)
        self.heartbeat_url = heartbeat_url
        self.webhook = webhook
        self.require_alerting = require_alerting

    def run_many(self, recipe, queries, *, submit_ledger=None, params_list=None,
                 item_budget_s: float = 180, portal=None, dlq=None, redact_pii: bool = False,
                 _runner=None, **run_kw) -> list:
        write = any(getattr(s, "submit", False) for s in recipe.steps)
        if write and self.require_alerting and not (self.heartbeat_url or self.webhook or dlq is not None):
            raise ValueError("lote de ESCRITURA con require_alerting pero sin heartbeat_url/webhook/dlq (fail-un-loud)")
        portal = portal or getattr(recipe, "identity", None) or "default"
        runner = _runner
        if runner is None:
            from .runner import RecipeRunner
            runner = RecipeRunner(self._talos)
        out: list = []
        for idx, q in enumerate(queries):
            params = params_list[idx] if params_list and idx < len(params_list) else None
            if self.breaker.is_open(portal):
                self._emit("not_attempted", portal, q, None, redact_pii=redact_pii)
                out.append(self._hueco(recipe, q, "not_attempted", None))
                continue
            try:
                res = runner.run(recipe, query=q, params=params, submit_ledger=submit_ledger,
                                 item_budget_s=item_budget_s, dlq=dlq, redact_pii=redact_pii, **run_kw)
            except Exception as exc:  # noqa: BLE001 — un ítem que revienta NO tumba el lote
                self.breaker.record(portal, systemic=True)
                self._emit("error", portal, q, None, error=str(exc)[:200], redact_pii=redact_pii)
                out.append(self._hueco(recipe, q, "error", str(exc)[:200]))
                if self.breaker.is_open(portal):
                    self._emit("breaker_open", portal, q, None, redact_pii=redact_pii)
                continue
            self.breaker.record(portal, systemic=is_systemic_failure(res))
            self._emit("item", portal, q, res, redact_pii=redact_pii)
            out.append(res)
            if self.breaker.is_open(portal):
                self._emit("breaker_open", portal, q, None, redact_pii=redact_pii)
        return out

    def _hueco(self, recipe, query, status: str, error: Optional[str]):
        """Resultado de un ítem que no produjo un ``RunResult``. Por defecto (``uniform_results=True``) es un
        ``RunResult`` (``ok=False``, ``meta["batch_status"]``) para que ``for r in out: if r.ok`` no reviente justo
        cuando el breaker se abre; con ``uniform_results=False``, el ``dict`` de antes."""
        if not self.uniform_results:
            d = {"query": query, "status": status}
            if error is not None:
                d["error"] = error
            return d
        from .runner import RunResult
        motivo = error if error is not None else "no intentado: el circuit breaker del portal está abierto"
        return RunResult(recipe=str(getattr(recipe, "name", "") or ""), query=query, ok=False, error=motivo,
                         meta={"batch_status": status})

    # --- alerta (best-effort, jamás lanza) --------------------------------------------------------
    def _emit(self, kind, portal, query, res, error=None, *, redact_pii: bool = False) -> None:
        outcome = None
        if res is not None:
            outcome = (getattr(res, "meta", {}) or {}).get("submit_outcome") \
                or ("ok" if getattr(res, "ok", False) else "fail")
        # PII: con redact_pii, la query (cédula) NO debe viajar en claro a un endpoint de terceros — misma garantía
        # PII que el DLQ. Se enmascara la query y cualquier eco de PII en el error antes de armar el payload.
        q_out = redact(query) if redact_pii else query
        err_out = scrub_free_text(error, query) if (redact_pii and error) else error
        payload = {"event": kind, "portal": portal, "query": q_out, "outcome": outcome, "error": err_out}
        if self.webhook:
            self._post(self.webhook, payload)
        if self.heartbeat_url and kind == "item":
            # OUTCOME sano: escritura confirmada/ya-hecha, O una LECTURA sana (outcome='ok', sin paso submit). Antes
            # solo 'committed'/'already_done' contaban → cada lectura buena pingaba '/fail' (fatiga de alertas).
            ok = outcome in ("committed", "already_done", "ok")
            self._get(self.heartbeat_url if ok else self.heartbeat_url.rstrip("/") + "/fail")

    def _egress(self):
        """Requester PROXY-AWARE del seam :mod:`talos.http`, aplicando la polaridad fail-closed (contrato de egreso) tal
        como el resto de las puntas de egreso (fast-path/transport/reader/sitemap): resuelve el proxy con
        ``resolve_egress(proxy, require_proxy=...)`` y devuelve ``(nombre, request)``.

        Devuelve ``None`` cuando NO hay egreso admisible: ni cuando falta el cliente HTTP (sin curl_cffi/httpx),
        ni —clave— cuando ``require_proxy=True`` sin ``proxy`` (``EgressError`` → la alerta NO sale por la IP cruda
        de la máquina). Antes construía el requester con ``make_requester(proxy=proxy)`` SIN pasar por
        ``resolve_egress`` y, además, ``_post``/``_get`` caían a ``httpx.post``/``httpx.get`` DIRECTOS (que jamás
        honran proxy) → bajo ``require_proxy`` sin proxy el webhook/heartbeat egresaba por la IP DIRECTA (fuga de IP)."""
        cfg = getattr(self._talos, "config", None)
        try:
            from .http import body_options, make_requester, resolve_egress
            proxy = resolve_egress(getattr(cfg, "proxy", None),
                                   require_proxy=getattr(cfg, "require_proxy", False))
        except Exception:  # noqa: BLE001 — EgressError (require_proxy sin proxy) u otro → NO egresar (fail-closed)
            return None
        return make_requester(proxy=proxy, **body_options(cfg))

    def _post(self, url, payload) -> None:
        made = self._egress()
        if made is None:      # fail-closed / sin cliente HTTP → best-effort NO envía (nunca por la IP cruda)
            return
        _name, request = made
        try:
            import json as _json
            request("POST", url, lang="en-US,en;q=0.9", timeout=5,
                    body=_json.dumps(payload), content_type="application/json")
        except Exception:  # noqa: BLE001
            pass

    def _get(self, url) -> None:
        made = self._egress()
        if made is None:      # fail-closed / sin cliente HTTP → best-effort NO envía (nunca por la IP cruda)
            return
        _name, request = made
        try:
            request("GET", url, lang="en-US,en;q=0.9", timeout=5)
        except Exception:  # noqa: BLE001
            pass
