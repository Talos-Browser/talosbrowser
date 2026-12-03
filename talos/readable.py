"""HTML-string → Markdown PURO (transversal, F1): la mitad "cualquier página → texto limpio" de ``read()``.

**CERO imports de Playwright**: es texto→texto. Por eso (1) el MISMO pipeline sirve al lado HTTP y al navegador
(paridad), (2) es testeable offline sin Chromium, y (3) el markdown es **función PURA del HTML** → como
``evidence.capture`` guarda el HTML y su sha256, cualquiera puede RE-DERIVAR el markdown desde la evidencia y
verificar el hash (algo que Firecrawl estructuralmente no ofrece: su markdown no es reproducible desde un snapshot).

Motores (licencias limpias, sin copyleft, ): **trafilatura** (Apache-2.0) para el contenido
principal; **markdownify** (MIT) para página completa; walker mínimo ``selectolax`` como respaldo si faltan.
PROHIBIDO ``html2text`` (GPLv3) y ``PyMuPDF`` (AGPL).

Determinismo: mismo HTML → mismo markdown (reglas, sin ML/LLM). La versión del motor va en la metadata
(los golden bytes se regeneran al subir de versión). NO se promete "misma URL → mismo markdown" (anuncios/nonces/
timestamps cambian); la evidencia HTML es el ancla.
"""
from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field
from typing import List, Optional
from urllib.parse import urljoin, urlsplit

# Recall guard: trafilatura está afinado a corpus de ARTÍCULOS; en portales de datos densos puede sobre-podar.
# Si devuelve casi NADA (< floor) mientras la página completa tiene texto sustancial → usar página completa.
# (Umbrales ABSOLUTOS, no un ratio: en un artículo normal el contenido principal ES una fracción de la página —
# un ratio castigaría el caso bueno; lo que queremos cazar es "extrajo un fragmento minúsculo".)
_RECALL_ABS_FLOOR = 200
_RECALL_FULL_MIN = 1000

# ``denoise`` (opt-in): poda de comentarios/relacionados DENTRO de <main> antes de una segunda pasada. El recall manda:
# solo se adopta si lo podado deja lo bastante. Las fichas «contenedor» (comments, disqus…) toleran quitar casi todo
# el texto; las «individuales» (comment, reply) solo hasta la mitad, porque en un foro cada respuesta ES el contenido.
_DENOISE_CONTENEDOR = frozenset({"comments", "commentlist", "disqus", "respond", "related", "relatedposts",
                                 "recommended", "yarpp", "alsoread", "morestories"})
_DENOISE_INDIVIDUAL = frozenset({"comment", "reply", "replies"})
_DENOISE_MIN_CONTENEDOR = 0.10
_DENOISE_PISO = 120          # un post corto legítimo queda bajo el piso general (200); aquí se pide menos
_DENOISE_MIN_INDIVIDUAL = 0.5
# Solo se podan bloques de estructura. Los resaltadores de código marcan los comentarios del código con esas mismas
# palabras (Prism ``token comment``, highlight.js ``hljs-comment``): un ``span`` o lo que esté dentro de ``pre``/``code``
# es contenido, nunca ruido.
_DENOISE_TAGS = frozenset({"div", "section", "aside", "ol", "ul", "li", "dl", "footer", "nav", "form", "details"})
# Boilerplate de página (publicidad, avisos de cookies, compartir, paginación, migas) por la clase ENTERA, y por
# etiqueta (``nav``, ``footer``, ``aside`` fuera del artículo). Es el ruido que trafilatura deja pasar en una sopa de
# ``div`` o junto a una tabla. Se adopta con el mismo recall mínimo; ``tfoot``/filas de solo enlaces, ver abajo.
_DENOISE_BOILER = frozenset({"ads", "ad", "adslot", "adbox", "advert", "advertisement", "adsense", "adbanner",
                             "sponsored", "sponsor", "cookiebanner", "cookienotice", "cookieconsent", "cookiewall",
                             "newsletter", "social", "socialshare", "sharebuttons", "share", "sharing", "breadcrumb",
                             "breadcrumbs", "pagination", "pager", "paginate", "paginator"})
_DENOISE_MIN_BOILER = 0.3
# Serie de respuestas en una sopa de ``div`` (clases opacas): ≥3 hermanos con la misma clase, cada uno con fecha
# (``<time>``/``datetime``) y poco texto, DESPUÉS de un cuerpo mayor. Si la serie es todo el contenido (un hilo), no se toca.
_DENOISE_SERIE_MIN = 3
_DENOISE_SERIE_MAX_CHARS = 600
_DENOISE_SERIE_FRACCION = 0.6      # la serie debe pesar menos que esto del texto de la página (sin boilerplate)
_DENOISE_FILA_ENLACES = 0.9        # fila de tabla cuyo texto es casi todo de enlaces («ver más», «anterior | siguiente»)


@dataclass
class MarkdownDoc:
    markdown: str
    title: Optional[str] = None
    metadata: dict = field(default_factory=dict)
    engine: str = ""            # 'trafilatura' | 'markdownify' | 'walker' | 'full_fallback'
    engine_version: str = ""


def _trafilatura():
    try:
        import warnings
        with warnings.catch_warnings():        # trafilatura importa urllib3.contrib.socks: avisa de PySocks que no usamos
            warnings.filterwarnings("ignore", message="SOCKS support in urllib3", category=Warning)
            import trafilatura
        return trafilatura
    except Exception:  # noqa: BLE001
        return None


def _markdownify():
    try:
        from markdownify import markdownify as md
        return md
    except Exception:  # noqa: BLE001
        return None


def _selectolax():
    try:                                              # Lexbor (Apache-2.0) preferido al Modest (LGPL) por higiene
        from selectolax.lexbor import LexborHTMLParser
        return LexborHTMLParser
    except Exception:  # noqa: BLE001
        try:
            from selectolax.parser import HTMLParser
            return HTMLParser
        except Exception:  # noqa: BLE001
            return None


@functools.lru_cache(maxsize=None)
def _pkg_version(name: str) -> str:   # la versión instalada no cambia en el proceso: leer los metadatos una vez (≈1 ms)
    try:
        from importlib.metadata import version
        return version(name)
    except Exception:  # noqa: BLE001
        return ""


def _engine_version(engine: str) -> str:
    if engine == "trafilatura":
        return _pkg_version("trafilatura")
    if engine in ("markdownify", "full_fallback"):
        return _pkg_version("markdownify")
    return ""


def _filter_tags(html: str, include_tags, exclude_tags) -> Optional[str]:
    """Pre-filtro DETERMINISTA del árbol (selectolax): quita ``exclude_tags`` y, si hay ``include_tags``, deja
    SOLO la unión de esos subárboles. RN-02: un filtro pedido que no se puede aplicar (sin selectolax, o un selector
    inválido) LANZA ``ValueError``; entregar la página sin filtrar dejaría pasar justo lo que se pidió excluir."""
    Parser = _selectolax()
    if Parser is None:
        raise ValueError("include_tags/exclude_tags necesitan selectolax (extra [fast]): el filtro no se puede aplicar")
    try:
        tree = Parser(html)
        if exclude_tags:
            for sel in exclude_tags:
                for node in tree.css(sel):
                    node.decompose()
        if include_tags:
            parts = []
            for sel in include_tags:
                for node in tree.css(sel):
                    parts.append(node.html or "")
            return "<html><body>" + "".join(parts) + "</body></html>"
        body = tree.css_first("body")
        return (body.html if body is not None else tree.html) or html
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"include_tags/exclude_tags: el filtro no se pudo aplicar ({type(exc).__name__})") from exc


def _selectolax_text(html: str) -> str:
    """Respaldo mínimo (sin trafilatura ni markdownify): texto plano, sin estructura markdown. Descarta
    script/style. NO es markdown rico — se marca ``engine='walker'`` para que el consumidor lo sepa."""
    Parser = _selectolax()
    if Parser is None:
        return ""
    try:
        tree = Parser(html)
        for sel in ("script", "style", "noscript", "template"):
            for n in tree.css(sel):
                n.decompose()
        node = tree.css_first("body") or tree.body or tree
        txt = node.text(separator="\n", strip=True) if node is not None else ""
        return "\n".join(line for line in (ln.strip() for ln in txt.splitlines()) if line)
    except Exception:  # noqa: BLE001
        return ""


def _denoise_tokens(node) -> set:
    import re
    at = node.attributes
    cl, idv = (at.get("class") or "").lower(), (at.get("id") or "").lower()
    # Cada clase ENTERA (sin signos): «comment-list» → «commentlist». NO se parte por guiones: un envoltorio del
    # contenido con la clase «entry-content comments-open» o «post related-enabled» no es un bloque de comentarios.
    toks = {re.sub(r"[^a-z0-9]", "", t) for t in re.split(r"\s+", f"{cl} {idv}")}
    toks.discard("")
    return toks


def _enlazado(node) -> float:
    """Fracción del texto de ``node`` que está dentro de enlaces (0 si no tiene texto)."""
    total = len((node.text(strip=True) or ""))
    if not total:
        return 0.0
    return min(1.0, sum(len(a.text(strip=True) or "") for a in node.css("a")) / total)


def _en_codigo(node) -> bool:
    p = node.parent
    while p is not None and p.tag not in ("pre", "code"):
        p = p.parent
    return p is not None


def _filas_de_enlaces(tree) -> list:
    """Filas de tabla que son solo enlaces («ver más», «anterior | siguiente») en una tabla con filas de datos."""
    out = []
    for tabla in tree.css("table"):
        filas = tabla.css("tr")
        datos = [f for f in filas if (f.text(strip=True) or "") and _enlazado(f) < 0.3]
        enl = [f for f in filas if (f.text(strip=True) or "") and _enlazado(f) >= _DENOISE_FILA_ENLACES]
        if len(datos) >= 2 and len(enl) < len(datos):
            out.extend(enl)
    return out


def _series_con_fecha(tree) -> list:
    """Grupos de ≥3 hermanos con la misma ``class``, cada uno con fecha y poco texto (respuestas en sopa de ``div``)."""
    if tree.css_first("time, [datetime]") is None:
        return []
    grupos = []
    for padre in tree.css("div, section, ul, ol"):
        hijos: dict = {}
        for h in padre.iter():
            cl = (h.attributes.get("class") or "").strip()
            if cl:
                hijos.setdefault((h.tag, cl), []).append(h)
        for miembros in hijos.values():
            if len(miembros) < _DENOISE_SERIE_MIN or _en_codigo(miembros[0]):
                continue
            if all(m.css_first("time, [datetime]") is not None and len(m.text(strip=True) or "") <= _DENOISE_SERIE_MAX_CHARS
                   for m in miembros):
                grupos.append(miembros)
    return grupos


def _denoise_html(html: str):
    """Quita del árbol los bloques de comentarios/relacionados (por tokens de ``class``/``id``, determinista) y el
    boilerplate de página (ver ``_DENOISE_BOILER``, filas de solo enlaces, series de respuestas con fecha). Devuelve
    ``(html_podado, hay_individuales, solo_boilerplate)`` o ``None`` si no hay nada que podar o no se pudo. Un bloque
    «individual» metido dentro de uno «contenedor» (``.comments > .comment``) no cuenta: se va con su contenedor."""
    Parser = _selectolax()
    if Parser is None or not html:
        return None
    try:
        tree = Parser(html)
        cand = []
        for node in tree.css("[class],[id]"):
            toks = _denoise_tokens(node)
            cont, indiv = bool(toks & _DENOISE_CONTENEDOR), bool(toks & _DENOISE_INDIVIDUAL)
            boiler = bool(toks & _DENOISE_BOILER)
            if not (cont or indiv or boiler):
                continue
            if node.tag not in _DENOISE_TAGS or node.css_first("main, article"):
                continue                                  # solo estructura; nunca el contenedor del contenido principal
            if _en_codigo(node):
                continue                                  # dentro de un bloque de código: es contenido
            cand.append((node, "cont" if cont else "indiv" if indiv else "boiler"))
        for node in tree.css("nav, footer, aside"):       # boilerplate por etiqueta
            if node.css_first("main, article") or _en_codigo(node):
                continue
            p, dentro = node.parent, False
            while p is not None:
                if p.tag in ("blockquote", "figure") or (node.tag == "aside" and p.tag in ("main", "article")):
                    dentro = True                         # cita con autoría, figura, o llamada dentro del artículo
                    break
                p = p.parent
            if not dentro:
                cand.append((node, "boiler"))
        for fila in _filas_de_enlaces(tree):
            cand.append((fila, "boiler"))
        individual = False
        for node, kind in cand:
            if kind != "indiv":
                continue
            p = node.parent
            while p is not None and not (_denoise_tokens(p) & _DENOISE_CONTENEDOR if p.attributes else False):
                p = p.parent
            individual = individual or p is None
        solo_boiler = bool(cand) and all(k == "boiler" for _n, k in cand)
        for node, _k in cand:
            try:
                node.decompose()
            except Exception:  # noqa: BLE001 — un ancestro ya decompuesto se lo llevó
                pass
        series = _series_con_fecha(tree)                  # al final: pesan contra el texto que queda
        podo_series = False
        if series:
            cuerpo = tree.body if tree.body is not None else tree
            total = len(cuerpo.text(strip=True) or "")
            for miembros in series:
                peso = sum(len(m.text(strip=True) or "") for m in miembros)
                if total and peso < _DENOISE_SERIE_FRACCION * total:
                    for m in miembros:
                        try:
                            m.decompose()
                        except Exception:  # noqa: BLE001
                            pass
                    podo_series = True
        if not cand and not podo_series:
            return None
        if podo_series:
            individual, solo_boiler = True, False
        return tree.html, individual, solo_boiler
    except Exception:  # noqa: BLE001
        return None


_ENCABEZADOS = ("h1", "h2", "h3", "h4", "h5", "h6")
_BLOQUES = _ENCABEZADOS + ("p", "div", "ul", "ol", "li", "table", "blockquote", "pre", "section", "article",
                           "header", "footer", "nav", "aside", "main", "form", "dl", "dt", "dd", "tr")
# Filtro barato antes de parsear (:func:`_hay_bloque_en_encabezado`). Sin él se parseaba la página entera una vez más
# en cada conversión (``"<h"`` está en ``<html>``/``<head>``): +35 % en una página de 378 KB.
_ETIQUETA_BLOQUE = re.compile(r"<(/?)(%s)[\s>/]" % "|".join(_BLOQUES), re.I)


def _hay_bloque_en_encabezado(html: str) -> bool:
    """¿Se abre un bloque mientras hay un encabezado abierto? Una pasada por las etiquetas (lineal: una expresión que
    buscara el cierre desde cada ``<hN>`` sería cuadrática con muchos encabezados sin cerrar). Un falso positivo
    (comentario, script) solo cuesta el parseo."""
    abierto = False
    for m in _ETIQUETA_BLOQUE.finditer(html):
        if m.group(1):
            if m.group(2).lower() in _ENCABEZADOS:
                abierto = False
        elif abierto:
            return True
        elif m.group(2).lower() in _ENCABEZADOS:
            abierto = True
    return False


def _aplanar_encabezados(html: str) -> str:
    """Un bloque dentro de un encabezado (un DOM armado por JS se serializa así) hace que markdownify pegue las
    palabras: ``<h2><h3>b</h3><h3>c</h3></h2>`` -> ``## bc`` (y con ``<div>`` en 0.13). Solo en ese caso, los
    encabezados anidados pasan a ``<span>`` y cada bloque de dentro se rodea de espacios (``## b c``). Sin bloques
    dentro de un encabezado (lo normal) devuelve ``html`` tal cual; no depende de la firma interna de markdownify (cambia entre 0.13 y 1.x)."""
    if not _hay_bloque_en_encabezado(html):
        return html
    try:
        from bs4 import BeautifulSoup, NavigableString
        sopa = BeautifulSoup(html, "html.parser")
        externos = [h for h in sopa.find_all(_ENCABEZADOS) if h.find(_BLOQUES)]
        if not externos:
            return html
        for h in externos:
            for bloque in h.find_all(_BLOQUES):
                if bloque.name in _ENCABEZADOS:
                    bloque.name = "span"
                bloque.insert_before(NavigableString(" "))
                bloque.insert_after(NavigableString(" "))
        return str(sopa)
    except Exception:  # noqa: BLE001 — sin bs4 o HTML imposible: la conversión de siempre
        return html


def _full_markdown(html: str, base_url: str, include_links: bool):
    """Página COMPLETA (Firecrawl ``onlyMainContent:false``): markdownify (MIT) o, si falta, el walker."""
    md = _markdownify()
    if md is not None:
        try:
            html = _aplanar_encabezados(html)
            kw: dict = dict(heading_style="ATX")
            if not include_links:
                kw["strip"] = ["a"]
            return (md(html, **kw).strip(), "markdownify")
        except Exception:  # noqa: BLE001
            pass
    return (_selectolax_text(html), "walker")


def to_markdown(html: str, *, base_url: str = "", main_content: bool = True, include_links: bool = True,
                include_images: bool = False, include_tags: Optional[List[str]] = None,
                exclude_tags: Optional[List[str]] = None, max_chars: int = 0,
                denoise: bool = False) -> MarkdownDoc:
    """HTML → :class:`MarkdownDoc`. ``main_content=True`` (default, análogo a Firecrawl ``onlyMainContent``) usa
    trafilatura; ``False`` convierte la página entera. ``include_tags``/``exclude_tags`` = pre-filtro determinista.
    ``max_chars>0`` recorta. ``denoise=True`` (opt-in) hace una segunda pasada sin los bloques de comentarios y
    «relacionados» de dentro de ``<main>`` y la adopta solo si no se pierde contenido (ver ``_DENOISE_*``); apagado,
    la salida es idéntica. Degrada LIMPIO (trafilatura→markdownify→walker), nunca revienta por un extra ausente."""
    html = html or ""
    meta = page_metadata(html)
    title = meta.get("title")

    if include_tags or exclude_tags:
        html = _filter_tags(html, include_tags, exclude_tags)

    def _clip(s: str) -> str:
        return s[:max_chars] if (max_chars and s) else s

    def _doc(text: str, engine: str) -> MarkdownDoc:
        return MarkdownDoc(markdown=_clip(text or ""), title=title, metadata=meta,
                           engine=engine, engine_version=_engine_version(engine))

    if not main_content:
        text, eng = _full_markdown(html, base_url, include_links)
        return _doc(text, eng)

    traf = _trafilatura()
    if traf is not None:
        try:
            main = traf.extract(html, output_format="markdown", include_formatting=True, include_tables=True,
                                include_links=include_links, include_images=include_images, favor_recall=True)
        except Exception:  # noqa: BLE001
            main = None
        if main:
            res = (main, "trafilatura")
            if len(main) < _RECALL_ABS_FLOOR:                 # sospecha de sobre-poda → comparar con la completa
                full, _feng = _full_markdown(html, base_url, include_links)
                if full and len(full) > _RECALL_FULL_MIN:
                    res = (full, "full_fallback")
            if denoise:
                res = _denoise_pass(html, res, traf, include_links, include_images, base_url)
            return _doc(res[0], res[1])

    text, eng = _full_markdown(html, base_url, include_links)  # sin trafilatura o no extrajo → página completa
    return _doc(text, eng)


def _denoise_pass(html, res, traf, include_links, include_images, base_url=""):
    """Segunda pasada: el mismo flujo (trafilatura y, si da muy poco, página completa) sobre el HTML podado;
    ``res`` es ``(texto, motor)`` de la primera. Se adopta solo si es más corto, no cae bajo el piso de la poda y
    conserva la fracción mínima del texto (más alta si la poda tocó bloques «individuales», intermedia si solo quitó
    boilerplate)."""
    podado = _denoise_html(html)
    if podado is None:
        return res
    try:
        alt = traf.extract(podado[0], output_format="markdown", include_formatting=True, include_tables=True,
                           include_links=include_links, include_images=include_images, favor_recall=True)
    except Exception:  # noqa: BLE001
        return res
    if not alt:
        return res
    motor = "trafilatura"
    if len(alt) < _RECALL_ABS_FLOOR:                      # la misma sospecha de sobre-poda que en la primera pasada
        full, _feng = _full_markdown(podado[0], base_url, include_links)
        if full and len(full) > _RECALL_FULL_MIN:
            alt, motor = full, "full_fallback"
    main = res[0]
    minimo = (_DENOISE_MIN_INDIVIDUAL if podado[1]
              else _DENOISE_MIN_BOILER if podado[2] else _DENOISE_MIN_CONTENEDOR)
    if _DENOISE_PISO <= len(alt) < len(main) and len(alt) >= minimo * len(main):
        return (alt, motor)
    return res


def harvest_links(html: str, base_url: str = "") -> List[str]:
    """Todos los ``a[href]`` absolutizados contra ``base_url``, deduplicados y ORDENADOS (determinista). Descarta
    esquemas no-http (mailto/javascript/tel/#fragmentos)."""
    Parser = _selectolax()
    if Parser is None or not html:
        return []
    out = set()
    try:
        tree = Parser(html)
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if not href or href.startswith(("#", "mailto:", "javascript:", "tel:")):
                continue
            absu = urljoin(base_url, href) if base_url else href
            if urlsplit(absu).scheme in ("http", "https"):
                out.add(absu)
    except Exception:  # noqa: BLE001
        return sorted(out)
    return sorted(out)


def page_metadata(html: str) -> dict:
    """Metadatos best-effort: title/author/date/sitename/description. Usa trafilatura si está; si no, el ``<title>``
    por selectolax. Nunca revienta (dict posiblemente parcial)."""
    meta: dict = {}
    traf = _trafilatura()
    if traf is not None and html:
        try:
            from trafilatura.metadata import extract_metadata
            m = extract_metadata(html)
            if m is not None:
                for k in ("title", "author", "date", "sitename", "description", "hostname"):
                    v = getattr(m, k, None)
                    if v:
                        meta[k] = v
        except Exception:  # noqa: BLE001
            pass
    if "title" not in meta:
        Parser = _selectolax()
        if Parser is not None and html:
            try:
                t = Parser(html).css_first("title")
                if t is not None and t.text():
                    meta["title"] = t.text(strip=True)
            except Exception:  # noqa: BLE001
                pass
    return meta
