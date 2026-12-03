"""``read()``: el one-liner "cualquier URL → dato limpio", paridad con Firecrawl ``/scrape`` para los
formatos de LECTURA (markdown/links/raw_html/metadata/screenshot).

Composición sobre lo que YA existe: egreso por el seam ``talos.http`` (proxy-aware, sin fuga de IP) HTTP-first, con
respaldo al navegador; markdown por el pipeline PURO ``talos.readable`` (mismo en ambos caminos → paridad);
evidencia sha256 (``evidence.capture`` con navegador, ``http.http_capture`` headless).

La MEJORA sobre Firecrawl (self-hosted, PII local, determinista, evidencia verificable) es estructural. El "moat"
de aprender selectores para que la 2ª llamada sea gratis (schema'd read + ReadProfile) es la fase siguiente (F-F);
F1 entrega los formatos de lectura. PDF→markdown es F2. ``read`` es método de la fachada :class:`talos.talos.Talos`.
"""
from __future__ import annotations


import logging
import re
from dataclasses import dataclass, field
from typing import List, Optional

from .evidence import capture
from .http import EgressError, body_options, http_capture, make_fetcher, resolve_egress
from .netguard import BlockedDestinationError, NetGuard
from .pdf import pdf_to_text
from .readable import harvest_links, to_markdown
from .result import Evidence

_JS_SHELL_MD_MAX = 200        # markdown < 200 chars ...
_JS_SHELL_HTML_MIN = 20_000   # ... mientras el HTML crudo > 20 KB → shell JS: abstenerse y caer al navegador
_EMPTY_ALNUM_MIN = 8          # menos de 8 caracteres alfanuméricos en el markdown → la lectura está VACÍA (``empty``)
# Indicios de página armada por JS (heurística barata sobre el HTML crudo, sin parsear):
# Cuantificadores acotados y comentarios sin cruzar su «-->»: con ``[^>]*`` sin tope y ``(<!--.*?-->\s*)*`` una página con
# ~22 comentarios tras ``<div id="app">`` (los ``<!--v-if-->`` de Vue) tardaba segundos y con ~30 minutos (retroceso
# exponencial), y miles de ``<script`` sin ``>`` daban tiempo cuadrático.
_RE_SCRIPT = re.compile(r"<script\b([^>]{0,2000})>", re.I)
_RE_DATA_SCRIPT = re.compile(r"type\s*=\s*[\"']?(application/(ld\+)?json|text/template|text/x-template)", re.I)
_RE_EMPTY_ROOT = re.compile(
    r"<(div|main|section|app-root)\b[^>]{0,1000}?(\bid\s*=\s*[\"']?(root|__next|app|__nuxt)[\"']?(?=[\s>/])|\bdata-reactroot\b)"
    r"[^>]{0,1000}>\s*(<!--(?:(?!-->).){0,2000}-->\s*)*</\1\s*>", re.I | re.S)
_RE_NOSCRIPT_JS = re.compile(r"<noscript\b[^>]*>(.{0,400}?)</noscript>", re.I | re.S)
_DEFAULT_LANG = "en-US,en;q=0.9"


@dataclass
class ReadResult:
    url: str
    final_url: str
    ok: bool
    markdown: Optional[str] = None
    links: Optional[List[str]] = None
    raw_html: Optional[str] = None
    screenshot_path: Optional[object] = None
    metadata: dict = field(default_factory=dict)
    evidence: Optional[Evidence] = None
    meta: dict = field(default_factory=dict)
    error: Optional[str] = None
    empty: bool = False           # siempre calculado: la lectura no trae contenido (casi sin texto). No cambia ``ok``
                                  # salvo con ``require_content=True``. Mismo patrón que ``res.empty``/``Recipe.require_data``.


def _tiene_esquema(url) -> bool:
    """¿La URL trae esquema (``https://``, ``file:``, ``data:``...)? Sin él no hay a dónde navegar."""
    u = str(url or "").strip()
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*):", u)
    if m is None:
        return False
    return u[m.end():m.end() + 2] == "//" or m.group(1).lower() in ("data", "file", "about", "blob")


def _url_invalida(url) -> Optional[str]:
    """Mensaje claro si ``url`` no es navegable por ``read`` (esquema que Chromium no abre aquí, o ``http://`` sin
    host); ``None`` si sirve. Sin esto el navegador tarda y responde con un error interno de Playwright."""
    from urllib.parse import urlsplit
    u = str(url or "").strip()
    try:
        partes = urlsplit(u)
    except ValueError:
        return f"URL inválida: {u[:80]!r}"
    esquema = partes.scheme.lower()
    if esquema in ("http", "https"):
        try:
            host = partes.hostname
        except ValueError:
            host = None
        return None if host else f"URL sin servidor (host): {u[:80]!r}; escribe p. ej. 'https://ejemplo.com/'"
    if esquema in ("data", "file", "about", "blob"):
        return None
    return f"esquema no soportado: {esquema}:// (read lee páginas http:// o https://)"


_ERRORES_RED = {
    "ERR_NAME_NOT_RESOLVED": "no se encontró el servidor (DNS)",
    "ERR_CONNECTION_REFUSED": "el servidor rechazó la conexión",
    "ERR_CONNECTION_RESET": "el servidor cortó la conexión",
    "ERR_CONNECTION_TIMED_OUT": "la conexión con el servidor venció",
    "ERR_TIMED_OUT": "la conexión con el servidor venció",
    "ERR_TOO_MANY_REDIRECTS": "demasiadas redirecciones (¿un ciclo?)",
    "ERR_UNSAFE_PORT": "Chromium no permite ese puerto",
    "ERR_INTERNET_DISCONNECTED": "sin conexión a internet",
    "ERR_ADDRESS_UNREACHABLE": "dirección inalcanzable",
    "ERR_FILE_NOT_FOUND": "archivo no encontrado",
    "ERR_ABORTED": "la navegación se abortó (¿esquema no soportado o descarga?)",
}


def _error_navegacion(exc: BaseException) -> str:
    """Error de ``page.goto`` en una línea y en español: sin el «Call log» interno de Playwright y con la causa
    explicada; conserva el código de Chromium (``net::ERR_*``) para quien lo busque."""
    texto = str(exc).split("\nCall log:")[0].strip()
    if "Executable doesn't exist" in texto:           # el cuadro de Playwright ocupa 10 líneas: se resume
        return "Chromium no está instalado para Playwright: ejecuta `playwright install chromium` (una vez)"
    if "Connection closed while reading from the driver" in texto or "libatomic" in texto:
        return ("el driver de Playwright no arrancó; en Linux (python:slim) falta `libatomic1` "
                "(`apt-get install -y libatomic1`, ver README «Install»)")
    m = re.search(r"net::(ERR_[A-Z_]+)", texto)
    if m and m.group(1) in _ERRORES_RED:
        return f"{_ERRORES_RED[m.group(1)]}: {texto}"
    if m and m.group(1).startswith("ERR_CERT"):
        return f"certificado TLS no válido: {texto}"
    mt = re.search(r"Timeout (\d+)ms exceeded", texto)
    if mt:
        return f"la página no respondió a tiempo ({int(mt.group(1)) / 1000:g} s); sube `timeout=` si es lenta: {texto}"
    if "Cannot navigate to invalid URL" in texto:
        return f"URL inválida: {texto}"
    return texto


def _sin_motores() -> bool:
    """True si no hay ningún conversor de HTML a markdown instalado (ni trafilatura, ni markdownify, ni selectolax)."""
    from .readable import _markdownify, _selectolax, _trafilatura
    return _trafilatura() is None and _markdownify() is None and _selectolax() is None


_HINT_SIN_MOTORES = ("no hay conversor de HTML a markdown instalado: pip install \"talosbrowser[read,fast]\"")
_ERROR_SIN_MOTORES = ("no se puede leer la página: falta el conversor de HTML a markdown (extras `read` y `fast`). "
                      "Instálalos con: pip install \"talosbrowser[read,fast]\" (con MCP: \"talosbrowser[mcp,read,fast]\")")


def _is_empty(text: Optional[str]) -> bool:
    """True si el texto casi no tiene contenido (menos de ``_EMPTY_ALNUM_MIN`` caracteres alfanuméricos)."""
    return sum(1 for ch in (text or "") if ch.isalnum()) < _EMPTY_ALNUM_MIN


_RE_PRE = re.compile(r"<pre\b[^>]*>(.*?)</pre>", re.I | re.S)


def _json_vacio(html: str, markdown: Optional[str]) -> bool:
    """Un documento JSON (Chromium lo envuelve en ``<pre>``) está vacío si no se puede leer o su valor es
    ``null``, ``""``, ``[]`` o ``{}``. Cualquier otro valor (``0``, ``false``, ``{"a": 1}``) es un dato."""
    import html as _html
    import json
    m = _RE_PRE.search(html or "")
    crudo = _html.unescape(m.group(1)) if m else (markdown or "")
    if not crudo.strip():
        return True
    try:
        valor = json.loads(crudo)
    except ValueError:
        return _is_empty(markdown)                       # no es JSON válido: se juzga como texto
    return valor is None or (isinstance(valor, (str, list, dict)) and len(valor) == 0)


def _vacio_por_tipo(ctype: Optional[str], html: str, markdown: Optional[str]) -> bool:
    """``empty`` según el tipo de contenido: JSON por su valor, texto plano por tener algo alfanumérico, y HTML
    (o sin tipo) por la heurística de ``_is_empty``."""
    c = (ctype or "").lower()
    if "json" in c:
        return _json_vacio(html, markdown)
    if c.startswith("text/plain"):
        return not any(ch.isalnum() for ch in (markdown or ""))
    return _is_empty(markdown)


def _js_render_hints(html: str) -> list:
    """Indicios de que el contenido lo arma JS (no un veredicto: el caller los combina con el texto extraído).
    ``script``: hay un ``<script>`` ejecutable (no JSON de datos/JSON-LD); ``empty_root``: contenedor ``#root``/
    ``#__next``/``#app``/``#__nuxt``/``[data-reactroot]`` sin contenido; ``noscript``: ``<noscript>`` que pide JS."""
    hints = []
    if any(not _RE_DATA_SCRIPT.search(a) for a in _RE_SCRIPT.findall(html)):
        hints.append("script")
    if _RE_EMPTY_ROOT.search(html):
        hints.append("empty_root")
    if any(re.search(r"javascript|java script|enable js", m, re.I) for m in _RE_NOSCRIPT_JS.findall(html)):
        hints.append("noscript")
    return hints


def _needs_browser(html: str, md: str) -> bool:
    """¿La lectura HTTP es sospechosa de página armada por JS? Sí cuando: (a) el texto casi no existe Y hay algún
    indicio de JS (ya no depende del tamaño del HTML), o (b) hay un contenedor raíz de SPA VACÍO junto a un script
    ejecutable aunque haya texto (SSR parcial: lo armado por JS no está en el HTML). Una página corta legítima SIN
    scripts ni raíz vacía sigue por HTTP. Límite conocido: una lista armada por JS dentro de un contenedor que no
    es raíz estándar y sin vacío evidente, o con texto de relleno suficiente, no se detecta."""
    if len(md or "") < _JS_SHELL_MD_MAX and len(html) > _JS_SHELL_HTML_MIN:
        return True                                      # regla histórica: poco texto, mucho HTML
    hints = _js_render_hints(html)
    if hints and len(md or "") < _JS_SHELL_MD_MAX:
        return True
    return "empty_root" in hints and "script" in hints


def _apply_wait(page, wait_for) -> None:
    """``wait_for``: None (ya esperó el goto) | 'load'/'networkidle'/'domcontentloaded' | ms (int/float) | selector."""
    if wait_for is None:
        return
    try:
        if isinstance(wait_for, (int, float)):
            page.wait_for_timeout(int(wait_for))
        elif wait_for in ("load", "networkidle", "domcontentloaded", "commit"):
            page.wait_for_load_state(wait_for)
        else:
            page.wait_for_selector(wait_for)
    except Exception:  # noqa: BLE001 — un wait que no se cumple no debe tumbar la lectura
        pass


def _assemble(url, final_url, html, doc, fmts, include_links, evidence_obj, path,
              status=None, ctype=None, screenshot=None) -> ReadResult:
    """Arma el ReadResult con SOLO los formatos pedidos."""
    md = doc.metadata if doc else {}
    metadata = {**md, "status": status, "content_type": ctype, "path": path,
                "md_engine": (doc.engine if doc else None),
                "md_engine_version": (doc.engine_version if doc else None)}
    metadata = {k: v for k, v in metadata.items() if v is not None}
    res = ReadResult(
        url=url, final_url=final_url, ok=True,
        markdown=(doc.markdown if (doc and "markdown" in fmts) else None),
        links=(harvest_links(html, final_url) if "links" in fmts else None),
        raw_html=(html if "raw_html" in fmts else None),
        screenshot_path=(screenshot if "screenshot" in fmts else None),
        metadata=metadata,
        evidence=evidence_obj,
        meta={"path": path},
        empty=_vacio_por_tipo(ctype, html, doc.markdown if doc else None),
    )
    if res.empty and "markdown" in fmts and _sin_motores():     # vacío por falta de extras, no por la página
        res.meta["hint"] = _HINT_SIN_MOTORES
        res.ok = False                                   # no es una página vacía: es una instalación incompleta
        res.error = _ERROR_SIN_MOTORES
        logging.getLogger("talos.reader").warning("lectura vacía: %s", _HINT_SIN_MOTORES)
    return res


def _pdf_result(talos, url, final_url, body, fmts, evidence, path, *, status=None, ctype=None) -> ReadResult:
    """PDF (bytes) → ReadResult: markdown = TEXTO extraído (pypdf → seam ``ocr`` local). Evidencia = sha256 de
    los bytes exactos del PDF. ``md_engine`` = 'pdf-text'|'ocr-text'|'none' (honesto)."""
    pdftext = pdf_to_text(body, ocr=getattr(talos, "ocr", None))
    ev = (http_capture(body, talos.config.evidence_dir, "read_pdf", url=final_url, suffix=".pdf")
          if (evidence and body) else None)
    metadata = {"content_type": ctype or "application/pdf", "status": status, "path": path,
                "md_engine": pdftext.engine, "pdf_pages": pdftext.pages}
    metadata = {k: v for k, v in metadata.items() if v is not None}
    return ReadResult(url=url, final_url=final_url, ok=True, evidence=ev, empty=_is_empty(pdftext.text),
                      markdown=(pdftext.text if "markdown" in fmts else None),
                      metadata=metadata, meta={"is_pdf": True, "path": path, "pdf_engine": pdftext.engine})


def _read_http(talos, url, proxy, fmts, *, main_content, include_links, include_images,
               include_tags, exclude_tags, evidence, max_chars, timeout, fallo=None) -> Optional[ReadResult]:
    """Intento HTTP-first (sin navegador). None = abstenerse (shell JS / no-HTML / fallo de red) → el caller
    cae al navegador. El proxy YA viene resuelto (fail-closed aplicado por el caller). Con la guarda SSRF
    (``Config.block_private_networks``) un salto bloqueado sube como ``BlockedDestinationError`` (no cae al navegador)."""
    cfg = talos.config
    from .httpcache import con_clave, resolver_carpeta
    hc = con_clave(resolver_carpeta(getattr(cfg, "http_cache", None), getattr(cfg, "storage_dir", None)), cfg)
    extra: dict = {"http_cache": hc} if hc else {}            # opt-in: GET condicional (talos.httpcache)
    from .sitecookies import records
    propias = records(cfg)
    if propias:
        extra["cookies"] = propias                            # Config.site_cookies (opt-in): con ámbito por host
    extra.update(body_options(cfg))                           # Config.http_max_body_mb / http_strict_decoding
    if getattr(cfg, "block_private_networks", False):
        fetch = make_fetcher(proxy=proxy, block_private=True,
                             allow_hosts=tuple(getattr(cfg, "private_network_allow", ()) or ()),
                             proxy_dns=True if getattr(cfg, "block_private_proxy_dns", False) else None, **extra)
    else:
        fetch = make_fetcher(proxy=proxy, **extra)
    if fetch is None:
        return None
    talos._govern(url)                                    # ritmo por dominio ANTES del GET (anti-ráfaga)
    _name, get = fetch
    try:
        resp = get(url, _DEFAULT_LANG, timeout or 20.0)
    except BlockedDestinationError:
        raise
    except Exception:  # noqa: BLE001 — fallo de red → que el navegador lo intente
        if fallo is not None:
            fallo["transitorio"] = True                   # no dice nada del render (lo lee el predictor)
        return None
    status = getattr(resp, "status_code", None)
    ctype = (resp.headers.get("content-type", "") or "").lower()
    final_url = str(getattr(resp, "url", url) or url)
    try:
        body = resp.content
    except Exception:  # noqa: BLE001
        body = b""
    is_pdf = "pdf" in ctype or body[:5] == b"%PDF-"
    if is_pdf and not body:                              # RN-02: «PDF» sin bytes no es una lectura → que el navegador lo intente
        return None
    if is_pdf and not (status is not None and status >= 400):   # un PDF de error (403/404/5xx) cae a la abstención de abajo
        return _pdf_result(talos, url, final_url, body, fmts, evidence, "http",
                           status=status, ctype=ctype)
    if (status is not None and status >= 400) or (ctype and "html" not in ctype and "xml" not in ctype):
        if fallo is not None and status is not None and (status >= 500 or status in (403, 429)):
            fallo["transitorio"] = True                   # corte o freno del sitio: no dice nada del render
        return None                                      # no es HTML → el navegador puede resolverlo distinto
    try:
        html = resp.text
    except Exception:  # noqa: BLE001
        return None
    doc = to_markdown(html, base_url=final_url, main_content=main_content, include_links=include_links,
                      include_images=include_images, include_tags=include_tags, exclude_tags=exclude_tags,
                      max_chars=max_chars, denoise=bool(getattr(talos.config, "read_denoise", False)))
    if _needs_browser(html, doc.markdown or ""):
        return None                                      # página armada por JS (poco texto + indicios) → navegador
    ev = (http_capture(html.encode("utf-8", "replace"), talos.config.evidence_dir, "read", url=final_url)
          if evidence else None)
    res = _assemble(url, final_url, html, doc, fmts, include_links, ev, "http", status=status, ctype=ctype)
    if getattr(resp, "revalidated", False):               # vino de la caché tras un 304: no es una captura fresca
        res.meta["revalidated"] = True
        res.metadata["revalidated"] = True
        res.metadata["body_sha256"] = getattr(resp, "body_sha256", None)
    return res


def _read_browser(talos, url, fmts, *, main_content, include_links, include_images, include_tags,
                  exclude_tags, wait_for, scroll, evidence, identity, max_chars, timeout=None) -> ReadResult:
    from .browser import TalosBrowser
    cfg = talos.config
    need_capture = evidence or ("screenshot" in fmts)
    with TalosBrowser(cfg) as browser:
        with browser.context(identity=identity, trace_label="read") as ctx:
            page = ctx.new_page()
            if need_capture and getattr(cfg, "evidence_warc", False):    # opt-in: WARC reconstruido del navegador
                from .warc import NavRecorder, require as _require_warc
                _require_warc()
                NavRecorder(bool(getattr(cfg, "evidence_warc_secrets", False)),
                            xhr=bool(getattr(cfg, "evidence_warc_xhr", False))).install(page)
            talos._govern(url)                            # ritmo por dominio ANTES de navegar
            guard = getattr(ctx, "talos_netguard", None)
            guard = guard if isinstance(guard, NetGuard) else None   # solo la de TalosBrowser (no un doble de prueba)
            try:
                resp = page.goto(url, timeout=max(1, round(timeout * 1000))) if timeout else page.goto(url)
            except Exception:
                bloqueo = guard.last_error() if guard is not None else None
                if bloqueo is not None:                   # la guarda abortó el documento o un salto: error claro
                    raise bloqueo from None
                raise
            final_url = page.url
            ctype = ""
            try:
                ctype = (resp.header_value("content-type") or "") if resp is not None else ""
            except Exception:  # noqa: BLE001
                ctype = ""
            if "pdf" in ctype.lower() or final_url.lower().split("?")[0].endswith(".pdf"):
                try:                                       # PDF (quizá tras login) → bajar con las cookies del contexto
                    if guard is not None:                  # guarda: sin redirecciones que no pasen por la revisión
                        guard.check_url(final_url)
                        r_pdf = page.context.request.get(final_url, max_redirects=0)
                        if 300 <= r_pdf.status < 400:
                            raise BlockedDestinationError(final_url.split("/")[2] if "//" in final_url else final_url,
                                                          "redirección del PDF no seguida con la guarda")
                        body = r_pdf.body()
                        r_status = r_pdf.status
                    else:
                        r_get = page.context.request.get(final_url)
                        body, r_status = r_get.body(), getattr(r_get, "status", None)
                    if isinstance(r_status, int) and not isinstance(r_status, bool) and r_status >= 400:
                        # RN-02: la segunda petición (token vencido, 403, 5xx) trae una página de error, no el PDF
                        return ReadResult(url=url, final_url=final_url, ok=False,
                                          error=f"no se pudo descargar el PDF: HTTP {r_status}")
                except BlockedDestinationError:
                    raise
                except Exception as exc:  # noqa: BLE001 — RN-02: un PDF que no se bajó NO es una lectura exitosa
                    return ReadResult(url=url, final_url=final_url, ok=False,
                                      error=f"no se pudo descargar el PDF: {type(exc).__name__}")
                if not body:
                    return ReadResult(url=url, final_url=final_url, ok=False,
                                      error="no se pudo descargar el PDF: respuesta vacía")
                return _pdf_result(talos, url, final_url, body, fmts, evidence, "browser",
                                   ctype=ctype or "application/pdf")
            _apply_wait(page, wait_for)
            for _ in range(max(0, int(scroll or 0))):     # scroll para contenido perezoso (opt-in, acotado)
                try:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(500)
                except Exception:  # noqa: BLE001
                    break
            html = page.content()
            final_url = page.url
            if guard is not None and not final_url.lower().startswith(("http://", "https://")):
                # la página terminó en una de error (p.ej. el proxy de la guarda negó un salto por JS): sin contenido
                raise guard.last_error() or BlockedDestinationError(final_url[:60], "la página no terminó en http(s)")
            ev = capture(page, cfg.evidence_dir, "read") if need_capture else None
            doc = to_markdown(html, base_url=final_url, main_content=main_content, include_links=include_links,
                              include_images=include_images, include_tags=include_tags,
                              exclude_tags=exclude_tags, max_chars=max_chars,
                              denoise=bool(getattr(cfg, "read_denoise", False)))
            st = getattr(resp, "status", None)
            st = st if isinstance(st, int) and not isinstance(st, bool) else None
            out = _assemble(url, final_url, html, doc, fmts, include_links, ev, "browser",
                            status=st, ctype=(ctype or None), screenshot=(ev.screenshot_path if ev else None))
            if (st is not None and st >= 400             # RN-02: una página de error (404, 403 de un WAF, 5xx) no es la lectura
                    and getattr(cfg, "fail_on_http_error", True) is not False):
                out.ok = False                            # (la vía HTTP ya la rechazaba); el contenido queda para inspeccionarlo
                out.error = f"HTTP {st}: el sitio respondió con un error"
            return out


def _sellar(talos, r: ReadResult, evidence: bool) -> ReadResult:
    """Sella la evidencia de la lectura en el registro de provenance (si hay ``config.provenance_ledger``)."""
    if evidence and r.evidence is not None:      # solo cuando se PIDIÓ evidencia (un screenshot suelto no se sella)
        from .provenance import seal_evidence
        reval = ({"revalidated": True, "body_sha256": r.metadata.get("body_sha256")}   # Config.http_cache: un 304
                 if r.metadata.get("revalidated") else {})                            # no es una captura fresca
        seal_evidence(talos, r.evidence, meta={"read": r.final_url or r.url, "ok": bool(r.ok), **reval})
    return r


def read(talos, url: str, *, formats=("markdown",), main_content: bool = True, include_links: bool = True,
         include_images: bool = False, include_tags: Optional[List[str]] = None,
         exclude_tags: Optional[List[str]] = None, wait_for=None, scroll: int = 0, prefer_http: bool = True,
         evidence: bool = False, identity: str = "default", max_chars: int = 0,
         timeout: Optional[float] = None, require_content: bool = False) -> ReadResult:
    """Lee ``url`` y devuelve :class:`ReadResult` con los ``formats`` pedidos (markdown/links/raw_html/metadata/
    screenshot). HTTP-first (rápido, sin navegador) con respaldo automático al navegador (shell JS, no-HTML,
    o si se pide ``screenshot``). ``evidence=True`` ancla el estado con sha256. Fail-closed si ``require_proxy``
    sin proxy (ni HTTP ni navegador salen por la IP directa). Si la página parece armada por JS (casi sin texto
    más un ``<script>``, raíz de SPA vacía, ``<noscript>`` que pide JS) cae al navegador. ``ReadResult.empty``
    marca la lectura sin contenido; con ``require_content=True`` esa lectura devuelve ``ok=False`` (RN-02: una
    página vacía nunca es una lectura completa). Apagado (por defecto) ``ok`` no cambia.

    ``read()`` no tiene campos, así que no usa ``Config.embedded_json``; el JSON embebido (JSON-LD, ``__NEXT_DATA__``,
    ``window.__X__``) que alimenta esa vía lo lee ``talos.embedded.extract_blocks(raw_html)`` (no se expone aún en
    ``metadata``)."""
    if not _tiene_esquema(url):                          # sin esquema el navegador solo diría «invalid URL»
        return ReadResult(url=url, final_url=url, ok=False,
                          error=f"URL sin esquema: {url!r}; escríbela completa, p. ej. 'https://{str(url).strip()}'"
                                if str(url or "").strip() else "URL vacía: pasa la dirección completa (https://...)")
    if timeout is not None and not timeout >= 0:         # negativo o NaN: Playwright lo trataría como sin plazo
        return ReadResult(url=url, final_url=url, ok=False,
                          error=f"timeout inválido: {timeout!r}; usa segundos positivos (o None para el plazo por defecto)")
    malo = _url_invalida(url)
    if malo:                                             # ftp://, http:// sin host…: sin lanzar un navegador para nada
        return ReadResult(url=url, final_url=url, ok=False, error=malo)
    r = _read_impl(talos, url, formats=formats, main_content=main_content, include_links=include_links,
                   include_images=include_images, include_tags=include_tags, exclude_tags=exclude_tags,
                   wait_for=wait_for, scroll=scroll, prefer_http=prefer_http, evidence=evidence,
                   identity=identity, max_chars=max_chars, timeout=timeout)
    if require_content and r.ok and r.empty:
        r.ok = False
        r.error = "sin contenido: la página no trae texto (¿armada por JS, bloqueada o vacía?)"
    return r


def _read_impl(talos, url, *, formats, main_content, include_links, include_images, include_tags, exclude_tags,
               wait_for, scroll, prefer_http, evidence, identity, max_chars, timeout) -> ReadResult:
    cfg = talos.config
    try:
        proxy = resolve_egress(getattr(cfg, "proxy", None), require_proxy=getattr(cfg, "require_proxy", False))
    except EgressError as e:
        return ReadResult(url=url, final_url=url, ok=False, error=str(e))
    if getattr(cfg, "block_private_networks", False):     # guarda SSRF: el destino inicial, antes de nada
        try:
            NetGuard(getattr(cfg, "private_network_allow", ()) or ()).check_url(url)
        except BlockedDestinationError as e:
            return ReadResult(url=url, final_url=url, ok=False, error=str(e))
    fmts = set(formats or ("markdown",))
    want_screenshot = "screenshot" in fmts               # el screenshot exige navegador
    if prefer_http and not want_screenshot:
        from .renderpredict import HTTP, SKIP, para_config
        pred = para_config(cfg)                          # opt-in: ruta que siempre pide navegador → sin intento HTTP
        dec = pred.decide(url) if pred else HTTP
        fallo: dict = {}
        try:
            r = None if dec == SKIP else _read_http(
                talos, url, proxy, fmts, main_content=main_content, include_links=include_links,
                include_images=include_images, include_tags=include_tags, exclude_tags=exclude_tags,
                evidence=evidence, max_chars=max_chars, timeout=timeout, fallo=fallo)
        except BlockedDestinationError as e:           # un salto (redirección) a una red interna: sin contenido
            return ReadResult(url=url, final_url=url, ok=False, error=str(e))
        except Exception as _exc:  # noqa: BLE001 — cualquier problema del fast-path cae al navegador
            logging.getLogger("talos.reader").debug("fast-path de lectura falló; se degrada al navegador (%s)", type(_exc).__name__)
            r = None
        else:
            if pred is not None and dec != SKIP:
                pred.record(url, r is not None, dec, transient=bool(fallo.get("transitorio")))
        if r is not None:
            return _sellar(talos, r, evidence)
    try:
        return _sellar(talos, _read_browser(talos, url, fmts, main_content=main_content, include_links=include_links,
                             include_images=include_images, include_tags=include_tags,
                             exclude_tags=exclude_tags, wait_for=wait_for, scroll=scroll,
                             evidence=evidence, identity=identity, max_chars=max_chars,
                             timeout=timeout),
                       evidence)
    except Exception as exc:  # noqa: BLE001
        from .secretos import sin_query                  # el mensaje de Playwright repite la URL con su query
        return ReadResult(url=url, final_url=url, ok=False, error=sin_query(_error_navegacion(exc))[:200])
