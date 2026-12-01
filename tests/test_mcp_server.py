"""Servidor MCP de Talos (extra ``[mcp]``). La lógica (``ServicioTalos``) se prueba directo; el protocolo, con un
cliente MCP del propio SDK por stdio contra ``python -m talos.mcp`` en un SUBPROCESO, un servidor local en 127.0.0.1 y
una receta sintética. Se omite si no está el SDK ``mcp`` o Chromium."""
import asyncio
import contextlib
import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from talos.mcp import INSTALAR
from talos.mcp.server import ServicioTalos, listar_recetas, resolver_receta
from talos.recipe import Field, Recipe, Step

_HTML = (b"<html><head><title>mcp</title></head><body><h1>Pagina sintetica</h1><p id='dato'>valor-mcp-7</p>"
         b"<p>Texto de relleno suficiente para que la lectura por HTTP no sea vacia ni sospechosa de JS.</p>"
         b"</body></html>")


@contextlib.contextmanager
def _servidor():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(_HTML)))
            self.send_header("Set-Cookie", "sesion=secreto-sintetico; Path=/")
            self.end_headers()
            self.wfile.write(_HTML)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _recetas(carpeta: Path, base: str) -> None:
    carpeta.mkdir()
    Recipe(name="lee_dato", start_url=base + "/", identity="mcp", steps=[Step(action="goto", url=base + "/")],
           fields=[Field(name="dato", selector="#dato")]).save(carpeta / "lee_dato.json")
    Recipe(name="escribe", start_url=base + "/", identity="mcp",
           steps=[Step(action="goto", url=base + "/"), Step(action="click", selector="#dato", submit=True)],
           fields=[Field(name="dato", selector="#dato")]).save(carpeta / "escribe.json")
    (carpeta / "sub").mkdir()
    Recipe(name="anidada", start_url=base + "/", steps=[Step(action="goto", url=base + "/")]).save(
        carpeta / "sub" / "anidada.json")


# ---- lógica sin protocolo ---------------------------------------------------------------------------------------
def test_resolver_receta_rechaza_ruta_fuera_de_la_carpeta(tmp_path):
    carpeta = tmp_path / "recetas"
    _recetas(carpeta, "http://127.0.0.1:1")
    (tmp_path / "fuera.json").write_text(Recipe(name="f").to_json(), encoding="utf-8")
    assert resolver_receta(carpeta, "lee_dato").name == "lee_dato.json"
    assert resolver_receta(carpeta, "sub/anidada.json").name == "anidada.json"
    assert resolver_receta(carpeta, "sub\\anidada").name == "anidada.json"
    for malo in ("../fuera.json", "sub/../../fuera.json", "..\\fuera", str(tmp_path / "fuera.json"),
                 "/etc/passwd", "C:\\Windows\\win.ini", "", "  ", "lee_dato\x00.json", "no_existe", "sub"):
        with pytest.raises(ValueError):
            resolver_receta(carpeta, malo)


def test_resolver_receta_rechaza_enlace_simbolico_que_escapa(tmp_path):
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    (tmp_path / "ajena.json").write_text(Recipe(name="a").to_json(), encoding="utf-8")
    try:
        (carpeta / "enlace.json").symlink_to(tmp_path / "ajena.json")
    except (OSError, NotImplementedError):
        pytest.skip("sin permiso para crear enlaces simbólicos")
    with pytest.raises(ValueError):
        resolver_receta(carpeta, "enlace")


def test_listar_recetas_indica_cuales_escriben_y_salta_ocultas(tmp_path):
    carpeta = tmp_path / "recetas"
    _recetas(carpeta, "http://127.0.0.1:1")
    (carpeta / ".talos").mkdir()
    (carpeta / ".talos" / "estado.json").write_text("{}", encoding="utf-8")
    (carpeta / "rota.json").write_text("{no es json", encoding="utf-8")
    por_ruta = {r["path"]: r for r in listar_recetas(carpeta)}
    assert set(por_ruta) == {"lee_dato.json", "escribe.json", "sub/anidada.json", "rota.json"}
    assert por_ruta["escribe.json"]["write"] is True and por_ruta["lee_dato.json"]["write"] is False
    assert por_ruta["lee_dato.json"]["fields"] == ["dato"]
    assert "error" in por_ruta["rota.json"]


def test_servicio_receta_de_escritura_se_rechaza_sin_allow_write(tmp_path):
    carpeta = tmp_path / "recetas"
    _recetas(carpeta, "http://127.0.0.1:1")
    s = ServicioTalos(carpeta)                        # solo lectura por defecto
    assert s.allow_write is False
    with pytest.raises(ValueError, match="allow-write"):
        s.run_recipe("escribe")


def test_servicio_read_solo_http(tmp_path):
    s = ServicioTalos(tmp_path)
    for url in ("file:///etc/passwd", "ftp://127.0.0.1/x", "javascript:alert(1)", "http://"):
        with pytest.raises(ValueError):
            s.read(url)


def test_mensaje_de_instalacion_nombra_el_extra():
    assert "talosbrowser[mcp]" in INSTALAR and "pip install" in INSTALAR


def test_sin_el_sdk_el_comando_dice_como_instalarlo(tmp_path):
    """Un intérprete donde ``import mcp`` falla (módulo bloqueado a propósito): código 2 y el mensaje en stderr."""
    raiz = Path(__file__).resolve().parents[1]
    codigo = ("import sys; sys.modules['mcp'] = None; from talos.mcp import main; sys.exit(main([]))")
    r = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True, cwd=str(tmp_path), timeout=60,
                       env={**os.environ, "PYTHONPATH": str(raiz)})
    assert r.returncode == 2
    assert "talosbrowser[mcp]" in r.stderr and r.stdout == ""


# ---- protocolo MCP por stdio, en un subproceso -----------------------------------------------------------------
def _hay_mcp() -> bool:
    try:
        import mcp  # noqa: F401
        return True
    except ImportError:
        return False


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return bool(pw.chromium.executable_path) and Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


def _carga(res):
    """El contenido de una respuesta de herramienta como objeto Python (estructurado, o JSON del texto)."""
    st = getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)
    if st is not None:
        return st["result"] if isinstance(st, dict) and set(st) == {"result"} else st
    textos = [c.text for c in res.content if getattr(c, "text", None) is not None]
    vals = [json.loads(t) for t in textos]
    return vals[0] if len(vals) == 1 else vals


def _es_error(res) -> bool:
    return bool(getattr(res, "is_error", None) or getattr(res, "isError", None))


def _sesion(carpeta: Path, extra=()):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    raiz = str(Path(__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [raiz, os.environ.get("PYTHONPATH", "")]))}
    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "talos.mcp", "--recipes-dir", str(carpeta), *extra], env=env)

    @contextlib.asynccontextmanager
    async def ctx():
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as sesion:
                await sesion.initialize()
                yield sesion
    return ctx()


@pytest.mark.skipif(not _hay_mcp(), reason="SDK mcp no instalado (extra [mcp])")
@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_cliente_mcp_por_stdio_list_read_run_recipe(tmp_path):
    carpeta = tmp_path / "recetas"
    with _servidor() as base:
        _recetas(carpeta, base)

        async def caso():
            async with _sesion(carpeta, ("--allow-private",)) as s:     # el servidor de prueba es 127.0.0.1
                nombres = {t.name for t in (await s.list_tools()).tools}
                assert nombres == {"read", "run_recipe", "list_recipes"}

                lista = _carga(await s.call_tool("list_recipes", {}))
                assert {r["path"] for r in lista} == {"lee_dato.json", "escribe.json", "sub/anidada.json"}

                leido = _carga(await s.call_tool("read", {"url": base + "/"}))
                assert leido["ok"] and "valor-mcp-7" in leido["markdown"]
                assert leido["evidence"]["sha256"] and Path(leido["evidence"]["html_path"]).exists()

                corrida = _carga(await s.call_tool("run_recipe", {"recipe_path": "lee_dato", "query": "q"}))
                assert corrida["ok"], corrida
                assert corrida["data"]["dato"] == "valor-mcp-7"
                assert corrida["evidence"]["sha256"]

                # nunca cookies en lo que sale
                todo = json.dumps([leido, corrida, lista]).lower()
                assert "secreto-sintetico" not in todo and "set-cookie" not in todo

                # rutas fuera de la carpeta y receta de escritura: rechazadas
                for malo in ("../fuera", "sub/../../fuera.json", str(tmp_path / "x.json")):
                    res = await s.call_tool("run_recipe", {"recipe_path": malo})
                    assert _es_error(res), malo
                res = await s.call_tool("run_recipe", {"recipe_path": "escribe"})
                assert _es_error(res) and "allow-write" in json.dumps([c.text for c in res.content])
                res = await s.call_tool("read", {"url": "file:///etc/passwd"})
                assert _es_error(res)

        asyncio.run(asyncio.wait_for(caso(), 240))
