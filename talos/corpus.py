"""Índice del CORPUS de recetas resueltas — el ACTIVO PROPIO del proyecto que deja autorar un portal nuevo casi sin
ejemplos: en vez de explorar a ciegas, el modo AGENTE recupera las recetas ya resueltas MÁS PARECIDAS (mismo
portal, o campos con el mismo vocabulario) y las usa como prior/few-shot. Cada portal que se resuelve engorda el
corpus → el siguiente se autora más rápido (efecto de red de datos, no de modelo).

Diseño (deliberadamente SIMPLE y EXPLICABLE — NADA de embeddings, ver RN):
  - :class:`RecipeCorpus` indexa cada :class:`~talos.recipe.Recipe` por dos claves observables:
      * **dominio**: el host de ``start_url`` (normalizado: sin esquema, sin ``www.``, sin puerto/credenciales).
      * **firma de campos**: el CONJUNTO de tokens de los labels de extracción (``Field.name`` + ``Field.description``,
        recursivo en grupos ``item_fields``) y de los ``target`` de los pasos (``Step.target``). Es la "huella"
        de vocabulario del portal: qué pide y qué lee.
  - :meth:`RecipeCorpus.retrieve` ordena por SIMILITUD = solapamiento de dominio (mismo host: sí/no) + Jaccard de
    firmas. El dominio pesa 2:1 sobre los labels (constantes ``_DOMAIN_WEIGHT``/``_LABEL_WEIGHT``): una receta del
    MISMO portal es el mejor punto de partida y no debe ser desplazada por un solape de labels alto en otra casa.
    El puntaje se normaliza a ``[0, 1]`` (1 = mismo host y labels idénticos) para que sea interpretable.

Por qué el dominio es BINARIO (mismo host o no) y no un gradiente por "dominio registrable": los portales objetivo
son ``*.co.uk`` — un heurístico ingenuo de "últimas 2 etiquetas" colapsaría TODOS los gov a un mismo dominio
(``co.uk`` es un sufijo público), un match falso. Sin lista de sufijos públicos (dependencia pesada) la única
señal HONESTA es la igualdad exacta de host (con ``www.``/puerto/esquema normalizados). RN-02 también aquí: no se
finge una precisión que no se tiene.

Persistencia: las recetas se guardan como JSON (``<id>.recipe.json``, escritura atómica ``tmp`` + ``os.replace``
como Journal/DLQ/SnapshotStore) MÁS un ``index.json`` con {host, firma} por receta — leerlo evita reparsear cada
receta al puntuar. El índice es una CACHÉ: si falta o está corrupto, se RECONSTRUYE escaneando los ``*.recipe.json``
(fail-open / self-heal — las recetas son la fuente de verdad). Reabrir el directorio recupera el corpus.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
import uuid
from pathlib import Path
from typing import Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

from ._atomico import reemplazar
from .recipe import Recipe

# El dominio pesa el DOBLE que los labels: la misma casa (portal) es la receta más reutilizable → un solape de
# labels perfecto en OTRO dominio (tope 1/3 tras normalizar) nunca desplaza a una del MISMO host (tope 2/3+).
_DOMAIN_WEIGHT = 2.0
_LABEL_WEIGHT = 1.0

# Conectores ES/EN sin valor discriminante: ensucian el Jaccard (dos recetas comparten "de/la/the" por azar).
_STOPWORDS = frozenset({
    "de", "del", "la", "el", "los", "las", "un", "una", "unos", "unas", "lo", "al",
    "y", "o", "u", "e", "en", "con", "por", "para", "su", "sus", "se",
    "the", "of", "a", "an", "to", "and", "or", "in", "on", "for", "by", "with",
})
_WORD = re.compile(r"[a-z0-9]+")

_RECIPE_SUFFIX = ".recipe.json"     # sufijo de los JSON de receta (glob de reconstrucción no toca index.json/.tmp)
_INDEX_NAME = "index.json"
_INDEX_VERSION = 1


# --- normalización / tokenización -----------------------------------------------------------------
def _strip_accents(text: str) -> str:
    """Quita diacríticos (NFKD + descarta combinantes): 'Cédula'→'Cedula', 'Número'→'Numero'. Robustez ES —
    ``drift._norm`` baja mayúsculas y colapsa espacios pero NO desacentúa, y aquí sí importa (los labels llegan
    acentuados o no según la fuente)."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def _tokens(text: Optional[str]) -> set:
    """Texto → CONJUNTO de tokens normalizados (minúsculas, sin acentos, alfanuméricos, ≥2 chars, sin stopwords).
    'Nombre del titular' → {'nombre','titular'}; 'Número de radicado' → {'numero','radicado'}. Base de la firma
    y de la consulta por labels (misma función a ambos lados → comparación simétrica)."""
    if not text:
        return set()
    norm = _strip_accents(str(text)).lower()
    return {w for w in _WORD.findall(norm) if len(w) >= 2 and w not in _STOPWORDS}


def recipe_signature(recipe: Recipe) -> set:
    """FIRMA de campos de la receta: unión de tokens de los labels de extracción (``Field.name`` +
    ``Field.description``, recursivo en ``item_fields`` de los grupos) y de los ``target`` de los pasos.

    Es la huella de VOCABULARIO del portal (qué lee y qué toca), no su estructura exacta: dos portales que
    consultan por "cédula" y leen "estado/vigencia" comparten firma aunque su HTML no se parezca en nada. Los
    ``login_steps`` se excluyen a propósito (vocabulario de autenticación genérico: usuario/contraseña/ingresar —
    ruido que no distingue portales)."""
    toks: set = set()

    def _field(f) -> None:
        toks.update(_tokens(getattr(f, "name", None)))
        toks.update(_tokens(getattr(f, "description", None)))
        for sub in (getattr(f, "item_fields", None) or []):
            _field(sub)

    for f in (recipe.fields or []):
        _field(f)
    for s in (recipe.steps or []):
        toks.update(_tokens(getattr(s, "target", None)))
    return toks


# --- dominio / host --------------------------------------------------------------------------------
def _host_of(domain_or_url: Optional[str]) -> str:
    """Extrae el host normalizado de una URL o de un host pelado. 'https://WWW.Example.com:8443/x?y' → 'example.com';
    'sub.example.com/path' → 'sub.example.com'. Normaliza: minúsculas, quita esquema, credenciales, puerto y el
    prefijo 'www.' (para que ``www.x`` y ``x`` casen). Vacío/None → '' (nunca casa)."""
    s = (domain_or_url or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        s = urlsplit(s).netloc
    else:
        s = s.split("/", 1)[0]      # host pelado que puede traer path detrás
    s = s.split("@")[-1]            # descarta user:pass@
    s = s.split(":", 1)[0]         # descarta :puerto
    if s.startswith("www."):
        s = s[4:]
    return s


def _domain_score(query_host: str, recipe_host: str) -> float:
    """Solapamiento de dominio: BINARIO (mismo host normalizado → 1.0, si no → 0.0). Ver la nota del módulo sobre
    por qué NO hay gradiente por 'dominio registrable' (``co.uk`` es sufijo público)."""
    if not query_host or not recipe_host:
        return 0.0
    return 1.0 if query_host == recipe_host else 0.0


def _jaccard(a: set, b: set) -> float:
    """Índice de Jaccard |A∩B| / |A∪B| ∈ [0, 1]. Conjunto vacío a cualquier lado → 0.0 (sin evidencia de solape)."""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / len(a | b)


# --- persistencia atómica --------------------------------------------------------------------------
def _atomic_write_text(path: Path, text: str) -> None:
    """Escribe ``text`` de forma atómica (``tmp`` + ``os.replace``, patrón de Journal/DLQ/SnapshotStore): un lector
    concurrente ve el archivo viejo COMPLETO o el nuevo COMPLETO, jamás uno a medias."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Tmp ÚNICO por escritura (pid+uuid), MISMO patrón que proxypool._save_pins: un tmp FIJO ('<path>.tmp') hacía
    # que dos add() concurrentes sobre el mismo corpus_dir se pisaran el MISMO archivo → index.json torn (parse
    # falla) o pérdida de la entrada del otro escritor / FileNotFoundError en su os.replace. Un nombre único por
    # escritura elimina la colisión. El sufijo '.tmp-*' NO casa el glob '*.recipe.json' de reconstrucción.
    tmp = Path(str(path) + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        tmp.write_text(text, encoding="utf-8")
        reemplazar(tmp, path)
    except Exception:
        try:
            tmp.unlink()                                   # limpiar el temporal si algo falló antes del replace
        except Exception:  # noqa: BLE001
            pass
        raise


def _recipe_id(recipe: Recipe) -> str:
    """Identidad estable de una receta en el corpus = sha256(nombre + start_url)[:16]. Re-autorar el MISMO portal
    (mismo nombre y url) ACTUALIZA su entrada en vez de duplicarla — el corpus guarda la mejor versión por portal.
    Portales distintos → ids distintos (difieren en url o nombre)."""
    # Codificación INYECTIVA: concatenar con '\n' NO lo es (name='a', url='b\nc' colisiona con name='a\nb', url='c'
    # → mismo basis → mismo id → una receta pisa a la otra). json.dumps de la LISTA escapa cualquier '\n'/comilla
    # interna, de modo que (name, start_url) mapea de forma única al basis y por tanto al id.
    basis = json.dumps([recipe.name, recipe.start_url], ensure_ascii=False)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _valid_entry(v) -> bool:
    """¿La entrada de índice tiene la estructura MÍNIMA real? Antes era demasiado laxa: ``{}`` o ``{'id':x}``
    pasaban (host/signature caían a los defaults ''/[]), así que una entrada mutilada superaba el gate de
    sincronía de ``_load`` y OCULTABA esa receta de ``retrieve`` (host='' → score 0) sin gatillar el self-heal
    'índice corrupto → reconstruir'. Ahora se exige id + host NO vacío + signature lista de str: cualquier entrada
    que no cumpla devuelve False → fuerza ``_rebuild`` desde los ``.recipe.json`` de disco."""
    if not isinstance(v, dict):
        return False
    if not v.get("id"):                                  # id ausente/vacío → entrada mutilada
        return False
    # Exigir que las claves ESTÉN PRESENTES (no aceptar el default de .get): una entrada real (via _entry) SIEMPRE
    # trae 'host' y 'signature'; ``{}`` o ``{'id':x}`` NO → se rechazan y fuerzan el _rebuild self-heal. Se admite
    # host='' (una receta sin start_url es legítima) — lo que se ataja es la entrada a la que le FALTAN los campos.
    if "host" not in v or not isinstance(v.get("host"), str):
        return False
    sig = v.get("signature")
    return isinstance(sig, list) and all(isinstance(x, str) for x in sig)


class RecipeCorpus:
    """Corpus PERSISTENTE de recetas resueltas, indexado para recuperación por similitud (dominio + firma de
    campos). Fuente de verdad = los ``<id>.recipe.json``; ``index.json`` es una caché reconstruible.

    Uso::

        corpus = RecipeCorpus("./.talos/corpus")
        corpus.add(receta_resuelta)                       # indexa + persiste
        for receta, score in corpus.retrieve(domain="https://portal.example.org", labels=["cedula", "estado"]):
            ...                                            # las más parecidas primero (few-shot para autorar)

    Best-effort para el CALLER: los métodos escriben/leen disco y pueden fallar (permisos, corrupción). El
    cableado opt-in en los modos de autoría DEBE envolver ``add`` en try/except para que engordar el corpus NUNCA
    tumbe el run principal (degradar limpio). ``retrieve`` sí es tolerante internamente (índice corrupto → se
    reconstruye; receta ilegible → se omite)."""

    def __init__(self, directory: "str | Path"):
        self.dir = Path(directory)
        # Índice en memoria: id -> {"id","name","start_url","host","signature":[tokens ordenados]}.
        self._entries: dict = {}
        # Serializa el read-modify-write de add() DENTRO de un mismo proceso (dos hilos escribiendo el índice a la
        # vez). Entre PROCESOS el aislamiento lo da el tmp único de _atomic_write_text + el self-heal de _load.
        self._lock = threading.Lock()
        self._load()

    # --- rutas -------------------------------------------------------------------------------------
    @property
    def _index_path(self) -> Path:
        return self.dir / _INDEX_NAME

    def _recipe_path(self, rid: str) -> Path:
        return self.dir / f"{rid}{_RECIPE_SUFFIX}"

    # --- carga / reconstrucción --------------------------------------------------------------------
    def _entry(self, recipe: Recipe, rid: str) -> dict:
        return {
            "id": rid,
            "name": recipe.name,
            "start_url": recipe.start_url,
            "host": _host_of(recipe.start_url),
            "signature": sorted(recipe_signature(recipe)),
        }

    def _recipe_file_ids(self) -> set:
        """Ids (stems) de los ``<id>.recipe.json`` presentes en disco — la FUENTE DE VERDAD del corpus."""
        ids: set = set()
        if self.dir.exists():
            for p in self.dir.glob(f"*{_RECIPE_SUFFIX}"):
                ids.add(p.name[: -len(_RECIPE_SUFFIX)])
        return ids

    def _disk_index_entries(self) -> Optional[dict]:
        """Lee las entradas del ``index.json`` de DISCO. Devuelve el dict de entradas válidas, o ``None`` si el
        índice falta o no parsea (el caller decide reconstruir)."""
        if not self._index_path.exists():
            return None
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — índice ilegible
            return None
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, dict):
            return None
        return {k: v for k, v in entries.items() if _valid_entry(v)}

    def _scan_recipes(self) -> dict:
        """Reconstruye las entradas escaneando los ``<id>.recipe.json`` (fuente de verdad). Receta ilegible → se
        OMITE (no aborta). El id se RECALCULA canónico (no se confía en el nombre del archivo)."""
        entries: dict = {}
        if self.dir.exists():
            for p in sorted(self.dir.glob(f"*{_RECIPE_SUFFIX}")):
                try:
                    recipe = Recipe.from_json(p.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001 — receta corrupta → omitir
                    continue
                rid = _recipe_id(recipe)
                entries[rid] = self._entry(recipe, rid)
        return entries

    def _load(self) -> None:
        """Carga el índice de disco. Si existe, parsea Y está SINCRONIZADO con los ``*.recipe.json`` presentes →
        lo usa. Si falta, está corrupto, o quedó DESINCRONIZADO (una receta existe en disco pero no en el índice,
        p.ej. porque otra instancia pisó el índice con un read-modify-write sin merge) → RECONSTRUYE desde las
        recetas (fail-open / self-heal: la caché nunca es la fuente de verdad)."""
        entries = self._disk_index_entries()
        if entries is not None and set(entries.keys()) == self._recipe_file_ids():
            self._entries = entries
            return
        self._rebuild()

    def _rebuild(self) -> None:
        """Reconstruye el índice escaneando los ``<id>.recipe.json`` del directorio (self-heal ante índice
        perdido/corrupto/desincronizado) y lo re-persiste."""
        self._entries = self._scan_recipes()
        self._persist_index()

    def _persist_index(self) -> None:
        try:
            payload = {"version": _INDEX_VERSION, "entries": self._entries}
            _atomic_write_text(self._index_path, json.dumps(payload, ensure_ascii=False, indent=2))
        except Exception:  # noqa: BLE001 — persistir el índice es best-effort (se reconstruye al reabrir)
            pass

    def _load_recipe(self, rid: str) -> Optional[Recipe]:
        try:
            return Recipe.from_json(self._recipe_path(rid).read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — archivo ausente/corrupto → sin receta (el caller lo omite)
            return None

    # --- API ---------------------------------------------------------------------------------------
    def add(self, recipe: Recipe) -> str:
        """Indexa ``recipe`` por dominio y firma de campos, y la PERSISTE (JSON + índice). Devuelve su id. Re-añadir
        el mismo portal (mismo nombre + start_url) ACTUALIZA la entrada (no duplica). Escribe primero la receta y
        luego el índice: si el proceso muere en medio, un ``_rebuild`` al reabrir reconcilia desde las recetas."""
        if not isinstance(recipe, Recipe):
            raise TypeError(f"add() espera un Recipe, recibió {type(recipe).__name__}")
        rid = _recipe_id(recipe)
        _atomic_write_text(self._recipe_path(rid), recipe.to_json())   # fuente de verdad primero
        # Read-modify-write sobre el índice de DISCO (no sobre el _entries en memoria, que se cargó una vez en
        # __init__ y pudo quedar RANCIO si otra instancia/apertura escribió entretanto). Volcar el _entries en
        # memoria pisaría las entradas que esa otra instancia añadió (perdiéndolas del índice aunque su
        # .recipe.json siga en disco). Re-leemos el índice actual, fusionamos SÓLO la clave nueva y re-persistimos.
        # Si el índice de disco falta/corrompe, se cae a escanear las recetas (nunca se pierde lo ya persistido).
        # El lock serializa este RMW entre hilos del MISMO proceso (evita last-writer-wins del índice en memoria).
        with self._lock:
            merged = self._disk_index_entries()
            if merged is None:
                merged = self._scan_recipes()
            merged[rid] = self._entry(recipe, rid)
            self._entries = merged
            self._persist_index()
        return rid

    def retrieve(self, *, domain: Optional[str] = None,
                 labels: Optional[Iterable[str]] = None,
                 top: Optional[int] = 5) -> List[Tuple[Recipe, float]]:
        """Recupera las recetas MÁS PARECIDAS a un portal descrito por su ``domain`` y/o sus ``labels`` (los
        campos que quieres extraer). Devuelve ``[(Recipe, score)]`` ordenado por ``score`` DESC (∈ [0, 1]).

        - ``domain``: URL o host del portal nuevo (se normaliza el host). Mismo host suma el componente de dominio.
        - ``labels``: iterable de labels/campos deseados (o un str suelto). Se tokenizan igual que la firma y se
          comparan por Jaccard con la firma de cada receta.
        - ``top``: corta a las N mejores (``None`` = sin límite).

        Si se da algún criterio (dominio o labels), las recetas con solape CERO se descartan (no son "parecidas");
        sin ningún criterio, se listan todas con score 0 (orden estable por nombre). Empates: por nombre e id
        (determinista). Cada receta se recarga fresca de disco (objetos independientes, sin aliasing)."""
        query_host = _host_of(domain) if domain else ""
        if isinstance(labels, str):
            labels = [labels]
        query_tokens: set = set()
        for lb in (labels or []):
            query_tokens |= _tokens(lb)
        has_criteria = bool(query_host or query_tokens)

        # Referencia LOCAL al dict de entradas: ``add()`` (u otro proceso vía ``_disk_index_entries``) puede
        # REBINDEAR ``self._entries`` a un dict nuevo entre la iteración y el sort. Si el dict nuevo ya no
        # contiene un rid que quedó en ``scored``, releer ``self._entries[rid]`` en la clave del sort lanzaría
        # KeyError y tumbaría ``retrieve``. Fijando ``entries`` una vez, iteración y ordenamiento ven la MISMA
        # foto coherente (add solo rebindea, nunca muta el dict viejo in-place).
        entries = self._entries
        scored: List[Tuple[str, float]] = []
        for rid, entry in entries.items():
            ds = _domain_score(query_host, entry.get("host", "")) if query_host else 0.0
            ls = _jaccard(query_tokens, set(entry.get("signature") or ())) if query_tokens else 0.0
            raw = _DOMAIN_WEIGHT * ds + _LABEL_WEIGHT * ls
            score = round(raw / (_DOMAIN_WEIGHT + _LABEL_WEIGHT), 6)   # normalizado a [0, 1]
            if has_criteria and score <= 0.0:
                continue                                   # criterio dado pero sin solape → no es "parecida"
            scored.append((rid, score))

        # Orden: score DESC; empates por nombre e id → determinista y estable entre reaperturas.
        scored.sort(key=lambda t: (-t[1], entries[t[0]].get("name", ""), t[0]))
        if top is not None:
            scored = scored[:max(0, int(top))]

        out: List[Tuple[Recipe, float]] = []
        for rid, score in scored:
            recipe = self._load_recipe(rid)
            if recipe is not None:                         # receta ilegible → se omite (no rompe la recuperación)
                out.append((recipe, score))
        return out

    # --- introspección -----------------------------------------------------------------------------
    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, recipe) -> bool:
        rid = recipe if isinstance(recipe, str) else _recipe_id(recipe)
        return rid in self._entries

    def ids(self) -> List[str]:
        return list(self._entries.keys())
