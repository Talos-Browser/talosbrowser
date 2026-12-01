"""``talos mcp --tool-per-recipe``: una herramienta MCP por receta, con las garantías de ``run_recipe``. La lógica se
prueba directo y el protocolo con el cliente del SDK por stdio. Se omite sin el SDK ``mcp`` (y sin Chromium la corrida)."""
import asyncio
import json

import pytest

from talos.mcp.server import ServicioTalos, nombre_herramienta
from talos.recipe import Field, Recipe, Step

from tests.test_mcp_server import _carga, _chromium_ok, _es_error, _hay_mcp, _recetas, _servidor, _sesion

pytestmark = pytest.mark.skipif(not _hay_mcp(), reason="SDK mcp no instalado (extra [mcp])")


def _con_descripcion(carpeta, base):
    carpeta.mkdir(exist_ok=True)
    Recipe(name="Precio de producto", description="Precio actual de un producto por SKU", params=["sku"],
           param_docs={"sku": "código SKU del producto"}, start_url=base + "/", identity="mcp",
           steps=[Step(action="goto", url=base + "/")], fields=[Field(name="dato", selector="#dato")]
           ).save(carpeta / "precio.json")


def test_nombre_herramienta_es_seguro_y_no_choca():
    assert nombre_herramienta("sub/Mi Receta.json") == "recipe_sub_mi_receta"
    assert nombre_herramienta("../x/ñ.json").startswith("recipe_") and all(
        c.isalnum() or c == "_" for c in nombre_herramienta("a b!.json"))
    larga = nombre_herramienta("x" * 300 + ".json")
    assert len(larga) <= 64
    a = nombre_herramienta("a-b.json", set())
    b = nombre_herramienta("a_b.json", {a})                  # mismo slug: el segundo lleva sufijo
    assert a != b and len(b) <= 64


def test_listar_incluye_descripcion_solo_si_la_receta_la_trae(tmp_path):
    _con_descripcion(tmp_path / "r", "http://127.0.0.1:1")
    Recipe(name="vieja").save(tmp_path / "r" / "vieja.json")
    por = {x["path"]: x for x in ServicioTalos(tmp_path / "r").list_recipes()}
    assert por["precio.json"]["description"] == "Precio actual de un producto por SKU"
    assert por["precio.json"]["param_docs"] == {"sku": "código SKU del producto"}
    assert "description" not in por["vieja.json"] and "param_docs" not in por["vieja.json"]


def test_herramientas_por_receta_excluye_escritura_ajenas_y_parametros_raros(tmp_path):
    carpeta = tmp_path / "r"
    _recetas(carpeta, "http://127.0.0.1:1")                  # lee_dato, escribe (submit), sub/anidada
    _con_descripcion(carpeta, "http://127.0.0.1:1")
    Recipe(name="raro", params=["con espacio"], steps=[]).save(carpeta / "raro.json")
    Recipe(name="query", params=["query"], steps=[]).save(carpeta / "query.json")
    Recipe(name="sube", params=["f"], steps=[Step(action="upload", target="x", value="{f}")]).save(carpeta / "sube.json")
    nombres = {t["path"] for t in ServicioTalos(carpeta).herramientas_por_receta()}
    assert nombres == {"lee_dato.json", "sub/anidada.json", "precio.json"}
    con_escritura = {t["path"] for t in ServicioTalos(carpeta, allow_write=True).herramientas_por_receta()}
    assert "escribe.json" in con_escritura and "sube.json" not in con_escritura


def test_el_servidor_expone_esquema_descripcion_y_se_actualiza(tmp_path):
    from talos.mcp.server import construir_servidor
    carpeta = tmp_path / "r"
    _con_descripcion(carpeta, "http://127.0.0.1:1")
    srv = construir_servidor(ServicioTalos(carpeta), tool_per_recipe=True)

    async def caso():
        tools = {t.name: t for t in await srv.list_tools()}
        assert {"read", "run_recipe", "list_recipes", "recipe_precio"} <= set(tools)
        t = tools["recipe_precio"]
        assert "Precio actual de un producto por SKU" in t.description and "Devuelve: dato" in t.description
        esq = t.input_schema
        assert esq["required"] == ["sku"] and esq["properties"]["sku"]["type"] == "string"
        assert esq["properties"]["sku"]["description"] == "código SKU del producto"
        assert "query" in esq["properties"] and "query" not in esq["required"]
        # receta nueva en la carpeta → aparece sin reiniciar; una borrada → desaparece
        Recipe(name="otra", description="Otra", params=["a", "b"], steps=[]).save(carpeta / "otra.json")
        (carpeta / "precio.json").unlink()
        tools = {t.name for t in await srv.list_tools()}
        assert "recipe_otra" in tools and "recipe_precio" not in tools
    asyncio.run(caso())


def test_sin_el_flag_las_herramientas_son_las_de_siempre(tmp_path):
    from talos.mcp.server import construir_servidor
    carpeta = tmp_path / "r"
    _con_descripcion(carpeta, "http://127.0.0.1:1")
    srv = construir_servidor(ServicioTalos(carpeta))
    assert {t.name for t in asyncio.run(srv.list_tools())} == {"read", "run_recipe", "list_recipes"}


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_cliente_mcp_llama_a_la_herramienta_de_una_receta(tmp_path):
    carpeta = tmp_path / "recetas"
    with _servidor() as base:
        _recetas(carpeta, base)

        async def caso():
            async with _sesion(carpeta, ("--allow-private", "--tool-per-recipe")) as s:
                nombres = {t.name for t in (await s.list_tools()).tools}
                assert {"recipe_lee_dato", "recipe_sub_anidada"} <= nombres
                assert "recipe_escribe" not in nombres          # solo lectura: la de escritura no se ofrece
                corrida = _carga(await s.call_tool("recipe_lee_dato", {"query": "q"}))
                assert corrida["ok"], corrida
                assert corrida["data"]["dato"] == "valor-mcp-7" and corrida["evidence"]["sha256"]
                assert "secreto-sintetico" not in json.dumps(corrida).lower()
                # una receta de escritura no se puede llamar por su nombre aunque el cliente lo invente
                assert _es_error(await s.call_tool("recipe_escribe", {}))

        asyncio.run(asyncio.wait_for(caso(), 240))
