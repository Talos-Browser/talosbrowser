"""survey: recorre un sitio con el navegador y deja un «manual» (estructura, no datos) que ``explore`` puede consultar.

Un sitio sin documentación obliga al agente a aprender navegando. ``survey`` hace ese recorrido UNA vez, sin modelo
(o con uno, solo para redactar un resumen): BFS por el mismo host con topes, y por página anota la URL, los
encabezados, el menú, los formularios (campos con etiqueta, nombre, tipo, opciones, obligatorio, botón), los
encabezados de tablas, los iframes del mismo origen y los endpoints XHR/fetch que la página llamó (método, URL con los
NOMBRES de los parámetros, tipo del cuerpo y **forma** de la respuesta JSON, sin valores).

Seguridad del recorrido: solo sigue enlaces. Nunca sigue ni pulsa nada destructivo (``agent._is_destructive``), ni
``logout``/salir, ni descargas, ni lo que ``robots.txt`` prohíbe. Con ``submit_search=True`` y ``params`` envía además
los formularios de búsqueda o consulta NO destructivos (sin contraseña, sin archivos) con esos valores, para ver la
página de resultado y sus endpoints; los valores no se guardan.

Privacidad (varias cuentas en un mismo Docker): el manual guarda estructura. Ni valores de respuestas, ni cookies, ni
cabeceras, ni cuerpos de petición; los parámetros con forma de secreto se redactan; los números largos y los correos de
URLs y textos pasan a marcadores (``{n}``, ``{email}``, ``{id}``).

    manual = survey("https://sitio.example/", max_pages=20)
    manual.save("manual.json")
    prompt = manual.to_prompt(max_chars=4000)
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlsplit

from pydantic import BaseModel
from pydantic import Field as PField

from .config import Config, Headless

log = logging.getLogger("talos.survey")

_VERSION = 1
_FORMA_PROFUNDIDAD = 4          # tope de anidación de la forma de un JSON
_FORMA_CLAVES = 30              # tope de claves por objeto en la forma
_MAX_CUERPO_XHR = 512_000       # una respuesta mayor no se lee (solo se anota que existe)
_MAX_ENDPOINTS = 200

# ------------------------------------------------------------------------------------------------ redacción
# Nombre de parámetro con forma de secreto: su NOMBRE también se oculta (aunque nunca se guarde el valor).
_SECRETO_RE = re.compile(r"(token|session|sess(?!ion)|sid$|passw|pwd|clave|secret|secreto|sig$|signature|firma|auth|jwt|"
                         r"csrf|xsrf|otp|nonce|bearer|cookie|credential|api[_-]?key|(^|[_-])key($|[_-])|^code$|^pin$)",
                         re.I)
_CORREO_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_NUM_LARGO_RE = re.compile(r"\d{4,}")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_HEX_RE = re.compile(r"^[0-9a-f]{12,}$", re.I)
_OPACO_RE = re.compile(r"^(?=.*\d)(?=.*[A-Za-z])[A-Za-z0-9_\-]{20,}$")       # token largo mezclado
_VALOR_CORTO_RE = re.compile(r"^[A-Za-z_\-]{1,24}$")                          # valor de query que es estructura
# ...salvo que el parámetro nombre a la persona o a la cuenta: ``?usuario=juan`` no es estructura.
_PERSONAL_RE = re.compile(r"(user|usuario|login|nombre|name|nick|alias|correo|e-?mail|mail|cuenta|account|owner|"
                          r"titular|cliente|customer|persona|perfil|profile|cedula|documento|^doc$|dni|nit|rut|curp|"
                          r"telefono|phone|celular|movil|direccion|address)", re.I)

_DESCARGA_EXT = (".pdf", ".zip", ".rar", ".7z", ".gz", ".tar", ".xls", ".xlsx", ".xlsm", ".csv", ".doc", ".docx", ".ppt",
                 ".pptx", ".exe", ".msi", ".dmg", ".apk", ".iso", ".mp3", ".mp4", ".avi", ".mov", ".jpg", ".jpeg", ".png",
                 ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".json", ".xml", ".rss", ".txt")
_SALIR_RE = re.compile(r"\b(?:log\s*-?out|sign\s*-?out|signoff|salir|cerrar\s+(?:la\s+)?sesion|desconectar(?:se)?|"
                       r"terminar\s+sesion|finalizar\s+sesion)\b|logout|signout|cerrarsesion", re.I)
def _es_salir(s: str) -> bool:
    from .agent import _norm as n
    return bool(_SALIR_RE.search(n(s)))


_DESCARGA_TXT_RE = re.compile(r"descarg|bajar|download|exportar|\bexport\b", re.I)
_BUSQUEDA_RE = re.compile(r"busc|consult|search|query|filtr|verific|find|buscar|lookup|listar|ver\b|mostrar", re.I)


def _texto(s: Any, tope: int = 90) -> str:
    """Texto visible sin datos sueltos: espacios colapsados, correos y números de 4+ cifras a marcadores."""
    t = re.sub(r"\s+", " ", str(s or "")).strip()
    t = _CORREO_RE.sub("{email}", t)
    t = _NUM_LARGO_RE.sub("{n}", t)
    return t[:tope]


# Un saludo o «ficha de» suele llevar el nombre de la cuenta: el encabezado entero se descarta (un nombre suelto en
# otro texto no se puede reconocer: para ocultarlo, ``survey(..., ocultar=[...])``).
_SALUDO_RE = re.compile(r"^\s*(?:hola|bienvenid[oa]s?|buen[oa]s\s+(?:dias|tardes|noches)|saludos|hello|hi|welcome|"
                        r"sr\.?|sra\.?|senor(?:a)?|usuario|titular|perfil\s+de|cuenta\s+de|sesion\s+de|ficha\s+de)\b", re.I)


def _encabezado(s: Any, tope: int = 80) -> str:
    from .agent import _norm as n
    return "" if _SALUDO_RE.search(n(str(s or ""))) else _texto(s, tope)


def _nombre_param(nombre: str) -> str:
    return "<secreto>" if _SECRETO_RE.search(nombre or "") else _texto(nombre, 40)


def _segmento(seg: str) -> str:
    if not seg:
        return seg
    if seg.isdigit() or _UUID_RE.match(seg) or _HEX_RE.match(seg):
        return "{id}"
    if _OPACO_RE.match(seg):
        return "{token}"
    if _CORREO_RE.search(seg):
        return "{email}"
    return _NUM_LARGO_RE.sub("{n}", seg)


def _plantilla_ruta(path: str) -> str:
    return "/".join(_segmento(p) for p in path.split("/"))


def _plantilla_query(query: str, *, claves: bool = False, sin_valores: bool = False) -> str:
    """Query sin valores: ``a=1&b=x`` -> ``a={a}&b=x`` (un valor alfabético corto es estructura y se conserva; lo
    demás pasa a ``{nombre}``). Con ``claves=True`` solo los nombres (para endpoints)."""
    partes = []
    for k, v in parse_qsl(query, keep_blank_values=True):
        nombre = _nombre_param(k)
        if claves:
            partes.append(nombre)
        elif nombre == "<secreto>":
            partes.append("<secreto>={secreto}")
        elif v and not sin_valores and _VALOR_CORTO_RE.match(v) and not _PERSONAL_RE.search(k):
            partes.append(f"{nombre}={v}")
        else:
            partes.append(f"{nombre}={{{nombre}}}")
    return "&".join(partes)


def _plantilla_url(url: str, *, origen: Optional[str] = None, claves: bool = False, sin_valores: bool = False) -> str:
    """URL del sitio como plantilla. Del mismo origen: solo ruta y query (``/a/{id}?doc={doc}``); de otro: con host."""
    u = urlsplit(url)
    ruta = _plantilla_ruta(u.path) or "/"
    q = _plantilla_query(u.query, claves=claves, sin_valores=sin_valores)
    base = ruta + (("?" + q) if q else "")
    if origen and f"{u.scheme}://{u.netloc}".lower() == origen.lower():
        return base
    return f"{u.scheme}://{u.netloc}{base}"


def _forma(v: Any, nivel: int = 0) -> Any:
    """Forma de un JSON SIN valores: tipos en lugar de datos, claves anidadas con tope."""
    if isinstance(v, dict):
        if nivel >= _FORMA_PROFUNDIDAD:
            return "object"
        out: Dict[str, Any] = {}
        for i, (k, sub) in enumerate(v.items()):
            if i >= _FORMA_CLAVES:
                out["…"] = f"+{len(v) - _FORMA_CLAVES} claves"
                break
            out[_texto(k, 40)] = _forma(sub, nivel + 1)
        return out
    if isinstance(v, list):
        if not v:
            return []
        return [_forma(v[0], nivel + 1)] if nivel < _FORMA_PROFUNDIDAD else ["…"]
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, (int, float)):
        return "number"
    if v is None:
        return "null"
    return "string"


def _forma_texto(f: Any) -> str:
    return json.dumps(f, ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------------------------------------------------------------ el manual
@dataclass
class FieldInfo:
    name: str = ""
    id: str = ""
    type: str = "text"
    label: str = ""
    placeholder: str = ""
    required: bool = False
    options: List[str] = field(default_factory=list)


@dataclass
class FormInfo:
    id: str = ""
    name: str = ""
    action: str = ""
    method: str = "get"
    formless: bool = False          # controles sueltos (sin <form>) que un script envía
    fields: List[FieldInfo] = field(default_factory=list)
    buttons: List[str] = field(default_factory=list)


@dataclass
class PageInfo:
    url: str = ""
    title: str = ""
    depth: int = 0
    via: str = "enlace"             # inicio | enlace | iframe | busqueda
    status: Optional[int] = None
    headings: List[str] = field(default_factory=list)
    nav: List[Dict[str, str]] = field(default_factory=list)        # [{"texto", "url"}]
    forms: List[FormInfo] = field(default_factory=list)
    tables: List[List[str]] = field(default_factory=list)          # encabezados de cada tabla
    iframes: List[str] = field(default_factory=list)
    desde: str = ""                 # página que la enlazó (o desde cuyo formulario se envió)
    consulta_probada: bool = False  # se envió su formulario de consulta (el resultado llegó por XHR, sin otra página)


@dataclass
class Endpoint:
    method: str = "GET"
    url: str = ""                   # plantilla; el query lleva solo nombres
    query_params: List[str] = field(default_factory=list)
    body_type: str = ""             # "" | json | form | multipart | text
    body_keys: List[str] = field(default_factory=list)
    response_type: str = ""         # json | html | xml | text | otro
    shape: Any = None               # forma del JSON (sin valores)
    status: Optional[int] = None
    pages: List[str] = field(default_factory=list)


@dataclass
class SiteManual:
    origin: str = ""
    start_url: str = ""
    pages: List[PageInfo] = field(default_factory=list)
    endpoints: List[Endpoint] = field(default_factory=list)
    skipped: List[Dict[str, str]] = field(default_factory=list)    # [{"url", "motivo"}]
    truncated: bool = False         # se alcanzó max_pages / max_depth con enlaces pendientes
    summary: Optional[Dict[str, Any]] = None                       # solo con ``model``
    usage: Optional[Dict[str, int]] = None                         # tokens del resumen
    version: int = _VERSION

    # --- persistencia
    def to_dict(self) -> dict:
        return asdict(self)

    def to_json(self, indent: Optional[int] = 1) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_dict(cls, d: dict) -> "SiteManual":
        def forms(lst):
            return [FormInfo(**{**f, "fields": [FieldInfo(**x) for x in f.get("fields", [])]}) for f in lst]
        pages = [PageInfo(**{**p, "forms": forms(p.get("forms", []))}) for p in d.get("pages", [])]
        eps = [Endpoint(**e) for e in d.get("endpoints", [])]
        return cls(**{**d, "pages": pages, "endpoints": eps})

    @classmethod
    def from_json(cls, text: str) -> "SiteManual":
        return cls.from_dict(json.loads(text))

    def save(self, path: "str | os.PathLike") -> None:
        from pathlib import Path
        Path(path).write_bytes(self.to_json().encode("utf-8"))

    @classmethod
    def load(cls, path: "str | os.PathLike") -> "SiteManual":
        from pathlib import Path
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    # --- para el prompt
    def url_de(self, ruta: str) -> Optional[str]:
        """URL real (origen + ruta) de una página del manual por su plantilla, o ``None`` si lleva marcadores."""
        if not ruta or "{" in ruta or "<" in ruta:
            return None
        if ruta.startswith(("http://", "https://")):
            return ruta
        return self.origin.rstrip("/") + (ruta if ruta.startswith("/") else "/" + ruta)

    def to_prompt(self, max_chars: int = 4000) -> str:
        """Texto compacto del manual para un prompt. Se degrada por niveles (sin tablas ni encabezados, sin
        resumen…) hasta caber en ``max_chars``; si aun así no cabe, se recorta con una marca."""
        for nivel in (3, 2, 1, 0):
            txt = self._prompt(nivel)
            if len(txt) <= max_chars:
                return txt
        return txt[:max(0, max_chars - 24)].rstrip() + "\n…(manual recortado)"

    def _prompt(self, nivel: int) -> str:
        L = [f"MAPA DEL SITIO ({self.origin}; {len(self.pages)} páginas, {len(self.endpoints)} endpoints"
             f"{', recorrido parcial' if self.truncated else ''})"]
        if self.summary and nivel >= 2:
            s = self.summary
            L.append("RESUMEN: " + _texto(s.get("que_hace", ""), 300))
            for e in (s.get("secciones") or [])[:12]:
                L.append(f"  · {_texto(e.get('ruta', ''), 60)}: {_texto(e.get('para_que', ''), 120)}")
        inicio = self.pages[0] if self.pages else None
        if inicio and inicio.nav:
            L.append("MENÚ: " + "; ".join(f"{n['texto']} -> {n['url']}" for n in inicio.nav[:30]))
        L.append("PÁGINAS:")
        for p in self.pages:
            cab = f"- {p.url}"
            if p.title:
                cab += f" «{p.title}»"
            if p.via not in ("enlace", "inicio"):
                cab += f" [{p.via}]"
            if p.consulta_probada:
                cab += " (consulta probada: el resultado llega sin cambiar de página)"
            L.append(cab)
            if nivel >= 3 and p.headings:
                L.append("    títulos: " + " | ".join(p.headings[:6]))
            for f in p.forms:
                campos = []
                for c in f.fields:
                    et = c.label or c.placeholder or c.name or c.id
                    t = f"{et} ({c.name or c.id}, {c.type}{', obligatorio' if c.required else ''}"
                    if c.options:
                        t += ", opciones: " + "/".join(c.options[:8])
                    campos.append(t + ")")
                destino = "sin <form>" if f.formless else f"{f.method.upper()} {f.action or '(misma página)'}"
                L.append(f"    formulario {destino}: " + "; ".join(campos)
                         + (f" -> botón «{'», «'.join(f.buttons[:3])}»" if f.buttons else ""))
            if nivel >= 3 and p.tables:
                L.append("    tablas: " + " || ".join(" | ".join(t[:6]) for t in p.tables[:3]))
            if p.iframes and nivel >= 1:
                L.append("    iframes: " + ", ".join(p.iframes[:3]))
        if self.endpoints:
            L.append("ENDPOINTS (XHR/fetch vistos):")
            for e in self.endpoints:
                linea = f"- {e.method} {e.url}"
                if e.body_keys:
                    linea += f" cuerpo {e.body_type}{{{','.join(e.body_keys[:8])}}}"
                linea += f" -> {e.response_type or '?'} {e.status or ''}"
                if e.shape not in (None, "", []) and nivel >= 1:
                    linea += " " + _forma_texto(e.shape)[:240]
                if e.pages:
                    linea += f" (en {e.pages[0]})"
                L.append(linea)
        if self.skipped and nivel >= 2:
            L.append("NO RECORRIDO: " + "; ".join(f"{s['url']} ({s['motivo']})" for s in self.skipped[:10]))
        return "\n".join(L)


# ------------------------------------------------------------------------------------------------ extracción en la página
_EXTRAER_JS = r"""
() => {
  const txt = (el, n) => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim().slice(0, n || 90);
  const css = el => {
    if (el.id) return '#' + CSS.escape(el.id);
    if (el.name) return el.tagName.toLowerCase() + '[name="' + el.name.replace(/"/g, '\\"') + '"]';
    const hijos = [...el.parentElement.children]; const i = hijos.indexOf(el) + 1;
    return (el.parentElement === document.body ? 'body' : css(el.parentElement)) + ' > ' + el.tagName.toLowerCase()
      + ':nth-child(' + i + ')';
  };
  const etiqueta = i => {
    if (i.labels && i.labels[0]) return txt(i.labels[0], 60);
    const a = i.getAttribute('aria-label'); if (a) return a.slice(0, 60);
    if (i.id) { const l = document.querySelector('label[for="' + i.id.replace(/"/g, '\\"') + '"]'); if (l) return txt(l, 60); }
    return '';
  };
  const campo = i => ({
    tag: i.tagName.toLowerCase(), name: i.name || '', id: i.id || '',
    type: i.tagName === 'SELECT' ? 'select' : (i.tagName === 'TEXTAREA' ? 'textarea' : (i.type || 'text')),
    label: etiqueta(i), placeholder: i.placeholder || '', required: !!i.required,
    options: i.tagName === 'SELECT' ? [...i.options].slice(0, 25).map(o => txt(o, 40)).filter(t => t) : [],
    sel: css(i)
  });
  const boton = b => ({texto: txt(b, 40) || b.value || '', type: b.type || '', sel: css(b)});
  const controles = ctx => [...ctx.querySelectorAll('input,select,textarea')]
    .filter(i => !['hidden', 'submit', 'button', 'image', 'reset'].includes(i.type));
  const forms = [...document.forms].map(f => ({
    id: f.id || '', name: f.getAttribute('name') || '', action: f.action || '', method: (f.method || 'get').toLowerCase(),
    formless: false, fields: controles(f).map(campo),
    buttons: [...f.querySelectorAll('button,input[type=submit],input[type=button]')].map(boton),
    sel: css(f)
  }));
  const sueltos = controles(document).filter(i => !i.form).map(campo);
  if (sueltos.length) {
    forms.push({id: '', name: '', action: '', method: 'get', formless: true, fields: sueltos, sel: '',
      buttons: [...document.querySelectorAll('button,input[type=button],input[type=submit]')].filter(b => !b.form)
        .map(boton)});
  }
  const navs = [...document.querySelectorAll('nav a[href],header a[href],[role=navigation] a[href],aside a[href],.menu a[href],.nav a[href],.navbar a[href]')];
  const enlaces = [...document.querySelectorAll('a[href]')].map(a => ({
    texto: txt(a, 60), href: a.href, descarga: a.hasAttribute('download'), rel: a.rel || '',
    nav: navs.includes(a)}));
  return {
    title: document.title || '',
    headings: [...document.querySelectorAll('h1,h2,h3')].slice(0, 12).map(h => txt(h, 80)).filter(t => t),
    forms, enlaces,
    tablas: [...document.querySelectorAll('table')].slice(0, 6).map(t =>
      [...(t.querySelectorAll('thead th, tr:first-child th'))].slice(0, 10).map(h => txt(h, 40)).filter(x => x))
      .filter(h => h.length),
    iframes: [...document.querySelectorAll('iframe[src]')].map(f => f.src).slice(0, 8),
    ctype: document.contentType || ''
  };
}
"""


class _TapEndpoints:
    """Observa las respuestas XHR/fetch de la página. Solo guarda REFERENCIAS en el handler; los cuerpos se leen en
    :meth:`cosechar` (hilo principal, con la página quieta), igual que ``transport.XhrTap``."""

    def __init__(self, origen: str):
        self.origen = origen
        self.contexto = ""
        self._resp: List[tuple] = []

    def instalar(self, page) -> None:
        page.on("response", self._on)

    def _on(self, response) -> None:
        try:
            req = response.request
            if req.resource_type not in ("xhr", "fetch") or len(self._resp) >= 80:
                return
            self._resp.append((self.contexto, response))
        except Exception:  # noqa: BLE001 — nunca romper la página desde el handler
            pass

    def esperar(self, page, max_ms: int = 2000) -> None:
        """Tras pulsar un botón: espera a que llegue alguna respuesta XHR/fetch (un script puede demorarla), hasta
        ``max_ms``; con la primera, un respiro más para las que vengan detrás."""
        t = 0
        while not self._resp and t < max_ms:
            page.wait_for_timeout(100)
            t += 100
        if self._resp:
            page.wait_for_timeout(250)

    def cosechar(self) -> List[Endpoint]:
        out: List[Endpoint] = []
        pend, self._resp = self._resp, []
        for ctx, r in pend:
            try:
                req = r.request
                u = urlsplit(r.url)
                ctype = ((r.headers or {}).get("content-type") or "").lower()
                ep = Endpoint(method=(req.method or "GET").upper(),
                              url=_plantilla_url(r.url, origen=self.origen, claves=True),
                              query_params=[_nombre_param(k) for k, _ in parse_qsl(u.query, keep_blank_values=True)],
                              status=r.status, pages=[ctx])
                ep.body_type, ep.body_keys = _cuerpo_peticion(req)
                if "json" in ctype:
                    ep.response_type = "json"
                    try:
                        if int((r.headers or {}).get("content-length") or 0) <= _MAX_CUERPO_XHR:
                            ep.shape = _forma(json.loads(r.text()))
                    except Exception:  # noqa: BLE001 — cuerpo no disponible o JSON roto: queda sin forma
                        pass
                elif "html" in ctype:
                    ep.response_type = "html"
                elif "xml" in ctype:
                    ep.response_type = "xml"
                elif ctype.startswith("text/"):
                    ep.response_type = "text"
                else:
                    ep.response_type = "otro"
                out.append(ep)
            except Exception:  # noqa: BLE001
                continue
        return out


def _cuerpo_peticion(req) -> tuple:
    """Tipo y CLAVES del cuerpo de una petición (nunca los valores)."""
    try:
        cuerpo = req.post_data
    except Exception:  # noqa: BLE001
        cuerpo = None
    if not cuerpo:
        return "", []
    ct = ((req.headers or {}).get("content-type") or "").lower()
    if "json" in ct:
        try:
            d = json.loads(cuerpo)
            if isinstance(d, dict):
                return "json", [_nombre_param(k) for k in list(d)[:_FORMA_CLAVES]]
            return "json", []
        except ValueError:
            return "json", []
    if "x-www-form-urlencoded" in ct:
        return "form", [_nombre_param(k) for k, _ in parse_qsl(cuerpo, keep_blank_values=True)][:_FORMA_CLAVES]
    if "multipart" in ct:
        return "multipart", []
    return "text", []


def _fusionar(manual: SiteManual, nuevos: List[Endpoint]) -> None:
    """Agrega endpoints deduplicando por (método, URL plantilla); acumula las páginas donde salieron."""
    for e in nuevos:
        for x in manual.endpoints:
            if x.method == e.method and x.url == e.url:
                for p in e.pages:
                    if p not in x.pages:
                        x.pages.append(p)
                if x.shape in (None, "") and e.shape:
                    x.shape = e.shape
                break
        else:
            if len(manual.endpoints) < _MAX_ENDPOINTS:
                manual.endpoints.append(e)


# ------------------------------------------------------------------------------------------------ reglas de seguimiento
def _motivo_no_seguir(texto: str, href: str, descarga: bool) -> Optional[str]:
    from .agent import _is_destructive
    u = urlsplit(href)
    if u.scheme not in ("http", "https"):
        return "esquema"
    if descarga or u.path.lower().endswith(_DESCARGA_EXT) or _DESCARGA_TXT_RE.search(texto or ""):
        return "descarga"
    if _es_salir(f"{texto} {u.path} {u.query}"):
        return "salir"
    if _is_destructive(texto) or _is_destructive(u.path.replace("/", " ").replace("_", " ").replace("-", " ")) \
            or _is_destructive(" ".join(f"{k} {v}".replace("_", " ") for k, v in parse_qsl(u.query))):
        return "destructivo"
    return None


def _clave_pagina(url: str) -> str:
    """Identidad de una página para no repetirla: plantilla de ruta + nombres de query (+ valores alfabéticos)."""
    u = urlsplit(url)
    return (_plantilla_ruta(u.path.rstrip("/") or "/") + "?" + _plantilla_query(u.query)).lower()


def _form_destructivo(f: dict) -> bool:
    from .agent import _is_destructive
    textos = [f.get("id", ""), f.get("name", ""), urlsplit(f.get("action") or "").path.replace("/", " ")]
    textos += [b.get("texto", "") for b in f.get("buttons", [])]
    textos += [c.get("label", "") for c in f.get("fields", [])]
    return any(_is_destructive(str(t).replace("_", " ").replace("-", " ")) for t in textos if t) \
        or any(_es_salir(str(t)) for t in textos)


def _es_busqueda(f: dict) -> bool:
    """Formulario de búsqueda/consulta enviable: no destructivo, sin contraseña ni archivos, con algo que rellenar; un
    POST solo si su aspecto (id, acción, botón, etiquetas) dice que consulta."""
    if _form_destructivo(f) or not f.get("fields"):
        return False
    if any(c.get("type") in ("password", "file") for c in f["fields"]):
        return False
    if f.get("method") == "post" and not f.get("formless"):
        pistas = " ".join([f.get("id", ""), f.get("name", ""), f.get("action", "")]
                          + [b.get("texto", "") for b in f.get("buttons", [])])
        if not _BUSQUEDA_RE.search(pistas):
            return False
    return bool(f.get("buttons"))


def _norm(s: str) -> str:
    from .agent import _norm as n
    return re.sub(r"[^a-z0-9]+", "", n(s))


def _asignar(f: dict, params: dict) -> Dict[int, str]:
    """Qué parámetro va en qué campo del formulario: primero por nombre/etiqueta/id IGUALES; después contenidos entre
    sí, si lo contenido tiene al menos 3 letras (``id`` no es ``video``); si hay UN parámetro y UN campo de texto, ese.
    Devuelve {índice de campo: valor}."""
    asign: Dict[int, str] = {}
    usados = set()
    campos = [(i, [_norm(c.get(k, "")) for k in ("name", "id", "label", "placeholder")])
              for i, c in enumerate(f["fields"]) if c["type"] not in ("checkbox", "radio", "select")]
    for exacto in (True, False):
        for i, claves in campos:
            if i in asign:
                continue
            for k, v in params.items():
                kn = _norm(k)
                if kn and k not in usados and any(x and (x == kn if exacto else min(len(x), len(kn)) >= 3
                                                             and (kn in x or x in kn)) for x in claves):
                    asign[i] = str(v)
                    usados.add(k)
                    break
    if not asign and len(params) == 1:
        textos = [i for i, c in enumerate(f["fields"]) if c["type"] in ("text", "search", "number", "tel", "email", "")]
        if len(textos) == 1:
            asign[textos[0]] = str(next(iter(params.values())))
    return asign


# ------------------------------------------------------------------------------------------------ el recorrido
def _info_pagina(datos: dict, url: str, depth: int, via: str, desde: str, status: Optional[int], origen: str) -> PageInfo:
    def forma(f):
        return FormInfo(
            id=_texto(f["id"], 40), name=_texto(f["name"], 40),
            action=(_plantilla_url(f["action"], origen=origen) if f["action"] else ""), method=f["method"],
            formless=bool(f["formless"]),
            fields=[FieldInfo(name=_nombre_param(c["name"]), id=_texto(c["id"], 40), type=c["type"],
                              label=_texto(c["label"], 60), placeholder=_texto(c["placeholder"], 60),
                              required=bool(c["required"]), options=[_texto(o, 40) for o in c["options"]])
                    for c in f["fields"]],
            buttons=[_texto(b["texto"], 40) for b in f["buttons"] if b["texto"]])
    nav, vistos = [], set()
    for e in datos["enlaces"]:
        if e["nav"] and e["href"] not in vistos and urlsplit(e["href"]).scheme in ("http", "https"):
            vistos.add(e["href"])
            nav.append({"texto": _texto(e["texto"], 40),
                        "url": _plantilla_url(e["href"].split("#")[0], origen=origen)})
    return PageInfo(
        url=_plantilla_url(url, origen=origen), title=_encabezado(datos["title"], 90), depth=depth, via=via, status=status,
        headings=[t for t in (_encabezado(h) for h in datos["headings"]) if t], nav=nav[:40], forms=[forma(f) for f in datos["forms"]],
        tables=[[_texto(h, 40) for h in t] for t in datos["tablas"]],
        iframes=[_plantilla_url(i, origen=origen) for i in datos["iframes"]
                 if urlsplit(i).netloc.lower() == urlsplit(url).netloc.lower()],
        desde=_plantilla_url(desde, origen=origen) if desde else "")


class _Resumen(BaseModel):
    que_hace: str = PField(description="Qué hace el sitio, en una o dos frases, solo con lo que muestra el mapa.")
    secciones: List[dict] = PField(default_factory=list,
                                   description="Una por sección: {'ruta': ..., 'para_que': ...}.")
    formularios: List[dict] = PField(default_factory=list,
                                     description="Una por formulario: {'donde': ruta, 'consulta': qué consulta}.")
    endpoints: List[dict] = PField(default_factory=list,
                                   description="Uno por endpoint: {'endpoint': 'MÉTODO url', 'devuelve': qué trae}.")


def _resumir(manual: SiteManual, model) -> None:
    """Un resumen corto escrito por el modelo, SOLO a partir del propio manual (estructura, sin datos)."""
    hay_uso = hasattr(model, "usage_log")
    n0 = len(getattr(model, "usage_log", []) or [])
    instruccion = ("Eres documentalista de sitios web. Con el MAPA DEL SITIO, escribe un resumen breve: qué hace el "
                   "sitio, para qué sirve cada sección, qué consulta cada formulario y qué devuelve cada endpoint. "
                   "Usa solo lo que está en el mapa; si algo no se sabe, no lo inventes.")
    r = model.extract(manual.to_prompt(max_chars=6000), _Resumen, instruccion)
    manual.summary = {"que_hace": _texto(r.que_hace, 400),
                      "secciones": [{k: _texto(v, 160) for k, v in e.items()} for e in r.secciones[:20]],
                      "formularios": [{k: _texto(v, 160) for k, v in e.items()} for e in r.formularios[:20]],
                      "endpoints": [{k: _texto(v, 160) for k, v in e.items()} for e in r.endpoints[:30]]}
    log_ = (getattr(model, "usage_log", []) or [])[n0:]
    if hay_uso:
        manual.usage = {"llamadas": len(log_) or 1,
                        "prompt_tokens": sum(int(x.get("prompt_tokens", 0) or 0) for x in log_),
                        "completion_tokens": sum(int(x.get("completion_tokens", 0) or 0) for x in log_)}
    else:                  # un modelo que no cuenta tokens: se dice que no se sabe, no que fueron 0
        manual.usage = {"llamadas": 1, "prompt_tokens": None, "completion_tokens": None}


def survey(url: str, *, config: Optional[Config] = None, identity: str = "default", max_pages: int = 30,
           max_depth: int = 2, params: Optional[dict] = None, submit_search: bool = False, model=None,
           respect_robots: bool = True, ocultar: Optional[List[str]] = None) -> SiteManual:
    """Recorre ``url`` (mismo host) con el navegador de Talos y devuelve un :class:`SiteManual`.

    - BFS por enlaces hasta ``max_pages`` páginas y ``max_depth`` saltos; una página por «plantilla» de URL
      (``/ficha/1`` y ``/ficha/2`` son la misma).
    - Nunca sigue enlaces destructivos, de salida de sesión, descargas ni rutas que ``robots.txt`` prohíba
      (``respect_robots=False`` lo omite; queda a criterio de quien lo use). Va por el perfil de ``identity`` y con el
      ritmo de ``config`` (``min_delay_ms``/``max_delay_ms``).
    - ``submit_search=True`` + ``params``: además envía los formularios de búsqueda no destructivos con esos valores
      (los valores no se guardan; el manual solo trae la página de resultado y los endpoints que dispara).
    - ``ocultar``: textos que no deben quedar en el manual (p. ej. el nombre de la cuenta); se sustituyen por
      ``{oculto}``. Los saludos («Hola …», «Bienvenido …») se descartan siempre.
    - ``model`` (opcional): agrega un resumen escrito por él (``SiteManual.summary``) con su uso en ``usage``.

    No lanza por una página que falle: la anota en ``skipped``."""
    from .browser import TalosBrowser
    from .throttle import make_rate_limiter
    cfg = config or Config(headless=Headless.NEW)
    sp = urlsplit(url)
    origen = f"{sp.scheme}://{sp.netloc}"
    manual = SiteManual(origin=origen, start_url=_plantilla_url(url, origen=origen))
    rate = make_rate_limiter(cfg)
    robots = None
    if respect_robots:
        from .robots import RobotsChecker
        from .runner import _guarda_ssrf
        # El egreso del Config: su proxy (sin él robots.txt salía por la IP directa) y la guarda SSRF (cada salto).
        robots = RobotsChecker(proxy=getattr(cfg, "proxy", None) or None, guard=_guarda_ssrf(cfg) or None)
    tap = _TapEndpoints(origen)
    params = dict(params or {})
    host = sp.netloc.lower()                    # el del recorrido; lo ajusta la redirección de la página de inicio
    cola: deque = deque([(url, 0, "inicio", "")])
    vistas = {_clave_pagina(url)}
    pendientes_forms: List[tuple] = []          # (índice de página, url real) de páginas con formularios a enviar

    def omitir(u: str, motivo: str) -> None:
        item = {"url": _plantilla_url(u, origen=origen), "motivo": motivo}
        if item not in manual.skipped and len(manual.skipped) < 200:
            manual.skipped.append(item)

    def permitido(u: str) -> bool:
        if robots is None:
            return True
        try:
            return bool(robots.can_fetch(u))
        except Exception:  # noqa: BLE001 — robots ilegible: la política fail-open de RobotsChecker ya decidió
            return True

    def visitar(page, u: str) -> Optional[tuple]:
        """goto + extracción. Devuelve (datos, status) o None si no es HTML o falló."""
        try:
            rate.wait(u)
        except Exception:  # noqa: BLE001
            pass
        tap.contexto = _plantilla_url(u, origen=origen)
        try:
            resp = page.goto(u, wait_until="load", timeout=int(getattr(cfg, "nav_timeout_ms", 30000) or 30000))
        except Exception as exc:  # noqa: BLE001 — descarga forzada, red, tiempo
            omitir(u, "descarga" if "Download" in str(exc) else "error de navegación")
            return None
        ctype = ((resp.headers or {}).get("content-type") or "").lower() if resp is not None else "text/html"
        if resp is not None and "html" not in ctype:
            omitir(u, "no es HTML")
            return None
        try:
            page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        try:
            return page.evaluate(_EXTRAER_JS), (resp.status if resp is not None else None)
        except Exception:  # noqa: BLE001
            omitir(u, "error al leer la página")
            return None

    with TalosBrowser(cfg) as browser:
        with browser.context(identity=identity) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            tap.instalar(page)
            while cola and len(manual.pages) < max_pages:
                u, depth, via, desde = cola.popleft()
                if not permitido(u):
                    omitir(u, "robots.txt")
                    continue
                r = visitar(page, u)
                if r is None:
                    continue
                datos, status = r
                final = page.url
                if via == "inicio":
                    host = urlsplit(final).netloc.lower()     # la redirección del inicio (http→https, www) fija el host
                elif urlsplit(final).netloc.lower() != host:
                    omitir(final, "otro host")                # un enlace del sitio que redirige fuera: ni se anota ni se sigue
                    continue
                info = _info_pagina(datos, final, depth, via, desde, status, origen)
                manual.pages.append(info)
                _fusionar(manual, tap.cosechar())
                if submit_search and params and any(_es_busqueda(f) for f in datos["forms"]):
                    pendientes_forms.append((len(manual.pages) - 1, final, datos["forms"]))
                # iframes del mismo origen: se visitan como páginas (misma profundidad)
                for fr in datos["iframes"]:
                    if urlsplit(fr).netloc.lower() == host and _clave_pagina(fr) not in vistas:
                        vistas.add(_clave_pagina(fr))
                        cola.appendleft((fr, depth, "iframe", final))
                # enlaces: primero los del menú
                if depth < max_depth:
                    for e in sorted(datos["enlaces"], key=lambda x: not x["nav"]):
                        h = e["href"].split("#")[0]
                        if not h or urlsplit(h).netloc.lower() != host:
                            continue
                        motivo = _motivo_no_seguir(e["texto"], h, e["descarga"])
                        if motivo:
                            omitir(h, motivo)
                            continue
                        k = _clave_pagina(h)
                        if k in vistas:
                            continue
                        if not permitido(h):
                            omitir(h, "robots.txt")
                            vistas.add(k)
                            continue
                        vistas.add(k)
                        cola.append((h, depth + 1, "enlace", final))
                elif any(_clave_pagina(e["href"]) not in vistas and urlsplit(e["href"]).netloc.lower()
                         == host and not _motivo_no_seguir(e["texto"], e["href"], e["descarga"])
                         for e in datos["enlaces"]):
                    manual.truncated = True
            if cola:
                manual.truncated = True
            # --- envío de formularios de búsqueda (opt-in)
            for _idx, purl, formas in pendientes_forms:
                if len(manual.pages) >= max_pages:
                    manual.truncated = True
                    break
                for fo in formas:
                    if not _es_busqueda(fo) or urlsplit(fo.get("action") or "").netloc.lower() not in ("", host):
                        continue                      # un formulario que envía a OTRO host no recibe los params
                    asign = _asignar(fo, params)
                    if not asign:
                        continue
                    _enviar(page, purl, fo, asign, manual, tap, origen, visitar, robots)
                    if len(manual.pages) >= max_pages:
                        break
    _purgar(manual, params, ocultar)
    if model is not None:
        try:
            _resumir(manual, model)
        except Exception as exc:  # noqa: BLE001 — el resumen es un extra; el mapa no se pierde
            log.debug("el modelo no pudo resumir el manual (%s)", type(exc).__name__)
    return manual


def _enviar(page, purl: str, fo: dict, asign: Dict[int, str], manual: SiteManual, tap: _TapEndpoints, origen: str,
            visitar, robots) -> None:
    """Rellena y envía UN formulario de búsqueda; anota la página de resultado y los endpoints que dispara."""
    r = visitar(page, purl)
    if r is None:
        return
    # el botón: el primero que no sea destructivo (y, si hay varios, el que suena a consulta)
    from .agent import _is_destructive
    botones = [b for b in fo["buttons"] if not _is_destructive(b["texto"] or "") and not _es_salir(b["texto"] or "")]
    if not botones:
        return
    pref = [b for b in botones if _BUSQUEDA_RE.search(b["texto"] or "")]
    boton = (pref or botones)[0]
    if fo.get("formless") and not pref and len(botones) != 1:
        return
    antes = page.url
    ctx_nombre = _plantilla_url(purl, origen=origen)
    tap.contexto = ctx_nombre + " → resultado"
    try:
        for i, v in asign.items():
            page.fill(fo["fields"][i]["sel"], v, timeout=3000)
        with page.expect_navigation(timeout=4000, wait_until="load") if not fo.get("formless") else _nada():
            page.click(boton["sel"], timeout=3000)
    except Exception as exc:  # noqa: BLE001 — sin navegación (XHR) o botón inservible: se mira igual
        log.debug("envío de formulario sin navegación (%s)", type(exc).__name__)
    try:
        tap.esperar(page)
        page.wait_for_load_state("networkidle", timeout=3000)
        datos = page.evaluate(_EXTRAER_JS)
    except Exception:  # noqa: BLE001
        return
    final = page.url
    if robots is not None and final != antes:
        try:
            if not robots.can_fetch(final):
                return
        except Exception:  # noqa: BLE001
            pass
    info = _info_pagina(datos, final, 1, "busqueda", purl, 200, origen)
    info.url = _plantilla_url(final, origen=origen, sin_valores=True)       # lo escrito en los campos no queda en la URL
    origen_pag = next((p for p in manual.pages if p.url == ctx_nombre), None)
    if origen_pag is not None:
        origen_pag.consulta_probada = True
    if final.split("#")[0] != antes.split("#")[0]:       # si no hubo navegación, el resultado es la misma página
        manual.pages.append(info)
    _fusionar(manual, tap.cosechar())


def _purgar(manual: SiteManual, params: dict, ocultar=None) -> None:
    """Última red: si algún valor de ``params`` (lo escrito en los formularios) quedó en cualquier texto del manual,
    se sustituye por ``{nombre}``. Recorre el manual entero."""
    valores = sorted([(str(v), k) for k, v in (params or {}).items() if v is not None and len(str(v)) >= 2]
                     + [(str(o), "oculto") for o in (ocultar or []) if o and len(str(o)) >= 2], key=lambda x: -len(x[0]))
    if not valores:
        return

    def limpiar(x):
        if isinstance(x, str):
            for v, k in valores:
                x = re.sub(re.escape(v), "{%s}" % k, x, flags=re.I)
            return x
        if isinstance(x, list):
            return [limpiar(i) for i in x]
        if isinstance(x, dict):
            return {limpiar(k): limpiar(i) for k, i in x.items()}
        return x
    nuevo = SiteManual.from_dict(limpiar(manual.to_dict()))
    manual.__dict__.update(nuevo.__dict__)


class _nada:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
