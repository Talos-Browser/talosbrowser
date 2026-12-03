"""Recetas: el artefacto ÚNICO que producen los dos modos de autoría (grabar / explorar con IA) y que
ejecuta el runner determinista (:mod:`talos.runner`).

Una receta es **DATOS** (serializable a JSON), NO código — así se puede REANUDAR, AUTO-REPARAR y RE-AUTORAR.

Estructura
----------
:class:`Recipe` = ``params`` declarados + pasos de NAVEGACIÓN (incluida la acción ``captcha`` en medio del
flujo) + un esquema de EXTRACCIÓN (:class:`Field`, escalares/listas/grupos). Seam firme: navegar = determinista
(selector cacheado + self-heal); extraer = escalera (:mod:`talos.ladder`).

Versionado: ``format_version`` (esquema del JSON) y ``revision`` (sube cuando el runner aprende un selector —
detecta escritores concurrentes). ``structural_hash()`` resume la ESTRUCTURA (sin selectores cacheados ni
revision) para que el diario detecte si la receta cambió antes de reanudar.

RN-02: los campos son ``optional`` por defecto → dato no hallado = ``None``, NUNCA se inventa.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .errors import TalosError

# --- Acciones de navegación que entiende el runner -------------------------------------------------
# Windows: os.replace da PermissionError mientras otro proceso reemplaza o lee el mismo destino. Con 6 escritores a la
# vez y la máquina cargada, 6 reintentos (~0,4 s) no alcanzaron: se reintenta por plazo.
_REPLACE_WAIT_S = 2.0


class RecipeWarning(UserWarning):
    """La receta trae una clave que Talos no conoce (casi siempre una errata: ``stepz`` por ``steps``); se ignora."""


class RecipeError(TalosError, ValueError):
    """La receta (JSON o dict) está mal formada: falta una clave, un valor tiene otro tipo o no pasa la validación.
    Es ``ValueError`` (como siempre fueron los errores de validación de la receta) y ``TalosError``; antes salía un
    ``KeyError``/``TypeError``/``AttributeError`` crudo sin decir qué receta ni qué clave."""


# Conservan además el tipo que salía antes, como el resto de las excepciones propias: un ``except KeyError`` alrededor
# de ``from_dict`` sigue atrapándolo.
class _RecipeKeyError(RecipeError, KeyError):
    __str__ = BaseException.__str__      # el de KeyError pondría el mensaje entre comillas


class _RecipeTypeError(RecipeError, TypeError):
    pass


class _RecipeAttributeError(RecipeError, AttributeError):
    pass

GOTO = "goto"        # navegar a ``url`` (admite {start_url} y {params})
FILL = "fill"        # escribir ``value`` en un campo (value admite {query}/{params})
CLICK = "click"      # clic en un elemento
SELECT = "select"    # elegir opción de <select> (``value``; escalera value→label→índice)
PRESS = "press"      # pulsar una tecla en un elemento (``value``, p.ej. "Enter")
UPLOAD = "upload"    # subir archivo(s) a un <input type=file> (``value`` = ruta o rutas; admite {params})
PICK = "pick"        # TYPEAHEAD/combobox: teclear ``value`` → esperar opción → clic en la exacta → verificar eco
CHECK = "check"      # marcar/desmarcar un checkbox/radio según ``value`` (truthy → marcar)
DATE = "date"        # fecha: ``value`` SIEMPRE ISO yyyy-mm-dd. via auto|native (input date)|type (texto enmascarado)
WAIT = "wait"        # esperar (``wait_for``: 'networkidle'|'load'|'domcontentloaded'|selector CSS|nº ms)
CAPTCHA = "captcha"  # resolver el captcha AQUÍ (entre pasos: llenar → captcha → enviar → extraer)
EXTRACT = "extract"  # extracción INTERMEDIA del esquema en este punto (acumula; útil multi-página)
# --- control de flujo y navegador (todas opt-in: una receta sin ellas corre idéntica; ver ``Step.spec``) ---
FOREACH = "foreach"          # repite los ``spec['body']`` pasos SIGUIENTES por cada elemento de una lista
POPUP = "popup"              # un CLICK que abre pestaña/ventana nueva; los pasos siguientes corren en ella
CLOSE_POPUP = "close_popup"  # cierra el popup activo y vuelve a la página anterior
DOWNLOAD = "download"        # un CLICK que dispara una descarga; se guarda con sha256 (RunResult.downloads)

ACTIONS = frozenset({GOTO, FILL, CLICK, SELECT, PRESS, UPLOAD, PICK, CHECK, DATE, WAIT, CAPTCHA, EXTRACT,
                     FOREACH, POPUP, CLOSE_POPUP, DOWNLOAD})
# Acciones con EFECTO (envían/mutan): el guardarraíl read-only las bloquea salvo opt-in.
MUTATING_ACTIONS = frozenset({FILL, CLICK, SELECT, PRESS, UPLOAD, PICK, CHECK, DATE, POPUP, DOWNLOAD})
SPEC_ACTIONS = frozenset({FOREACH, POPUP, DOWNLOAD})   # las que llevan ``Step.spec``
FOREACH_MAX_LIMIT = 1000     # techo duro de ``spec['max']`` (el defecto es 50)
FOREACH_DEFAULT_MAX = 50
_SPEC_KEYS = {
    FOREACH: {"items", "var", "max", "body", "collect"},
    POPUP: {"timeout_ms"},
    DOWNLOAD: {"timeout_ms", "max_bytes", "dir", "accept"},
}
_IDENT = re.compile(r"^[A-Za-z_][\w\-]*$")

# Admite nombres de parámetro con '.' y '-' (p.ej. '{n.doc}'/'{n-doc}'), no solo \w — antes esos placeholders no
# casaban NI en render NI en la detección, así que el literal '{n.doc}' se escribía crudo en el formulario. Se
# excluyen a propósito los caracteres de JSON (comillas, dos-puntos) para NO capturar llaves de un cuerpo JSON, y el
# ESPACIO (un literal como 'Talla {S M}' NO es un placeholder: capturarlo rompía el paso con 'params sin resolver').
_TEMPLATE = re.compile(r"\{([\w.\-]+)\}")


def render_template(text: Optional[str], values: dict) -> Optional[str]:
    """Sustituye ``{clave}`` por ``values['clave']``. ``None`` → ``None``. Una clave AUSENTE —o presente con valor
    ``None``— se deja LITERAL (``{clave}``), NO se materializa como la cadena ``'None'`` (RN-02: dato no disponible
    = abstención, nunca un valor fabricado). Para el fail-fast antes de escribir usa :func:`unresolved_placeholders`."""
    if text is None:
        return None

    def _sub(m):
        v = values.get(m.group(1), m.group(0))
        return m.group(0) if v is None else str(v)     # None (ausente o explícito) → placeholder literal, no 'None'

    return _TEMPLATE.sub(_sub, text)


def unresolved_placeholders(text: Optional[str], values: dict) -> list[str]:
    """Claves ``{...}`` de ``text`` sin valor USABLE: ausentes de ``values`` O presentes con valor ``None`` (para
    fail-fast antes de escribir en un form — un valor ``None`` NO debe teclearse como 'None')."""
    if not text:
        return []
    return [k for k in _TEMPLATE.findall(text) if k not in values or values.get(k) is None]


@dataclass
class Step:
    """Un paso de navegación de la receta."""

    action: str
    target: Optional[str] = None       # descripción humana del elemento (self-heal)
    selector: Optional[str] = None     # selector CSS cacheado (lo mantiene el runner)
    value: Optional[str] = None         # fill/select/press; admite plantillas
    url: Optional[str] = None          # goto
    wait_for: Optional[str] = None     # wait
    optional: bool = False             # un fallo de un paso opcional NO aborta la receta
    note: Optional[str] = None
    signature: Optional[dict] = None   # HUELLA multi-atributo del elemento cacheado (tag/type/name/…): si el
                                       # selector sigue casando pero la firma cambió, apunta a OTRO elemento
                                       # (rediseño reusó el id/clase) → se rechaza y re-resuelve. Estado APRENDIDO.
    # --- control de flujo (ramas en la receta, traza lineal en el journal) ---
    when: Optional[str] = None         # GUARDA declarativa: el paso corre SOLO si es verdadera. Formas:
                                       # 'visible:<sel>' | 'absent:<sel>' | 'url:<substr>' | 'captcha'. Falsa → SKIP
    skip_when: Optional[str] = None    # IDEMPOTENCIA: si la guarda es verdadera, el paso YA está hecho → SKIP
                                       # (no re-enviar/re-subir). Ej. el submit con skip_when='visible:#radicado'
    on_fail: Optional[str] = None      # política si el paso falla: 'skip' | 'retry' | 'retry:N' | 'abort' (def.)
    repeat: Optional[dict] = None      # bucle acotado del paso: {'until': '<guarda>', 'max': N}
    submit: bool = False               # marca el paso IRREVERSIBLE (el "Enviar"): en dry-run NO se ejecuta
    mode: Optional[str] = None         # cómo escribir un FILL: None/'fill' (default) | 'type' (press_sequentially,
                                       # para máscaras/typeahead/debounce/editores). 'js' se DESCARTÓ (delator anti-bot).
                                       # En PICK: 'keyboard' fuerza la elección por teclado (ArrowDown+Enter).
    expect: Optional[dict] = None      # VERIFICACIÓN estructurada tras el paso (dict, no gramática string — los
                                       # selectores CSS traen ':' y '='). {"kind","sel","eq"}: kind ∈
                                       # value|checked|count|visible|absent|url|text. Falla el paso si no se cumple.
    option: Optional[str] = None       # PICK: texto EXACTO de la opción a elegir (default = value): permite teclear
                                       # un PREFIJO ("colom") y elegir la opción completa ("Colombia").
    min_chars: Optional[int] = None    # PICK: nº mínimo de caracteres antes de que el combobox consulte (fail-fast).
    via: Optional[str] = None          # UPLOAD: 'input'(def)|'chooser'. DATE: 'auto'(def)|'native'|'type'.
    date_format: Optional[str] = None  # DATE via='type': formato DISPLAY para teclear/releer (tokens dd/mm/yyyy).
    frame: Any = None                  # iframe(s) que contienen el elemento: selector CSS del <iframe>, o LISTA de
                                       # afuera→adentro (frames anidados). El paso opera DENTRO del frame (FrameLocator).
    nav: bool = False                  # el paso NAVEGA de página (GOTO lo es siempre; un CLICK que cambia de página
                                       # se marca aquí) → el gate reconcilia el write-set de la página ANTES de dejarla,
                                       # y un CLICK/PRESS espera a que la navegación se confirme y el documento nuevo
                                       # llegue a domcontentloaded (sin navegación pedida en 1 s, sigue: SPA).
    selector_origin: Optional[str] = None  # ESTADO APRENDIDO: cómo se resolvió el selector cacheado la 1ª vez.
                                           # 'healed' = por LLM → un selector así que alimenta un submit y SIN expect
                                           # NO se confía (pudo apuntar al campo equivocado). EXCLUIDO del hash.
                                           # 'fingerprint' = por huella estructural (Config.heal_fingerprint): igual.
    fingerprint: Optional[dict] = None     # ESTADO APRENDIDO (opt-in heal_fingerprint): huella estructural compacta del
                                           # elemento (tag/type/name/clases/texto/ancestros/posición; sin valores del
                                           # usuario) para re-encontrarlo sin LLM si cambian el id Y el texto. EXCLUIDA del hash.
    frame_origin: Optional[str] = None     # 'discovered' = el ``frame`` lo halló el runner (heal_fingerprint), no el autor:
                                           # entonces ``frame`` NO entra al hash estructural (es estado aprendido).
                                           # 'healed' = el iframe DECLARADO dejó de aparecer y se curó (Config.heal_frame):
                                           # ``frame`` sigue siendo el del autor (entra al hash) y el curado va en
                                           # ``frame_healed``.
    frame_healed: Any = None               # ESTADO APRENDIDO (Config.heal_frame): el selector del iframe tras curarlo (misma
                                           # forma que ``frame``). EXCLUIDO del hash.
    frame_fp: Optional[list] = None        # ESTADO APRENDIDO (Config.heal_frame): huella del <iframe> por nivel (ancestros,
                                           # name, title, ruta de src, posición, encabezado; nunca valores ni query).
    spec: Optional[dict] = None            # parámetros de foreach/popup/download (dict, como ``repeat``/``expect``):
                                           #  foreach {items,var,max,body,collect} · popup {timeout_ms} ·
                                           #  download {timeout_ms,max_bytes,dir,accept}. Entra al hash (decertifica).

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(f"acción de paso inválida: {self.action!r} (válidas: {sorted(ACTIONS)})")
        self._validate_flow()

    def _validate_flow(self) -> None:
        """Valida ``spec`` de foreach/popup/download con errores claros (en el parser, no a mitad de la corrida)."""
        a, sp = self.action, self.spec
        if a not in SPEC_ACTIONS:
            if sp is not None:
                raise ValueError(f"'spec' solo aplica a {sorted(SPEC_ACTIONS)}, no a la acción {a!r}")
            return
        where = f"paso {a!r}" + (f" ({self.target})" if self.target else "")
        if self.submit or self.repeat:
            raise ValueError(f"{where}: no admite 'submit' ni 'repeat'")
        if a in (POPUP, DOWNLOAD) and not (self.target or self.selector):
            raise ValueError(f"{where}: necesita 'target' (o 'selector') del elemento que se pulsa")
        if sp is None:
            sp = {}
        if not isinstance(sp, dict):
            raise ValueError(f"{where}: 'spec' debe ser un objeto JSON, no {type(sp).__name__}")
        bad = sorted(set(sp) - _SPEC_KEYS[a])
        if bad:
            raise ValueError(f"{where}: claves de 'spec' desconocidas {bad} (válidas: {sorted(_SPEC_KEYS[a])})")

        def _int(key, lo, hi=None, required=False):
            v = sp.get(key)
            if v is None:
                if required:
                    raise ValueError(f"{where}: falta spec['{key}']")
                return None
            if isinstance(v, bool) or not isinstance(v, int) or v < lo or (hi is not None and v > hi):
                rango = f">= {lo}" + (f" y <= {hi}" if hi is not None else "")
                raise ValueError(f"{where}: spec['{key}'] debe ser un entero {rango}, no {v!r}")
            return v

        if a == FOREACH:
            it = sp.get("items")
            if not isinstance(it, str) or not it.strip():
                raise ValueError(f"{where}: falta spec['items'] (texto: 'param:<nombre>', 'field:<nombre>' o "
                                 f"un nombre de parámetro)")
            if it.partition(":")[0].strip().lower() in ("param", "field") and not it.partition(":")[2].strip():
                raise ValueError(f"{where}: spec['items'] sin nombre tras 'param:'/'field:'")
            _int("body", 1, required=True)
            _int("max", 1, FOREACH_MAX_LIMIT)
            for key in ("var", "collect"):
                v = sp.get(key)
                if v is not None and not (isinstance(v, str) and _IDENT.match(v)):
                    raise ValueError(f"{where}: spec['{key}'] debe ser un identificador (letras, dígitos, _ o -), "
                                     f"no {v!r}")
            if self.on_fail is not None and self.on_fail.strip().lower() not in ("skip", "abort"):
                raise ValueError(f"{where}: on_fail solo admite 'skip' o 'abort', no {self.on_fail!r}")
        else:
            _int("timeout_ms", 1, 600_000)
        if a == DOWNLOAD:
            _int("max_bytes", 1)
            d = sp.get("dir")
            if d is not None and not (isinstance(d, str) and d.strip()):
                raise ValueError(f"{where}: spec['dir'] debe ser un texto no vacío")
            ac = sp.get("accept")
            if ac is not None and not (isinstance(ac, list) and ac and all(isinstance(x, str) for x in ac)):
                raise ValueError(f"{where}: spec['accept'] debe ser una lista de tipos MIME (texto)")

    def to_dict(self) -> dict:
        return {k: v for k, v in {
            "action": self.action, "target": self.target, "selector": self.selector,
            "value": self.value, "url": self.url, "wait_for": self.wait_for,
            "optional": self.optional or None, "note": self.note, "signature": self.signature,
            "when": self.when, "skip_when": self.skip_when, "on_fail": self.on_fail,
            "repeat": self.repeat, "submit": self.submit or None,
            "mode": self.mode, "expect": self.expect,
            "option": self.option, "min_chars": self.min_chars, "via": self.via,
            "date_format": self.date_format, "frame": self.frame,
            "nav": self.nav or None, "selector_origin": self.selector_origin,
            "fingerprint": self.fingerprint, "frame_origin": self.frame_origin,
            "frame_healed": self.frame_healed, "frame_fp": self.frame_fp,
            "spec": self.spec,
        }.items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> "Step":
        return cls(
            action=d["action"], target=d.get("target"), selector=d.get("selector"),
            value=d.get("value"), url=d.get("url"), wait_for=d.get("wait_for"),
            optional=bool(d.get("optional", False)), note=d.get("note"), signature=d.get("signature"),
            when=d.get("when"), skip_when=d.get("skip_when"), on_fail=d.get("on_fail"),
            repeat=d.get("repeat"), submit=bool(d.get("submit", False)),
            mode=d.get("mode"), expect=d.get("expect"),
            option=d.get("option"), min_chars=d.get("min_chars"), via=d.get("via"),
            date_format=d.get("date_format"), frame=d.get("frame"),
            nav=bool(d.get("nav", False)), selector_origin=d.get("selector_origin"),
            fingerprint=d.get("fingerprint"), frame_origin=d.get("frame_origin"), spec=d.get("spec"),
            frame_healed=d.get("frame_healed"), frame_fp=d.get("frame_fp"),
        )


@dataclass
class Field:
    """Un campo del esquema de extracción.

    Tres formas:
      - **escalar**: un valor (texto por defecto, o el atributo ``attr`` — href/value/src).
      - **lista** (``many=True``): todos los textos que casen ``selector`` (columna simple).
      - **grupo** (``row_selector`` + ``item_fields``): una LISTA DE REGISTROS — por cada elemento que case
        ``row_selector``, se extraen los ``item_fields`` con selectores RELATIVOS a esa fila. Resuelve la
        des-alineación de filas (10 nombres + 9 fechas no se cruzan: cada registro es una unidad).
    """

    name: str
    description: str = ""
    selector: Optional[str] = None     # selector cacheado del dato (peldaño 1)
    optional: bool = True              # RN-02: por defecto opcional
    many: bool = False                 # lista de textos (columna simple)
    attr: Optional[str] = None         # leer un ATRIBUTO en vez del texto (href/value/src/data-*)
    pattern: Optional[str] = None      # CONTRATO: regex que el valor debe cumplir (ej. estado ∈ {VIGENTE,…});
                                       # un valor que no casa NO se entrega (evita el "dato de la celda equivocada")
    row_selector: Optional[str] = None            # GRUPO: contenedor de cada registro
    item_fields: list["Field"] = field(default_factory=list)  # GRUPO: campos relativos a la fila
    derived: bool = False              # campo DERIVADO (resumen, clasificación): su valor no está literalmente en la
                                       # página, así que el LLM queda exento del anclaje al texto visible (RN-02)
    frame: Any = None                  # iframe(s) donde vive el dato: selector CSS del <iframe>, o LISTA afuera->adentro
                                       # (como Step.frame). La escalera entera lee DENTRO de ese frame. Lo declara el autor
                                       # (o `talos record`): entra al structural_hash.
    fingerprint: Optional[dict] = None  # ESTADO APRENDIDO (heal_fingerprint): huella estructural del nodo (tag, clases,
                                        # ancestros, posición y ETIQUETA; nunca el valor). Fuera del structural_hash.
                                        # Listas (many) y grupos: solo con heal_fingerprint_lists (kind "list").
    frame_healed: Any = None            # ESTADO APRENDIDO (Config.heal_frame): el selector del iframe tras curarlo (misma
                                        # forma que ``frame``). Fuera del structural_hash.
    frame_fp: Optional[list] = None     # ESTADO APRENDIDO (Config.heal_frame): huella del <iframe> por nivel.

    @property
    def is_group(self) -> bool:
        return bool(self.row_selector)

    def to_dict(self) -> dict:
        d: dict[str, Any] = {"name": self.name}
        if self.description:
            d["description"] = self.description
        if self.selector:
            d["selector"] = self.selector
        if not self.optional:
            d["optional"] = False
        if self.many:
            d["many"] = True
        if self.attr:
            d["attr"] = self.attr
        if self.pattern:
            d["pattern"] = self.pattern
        if self.derived:
            d["derived"] = True
        if self.frame:
            d["frame"] = self.frame
        if self.fingerprint:
            d["fingerprint"] = self.fingerprint
        if self.frame_healed:
            d["frame_healed"] = self.frame_healed
        if self.frame_fp:
            d["frame_fp"] = self.frame_fp
        if self.row_selector:
            d["row_selector"] = self.row_selector
        if self.item_fields:
            d["item_fields"] = [f.to_dict() for f in self.item_fields]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Field":
        return cls(
            name=d["name"], description=d.get("description", ""), selector=d.get("selector"),
            optional=bool(d.get("optional", True)), many=bool(d.get("many", False)), attr=d.get("attr"),
            pattern=d.get("pattern"), row_selector=d.get("row_selector"),
            item_fields=[cls.from_dict(f) for f in d.get("item_fields", [])],
            derived=bool(d.get("derived", False)), frame=d.get("frame"), fingerprint=d.get("fingerprint"),
            frame_healed=d.get("frame_healed"), frame_fp=d.get("frame_fp"),
        )


@dataclass
class Transport:
    """Transporte DIRECTO aprendido: el llamado HTTP que produce el dato, observado UNA vez en el navegador
    y reejecutado SIN navegador en las corridas siguientes.

    Es el mayor salto de velocidad: convierte un flujo de navegador (goto+fill+click+espera, ~segundos) en un
    solo GET/POST (~100 ms), conservando el sigilo por impersonation TLS del seam ``talos.http``. La búsqueda
    de un portal casi siempre dispara un XHR (``GET /buscar?doc={cedula}`` o ``POST /api/consulta``); el modo
    GRABAR/EXPLORAR lo OBSERVA y lo cachea aquí, igual que la escalera cachea selectores.

    ESTADO APRENDIDO → NO entra al ``structural_hash`` (aprenderlo no invalida un diario). El runtime lo intenta
    ANTES de Chromium; si el llamado se bloquea o el dato no valida (obligatorios/``confirm_field``/``blocked_when``),
    DEGRADA al navegador y descarta el transporte (self-heal). Correcto-o-se-abstiene (RN-02): nunca a medias.
    """

    method: str = "GET"                          # GET | POST
    url: str = ""                                # plantilla ({query}/{params} vía render_template)
    body: Optional[str] = None                   # cuerpo POST (form-urlencoded o JSON); plantilla
    content_type: Optional[str] = None           # content-type del cuerpo, si aplica
    headers: dict = field(default_factory=dict)  # headers NO-navegador imprescindibles (token/referer aprendidos)
    kind: str = "json"                           # json | html — cómo leer la respuesta
    map: dict = field(default_factory=dict)      # campo -> ruta: json-path 'a.b[0].c' (json) o selector CSS (html)
    learned_from: Optional[str] = None           # url observada de la que se aprendió (procedencia/depuración)
    verified: bool = False                       # True cuando una reejecución confirmó dato == navegador

    def to_dict(self) -> dict:
        return {k: v for k, v in {
            "method": self.method, "url": self.url, "body": self.body,
            "content_type": self.content_type, "headers": self.headers or None,
            "kind": self.kind, "map": self.map or None,
            "learned_from": self.learned_from, "verified": self.verified or None,
        }.items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> "Transport":
        return cls(
            method=d.get("method", "GET"), url=d.get("url", ""), body=d.get("body"),
            content_type=d.get("content_type"), headers=dict(d.get("headers", {})),
            kind=d.get("kind", "json"), map=dict(d.get("map", {})),
            learned_from=d.get("learned_from"), verified=bool(d.get("verified", False)),
        )



SESSION_CHECKS = ("page", "http", "redirect")   # Recipe.session_check (ver runner._ensure_session)

def _avisar_claves_desconocidas(d: dict) -> None:
    """``RecipeWarning`` por cada clave de primer nivel que no es de la receta (con la más parecida): una errata como
    ``stepz`` daba antes una receta vacía que «corría» con ``ok: true``. No rechaza: una receta de una versión más
    nueva sigue abriendo. Las claves que empiezan con ``_`` o ``$`` (comentarios, ``$schema``) no avisan."""
    import dataclasses
    import difflib
    import warnings
    conocidas = {f.name for f in dataclasses.fields(Recipe)} | {"version"}
    for clave in d:
        if clave in conocidas or not isinstance(clave, str) or clave[:1] in ("_", "$"):
            continue
        cerca = difflib.get_close_matches(clave, sorted(conocidas), n=1, cutoff=0.6)
        sugerencia = f"; ¿quisiste decir «{cerca[0]}»?" if cerca else ""
        warnings.warn(f"receta: la clave «{clave}» no existe y se ignora{sugerencia}", RecipeWarning, stacklevel=4)


@dataclass
class Recipe:
    """Una receta de scraping completa. Serializable a JSON (fuente de verdad)."""

    name: str
    start_url: str = ""
    identity: str = "default"          # perfil/sesión persistente (:class:`talos.browser.TalosBrowser`)
    requires_captcha: bool = False     # si True y no hay acción `captcha`, el runner la resuelve antes del submit
    params: list[str] = field(default_factory=list)   # parámetros ADEMÁS de {query} (p.ej. ["cedula","fecha"])
    logged_in_when: Optional[str] = None               # selector-testigo de sesión activa (login-on-demand)
    login_steps: list[Step] = field(default_factory=list)  # pasos para (re)loguearse (credenciales vía {params})
    # Cómo se comprueba la sesión antes de los pasos (caso 09, opt-in): "page" (por defecto, lo de siempre: navegar a
    # start_url y mirar logged_in_when) | "http" (UNA petición HTTP con las cookies del contexto; solo su «sí» ahorra
    # la página, un «no» o una duda confirman con la página) | "redirect" (ir directo al primer goto y, solo si cae
    # al inicio de sesión, ejecutar login_steps y reintentar ESE paso una vez). "http" y "redirect" exigen login_when.
    session_check: str = "page"
    login_when: Optional[str] = None                   # cómo se reconoce el inicio de sesión: regex sobre la URL final
                                                       # o el contenido ('url:' / 'text:' para restringir)
    blocked_when: Optional[str] = None                 # selector-testigo de BLOQUEO/throttle/error del portal:
                                                       # si aparece, NO leer "vacío" como "sin resultados" (que en
                                                       # antecedentes = "sin antecedentes" = desastre legal). → ok=False
    confirm_field: Optional[str] = None                # nombre de un campo que DEBE ecoar el {query} (p.ej. la
                                                       # cédula consultada): confirmación POSITIVA de que el
                                                       # resultado es de esta consulta y no un vacío/página ajena
    result_is_pdf: bool = False                        # el DATO llega en un PDF, no en el DOM (certificados
                                                       # oficiales en PDF): activa el peldaño OCR/PDF
    require_data: bool = False                         # opt-in: ok=True exige al menos UN campo hallado (sin esto,
                                                       # todos opcionales y nada hallado = ok True; ver RunResult.empty)
    steps: list[Step] = field(default_factory=list)
    fields: list[Field] = field(default_factory=list)
    # Paginación (crawl frontier, opt-in): {"next_selector": "<css>", "max_pages": N, "page_wait": "<...>"}.
    # Tras extraer una página, el runner sigue el botón "siguiente" y ACUMULA los campos de lista/grupo.
    pagination: Optional[dict] = None
    # TRANSPORTE DIRECTO aprendido (velocidad): el llamado HTTP que produce el dato, reejecutado SIN navegador.
    # Estado APRENDIDO (como los selectores) → NO entra al structural_hash. None = aún no aprendido / no aplica.
    transport: Optional["Transport"] = None
    # JSON EMBEBIDO aprendido (opt-in ``Config.embedded_json``): {"map": {campo: [origen, *ruta]}}, ver
    # :mod:`talos.embedded`. Estado APRENDIDO → fuera del structural_hash. None = no aprendido / no aplica.
    embedded: Optional[dict] = None
    # Config del GATE pre-submit (dict de primera clase → entra al structural_hash: cambiarlo DECERTIFICA).
    # {check_constraints:bool, error_signals:[sel], expect_before:<guarda>, expect_after:<guarda>,
    #  confirm_timeout_ms:int, strict_provenance:bool}. None = defaults seguros.
    submit_gate: Optional[dict] = None
    # L0: regex por parámetro ({'cedula': r'^\d{6,10}$'}) — se valida ANTES de navegar (cuarentena sin gastar
    # navegador si el dato de entrada está malformado).
    param_patterns: Optional[dict] = None
    meta: dict = field(default_factory=dict)
    # Biblioteca de recetas (enrutador, ``talos mcp --tool-per-recipe``): QUÉ hace la receta y qué es cada parámetro,
    # en lenguaje natural, para que un LLM escoja cuál correr. Metadatos: no entran al structural_hash.
    description: str = ""
    param_docs: dict = field(default_factory=dict)     # {parametro: descripción}; claves fuera de ``params`` se ignoran
    format_version: int = 1            # esquema del JSON (migración)
    revision: int = 0                  # sube al aprender un selector (detecta escritores concurrentes)

    # --- serialización -----------------------------------------------------------------------------
    def __post_init__(self) -> None:
        if self.session_check not in SESSION_CHECKS:
            raise ValueError(f"session_check={self.session_check!r} no es uno de {', '.join(SESSION_CHECKS)}")
        self.validate()

    def validate(self) -> None:
        """Valida el control de flujo entre pasos (foreach/popup/download). Lanza ``ValueError`` con un mensaje
        claro. Se llama al construir/cargar la receta y otra vez al correrla (los pasos pueden añadirse después con
        la API fluida). Una receta sin estas acciones nunca falla aquí."""
        for s in self.login_steps:
            if s.action in SPEC_ACTIONS or s.action == CLOSE_POPUP:
                raise ValueError(f"la acción {s.action!r} no se admite en login_steps")
        n = len(self.steps)
        covered = -1                                     # último índice cubierto por el cuerpo de un foreach
        for i, s in enumerate(self.steps):
            if s.action == FOREACH:
                if i <= covered:
                    raise ValueError(f"paso {i}: foreach anidado dentro del cuerpo de otro foreach (no se admite)")
                body = int((s.spec or {}).get("body", 0))
                if i + body >= n:
                    raise ValueError(f"paso {i}: foreach con body={body} pero solo quedan {n - 1 - i} pasos")
                for j in range(i + 1, i + 1 + body):
                    if self.steps[j].submit:
                        raise ValueError(f"paso {j}: un paso submit no puede estar dentro de un foreach "
                                         f"(envíos repetidos; el at-most-once es por receta)")
                covered = i + body

    def to_dict(self) -> dict:
        d = self._to_dict_base()
        if self.session_check != "page":          # solo si no es el de defecto: las recetas de antes no cambian
            d["session_check"] = self.session_check
        if self.login_when:
            d["login_when"] = self.login_when
        return d

    def _to_dict_base(self) -> dict:
        return {
            "name": self.name, "start_url": self.start_url, "identity": self.identity,
            "requires_captcha": self.requires_captcha, "params": self.params,
            "logged_in_when": self.logged_in_when,
            "blocked_when": self.blocked_when, "confirm_field": self.confirm_field,
            "result_is_pdf": self.result_is_pdf,
            **({"require_data": True} if self.require_data else {}),   # solo si está puesta (JSON viejo idéntico)
            "login_steps": [s.to_dict() for s in self.login_steps],
            "steps": [s.to_dict() for s in self.steps],
            "fields": [f.to_dict() for f in self.fields],
            "pagination": self.pagination,
            "transport": self.transport.to_dict() if self.transport else None,
            **({"embedded": self.embedded} if self.embedded else {}),   # solo si está aprendido (JSON viejo idéntico)
            **({"description": self.description} if self.description else {}),   # idem: JSON viejo idéntico
            **({"param_docs": dict(self.param_docs)} if self.param_docs else {}),
            "submit_gate": self.submit_gate, "param_patterns": self.param_patterns,
            "meta": self.meta, "format_version": self.format_version, "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Recipe":
        """Receta desde un dict. Todo lo mal formado sale como :class:`RecipeError` (``TalosError`` y ``ValueError``)."""
        if not isinstance(d, dict):
            raise RecipeError(f"receta inválida: debe ser un objeto JSON {{...}} con al menos «name», no {type(d).__name__}")
        _avisar_claves_desconocidas(d)
        try:
            return cls._from_dict(d)
        except RecipeError:
            raise
        except KeyError as e:
            raise _RecipeKeyError(f"receta inválida: falta la clave {e.args[0] if e.args else e!r}") from e
        except TypeError as e:
            raise _RecipeTypeError(f"receta inválida: {e}") from e
        except AttributeError as e:
            raise _RecipeAttributeError(f"receta inválida: {e}") from e
        except (ValueError, OverflowError, RecursionError) as e:
            raise RecipeError(f"receta inválida: {e}" if not isinstance(e, ValueError) else str(e)) from e

    @classmethod
    def _from_dict(cls, d: dict) -> "Recipe":
        return cls(
            name=d["name"], start_url=d.get("start_url", ""), identity=d.get("identity", "default"),
            requires_captcha=bool(d.get("requires_captcha", False)), params=list(d.get("params", [])),
            logged_in_when=d.get("logged_in_when"),
            blocked_when=d.get("blocked_when"), confirm_field=d.get("confirm_field"),
            result_is_pdf=bool(d.get("result_is_pdf", False)),
            require_data=bool(d.get("require_data", False)),
            login_steps=[Step.from_dict(s) for s in d.get("login_steps", [])],
            steps=[Step.from_dict(s) for s in d.get("steps", [])],
            fields=[Field.from_dict(f) for f in d.get("fields", [])],
            pagination=d.get("pagination"),
            transport=Transport.from_dict(d["transport"]) if d.get("transport") else None,
            embedded=dict(d["embedded"]) if d.get("embedded") else None,
            submit_gate=d.get("submit_gate"), param_patterns=d.get("param_patterns"),
            meta=dict(d.get("meta", {})),
            description=str(d.get("description") or ""),
            param_docs={str(k): str(v) for k, v in (d.get("param_docs") or {}).items()},
            format_version=int(d.get("format_version", d.get("version", 1))),  # compat con 'version' viejo
            revision=int(d.get("revision", 0)),
            session_check=str(d.get("session_check") or "page"), login_when=d.get("login_when") or None,
        )

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, text: str) -> "Recipe":
        # Un JSON guardado por PowerShell 5 o el Bloc de notas empieza con BOM (U+FEFF), que json.loads rechaza.
        try:
            datos = json.loads(text.lstrip("﻿"))
        except (ValueError, RecursionError) as e:       # JSONDecodeError es ValueError
            raise RecipeError(f"receta inválida: no es JSON ({e})") from e
        return cls.from_dict(datos)

    def copy(self) -> "Recipe":
        """Copia PROFUNDA (por el JSON) — el runner corre sobre una copia para no mutar la del caller."""
        return Recipe.from_dict(self.to_dict())

    def save(self, path: "str | Path") -> None:
        """Guarda la receta de forma ATÓMICA (temporal único en la misma carpeta + ``os.replace``): dos procesos que
        guarden la misma receta (dos contenedores sobre una carpeta montada) dejan una u otra COMPLETA, nunca a
        medias, y un fallo (disco de solo lectura, sin espacio) deja la receta anterior intacta y sin temporales.
        El error se propaga: guardar es una orden explícita del llamador (el runner nunca escribe la receta)."""
        destino = Path(path)
        tmp = destino.with_name(f"{destino.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
        try:
            tmp.write_bytes(self.to_json().encode("utf-8"))
            from ._atomico import reemplazar    # Windows: otro proceso está reemplazando/leyendo el mismo destino
            reemplazar(tmp, destino, _REPLACE_WAIT_S)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    @classmethod
    def load(cls, path: "str | Path") -> "Recipe":
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    # --- identidad estructural (para el guard de reanudación del diario) ----------------------------
    def structural_hash(self) -> str:
        """Hash de la ESTRUCTURA (nombre, url, params, acciones/targets/values de pasos, esquema). EXCLUYE
        a propósito los selectores cacheados, la ``revision`` y la ``pagination`` (todos ESTADO APRENDIDO por
        el runner → aprender no debe invalidar un diario). INCLUYE ``requires_captcha`` porque muta los pasos
        en runtime (``_inject_captcha`` inserta una acción CAPTCHA → correría los índices del diario). Si el
        hash cambia, un diario viejo ya no aplica."""
        def _step(s: Step) -> dict:
            d = {"a": s.action, "t": s.target, "v": s.value, "u": s.url, "w": s.wait_for, "o": s.optional,
                 "wh": s.when, "skw": s.skip_when, "of": s.on_fail, "rp": s.repeat, "sub": s.submit}
            # Campos de comportamiento nuevos: se incluyen SOLO si ≠ default, para que el hash de las recetas
            # existentes (mode/expect = None) NO cambie al actualizar la librería (si cambiara, todo diario en
            # vuelo dejaría de matchear justo en el rollout). Cambiarlos SÍ decertifica (L6) — que es el punto.
            if s.mode:
                d["md"] = s.mode
            if s.expect:
                d["exp"] = s.expect
            if s.option:
                d["opt"] = s.option
            if s.min_chars:
                d["mc"] = s.min_chars
            if s.nav:
                d["nav"] = True
            if s.via:
                d["via"] = s.via
            if s.date_format:
                d["df"] = s.date_format
            if s.frame and s.frame_origin != "discovered":
                d["fr"] = s.frame
            if s.spec:                       # foreach/popup/download: cambiarlos decertifica; ausente = hash de siempre
                d["sp"] = s.spec
            # selector_origin NO entra (estado APRENDIDO, como selector/signature/revision)
            return d

        def _field(f: Field) -> dict:
            # ``or None``: ``Field.to_dict`` no guarda un texto vacío, así que al recargar ``""`` vuelve ``None``; el hash
            # debe ser el mismo antes y después de guardar (si no, el diario de una corrida no casa con su receta).
            d = {"n": f.name, "m": f.many, "at": f.attr or None, "p": f.pattern or None, "r": f.row_selector or None,
                 "i": [_field(x) for x in f.item_fields]}
            if f.frame:                      # solo si se declara: el hash de las recetas sin frame no cambia
                d["fr"] = f.frame
            return d             # fingerprint NO entra (estado aprendido, como selector)

        blob_d = {
            "name": self.name, "start_url": self.start_url, "params": sorted(self.params),
            "req_captcha": self.requires_captcha, "blocked_when": self.blocked_when,
            "confirm_field": self.confirm_field,
            "steps": [_step(s) for s in self.steps], "fields": [_field(f) for f in self.fields],
            "login": [_step(s) for s in self.login_steps], "liw": self.logged_in_when,
        }
        # Config de gate/params: entra al hash SOLO si está puesta (cambiarla decertifica L6; su AUSENCIA no
        # cambia el hash de las recetas existentes al actualizar la librería).
        if self.submit_gate:
            blob_d["sg"] = self.submit_gate
        if self.param_patterns:
            blob_d["pp"] = self.param_patterns
        if self.require_data:                        # contrato de salida (como blocked_when); ausente = hash de siempre
            blob_d["rd"] = True
        if self.session_check != "page":          # cambia el camino de navegación: decertifica (solo si se pone)
            blob_d["sc"] = self.session_check
        if self.login_when:
            blob_d["lw"] = self.login_when
        blob = json.dumps(blob_d, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    # --- caché de selectores (el runner llama aquí al aprender) -------------------------------------
    def cache_step_selector(self, index: int, selector: str, signature: Optional[dict] = None,
                            origin: Optional[str] = None) -> None:
        if not (0 <= index < len(self.steps)):
            return
        changed = False
        s = self.steps[index]
        if s.selector != selector:
            s.selector = selector
            changed = True
        if signature is not None and s.signature != signature:
            s.signature = signature                       # HUELLA para detectar el 'match equivocado'
            changed = True
        # 'healed' es STICKY: una vez que el selector nació de un LLM queda marcado hasta re-autoría (aunque luego
        # re-resuelva como 'cached') → alimenta el chequeo de binding del gate (A1': healed+submit+sin-expect = riesgo).
        if origin == "healed" and s.selector_origin != "healed":
            s.selector_origin = "healed"
            changed = True
        # 'fingerprint' también es sticky (no pisa a 'healed'): un selector adivinado por puntaje no es de confianza
        if origin == "fingerprint" and s.selector_origin not in ("healed", "fingerprint"):
            s.selector_origin = "fingerprint"
            changed = True
        if changed:
            self.revision += 1

    def cache_step_fingerprint(self, index: int, fingerprint: Optional[dict]) -> None:
        """Guarda la huella estructural del paso (``Config.heal_fingerprint``); no hace nada si no cambió."""
        if fingerprint and 0 <= index < len(self.steps) and self.steps[index].fingerprint != fingerprint:
            self.steps[index].fingerprint = fingerprint
            self.revision += 1

    def cache_step_frame(self, index: int, frame: Any) -> None:
        """Guarda el ``frame`` que el runner DESCUBRIÓ para un paso que no lo declaraba (marca ``discovered``)."""
        if frame and 0 <= index < len(self.steps) and not self.steps[index].frame:
            self.steps[index].frame = frame
            self.steps[index].frame_origin = "discovered"
            self.revision += 1

    def cache_step_frame_state(self, index: int, healed: Any, fps: Optional[list]) -> bool:
        """Guarda el iframe curado (``Config.heal_frame``) y su huella. ``healed=None`` borra lo curado (el declarado volvió
        a servir). ``frame`` no se toca (es del autor y entra al hash). ``True`` si algo cambió."""
        if not (0 <= index < len(self.steps)):
            return False
        s = self.steps[index]
        origin = "healed" if healed else (None if s.frame_origin == "healed" else s.frame_origin)
        if (s.frame_healed, s.frame_fp, s.frame_origin) == (healed or None, fps or None, origin):
            return False
        s.frame_healed, s.frame_fp, s.frame_origin = healed or None, fps or None, origin
        self.revision += 1
        return True

    def cache_field_frame_state(self, name: str, healed: Any, fps: Optional[list]) -> bool:
        """Como :meth:`cache_step_frame_state` para el ``frame`` de un campo (no hay ``frame_origin``)."""
        hit = False
        for f in self.fields:
            if f.name == name and f.frame and (f.frame_healed, f.frame_fp) != (healed or None, fps or None):
                f.frame_healed, f.frame_fp = healed or None, fps or None
                hit = True
        if hit:
            self.revision += 1
        return hit

    def cache_field_selector(self, name: str, selector: str) -> None:
        for f in self.fields:
            if f.name == name and f.selector != selector:
                f.selector = selector
                self.revision += 1
                return

    def cache_field_fingerprint(self, name: str, fingerprint: Optional[dict]) -> None:
        """Guarda la huella estructural de un campo (``Config.heal_fingerprint``; las de lista y grupo, de
        ``heal_fingerprint_lists``, llevan ``kind: "list"``); nada si no cambió."""
        if not fingerprint:
            return
        for f in self.fields:
            if f.name == name and ((not f.many and not f.is_group) or fingerprint.get("kind") == "list"):
                if f.fingerprint != fingerprint:
                    f.fingerprint = fingerprint
                    self.revision += 1
                return

    # --- autoría fluida (los modos de grabación/exploración construyen la receta con esto) ----------
    def add_step(self, action: str, **kw: Any) -> "Recipe":
        self.steps.append(Step(action=action, **kw))
        return self

    def goto(self, url: Optional[str] = None, **kw: Any) -> "Recipe":
        return self.add_step(GOTO, url=url, **kw)

    def fill(self, target: str, value: str, **kw: Any) -> "Recipe":
        return self.add_step(FILL, target=target, value=value, **kw)

    def click(self, target: str, **kw: Any) -> "Recipe":
        return self.add_step(CLICK, target=target, **kw)

    def select(self, target: str, value: str, **kw: Any) -> "Recipe":
        return self.add_step(SELECT, target=target, value=value, **kw)

    def press(self, target: str, key: str = "Enter", **kw: Any) -> "Recipe":
        return self.add_step(PRESS, target=target, value=key, **kw)

    def upload(self, target: str, filepath: str, **kw: Any) -> "Recipe":
        """Sube archivo(s) a un ``<input type=file>``. ``filepath`` admite {params} (una ruta o varias
        separadas por '|'). El input suele estar OCULTO (lo dispara un botón): set_input_files igual funciona."""
        return self.add_step(UPLOAD, target=target, value=filepath, **kw)

    def pick(self, target: str, value: str, **kw: Any) -> "Recipe":
        """TYPEAHEAD/combobox: teclea ``value``, espera las opciones y hace clic en la que coincide EXACTA
        (por defecto = ``value``). Un NO_MATCH es resultado limpio (enumera las opciones en el error, para el
        self-heal). Es UNA acción de receta para el patrón que un ``fill`` NO resuelve (fill teclea pero no elige)."""
        return self.add_step(PICK, target=target, value=value, **kw)

    def check(self, target: str, value: str = "si", **kw: Any) -> "Recipe":
        """Marca/desmarca un checkbox o radio según ``value`` (truthy → marcar). Playwright verifica el estado."""
        return self.add_step(CHECK, target=target, value=value, **kw)

    def date(self, target: str, value: str, **kw: Any) -> "Recipe":
        """Fecha. ``value`` SIEMPRE ISO ``yyyy-mm-dd`` (canónico en la receta). ``via`` auto|native|type;
        ``date_format`` (p.ej. 'dd/mm/yyyy') para el modo type (input de texto enmascarado). El eco compara la
        TRIPLETA (d,m,a), nunca por Date (evita off-by-one de zona horaria)."""
        return self.add_step(DATE, target=target, value=value, **kw)

    def wait(self, wait_for: Optional[str] = None, **kw: Any) -> "Recipe":
        return self.add_step(WAIT, wait_for=wait_for, **kw)

    def solve_captcha(self, **kw: Any) -> "Recipe":
        return self.add_step(CAPTCHA, **kw)

    def foreach(self, items: str, body: int, *, var: str = "item", max: int = FOREACH_DEFAULT_MAX,
                collect: Optional[str] = None, **kw: Any) -> "Recipe":
        """Repite los ``body`` pasos SIGUIENTES por cada elemento de ``items`` ('param:<nombre>' o 'field:<nombre>').
        Dentro, ``{item}`` / ``{item_index}`` (y ``{item.clave}`` si el elemento es un dict) van a las plantillas."""
        spec: dict = {"items": items, "body": body, "var": var, "max": max}
        if collect:
            spec["collect"] = collect
        return self.add_step(FOREACH, spec=spec, **kw)

    def popup(self, target: Optional[str] = None, *, timeout_ms: Optional[int] = None, **kw: Any) -> "Recipe":
        """Clic que abre una pestaña/ventana nueva; los pasos siguientes corren en ella hasta ``close_popup``."""
        return self.add_step(POPUP, target=target, spec=({"timeout_ms": timeout_ms} if timeout_ms else None), **kw)

    def close_popup(self, **kw: Any) -> "Recipe":
        return self.add_step(CLOSE_POPUP, **kw)

    def download(self, target: str, *, timeout_ms: Optional[int] = None, max_bytes: Optional[int] = None,
                 dir: Optional[str] = None, accept: Optional[list] = None, **kw: Any) -> "Recipe":
        """Clic que dispara una descarga y la guarda con sha256 (ver ``RunResult.downloads``). ``dir`` es relativo a la
        carpeta de evidencias, o ``{param}`` para que el llamador pase una ruta absoluta."""
        spec = {k: v for k, v in (("timeout_ms", timeout_ms), ("max_bytes", max_bytes), ("dir", dir),
                                  ("accept", accept)) if v is not None}
        return self.add_step(DOWNLOAD, target=target, spec=(spec or None), **kw)

    def add_field(self, name: str, description: str = "", **kw: Any) -> "Recipe":
        self.fields.append(Field(name=name, description=description, **kw))
        return self

    def add_group(self, name: str, row_selector: str, item_fields: list[Field],
                  description: str = "", **kw: Any) -> "Recipe":
        self.fields.append(Field(name=name, description=description, row_selector=row_selector,
                                 item_fields=item_fields, **kw))
        return self

    def paginate(self, next_selector: str, max_pages: int = 5, page_wait: Optional[str] = None) -> "Recipe":
        """Declara la PAGINACIÓN (crawl frontier): tras extraer, el runner sigue ``next_selector`` (botón
        'siguiente') y ACUMULA los campos de lista/grupo hasta ``max_pages`` o hasta que no haya siguiente."""
        self.pagination = {"next_selector": next_selector, "max_pages": int(max_pages)}
        if page_wait:
            self.pagination["page_wait"] = page_wait
        return self

    def add_login(self, steps: list[Step], logged_in_when: str) -> "Recipe":
        """Declara el (re)login: ``steps`` que autentican (usan credenciales vía {params}, nunca en la receta)
        y ``logged_in_when`` = selector que SOLO aparece logueado. El runner re-loguea si detecta la sesión
        caída antes de consultar (login-on-demand)."""
        self.login_steps = list(steps)
        self.logged_in_when = logged_in_when
        return self
