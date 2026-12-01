"""Servidor MCP de Talos (stdio): ``read``, ``run_recipe`` y ``list_recipes`` para un agente que hable MCP.

Seguridad (por diseño, no por convención):

* **Solo lectura por defecto.** Sin ``allow_write`` las recetas corren con ``allow_mutation=False`` (el runner bloquea
  fill/click/select/press) y una receta de ESCRITURA (algún paso ``submit``) se rechaza. Con ``allow_write`` (flag
  ``--allow-write`` al arrancar) corren con mutación y un ``SubmitLedger`` durable en el directorio de estado.
* **Solo recetas de UNA carpeta.** ``run_recipe`` resuelve la ruta contra ``recipes_dir``: rechaza ``..``, rutas
  absolutas que salgan, enlaces simbólicos que escapen y todo lo que no sea ``*.json``.
* **``read`` solo http/https** (nada de ``file://``).
* **Sin redes internas (SSRF).** La guarda de :mod:`talos.netguard` (``Config.block_private_networks``) va
  ENCENDIDA: ``read`` no lee loopback, privadas, link-local (``169.254.169.254``), CGNAT, ULA ni reservadas, en
  ningún salto ni en el navegador. ``run_recipe`` corre con la misma guarda; de lo que el OPERADOR escribió
  literalmente en la receta (``start_url``/``goto``, sin placeholders en el host) quedan exentas solo las IP y
  ``localhost``, que no dependen de un DNS ajeno, y solo en el puerto escrito (otro servicio de esa IP no). Un NOMBRE literal no se exime solo: quien controla su DNS (el dueño
  del sitio, no el operador) podría apuntarlo a una IP interna (rebinding). Un nombre interno se declara con
  ``--allow-host``. Un host que sale de ``params``/``query``, una redirección o un subrecurso hacia otra red interna
  pasan por la guarda. ``--allow-private`` la apaga en las dos.
* **Salidas acotadas.** ``max_chars`` entre 1 y 200 000 (0 o negativo = el defecto, nunca «sin tope»), enlaces
  acotados y ``data`` de una receta de más de 1 MB en JSON → ``ok=False`` (la evidencia en disco la conserva).
* **Un solo hilo para Talos.** Las herramientas corren en UN hilo dedicado (no en el pool de ``asyncio.to_thread``):
  Playwright síncrono queda atado a su hilo y un driver compartido (``reuse_driver``) no se multiplica por hilo.
* **Nunca cookies.** Los resultados llevan datos, la ruta y el sha256 de la evidencia; no se devuelve estado de sesión.

El SDK oficial ``mcp`` (MIT) es un extra opcional (``pip install "talosbrowser[mcp] @ git+https://github.com/talos-browser/talosbrowser"``) y se importa de forma perezosa.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import keyword
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from .._rutas import resolver
from ..config import Config
from ..recipe import Recipe, unresolved_placeholders

_MAX_RECETA_BYTES = 1_000_000
_MAX_CHARS_DEFECTO = 20_000
_MAX_CHARS = 200_000
_MAX_ENLACE = 2_000
_MAX_DATA_JSON = 1_000_000
_MAX_ERROR = 2_000


def resolver_receta(recipes_dir: "str | Path", recipe_path: str) -> Path:
    """Ruta absoluta y segura de una receta dentro de ``recipes_dir``. ``ValueError`` si intenta salir de ella."""
    if not isinstance(recipe_path, str) or not recipe_path.strip() or "\x00" in recipe_path:
        raise ValueError("recipe_path vacío o inválido")
    rel = recipe_path.strip().replace("\\", "/")
    if ".." in rel.split("/"):
        raise ValueError("recipe_path no puede contener '..'")
    # Relativa de verdad ANTES de tocar el disco: una ruta UNC (//host/recurso) haría que resolve() abriera una
    # conexión SMB a ese host (Windows manda las credenciales NTLM); ':' = unidad (C:x) o flujo alterno (x.json:s).
    if rel.startswith("/") or ":" in rel or Path(rel).is_absolute() or Path(rel).drive:
        raise ValueError("recipe_path debe ser relativa a la carpeta de recetas")
    root = resolver(recipes_dir)
    cand = Path(rel)
    if cand.suffix.lower() != ".json":
        cand = cand.with_name(cand.name + ".json")
    p = resolver(cand if cand.is_absolute() else root / cand)
    if root != p and root not in p.parents:
        raise ValueError("la receta debe estar dentro de la carpeta de recetas configurada")
    # Como el listado: nada bajo carpetas ocultas. Ahí (``.talos``, el defecto) guarda el servidor lo que bajó de la
    # web (evidencia del transporte en .json, descargas): no son recetas del operador.
    if any(parte.startswith(".") for parte in p.relative_to(root).parts):
        raise ValueError("recipe_path no puede pasar por carpetas ocultas (ahí guarda su estado el servidor)")
    if not p.is_file():
        raise ValueError("receta no encontrada en la carpeta de recetas")
    if p.stat().st_size > _MAX_RECETA_BYTES:
        raise ValueError("receta demasiado grande")
    return p


def listar_recetas(recipes_dir: "str | Path") -> list:
    """``[{path, name, params, fields, write}]`` de los ``*.json`` bajo ``recipes_dir`` (sin carpetas ocultas)."""
    root = resolver(recipes_dir)
    out: list = []
    if not root.is_dir():
        return out
    for f in sorted(root.rglob("*.json")):
        rel = f.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        try:
            resolver_receta(root, rel.as_posix())
            r = Recipe.load(f)
        except Exception as exc:  # noqa: BLE001 — una receta rota se lista como tal, no tumba el listado
            out.append({"path": rel.as_posix(), "error": f"no cargó: {type(exc).__name__}"})
            continue
        item = {"path": rel.as_posix(), "name": r.name, "params": list(r.params),
                "fields": [fl.name for fl in r.fields], "write": any(s.submit for s in r.steps)}
        if r.description:                       # solo si la receta la trae: el listado de antes queda idéntico
            item["description"] = r.description
        if r.param_docs:
            item["param_docs"] = {k: v for k, v in r.param_docs.items() if k in r.params}
        out.append(item)
    return out


_RESERVADOS = {"read", "run_recipe", "list_recipes"}
_MAX_DESC = 1_000
_MAX_PARAMS_HERRAMIENTA = 40


def nombre_herramienta(ruta: str, usados: "set | None" = None) -> str:
    """Nombre seguro de herramienta MCP (``[a-z0-9_]``, ≤ 64) derivado de la ruta de la receta: ``recipe_<ruta>``.
    Nunca choca con ``read``/``run_recipe``/``list_recipes`` ni con otro nombre ya dado en ``usados`` (se añade un
    sufijo de hash de la ruta)."""
    import hashlib
    base = re.sub(r"[^a-z0-9]+", "_", re.sub(r"\.json$", "", ruta.lower())).strip("_") or "receta"
    nombre = ("recipe_" + base)[:64]
    ocupados = _RESERVADOS | set(usados or ())
    if nombre in ocupados:
        suf = "_" + hashlib.sha256(ruta.encode("utf-8")).hexdigest()[:6]
        nombre = nombre[:64 - len(suf)] + suf
    return nombre


def rutas_ajenas(recipe: Recipe) -> list:
    """Pasos que tocan archivos LOCALES con una ruta que no escribió el operador: un ``upload`` cuyo ``value`` lleva un
    placeholder (lo pone quien llama, o la página en un ``foreach``) y un ``download`` con ``dir`` = ``{nombre}`` (la
    forma que el runner deja ser absoluta). En el MCP quien llama es el cliente: elegiría qué archivo de la máquina se
    sube al sitio o en qué carpeta escribe el servidor. Un ``dir`` relativo con placeholders sigue valiendo: el runner
    lo deja dentro de la evidencia."""
    malos = []
    for i, s in enumerate(list(recipe.steps) + list(recipe.login_steps or [])):
        if s.action == "upload" and unresolved_placeholders(s.value or "", {}):
            malos.append(f"paso {i} (upload)")
        elif s.action == "download" and re.fullmatch(r"\{[\w.\-]+\}", str((s.spec or {}).get("dir") or "").strip()):
            malos.append(f"paso {i} (download dir)")
    return malos


def hosts_literales(recipe: Recipe) -> set:
    """Hosts que el operador escribió LITERALMENTE en la receta (``start_url``, los ``goto`` y la URL del transporte
    aprendido): esquema y autoridad sin ningún placeholder. Un host que depende de ``{query}``/``{param}`` no entra
    (lo controla quien llama). La autoridad termina en el primer ``/``, ``?``, ``#`` o ``\\`` (los navegadores tratan
    ``\\`` como ``/``), así que un valor en la ruta no puede cambiar el host."""
    return {h for _e, h, _p in _autoridades_literales(recipe)}


def _autoridades_literales(recipe: Recipe) -> set:
    """``{(esquema, host, puerto)}`` de las URL literales de :func:`hosts_literales` (``puerto`` ``None`` si no se
    escribió, ``-1`` si no es válido)."""
    plantillas: list = [recipe.start_url]
    for s in recipe.steps:
        if getattr(s, "action", "") == "goto":
            plantillas.append(s.url or s.value)
    plantillas.append(getattr(getattr(recipe, "transport", None), "url", None))
    out = set()
    for t in plantillas:
        if not isinstance(t, str) or "://" not in t:
            continue
        esquema, resto = t.split("://", 1)
        autoridad = re.split(r"[/?#\\]", resto, maxsplit=1)[0]
        if "{" in esquema or "{" in autoridad or "}" in autoridad:
            continue
        try:
            u = urlsplit(f"{esquema}://{autoridad}")
            h = u.hostname
        except ValueError:
            continue
        try:
            puerto = u.port
        except ValueError:
            puerto = -1
        if h:
            out.add((esquema.lower(), h, puerto))
    return out


def exentos_de_receta(hosts: "set | frozenset") -> set:
    """De los hosts literales de la receta, los que se eximen sin que el operador los declare: IP literales y
    ``localhost``/``*.localhost`` (nadie de afuera decide adónde apuntan). Un nombre resuelto por DNS no entra: su DNS
    es de un tercero y podría apuntar a una IP interna; ese se declara con ``--allow-host``."""
    from ..netguard import normalize_host, parse_ip
    out = set()
    for h in hosts:
        n = normalize_host(h)
        if parse_ip(n) is not None or n == "localhost" or n.endswith(".localhost"):
            out.add(h)
    return out


def exentos_por_puerto(recipe: Recipe) -> set:
    """``host:puerto`` de lo que :func:`exentos_de_receta` exime en la receta (IP literales y ``localhost``), con el
    puerto que escribió el operador (o el del esquema). La guarda exime SOLO ese puerto: eximir la IP entera dejaba a un
    cliente MCP llegar a cualquier otro servicio de esa IP (``http://127.0.0.1:6379/`` en un parámetro)."""
    from ..netguard import _PUERTOS
    lits = _autoridades_literales(recipe)
    exentos = exentos_de_receta({h for _e, h, _p in lits})
    out = set()
    for esquema, h, puerto in lits:
        p = _PUERTOS.get(esquema) if puerto is None else puerto
        if h in exentos and p and 0 < p < 65536:
            out.add(f"[{h}]:{p}" if ":" in h else f"{h}:{p}")
    return out


def _acotar(texto: Any, n: int) -> Any:
    return texto[:n] if isinstance(texto, str) and len(texto) > n else texto


def resumen_evidencia(ev: Any) -> Optional[dict]:
    """Solo la ruta y el hash de la evidencia (nunca contenido de sesión)."""
    if ev is None:
        return None
    return {"sha256": getattr(ev, "sha256", None),
            "html_path": str(ev.html_path) if getattr(ev, "html_path", None) else None,
            "screenshot_path": str(ev.screenshot_path) if getattr(ev, "screenshot_path", None) else None,
            "url": getattr(ev, "url", None), "captured_at": getattr(ev, "captured_at", None)}


class ServicioTalos:
    """La lógica de las tres herramientas, síncrona y sin depender del SDK de MCP (se prueba directo). Las
    herramientas del servidor la llaman en un hilo: Playwright síncrono no corre dentro del bucle de asyncio."""

    def __init__(self, recipes_dir: "str | Path", *, allow_write: bool = False, config: Optional[Config] = None,
                 state_dir: "str | Path | None" = None, allow_private: bool = False):
        self.recipes_dir = resolver(recipes_dir)
        self.allow_write = bool(allow_write)
        self.allow_private = bool(allow_private)
        self.state_dir = Path(state_dir) if state_dir else self.recipes_dir / ".talos"
        if config is None:
            config = Config(storage_dir=self.state_dir / "profiles", evidence_dir=self.state_dir / "evidence")
        if not self.allow_private:                  # guarda SSRF encendida por defecto en el servidor
            config = dataclasses.replace(config, block_private_networks=True)
        self.config = config
        self._talos = None
        self._mu = threading.Lock()         # un navegador a la vez: los perfiles no se comparten

    def _t(self):
        if self._talos is None:
            from ..talos import Talos
            self._talos = Talos(config=self.config)
        return self._talos

    def _es_estado(self, p: Path) -> bool:
        """¿``p`` cae en la evidencia o los perfiles del servidor? Ahí Talos escribe cuerpos de la web (el JSON del
        transporte, descargas con el nombre que eligió el sitio): un ``--state-dir`` dentro de la carpeta de recetas
        no los vuelve recetas."""
        for d in (getattr(self.config, "evidence_dir", None), getattr(self.config, "storage_dir", None)):
            if d is None:
                continue
            dr = resolver(d)
            if p == dr or dr in p.parents:
                return True
        return False

    # -- herramientas ----------------------------------------------------------------------------------------
    def list_recipes(self) -> list:
        return [r for r in listar_recetas(self.recipes_dir)
                if not self._es_estado(resolver(self.recipes_dir / r["path"]))]

    def herramientas_por_receta(self) -> list:
        """Una especificación por receta que SE PUEDE exponer como herramienta propia (``--tool-per-recipe``):
        ``{name, path, description, params, param_docs}``. Las mismas garantías que ``run_recipe``: nada del estado del
        servidor, nada con ruta de archivo que fije quien llama, y una receta de ESCRITURA solo con ``allow_write``.
        Las que no cumplen (o con un parámetro que no es un identificador) siguen disponibles por ``run_recipe``."""
        out: list = []
        usados: set = set()
        for item in self.list_recipes():
            if "error" in item:
                continue
            try:
                p = resolver_receta(self.recipes_dir, item["path"])
                recipe = Recipe.load(p)
            except Exception:  # noqa: BLE001 — una receta rota no tumba las demás
                continue
            if rutas_ajenas(recipe) or (item["write"] and not self.allow_write):
                continue
            params = list(recipe.params)
            # Palabra reservada («from», «class»…): ``inspect.Parameter`` la rechaza y tumbaría el servidor entero.
            if (len(params) > _MAX_PARAMS_HERRAMIENTA or len(set(params)) != len(params)
                    or any(not (isinstance(x, str) and x.isidentifier() and x.isascii() and not x.startswith("_")
                                and x != "query" and not keyword.iskeyword(x)) for x in params)):
                continue
            nombre = nombre_herramienta(item["path"], usados)
            usados.add(nombre)
            desc = recipe.description.strip() or f"Receta {recipe.name}"
            if item["fields"]:
                desc += f" Devuelve: {', '.join(item['fields'])}."
            desc += " Escribe en el sitio." if item["write"] else " Solo lectura."
            st = p.stat()
            out.append({"name": nombre, "path": item["path"], "description": desc[:_MAX_DESC], "params": params,
                        "param_docs": {k: v for k, v in recipe.param_docs.items() if k in params},
                        "mtime": (st.st_mtime_ns, st.st_size)})
        return out

    def read(self, url: str, max_chars: int = _MAX_CHARS_DEFECTO, prefer_http: bool = True) -> dict:
        from urllib.parse import urlsplit
        try:
            u = urlsplit(url)
        except ValueError:
            raise ValueError("url inválida") from None
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("solo se leen URLs http(s)")
        mc = int(max_chars)
        mc = _MAX_CHARS_DEFECTO if mc <= 0 else min(mc, _MAX_CHARS)   # 0 sería «sin tope» en Talos.read
        with self._mu:
            r = self._t().read(url, formats=("markdown", "links"), evidence=True, prefer_http=bool(prefer_http),
                               max_chars=mc)
        enlaces = [_acotar(x, _MAX_ENLACE) if isinstance(x, str) else x for x in (r.links or [])[:200]]
        return {"ok": bool(r.ok), "url": r.url, "final_url": r.final_url, "empty": bool(r.empty),
                "markdown": _acotar(r.markdown, mc), "links": enlaces, "error": _acotar(r.error, _MAX_ERROR),
                "path": (r.meta or {}).get("path"), "evidence": resumen_evidencia(r.evidence)}

    def run_recipe(self, recipe_path: str, query: str = "", params: Optional[dict] = None) -> dict:
        p = resolver_receta(self.recipes_dir, recipe_path)
        if self._es_estado(p):
            raise ValueError("recipe_path apunta al estado del servidor (evidencia, descargas, perfiles): no es una "
                             "receta del operador")
        recipe = Recipe.load(p)
        ajenas = rutas_ajenas(recipe)
        if ajenas:
            raise ValueError("en el MCP la ruta de un upload y la carpeta de un download las fija la receta, no params/"
                             f"query: {', '.join(ajenas)}")
        escribe = any(s.submit for s in recipe.steps)
        if escribe and not self.allow_write:
            raise ValueError("esta receta ESCRIBE (tiene un paso submit): el servidor es de solo lectura; "
                             "arránquelo con --allow-write para permitirlo")
        vals = {str(k): str(v) for k, v in (params or {}).items()}
        kw: dict = {"allow_mutation": bool(self.allow_write)}
        if self.allow_write:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            kw["submit_ledger"] = self.state_dir / "submit_ledger.jsonl"
        cfg = self.config
        if getattr(cfg, "block_private_networks", False):     # exentos: --allow-host + IP/localhost literales,
            cfg = dataclasses.replace(cfg, private_network_allow=tuple(sorted(   # estas solo en su puerto
                set(cfg.private_network_allow or ()) | exentos_por_puerto(recipe))))
        with self._mu:
            t = self._t()
            t.config = cfg                               # bajo el candado: ninguna otra llamada ve esta config
            try:
                res = t.run_recipe(recipe, query or "", params=vals or None, **kw)
            finally:
                t.config = self.config
        data, ok, error = res.data, bool(res.ok), _acotar(res.error, _MAX_ERROR)
        try:
            tam = len(json.dumps(data, ensure_ascii=False, default=str))
        except Exception:  # noqa: BLE001 — no serializable: lo dirá el SDK; aquí no se mide
            tam = 0
        if tam > _MAX_DATA_JSON:                         # RN-02: datos recortados no se presentan como completos
            data, ok, error = None, False, f"salida demasiado grande ({tam} > {_MAX_DATA_JSON} caracteres JSON)"
        return {"ok": ok, "recipe": res.recipe, "query": res.query, "data": data, "error": error,
                "quarantined": bool(res.quarantined), "ambiguous": bool(res.ambiguous),
                "evidence": resumen_evidencia(res.evidence),
                "downloads": [{k: d.get(k) for k in ("path", "sha256", "size")} for d in (res.downloads or [])
                              if isinstance(d, dict)]}


def _clase_servidor():
    """``MCPServer`` (SDK 2.x) o ``FastMCP`` (SDK 1.x). ``ImportError`` si falta el extra."""
    try:
        from mcp.server.mcpserver import MCPServer           # type: ignore
        return MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP               # type: ignore
        return FastMCP


def _clase_error_herramienta():
    """``ToolError`` del SDK: el mensaje llega al modelo con ``is_error=True`` (cualquier otra excepción es un
    «crash» y el cliente solo ve «Error executing tool»)."""
    try:
        from mcp.server.mcpserver.exceptions import ToolError      # type: ignore
    except ImportError:
        from mcp.server.fastmcp.exceptions import ToolError        # type: ignore
    return ToolError


def _funcion_de_receta(servicio: "ServicioTalos", spec: dict, llamar):
    """La función async de la herramienta de UNA receta, con la firma (y por tanto el esquema JSON) de sus parámetros:
    ``query`` opcional y cada parámetro declarado, requerido, de tipo texto y con su descripción. Pasa por
    ``ServicioTalos.run_recipe``: las mismas comprobaciones de seguridad que ``run_recipe``."""
    import inspect
    from typing import Annotated
    from pydantic import Field as _Campo
    ruta = spec["path"]
    docs = spec.get("param_docs") or {}
    sig = [inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, annotation=Annotated[str, _Campo(
        description=docs.get(n) or f"Parámetro {n} de la receta")]) for n in spec["params"]]
    sig.append(inspect.Parameter("query", inspect.Parameter.KEYWORD_ONLY, default="", annotation=Annotated[
        str, _Campo(description="Texto de consulta ({query} de la receta), si la receta lo usa")]))

    async def herramienta(**kw):
        query = kw.pop("query", "") or ""
        return await llamar(servicio.run_recipe, ruta, query, kw)

    herramienta.__signature__ = inspect.Signature(sig, return_annotation=dict)      # type: ignore[attr-defined]
    herramienta.__annotations__ = {**{p.name: p.annotation for p in sig}, "return": dict}
    herramienta.__name__ = spec["name"]
    return herramienta


def construir_servidor(servicio: ServicioTalos, tool_per_recipe: bool = False):
    """El servidor MCP con las tres herramientas. Falla con ``ImportError`` si no está el extra ``[mcp]``.

    ``tool_per_recipe=True`` (opt-in, ``--tool-per-recipe``) añade UNA herramienta por receta de la carpeta, con el
    esquema de sus parámetros y su descripción, para que el modelo del cliente solo escoja cuál llamar. Se
    re-sincroniza con la carpeta en cada ``tools/list`` y en cada llamada (recetas nuevas aparecen sin reiniciar;
    con el SDK 2.x; con otro SDK, las del arranque)."""
    Servidor = _clase_servidor()
    ToolError = _clase_error_herramienta()
    srv = Servidor("talos")
    # UN hilo para todo Talos: Playwright síncrono está atado al hilo que lo arrancó y ``reuse_driver`` guarda un
    # driver por hilo; con ``asyncio.to_thread`` cada llamada caía en cualquiera de los hilos del pool.
    ejecutor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="talos-mcp")
    srv.talos_ejecutor = ejecutor

    async def _llamar(fn, *a):
        try:
            return await asyncio.get_running_loop().run_in_executor(ejecutor, fn, *a)
        except ValueError as exc:                      # rechazo esperado (ruta, esquema, solo lectura)
            raise ToolError(str(exc)) from None

    @srv.tool(name="read", description="Lee una URL http(s) y devuelve markdown limpio, enlaces y la ruta y el "
                                       "sha256 de la evidencia. HTTP primero; cae al navegador si la página arma "
                                       "su contenido con JS.")
    async def read(url: str, max_chars: int = _MAX_CHARS_DEFECTO) -> dict:
        return await _llamar(servicio.read, url, max_chars)

    @srv.tool(name="run_recipe", description="Ejecuta una receta JSON de la carpeta de recetas del servidor "
                                             "(recipe_path relativo, sin '..'). Devuelve los datos extraídos y la "
                                             "ruta y el hash de la evidencia. Solo lectura salvo que el servidor "
                                             "se haya arrancado con --allow-write.")
    async def run_recipe(recipe_path: str, query: str = "", params: Optional[dict[str, str]] = None) -> dict:
        return await _llamar(servicio.run_recipe, recipe_path, query, params)

    @srv.tool(name="list_recipes", description="Lista las recetas disponibles (ruta, nombre, parámetros, campos y "
                                               "si escriben).")
    async def list_recipes() -> list[dict]:
        return await _llamar(servicio.list_recipes)

    if tool_per_recipe:
        _herramientas_por_receta(srv, servicio, _llamar)
    return srv


def _herramientas_por_receta(srv, servicio: "ServicioTalos", llamar) -> None:
    """Registra en ``srv`` una herramienta por receta y la mantiene al día con la carpeta (por fecha y tamaño)."""
    activas: dict = {}                       # nombre → (ruta, mtime) de lo registrado
    mu = threading.Lock()

    def sincronizar() -> None:
        with mu:
            try:
                specs = servicio.herramientas_por_receta()
            except Exception:  # noqa: BLE001 — un fallo al listar deja lo que ya había
                return
            nuevas = {sp["name"]: sp for sp in specs}
            for nombre in [n for n in activas if n not in nuevas]:
                try:
                    srv.remove_tool(nombre)
                except Exception:  # noqa: BLE001
                    pass
                del activas[nombre]
            for nombre, sp in nuevas.items():
                clave = (sp["path"], sp["mtime"])
                if activas.get(nombre) == clave:
                    continue
                if nombre in activas:
                    try:
                        srv.remove_tool(nombre)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    srv.add_tool(_funcion_de_receta(servicio, sp, llamar), name=nombre, description=sp["description"])
                except Exception:  # noqa: BLE001 — una receta que el SDK no acepta no tumba las demás ni tools/list
                    activas.pop(nombre, None)
                    continue
                activas[nombre] = clave

    sincronizar()
    srv.talos_sincronizar = sincronizar
    listar, llamar_herramienta = srv.list_tools, srv.call_tool

    async def list_tools(*a, **k):
        sincronizar()
        return await listar(*a, **k)

    async def call_tool(*a, **k):
        sincronizar()
        return await llamar_herramienta(*a, **k)

    srv.list_tools, srv.call_tool = list_tools, call_tool
