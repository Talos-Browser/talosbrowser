"""Servidor MCP de Talos (extra ``[mcp]``). Arranque: ``talos mcp`` o ``python -m talos.mcp``. Ver :mod:`.server`."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

INSTALAR = ("El servidor MCP necesita el SDK oficial 'mcp' (MIT), que es un extra opcional:\n"
            "    pip install \"talosbrowser[mcp] @ git+https://github.com/talos-browser/talosbrowser\"      (o: pip install mcp)\n")


def anadir_argumentos(p: argparse.ArgumentParser) -> None:
    p.add_argument("--recipes-dir", default=os.environ.get("TALOS_MCP_RECIPES", "recipes"),
                   help="Carpeta de recetas JSON que run_recipe puede ejecutar (nada fuera de ella)")
    p.add_argument("--allow-write", action="store_true", dest="allow_write",
                   help="Permite recetas de ESCRITURA (con paso submit). Sin esto: solo lectura")
    p.add_argument("--tool-per-recipe", action="store_true", dest="tool_per_recipe",
                   help="Expone UNA herramienta por receta (nombre, esquema de parámetros y descripción propios), "
                        "además de read/run_recipe/list_recipes. Mismas garantías de seguridad que run_recipe")
    p.add_argument("--state-dir", default=None, help="Perfiles, evidencia y libro de envíos (defecto: <recetas>/.talos)")
    p.add_argument("--allow-private", action="store_true", dest="allow_private",
                   help="Apaga la guarda SSRF: read y run_recipe podrán leer loopback y redes internas")
    p.add_argument("--allow-host", action="append", default=[], dest="allow_hosts", metavar="HOST",
                   help="Host interno exento de la guarda SSRF (nombre exacto, o host:puerto para uno solo; "
                        "repetible). Su DNS es del operador")
    p.add_argument("--cdp-url", default=None, dest="cdp_url",
                   help="Conectar a un Chrome ya abierto (p.ej. http://127.0.0.1:9222) en vez de lanzar uno")
    p.add_argument("--cdp-allow-remote", action="store_true", dest="cdp_allow_remote",
                   help="Permitir un --cdp-url que no sea de este equipo")


def config_desde_args(args: argparse.Namespace, state: Path):
    """La :class:`~talos.config.Config` del servidor a partir de los argumentos de la línea de comandos."""
    from ..config import Config
    kw: dict = {}
    if args.cdp_url:
        kw.update(cdp_url=args.cdp_url, cdp_allow_remote=bool(args.cdp_allow_remote))
    if getattr(args, "allow_hosts", None):
        kw["private_network_allow"] = tuple(args.allow_hosts)
    return Config(storage_dir=state / "profiles", evidence_dir=state / "evidence", **kw)


def ejecutar(args: argparse.Namespace) -> int:
    """Arranca el servidor por stdio. Devuelve el código de salida (2 si falta el extra)."""
    try:
        import mcp  # noqa: F401
    except ImportError:
        sys.stderr.write(INSTALAR)
        return 2
    from .server import ServicioTalos, construir_servidor
    state = Path(args.state_dir) if args.state_dir else Path(args.recipes_dir).resolve() / ".talos"
    cfg = config_desde_args(args, state)
    servicio = ServicioTalos(args.recipes_dir, allow_write=args.allow_write, config=cfg, state_dir=state,
                             allow_private=bool(getattr(args, "allow_private", False)))
    construir_servidor(servicio, tool_per_recipe=bool(getattr(args, "tool_per_recipe", False))).run("stdio")        # stdout es el canal del protocolo: nada más escribe ahí
    return 0


def main(argv: "list[str] | None" = None) -> int:
    p = argparse.ArgumentParser(prog="talos mcp", description="Servidor MCP de Talos por stdio")
    anadir_argumentos(p)
    return ejecutar(p.parse_args(argv))
