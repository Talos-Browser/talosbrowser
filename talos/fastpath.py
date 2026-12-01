"""Fast-path HTTP (transversal): extrae SIN navegador cuando el sitio lo permite.

Muchas páginas de resultados son HTML ESTÁTICO servido por un simple GET (APIs, buscadores con la consulta en
la URL, portales de datos abiertos). Levantar Chromium para eso es caro y expone superficie de captcha. Este
módulo intenta el atajo: ``httpx.GET`` + selectores CSS sobre el HTML (``selectolax``) — 7-14x más rápido (medido contra un servidor local con 100 ms de latencia) y
sin browser. Es el **peldaño 1 de la escalera, sin LLM**: usa los selectores ya CACHEADOS en la receta.

Principio: **correcto o se abstiene.** Si la receta necesita JS/formulario/captcha/login, o algún campo aún no
tiene selector cacheado (dependería del LLM), el fast-path devuelve ``None`` y el caller cae al navegador. Nunca
inventa ni entrega resultados a medias (RN-02).

Dependencias en el extra ``[fast]`` (``httpx`` + ``selectolax``); si faltan, degrada limpio a ``None``.
"""
from __future__ import annotations


import logging
import re
from dataclasses import dataclass, field
from typing import Any, List, Optional

from . import _regex
from .http import _DEFAULT_UA, MAX_BODY_BYTES, EgressError, make_fetcher, resolve_egress
from .httpflow import classify_failure
from .recipe import _TEMPLATE, GOTO, WAIT, Field, Recipe, render_template


@dataclass
class FastResult:
    ok: bool
    data: dict = field(default_factory=dict)
    url: str = ""
    status: Optional[int] = None
    error: Optional[str] = None
    # TRANSITORIO (no un cambio de forma de la API): fallo de red/timeout, 429/502/503/504, o egreso bloqueado.
    # El self-heal del transporte NO debe descartar el atajo aprendido por un blip transitorio (ver runner
    # ._try_transport): solo lo descarta ante un fallo PERMANENTE que evidencie que la API cambió de forma/URL.
    transient: bool = False
    # Espera que pidió el servidor (``Retry-After`` en segundos, ya acotada) en un 403/429/503. Quien llama la
    # respeta antes de reintentar; ``None`` = el servidor no dijo cuánto (RN-02: freno ≠ "no hay datos").
    retry_after_s: Optional[float] = None
    # Cuerpo HTTP crudo de la respuesta (evidencia headless: el runner lo sella con ``http_capture``) y señal de FRENO
    # del sitio (403/429/503 o ``Retry-After``) para realimentar el throttle adaptativo en la ruta HTTP.
    body: Optional[bytes] = field(default=None, repr=False, compare=False)
    blocked: bool = False
    # Opt-in (``http_extract(capture_exchange=True)``, que pide ``Config.evidence_warc``): petición y respuesta en
    # datos puros (:class:`talos.warc.HttpExchange`) para el WARC de la evidencia. ``None`` = no se pidió.
    exchange: Optional[Any] = field(default=None, repr=False, compare=False)
    # Opt-in (``http_cache``): el cuerpo vino de la caché tras un 304 (revalidación), no de una captura fresca;
    # ``body_sha256`` es el del cuerpo guardado.
    revalidated: bool = False
    body_sha256: Optional[str] = None


# Estados con los que un sitio FRENA al cliente (anti-burst / anti-bot / mantenimiento): castigan el throttle.
BRAKE_STATUSES = (403, 429, 503)


def is_brake(status: Optional[int], retry_after_s: Optional[float]) -> bool:
    """¿Esta falla es un FRENO del sitio (no un fallo del dato)? 403/429/503, o cualquier >=400 con Retry-After."""
    return status in BRAKE_STATUSES or (retry_after_s is not None and (status or 0) >= 400)


# Separadores de miles SOLO dentro de una AGRUPACIÓN real (grupos de EXACTAMENTE 3 dígitos tras el primero:
# '1.234.567', '1 234 567', '12,345'). Antes se borraba cualquier [.\s,] ENTRE dígitos sobre TODA la cadena, lo
# que FUSIONABA números DISTINTOS separados por espacio: echo='1234567 2024' colapsaba a '12345672024' y el query
# '1234567' ya NO confirmaba un resultado CORRECTO (falso negativo → degradación innecesaria al navegador); y el
# caso inverso podía FABRICAR un token contiguo que el confirm_field nunca contuvo (query='12345672024'
# confirmaba, eco espurio → roza RN-02). Con el patrón de agrupación estricta, '1234567 2024' queda como DOS
# tokens (ningún grupo de exactamente 3 tras separador) y '1 234 567'/'1.234.567' siguen colapsando a '1234567'.
_THOUSANDS_GROUP = re.compile(r"(?<!\d)\d{1,3}(?:[.\s,]\d{3})+(?!\d)")
_THOUSANDS_SEP = re.compile(r"[.\s,]")


def _sin_miles(s: str) -> str:
    """Colapsa separadores de miles SOLO dentro de agrupaciones reales: '1.234.567'→'1234567',
    '1 234 567'→'1234567'; '1234567 2024' e '1,5' quedan intactos (no son agrupación de miles)."""
    return _THOUSANDS_GROUP.sub(lambda m: _THOUSANDS_SEP.sub("", m.group(0)), s)


def confirm_echo(echo: Any, query: Any) -> bool:
    """El eco CONFIRMA el query solo si la secuencia de tokens del query aparece CONTIGUA y EN ORDEN (como sublista)
    dentro de los tokens del eco. Cada token casa COMPLETO, no embebido en uno más largo ('1234567' NO confirma
    '111234567', que es OTRA persona; '100' NO confirma '1000').

    Por qué CONTIGUA y no un simple subconjunto: exigir cada token del query por separado (pertenencia) aceptaba un
    eco que MEZCLA fragmentos de DOS registros distintos → debilitaba RN-02 ('no aceptar registro ajeno'). P.ej. para
    query 'JUAN PEREZ' un eco 'JUAN GOMEZ y MARIA PEREZ' contiene 'juan' Y 'perez' de PERSONAS distintas y confirmaba
    como éxito. Exigiendo la sublista contigua, 'JUAN PEREZ' ya NO confirma 'JUAN GOMEZ y MARIA PEREZ' (tokens no
    adyacentes), pero SÍ confirma 'JUAN PEREZ RESTREPO' (prefijo contiguo).

    Query y eco se tokenizan IGUAL (misma normalización): antes el query se colapsaba a UNA cadena
    ('MARIA GOMEZ' → 'mariagomez') mientras el eco se tokenizaba, así que un eco válido con espacios/separadores
    internos ('MARIA GOMEZ RUIZ') nunca confirmaba (falso negativo que degradaba resultados CORRECTOS). Ahora
    'MARIA GOMEZ' confirma 'MARIA GOMEZ RUIZ' y 'AB-123' confirma 'AB-123'. Se quitan separadores de miles en ambos.
    Para un query de UN solo token (el caso dominante cédula/número) la contigüidad equivale a la pertenencia: sin
    cambio de comportamiento respecto de esos.

    Fuente ÚNICA de la verdad del eco: la usan el fast-path HTML, el transporte JSON y la ruta navegador
    (``RecipeRunner._echo_confirms``), para que las tres puntas de egreso confirmen IGUAL."""
    # El colapso de miles se aplica SOLO a agrupaciones reales (ver _sin_miles), no a toda la cadena: borrar
    # cualquier [.\s,] entre dígitos fusionaba números DISTINTOS separados por espacio (falsos negativos que
    # degradaban resultados correctos, y posibles ecos espurios fabricados por cruzar límites de token).
    qtoks = re.findall(r"[a-z0-9]+", _sin_miles(str(query).lower()))
    etoks = re.findall(r"[a-z0-9]+", _sin_miles(str(echo).lower()))
    if not qtoks:
        return False
    n = len(qtoks)
    # Busca qtoks como corrida CONTIGUA dentro de la lista (no set) de etoks.
    return any(etoks[i:i + n] == qtoks for i in range(len(etoks) - n + 1))


def _parser():
    """El parser CSS sobre HTML estático (selectolax), o None si falta el extra [fast]."""
    try:                                              # Lexbor primero: selectolax >=1.0 ya no importa el Modest
        from selectolax.lexbor import LexborHTMLParser
        return LexborHTMLParser
    except Exception:  # noqa: BLE001
        try:
            from selectolax.parser import HTMLParser
            return HTMLParser
        except Exception:  # noqa: BLE001
            return None


def _lxml_html():
    """``lxml.html`` (BSD-3) para evaluar XPath, o None si no está instalado (extra [fast])."""
    try:
        import lxml.html as lh
        return lh
    except Exception:  # noqa: BLE001
        return None


# Motores de selector de Playwright que el HTML estático NO entiende (necesitan el DOM real / accesibilidad).
_PW_ENGINES = ("text=", "role=", "id=", "data-testid=", "data-test-id=", "data-test=", "internal:", "react=", "vue=",
               "_react=", "_vue=", "nth=", "visible=")
_PW_PSEUDOS = (":has-text(", ":text(", ":text-is(", ":text-matches(", ":visible", ":nth-match(", ":light(",
               ":above(", ":below(", ":near(", ":left-of(", ":right-of(")


def selector_kind(sel: Optional[str]) -> Optional[str]:
    """Clasifica un selector: ``'css'``, ``'xpath'`` o None si el fast-path NO lo entiende (motores propios de
    Playwright como ``text=``/``role=``, encadenados con ``>>``, pseudo-clases de texto). Es la fuente única que usan
    :func:`can_fast_path` y la extracción, para que lo que se declara aplicable sea lo que de verdad se sabe leer."""
    if not sel or not str(sel).strip():
        return None
    s = str(sel).strip()
    low = s.lower()
    if low.startswith("xpath=") or s.startswith(("//", "(//", "./", "../", "..")):
        return "xpath"
    if low.startswith("css="):
        s = s[4:]
        low = s.lower()
    if low.startswith(_PW_ENGINES) or " >> " in s or any(p in low for p in _PW_PSEUDOS):
        return None
    return "css"


def _selector_expr(sel: str) -> str:
    """El selector sin el prefijo de motor (``xpath=``/``css=``)."""
    s = str(sel).strip()
    low = s.lower()
    if low.startswith("xpath=") or low.startswith("css="):
        return s.split("=", 1)[1].strip()
    return s


class _Doc:
    """Documento HTML estático con los dos motores, construidos bajo demanda: selectolax (CSS) y lxml (XPath)."""

    def __init__(self, text: str):
        self.text = text
        self._sl = None
        self._lx = None

    @property
    def sl(self):
        if self._sl is None:
            self._sl = _parser()(self.text)
        return self._sl

    @property
    def lx(self):
        if self._lx is None:
            lh = _lxml_html()
            self._lx = lh.document_fromstring(self.text.encode("utf-8"), parser=lh.HTMLParser(encoding="utf-8"))
        return self._lx


class _Scope:
    """Ámbito de búsqueda: el documento (``node`` es ``_Doc``) o una fila de un grupo (``kind`` = motor de la fila)."""

    def __init__(self, kind: Optional[str], node: Any):
        self.kind = kind
        self.node = node


def _find(scope: "_Scope", sel: str, *, many: bool) -> list:
    """Nodos que casan ``sel`` en ``scope`` (lista; vacía si no hay). Lanza si el selector es inválido."""
    kind = selector_kind(sel)
    expr = _selector_expr(sel)
    if kind == "css":
        base = scope.node.sl if isinstance(scope.node, _Doc) else scope.node
        if not isinstance(scope.node, _Doc) and scope.kind != "css":
            return []
        return list(base.css(expr)) if many else [n for n in [base.css_first(expr)] if n is not None]
    if kind == "xpath":
        if not isinstance(scope.node, _Doc) and scope.kind != "xpath":
            return []
        base = scope.node.lx if isinstance(scope.node, _Doc) else scope.node
        if not isinstance(scope.node, _Doc) and expr.startswith("/"):
            expr = "." + expr                    # como Playwright: dentro de un ámbito, '//x' es relativo a él
        res = base.xpath(expr)
        if not isinstance(res, list):
            res = [res]
        return res if many else res[:1]
    return []


def _is_hidden_lx(node) -> bool:
    cur, depth = node, 0
    while cur is not None and depth < 6 and hasattr(cur, "attrib"):
        style = (cur.attrib.get("style") or "").replace(" ", "").lower()
        if "hidden" in cur.attrib or "display:none" in style or "visibility:hidden" in style:
            return True
        cur = cur.getparent()
        depth += 1
    return False


def _resp_bytes(resp: Any) -> Optional[bytes]:
    """Cuerpo crudo de la respuesta (bytes exactos si el cliente los da; si no, el texto en UTF-8). Nunca lanza."""
    try:
        c = getattr(resp, "content", None)
        if isinstance(c, (bytes, bytearray)):
            return bytes(c)
        return resp.text.encode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None


def _fetcher(user_agent: str):
    """Retrocompat: delega en :func:`talos.http.make_fetcher` (sin proxy). El egreso proxy-aware —y el fix de la
    fuga de IP— viven en ``talos/http.py`` (seam único); ``http_extract`` usa ``make_fetcher`` directamente."""
    return make_fetcher(user_agent)


def _sel_supported(sel: Optional[str]) -> bool:
    """¿El fast-path sabe LEER este selector? CSS siempre (selectolax); XPath solo si ``lxml`` está instalado."""
    k = selector_kind(sel)
    if k == "xpath":
        return _lxml_html() is not None
    return k == "css"


def _field_static_ready(f: Field) -> bool:
    """True si el campo se puede extraer con SELECTORES solos (sin LLM) Y el fast-path los entiende: escalar/lista con
    selector, o grupo con row_selector y todos sus item_fields con selector del MISMO motor que la fila (CSS o XPath;
    antes un ``xpath=`` aprendido por la escalera se daba por bueno y ``http_extract`` no lo sabía leer)."""
    if f.is_group:
        if not (f.row_selector and _sel_supported(f.row_selector)):
            return False
        rk = selector_kind(f.row_selector)
        return all(it.selector and _sel_supported(it.selector) and selector_kind(it.selector) == rk
                   for it in f.item_fields)
    return bool(f.selector) and _sel_supported(f.selector) and not f.frame   # el dato de un iframe no está en el GET


def can_fast_path(recipe: Recipe) -> bool:
    """True si la receta llega a los datos por un GET simple: sin captcha/login y con pasos SOLO GOTO/WAIT
    (nada de fill/click que exija JS), y con TODOS los campos listos por selector (peldaño 1)."""
    if recipe.requires_captcha or recipe.logged_in_when or recipe.login_steps:
        return False
    if recipe.pagination:                    # el crawl multi-página vive en el runner-navegador, no aquí:
        return False                         # un GET solo trae la página 1 → truncaría el dataset en silencio
    if not (recipe.start_url or any(s.action == GOTO for s in recipe.steps)):
        return False
    if not all(s.action in (GOTO, WAIT) for s in recipe.steps):
        return False
    if not recipe.fields or not all(_field_static_ready(f) for f in recipe.fields):
        return False
    if recipe.blocked_when and not _sel_supported(recipe.blocked_when):
        return False                         # no se sabe leer el detector de bloqueo → no afirmar paridad: navegador
    return True


_WHOLE_PLACEHOLDER = re.compile(r"^\{([\w.\-]+)\}$")


def _provides_origin(v: str) -> bool:
    """True si el VALOR aporta un ORIGEN (esquema/host) que DEBE empalmarse CRUDO para casar la vía navegador
    (``render_template`` sustituye crudo): una URL http(s) completa ('https://h/...') o relativa-a-esquema
    ('//h/...'). Un valor de DATO que meramente CONTIENE '/' (un radicado '2024/12/000123', una fecha 'dd/mm/aaaa')
    NO aporta origen → NO es estructural: se percent-codifica por ``render_url`` (``quote(safe='')`` en segmentos de
    ruta), IGUAL que el transporte, para que ambas puntas rindan la MISMA URL (RN-02)."""
    s = v.lstrip().lower()
    return s.startswith("http://") or s.startswith("https://") or s.startswith("//")


def _structural_names(template: str, vals: dict) -> set:
    """Nombres de placeholder que ocupan una posición ESTRUCTURAL de la URL (esquema/host) y por tanto deben
    sustituirse CRUDO (como el navegador con :func:`render_template`), NO percent-codificarse. Son:

      - los que viven en el NETLOC de la plantilla ('https://{region}.tramites.example.org/...' → host plantillado), y
      - un placeholder que ARRANCA la plantilla (posición de esquema/authority, p.ej. '{base}/consulta?...') cuyo
        VALOR aporta un ORIGEN completo ('{base}'='https://h' o '//h', vía :func:`_provides_origin`).

    La estructuralidad es POSICIONAL, no por valor: un placeholder en posición de query/path/fragment NUNCA es crudo,
    aunque su valor EMPIECE por 'http://'/'https://'/'//'. Antes se clasificaba por el VALOR en cualquier posición, así
    que un '{query}'='http://otro.com/x&admin=1' en 'https://portal.example.org/buscar?u={query}&fmt=json' se empalmaba
    CRUDO: el '&admin=1' del valor se convertía en un PARÁMETRO separado y la consulta quedaba truncada en
    'u=http://otro.com/x' → el servidor recibía una consulta DISTINTA (posible registro de OTRA entidad, viola RN-02)
    y divergía de ``render_url`` (que codifica a 'u=http%3A%2F%2Fotro.com%2Fx%26admin%3D1'). Al exigir que el
    placeholder ocupe la región de esquema/authority (netloc, o arranque de la plantilla), un valor-origen en
    query/path vuelve a pasar por ``render_url`` (percent-encoding) → misma URL por navegador y por transporte.

    Tampoco es estructural un valor de DATO que solo CONTIENE '/' (un radicado '2024/12/000123', una fecha):
    ``render_url`` lo codifica a UN solo segmento ('2024%2F12%2F000123'), IGUAL en ambas puntas.

    Esto alinea el fast-path con la vía navegador (render_template) para que ambos rindan la MISMA URL cuando la
    receta plantilla el host/origen; sin esto ``render_url`` dejaba el host con las llaves literales (fallo DNS) o
    percent-codificaba un '{base}'='https://h' (esquema inválido) → fast-path silenciosamente inútil (regresión)."""
    from urllib.parse import urlsplit
    names = set(_TEMPLATE.findall(urlsplit(template).netloc))          # host plantillado ('{region}.host')
    stripped = (template or "").lstrip()
    for n in _TEMPLATE.findall(template):
        v = vals.get(n)
        # ORIGEN por-valor SOLO si el placeholder ARRANCA la plantilla (región esquema/authority): '{base}/path'.
        # En query/path/fragment un valor-origen se percent-codifica por render_url (no partir la consulta, RN-02).
        if isinstance(v, str) and _provides_origin(v) and stripped.startswith("{" + n + "}"):
            names.add(n)
    return names


def _is_url_passthrough(template: Optional[str], vals: dict) -> bool:
    """Contrato de crawl: la plantilla es UN solo placeholder que abarca toda la URL (p.ej. '{query}') y su valor
    YA es una URL http(s) completa (el crawl pasa la URL entera como {query}). En ese caso NO se re-codifica —
    ``quote`` sobre el esquema/host la destrozaría. En cualquier otra forma (plantilla de búsqueda con la consulta
    embebida en query/path) sí se usa el render posicional con percent-encoding."""
    from urllib.parse import urlsplit
    m = _WHOLE_PLACEHOLDER.match((template or "").strip())
    if not m:
        return False
    v = vals.get(m.group(1))
    return isinstance(v, str) and urlsplit(v).scheme in ("http", "https")


def render_goto_url(url: Optional[str], vals: dict) -> str:
    """Rinde UNA URL de navegación con el codificado POSICIONAL del fast-path (percent-encoding, RN-02), tomando la
    URL directamente (no la deriva de la receta como :func:`_target_url`).

    Existe para que la vía NAVEGADOR (``page.goto``, ``_entry_url``, ``_robots_gate``) rinda EXACTAMENTE la misma URL
    que el fast-path ante el mismo {query}: antes esas vías sustituían el {query} CRUDO con ``render_template`` y un
    '&'/'#'/';'/espacio/tilde en el valor partía la query → el servidor podía devolver el registro de OTRA consulta
    (viola RN-02) y las dos vías DISCREPABAN para la misma entrada. Aquí:

      - se sustituyen CRUDO solo los placeholders ESTRUCTURALES (host/esquema/origen, vía ``_structural_names``),
      - el resto (valores de query/segmento, incluidos los que traen '/') se percent-codifica con ``render_url``, y
      - se respeta la EXCEPCIÓN del contrato de crawl (URL entera como {query} → cruda, ver ``_is_url_passthrough``)."""
    if not url:
        return ""
    if _is_url_passthrough(url, vals):
        return render_template(url, vals) or ""
    from .transport import render_url                                 # import diferido: transport importa fastpath
    # Pre-sustituir CRUDO los placeholders ESTRUCTURALES (host/esquema/origen): el navegador usa render_template,
    # que SÍ resuelve el host, mientras render_url solo re-codifica path/query/fragment y dejaba el netloc intacto
    # (host con llaves literales → fallo DNS) o percent-codificaba un '{base}'='https://h' (esquema inválido). Tras
    # resolver lo estructural, render_url recodifica el resto (valores de query/segmento-hoja) → misma URL que el
    # navegador, sin corromper la consulta.
    struct = _structural_names(url, vals)
    if struct:
        subset = {n: vals[n] for n in struct if vals.get(n) is not None}
        url = render_template(url, subset) or url
    return render_url(url, vals) or ""


def _target_url(recipe: Recipe, vals: dict) -> str:
    """URL final = el ÚLTIMO GOTO (renderizado), o el start_url si no hay GOTO con url.

    Render POSICIONAL con percent-encoding (``transport.render_url``), NO sustitución cruda: un {query} con
    caracteres significativos de URL (' ' '&' '#' ';' tildes) produciría una petición malformada o SEMÁNTICAMENTE
    distinta — un '&' sin codificar parte la query y el servidor podría devolver el registro de OTRA consulta
    (viola RN-02). Es el MISMO fix que render_url aplicó al transporte. EXCEPCIÓN: el contrato de crawl pasa la URL
    entera como un único {query} → ahí se deja CRUDA (ver :func:`_is_url_passthrough`)."""
    url = recipe.start_url
    for s in recipe.steps:
        if s.action == GOTO and (s.url or s.value):
            url = s.url or s.value
    return render_goto_url(url, vals)


def _is_hidden(node) -> bool:
    """Heurística estática de OCULTO (paridad con la escalera, que solo lee visibles): el nodo o un ancestro
    cercano con ``hidden`` o ``style=display:none|visibility:hidden``. No es layout real (el HTML estático no
    lo tiene) pero atrapa el caso común. Límite conocido: oculto por CSS externo no se detecta."""
    cur, depth = node, 0
    while cur is not None and depth < 6:
        try:
            if "hidden" in cur.attributes:
                return True
            style = (cur.attributes.get("style") or "").replace(" ", "").lower()
            if "display:none" in style or "visibility:hidden" in style:
                return True
        except Exception:  # noqa: BLE001
            break
        cur = getattr(cur, "parent", None)
        depth += 1
    return False


# Elementos en línea: su texto se pega al vecino sin espacio (como ``innerText`` del navegador: «$<b>1.500</b>» →
# «$1.500»). Todo lo demás (bloques, celdas, ``<br>``…) separa con un espacio.
_INLINE_TAGS = frozenset(
    "a abbr acronym b bdi bdo big cite code data del dfn em font i ins kbd label mark q s samp small span strike "
    "strong sub sup time tt u var wbr".split())
_NO_TEXT_TAGS = frozenset(("script", "style", "template"))
_MAX_DEPTH = 200


def _text_sl(node, parts: list, depth: int = 0) -> None:
    """Texto visible de un nodo selectolax con la regla en línea/bloque (ver ``_INLINE_TAGS``)."""
    for ch in node.iter(include_text=True):
        tag = ch.tag
        if tag == "-text":
            parts.append(ch.text_content or "")
        elif tag in _NO_TEXT_TAGS or tag == "-comment" or tag is None:
            continue
        elif depth >= _MAX_DEPTH:
            parts.append(" " + (ch.text(deep=True, separator=" ") or "") + " ")
        else:
            blk = tag not in _INLINE_TAGS
            if blk:
                parts.append(" ")
            _text_sl(ch, parts, depth + 1)
            if blk:
                parts.append(" ")


def _text_lx(node, parts: list, depth: int = 0) -> None:
    """Igual que :func:`_text_sl` para un elemento lxml (texto propio, hijos y sus colas)."""
    if node.text:
        parts.append(node.text)
    for ch in node:
        tag = ch.tag if isinstance(ch.tag, str) else None
        if tag is not None and tag.lower() not in _NO_TEXT_TAGS:
            if depth >= _MAX_DEPTH:
                parts.append(" " + " ".join(ch.itertext()) + " ")
            else:
                blk = tag.lower() not in _INLINE_TAGS
                if blk:
                    parts.append(" ")
                _text_lx(ch, parts, depth + 1)
                if blk:
                    parts.append(" ")
        if ch.tail:
            parts.append(ch.tail)


def _node_value(node, attr: Optional[str], kind: str = "css") -> Optional[str]:
    if kind == "xpath":
        if isinstance(node, str):                        # xpath que devuelve atributo/texto ('//a/@href', '//td/text()')
            return re.sub(r"\s+", " ", node).strip() or None
        if node is None or not hasattr(node, "attrib") or _is_hidden_lx(node):
            return None
        if attr:
            v = node.attrib.get(attr)
            return v if v is not None else None
        parts: list = []
        _text_lx(node, parts)
        return re.sub(r"\s+", " ", "".join(parts)).strip() or None
    if node is None or _is_hidden(node):
        return None
    if attr:
        v = node.attributes.get(attr)
        return v if v is not None else None
    # Bloques separan con espacio, los elementos en línea se pegan: 'Estado:<b>VIGENTE</b>' → 'Estado:VIGENTE',
    # '<p>a</p><p>b</p>' → 'a b', '$<b>1.500</b>' → '$1.500' (mismo dato que inner_text del navegador).
    parts: list = []
    _text_sl(node, parts)
    return re.sub(r"\s+", " ", "".join(parts)).strip() or None


def _extract_field(scope: "_Scope", f: Field) -> Any:
    """Extrae un campo desde ``scope`` (el documento o una fila). Réplica EXACTA de la semántica de
    :class:`talos.recipe.Field` (escalar / lista / grupo) para que el resultado sea idéntico al del navegador."""
    try:
        if f.is_group:
            rk = selector_kind(f.row_selector)
            out: List[dict] = []
            for row in _find(scope, f.row_selector, many=True):
                rec = {it.name: _extract_field(_Scope(rk, row), it) for it in f.item_fields}
                if any(v is not None for v in rec.values()):     # descarta filas totalmente vacías
                    out.append(rec)
            return out
        kind = selector_kind(f.selector)
        if f.many:
            return [v for v in (_node_value(n, f.attr, kind) for n in _find(scope, f.selector, many=True))
                    if v is not None]
        nodes = _find(scope, f.selector, many=False)
        return _node_value(nodes[0] if nodes else None, f.attr, kind)
    except Exception:  # noqa: BLE001 — selector inválido, etc. → dato no hallado (None), nunca inventar
        return None


def _as_doc(tree) -> "_Doc":
    """Acepta un ``_Doc``, un árbol selectolax ya parseado (compat) o el texto HTML."""
    if isinstance(tree, _Doc):
        return tree
    if isinstance(tree, str):
        return _Doc(tree)
    d = _Doc("")
    d._sl = tree
    return d


def _extract_static(tree, fields: List[Field]) -> dict:
    scope = _Scope(None, _as_doc(tree))
    return {f.name: _extract_field(scope, f) for f in fields}


def _real(v: Any) -> bool:
    """Un dato HALLADO: no None, y no una lista/dict VACÍO (una tabla con 0 filas NO es un resultado)."""
    return v not in (None, [], {})


def _result_ok(data: dict, fields: List[Field]) -> bool:
    """¿El fast-path resolvió lo suficiente para NO caer al navegador? Todos los obligatorios reales; sin
    obligatorios, al menos un dato real. Un obligatorio ``[]`` (lista vacía) NO cuenta como éxito (ALTO-2:
    tabla renderizada por JS → HTML estático con 0 filas → antes devolvía vacío como 'ok')."""
    obligatorios = [f for f in fields if not f.optional]
    if obligatorios:
        return all(_real(data.get(f.name)) for f in obligatorios)
    return any(_real(v) for v in data.values())


def pattern_violations(fields: List[Field], data: dict) -> List[str]:
    """Campos escalares/lista cuyo valor NO cumple su ``Field.pattern`` (contrato de salida, RN-02: el dato de la celda
    equivocada no se entrega). Misma regla que el runner del navegador (``_check_contracts``): en una lista basta un
    elemento que no case; un patrón que no compila no se puede verificar y cuenta como violación. Sin ``pattern``,
    o con el valor ausente, no hay nada que comprobar."""
    bad: List[str] = []
    for f in fields:
        v = data.get(f.name)
        if not f.pattern or v is None:
            continue
        try:
            if isinstance(v, str):
                if not _regex.matches(f.pattern, v):
                    bad.append(f.name)
            elif isinstance(v, list) and any(isinstance(x, str) and not _regex.matches(f.pattern, x) for x in v):
                bad.append(f.name)
        except re.error:
            bad.append(f.name)
    return bad


def http_extract(recipe: Recipe, query: str = "", params: Optional[dict] = None, *,
                 timeout: float = 15.0, user_agent: str = _DEFAULT_UA,
                 lang: str = "en-US,en;q=0.9", proxy: Optional[str] = None,
                 require_proxy: bool = False, waf_signatures=None,
                 capture_exchange: bool = False, block_private: bool = False,
                 allow_hosts=(), http_cache: Any = None, proxy_dns: Optional[bool] = None,
                 cookies: Any = None, max_body_bytes: Optional[int] = MAX_BODY_BYTES,
                 strict_decoding: bool = True) -> Optional[FastResult]:
    """Intenta el fast-path. Devuelve:

      - ``FastResult(ok=True, data=...)`` si extrajo con éxito los campos OBLIGATORIOS → el caller lo usa.
      - ``None`` si NO aplica (necesita navegador) o el extra ``[fast]`` no está → el caller cae al navegador.
      - ``FastResult(ok=False, error=...)`` si intentó pero la red/HTTP falló, o si ``require_proxy`` y no hay
        ``proxy`` (fail-closed: NUNCA se fetchea por la IP directa) → el caller decide (cae al browser).

    ``proxy`` se APLICA en el egreso (corrección de la fuga de IP); ``require_proxy`` hace fail-closed si falta.

    Un estado >= 400 trae ``retry_after_s`` (403/429/503 con ``Retry-After``) y ``transient`` con el mismo criterio
    que el transporte (:func:`talos.httpflow.classify_failure`; ``waf_signatures`` reemplaza las firmas de WAF).

    ``capture_exchange`` (apagado = idéntico a antes): el resultado exitoso trae ``exchange`` (petición y respuesta
    del último salto, :func:`talos.warc.exchange_from_response`) para escribir el WARC de la evidencia.

    ``cookies`` (``Config.site_cookies`` normalizadas): van con ámbito, solo al host al que aplican en cada salto.

    ``max_body_bytes``/``strict_decoding`` (``Config.http_max_body_mb``/``http_strict_decoding``): como en
    :func:`talos.http.make_fetcher`; un cuerpo que pasa el tope o que no se pudo descomprimir entero da ``ok=False``.
    """
    HTMLParser = _parser()
    if HTMLParser is None or not can_fast_path(recipe):
        return None                                 # no aplica (incl. selectores que no sabe leer) → navegador
    try:
        proxy = resolve_egress(proxy, require_proxy=require_proxy)      # fail-closed si require_proxy sin proxy
    except EgressError as e:
        return FastResult(ok=False, error=str(e))                      # NO fetch por IP directa (el caller cae al browser)
    extra = {"http_cache": http_cache} if http_cache else {}      # opt-in: GET condicional (talos.httpcache)
    if cookies:
        extra["cookies"] = cookies                                 # Config.site_cookies (opt-in)
    if max_body_bytes != MAX_BODY_BYTES:
        extra["max_body_bytes"] = max_body_bytes                   # Config.http_max_body_mb (None = sin tope)
    if not strict_decoding:
        extra["strict_decoding"] = False                           # Config.http_strict_decoding
    fetch = (make_fetcher(user_agent, proxy=proxy, **extra) if not block_private else      # guarda SSRF (opt-in)
             make_fetcher(user_agent, proxy=proxy, block_private=True, allow_hosts=allow_hosts,
                          proxy_dns=proxy_dns, **extra))
    if fetch is None:
        return None
    _client, get = fetch
    params = dict(params or {})
    vals = {"query": query, "start_url": recipe.start_url, **params}
    url = _target_url(recipe, vals)
    from urllib.parse import urlsplit
    if not url or urlsplit(url).scheme not in ("http", "https"):    # solo HTTP(S) (evita file://, etc.)
        return None
    try:
        resp = get(url, lang, timeout)                              # curl_cffi (TLS Chrome real) o httpx
    except Exception as exc:  # noqa: BLE001 — fallo de red → que el caller decida
        return FastResult(ok=False, url=url, error=f"http: {exc!s:.150}", transient=True)
    ctype = resp.headers.get("content-type", "")
    if resp.status_code >= 400 or ("html" not in ctype and "xml" not in ctype):
        transient, espera = (classify_failure(resp, waf_signatures=waf_signatures) if resp.status_code >= 400
                             else (False, None))
        return FastResult(ok=False, url=url, status=resp.status_code,
                          error=f"status={resp.status_code} content-type={ctype!r}",
                          transient=transient, retry_after_s=espera, blocked=is_brake(resp.status_code, espera))
    body = _resp_bytes(resp)
    tree = _Doc(resp.text)
    # blocked_when: una página de throttle/mantenimiento servida con 200 NO es un resultado válido. Paridad con la
    # ruta navegador (que degrada a ok=False cuando blocked_when es visible): sin este chequeo el fast-path leería
    # el 'vacío' de un mantenimiento como 'sin resultados' — desastre legal en antecedentes. Solo aplica al HTML.
    if recipe.blocked_when:
        try:
            found = _find(_Scope(None, tree), recipe.blocked_when, many=False)
            node = found[0] if found else None
            if selector_kind(recipe.blocked_when) == "xpath":
                bw_hidden = hasattr(node, "attrib") and _is_hidden_lx(node)
            else:
                bw_hidden = node is not None and _is_hidden(node)
        except Exception as _exc:  # noqa: BLE001 — RN-02: «no pude evaluar» no es «no hay bloqueo»
            logging.getLogger("talos.fastpath").warning("blocked_when no se pudo evaluar sobre el HTML estático: el resultado no se da por bueno (%s)", type(_exc).__name__)
            return FastResult(ok=False, url=url, status=resp.status_code, body=body,
                              error="blocked_when no se pudo evaluar: no se sabe si el portal bloqueó")
        if node is not None and not bw_hidden:
            return FastResult(ok=False, url=url, status=resp.status_code, body=body, blocked=True,
                              error="blocked_when visible (throttle/mantenimiento) — degradar al navegador")
    data = _extract_static(tree, recipe.fields)
    bad = pattern_violations(recipe.fields, data)
    if bad:                                          # el navegador anula ese valor (contrato); aquí se abstiene → navegador
        return FastResult(ok=False, data=data, url=url, status=resp.status_code, body=body,
                          error=f"fast-path: el valor no cumple el pattern de {bad}")
    ok = _result_ok(data, recipe.fields)
    # confirm_field: el resultado DEBE ecoar el {query} consultado (evita 'registro ajeno / vacío como éxito').
    # MISMA lógica token-completa que la ruta navegador (_echo_confirms) y el transporte; el fast-path era el único
    # que la omitía → devolvía el expediente de OTRA persona como ok=True. Solo se exige si hay query que confirmar.
    if ok and recipe.confirm_field and query:
        echoed = data.get(recipe.confirm_field)
        if echoed is None or not confirm_echo(echoed, query):
            return FastResult(ok=False, data=data, url=url, status=resp.status_code, body=body,
                              error=f"confirm_field '{recipe.confirm_field}' no ecoa la consulta")
    exchange = None
    reval = bool(getattr(resp, "revalidated", False))
    if capture_exchange and ok and not reval:               # una revalidación no es una captura fresca: sin WARC
        from .warc import exchange_from_response
        exchange = exchange_from_response(resp)
    return FastResult(ok=bool(ok), data=data, url=url, status=resp.status_code, body=body, exchange=exchange,
                      revalidated=reval, body_sha256=(getattr(resp, "body_sha256", None) if reval else None),
                      error=None if ok else "campos obligatorios sin resolver por fast-path (o lista vacía)")
