"""Auditoría del servidor MCP (``--tool-per-recipe``): una receta con un parámetro que Python no acepta como nombre
de argumento (``from``, ``class``…) no tumba el servidor; se queda fuera de las herramientas por receta y sigue
disponible por ``run_recipe``. Se omite sin el SDK ``mcp``."""
import asyncio

import pytest

from talos.mcp.server import ServicioTalos
from talos.recipe import Field, Recipe, Step

from tests.test_mcp_server import _hay_mcp

pytestmark = pytest.mark.skipif(not _hay_mcp(), reason="SDK mcp no instalado (extra [mcp])")


def _precio(carpeta, base="http://127.0.0.1:1"):
    carpeta.mkdir(exist_ok=True)
    Recipe(name="Precio", description="Precio por SKU", params=["sku"], start_url=base + "/", identity="mcp",
           steps=[Step(action="goto", url=base + "/")], fields=[Field(name="dato", selector="#dato")]
           ).save(carpeta / "precio.json")


def _rango(carpeta):
    # «from»/«to»: nombres de parámetro naturales para un rango de fechas; «from» es palabra reservada de Python.
    Recipe(name="Rango", description="Movimientos entre dos fechas", params=["from", "to"], steps=[]
           ).save(carpeta / "rango.json")


def test_parametro_palabra_reservada_queda_fuera_de_las_herramientas(tmp_path):
    carpeta = tmp_path / "r"
    _precio(carpeta)
    _rango(carpeta)
    specs = {t["path"] for t in ServicioTalos(carpeta).herramientas_por_receta()}
    assert specs == {"precio.json"}
    # sigue en el listado (y por tanto disponible por run_recipe)
    assert "rango.json" in {x["path"] for x in ServicioTalos(carpeta).list_recipes()}


def test_una_receta_con_parametro_reservado_no_tumba_el_servidor(tmp_path):
    from talos.mcp.server import construir_servidor
    carpeta = tmp_path / "r"
    _precio(carpeta)
    _rango(carpeta)
    srv = construir_servidor(ServicioTalos(carpeta), tool_per_recipe=True)      # antes: ValueError al construir

    async def caso():
        nombres = {t.name for t in await srv.list_tools()}
        assert {"read", "run_recipe", "list_recipes", "recipe_precio"} <= nombres
        assert "recipe_rango" not in nombres
    asyncio.run(caso())


def test_receta_reservada_que_llega_despues_no_rompe_tools_list(tmp_path):
    from talos.mcp.server import construir_servidor
    carpeta = tmp_path / "r"
    _precio(carpeta)
    srv = construir_servidor(ServicioTalos(carpeta), tool_per_recipe=True)
    _rango(carpeta)                                   # aparece con el servidor andando

    async def caso():
        nombres = {t.name for t in await srv.list_tools()}      # antes: ValueError en cada tools/list
        assert "recipe_precio" in nombres and "recipe_rango" not in nombres
    asyncio.run(caso())
