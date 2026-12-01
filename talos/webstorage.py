"""Almacenamiento web (``localStorage``/``sessionStorage``) en el traspaso navegador↔HTTP. Todo opt-in.

Por qué existe: muchas SPA guardan el token de acceso en ``localStorage`` o ``sessionStorage`` y lo mandan con
``Authorization: Bearer``. Con solo cookies, la vía HTTP de esas SPA recibe 401. Con este módulo una
:class:`~talos.cookiesession.TalosSession` puede:

  1. **capturar** el almacenamiento POR ORIGEN de un contexto (:func:`capture_from_context`): ``localStorage`` con
     ``context.storage_state()`` y ``sessionStorage`` con ``page.evaluate`` en las páginas abiertas (es de cada
     pestaña: sin una página abierta del origen no hay de dónde leerlo);
  2. **convertir UNA clave en UNA cabecera** con una regla EXPLÍCITA (:class:`StorageBinding`,
     :meth:`TalosSession.bind_storage_header`). La cabecera viaja SOLO a peticiones del mismo origen de la regla o
     de los orígenes que quien llama lista en ``scope``, y NUNCA después de que una redirección o un autoenvío saque
     la cadena del origen de la petición (lo aplica :func:`talos.httpflow.send`, como el navegador quita
     ``Authorization`` en una redirección a otro origen);
  3. **devolver al navegador** un valor renovado por HTTP (:func:`write_to_context`) con compare-and-set: si el
     navegador lo cambió entretanto, gana el del navegador (no se pisa un token más nuevo);
  4. **guardarse cifrada** (:func:`seal`/:func:`unseal`): DPAPI en Windows; sin DPAPI, AES-256-GCM con la clave de
     sellado (:mod:`talos.seal`) y, sin clave, solo con ``allow_plaintext=True`` y con aviso.

No adivina: no hay detección automática de tokens. :func:`candidates` solo LISTA claves que parecen tokens (JWT,
``access_token``…) sin mandar nada ni mostrar valores. Los VALORES no van a ``repr`` (:class:`WebStorageState` solo
muestra conteos), ni a los logs (solo conteos), ni al WARC: las cabeceras que la sesión inyecta quedan en
``resp.talos.secret_headers`` y :mod:`talos.warc` las censura. Lo que el servidor devuelva en el CUERPO (un token
renovado en un JSON) es contenido de la respuesta: si quien llama guarda ese cuerpo como evidencia, va en ella.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import tempfile
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

AREAS = ("localStorage", "sessionStorage")
AREA_IDB = "indexedDB"        # opt-in (``indexed_db=True``): un registro = una "clave" ``idb_key(base, almacén, clave)``
AREAS_TODAS = AREAS + (AREA_IDB,)
_MAX_VALOR = 1 << 20          # 1 MiB por valor (la cuota de localStorage ronda 5 MiB por origen)
_MAX_CLAVES = 5000            # por origen y área: una página hostil no infla la memoria sin fin
_MAX_IDB_BYTES = 32 << 20     # IndexedDB crudo por origen (JSON de Playwright); lo que pase se omite y se cuenta

# Cabeceras que una regla NO puede fijar: las maneja Talos o el cliente, o irían a otro destinatario (el proxy).
_CABECERAS_PROHIBIDAS = frozenset({"cookie", "host", "content-length", "transfer-encoding", "connection",
                                   "proxy-authorization", "upgrade", "te", "trailer", "keep-alive"})
_RE_NOMBRE_CABECERA = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")      # token de RFC 9110
_RE_ESQUEMA = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")

_log = logging.getLogger("talos.webstorage")


# ---- orígenes ------------------------------------------------------------------------------------------------
def origin_of(url: Any) -> Optional[str]:
    """Origen normalizado ``esquema://host[:puerto]`` de una URL http(s) (host en minúsculas, puerto por defecto
    omitido), o ``None`` si no es http(s) o no se puede leer. Nunca lanza."""
    try:
        p = urlsplit(str(url or "").strip())
        esquema = (p.scheme or "").lower()
        if esquema not in ("http", "https"):
            return None
        host = (p.hostname or "").lower()
        if not host:
            return None
        puerto = p.port
    except (ValueError, TypeError):
        return None
    if ":" in host:
        host = f"[{host}]"
    if puerto is None or puerto == (443 if esquema == "https" else 80):
        return f"{esquema}://{host}"
    return f"{esquema}://{host}:{puerto}"


def parse_origin(origin: Any) -> str:
    """Origen estricto para una regla: ``esquema://host[:puerto]`` http(s), sin credenciales, ruta, query ni
    fragmento. ``ValueError`` si no lo es (el mensaje no repite el valor: podría llevar credenciales)."""
    s = str(origin or "").strip()
    try:
        p = urlsplit(s)
        malo = bool(p.username or p.password or p.query or p.fragment or p.path not in ("", "/"))
    except (ValueError, TypeError):
        malo = True
    o = None if malo else origin_of(s)
    if o is None:
        raise ValueError("origen inválido: se espera esquema://host[:puerto] http(s), sin ruta, query ni "
                         "credenciales")
    return o


# ---- reglas clave → cabecera ---------------------------------------------------------------------------------
def _ruta_json(json_path: Any) -> Optional[Tuple[str, ...]]:
    if json_path is None:
        return None
    if isinstance(json_path, str):
        partes = tuple(json_path.split("."))
    elif isinstance(json_path, (list, tuple)):
        partes = tuple(str(x) for x in json_path)
    else:
        raise TypeError("json_path: cadena con puntos ('auth.access_token') o lista de segmentos")
    if not partes or any(not x for x in partes):
        raise ValueError("json_path: sin segmentos vacíos")
    return partes


@dataclass(frozen=True)
class StorageBinding:
    """Regla EXPLÍCITA de quien llama: el valor de ``key`` (en ``area``, o en ``localStorage`` y si no en
    ``sessionStorage``) del ``origin`` va como ``header: <scheme> <token>`` a las peticiones cuyo origen está en
    ``scope`` (que siempre incluye ``origin``). Sin valores: su ``repr`` es seguro."""
    origin: str
    key: str
    header: str = "Authorization"
    scheme: Optional[str] = "Bearer"
    json_path: Optional[Tuple[str, ...]] = None
    area: Optional[str] = None
    scope: Tuple[str, ...] = ()

    @classmethod
    def make(cls, origin: Any, key: Any, *, header: str = "Authorization", scheme: Optional[str] = "Bearer",
             json_path: Any = None, area: Optional[str] = None,
             scope: Optional[Iterable[Any]] = None) -> "StorageBinding":
        o = parse_origin(origin)
        if not isinstance(key, str) or not key:
            raise ValueError("key: nombre de la clave del almacenamiento (cadena no vacía)")
        h = str(header or "").strip()
        if not _RE_NOMBRE_CABECERA.match(h) or h.lower() in _CABECERAS_PROHIBIDAS:
            raise ValueError("header: nombre de cabecera inválido o reservado (Cookie, Host, Proxy-Authorization…)")
        esq = (str(scheme).strip() or None) if scheme is not None else None
        if esq is not None and not _RE_ESQUEMA.match(esq):
            raise ValueError("scheme: un token sin espacios ('Bearer', 'Token') o None para el valor crudo")
        if area is not None and area not in AREAS_TODAS:
            raise ValueError(f"area: una de {AREAS_TODAS} o None")
        if area == AREA_IDB and _parse_idb_key(key) is None:
            raise ValueError("key de indexedDB: usa idb_key(base, almacén, clave)")
        alcance = [o]
        for x in scope or ():
            ox = parse_origin(x)
            if ox not in alcance:
                alcance.append(ox)
        return cls(origin=o, key=key, header=h, scheme=esq, json_path=_ruta_json(json_path), area=area,
                   scope=tuple(alcance))


def _valor_cabecera_ok(v: str) -> bool:
    """ASCII imprimible (sin CR/LF/NUL ni otros de control): un valor del almacenamiento no inyecta cabeceras."""
    return bool(v) and all(0x20 <= ord(c) <= 0x7E for c in v)


def extract_json(valor: Optional[str], ruta: Optional[Tuple[str, ...]], idb: bool = False) -> Optional[str]:
    """La cadena en ``ruta`` dentro del JSON ``valor`` (``None`` = el valor tal cual). ``None`` si el valor no es
    JSON, la ruta no existe o no termina en una cadena no vacía (RN-02: no se inventa un token). Con ``idb`` el
    valor es la vista JSON de un registro de IndexedDB: sin ``ruta`` solo vale si el registro ES una cadena."""
    if valor is None:
        return None
    if ruta is None and idb:
        try:
            doc0 = json.loads(valor)
        except (ValueError, TypeError):
            return None
        return doc0 if isinstance(doc0, str) and doc0 else None
    if ruta is None:
        return valor or None
    try:
        doc: Any = json.loads(valor)
    except (ValueError, TypeError):
        return None
    for seg in ruta:
        if isinstance(doc, dict) and seg in doc:
            doc = doc[seg]
        elif isinstance(doc, list) and seg.isdigit() and int(seg) < len(doc):
            doc = doc[int(seg)]
        else:
            return None
    return doc if isinstance(doc, str) and doc else None


def _poner_json(valor: Optional[str], ruta: Tuple[str, ...], nuevo: str) -> str:
    """``valor`` (JSON) con ``nuevo`` en ``ruta``; crea los objetos intermedios que falten. ``ValueError`` si el
    valor existe y no es un objeto JSON, o la ruta pasa por algo que no es un objeto/lista."""
    if valor is None:
        doc: Any = {}
    else:
        try:
            doc = json.loads(valor)
        except (ValueError, TypeError):
            raise ValueError("el valor actual no es JSON: no se puede fijar json_path") from None
    raiz = doc
    for i, seg in enumerate(ruta):
        ultimo = i == len(ruta) - 1
        if isinstance(doc, dict):
            if ultimo:
                doc[seg] = nuevo
            else:
                doc = doc.setdefault(seg, {})
        elif isinstance(doc, list) and seg.isdigit() and int(seg) < len(doc):
            if ultimo:
                doc[int(seg)] = nuevo
            else:
                doc = doc[int(seg)]
        else:
            raise ValueError("json_path no apunta dentro de un objeto JSON")
    # Separadores compactos y sin escapar no-ASCII: lo mismo que ``JSON.stringify`` en el navegador.
    return json.dumps(raiz, ensure_ascii=False, separators=(",", ":"))


# ---- IndexedDB (opt-in) ----------------------------------------------------------------------------------------
# Playwright (``storage_state(indexed_db=True)``) da, por origen, bases → almacenes → registros. Un registro trae
# ``value`` (JSON puro) o ``valueEncoded`` (serialización de Playwright: objetos ``o``, listas ``a``, ``d`` fecha,
# ``ta`` arreglo tipado…) y ``key`` (o ``keyEncoded``; en un almacén con ``keyPath`` la clave va dentro del valor).
# Talos guarda ese estado CRUDO (para reponerlo en un contexto nuevo) y una VISTA JSON de cada registro, que es lo
# que usan las reglas. Lo que Playwright no serializa NO viaja: Blob, Map, Set y ArrayBuffer llegan como ``{}``;
# arreglos tipados, RegExp, Error y bigint no tienen vista (``null``); una fecha es su cadena ISO en la vista.
def idb_key(database: str, store: str, key: Any) -> str:
    """Identificador (``key`` de la regla) de un registro de IndexedDB: ``[base, almacén, clave]`` en JSON. La clave es
    una cadena, un número o una lista de ellos (las claves de fecha o binarias no viajan)."""
    return json.dumps([database, store, key], ensure_ascii=False, separators=(",", ":"))


def _clave_ok(k: Any) -> bool:
    if isinstance(k, bool):
        return False
    if isinstance(k, (str, int, float)):
        return True
    return isinstance(k, list) and bool(k) and all(_clave_ok(x) and not isinstance(x, list) for x in k)


def _parse_idb_key(ident: Any) -> Optional[Tuple[str, str, Any]]:
    try:
        d, s, k = json.loads(ident)
    except (ValueError, TypeError):
        return None
    return (d, s, k) if isinstance(d, str) and isinstance(s, str) and d and s and _clave_ok(k) else None


def _vista(v: Any, refs: Optional[dict] = None, vivos: Optional[set] = None, prof: int = 0) -> Any:
    """Vista JSON de un valor serializado por Playwright. Lo que no es JSON da ``None``; un ciclo, ``None``."""
    if prof > 64:
        return None
    if v is None or isinstance(v, (str, bool, int)):                 # primitivos: Playwright los deja tal cual
        return v
    if isinstance(v, float):
        return None if v != v or v in (float("inf"), float("-inf")) else v
    if not isinstance(v, dict):
        return None
    refs = {} if refs is None else refs
    vivos = set() if vivos is None else vivos
    for c in ("n", "s", "b"):
        if c in v:
            x = v[c]
            return None if isinstance(x, float) and (x != x or x in (float("inf"), float("-inf"))) else x
    if "d" in v or "u" in v:
        return v.get("d", v.get("u")) if isinstance(v.get("d", v.get("u")), str) else None
    if "ref" in v:
        return refs.get(v["ref"])
    ident = v.get("id")
    if "a" in v and isinstance(v["a"], list):
        if ident in vivos:
            return None
        vivos.add(ident)
        out_a = [_vista(x, refs, vivos, prof + 1) for x in v["a"]]
        vivos.discard(ident)
        refs[ident] = out_a
        return out_a
    if "o" in v and isinstance(v["o"], list):
        if ident in vivos:
            return None
        vivos.add(ident)
        out_o: Dict[str, Any] = {}
        for par in v["o"]:
            if isinstance(par, dict) and isinstance(par.get("k"), str):
                out_o[par["k"]] = _vista(par.get("v"), refs, vivos, prof + 1)
        vivos.discard(ident)
        refs[ident] = out_o
        return out_o
    return None


def _valor_registro(reg: Mapping) -> Tuple[bool, Any]:
    if "value" in reg:
        return True, reg["value"]
    if "valueEncoded" in reg:
        return True, _vista(reg["valueEncoded"])
    return False, None


def _clave_registro(reg: Mapping, key_path: Any, valor: Any) -> Tuple[bool, Any]:
    if "key" in reg:
        return _clave_ok(reg["key"]), reg["key"]
    if "keyEncoded" in reg or key_path in (None, "", []):
        return False, None
    try:
        if isinstance(key_path, str):
            partes = [key_path]
        else:
            partes = list(key_path)
        vals = []
        for kp in partes:
            doc = valor
            for seg in kp.split("."):
                doc = doc[seg]
            vals.append(doc)
    except (KeyError, TypeError, AttributeError):
        return False, None
    k = vals[0] if isinstance(key_path, str) else vals
    return _clave_ok(k), k


def vistas_idb(bases: Any) -> Dict[str, str]:
    """``{idb_key: JSON del valor}`` de los registros de las bases (formato de Playwright) que tienen vista; los
    de clave no JSON o con más de 1 MiB se omiten."""
    out: Dict[str, str] = {}
    for db in bases if isinstance(bases, list) else []:
        if not isinstance(db, Mapping) or not isinstance(db.get("name"), str):
            continue
        for st in db.get("stores") or []:
            if not isinstance(st, Mapping) or not isinstance(st.get("name"), str):
                continue
            for reg in st.get("records") or []:
                if not isinstance(reg, Mapping):
                    continue
                hay, valor = _valor_registro(reg)
                ok, k = _clave_registro(reg, st.get("keyPath"), valor)
                if not hay or not ok:
                    continue
                try:
                    txt = json.dumps(valor, ensure_ascii=False, separators=(",", ":"))
                except (TypeError, ValueError):
                    continue
                if len(txt) <= _MAX_VALOR and len(out) < _MAX_CLAVES:
                    out[idb_key(db["name"], st["name"], k)] = txt
    return out


def _cabe_idb(bases: Any) -> Tuple[list, int]:
    """Bases dentro del tope de tamaño por origen: ``(bases, almacenes omitidos)``."""
    if not isinstance(bases, list):
        return [], 0
    usados, omitidos, out = 0, 0, []
    for db in bases:
        if not isinstance(db, Mapping) or not isinstance(db.get("name"), str):
            continue
        nuevo = dict(db)
        nuevo["stores"] = []
        for st in db.get("stores") or []:
            try:
                n = len(json.dumps(st, ensure_ascii=False, separators=(",", ":")))
            except (TypeError, ValueError):
                omitidos += 1
                continue
            if usados + n > _MAX_IDB_BYTES:
                omitidos += 1
                continue
            usados += n
            nuevo["stores"].append(st)
        out.append(nuevo)
    return out, omitidos


_AUSENTE = object()


def _hojas_distintas(a: Any, b: Any, ruta: tuple = ()) -> Iterable[Tuple[tuple, Any, Any]]:
    """``(ruta, antes, después)`` de las hojas que difieren entre dos vistas JSON (``_AUSENTE`` si no existe)."""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in list(a) + [x for x in b if x not in a]:
            if k not in b:
                yield ruta + (k,), a[k], _AUSENTE
            elif k not in a:
                yield ruta + (k,), _AUSENTE, b[k]
            else:
                yield from _hojas_distintas(a[k], b[k], ruta + (k,))
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            yield from _hojas_distintas(x, y, ruta + (i,))
    elif a != b:
        yield ruta, a, b


_ids_codif = iter(range(1_000_000, 1 << 40))


def _codificar(v: Any) -> Any:
    """Valor JSON → serialización de Playwright (para reponer una hoja renovada en el estado crudo)."""
    if v is None:
        return {"v": "null"}
    if isinstance(v, (bool, int, float, str)):                       # primitivos: tal cual, como los da Playwright
        return v
    if isinstance(v, list):
        return {"a": [_codificar(x) for x in v], "id": next(_ids_codif)}
    return {"o": [{"k": str(k), "v": _codificar(x)} for k, x in v.items()], "id": next(_ids_codif)}


def _poner_en_registro(reg: dict, ruta: tuple, nuevo: Any) -> None:
    """Fija (o borra con ``_AUSENTE``) la hoja ``ruta`` en el registro CRUDO de Playwright, sea ``value`` o
    ``valueEncoded``. Lo que no se puede ubicar se deja como está."""
    if not ruta:
        if nuevo is not _AUSENTE:
            reg.pop("valueEncoded", None)
            reg["value"] = nuevo
        return
    if "valueEncoded" in reg:
        nodo = reg["valueEncoded"]
        for i, seg in enumerate(ruta):
            ultimo = i == len(ruta) - 1
            if not isinstance(nodo, dict):
                return
            if "o" in nodo and isinstance(seg, str):
                par = next((p for p in nodo["o"] if p.get("k") == seg), None)
                if ultimo:
                    if nuevo is _AUSENTE:
                        if par is not None:
                            nodo["o"].remove(par)
                    elif par is not None:
                        par["v"] = _codificar(nuevo)
                    else:
                        nodo["o"].append({"k": seg, "v": _codificar(nuevo)})
                    return
                if par is None:
                    if nuevo is _AUSENTE:
                        return
                    par = {"k": seg, "v": {"o": [], "id": next(_ids_codif)}}
                    nodo["o"].append(par)
                nodo = par["v"]
            elif "a" in nodo and isinstance(seg, int) and 0 <= seg < len(nodo["a"]):
                if ultimo:
                    if nuevo is not _AUSENTE:
                        nodo["a"][seg] = _codificar(nuevo)
                    return
                nodo = nodo["a"][seg]
            else:
                return
        return
    nodo = reg.get("value")
    for i, seg in enumerate(ruta):
        ultimo = i == len(ruta) - 1
        if isinstance(nodo, dict) and isinstance(seg, str):
            if ultimo:
                if nuevo is _AUSENTE:
                    nodo.pop(seg, None)
                else:
                    nodo[seg] = nuevo
                return
            if seg not in nodo:
                if nuevo is _AUSENTE:
                    return
                nodo[seg] = {}
            nodo = nodo[seg]
        elif isinstance(nodo, list) and isinstance(seg, int) and 0 <= seg < len(nodo):
            if ultimo:
                if nuevo is not _AUSENTE:
                    nodo[seg] = nuevo
                return
            nodo = nodo[seg]
        else:
            return


def aplicar_renovado_idb(bases: list, ident: str, previo: Optional[str], nuevo: Optional[str]) -> None:
    """Aplica en ``bases`` (CRUDO, se modifica) el cambio ``previo → nuevo`` (vistas JSON) del registro ``ident``."""
    p = _parse_idb_key(ident)
    if p is None or nuevo is None or previo is None:
        return
    try:
        a, b = json.loads(previo), json.loads(nuevo)
    except ValueError:
        return
    for db in bases:
        if db.get("name") != p[0]:
            continue
        for st in db.get("stores") or []:
            if st.get("name") != p[1]:
                continue
            for reg in st.get("records") or []:
                hay, valor = _valor_registro(reg)
                ok, k = _clave_registro(reg, st.get("keyPath"), valor)
                if hay and ok and k == p[2]:
                    for ruta, _x, y in _hojas_distintas(a, b):
                        _poner_en_registro(reg, ruta, y)
                    return


# ---- estado ----------------------------------------------------------------------------------------------------
class WebStorageState:
    """Almacenamiento capturado, reglas y cambios pendientes de devolver al navegador. NO es seguro entre hilos por
    sí solo: la :class:`~talos.cookiesession.TalosSession` lo usa siempre bajo su candado. ``repr`` sin valores."""

    __slots__ = ("datos", "reglas", "pendientes", "idb")

    def __init__(self) -> None:
        self.idb: Dict[str, list] = {}                                  # origen → bases CRUDAS de Playwright (opt-in)
        self.datos: Dict[str, Dict[str, Dict[str, str]]] = {}          # origen → área → clave → valor
        self.reglas: List[StorageBinding] = []
        # (origen, área, clave) → (lo que el navegador tenía, lo nuevo; None = borrar)
        self.pendientes: Dict[Tuple[str, str, str], Tuple[Optional[str], Optional[str]]] = {}

    def __repr__(self) -> str:
        claves = sum(len(a) for o in self.datos.values() for a in o.values())
        idb = f", idb_origins={len(self.idb)}" if self.idb else ""
        return (f"WebStorageState(origins={len(self.datos)}, keys={claves}, bindings={len(self.reglas)}, "
                f"pending={len(self.pendientes)}{idb})")

    __str__ = __repr__

    def __getstate__(self):                      # sin pickle: no se serializa material de sesión en claro
        raise TypeError("WebStorageState no se serializa con pickle; usa TalosSession.save (cifrado)")

    # -- lectura ---------------------------------------------------------------------------------------------
    def get(self, origin: str, key: str, area: Optional[str] = None) -> Optional[str]:
        o = self.datos.get(origin) or {}
        for a in ((area,) if area else AREAS):
            v = (o.get(a) or {}).get(key)
            if v is not None:
                return v
        return None

    def headers_for(self, url: str) -> Dict[str, str]:
        """Cabeceras de las reglas cuyo ``scope`` contiene el origen de ``url``. Si dos reglas dan la misma cabecera,
        vale la primera que tenga valor."""
        if not self.reglas:
            return {}
        o = origin_of(url)
        if o is None:
            return {}
        out: Dict[str, str] = {}
        puestas: set = set()
        for r in self.reglas:
            if o not in r.scope or r.header.lower() in puestas:
                continue
            tok = extract_json(self.get(r.origin, r.key, r.area), r.json_path, r.area == AREA_IDB)
            if tok is None:
                continue
            v = f"{r.scheme} {tok}" if r.scheme else tok
            if not _valor_cabecera_ok(v):
                continue                          # sin el valor en ningún mensaje
            out[r.header] = v
            puestas.add(r.header.lower())
        return out

    # -- escritura -------------------------------------------------------------------------------------------
    def replace_captured(self, capturado: Mapping[str, Mapping[str, Mapping[str, str]]],
                         idb: Optional[Mapping[str, list]] = None) -> int:
        """Reemplaza, por cada origen y área capturados, lo que había (foto nueva); lo pendiente de devolver al
        navegador se vuelve a aplicar encima (hasta entregarlo, el valor de HTTP es el más nuevo)."""
        n = 0
        for origen, areas in capturado.items():
            for area, items in areas.items():
                self.datos.setdefault(origen, {})[area] = dict(items)
                n += len(items)
        for origen, bases in (idb or {}).items():
            if bases:
                self.idb[origen] = bases
            else:
                self.idb.pop(origen, None)
        for (origen, area, clave), (_previo, nuevo) in self.pendientes.items():
            if origen in capturado and area in capturado[origen]:
                d = self.datos.setdefault(origen, {}).setdefault(area, {})
                if nuevo is None:
                    d.pop(clave, None)
                else:
                    d[clave] = nuevo
        return n

    def set(self, origin: str, area: str, key: str, value: Optional[str]) -> None:
        """Fija (o borra con ``None``) un valor renovado por HTTP y lo deja pendiente de devolver al navegador. El
        ``previo`` del pendiente es lo que el NAVEGADOR tenía (el primero), no un valor intermedio de HTTP."""
        d = self.datos.setdefault(origin, {}).setdefault(area, {})
        actual = d.get(key)
        k = (origin, area, key)
        previo = self.pendientes[k][0] if k in self.pendientes else actual
        if value is None:
            d.pop(key, None)
        else:
            d[key] = value
        if previo == value:
            self.pendientes.pop(k, None)          # volvió a lo que el navegador ya tiene: nada que entregar
        else:
            self.pendientes[k] = (previo, value)

    # -- persistencia ----------------------------------------------------------------------------------------
    def to_doc(self) -> dict:
        # indexedDB no va en "data": se rehace desde el estado crudo ("idb") y lo pendiente al cargar.
        doc = {"data": {o: {a: dict(i) for a, i in areas.items() if a != AREA_IDB}
                        for o, areas in self.datos.items()},
                "bindings": [{"origin": r.origin, "key": r.key, "header": r.header, "scheme": r.scheme,
                              "json_path": list(r.json_path) if r.json_path else None, "area": r.area,
                              "scope": [s for s in r.scope if s != r.origin]} for r in self.reglas],
                "pending": [[o, a, k, p, n] for (o, a, k), (p, n) in self.pendientes.items()]}
        if self.idb:
            doc["idb"] = {o: b for o, b in self.idb.items()}
        return doc

    @classmethod
    def from_doc(cls, doc: Mapping) -> "WebStorageState":
        st = cls()
        for origen, areas in (doc.get("data") or {}).items():
            o = origin_of(origen)
            if o is None or not isinstance(areas, Mapping):
                continue
            for area, items in areas.items():
                if area in AREAS and isinstance(items, Mapping):
                    st.datos.setdefault(o, {})[area] = {str(k): str(v) for k, v in items.items()
                                                        if isinstance(k, str) and isinstance(v, str)}
        for r in doc.get("bindings") or []:
            st.reglas.append(StorageBinding.make(r["origin"], r["key"], header=r.get("header", "Authorization"),
                                                 scheme=r.get("scheme"), json_path=r.get("json_path"),
                                                 area=r.get("area"), scope=r.get("scope") or ()))
        for fila in doc.get("pending") or []:
            try:
                o, a, k, p, n = fila
            except (TypeError, ValueError):
                continue
            if origin_of(o) == o and a in AREAS_TODAS and isinstance(k, str):
                st.pendientes[(o, a, k)] = (p if isinstance(p, str) else None, n if isinstance(n, str) else None)
        for origen, bases in (doc.get("idb") or {}).items():
            o = origin_of(origen)
            if o is None or not isinstance(bases, list):
                continue
            bases, _omit = _cabe_idb(bases)
            if bases:
                st.idb[o] = bases
                st.datos.setdefault(o, {})[AREA_IDB] = vistas_idb(bases)
        for (o, a, k), (_p, n) in st.pendientes.items():
            if a == AREA_IDB and o in st.idb:               # lo renovado por HTTP, encima de la foto
                d = st.datos.setdefault(o, {}).setdefault(AREA_IDB, {})
                if n is None:
                    d.pop(k, None)
                else:
                    d[k] = n
        return st

    def playwright_state(self) -> dict:
        """Estado en el formato de ``context.storage_state()`` (``localStorage`` e ``indexedDB`` por origen, con lo
        renovado por HTTP aplicado) para ``browser.new_context(storage_state=...)``. Sin cookies: van con
        ``TalosSession.to_context``."""
        import copy
        origenes = []
        for o in sorted(set(self.idb) | {o for o, a in self.datos.items() if a.get("localStorage")}):
            ls = [{"name": k, "value": v} for k, v in (self.datos.get(o, {}).get("localStorage") or {}).items()]
            bases = copy.deepcopy(self.idb.get(o) or [])
            for (po, pa, pk), (pp, pn) in self.pendientes.items():
                if po == o and pa == AREA_IDB:
                    aplicar_renovado_idb(bases, pk, pp, pn)
            origenes.append({"origin": o, "localStorage": ls, "indexedDB": bases})
        return {"cookies": [], "origins": origenes}


# ---- captura desde el navegador --------------------------------------------------------------------------------
_JS_LEER_SESSION = """() => {
  const o = {};
  try {
    for (let i = 0; i < sessionStorage.length; i++) {
      const k = sessionStorage.key(i);
      o[k] = sessionStorage.getItem(k);
    }
  } catch (e) { return null; }
  return [location.origin, o];
}"""


def _limpiar(items: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if isinstance(items, Mapping):
        pares: Iterable = items.items()
    elif isinstance(items, (list, tuple)):                       # forma de storage_state: [{name, value}]
        pares = ((i.get("name"), i.get("value")) for i in items if isinstance(i, Mapping))
    else:
        return out
    for k, v in pares:
        if isinstance(k, str) and k and isinstance(v, str) and len(v) <= _MAX_VALOR:
            out[k] = v
            if len(out) >= _MAX_CLAVES:
                break
    return out


def capture_from_context(ctx: Any, *, url: Optional[str] = None,
                         session_storage: bool = True) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Ver :func:`capture_all`: solo el almacenamiento web (sin IndexedDB)."""
    return capture_all(ctx, url=url, session_storage=session_storage)[0]


def capture_all(ctx: Any, *, url: Optional[str] = None, session_storage: bool = True,
                indexed_db: bool = False) -> Tuple[Dict[str, Dict[str, Dict[str, str]]], Dict[str, list]]:
    """``{origen: {"localStorage": {...}, "sessionStorage": {...}}}`` del contexto. ``url`` limita a los orígenes
    de ese host. ``localStorage`` sale de ``ctx.storage_state()`` (sin ``path``: no escribe nada a disco);
    ``sessionStorage``, del marco principal de cada página abierta, y solo si el origen que reporta la página
    coincide con el de ``page.url`` (lo dice el navegador, no el JS de la página); una clave con valores distintos en
    dos pestañas del mismo origen no se captura (:func:`_juntar_pestanas`). Ante cualquier problema, lo que
    se pudo leer (``{}`` si nada): el traspaso degrada, nunca revienta."""
    filtro = None
    if url:
        try:
            filtro = (urlsplit(str(url)).hostname or "").lower() or None
        except ValueError:
            filtro = None

    def _vale(o: Optional[str]) -> bool:
        if o is None:
            return False
        return filtro is None or (urlsplit(o).hostname or "").lower() == filtro

    out: Dict[str, Dict[str, Dict[str, str]]] = {}
    crudo: Dict[str, list] = {}
    try:
        try:
            estado = (ctx.storage_state(indexed_db=True) if indexed_db else ctx.storage_state()) or {}
        except TypeError:                      # Playwright < 1.51: sin indexed_db
            _log.warning("talos_indexeddb_unsupported")
            estado = ctx.storage_state() or {}
    except Exception:  # noqa: BLE001 — contexto muerto/incompatible
        estado = {}
    for item in (estado.get("origins") if isinstance(estado, Mapping) else None) or []:
        try:
            o = origin_of(item.get("origin"))
            if o is None or not _vale(o):
                continue
            items = _limpiar(item.get("localStorage"))
            if indexed_db and "indexedDB" in item:
                bases, omitidos = _cabe_idb(item.get("indexedDB"))
                if omitidos:
                    _log.warning("talos_indexeddb_truncated stores_omitted=%d", omitidos)
                crudo[o] = bases
                out.setdefault(o, {})[AREA_IDB] = vistas_idb(bases)
        except Exception:  # noqa: BLE001 — un origen raro no invalida el resto
            continue
        if items:
            out.setdefault(o, {})["localStorage"] = items
    if session_storage:
        try:
            paginas = list(getattr(ctx, "pages", None) or [])
        except Exception:  # noqa: BLE001
            paginas = []
        pestanas: Dict[str, List[Dict[str, str]]] = {}
        for pg in paginas:
            try:
                o = origin_of(pg.url)
                if o is None or not _vale(o):
                    continue
                r = pg.evaluate(_JS_LEER_SESSION)
            except Exception:  # noqa: BLE001 — página cerrada/navegando: se omite
                continue
            if not (isinstance(r, (list, tuple)) and len(r) == 2) or origin_of(r[0]) != o:
                continue
            items = _limpiar(r[1])
            if items:
                pestanas.setdefault(o, []).append(items)
        for o, lista in pestanas.items():
            juntos, dudosas = _juntar_pestanas(lista)
            if dudosas:
                _log.warning("talos_sessionstorage_ambiguous keys=%d tabs=%d", dudosas, len(lista))
            out.setdefault(o, {})["sessionStorage"] = juntos   # con dudas y sin nada más: {} (no queda lo viejo)
    return out, crudo


def _juntar_pestanas(lista: List[Dict[str, str]]) -> Tuple[Dict[str, str], int]:
    """El ``sessionStorage`` es de cada pestaña: dos pestañas del mismo origen pueden tener sesiones distintas (otra
    cuenta en cada una, o un token renovado solo en una). Se junta lo que no se contradice; una clave con valores
    distintos entre pestañas no se captura (ante la duda, nada: antes ganaba la última pestaña en silencio). Devuelve
    ``(claves juntadas, cuántas quedaron fuera por dudosas)``."""
    juntos: Dict[str, str] = {}
    dudosas: set = set()
    for items in lista:
        for k, v in items.items():
            if k in dudosas:
                continue
            if k in juntos and juntos[k] != v:
                dudosas.add(k)
                del juntos[k]
            else:
                juntos[k] = v
    return juntos, len(dudosas)


# ---- vuelta al navegador ---------------------------------------------------------------------------------------
_JS_CAS = """([area, cambios]) => {
  const s = window[area];
  const r = [];
  for (const [k, previo, nuevo] of cambios) {
    const actual = s.getItem(k);
    if (actual === nuevo) { r.push(0); continue; }
    if (actual !== previo) { r.push(-1); continue; }
    if (nuevo === null) { s.removeItem(k); } else { s.setItem(k, nuevo); }
    r.push(1);
  }
  return r;
}"""


def _pagina_del_origen(ctx: Any, origen: str) -> Any:
    paginas = _paginas_del_origen(ctx, origen)
    return paginas[0] if paginas else None


def _paginas_del_origen(ctx: Any, origen: str) -> List[Any]:
    try:
        paginas = list(getattr(ctx, "pages", None) or [])
    except Exception:  # noqa: BLE001
        return []
    out = []
    for pg in paginas:
        try:
            if origin_of(pg.url) == origen:
                out.append(pg)
        except Exception:  # noqa: BLE001
            continue
    return out


def _pagina_temporal(ctx: Any, origen: str) -> Any:
    """Página nueva en ``origen`` SIN red: la navegación se responde con un HTML vacío (``page.route`` de esa
    página). Es lo que hace Playwright para reponer un ``storage_state``. ``None`` si no se pudo. Límite: si el
    origen tiene un service worker registrado, él atiende la navegación antes que ``page.route`` (así lo documenta
    Playwright) y puede pedir a la red o correr el JS de la SPA; el compare-and-set sigue sin pisar lo más nuevo."""
    pg = None
    try:
        pg = ctx.new_page()
        pg.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html",
                                                    body="<!doctype html><title></title>"))
        pg.goto(origen + "/", wait_until="commit")
        if origin_of(pg.url) != origen:
            raise RuntimeError("la página temporal no quedó en el origen")
        return pg
    except Exception:  # noqa: BLE001
        if pg is not None:
            try:
                pg.close()
            except Exception:  # noqa: BLE001
                pass
        return None


_JS_CAS_IDB = """async ([base, almacen, clave, cambios]) => {
  const bases = await indexedDB.databases();
  if (!bases.some(b => b.name === base)) return -1;
  const d = await new Promise((res, rej) => {
    const r = indexedDB.open(base); r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
  try {
    if (!d.objectStoreNames.contains(almacen)) return -1;
    const tx = d.transaction(almacen, 'readwrite');
    const os = tx.objectStore(almacen);
    const rec = await new Promise((res, rej) => {
      const q = os.get(clave); q.onsuccess = () => res(q.result); q.onerror = () => rej(q.error); });
    if (rec === undefined) return -1;
    const raiz = {v: rec};
    const igual = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    const padre = (ruta, crear) => {
      let o = raiz;
      for (let i = 0; i < ruta.length - 1; i++) {
        let n = o[ruta[i]];
        if (n === undefined && crear) { n = {}; o[ruta[i]] = n; }
        if (n === null || typeof n !== 'object') return null;
        o = n;
      }
      return o;
    };
    let yaEsta = true;
    for (const [r, viejo, nuevo] of cambios) {
      const ruta = ['v', ...r], k = ruta[ruta.length - 1], p = padre(ruta, false);
      const existe = p !== null && Object.prototype.hasOwnProperty.call(p, k);
      if (nuevo[0] ? (existe && igual(p[k], nuevo[1])) : (p !== null && !existe)) continue;
      yaEsta = false;
      if (viejo[0] ? !(existe && igual(p[k], viejo[1])) : existe) return -1;
    }
    if (yaEsta) return 0;
    for (const [r, , nuevo] of cambios) {
      const ruta = ['v', ...r], k = ruta[ruta.length - 1], p = padre(ruta, true);
      if (p === null) return -1;
      if (nuevo[0]) { p[k] = nuevo[1]; } else { delete p[k]; }
    }
    await new Promise((res, rej) => {
      if (os.keyPath !== null) os.put(raiz.v); else os.put(raiz.v, clave);
      tx.oncomplete = () => res(); tx.onerror = () => rej(tx.error); tx.onabort = () => rej(tx.error); });
    return 1;
  } finally { d.close(); }
}"""


def _cas_idb(pg: Any, ident: str, previo: Optional[str], nuevo: Optional[str]) -> str:
    """Compare-and-set de UN registro de IndexedDB, hoja por hoja (se conservan los tipos del registro vivo: fechas,
    binarios…). ``updated``/``unchanged``/``conflict``: sin el registro en el navegador, o con una hoja distinta de
    ``previo``, gana el navegador (Talos no crea registros). ``skipped``: sin página o sin poder hablar con ella."""
    p = _parse_idb_key(ident)
    if pg is None or p is None:
        return "skipped"
    if previo is None or nuevo is None:
        return "conflict"                      # registro nuevo o borrado entero: no se crea ni se borra
    try:
        a, b = json.loads(previo), json.loads(nuevo)
    except ValueError:
        return "skipped"
    cambios = [[list(r), [0] if x is _AUSENTE else [1, x], [0] if y is _AUSENTE else [1, y]]
               for r, x, y in _hojas_distintas(a, b)]
    if not cambios:
        return "unchanged"
    try:
        r = pg.evaluate(_JS_CAS_IDB, [p[0], p[1], p[2], cambios])
    except Exception:  # noqa: BLE001 — sin el mensaje: podría citar el valor
        return "skipped"
    return {1: "updated", 0: "unchanged", -1: "conflict"}.get(r, "skipped")


def write_to_context(ctx: Any, cambios: Mapping[Tuple[str, str, str], Tuple[Optional[str], Optional[str]]]
                     ) -> Tuple[dict, Dict[Tuple[str, str, str], str]]:
    """Escribe en el navegador los valores renovados por HTTP con compare-and-set: se escribe solo si el navegador
    todavía tiene ``previo``. Devuelve ``(resumen, estado por clave)`` con estado ``updated`` (escrito),
    ``unchanged`` (ya tenía el nuevo), ``conflict`` (el navegador lo cambió: gana el navegador) o ``skipped`` (no hay
    página del origen: siempre para ``sessionStorage``, que es de cada pestaña; para ``localStorage`` se abre una
    página temporal sin red y se cierra). ``sessionStorage`` se escribe en cada pestaña del origen que aún tenga
    ``previo``; el estado es ``updated`` si alguna lo recibió."""
    resumen = {"updated": 0, "unchanged": 0, "conflict": 0, "skipped": 0}
    estado: Dict[Tuple[str, str, str], str] = {}
    por_origen: Dict[str, List[Tuple[str, str, Optional[str], Optional[str]]]] = {}
    for (o, a, k), (p, n) in cambios.items():
        por_origen.setdefault(o, []).append((a, k, p, n))
    for origen, lista in por_origen.items():
        pg = _pagina_del_origen(ctx, origen)
        temporal = None
        if pg is None and any(a in ("localStorage", AREA_IDB) for a, _k, _p, _n in lista):
            pg = temporal = _pagina_temporal(ctx, origen)
        try:
            for k, p, n in [(k, p, n) for a, k, p, n in lista if a == AREA_IDB]:
                estado[(origen, AREA_IDB, k)] = _cas_idb(pg, k, p, n)
            for area in AREAS:
                filas = [(k, p, n) for a, k, p, n in lista if a == area]
                if not filas:
                    continue
                if pg is None or (temporal is not None and area == "sessionStorage"):
                    for k, _p, _n in filas:
                        estado[(origen, area, k)] = "skipped"
                    continue
                # sessionStorage es de cada pestaña: va a TODAS las del origen que aún tengan el valor anterior (una
                # copiada con window.open no se queda con el token viejo); las que tienen otro, conflicto e intactas.
                destinos = (_paginas_del_origen(ctx, origen) or [pg]) if area == "sessionStorage" else [pg]
                rs = []
                for d in destinos:
                    try:
                        r = d.evaluate(_JS_CAS, [area, [list(f) for f in filas]])
                    except Exception:  # noqa: BLE001 — sin el mensaje: podría citar el valor
                        r = None
                    rs.append(r if isinstance(r, list) and len(r) == len(filas) else [None] * len(filas))
                for i, (k, _p, _n) in enumerate(filas):
                    xs = [r[i] for r in rs]
                    x = next((v for v in (1, 0, -1) if v in xs), None)
                    estado[(origen, area, k)] = {1: "updated", 0: "unchanged", -1: "conflict"}.get(x, "skipped")
        finally:
            if temporal is not None:
                try:
                    temporal.close()
                except Exception:  # noqa: BLE001
                    pass
    for v in estado.values():
        resumen[v] += 1
    return resumen, estado


# ---- candidatas (solo listar) ----------------------------------------------------------------------------------
_RE_JWT = re.compile(r"^[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*$")
_RE_NOMBRE_TOKEN = re.compile(r"(?i)(token|jwt|bearer|auth|credential|session|sid$|^id_?token)")


def _es_jwt(v: Any) -> bool:
    if not isinstance(v, str) or len(v) > 16384 or not _RE_JWT.match(v):
        return False
    cab = v.split(".", 1)[0]
    try:
        doc = json.loads(base64.urlsafe_b64decode(cab + "=" * (-len(cab) % 4)))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(doc, dict) and ("alg" in doc or "typ" in doc)


def _hojas(doc: Any, ruta: Tuple[str, ...], prof: int) -> Iterable[Tuple[Tuple[str, ...], Any]]:
    if prof > 4:
        return
    if isinstance(doc, dict):
        for k, v in list(doc.items())[:200]:
            yield from _hojas(v, ruta + (str(k),), prof + 1)
    elif isinstance(doc, list):
        for i, v in enumerate(doc[:50]):
            yield from _hojas(v, ruta + (str(i),), prof + 1)
    else:
        yield ruta, doc


def candidates(datos: Mapping[str, Mapping[str, Mapping[str, str]]]) -> List[dict]:
    """Claves que PARECEN tokens, para que quien llama elija una regla. No manda nada ni devuelve valores: cada
    candidata es ``{origin, area, key, json_path, kind, length}`` con ``kind`` = ``jwt`` (tres partes base64url con
    cabecera JSON ``alg``/``typ``) o ``name`` (el nombre parece de token: ``access_token``, ``auth``…)."""
    out: List[dict] = []
    for origen, areas in datos.items():
        for area, items in areas.items():
            for clave, valor in items.items():
                if _es_jwt(valor):
                    out.append({"origin": origen, "area": area, "key": clave, "json_path": None, "kind": "jwt",
                                "length": len(valor)})
                    continue
                doc = None
                if isinstance(valor, str) and valor[:1] in ("{", "["):
                    try:
                        doc = json.loads(valor)
                    except ValueError:
                        doc = None
                if doc is not None:
                    halladas = 0
                    for ruta, hoja in _hojas(doc, (), 0):
                        if not isinstance(hoja, str) or not ruta:
                            continue
                        if _es_jwt(hoja):
                            tipo = "jwt"
                        elif _RE_NOMBRE_TOKEN.search(ruta[-1]) and len(hoja) >= 16:
                            tipo = "name"
                        else:
                            continue
                        halladas += 1
                        out.append({"origin": origen, "area": area, "key": clave, "json_path": ".".join(ruta),
                                    "kind": tipo, "length": len(hoja)})
                    if halladas:
                        continue
                if _RE_NOMBRE_TOKEN.search(clave) and isinstance(valor, str) and len(valor) >= 16:
                    out.append({"origin": origen, "area": area, "key": clave, "json_path": None, "kind": "name",
                                "length": len(valor)})
    return out


# ---- persistencia cifrada ----------------------------------------------------------------------------------------
_MAGIC_DPAPI = b"TSS1D"
_MAGIC_PLANO = b"TSS1P"
_ENTROPIA = b"TalosBrowser/talos-session/v1"     # distinta de la de session_cookies: un blob no pasa por el otro


_PROPOSITO = "talos-session"


def _hay_dpapi() -> bool:
    """¿Hay DPAPI? (Windows). Función aparte para poder simular POSIX en las pruebas."""
    from .seal import has_dpapi
    return has_dpapi()


def seal(payload: bytes, *, allow_plaintext: bool = False, key: Any = None) -> bytes:
    """Blob cifrado con DPAPI (alcance del usuario). Sin DPAPI, AES-256-GCM si hay clave de sellado
    (:mod:`talos.seal`: ``key``, ``TALOS_SEAL_KEY`` o ``TALOS_SEAL_KEY_FILE``); sin ninguna, ``SessionFileError``
    salvo ``allow_plaintext=True``, que escribe en claro (archivo 0600) y AVISA (``UserWarning`` y log)."""
    from . import seal as S
    from .session_cookies import SessionFileError, _dpapi
    if _hay_dpapi():
        return _MAGIC_DPAPI + _dpapi(payload, protect=True, entropy=_ENTROPIA)
    k = S.resolve_key(key)
    if k is not None:
        return S.seal_aes(payload, k, purpose=_PROPOSITO)
    if not allow_plaintext:
        raise SessionFileError("sin DPAPI ni clave de sellado no se guarda la sesión en claro; "
                               f"{S._PISTA}, o pasa allow_plaintext=True si aceptas un archivo 0600 sin cifrar")
    warnings.warn("TalosSession.save: sin DPAPI, la sesión (cookies y almacenamiento web) queda EN CLARO con "
                  "permiso 0600; quien lea ese usuario o ese disco la lee", UserWarning, stacklevel=3)
    _log.warning("talos_session_saved_plaintext")
    return _MAGIC_PLANO + payload


def unseal(raw: bytes, *, allow_plaintext: bool = False, key: Any = None) -> bytes:
    from . import seal as S
    from .session_cookies import SessionFileError, _dpapi
    if S.is_sealed(raw):                                 # AES: en cualquier SO, solo con la clave
        return S.open_aes(raw, S.resolve_key(key), purpose=_PROPOSITO)
    if raw.startswith(_MAGIC_DPAPI):
        if not _hay_dpapi():
            raise SessionFileError("archivo cifrado con DPAPI: solo se abre en Windows, mismo usuario y equipo")
        return _dpapi(raw[len(_MAGIC_DPAPI):], protect=False, entropy=_ENTROPIA)
    if raw.startswith(_MAGIC_PLANO):
        if _hay_dpapi():
            raise SessionFileError("formato no admitido en Windows (se exige DPAPI)")
        if not allow_plaintext:
            raise SessionFileError("archivo de sesión en claro: pasa allow_plaintext=True para leerlo")
        return raw[len(_MAGIC_PLANO):]
    raise SessionFileError("formato desconocido")


def write_atomic(path: "str | Path", blob: bytes) -> None:
    """Temporal en la misma carpeta (``mkstemp``, 0600 en POSIX) + ``fsync`` + ``os.replace``: un corte a mitad
    deja el archivo anterior COMPLETO."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_file(path: "str | Path") -> bytes:
    """Bytes del archivo; en POSIX rechaza uno de otro dueño (sobre el mismo descriptor que se lee)."""
    from .session_cookies import SessionFileError
    try:
        with open(path, "rb") as f:
            if os.name != "nt" and hasattr(os, "getuid") and os.fstat(f.fileno()).st_uid != os.getuid():
                raise SessionFileError("el archivo de sesión es de otro usuario")
            return f.read()
    except SessionFileError:
        raise
    except OSError as exc:
        raise SessionFileError(f"no se pudo leer ({type(exc).__name__})") from None
