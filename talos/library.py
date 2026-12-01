"""Biblioteca de recetas y enrutador: el LLM SOLO decide cuál receta correr y con qué parámetros.

Muchas recetas (una por tarea) en una carpeta; ante un pedido en lenguaje natural, UNA llamada al LLM (salida
estructurada) elige la receta y extrae sus parámetros; la ejecución es la del runner determinista, que no gasta
tokens. Es lo que hace un cliente MCP con ``talos mcp --tool-per-recipe``, pero sin necesitar un cliente MCP.

    lib = RecipeLibrary("recetas/", cache=True)
    r = talos.do("precio del producto SKU-123", library=lib, model=modelo)
    r.ok, r.data, r.recipe, r.usage            # tokens de la decisión incluidos

Garantías (RN-02): si ninguna receta encaja con claridad, si el pedido es ambiguo o si falta un parámetro, NO se
adivina: ``ok=False`` con el motivo (y qué falta). El LLM no ejecuta nada: su respuesta se valida contra la
biblioteca (id existente, solo parámetros declarados, ``param_patterns``). Una receta de escritura (paso ``submit``)
no se elige sin ``allow_write``. Todo es opt-in: la caché de decisiones (``cache=True``) y aprender recetas nuevas
(``learn=True``, solo lectura).

También aquí: :func:`describe_recipe`, que redacta con UNA llamada la descripción y la documentación de los
parámetros de una receta (la descripción es lo que el enrutador, o el cliente MCP, lee para escoger).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from pydantic import BaseModel, Field

from . import _regex
from ._atomico import reemplazar
from ._rutas import resolver
from ._usage import run_scope, totals_of
from .recipe import Recipe

_MAX_PEDIDO = 4_000
_MAX_RECETA_BYTES = 1_000_000
_ESTADO = ".talos"


# ---- salida estructurada del enrutador ------------------------------------------------------------------------
class Decision(BaseModel):
    """Lo que el LLM devuelve: cuál receta y con qué parámetros (o nada)."""
    recipe: Optional[str] = Field(None, description="id EXACTO de una receta de la biblioteca, o null si ninguna "
                                                    "encaja con claridad o el pedido es ambiguo")
    params: dict[str, Any] = Field(default_factory=dict, description="parámetro → valor tal como aparece en el pedido")
    query: Optional[str] = Field(None, description="texto de consulta, solo si la receta usa query")
    missing: list[str] = Field(default_factory=list, description="parámetros que la receta pide y el pedido no trae")
    start_url: Optional[str] = Field(None, description="URL http(s) del pedido, solo si recipe es null")
    alternatives: list[str] = Field(default_factory=list, description="ids EXACTOS de OTRAS recetas que también "
                                    "podrían ser lo que el usuario pide (vacío si la elegida es la única razonable)")
    reason: str = Field("", description="una frase corta")


class DescripcionGenerada(BaseModel):
    """Lo que el LLM devuelve al describir una receta."""
    description: str = Field("", description="qué hace la receta, en una o dos frases; vacío si no se puede inferir")
    param_docs: dict[str, Any] = Field(default_factory=dict, description="parámetro → qué es y qué formato espera; "
                                       "omitir el que no se pueda inferir de la receta")


_INSTRUCCION_RUTA = (
    "Eres un enrutador de recetas. Dado el PEDIDO del usuario y la BIBLIOTECA, elige la receta que lo resuelve y "
    "extrae sus parámetros. Reglas: 'recipe' es el id EXACTO de la biblioteca, o null si ninguna encaja con claridad "
    "o si el pedido podría ser de varias recetas distintas (no adivines). 'params' lleva solo los parámetros que esa "
    "receta declara, con el valor tal como aparece en el pedido; si falta alguno NO lo inventes: ponlo en 'missing'. "
    "'query' solo si la receta usa query. 'start_url' solo si recipe es null y el pedido trae una URL http(s) "
    "explícita. 'reason': una frase corta. Responde SOLO JSON.")

# Con ``ask_when_ambiguous``: el LLM lista también las otras recetas plausibles y el código se abstiene si hay alguna.
_EXTRA_AMBIGUO = (
    " Además llena 'alternatives' con los ids EXACTOS de las OTRAS recetas con las que el texto del pedido encaja "
    "IGUAL DE BIEN que con la elegida, de modo que no se pueda saber cuál quiere el usuario. Pertenecer al mismo tema "
    "(mismo pedido, misma sucursal, mismo producto) NO basta: si las palabras del pedido señalan a una sola receta, "
    "'alternatives' va vacío.")

# Con ``precise_missing``: si la receta es clara y falta un dato, el resultado debe nombrar la receta y el dato.
_EXTRA_FALTA = (
    " La falta de un dato NUNCA es motivo para poner recipe en null: si la receta es clara pero el pedido no trae "
    "alguno de sus parámetros, devuelve esa receta en 'recipe' y el parámetro en 'missing'. Ejemplo: «precio del "
    "producto» (sin SKU) -> recipe='precio_producto', params={}, missing=['sku'].")

_INSTRUCCION_DESCRIBIR = (
    "Redacta la descripción de una receta de automatización web para que un modelo escoja cuándo usarla. Usa SOLO lo "
    "que dice la receta (URL, pasos, campos, parámetros): no inventes. 'description': qué hace y qué devuelve, en "
    "una o dos frases, en español. 'param_docs': para cada parámetro, qué es y qué formato espera SI se puede "
    "inferir de los pasos o de la receta; si no se puede, omítelo. Responde SOLO JSON.")


# ---- utilidades ------------------------------------------------------------------------------------------------
def normalizar_pedido(texto: str) -> str:
    """Forma canónica para la caché: sin acentos, minúsculas, sin puntuación de borde y espacios colapsados.
    Los dígitos y las letras se conservan (un código distinto es otro pedido)."""
    t = unicodedata.normalize("NFKD", str(texto or ""))
    t = "".join(c for c in t if not unicodedata.combining(c)).casefold()
    t = re.sub(r"[^\w\s@./:#-]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# Lo que puede ir pegado a un valor sin cambiarlo: lo que la normalización conserva (letras, dígitos, ``@./:#-_``)
# y la puntuación de la frase. Otro signo pegado («+57…», «15%», «C++») puede ser parte del valor.
_BORDE_DE_VALOR = set(" \t\r\n,;!?¿¡()[]{}\"«»“”'‘’<>*@./:#-_")


def _consta_tal_cual(pedido: str, valor: Any) -> bool:
    """¿``valor`` aparece TAL CUAL (mayúsculas, tildes y signos) en ``pedido``, sin un signo pegado que la
    normalización borraría? Es la guarda de la caché: dos pedidos iguales al normalizar pueden llevar valores
    distintos («SKU-abc» y «SKU-ABC», «+57…» y «57…», «Peña» y «Pena»)."""
    v = str(valor)
    if not v:
        return True
    for m in re.finditer(re.escape(v), pedido):
        antes = pedido[m.start() - 1] if m.start() else " "
        despues = pedido[m.end()] if m.end() < len(pedido) else " "
        if all(c.isalnum() or c.isspace() or c in _BORDE_DE_VALOR for c in (antes, despues)):
            return True
    return False


def _slug(texto: str) -> str:
    t = unicodedata.normalize("NFKD", str(texto or ""))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")[:48] or "receta"


def _usa_query(recipe: Recipe) -> bool:
    return "{query" in recipe.to_json()


def _uso(modelo: Any) -> dict:
    try:
        u = totals_of(modelo)                 # el de ESTA corrida si el modelo lo lleva (talos._usage)
        return {"calls": int(u.get("calls", 0)), "input_tokens": int(u.get("input_tokens", 0)),
                "output_tokens": int(u.get("output_tokens", 0))}
    except Exception:  # noqa: BLE001 — un modelo sin contabilidad no tumba nada
        return {"calls": 0, "input_tokens": 0, "output_tokens": 0}


def _reiniciar_uso(modelo: Any) -> None:
    try:
        modelo.reset_usage()
    except Exception:  # noqa: BLE001
        pass


def _sumar(a: dict, b: dict) -> dict:
    return {k: int(a.get(k, 0)) + int(b.get(k, 0)) for k in ("calls", "input_tokens", "output_tokens")}


def resumen_para_describir(recipe: Recipe) -> str:
    """La receta en texto compacto para que el LLM la describa: URL, parámetros, pasos y campos (nunca valores de
    sesión: una receta solo lleva plantillas)."""
    lineas = [f"nombre: {recipe.name}", f"start_url: {recipe.start_url}", f"parametros: {list(recipe.params)}"]
    if recipe.param_patterns:
        lineas.append(f"formato de parametros (regex): {json.dumps(recipe.param_patterns, ensure_ascii=False)}")
    for i, s in enumerate(recipe.steps):
        partes = [f"{i}. {s.action}"]
        for k in ("target", "value", "url", "wait_for"):
            v = getattr(s, k, None)
            if v:
                partes.append(f"{k}={str(v)[:120]}")
        if s.submit:
            partes.append("SUBMIT")
        lineas.append(" ".join(partes))
    for f in recipe.fields:
        lineas.append(f"campo: {f.name}" + (f" ({f.description})" if getattr(f, "description", "") else ""))
    if recipe.transport is not None:
        lineas.append(f"transporte aprendido: {str(getattr(recipe.transport, 'url', ''))[:160]}")
    return "\n".join(lineas)[:6_000]


@dataclass
class Descripcion:
    """Resultado de :func:`describe_recipe`: lo propuesto y lo que no se pudo inferir (queda vacío, RN-02)."""
    description: str
    param_docs: dict
    sin_documentar: list          # parámetros de la receta sin descripción inferible
    usage: dict = field(default_factory=dict)


def describe_recipe(recipe: Recipe, model: Any) -> Descripcion:
    """UNA llamada al LLM que propone ``description`` y ``param_docs`` a partir de los pasos, campos y URL de la
    receta. No inventa: los parámetros que la receta no permite inferir quedan sin documentar y se listan en
    ``sin_documentar``; las claves que no son parámetros se descartan. Solo PROPONE: no toca la receta."""
    _reiniciar_uso(model)
    with run_scope(model):
        out = model.extract("RECETA:\n" + resumen_para_describir(recipe), DescripcionGenerada, _INSTRUCCION_DESCRIBIR)
        uso = _uso(model)
    docs = {}
    for k, v in (out.param_docs or {}).items():
        v = str(v).strip() if v is not None else ""
        if k in recipe.params and v:
            docs[k] = v
    return Descripcion(description=(out.description or "").strip(), param_docs=docs,
                       sin_documentar=[p for p in recipe.params if p not in docs], usage=uso)


# ---- la biblioteca ---------------------------------------------------------------------------------------------
@dataclass
class EntradaReceta:
    id: str
    path: Path
    recipe: Recipe
    write: bool
    uses_query: bool

    def linea(self, con_descripcion: bool = True) -> str:
        r = self.recipe
        partes = [f"id: {self.id}"]
        if con_descripcion and r.description:
            partes.append(r.description.strip())
        if r.params:
            partes.append("params: " + ", ".join(
                f"{p} ({r.param_docs[p]})" if con_descripcion and r.param_docs.get(p) else p for p in r.params))
        else:
            partes.append("params: ninguno")
        if self.uses_query:
            partes.append("usa query")
        if r.fields:
            partes.append("devuelve: " + ", ".join(f.name for f in r.fields))
        partes.append("ESCRIBE en el sitio" if self.write else "solo lectura")
        return "- " + " | ".join(partes)


@dataclass
class RutaDecidida:
    """La decisión ya validada. ``ok`` = hay receta y están todos sus parámetros."""
    ok: bool
    recipe: Optional[str] = None          # id de la receta elegida (aunque falten parámetros)
    params: dict = field(default_factory=dict)
    query: str = ""
    reason: str = ""
    missing: list = field(default_factory=list)
    candidates: list = field(default_factory=list)   # con ask_when_ambiguous: las recetas plausibles (ids)
    start_url: Optional[str] = None
    source: str = "llm"                   # "llm" | "cache"
    chosen: Optional[str] = None          # lo que el LLM eligió antes de las guardas (para medir)
    usage: dict = field(default_factory=dict)
    elapsed_ms: int = 0


class RecipeLibrary:
    """Una carpeta de recetas ``*.json`` (sin carpetas ocultas) con su catálogo para el enrutador.

    ``use_descriptions=False`` muestra al LLM solo id, parámetros y campos (para medir cuánto pesa la descripción).
    ``cache=True`` recuerda las decisiones exitosas por pedido normalizado (en memoria y, si ``persist``, en
    ``<carpeta>/.talos/decisiones.json``); la clave incluye una huella del catálogo, así que cambiar una receta
    invalida lo decidido.

    ``ask_when_ambiguous=True``: el LLM lista además las otras recetas plausibles (``alternatives``) y, si alguna es
    válida (existe y se puede correr), el código NO elige: ``ok=False`` con ``candidates`` para preguntar «¿cuál de
    estas?». ``precise_missing=True``: la instrucción pide nombrar la receta y el dato cuando solo falta un parámetro.
    Ambos apagados (por defecto) = la instrucción y el comportamiento de siempre."""

    def __init__(self, directory: "str | Path", *, use_descriptions: bool = True, cache: bool = False,
                 persist: bool = True, strict_params: bool = False,
                 ask_when_ambiguous: bool = False, precise_missing: bool = False):
        self.dir = resolver(directory)
        self.use_descriptions = bool(use_descriptions)
        self.cache = bool(cache)
        self.persist = bool(persist)
        self.strict_params = bool(strict_params)
        self.ask_when_ambiguous = bool(ask_when_ambiguous)
        self.precise_missing = bool(precise_missing)
        self._mu = threading.Lock()
        self._entradas: dict = {}
        self._huellas: dict = {}
        self._decisiones: Optional[dict] = None
        self.hits = 0

    # -- carga ----------------------------------------------------------------------------------------------
    def entries(self) -> list:
        """Las recetas válidas, ordenadas por id; relee solo las que cambiaron (fecha y tamaño)."""
        with self._mu:
            vistos: dict = {}
            if self.dir.is_dir():
                for f in sorted(self.dir.rglob("*.json")):
                    rel = f.relative_to(self.dir)
                    if any(p.startswith(".") for p in rel.parts):
                        continue
                    try:
                        st = f.stat()
                        if st.st_size > _MAX_RECETA_BYTES or not resolver(f).is_relative_to(self.dir):
                            continue
                        clave = (st.st_mtime_ns, st.st_size)
                        rid = rel.with_suffix("").as_posix()
                        previa = self._entradas.get(rid)
                        if previa is not None and self._huellas.get(rid) == clave:
                            vistos[rid] = previa
                            continue
                        r = Recipe.load(f)
                        vistos[rid] = EntradaReceta(rid, f, r, any(s.submit for s in r.steps), _usa_query(r))
                        self._huellas[rid] = clave
                    except Exception:  # noqa: BLE001 — una receta rota no tumba la biblioteca
                        continue
            self._entradas = vistos
            return [vistos[k] for k in sorted(vistos)]

    def get(self, rid: str) -> Optional[EntradaReceta]:
        self.entries()
        return self._entradas.get(str(rid or "").strip().removesuffix(".json"))

    def catalog_text(self) -> str:
        return "\n".join(e.linea(self.use_descriptions) for e in self.entries()) or "(biblioteca vacía)"

    def fingerprint(self) -> str:
        return hashlib.sha256((("D" if self.use_descriptions else "N") + self.catalog_text()).encode("utf-8")
                              ).hexdigest()[:16]

    def save(self, recipe: Recipe, rid: Optional[str] = None) -> str:
        """Guarda una receta nueva en la biblioteca (nunca pisa una existente: añade un sufijo). Devuelve su id."""
        base = _slug(rid or recipe.name)
        rid, n = base, 2
        while (self.dir / f"{rid}.json").exists():
            rid, n = f"{base}_{n}", n + 1
        self.dir.mkdir(parents=True, exist_ok=True)
        recipe.save(self.dir / f"{rid}.json")
        return rid

    # -- caché de decisiones ----------------------------------------------------------------------------------
    @property
    def state_dir(self) -> Path:
        return self.dir / _ESTADO

    def _cargar_cache(self) -> dict:
        if self._decisiones is None:
            self._decisiones = {}
            f = self.state_dir / "decisiones.json"
            if self.persist and f.is_file():
                try:
                    d = json.loads(f.read_text(encoding="utf-8"))
                    if isinstance(d, dict):
                        self._decisiones = d
                except Exception:  # noqa: BLE001 — caché ilegible = caché vacía
                    pass
        return self._decisiones

    def _guardar_cache(self) -> None:
        """Escritura atómica (temporal propio + ``os.replace``): dos procesos sobre la misma carpeta nunca dejan un
        ``decisiones.json`` a medias; el último en reemplazar gana (la caché es de mejor esfuerzo)."""
        if not self.persist or self._decisiones is None:
            return
        tmp = None
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="decisiones.", suffix=".tmp", dir=str(self.state_dir))
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(self._decisiones, ensure_ascii=False, indent=0))
            reemplazar(tmp, self.state_dir / "decisiones.json")
            tmp = None
        except OSError:
            pass
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _instruccion(self) -> str:
        return (_INSTRUCCION_RUTA + (_EXTRA_FALTA if self.precise_missing else "")
                + (_EXTRA_AMBIGUO if self.ask_when_ambiguous else ""))

    def _clave(self, pedido: str, allow_write: bool) -> str:
        return hashlib.sha256(f"{self.fingerprint()}|{int(allow_write)}|{normalizar_pedido(pedido)}".encode("utf-8")
                              ).hexdigest()

    # -- decidir ----------------------------------------------------------------------------------------------
    def decide(self, request: str, model: Any, *, allow_write: bool = False,
               use_cache: Optional[bool] = None, secret_params: Any = ()) -> RutaDecidida:
        """Elige la receta y los parámetros de ``request`` con UNA llamada a ``model.extract`` (o, con la caché,
        sin ninguna si ese pedido ya se decidió). Valida lo que devuelve el LLM; nunca adivina.

        La caché solo sirve una decisión si cada valor guardado aparece tal cual en ``request`` (si no, se
        pregunta otra vez). ``secret_params`` (nombres, como ``Config.secret_params``; ``Talos.do`` pasa los de su
        ``Config``): una decisión que lleve uno de ellos no se guarda en la caché, ni en memoria ni en
        ``decisiones.json``, y su valor se tapa en ``reason``."""
        t0 = time.monotonic()
        pedido = str(request or "").strip()
        if not pedido:
            return RutaDecidida(False, reason="pedido vacío")
        pedido = pedido[:_MAX_PEDIDO]
        usar = self.cache if use_cache is None else bool(use_cache)
        entradas = self.entries()
        if not entradas:
            return RutaDecidida(False, reason="la biblioteca no tiene recetas")
        clave = self._clave(pedido, allow_write) if usar else ""
        if usar:
            with self._mu:
                hit = self._cargar_cache().get(clave)
            if hit and self.get(hit.get("recipe")) is not None and all(
                    _consta_tal_cual(pedido, v) for v in [*(hit.get("params") or {}).values(), hit.get("query") or ""]):
                self.hits += 1
                return RutaDecidida(True, recipe=hit["recipe"], params=dict(hit.get("params") or {}),
                                    query=hit.get("query") or "", reason="decisión en caché", source="cache",
                                    chosen=hit["recipe"], usage=_sumar({}, {}),
                                    elapsed_ms=int((time.monotonic() - t0) * 1000))
        _reiniciar_uso(model)
        contenido = f"BIBLIOTECA:\n{self.catalog_text()}\n\nPEDIDO:\n{pedido}"
        with run_scope(model):
            try:
                raw = model.extract(contenido, Decision, self._instruccion())
            except Exception as exc:  # noqa: BLE001 — el LLM falló o devolvió basura: se abstiene, no adivina
                return RutaDecidida(False, reason=f"el modelo no dio una decisión válida ({type(exc).__name__})",
                                    usage=_uso(model), elapsed_ms=int((time.monotonic() - t0) * 1000))
            uso = _uso(model)
        res = self._validar(raw, pedido, allow_write)
        res.usage = uso
        res.elapsed_ms = int((time.monotonic() - t0) * 1000)
        secretos = tuple(secret_params or ())
        con_secreto = any(k in secretos for k in res.params)
        if con_secreto:
            from . import secretos as _secretos
            res.reason = _secretos.tapar(res.reason, _secretos.de_config(
                SimpleNamespace(secret_params=secretos), res.params))
        if usar and res.ok and not con_secreto:
            with self._mu:
                self._cargar_cache()[clave] = {"recipe": res.recipe, "params": res.params, "query": res.query}
                self._guardar_cache()
        return res

    def _validar(self, raw: Decision, pedido: str, allow_write: bool) -> RutaDecidida:
        elegido = (raw.recipe or "").strip() or None
        razon = (raw.reason or "").strip()[:300]
        if elegido is None:
            url = (raw.start_url or "").strip()
            url = url if re.match(r"https?://", url, re.I) and url in pedido else None   # solo una URL del pedido
            return RutaDecidida(False, reason=razon or "ninguna receta encaja con el pedido", start_url=url)
        ent = self.get(elegido)
        if ent is None:
            return RutaDecidida(False, chosen=elegido, reason=f"el modelo eligió una receta que no existe: {elegido!r}")
        if ent.write and not allow_write:
            return RutaDecidida(False, recipe=ent.id, chosen=ent.id, reason=(
                f"la receta {ent.id!r} ESCRIBE en el sitio y no está permitido (allow_write=False)"))
        if self.ask_when_ambiguous:
            otras = []
            for a in (raw.alternatives or []):
                e2 = self.get(str(a or "").strip())
                if e2 is not None and e2.id != ent.id and e2.id not in otras and (allow_write or not e2.write):
                    otras.append(e2.id)
            if otras:
                return RutaDecidida(False, chosen=ent.id, candidates=[ent.id, *otras], reason=(
                    f"el pedido es ambiguo: podría ser {', '.join(repr(c) for c in [ent.id, *otras])}"))
        r = ent.recipe
        params = {}
        for k, v in (raw.params or {}).items():
            if k in r.params and v is not None and str(v).strip():
                params[k] = str(v).strip()
        if self.strict_params:
            norm = normalizar_pedido(pedido)
            for k, v in list(params.items()):
                # El valor debe constar TAL CUAL en el pedido: «Pena» no es «Peña» ni «abc» es «ABC».
                if normalizar_pedido(v) not in norm or not _consta_tal_cual(pedido, v):
                    del params[k]
        query = (raw.query or "").strip() if ent.uses_query else ""
        falta = [p for p in r.params if p not in params]
        if ent.uses_query and not query and not r.params:
            falta.append("query")
        if falta:
            return RutaDecidida(False, recipe=ent.id, chosen=ent.id, params=params, query=query, missing=falta,
                                reason=f"faltan datos para {ent.id!r}: {', '.join(falta)}")
        for k, patron in (r.param_patterns or {}).items():
            if k in params:
                try:
                    if not _regex.matches(patron, params[k]):
                        return RutaDecidida(False, recipe=ent.id, chosen=ent.id, params=params, query=query,
                                            missing=[k], reason=f"el valor de {k!r} no tiene el formato esperado")
                except re.error:       # patrón que no compila: el formato no se puede comprobar (RN-02)
                    return RutaDecidida(False, recipe=ent.id, chosen=ent.id, params=params, query=query,
                                        missing=[k], reason=f"el formato de {k!r} no se pudo comprobar (patrón inválido)")
        return RutaDecidida(True, recipe=ent.id, chosen=ent.id, params=params, query=query, reason=razon)


# ---- resultado de Talos.do -------------------------------------------------------------------------------------
@dataclass
class DoResult:
    """Lo que devuelve ``Talos.do``: la decisión, la corrida y los tokens gastados."""
    ok: bool
    request: str
    recipe: Optional[str] = None
    params: dict = field(default_factory=dict)
    data: Any = None
    error: Optional[str] = None
    missing: list = field(default_factory=list)
    candidates: list = field(default_factory=list)   # recetas plausibles si el pedido fue ambiguo (ask_when_ambiguous)
    decision: Optional[RutaDecidida] = None
    run: Any = None                       # RunResult del runner (None si no se corrió)
    learned: bool = False                 # la receta se creó con explore en esta llamada
    usage: dict = field(default_factory=dict)
    elapsed_ms: int = 0


def do(talos: Any, request: str, *, library: RecipeLibrary, model: Any = None, allow_write: bool = False,
       learn: bool = False, cache: Optional[bool] = None, explore_steps: int = 12) -> DoResult:
    """Implementación de ``Talos.do``. Ver :meth:`talos.talos.Talos.do`."""
    from .mcp.server import rutas_ajenas
    t0 = time.monotonic()
    modelo = model or getattr(talos, "extract_model", None) or getattr(talos, "model", None)
    if modelo is None:
        return DoResult(False, request, error="Talos.do necesita un modelo (model=...)")
    dec = library.decide(request, modelo, allow_write=allow_write, use_cache=cache,
                         secret_params=getattr(getattr(talos, "config", None), "secret_params", ()) or ())
    uso = dict(dec.usage)
    aprendida = False
    if dec.recipe is None and not dec.missing and learn and dec.start_url:
        rid, nuevo_uso = _aprender(talos, request, dec.start_url, modelo, library, explore_steps)
        uso = _sumar(uso, nuevo_uso)
        if rid is None:
            return DoResult(False, request, error=f"{dec.reason}; y no se pudo aprender una receta nueva",
                            decision=dec, usage=uso, elapsed_ms=int((time.monotonic() - t0) * 1000))
        ent = library.get(rid)
        dec = RutaDecidida(True, recipe=rid, params={}, source="learned", chosen=rid,
                           reason="receta nueva aprendida con explore", usage=dec.usage)
        aprendida = True
        if ent is not None and ent.recipe.params:      # explore parametriza solo lo que se le dio: sin params aquí
            dec.ok, dec.missing = False, list(ent.recipe.params)
    if not dec.ok:
        return DoResult(False, request, recipe=dec.recipe, params=dec.params, error=dec.reason, missing=dec.missing,
                        candidates=list(dec.candidates), decision=dec, learned=aprendida, usage=uso, elapsed_ms=int((time.monotonic() - t0) * 1000))
    ent = library.get(dec.recipe)
    ajenas = rutas_ajenas(ent.recipe)
    if ajenas:
        return DoResult(False, request, recipe=dec.recipe, params=dec.params, decision=dec, usage=uso,
                        error="la ruta de un upload o la carpeta de un download la fija la receta, no los "
                              f"parámetros: {', '.join(ajenas)}")
    kw: dict = {"allow_mutation": bool(allow_write)}
    if allow_write:
        library.state_dir.mkdir(parents=True, exist_ok=True)
        kw["submit_ledger"] = library.state_dir / "submit_ledger.jsonl"
    res = talos.run_recipe(ent.recipe.copy(), dec.query, params=dec.params or None, **kw)
    return DoResult(bool(res.ok), request, recipe=dec.recipe, params=dec.params, data=res.data,
                    error=res.error, decision=dec, run=res, learned=aprendida, usage=uso,
                    elapsed_ms=int((time.monotonic() - t0) * 1000))


def _aprender(talos: Any, request: str, start_url: str, modelo: Any, library: RecipeLibrary,
              max_steps: int) -> tuple:
    """``explore`` (solo lectura) hacia el pedido, descripción generada y guardado en la biblioteca. Devuelve
    ``(id | None, uso)``. Una receta con paso ``submit`` o sin campos no se guarda."""
    from . import agent
    _reiniciar_uso(modelo)
    with run_scope(modelo):
        try:
            ex = agent.explore(request, start_url, modelo, config=talos.config, allow_mutation=False,
                               max_steps=max_steps)
        except Exception:  # noqa: BLE001 — explorar es de mejor esfuerzo
            return None, _uso(modelo)
        uso = _uso(modelo)
    rec = ex.recipe
    if not ex.ok or not rec.fields or any(s.submit for s in rec.steps):
        return None, uso
    rec.description = rec.description or request.strip()[:300]     # red de seguridad si la generación falla
    try:
        d = describe_recipe(rec, modelo)           # reinicia el conteo del modelo: se suma aparte
        uso = _sumar(uso, d.usage)
        if d.description:
            rec.description = d.description
        rec.param_docs = {**rec.param_docs, **d.param_docs}
    except Exception:  # noqa: BLE001
        pass
    return library.save(rec), uso
