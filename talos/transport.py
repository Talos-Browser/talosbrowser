"""Aprendizaje y reejecución del TRANSPORTE DIRECTO (velocidad, L1).

La búsqueda de un portal casi siempre dispara un XHR (``GET .../buscar?doc=X`` o ``POST .../api/consulta``) que
trae el dato en JSON. El navegador se levanta UNA vez para autorar; ahí se OBSERVA ese llamado y se cachea como
``recipe.transport`` (ver :class:`talos.recipe.Transport`). En adelante el runtime lo reejecuta SIN navegador por
el seam :mod:`talos.http` (impersonation TLS de Chrome), convirtiendo un flujo de ~segundos en un GET de ~100 ms.

**Correcto-o-se-abstiene (RN-02)** en las dos puntas:

  - Al APRENDER: solo se sintetiza un transporte que reproduce TODOS los campos con valor escalar que sacó el
    navegador. Si algún campo no aparece en el JSON, o el navegador sacó una lista/grupo (aún no soportado por
    esta versión), NO se aprende y la receta sigue con navegador. Nunca se aprende un atajo que perdería datos.
  - Al REEJECUTAR: solo se acepta un resultado que valida los obligatorios y —si la receta lo define— el
    ``confirm_field`` (el eco de la consulta). Si no, se devuelve ``ok=False`` y el runner degrada al navegador.

Módulo PURO y testeable sin red: :func:`replay_transport` admite un ``requester`` inyectable.
"""
from __future__ import annotations


import logging
import json as _json
import math
from typing import Any, Callable, List, Optional
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit

from .fastpath import FastResult, _resp_bytes, _result_ok, confirm_echo, is_brake, pattern_violations
from .http import _DEFAULT_UA, MAX_BODY_BYTES, EgressError, make_requester, resolve_egress
from .httpflow import classify_failure
from .recipe import _TEMPLATE, Recipe, Transport, render_template, unresolved_placeholders


_MISSING = object()          # centinela: distingue 'no había JSON' de 'JSON era null/0/""'

# Marca INTERNA (carácter de uso privado + etiqueta, jamás en datos reales) con la que se envuelve el placeholder de
# un leaf JSON NUMÉRICO al parametrizar, para que render_body lo re-inyecte como NÚMERO (no como cadena) en replay.
# Sin esto, un cuerpo ``{"doc":123}`` se parametrizaba a ``{"doc":"{doc}"}`` y el replay enviaba ``"123"`` (string):
# una API estricta lo rechaza (400) y se entra en un bucle permanente de re-aprender/descartar el atajo.
_NUM_TAG = "num:"


# ---- escalares y json-path (lista de segmentos: str = clave de dict, int = índice de lista) ----------------
def _coerce_number(s: Any) -> Any:
    """El numero (int/float) que ``s`` representa EXACTAMENTE, o ``s`` intacto si no round-trips. Conservador a
    proposito: solo re-numeriza cuando ``str(n)`` reproduce la cadena tal cual (nada de '007'->7, '1e3' ni 'NaN'), de
    modo que ante la duda se envia como TEXTO (fail-safe: la API estricta lo rechaza, no se corrompe el valor)."""
    if not isinstance(s, str):
        return s
    t = s.strip()
    try:
        if str(int(t)) == t:
            return int(t)
    except (TypeError, ValueError):
        pass
    try:
        f = float(t)
        if math.isfinite(f) and repr(f) == t:
            return f
    except (TypeError, ValueError):
        pass
    return s


def _is_scalar(v: Any) -> bool:
    """Escalar 'de dato': texto/número, NO bool (evita que ``True`` case con '1'/'true') ni contenedores."""
    return isinstance(v, (str, int, float)) and not isinstance(v, bool)


def _matches(v: Any, target: str) -> bool:
    return _is_scalar(v) and str(v).strip() == str(target).strip()


def get_path(obj: Any, segments: List) -> Any:
    """Evalúa una ruta (``['resultado', 'items', 0, 'estado']``) sobre un JSON ya parseado. None si no existe.

    NUNCA desciende dentro de un ESCALAR: solo un segmento str indexa un dict y solo un segmento int indexa una
    lista; cualquier otra combinación devuelve None. Antes se usaba ``cur[seg]`` a secas, que NO lanza al indexar un
    str por un int (``'VIGENTE'[0] == 'V'``): un path aprendido que terminaba en índice de lista (``['estado', 0]``),
    aplicado a una respuesta donde ese nodo pasó a ser escalar (la API desenvolvió la lista de 1 elemento), devolvía
    UN CARÁCTER ('V') en vez de None. Como 'V' es escalar, el guardarrail de replay no lo atrapaba y se entregaba un
    dato legal SILENCIOSAMENTE ERRÓNEO. Esta paridad con ``learn`` (que solo casa hojas escalares reales) fuerza el
    re-aprendizaje cuando la forma cambia."""
    cur = obj
    for seg in segments:
        if isinstance(seg, str) and isinstance(cur, dict):
            if seg not in cur:
                return None
            cur = cur[seg]
        elif isinstance(seg, int) and not isinstance(seg, bool) and isinstance(cur, list):
            if not (-len(cur) <= seg < len(cur)):
                return None
            cur = cur[seg]
        else:
            return None                                  # incl. descender dentro de str/int/float → NO hallado
    return cur


def find_path(obj: Any, target: str, _prefix: Optional[List] = None) -> Optional[List]:
    """Primera ruta cuyo valor-hoja (escalar) iguala ``target``. DFS estable (dicts en orden, luego listas)."""
    _prefix = _prefix or []
    if _matches(obj, target):
        return list(_prefix)
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = find_path(v, target, _prefix + [k])
            if p is not None:
                return p
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            p = find_path(v, target, _prefix + [i])
            if p is not None:
                return p
    return None


def find_all_paths(obj: Any, target: str, _prefix: Optional[List] = None) -> List[List]:
    """TODAS las rutas cuyo valor-hoja escalar iguala ``target`` (DFS estable, mismo orden que ``find_path``)."""
    _prefix = _prefix or []
    out: List[List] = []
    if _matches(obj, target):
        out.append(list(_prefix))
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.extend(find_all_paths(v, target, _prefix + [k]))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(find_all_paths(v, target, _prefix + [i]))
    return out


def _common_prefix_len(a: List, b: List) -> int:
    """Longitud del prefijo (contenedor) común a dos rutas json-path. Compara valor Y tipo (str-clave vs int-índice)."""
    n = 0
    for x, y in zip(a, b):
        if type(x) is not type(y) or x != y:
            break
        n += 1
    return n


def _pick_paths(paths_by_field: dict) -> dict:
    """Elige UNA ruta por campo cuando un valor aparece en VARIAS (``find_all_paths``), evitando fijar el campo a un
    nodo ECO/RESUMEN que aparece antes en el DFS (bug: ``find_path`` casaba ``['echo']`` en vez de ``['res','estado']``,
    y en otra consulta el eco podía quedar obsoleto → replay entregaba un dato ajeno al real con ``ok=True``). Prefiere,
    en orden: la ruta que comparte el CONTENEDOR más profundo con OTRO campo (los campos reales cuelgan del mismo
    objeto de resultado); a igualdad, aquella cuyo último segmento IGUALA el nombre del campo; luego la más profunda;
    y como desempate el orden estable del DFS (paridad con el ``find_path`` previo cuando el valor es único)."""
    fields = list(paths_by_field)
    chosen: dict = {}
    for name in fields:
        cands = paths_by_field[name]
        others = [p for g in fields if g != name for p in paths_by_field[g]]

        def _score(item):
            idx, p = item
            sibling = max((_common_prefix_len(p, o) for o in others), default=0)
            name_match = 1 if (p and isinstance(p[-1], str) and p[-1] == name) else 0
            return (sibling, name_match, len(p), -idx)

        _idx, best = max(enumerate(cands), key=_score)
        chosen[name] = best
    return chosen


def _encoded_forms(value: str) -> List[str]:
    """El valor tal cual + sus formas percent-encoded (query-string y path). El XHR observado trae la URL en su
    forma de CABLE (p.ej. 'JUAN%20PEREZ'), no la decodificada, así que hay que buscar también la codificada o el
    placeholder nunca casaría (nombres con espacios/tildes son ubicuos en portales en español)."""
    out = [value]
    for f in (quote_plus(value), quote(value, safe="")):
        if f not in out:
            out.append(f)
    return out


def _parameterize_json_node(node: Any, subs: dict) -> Any:
    """Sustituye SOLO hojas escalares cuyo valor iguale EXACTAMENTE un valor de ``subs`` (recursivo). No toca claves
    ni valores parciales: '123' se parametriza, pero '88123' (que contiene '123') NO."""
    if isinstance(node, dict):
        return {k: _parameterize_json_node(v, subs) for k, v in node.items()}
    if isinstance(node, list):
        return [_parameterize_json_node(v, subs) for v in node]
    if _is_scalar(node):
        key = str(node)
        if key in subs:
            token = "{" + subs[key] + "}"
            # Preservar el TIPO del leaf: un valor NUMÉRICO se marca con ``_NUM_TAG`` para que render_body lo re-inyecte
            # como NÚMERO (no como cadena), evitando el rechazo 400 + bucle re-aprender/descartar. El marcador va DENTRO
            # de una hoja string → el template sigue siendo JSON válido (otras hojas string se escapan normal).
            return token if isinstance(node, str) else _NUM_TAG + token
    return node


def _parameterize_form(text: str, subs: dict) -> str:
    """Parametriza un cuerpo ``application/x-www-form-urlencoded`` respetando su estructura: divide por ``&``/``=`` y
    sustituye SOLO valores COMPLETOS (contra ``_encoded_forms``), nunca subcadenas de un token más largo."""
    ordered = sorted((v for v in subs if v), key=len, reverse=True)
    pairs = text.split("&")
    for j, pair in enumerate(pairs):
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        for value in ordered:
            if v in _encoded_forms(value):               # valor de campo COMPLETO == valor (o su forma codificada)
                pairs[j] = k + "={" + subs[value] + "}"
                break
    return "&".join(pairs)


def parameterize(text: Optional[str], subs: dict, content_type: Optional[str] = None) -> Optional[str]:
    """Reemplaza valores CONCRETOS por plantillas ``{nombre}`` en un CUERPO (JSON/form), con CONCIENCIA de estructura.
    ``subs``: ``{valor: nombre}``.

    NO usa ``str.replace`` global (que sustituía el valor también cuando aparecía como SUBcadena de un token no
    relacionado: params ``{'doc':'123'}`` con un cuerpo ``{"doc":"123","clientId":"88123"}`` corrompía ``clientId`` a
    ``88{doc}`` → en replay se enviaba un cuerpo silenciosamente incorrecto). En su lugar, análogo a
    :func:`parameterize_url`: para JSON se parsea y se sustituyen SOLO hojas escalares de valor EXACTO; para
    form-urlencoded se parte por ``&``/``=`` y se sustituyen SOLO valores completos.

    Para URLs usar :func:`parameterize_url`, que respeta la estructura (nunca toca el host)."""
    if not text:
        return text
    ct = (content_type or "").lower()
    stripped = text.strip()
    # JSON: por content_type o por forma ({...}/[...]). Se reserializa con las hojas ya parametrizadas.
    if "json" in ct or stripped.startswith(("{", "[")):
        try:
            doc = _json.loads(text)
        except Exception:  # noqa: BLE001 — no era JSON válido: cae al manejo de forma/fallback
            doc = _MISSING
        if doc is not _MISSING:
            return _json.dumps(_parameterize_json_node(doc, subs), ensure_ascii=False, separators=(",", ":"))
    # form-urlencoded: por content_type, o por forma (tiene '=' y no parece JSON). Sustitución por valor completo.
    if "form-urlencoded" in ct or ("=" in text and not stripped.startswith(("{", "["))):
        return _parameterize_form(text, subs)
    # Fallback (tipo de cuerpo desconocido, sin '='): replace por longitud, valores largos primero.
    for value in sorted((v for v in subs if v), key=len, reverse=True):
        text = text.replace(value, "{" + subs[value] + "}")
    return text


def parameterize_url(url: Optional[str], subs: dict) -> Optional[str]:
    """Parametriza una URL respetando su ESTRUCTURA: sustituye SOLO en valores de query-string y segmentos de path
    cuyo valor coincida EXACTAMENTE (incluida su forma percent-encoded) con un valor de ``subs``; NUNCA toca
    ``scheme``/``netloc`` (host). Evita dos bugs del ``.replace`` global: (1) sobre-sustituir un valor que aparece
    dentro del host o de otro segmento ('1' de 'ws1' → 'ws{sede}', que en replay pega a un host equivocado); (2)
    corromper un token más largo que contiene el valor como subcadena ('123456' dentro de '812345678')."""
    if not url:
        return url
    parts = urlsplit(url)
    ordered = sorted((v for v in subs if v), key=len, reverse=True)

    def _seg_path(path: str) -> str:
        segs = path.split("/")
        for j, seg in enumerate(segs):
            for value in ordered:
                if seg in _encoded_forms(value):          # segmento COMPLETO == valor (o su forma codificada)
                    segs[j] = "{" + subs[value] + "}"
                    break
        return "/".join(segs)

    def _sub_query(query: str) -> str:
        pairs = query.split("&")
        for j, pair in enumerate(pairs):
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            for value in ordered:
                if v in _encoded_forms(value):            # valor de query COMPLETO == valor (o su forma codificada)
                    pairs[j] = k + "={" + subs[value] + "}"
                    break
        return "&".join(pairs)

    return urlunsplit((parts.scheme, parts.netloc, _seg_path(parts.path),
                       _sub_query(parts.query), parts.fragment))


def _sub_encoded(token: str, vals: dict, enc: Callable[[str], str]) -> str:
    """Sustituye cada ``{nombre}`` de ``token`` por ``enc(str(vals[nombre]))`` (re-codificado según la posición).
    Un placeholder ausente o con valor ``None`` se deja LITERAL (paridad con ``render_template``: RN-02, no fabricar)."""
    def _repl(m):
        name = m.group(1)
        v = vals.get(name)
        return enc(str(v)) if (name in vals and v is not None) else m.group(0)
    return _TEMPLATE.sub(_repl, token)


def render_url(template: Optional[str], vals: dict) -> Optional[str]:
    """Reejecuta una URL-plantilla RE-CODIFICANDO cada valor sustituido según su posición: ``quote_plus`` en valores
    de query-string, ``quote(safe="")`` en segmentos de path. Contrapartida de :func:`parameterize_url`, que APRENDIÓ
    el placeholder en la posición de la forma percent-encoded (``_encoded_forms``).

    ``render_template`` crudo NO re-codifica: un ``{query}`` con espacios/``&``/``#`` produciría una URL malformada
    ('...?nombre=JUAN PEREZ' con espacio → 400/URL rota) o —con un '&' en el valor— una consulta DISTINTA (el servidor
    lo interpreta como otro parámetro → podría devolver el registro de OTRA consulta). El cuerpo se renderiza con
    :func:`render_body` (mismo re-codificado, con conciencia de content_type)."""
    if not template:
        return template
    parts = urlsplit(template)

    def _path(path: str) -> str:
        return "/".join(_sub_encoded(seg, vals, lambda x: quote(x, safe="")) for seg in path.split("/"))

    def _query(query: str) -> str:
        out = []
        for pair in query.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                out.append(k + "=" + _sub_encoded(v, vals, quote_plus))
            else:
                out.append(_sub_encoded(pair, vals, quote_plus))
        return "&".join(out)

    return urlunsplit((parts.scheme, parts.netloc, _path(parts.path), _query(parts.query),
                       _sub_encoded(parts.fragment, vals, quote)))


def _render_json_body(node: Any, vals: dict) -> Any:
    """Renderiza los placeholders SOLO en las hojas string de un JSON ya parseado (recursivo). Re-serializar con
    ``json.dumps`` escapa comillas/backslash/no-ASCII del valor sustituido → JSON siempre válido (un 'JOSÉ' o un
    valor con comillas no rompe la estructura). Los no-string (números/bool/null) no llevan placeholders."""
    if isinstance(node, dict):
        return {k: _render_json_body(v, vals) for k, v in node.items()}
    if isinstance(node, list):
        return [_render_json_body(v, vals) for v in node]
    if isinstance(node, str):
        if node.startswith(_NUM_TAG):
            # Hoja NUMÉRICA marcada al parametrizar: render el placeholder y re-inyectar como NÚMERO (no cadena) si el
            # valor round-trips exacto; si no (o quedó literal por valor ausente), se deja como texto (fail-safe).
            return _coerce_number(render_template(node[len(_NUM_TAG):], vals))
        return render_template(node, vals)
    return node


def _render_form_body(template: str, vals: dict) -> str:
    """Renderiza un cuerpo ``application/x-www-form-urlencoded`` re-codificando cada valor con ``quote_plus`` (igual
    que la query de :func:`render_url`): parte por ``&``/``=`` y sustituye SOLO en la parte de VALOR de cada par."""
    out = []
    for pair in template.split("&"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            out.append(k + "=" + _sub_encoded(v, vals, quote_plus))
        else:
            out.append(_sub_encoded(pair, vals, quote_plus))
    return "&".join(out)


def render_body(template: Optional[str], vals: dict, content_type: Optional[str] = None) -> Optional[str]:
    """Renderiza el CUERPO de un transporte con CONCIENCIA de content_type, espejo de :func:`parameterize`:

      - JSON → sustituye en las hojas string y re-serializa (escapa comillas/backslash/tildes → JSON válido).
      - form-urlencoded → re-codifica cada valor con ``quote_plus`` (espacio→'+', '&'/'='/tildes percent-encoded).
      - tipo desconocido sin '=' → render CRUDO (no hay forma segura de re-codificar).

    ``render_template`` crudo NO codifica: un ``{query}`` con espacio/'+'/'%'/'&'/'='/tildes rompía el round-trip
    (el aprendizaje insertó el placeholder en la posición percent-encoded) → cuerpo malformado o consulta CORROMPIDA
    que podría devolver el registro de OTRA entidad (viola RN-02). Mismo fix que render_url dio a la URL."""
    if not template:
        return template
    ct = (content_type or "").lower()
    stripped = template.strip()
    if "json" in ct or stripped.startswith(("{", "[")):
        try:
            doc = _json.loads(template)
        except Exception:  # noqa: BLE001 — no era JSON válido: cae al manejo de forma/fallback
            doc = _MISSING
        if doc is not _MISSING:
            return _json.dumps(_render_json_body(doc, vals), ensure_ascii=False, separators=(",", ":"))
    if "form-urlencoded" in ct or ("=" in template and not stripped.startswith(("{", "["))):
        return _render_form_body(template, vals)
    return render_template(template, vals)                 # tipo desconocido sin '=' → crudo


# ---- aprender -----------------------------------------------------------------------------------------------
def learn_transport(calls: List[dict], extracted: dict, params: dict, query: str = "") -> Optional[Transport]:
    """Sintetiza un :class:`Transport` desde los llamados OBSERVADOS en el navegador, o ``None`` si no se puede.

    Args:
        calls: llamados observados, cada uno ``{method, url, req_body, req_content_type, content_type, body,
            status}`` (``body`` = texto de la RESPUESTA).
        extracted: ``{campo: valor}`` que sacó el navegador (la verdad que el transporte debe reproducir).
        params: ``{nombre: valor}`` de la consulta (para re-parametrizar la URL/cuerpo).
        query: el ``{query}`` de la consulta.
    """
    # Si el navegador sacó algún valor NO escalar (lista/grupo), esta versión no sabe reproducirlo → abstenerse
    # (correcto-o-se-abstiene: no aprender un atajo que perdería la tabla).
    for val in extracted.values():
        if val not in (None, "", [], {}) and not _is_scalar(val):
            return None

    targets = {name: val for name, val in extracted.items() if _is_scalar(val) and str(val).strip()}
    if not targets:
        return None

    subs = {v: k for k, v in params.items() if v}      # {valor: nombre_param}
    if query:
        subs.setdefault(str(query), "query")

    best: Optional[Transport] = None
    for call in calls:
        if (call.get("status") or 0) >= 400:
            continue
        text = call.get("body") or ""
        ctype = (call.get("content_type") or "").lower()
        if "json" not in ctype and not text.strip().startswith(("{", "[")):
            continue
        try:
            doc = _json.loads(text)
        except Exception:  # noqa: BLE001 — respuesta no-JSON: no es candidata
            continue

        paths_by_field: dict = {}
        for name, val in targets.items():
            paths = find_all_paths(doc, val)
            if not paths:
                paths_by_field = {}
                break
            paths_by_field[name] = paths
        if not paths_by_field:                          # no reproduce TODOS los campos → descartar candidato
            continue
        # Desambiguar cuando un valor aparece en VARIAS rutas (eco/resumen vs. campo real): elegir la ruta que agrupa
        # los campos bajo el mismo contenedor de resultado, no la primera del DFS (que podía ser un nodo eco obsoleto).
        mapping = _pick_paths(paths_by_field)

        cand_url = parameterize_url(call.get("url") or "", subs) or ""
        cand_body = parameterize(call.get("req_body"), subs, call.get("req_content_type"))
        # ABSTENERSE (RN-02) si NO se insertó un placeholder REAL en la URL ni en el cuerpo: sería un atajo ESTÁTICO
        # pineado a la consulta de autoría (p.ej. la URL traía el valor percent-encoded y no casó, o el cuerpo JSON
        # no contenía el valor verbatim), y en la siguiente corrida devolvería el registro de OTRA persona con
        # ok=True. Se detecta con la MISMA gramática estricta de render_template (recipe._TEMPLATE) y se EXIGE que el
        # NOMBRE del placeholder sea un parámetro conocido (o 'query'): así las llaves LITERALES de un cuerpo JSON
        # ({"numero":"1234567"}) NO cuentan como parametrización (bug: _PLACEHOLDER casaba esas llaves y aprendía un
        # atajo estático para POST/JSON). Mejor no aprender que aprender un atajo que ignora el {query}.
        known = set(subs.values()) | {"query"}
        names = set(_TEMPLATE.findall(cand_url)) | set(_TEMPLATE.findall(cand_body or ""))
        if not (names & known):
            continue
        candidate = Transport(
            method=(call.get("method") or "GET").upper(),
            url=cand_url,
            body=cand_body,
            content_type=call.get("req_content_type"),
            kind="json",
            map=mapping,
            learned_from=call.get("url"),
            verified=False,
        )
        # Ante varios candidatos válidos, el de URL más corta (menos ruido de tracking/analytics).
        if best is None or len(candidate.url) < len(best.url):
            best = candidate
    return best


# ---- reejecutar ---------------------------------------------------------------------------------------------
def replay_transport(recipe: Recipe, query: str = "", params: Optional[dict] = None, *,
                     timeout: float = 15.0, user_agent: str = _DEFAULT_UA,
                     proxy: Optional[str] = None, require_proxy: bool = False,
                     requester: Optional[Callable] = None,
                     waf_signatures: Optional[tuple] = None, block_private: bool = False,
                     allow_hosts=(), proxy_dns: Optional[bool] = None,
                     cookies: Any = None, max_body_bytes: Any = MAX_BODY_BYTES,
                     strict_decoding: bool = True) -> Optional[FastResult]:
    """Reejecuta el transporte directo de la receta SIN navegador. Devuelve:

      - ``FastResult(ok=True, data=...)`` si el atajo resolvió los obligatorios (y el ``confirm_field`` si lo hay).
      - ``FastResult(ok=False, ...)`` si intentó pero falló/red/validación → el caller degrada al navegador.
      - ``None`` si no aplica (sin transporte, sin cliente HTTP) → el caller sigue como siempre.

    ``max_body_bytes``/``strict_decoding`` (``Config.http_max_body_mb``/``http_strict_decoding``, ver
    :func:`talos.http.body_options`): el cuerpo ya descomprimido pasa el tope → ``BodyTooLargeError``, o no se pudo
    descomprimir → ``ContentDecodingError``; los dos son un intento fallido (``FastResult(ok=False, transient=True)``, como
    cualquier fallo del requester) y el caller baja al navegador. Solo rigen si el requester se construye aquí.

    ``requester`` inyectable para pruebas; normalmente se construye con :func:`talos.http.make_requester`
    (proxy-aware + fail-closed vía :func:`resolve_egress`).

    Un estado >= 400 trae ``retry_after_s`` (``Retry-After`` de un 403/429/503, en segundos o fecha HTTP, acotado)
    y ``transient`` según :func:`talos.httpflow.classify_failure`: 429/502/503/504 siempre; un 403 SOLO si trae
    ``Retry-After`` o su cuerpo coincide con una firma de WAF (``waf_signatures``, por defecto
    :data:`~talos.httpflow.WAF_SIGNATURES`) — un freno por ráfaga no es "la API cambió" y no debe costar el atajo
    aprendido. Cualquier otro 4xx sigue siendo permanente.

    ``cookies`` (``Config.site_cookies`` normalizadas): van con ámbito, solo al host al que aplican en cada salto."""
    t = recipe.transport
    if t is None or t.kind != "json":
        return None
    # DEFENSA at-most-once (en profundidad): una receta de ESCRITURA (algún paso submit) JAMÁS reejecuta un transporte
    # directo. El atajo HTTP NO pasa por el SubmitLedger, la idem-key ni el gate pre-submit, así que reproducir su POST
    # sería un DOBLE ENVÍO irreversible. Aunque una receta antigua traiga un ``transport`` plantado (aprendido antes de
    # gatear el XhrTap), aquí se rechaza fail-closed → el caller cae a la vía navegador (que sí protege el submit).
    if any(getattr(s, "submit", False) for s in recipe.steps):
        return None
    try:
        proxy = resolve_egress(proxy, require_proxy=require_proxy)     # fail-closed si require_proxy sin proxy
    except EgressError as e:
        # Egreso bloqueado (proxy caído / require_proxy sin proxy) es TRANSITORIO, no un cambio de la API: no debe
        # descartar el atajo aprendido.
        return FastResult(ok=False, error=str(e), transient=True)

    if requester is None:
        kw: dict = {"cookies": cookies} if cookies else {}                  # Config.site_cookies (opt-in)
        if block_private:                                                    # guarda SSRF (opt-in)
            kw.update(block_private=True, allow_hosts=allow_hosts, proxy_dns=proxy_dns)
        if max_body_bytes != MAX_BODY_BYTES:
            kw["max_body_bytes"] = max_body_bytes
        if not strict_decoding:
            kw["strict_decoding"] = False
        made = make_requester(user_agent, proxy=proxy, **kw)
        if made is None:
            return None
        _name, request = made
    else:
        request = requester

    vals = {"query": query, **(params or {})}
    # Un parámetro ausente (o None) NO se envía como '{nombre}' literal: el servidor lo trataría como otro valor y
    # podría responder con datos de OTRA consulta (RN-02). Abstención: None → el caller cae a la vía navegador, que
    # tiene su propio fail-fast, y el atajo aprendido se conserva (faltar un parámetro no es que la API cambiara).
    # Solo cuentan los parámetros de la receta: unas llaves que no son uno ({viewer{login}} de GraphQL) son literales.
    propios = set(recipe.params or ()) | {"query"}
    if any(k in propios for k in unresolved_placeholders(t.url, vals) + unresolved_placeholders(t.body, vals)):
        return None
    url = render_url(t.url, vals) or ""                    # RE-CODIFICA los valores en la posición de la URL (no crudo)
    if urlsplit(url).scheme not in ("http", "https"):
        return None
    body = render_body(t.body, vals, t.content_type) if t.body else None   # RE-CODIFICA según content_type (no crudo)

    try:
        resp = request(t.method, url, lang="en-US,en;q=0.9", timeout=timeout,
                       headers=t.headers or None, body=body, content_type=t.content_type)
    except Exception as exc:  # noqa: BLE001 — fallo de red (timeout, etc.) → TRANSITORIO, degradar sin descartar el atajo
        return FastResult(ok=False, url=url, error=f"transport: {exc!s:.150}", transient=True)

    status = getattr(resp, "status_code", None)
    if status is None or status >= 400:
        # 429/502/503/504 (throttle/outage del sitio) son TRANSITORIOS, y también el 403 de un FRENO (con
        # Retry-After o con página de WAF: caso 07, el WAF frena por IP con 403); 400/401/403/404… sin esas señales
        # evidencian que la API cambió → permanentes (que el self-heal re-aprenda). Distinguirlos evita degradar la
        # receta a navegador de forma potencialmente DEFINITIVA por un blip o un freno de segundos.
        transient, espera = (classify_failure(resp, waf_signatures=waf_signatures) if status is not None
                             else (False, None))
        return FastResult(ok=False, url=url, status=status, error=f"status={status}", transient=transient,
                          retry_after_s=espera, blocked=is_brake(status, espera))
    try:
        doc = _json.loads(resp.text)
    except Exception as exc:  # noqa: BLE001 — la API dejó de dar JSON (cambió) → degradar y re-aprender
        return FastResult(ok=False, url=url, status=status, error=f"json: {exc!s:.120}")

    # Paridad con learn_transport (que SOLO aprende valores escalares): si un json-path resuelve ahora a un
    # CONTENEDOR (la API envolvió el campo: 'VIGENTE' → {'codigo':'V','texto':'VIGENTE'}), tratarlo como NO hallado
    # (None), NO entregar un dict/lista donde el navegador daba texto — sería una forma que el navegador jamás
    # produjo (rompe la paridad y RN-02). Así _result_ok degrada al navegador y re-aprende, en vez de dar ok=True
    # con un contenedor. Los escalares se entregan como texto (misma paridad con la extracción del navegador/HTML).
    data: dict = {}
    for name, path in (t.map or {}).items():
        v = get_path(doc, path)
        if v is not None and not _is_scalar(v):          # contenedor/hoja no escalar → no hallado (re-aprender)
            v = None
        elif isinstance(v, float) and not math.isfinite(v):   # NaN/Infinity del JSON: no es un dato, no el texto 'nan'
            v = None
        elif _is_scalar(v) and not isinstance(v, str):
            v = str(v)
        # Paridad con fastpath._node_value: un escalar de TEXTO vacío/solo-espacios NO es un dato ('' = sin valor) →
        # None, no 'vacío como éxito' (RN-02). Solo el transporte JSON conserva "" (el fast-path HTML ya lo colapsa a
        # None); sin esto un obligatorio con "" pasaba _result_ok y se entregaba un antecedente/estado VACÍO como ok.
        if isinstance(v, str) and not v.strip():
            v = None
        data[name] = v

    bad = pattern_violations(recipe.fields, data)
    if bad:                                                  # contrato de salida: el navegador anula ese valor (RN-02)
        return FastResult(ok=False, data=data, url=url, status=status, body=_resp_bytes(resp),
                          error=f"transporte: el valor no cumple el pattern de {bad}")
    ok = _result_ok(data, recipe.fields)
    raw = _resp_bytes(resp)                                 # evidencia headless: el cuerpo exacto de la respuesta
    # confirm_field: el resultado DEBE ecoar el {query} consultado (evita 'registro ajeno / vacío como éxito').
    # TOKEN COMPLETO (no substring): '100' NO confirma '1000'. Misma lógica que el navegador y el fast-path.
    if ok and recipe.confirm_field and query:
        echoed = data.get(recipe.confirm_field)
        if echoed is None or not confirm_echo(echoed, query):
            return FastResult(ok=False, url=url, status=status, body=raw,
                              error=f"confirm_field '{recipe.confirm_field}' no ecoa la consulta")
    return FastResult(ok=bool(ok), data=data, url=url, status=status, body=raw,
                      error=None if ok else "transporte: obligatorios sin resolver")


# ---- captura del XHR en la corrida de navegador (para APRENDER) ---------------------------------------------
def _post_data(req: Any) -> Optional[str]:
    try:
        return req.post_data
    except Exception:  # noqa: BLE001
        return None


class XhrTap:
    """Observa las respuestas de una ``page`` para APRENDER el transporte directo. Se instala como ``page_hook``.

    Diseño **no interferente** (la corrección del run manda): el handler ``page.on('response')`` solo lee
    PROPIEDADES síncronas (status, método, content-type) y guarda la referencia — NO lee el cuerpo ahí (una
    llamada bloqueante al driver dentro de un handler del API sync puede reentrar). Los cuerpos se materializan
    con :meth:`harvest`, llamado DESPUÉS del run en el hilo principal (sin otra operación del driver en vuelo).

    Todo es best-effort y va bajo ``try/except``: un handler que lanza colgaría la navegación de Playwright, así
    que aquí fallar-cerrado = no capturar (y no aprender esta corrida), nunca romper la page. Filtra por
    content-type con tope de cantidad y tamaño para no crecer sin cota.

    ``content_types`` decide QUÉ se observa. Por defecto ``("json",)`` — el comportamiento de siempre, porque
    :func:`learn_transport` sintetiza el atajo desde JSON. Pero media web pública NO devuelve JSON: las apps
    server-rendered (ASP.NET MVC, Rails, Django y demás) responden **fragmentos de HTML** a sus XHR, y con el
    filtro fijo a JSON esa clase entera de sitios era invisible — no se observaba nada, luego no se aprendía
    nada, luego siempre navegador. Pasando ``("json", "html")`` se capturan también esos fragmentos, lo que
    habilita (a) inspeccionar de verdad qué hace un portal —¿tiene API o son vistas parciales?— y (b) aprender
    atajos sobre HTML. Se mantiene el default para no cambiar el coste ni el criterio de nadie sin pedirlo."""

    def __init__(self, max_calls: int = 60, max_bytes: int = 512_000,
                 content_types: "tuple[str, ...]" = ("json",)):
        self._responses: List[Any] = []
        self.max_calls = max_calls
        self.max_bytes = max_bytes
        self.content_types = tuple(t.lower() for t in (content_types or ("json",)))

    def install(self, page: Any) -> None:
        """Seam ``page_hook`` del runner: engancha el observador de respuestas."""
        try:
            page.on("response", self._on)
        except Exception as _exc:  # noqa: BLE001 — sin page.on utilizable no se aprende (no rompe nada)
            logging.getLogger("talos.transport").debug("no se pudo instalar el observador de respuestas; no se aprende el transporte (%s)", type(_exc).__name__)
            pass

    def _on(self, response: Any) -> None:
        try:
            if len(self._responses) >= self.max_calls:
                return
            status = getattr(response, "status", None)
            if status is None or status >= 400:
                return
            method = (getattr(response.request, "method", "GET") or "GET").upper()
            if method not in ("GET", "POST"):
                return
            headers = response.headers or {}
            ctype = (headers.get("content-type") or "").lower()
            if not any(t in ctype for t in self.content_types):
                return
            # Tope por ``content-length`` ANTES de leer el cuerpo: una respuesta declarada mayor que ``max_bytes``
            # se descarta aquí y no cruza el driver ni Python (``harvest`` la habría bajado entera para tirarla).
            # Sin cabecera (chunked) o ilegible, se conserva y el tope de ``harvest`` sigue aplicando.
            try:
                if int(headers.get("content-length")) > self.max_bytes:
                    return
            except (TypeError, ValueError):
                pass
            self._responses.append(response)                 # solo la referencia; el cuerpo se lee en harvest()
        except Exception:  # noqa: BLE001 — nunca romper la page desde el handler
            pass

    def harvest(self) -> List[dict]:
        """Materializa los cuerpos de las respuestas observadas → ``calls`` para :func:`learn_transport`.

        Llamar DESPUÉS del run (hilo principal, sin otra op del driver en vuelo). Best-effort: una respuesta
        cuyo cuerpo ya no esté disponible se salta."""
        calls: List[dict] = []
        for r in self._responses:
            try:
                body = r.text()
                if body is None or len(body) > self.max_bytes:
                    continue
                req = r.request
                calls.append({
                    "method": (getattr(req, "method", "GET") or "GET").upper(),
                    "url": getattr(r, "url", ""),
                    "req_body": _post_data(req),
                    "req_content_type": (getattr(req, "headers", {}) or {}).get("content-type"),
                    "content_type": ((r.headers or {}).get("content-type") or "").lower(),
                    "body": body,
                    "status": getattr(r, "status", None),
                })
            except Exception:  # noqa: BLE001 — cuerpo no disponible / respuesta ida → se salta
                continue
        return calls
