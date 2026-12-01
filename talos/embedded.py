"""JSON EMBEBIDO en el HTML (opt-in, ``Config.embedded_json``): leer el dato sin navegador cuando la página lo trae
como JSON dentro de un ``<script>``.

Muchos sitios (Next/Nuxt, tiendas con schema.org) entregan el dato en el propio HTML:

  - ``<script type="application/ld+json">{...}</script>`` (JSON-LD),
  - ``<script id="__NEXT_DATA__" type="application/json">{...}</script>``,
  - ``window.__NUXT__ = {...}``, ``window.__INITIAL_STATE__ = {...}``, ``window.__APOLLO_STATE__ = {...}``.

Como el transporte (:mod:`talos.transport`), se APRENDE una vez en la corrida de navegador (el valor que la
escalera halló se busca en esos JSON con ``find_path`` y la ruta queda en ``recipe.embedded``) y en adelante la vía
HTTP hace UN GET, parsea esos JSON y lee por la ruta. Correcto-o-se-abstiene (RN-02):

  - Al APRENDER solo se guarda si TODOS los campos escalares con valor se reproducen desde UN mismo JSON.
  - Al LEER se valida con la misma regla que el transporte y el fast-path (``Field.pattern``, obligatorios,
    ``confirm_field``); si algo no casa se devuelve ``ok=False`` y el runner cae al navegador.

Seguridad: solo ``json.loads`` (jamás ``eval``); los literales ``window.__X__ = ...`` se extraen con un escáner de
llaves balanceadas y, si el fragmento no es JSON válido (JS con funciones, comillas simples, ``undefined``), se
descartan; cada bloque tiene un tope de tamaño (``MAX_BLOCK_BYTES``) y los que lo exceden se descartan sin parsear.
Sin dependencias nuevas.
"""
from __future__ import annotations

import json as _json
import logging
import re
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

from .fastpath import (FastResult, _find, _is_hidden, _is_hidden_lx, _resp_bytes, _result_ok, _Scope, _Doc,
                       _sel_supported, _target_url, confirm_echo, is_brake, selector_kind)
from .httpflow import classify_failure
from . import _regex
from .http import _DEFAULT_UA, MAX_BODY_BYTES, EgressError, make_fetcher, resolve_egress
from .recipe import GOTO, WAIT, Recipe
from .transport import _is_scalar, _pick_paths, find_all_paths, get_path

log = logging.getLogger("talos.embedded")

MAX_BLOCK_BYTES = 2_000_000          # tope por bloque JSON: más grande se DESCARTA sin parsear
MAX_BLOCKS = 40                      # tope de bloques JSON por página (defensa contra páginas patológicas)

# Atributos acotados y cierre buscado aparte: con ``(.*?)</script`` y ``[^>]*`` sin tope, un HTML de miles de ``<script``
# sin cerrar costaba tiempo cuadrático (160 KB = 12 s de CPU).
_SCRIPT_OPEN = re.compile(r"<script\b([^>]{0,2000})>", re.IGNORECASE)
_SCRIPT_CLOSE = re.compile(r"</script\s*>", re.IGNORECASE)
_ATTR_LD = re.compile(r"""\btype\s*=\s*["']?\s*application/ld\+json""", re.IGNORECASE)
_ATTR_NEXT = re.compile(r"""\bid\s*=\s*["']?__NEXT_DATA__\b""", re.IGNORECASE)
_WINDOW = re.compile(r"\bwindow\s*\.\s*(__[A-Za-z0-9_]+__)\s*=\s*")


def _loads(text: str) -> Any:
    """``json.loads`` con tope de tamaño; ``_BAD`` si no es JSON válido o es demasiado grande. Nunca lanza."""
    if len(text) > MAX_BLOCK_BYTES:
        return _BAD
    try:
        return _json.loads(text)
    except (ValueError, RecursionError):
        return _BAD


_BAD = object()


MAX_SCAN_CHARS = 4_000_000           # tope de caracteres que se recorren buscando llaves balanceadas, por página


def _balanced(text: str, start: int, gasto: Optional[list] = None) -> Optional[str]:
    """Literal ``{...}``/``[...]`` que EMPIEZA en ``start``, por llaves balanceadas respetando cadenas JSON (comillas
    dobles y escapes). ``None`` si no cierra o supera el tope. No evalúa nada: el resultado va a ``json.loads``."""
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth, i, n = 0, start, len(text)
    limit = min(n, start + MAX_BLOCK_BYTES + 1)
    if gasto is not None:                              # presupuesto de la página: se descuenta lo recorrido
        limit = min(limit, start + max(0, gasto[0]))
    in_str = False
    while i < limit:
        c = text[i]
        if in_str:
            if c == "\\":
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                if gasto is not None:
                    gasto[0] -= i - start
                return text[start:i + 1] if c == closer else None
        i += 1
    if gasto is not None:
        gasto[0] -= i - start
    return None


def extract_blocks(html: str) -> Dict[str, Any]:
    """Los JSON embebidos de ``html``: ``{origen: objeto}`` con origen ``ld:N`` (N-ésimo JSON-LD), ``next``
    (``__NEXT_DATA__``) o ``win:__NOMBRE__`` (``window.__NOMBRE__ = {...}``). Solo entran los que parsean como JSON
    válido y no pasan el tope; el resto se descarta en silencio. Orden estable (el del documento)."""
    out: Dict[str, Any] = {}
    if not html:
        return out
    ld = 0
    gasto = [MAX_SCAN_CHARS]
    desde = 0
    while len(out) < MAX_BLOCKS:
        m = _SCRIPT_OPEN.search(html, desde)
        if m is None:
            break
        cierre = _SCRIPT_CLOSE.search(html, m.end())
        if cierre is None:
            break                                      # sin cierre aquí, ningún <script> posterior cierra tampoco
        desde = cierre.end()
        attrs, body = m.group(1), html[m.end():cierre.start()]
        if _ATTR_LD.search(attrs):
            idx, ld = ld, ld + 1
            obj = _loads(body.strip())
            if obj is not _BAD:
                out[f"ld:{idx}"] = obj
            continue
        if _ATTR_NEXT.search(attrs):
            obj = _loads(body.strip())
            if obj is not _BAD:
                out["next"] = obj
            continue
        if "window" not in body:
            continue
        for w in _WINDOW.finditer(body):
            pos = w.end()
            if pos >= len(body) or body[pos] not in "{[":
                continue
            frag = _balanced(body, pos, gasto)
            if frag is None:
                continue
            obj = _loads(frag)
            if obj is not _BAD:
                out.setdefault(f"win:{w.group(1)}", obj)
    return out


def embedded_eligible(recipe: Recipe) -> bool:
    """¿La receta llega a los datos por un GET simple? Mismas reglas de forma que el fast-path (sin captcha/login,
    sin paginación, pasos solo GOTO/WAIT), pero SIN exigir selectores: aquí el dato sale del JSON."""
    if recipe.requires_captcha or recipe.logged_in_when or recipe.login_steps or recipe.pagination:
        return False
    if any(getattr(s, "submit", False) for s in recipe.steps):
        return False
    if not (recipe.start_url or any(s.action == GOTO for s in recipe.steps)):
        return False
    if not all(s.action in (GOTO, WAIT) for s in recipe.steps):
        return False
    if recipe.blocked_when and not _sel_supported(recipe.blocked_when):
        return False
    if any(f.frame for f in recipe.fields):          # el dato de un iframe no está en el HTML de la página
        return False
    return any(not f.is_group and not f.many for f in recipe.fields)


def learn_embedded(html: str, extracted: dict, recipe: Recipe) -> Optional[dict]:
    """Aprende ``{"map": {campo: [origen, *ruta]}, "sources": [...]}`` buscando los valores que halló el navegador
    en los JSON embebidos de ``html``. ``None`` (no aprende) si:

      - algún valor extraído no es escalar (lista/grupo: aún no se reproducen) o no hay ninguno;
      - ningún JSON contiene TODOS los valores (un atajo parcial perdería datos).
    """
    for val in extracted.values():
        if val not in (None, "", [], {}) and not _is_scalar(val):
            return None
    targets = {k: v for k, v in extracted.items() if _is_scalar(v) and str(v).strip()}
    if not targets:
        return None
    blocks = extract_blocks(html)
    for src, doc in blocks.items():
        paths_by_field: dict = {}
        for name, val in targets.items():
            paths = find_all_paths(doc, str(val))
            if not paths:
                paths_by_field = {}
                break
            paths_by_field[name] = paths
        if not paths_by_field:
            continue
        chosen = _pick_paths(paths_by_field)
        return {"map": {name: [src, *p] for name, p in chosen.items()}}
    return None


def read_embedded(spec: dict, html: str) -> dict:
    """Lee los campos de ``spec['map']`` desde los JSON embebidos de ``html``: escalar → texto; contenedor, ausente o
    vacío → ``None`` (no hallado, nunca inventado)."""
    blocks = extract_blocks(html)
    data: dict = {}
    for name, route in (spec.get("map") or {}).items():
        v = None
        if route and route[0] in blocks:
            v = get_path(blocks[route[0]], list(route[1:]))
        if v is not None and not _is_scalar(v):
            v = None
        elif _is_scalar(v) and not isinstance(v, str):
            v = str(v)
        if isinstance(v, str) and not v.strip():
            v = None
        data[name] = v
    return data


def _pattern_violations(recipe: Recipe, data: dict) -> List[str]:
    bad = []
    for f in recipe.fields:
        v = data.get(f.name)
        if not f.pattern or v is None:
            continue
        try:
            if not _regex.matches(f.pattern, v):
                bad.append(f.name)
        except re.error:        # patrón que no compila: el valor no se puede verificar (RN-02)
            bad.append(f.name)
    return bad


def embedded_extract(recipe: Recipe, query: str = "", params: Optional[dict] = None, *,
                     timeout: float = 15.0, user_agent: str = _DEFAULT_UA, lang: str = "en-US,en;q=0.9",
                     proxy: Optional[str] = None, require_proxy: bool = False, waf_signatures=None,
                     fetch: Optional[Callable] = None, block_private: bool = False, allow_hosts=(),
                     proxy_dns: Optional[bool] = None, cookies: Any = None,
                     max_body_bytes: Optional[int] = MAX_BODY_BYTES,
                     strict_decoding: bool = True) -> Optional[FastResult]:
    """Vía HTTP por JSON embebido. Devuelve ``None`` si no aplica (sin ``recipe.embedded``, receta no elegible, sin
    cliente HTTP); ``FastResult(ok=True)`` si el dato valida; ``FastResult(ok=False)`` si intentó y algo no casó
    (red/estado, JSON ausente o con otra forma, ``pattern``, obligatorios, ``confirm_field``) → el caller cae al
    navegador. ``transient`` marca fallos de red/freno que NO evidencian que el sitio cambió de forma.

    ``block_private`` (guarda SSRF, :mod:`talos.netguard`), ``allow_hosts`` y ``proxy_dns``: como en
    :func:`talos.fastpath.http_extract`; un salto bloqueado no sale y da ``ok=False``.

    ``cookies`` (registros de :func:`talos.sitecookies.normalize`, ``Config.site_cookies``): van con ámbito, solo al
    host al que aplican en cada salto. ``None`` = como siempre.

    ``max_body_bytes``/``strict_decoding`` (``Config.http_max_body_mb``/``http_strict_decoding``): como en
    :func:`talos.http.make_fetcher` (no aplican a un ``fetch`` propio)."""
    spec = recipe.embedded
    if not spec or not spec.get("map") or not embedded_eligible(recipe):
        return None
    try:
        proxy = resolve_egress(proxy, require_proxy=require_proxy)
    except EgressError as e:
        return FastResult(ok=False, error=str(e), transient=True)
    if fetch is None:
        kw: dict = {"cookies": cookies} if cookies else {}                  # Config.site_cookies (opt-in)
        if block_private:                                                    # guarda SSRF (opt-in)
            kw.update(block_private=True, allow_hosts=allow_hosts, proxy_dns=proxy_dns)
        if max_body_bytes != MAX_BODY_BYTES:
            kw["max_body_bytes"] = max_body_bytes                            # Config.http_max_body_mb
        if not strict_decoding:
            kw["strict_decoding"] = False                                    # Config.http_strict_decoding
        made = make_fetcher(user_agent, proxy=proxy, **kw)
        if made is None:
            return None
        _name, get = made
    else:
        get = fetch
    vals = {"query": query, "start_url": recipe.start_url, **dict(params or {})}
    url = _target_url(recipe, vals)
    if not url or urlsplit(url).scheme not in ("http", "https"):
        return None
    try:
        resp = get(url, lang, timeout)
    except Exception as exc:  # noqa: BLE001
        return FastResult(ok=False, url=url, error=f"http: {exc!s:.150}", transient=True)
    status = resp.status_code
    ctype = resp.headers.get("content-type", "")
    if status >= 400 or ("html" not in ctype and "xml" not in ctype):
        transient, espera = (classify_failure(resp, waf_signatures=waf_signatures) if status >= 400 else (False, None))
        return FastResult(ok=False, url=url, status=status, error=f"status={status} content-type={ctype!r}",
                          transient=transient, retry_after_s=espera, blocked=is_brake(status, espera))
    body = _resp_bytes(resp)
    html = resp.text
    if recipe.blocked_when:
        try:
            doc = _Doc(html)
            found = _find(_Scope(None, doc), recipe.blocked_when, many=False)
            node = found[0] if found else None
            hidden = (hasattr(node, "attrib") and _is_hidden_lx(node)) if selector_kind(recipe.blocked_when) == "xpath" \
                else (node is not None and _is_hidden(node))
            if node is not None and not hidden:
                return FastResult(ok=False, url=url, status=status, body=body, blocked=True,
                                  error="blocked_when visible (throttle/mantenimiento) — degradar al navegador")
        except Exception as _exc:  # noqa: BLE001
            log.warning("blocked_when no se pudo evaluar sobre el HTML (%s)", type(_exc).__name__)
            return FastResult(ok=False, url=url, status=status, body=body,
                              error="blocked_when no se pudo evaluar: no se sabe si el portal bloqueó")
    data = read_embedded(spec, html)
    bad = _pattern_violations(recipe, data)
    if bad:
        return FastResult(ok=False, data=data, url=url, status=status, body=body,
                          error=f"embedded: el valor no cumple el pattern de {bad}")
    # Todo campo aprendido debe seguir hallándose: si una ruta (aun de un campo opcional) ya no resuelve, el JSON
    # cambió de forma y entregar el resto a medias perdería datos que el navegador sí daba (RN-02: abstenerse).
    ok = _result_ok(data, recipe.fields) and all(v is not None for v in data.values())
    if ok and recipe.confirm_field and query:
        echoed = data.get(recipe.confirm_field)
        if echoed is None or not confirm_echo(echoed, query):
            return FastResult(ok=False, data=data, url=url, status=status, body=body,
                              error=f"confirm_field '{recipe.confirm_field}' no ecoa la consulta")
    return FastResult(ok=bool(ok), data=data, url=url, status=status, body=body,
                      error=None if ok else "embedded: obligatorios sin resolver (la ruta cambió o el JSON ya no está)")
