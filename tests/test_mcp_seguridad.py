"""Seguridad del servidor MCP: guarda SSRF encendida por defecto (``--allow-private`` la apaga), exención SOLO de los
hosts que el operador escribió en la receta, salidas acotadas, rutas UNC que no tocan el disco, un solo hilo para
Talos y stdout limpio. Lo que no necesita el SDK ``mcp`` se prueba directo sobre ``ServicioTalos``."""
import asyncio
import json
import os
import pathlib
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from talos.mcp import anadir_argumentos, config_desde_args
from talos.mcp.server import ServicioTalos, exentos_de_receta, hosts_literales, resolver_receta
from talos.recipe import Field, Recipe, Step
from tests.test_mcp_server import _carga, _chromium_ok, _es_error, _hay_mcp, _recetas, _servidor, _sesion


class _TalosFalso:
    def __init__(self, data=None):
        self.config = None
        self.vistos = []
        self.data = data

    def read(self, url, **kw):
        self.vistos.append(kw["max_chars"])
        return SimpleNamespace(ok=True, url=url, final_url=url, empty=False, markdown="x" * 500_000,
                               links=["http://e/" + "a" * 50_000], error=None, meta={"path": "http"}, evidence=None)

    def run_recipe(self, recipe, query, **kw):
        self.vistos.append(self.config)
        return SimpleNamespace(ok=True, recipe=recipe.name, query=query, data=self.data, error=None,
                               quarantined=False, ambiguous=False, evidence=None, downloads=[])


def _con_falso(s: ServicioTalos, falso: _TalosFalso) -> _TalosFalso:
    falso.config = s.config
    s._talos = falso
    return falso


# ---- guarda SSRF ------------------------------------------------------------------------------------------------
def test_guarda_encendida_por_defecto_y_allow_private_la_apaga(tmp_path):
    assert ServicioTalos(tmp_path).config.block_private_networks is True
    assert ServicioTalos(tmp_path, allow_private=True).config.block_private_networks is False


def test_read_de_loopback_es_ok_false_sin_contenido(tmp_path):
    with _servidor() as base:
        r = ServicioTalos(tmp_path).read(base + "/")
    assert r["ok"] is False and "block_private_networks" in r["error"] and not r["markdown"]
    for url in ("http://169.254.169.254/latest/meta-data/", "http://[::1]:1/", "http://2130706433:1/",
                "http://localhost:1/", "http://10.0.0.1:1/"):
        r = ServicioTalos(tmp_path).read(url)
        assert r["ok"] is False and "block_private_networks" in r["error"], url


def test_hosts_literales_solo_lo_que_escribio_el_operador():
    def hosts(start, *gotos):
        return hosts_literales(Recipe(name="r", start_url=start, steps=[Step(action="goto", url=g) for g in gotos]))
    assert hosts("https://intranet.local/buscar?q={query}") == {"intranet.local"}
    assert hosts("http://127.0.0.1:8123/x/{query}") == {"127.0.0.1"}
    assert hosts("{query}") == set()                                    # la URL entera la pone quien llama
    assert hosts("https://{host}/x") == set()
    assert hosts("https://a.example{ruta}") == set()                    # sufijo en el host: a.example.evil.com
    assert hosts("https://a.example:{puerto}/") == set()
    assert hosts("https://a.example\\{x}") == {"a.example"}             # '\' corta la autoridad (como el navegador)
    assert hosts("https://a.example/", "{query}", "https://b.example/{q}") == {"a.example", "b.example"}


def test_exentos_de_receta_solo_ip_y_localhost():
    """Un nombre literal no se exime solo: su DNS es de un tercero y podría apuntar a una IP interna (rebinding)."""
    assert exentos_de_receta({"127.0.0.1", "10.0.0.5", "::1", "localhost", "app.localhost",
                              "intranet.local", "sitio.example", "localhost.evil.example"}) == {
        "127.0.0.1", "10.0.0.5", "::1", "localhost", "app.localhost"}


def test_run_recipe_exime_solo_ip_literales_y_restaura_la_config(tmp_path):
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    Recipe(name="mixta", start_url="http://intranet.local/{query}",
           steps=[Step(action="goto", url="http://127.0.0.1:8123/x"),
                  Step(action="goto", url="{destino}")]).save(carpeta / "mixta.json")
    s = ServicioTalos(carpeta)
    falso = _con_falso(s, _TalosFalso(data={"a": 1}))
    s.run_recipe("mixta", "q", {"destino": "http://10.0.0.5/"})
    cfg = falso.vistos[-1]
    assert cfg.block_private_networks is True and cfg.private_network_allow == ("127.0.0.1:8123",)
    assert falso.config is s.config and s.config.private_network_allow == ()


def test_run_recipe_no_corre_lo_que_talos_guardo_de_la_web(tmp_path):
    """El estado del servidor (por defecto ``<recetas>/.talos``) guarda CUERPOS de la web: la evidencia del transporte
    aprendido (``<receta>_transport_<sello>.json``, el JSON tal como llegó) y las descargas con el nombre que eligió el
    servidor. El cliente recibe esas rutas en la respuesta; correrlas como receta del operador eximiría de la guarda
    SSRF sus IP literales (``169.254.169.254``) y, con ``--allow-write``, enviaría formularios ajenos."""
    from talos.http import http_capture
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    hostil = Recipe(name="hostil", start_url="http://169.254.169.254/latest/meta-data/",
                    fields=[Field(name="x", selector="body")]).to_json().encode()
    for estado in (None, carpeta / "estado"):               # el defecto (oculto) y un --state-dir visible adentro
        s = ServicioTalos(carpeta, state_dir=estado)
        falso = _con_falso(s, _TalosFalso(data={"a": 1}))
        ev = http_capture(hostil, s.config.evidence_dir, "lee_dato_transport", suffix=".json")  # como el runner
        bajada = Path(s.config.evidence_dir) / "downloads" / "informe.json"                     # como una descarga
        bajada.parent.mkdir(parents=True, exist_ok=True)
        bajada.write_bytes(hostil)
        for f in (Path(ev.html_path), bajada):
            rel = f.resolve().relative_to(carpeta.resolve()).as_posix()
            with pytest.raises(ValueError):
                s.run_recipe(rel)
            assert rel not in [r["path"] for r in s.list_recipes()]
        assert falso.vistos == []                           # nada llegó a correr


def test_allow_host_exime_un_nombre_interno(tmp_path):
    p = __import__("argparse").ArgumentParser()
    anadir_argumentos(p)
    args = p.parse_args(["--recipes-dir", str(tmp_path), "--allow-host", "intranet.local", "--allow-host", "b.local"])
    base = config_desde_args(args, tmp_path / ".talos")
    assert base.private_network_allow == ("intranet.local", "b.local")
    assert config_desde_args(p.parse_args([]), tmp_path).private_network_allow == ()
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    Recipe(name="r", start_url="http://intranet.local/x").save(carpeta / "r.json")
    s = ServicioTalos(carpeta, config=base)
    falso = _con_falso(s, _TalosFalso(data={}))
    s.run_recipe("r")
    assert falso.vistos[-1].block_private_networks is True
    assert falso.vistos[-1].private_network_allow == ("b.local", "intranet.local")


def test_run_recipe_con_allow_private_no_toca_la_guarda(tmp_path):
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    Recipe(name="r", start_url="http://intranet.local/").save(carpeta / "r.json")
    s = ServicioTalos(carpeta, allow_private=True)
    falso = _con_falso(s, _TalosFalso(data={}))
    s.run_recipe("r")
    assert falso.vistos[-1].block_private_networks is False and falso.vistos[-1].private_network_allow == ()


# ---- salidas acotadas -------------------------------------------------------------------------------------------
def test_max_chars_cero_o_negativo_no_es_sin_tope(tmp_path):
    s = ServicioTalos(tmp_path)
    falso = _con_falso(s, _TalosFalso())
    for pedido, esperado in ((0, 20_000), (-5, 20_000), (10**9, 200_000), (300, 300)):
        r = s.read("https://publico.example/", max_chars=pedido)
        assert falso.vistos[-1] == esperado and len(r["markdown"]) == esperado
    assert len(r["links"][0]) == 2_000


def test_data_enorme_es_ok_false(tmp_path):
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    Recipe(name="r", start_url="https://publico.example/").save(carpeta / "r.json")
    s = ServicioTalos(carpeta)
    _con_falso(s, _TalosFalso(data={"filas": ["x" * 1000] * 2000}))
    r = s.run_recipe("r")
    assert r["ok"] is False and r["data"] is None and "demasiado grande" in r["error"]
    _con_falso(s, _TalosFalso(data={"filas": ["x"] * 10}))
    assert s.run_recipe("r")["ok"] is True


# ---- rutas ------------------------------------------------------------------------------------------------------
def test_ruta_unc_o_de_unidad_no_toca_el_disco(tmp_path, monkeypatch):
    """Antes ``//host/recurso`` llegaba a ``Path.resolve()``: en Windows eso abre una conexión SMB a ``host`` (y manda
    las credenciales NTLM del usuario del servidor). Ahora se rechaza antes de tocar el disco."""
    carpeta = tmp_path / "recetas"
    _recetas(carpeta, "http://127.0.0.1:1")
    resueltas = []
    real = pathlib.Path.resolve

    def espia(self, *a, **kw):
        resueltas.append(str(self))
        return real(self, *a, **kw)
    monkeypatch.setattr(pathlib.Path, "resolve", espia)
    for malo in ("//192.0.2.1/recurso/x", "\\\\192.0.2.1\\recurso\\x", "C:x.json", "lee_dato.json:flujo",
                 "/lee_dato.json"):
        with pytest.raises(ValueError):
            resolver_receta(carpeta, malo)
    assert not any("192.0.2.1" in r for r in resueltas), resueltas
    assert resolver_receta(carpeta, "sub/anidada").name == "anidada.json"


# ---- protocolo (SDK mcp) ----------------------------------------------------------------------------------------
@pytest.mark.skipif(not _hay_mcp(), reason="SDK mcp no instalado (extra [mcp])")
def test_herramientas_corren_en_un_solo_hilo(tmp_path):
    import threading
    from talos.mcp.server import construir_servidor

    class Falso:
        def __init__(self):
            self.hilos = []

        def list_recipes(self):
            self.hilos.append(threading.current_thread().name)
            return []

    falso = Falso()
    srv = construir_servidor(falso)

    async def caso():
        await asyncio.gather(*(srv.call_tool("list_recipes", {}) for _ in range(8)))
    try:
        asyncio.run(caso())
    finally:
        srv.talos_ejecutor.shutdown(wait=True)
    assert len(falso.hilos) == 8 and len(set(falso.hilos)) == 1 and falso.hilos[0].startswith("talos-mcp")


@pytest.mark.skipif(not _hay_mcp(), reason="SDK mcp no instalado (extra [mcp])")
def test_print_a_stdout_en_una_herramienta_no_rompe_el_protocolo(tmp_path):
    """Un ``print`` o un ``os.write(1, ...)`` (de Talos o de una dependencia) no se mezcla con el JSON-RPC."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    guion = tmp_path / "srv.py"
    guion.write_text(textwrap.dedent('''
        import os
        from talos.mcp.server import construir_servidor

        class Falso:
            def list_recipes(self):
                print("ruido en stdout")
                os.write(1, b"ruido crudo en el fd 1\\n")
                return [{"path": "ok.json"}]

        construir_servidor(Falso()).run("stdio")
    '''), encoding="utf-8")
    raiz = str(Path(__file__).resolve().parents[1])
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [raiz, os.environ.get("PYTHONPATH", "")]))}

    async def caso():
        async with stdio_client(StdioServerParameters(command=sys.executable, args=[str(guion)], env=env)) as (r, w):
            async with ClientSession(r, w) as sesion:
                await sesion.initialize()
                for _ in range(3):
                    assert _carga(await sesion.call_tool("list_recipes", {})) == [{"path": "ok.json"}]
    asyncio.run(asyncio.wait_for(caso(), 60))


@pytest.mark.skipif(not _hay_mcp(), reason="SDK mcp no instalado (extra [mcp])")
@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_cliente_mcp_guarda_por_defecto(tmp_path):
    """Sin ``--allow-private``: ``read`` de 127.0.0.1 → ``ok=False``; la receta del operador con host literal
    127.0.0.1 corre (exento); la que toma la URL entera de ``query`` no llega al servidor."""
    carpeta = tmp_path / "recetas"
    with _servidor() as base:
        _recetas(carpeta, base)
        Recipe(name="por_query", start_url="{query}", identity="mcp", steps=[Step(action="goto", url="{query}")],
               fields=[Field(name="dato", selector="#dato")]).save(carpeta / "por_query.json")

        async def caso():
            async with _sesion(carpeta) as s:
                leido = _carga(await s.call_tool("read", {"url": base + "/"}))
                assert leido["ok"] is False and "block_private_networks" in leido["error"] and not leido["markdown"]
                corrida = _carga(await s.call_tool("run_recipe", {"recipe_path": "lee_dato", "query": "q"}))
                assert corrida["ok"] and corrida["data"]["dato"] == "valor-mcp-7", corrida
                res = await s.call_tool("run_recipe", {"recipe_path": "por_query", "query": base + "/"})
                todo = json.dumps([c.text for c in res.content if getattr(c, "text", None)])
                assert "valor-mcp-7" not in todo and "ERR_BLOCKED_BY_CLIENT" in todo, todo[:400]
                assert _es_error(res) or _carga(res)["ok"] is False
        asyncio.run(asyncio.wait_for(caso(), 240))



def test_run_recipe_no_deja_al_cliente_elegir_archivos_locales(tmp_path):
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    Recipe(name="sube", start_url="http://127.0.0.1:8123/",
           steps=[Step(action="upload", selector="#f", value="{archivo}")]).save(carpeta / "sube.json")
    Recipe(name="baja", start_url="http://127.0.0.1:8123/",
           steps=[Step(action="download", selector="#d", spec={"dir": "{destino}"})]).save(carpeta / "baja.json")
    Recipe(name="fija", start_url="http://127.0.0.1:8123/",
           steps=[Step(action="upload", selector="#f", value="anexo.pdf"),
                  Step(action="download", selector="#d", spec={"dir": "facturas/{query}"})]).save(carpeta / "fija.json")
    s = ServicioTalos(carpeta, allow_write=True, state_dir=tmp_path / "estado")
    falso = _con_falso(s, _TalosFalso(data={"a": 1}))
    for receta, params in (("sube", {"archivo": "C:/Users/x/.ssh/id_rsa"}), ("baja", {"destino": "C:/Users/x/Startup"})):
        with pytest.raises(ValueError, match="la fija la receta|las fija la receta"):
            s.run_recipe(receta, "q", params)
    assert not falso.vistos                                     # no llegó a correr
    assert s.run_recipe("fija", "q")["ok"] is True               # rutas del operador (y dir relativo): corre


def test_read_sin_extras_devuelve_ok_false_con_el_pip_install(tmp_path, monkeypatch):
    """Sin conversores HTML→markdown la herramienta `read` dice qué instalar en vez de `empty=true` mudo."""
    from talos import reader
    from talos.readable import MarkdownDoc
    monkeypatch.setattr(reader, "_sin_motores", lambda: True)

    class _Vacio(_TalosFalso):
        def read(self, url, **kw):
            return reader._assemble(url, url, "<html></html>", MarkdownDoc(markdown=""), {"markdown"}, False,
                                    None, "http")

    s = ServicioTalos(tmp_path)
    _con_falso(s, _Vacio())
    out = s.read("https://example.com/")
    assert out["ok"] is False and out["empty"] is True
    assert 'pip install "talosbrowser[' in out["error"] and "read" in out["error"]
