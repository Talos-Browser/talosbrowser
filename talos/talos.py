from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional, Sequence

from .browser import TalosBrowser
from .captcha.engine import CaptchaEngine
from .captcha.solvers import CaptchaSolver, OcrSolver, VisionSolver
from .config import Config
from .evidence import capture
from .http import EgressError
from .provenance import seal_evidence
from .models.base import VisionModel
from .result import Result
from .sources.base import Source

if TYPE_CHECKING:
    from .handoff import HandoffResult
    from .library import DoResult
    from .reader import ReadResult
    from .recipe import Recipe
    from .runner import RunResult


def _source_refill(src: Source, query: str):
    """Refill de la ruta Source: tras una recarga del captcha, volver a navegar y llenar ESTA consulta."""
    def _refill(page) -> None:
        src.navigate(page, query)
    return _refill


def _solve_source_captcha(engine, page, src: Source, query: str) -> dict:
    """``engine.maybe_solve`` con refill si el motor lo admite; un motor propio con la firma vieja se llama como
    antes (sin refill) en vez de romper la consulta con un TypeError."""
    from .captcha.engine import accepts_kw
    if accepts_kw(engine.maybe_solve, "refill"):
        return engine.maybe_solve(page, src.success_check(), refill=_source_refill(src, query))
    return engine.maybe_solve(page, src.success_check())


class Talos:
    """Fachada principal de TalosBrowser.

        from talos import Talos
        from talos.sources.base import Source        # tu fuente (ver examples/quickstart.py)

        class MiFuente(Source):
            name = "mi_fuente"; start_url = "https://example.com"
            def navigate(self, page, query): page.goto(self.start_url)
            def extract(self, page): return page.title()

        talos = Talos(sources=[MiFuente()])          # model= solo si el sitio tiene captcha
        res = talos.run("mi_fuente", "consulta")
        print(res.ok, res.data, res.evidence and res.evidence.sha256)
    """

    def __init__(self,
                 model: Optional[VisionModel] = None,
                 sources: Optional[Sequence[Source]] = None,
                 config: Optional[Config] = None,
                 solvers: Optional[Sequence[CaptchaSolver]] = None,
                 recaptcha_solver: Any = None,
                 capture_evidence: bool = True,
                 extract_model: Optional[VisionModel] = None,
                 captcha_model: Optional[VisionModel] = None,
                 ocr: Any = None) -> None:
        self.config = config or Config()
        # Extras opcionales que la config PIDE (sello de tiempo, WARC): sin ellos se falla aquí con cómo instalarlos,
        # no a mitad de una corrida. Sin esas opciones no importa nada.
        from .provenance import check_optional_extras
        check_optional_extras(self.config)
        self.model = model
        # SEAM de OCR (peldaño PDF/imagen de la escalera): objeto con ``to_text(bytes)->str`` o callable. El
        # consumidor lo inyecta (el consumidor → LegereOCR) para las fuentes que devuelven el dato en un PDF.
        self.ocr = ocr
        # ENRUTAMIENTO POR TAREA (opcional): un modelo distinto para EXTRAER y para el CAPTCHA. Por defecto
        # los tres son el mismo. El captcha es el único costo LLM recurrente (el runtime es
        # 0-LLM por selectores cacheados) → apuntarlo a un VLM chico (Qwen3-VL-8B) baja la factura 2-4× con
        # igual acierto (en captchas el tamaño del modelo casi no correlaciona). La extracción puede ir a un
        # modelo barato con decodificación restringida; el AGENTE (heal/explore) se queda en el grande.
        self.extract_model = extract_model or model
        self.captcha_model = captcha_model or model
        self._sources = {s.name: s for s in (sources or [])}
        # Escalera por defecto: OCR clásico (gratis) -> modelo de visión (si hay).
        if solvers is None:
            built: list[CaptchaSolver] = [OcrSolver()]
            if self.captcha_model is not None:
                built.append(VisionSolver(self.captcha_model))
            solvers = built
        self.captcha = CaptchaEngine(solvers)
        # Solver de reCAPTCHA v2: se auto-construye si el modelo (de captcha) sabe ver imágenes.
        if recaptcha_solver is None and self.captcha_model is not None and hasattr(self.captcha_model, "ask_image"):
            from .captcha.recaptcha import RecaptchaV2Solver
            # Detector Tier-1 perezoso (YOLOX/ONNX). None si falta onnxruntime/cv2 o los pesos →
            # degradación limpia: el solver usa Qwen Set-of-Mark (comportamiento histórico).
            detector = None
            try:
                from .captcha.objectdet import get_default_detector
                from .cookiesession import egress_tag
                # Con proxy/require_proxy en Config, nada de descargar pesos por la IP directa (urllib sin proxy):
                # se usan si ya están en disco (o TALOS_DETECTOR_WEIGHTS) y si no, sin detector.
                directo = egress_tag((getattr(self.config, "proxy", None),
                                      getattr(self.config, "require_proxy", False))) is None
                detector = get_default_detector() if directo else get_default_detector(allow_download=False)
            except Exception:  # noqa: BLE001 — import/carga tolerante; sin detector se sigue igual
                detector = None
            recaptcha_solver = RecaptchaV2Solver(self.captcha_model, detector=detector)
        self.recaptcha_solver = recaptcha_solver
        self.capture_evidence = capture_evidence

    def register(self, source: Source) -> None:
        self._sources[source.name] = source

    @property
    def sources(self) -> list[str]:
        return list(self._sources)

    def _govern(self, url) -> None:
        """Gobernador de ritmo para la ruta Source (anti-bloqueo de cuenta): espacia por dominio ANTES de
        golpear el portal. RateLimiter compartido en la instancia → persiste entre consultas."""
        lim = getattr(self, "_rate_limiter", None)
        if lim is None:
            from .throttle import RateLimiter
            cfg = self.config
            lim = self._rate_limiter = RateLimiter(int(getattr(cfg, "min_delay_ms", 0) or 0),
                                                   int(getattr(cfg, "max_delay_ms", 0) or 0))
        try:
            lim.wait(url)
        except Exception:  # noqa: BLE001
            pass

    def run(self, source_name: str, query: str, *, throttle: bool = False) -> Result:
        """Ejecuta la fuente ``source_name`` con ``query``.

        Fail-closed: con ``config.require_proxy=True`` y sin ``config.proxy`` devuelve ``ok=False`` (``EgressError``)
        SIN abrir el navegador ni tocar la red. Con ``config.trace=True`` guarda el trace de Playwright
        (``meta["trace"]``); con ``config.provenance_ledger`` sella la evidencia en el registro encadenado."""
        from .http import resolve_egress
        try:
            resolve_egress(getattr(self.config, "proxy", None),
                           require_proxy=getattr(self.config, "require_proxy", False))
        except EgressError as e:
            return Result(source=source_name, query=query, ok=False, error=str(e))
        tb = TalosBrowser(self.config)
        from ._usage import run_scope           # costo LLM de ESTA corrida aunque el modelo se comparta entre hilos
        with run_scope(self.model, self.extract_model, self.captcha_model):
            res = self._run_impl(source_name, query, throttle, tb)
        if tb.last_trace is not None:
            res.meta["trace"] = str(tb.last_trace)
        return res

    def _run_impl(self, source_name: str, query: str, throttle: bool, tb: TalosBrowser) -> Result:
        import time as _time
        from ._usage import distinct_usage_models, merge_usage, reset_models
        src = self._sources.get(source_name)
        if src is None:
            return Result(source=source_name, query=query, ok=False,
                          error=f"fuente no registrada: {source_name} (registradas: {sorted(self._sources) or 'ninguna'}; pásala en Talos(sources=[...]))")

        # Instrumentación + anti-fuga: resetear el usage por corrida (la ruta Source no lo hacía → crecía sin
        # cota) para poder MEDIR el costo LLM de esta verificación.
        usage_models = distinct_usage_models(self.model, self.extract_model, self.captcha_model)
        reset_models(usage_models)
        _t0 = _time.monotonic()

        def _tele() -> dict:
            return {"llm": merge_usage(usage_models), "elapsed_ms": int((_time.monotonic() - _t0) * 1000)}

        with tb as browser:
            with browser.context(identity=getattr(src, "identity", "default"),
                                 trace_label=f"{source_name}") as ctx:
                page = ctx.new_page()
                if throttle:                             # cortesía + anti-bloqueo de cuenta en la ruta Source
                    self._govern(getattr(src, "start_url", None))
                try:
                    # Inyecta el modelo en la fuente para que pueda resolver preguntas de
                    # seguridad / conocimiento general durante navigate (no rompe el contrato
                    # de Source; las fuentes que no lo usen lo ignoran).
                    try:
                        setattr(src, "_model", self.model)
                    except Exception:  # noqa: BLE001
                        pass
                    src.navigate(page, query)
                    page.wait_for_load_state("networkidle")

                    if not getattr(src, "requires_captcha", True):
                        # Portal sin captcha: omitir el detector (evita falsos positivos).
                        cap = {"solved": True, "reason": "sin_captcha"}
                        needs_submit = True
                    else:
                        # Aquí el motor ES quien envía (contrato de Source). Si recarga para pedir otro captcha, el
                        # refill vuelve a navegar y llenar ESTA consulta antes de enviar; y si aun así el
                        # formulario no es el que dejó navigate(), el motor no envía (consulta_perdida → ok False).
                        cap = _solve_source_captcha(self.captcha, page, src, query)
                        reason = cap.get("reason", "")
                        needs_submit = reason == "sin_captcha"
                        # reCAPTCHA v2: el motor lo enruta como 'requiere_servicio'; lo
                        # resolvemos con nuestro solver (reputación + grilla con el modelo).
                        if reason.startswith("requiere_servicio:recaptcha") and self.recaptcha_solver:
                            rc = self.recaptcha_solver.solve(page)
                            cap = {"solved": bool(rc.get("ok")),
                                   "reason": f"recaptcha:{rc.get('reason')}",
                                   "attempts": rc.get("rounds", 0), "recaptcha": rc}
                            needs_submit = bool(rc.get("ok"))
                    meta_extra: dict = {}
                    if (getattr(self.config, "human_handoff", None) and cap.get("solved") is not True
                            and cap.get("reason") not in ("sin_captcha", "consulta_perdida")):
                        cap, needs_submit = self._relevo_source(page, src, cap, needs_submit, browser, meta_extra)
                    if needs_submit:
                        src.submit(page)
                        page.wait_for_load_state("networkidle")

                    data = src.extract(page)
                    ok = cap.get("solved") is True
                    error = None
                    # RN-02 (Config.fail_on_http_error): si el documento final es una página de error del servidor
                    # (5xx o 401/403/407/429), lo que extrajo la fuente es esa página, no el registro.
                    if getattr(self.config, "fail_on_http_error", True) is not False:
                        from .runner import _es_estado_de_error, _estado_documento
                        st = _estado_documento(page)
                        if _es_estado_de_error(st):
                            ok, data = False, None
                            error = (f"la página final es un error HTTP {st}: no se toma como dato "
                                     "(Config.fail_on_http_error=False lo desactiva)")
                            meta_extra["http_status"] = st
                    evidence = (capture(page, self.config.evidence_dir, source_name)
                                if self.capture_evidence else None)
                    seal_evidence(self, evidence, meta={"source": source_name, "query": query, "ok": ok})
                    return Result(
                        source=source_name, query=query,
                        ok=ok, error=error,
                        data=data, evidence=evidence,
                        captcha_attempts=int(cap.get("attempts", 0)),
                        meta={"captcha": cap, **meta_extra, **_tele()},
                    )
                except Exception as exc:  # noqa: BLE001
                    try:
                        evidence = (capture(page, self.config.evidence_dir, f"{source_name}_error")
                                    if self.capture_evidence else None)
                    except Exception:  # noqa: BLE001 — pestaña/navegador muertos: sin evidencia, pero el Result sale
                        evidence = None
                    seal_evidence(self, evidence, meta={"source": source_name, "query": query, "ok": False})
                    return Result(source=source_name, query=query, ok=False,
                                  error=str(exc), evidence=evidence, meta=_tele())

    def _relevo_source(self, page, src: Source, cap: dict, needs_submit: bool, browser: Any,
                       meta_extra: dict) -> tuple[dict, bool]:
        """RELEVO HUMANO en la ruta ``Source`` (opt-in, ``Config.human_handoff``): el captcha quedó sin resolver; antes
        de fallar una persona lo resuelve en el navegador de la cuenta. Solo cuenta como resuelto si el detector ya no
        lo ve (RN-02); vencido o cancelado = ``solved`` sigue False y la consulta falla como hoy.

        Contrato de ``Source``: el motor envía el formulario tras resolver el captcha; con una persona hay dos casos.
        Si ella ENVIÓ (la página cambió de documento, o ``success_check`` ya se cumple) Talos NO vuelve a enviar y va
        directo a ``extract``. Si solo resolvió el desafío (el documento sigue siendo el mismo) Talos llama a
        ``src.submit(page)`` como con un portal sin captcha. Devuelve ``(cap, needs_submit)``; el relevo queda en
        ``meta['handoffs']``."""
        from .captcha.detector import detect

        def _origen():                     # cambia con cada documento nuevo; leerlo no deja rastro en la página
            try:
                return page.evaluate("performance.timeOrigin")
            except Exception:  # noqa: BLE001
                return None
        antes = _origen()
        res = self.handoff(page, reason=f"captcha sin resolver ({cap.get('reason', '?')})",
                           until=lambda pg: not detect(pg).present,
                           identity=getattr(src, "identity", None), browser=browser)
        meta_extra.setdefault("handoffs", []).append(res.as_meta())
        cap = dict(cap, handoff=res.as_meta())
        if not res.ok:
            return cap, needs_submit
        cap.update(solved=True, pending=False, reason="relevo_humano")
        ahora = _origen()
        # Si no se pudo leer el origen (antes o ahora), NO se sabe si la persona envió: no se da por enviado (eso
        # extraería de una página sin enviar y la daría por buena, RN-02); se consulta success_check y, sin él, se envía.
        sigue = antes is None or ahora is None or ahora == antes
        enviado = not sigue
        if sigue:
            chk = src.success_check()
            try:
                enviado = bool(chk and chk(page))
            except Exception:  # noqa: BLE001
                enviado = False
        return cap, not enviado

    def handoff(self, page: Any = None, *, reason: str = "verificación", until: Any = None,
                timeout_s: Optional[float] = None, identity: Optional[str] = None,
                browser: Any = None) -> "HandoffResult":
        """RELEVO HUMANO: pausa hasta que una persona resuelva el desafío de ``page`` (captcha, 2FA, «¿eres tú?») y
        devuelve un :class:`talos.handoff.HandoffResult` (``ok``, ``reason``, ``waited_s``, ``how``).

        Requiere ``Config(human_handoff="remote"|"window")``; apagado devuelve ``ok=False, how="disabled"`` sin tocar
        nada. ``until``: ``callable(page)->bool``, regex de la URL, ``"url:<trozo>"``, ``"absent:<css>"`` o un selector
        visible; sin ``until`` la persona pulsa «Listo» y se comprueba que el detector de captcha ya no ve nada.
        RN-02: vencer el tiempo o seguir el desafío ahí es ``ok=False``, nunca un éxito. Llamar desde el hilo de la
        ``page`` (Playwright síncrono). ``page=None`` usa la pestaña de la corrida en curso de este hilo. Con
        ``browser`` (el :class:`TalosBrowser` que abrió el contexto) la sesión se guarda en el perfil al volver
        (``persist_session_cookies``). Ver ``talos.handoff``."""
        from . import handoff as _h
        cfg = self.config
        modo = getattr(cfg, "human_handoff", None)
        ident = identity or _h.identidad_actual() or "default"
        if not modo:
            return _h.HandoffResult(ok=False, reason="human_handoff apagado", waited_s=0.0, how="disabled",
                                    identity=ident, asked=str(reason)[:200])
        if page is None:
            page = _h.pagina_actual()
            if page is None:
                raise ValueError("handoff(page=None) necesita una corrida en curso en este hilo; pasa la page")
        if browser is None:
            browser = _h.navegador_actual()
        res = _h.run_handoff(page, mode=modo, identity=ident, reason=reason, until=until,
                             timeout_s=cfg.human_handoff_timeout_s if timeout_s is None else timeout_s,
                             host=cfg.human_handoff_host, port=cfg.human_handoff_port,
                             on_handoff=getattr(cfg, "on_handoff", None),
                             allowed_hosts=getattr(cfg, "human_handoff_allowed_hosts", ()))
        if res.ok:
            _h.guardar_sesion(browser, page)
        return res

    def run_recipe(self, recipe: "Recipe", query: str = "", **kw: Any) -> "RunResult":
        """Ejecuta una :class:`talos.recipe.Recipe` (Fase 0) reutilizando este Talos (su config, motor de
        captcha, solver reCAPTCHA, modelo y captura de evidencia). Atajo de ``RecipeRunner(self).run(...)``;
        devuelve un :class:`talos.runner.RunResult` (con la receta actualizada = selectores aprendidos)."""
        from .runner import RecipeRunner
        return RecipeRunner(self).run(recipe, query, **kw)

    def read(self, url: str, **kw: Any) -> "ReadResult":
        """Lee una URL → :class:`talos.reader.ReadResult` (markdown/links/raw_html/metadata/screenshot). El
        ``/scrape`` de Firecrawl para los formatos de LECTURA, pero self-hosted, determinista y con evidencia
        sha256. HTTP-first (proxy-aware) con respaldo al navegador. Ver :func:`talos.reader.read` por los kwargs."""
        from .reader import read as _read
        return _read(self, url, **kw)

    def do(self, request: str, *, library: Any, model: Any = None, allow_write: bool = False, learn: bool = False,
           cache: Optional[bool] = None) -> "DoResult":
        """Enrutador de recetas: UNA llamada al LLM elige la receta de ``library`` (un
        :class:`talos.library.RecipeLibrary` o la ruta de su carpeta) y sus parámetros; el runner la corre sin más
        tokens. RN-02: ninguna receta que encaje, un pedido ambiguo o un parámetro faltante dan ``ok=False`` con el
        motivo (``missing``), sin adivinar. Una receta de escritura exige ``allow_write``. ``cache`` (por defecto, el de
        la biblioteca) recuerda decisiones por pedido normalizado. ``learn=True`` (opt-in): si ninguna encaja y el
        pedido trae una URL, ``explore`` (solo lectura) crea la receta, con descripción, y la guarda en la biblioteca.
        Devuelve un :class:`talos.library.DoResult` con la decisión y los tokens (``usage``)."""
        from .library import RecipeLibrary, do as _do
        if not isinstance(library, RecipeLibrary):
            library = RecipeLibrary(library)
        return _do(self, request, library=library, model=model, allow_write=allow_write, learn=learn, cache=cache)
