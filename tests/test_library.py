"""Biblioteca de recetas y enrutador (``talos.library``, ``Talos.do``), con un modelo doble determinista y sin red."""
import json
import subprocess
import sys
from types import SimpleNamespace

from talos import Talos
from talos.library import (Decision, DescripcionGenerada, RecipeLibrary, describe_recipe, normalizar_pedido)
from talos.recipe import Field, Recipe, Step


class ModeloDoble:
    """``extract`` determinista: la respuesta sale de una función del contenido; cuenta llamadas y tokens."""

    def __init__(self, respuesta):
        self.respuesta = respuesta
        self.llamadas = []
        self._log = []

    def extract(self, content, schema, instruction=None):
        self.llamadas.append((content, schema, instruction))
        self._log.append({"prompt_tokens": 100, "completion_tokens": 10})
        return schema.model_validate(self.respuesta(content, schema))

    def reset_usage(self):
        self._log = []

    def usage_totals(self):
        return {"calls": len(self._log), "input_tokens": sum(e["prompt_tokens"] for e in self._log),
                "output_tokens": sum(e["completion_tokens"] for e in self._log)}


def _biblioteca(tmp_path, **kw):
    d = tmp_path / "lib"
    d.mkdir()
    Recipe(name="precio", description="Precio actual de un producto por SKU", params=["sku"],
           param_docs={"sku": "código SKU, p. ej. SKU-123"}, start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/{sku}")],
           fields=[Field(name="precio")]).save(d / "precio.json")
    Recipe(name="stock", description="Unidades disponibles de un producto", params=["sku"],
           start_url="http://127.0.0.1:1/", steps=[Step(action="goto", url="http://127.0.0.1:1/s/{sku}")],
           fields=[Field(name="unidades")]).save(d / "stock.json")
    Recipe(name="cancelar", description="Cancela un pedido", params=["pedido"], start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/"), Step(action="click", target="x", submit=True)],
           ).save(d / "cancelar.json")
    Recipe(name="buscar", description="Busca productos por texto", start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/?q={query}")],
           fields=[Field(name="titulo")]).save(d / "buscar.json")
    return RecipeLibrary(d, **kw)


def _talos_falso(corridas):
    t = Talos()

    def run_recipe(recipe, query="", **kw):
        corridas.append((recipe.name, query, kw))
        return SimpleNamespace(ok=True, data={"precio": "9"}, error=None, evidence=None)
    t.run_recipe = run_recipe
    return t


def _por_regla(content, schema):
    pedido = content.split("PEDIDO:\n", 1)[1]
    if schema is Decision:
        if "precio" in pedido:
            return {"recipe": "precio", "params": {"sku": "SKU-123"} if "SKU-123" in pedido else {},
                    "reason": "precio"}
        if "cancela" in pedido:
            return {"recipe": "cancelar", "params": {"pedido": 7}}
        if "busca" in pedido:
            return {"recipe": "buscar", "query": "zapatos"}
        if "inventada" in pedido:
            return {"recipe": "no_existe"}
        return {"recipe": None, "reason": "nada encaja",
                "start_url": "https://ejemplo.test/x" if "https://ejemplo.test/x" in pedido else None}
    raise AssertionError(schema)


# ---- receta con descripción -------------------------------------------------------------------------------------
def test_receta_vieja_carga_y_la_descripcion_no_aparece_si_esta_vacia():
    r = Recipe.from_dict({"name": "vieja", "steps": [], "fields": []})
    assert r.description == "" and r.param_docs == {}
    d = r.to_dict()
    assert "description" not in d and "param_docs" not in d              # JSON viejo idéntico
    r2 = Recipe(name="n", params=["a"], description="hace algo", param_docs={"a": "el dato"})
    again = Recipe.from_json(r2.to_json())
    assert again.description == "hace algo" and again.param_docs == {"a": "el dato"}
    assert r2.structural_hash() == Recipe(name="n", params=["a"]).structural_hash()    # metadatos: no decertifican


def test_normalizar_pedido():
    assert normalizar_pedido("  ¿Cuál es el PRECIO, de SKU-123?  ") == normalizar_pedido("cual es el precio de sku-123")
    assert normalizar_pedido("sku-123") != normalizar_pedido("sku-124")


# ---- decide ---------------------------------------------------------------------------------------------------
def test_decide_elige_valida_y_cuenta_tokens(tmp_path):
    lib = _biblioteca(tmp_path)
    m = ModeloDoble(_por_regla)
    d = lib.decide("precio de SKU-123", m)
    assert d.ok and d.recipe == "precio" and d.params == {"sku": "SKU-123"} and d.source == "llm"
    assert d.usage == {"calls": 1, "input_tokens": 100, "output_tokens": 10}
    contenido = m.llamadas[0][0]
    assert "Precio actual de un producto por SKU" in contenido and "código SKU" in contenido
    assert len(m.llamadas) == 1


def test_sin_descripciones_solo_id_params_y_campos(tmp_path):
    lib = _biblioteca(tmp_path, use_descriptions=False)
    txt = lib.catalog_text()
    assert "Precio actual" not in txt and "id: precio" in txt and "devuelve: precio" in txt


def test_rn02_ninguna_encaja_falta_parametro_o_receta_inexistente(tmp_path):
    lib = _biblioteca(tmp_path)
    m = ModeloDoble(_por_regla)
    nada = lib.decide("cuéntame un chiste", m)
    assert not nada.ok and nada.recipe is None and "nada encaja" in nada.reason
    falta = lib.decide("precio del producto", m)                       # el modelo no trae el SKU
    assert not falta.ok and falta.recipe == "precio" and falta.missing == ["sku"]
    inex = lib.decide("receta inventada", m)
    assert not inex.ok and inex.recipe is None and "no existe" in inex.reason


def test_el_modelo_no_puede_meter_parametros_no_declarados(tmp_path):
    lib = _biblioteca(tmp_path)
    m = ModeloDoble(lambda c, s: {"recipe": "precio", "params": {"sku": "A1", "admin": "1", "../x": "y"}})
    d = lib.decide("precio", m)
    assert d.ok and d.params == {"sku": "A1"}


def test_receta_de_escritura_no_se_elige_sin_allow_write(tmp_path):
    lib = _biblioteca(tmp_path)
    m = ModeloDoble(_por_regla)
    d = lib.decide("cancela el pedido 7", m)
    assert not d.ok and d.chosen == "cancelar" and "ESCRIBE" in d.reason
    d2 = lib.decide("cancela el pedido 7", m, allow_write=True)
    assert d2.ok and d2.params == {"pedido": "7"}


def test_param_patterns_y_strict_params(tmp_path):
    d = tmp_path / "lib"
    d.mkdir()
    Recipe(name="r", params=["cedula"], param_patterns={"cedula": r"^\d{6,10}$"}, start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/")]).save(d / "r.json")
    lib = RecipeLibrary(d)
    malo = lib.decide("x", ModeloDoble(lambda c, s: {"recipe": "r", "params": {"cedula": "abc"}}))
    assert not malo.ok and malo.missing == ["cedula"] and "formato" in malo.reason
    bueno = lib.decide("x", ModeloDoble(lambda c, s: {"recipe": "r", "params": {"cedula": "123456"}}))
    assert bueno.ok
    estricta = RecipeLibrary(d, strict_params=True)
    inventado = estricta.decide("consulta la cedula 999999", ModeloDoble(
        lambda c, s: {"recipe": "r", "params": {"cedula": "123456"}}))      # el valor no está en el pedido
    assert not inventado.ok and inventado.missing == ["cedula"]


def test_el_modelo_que_falla_se_abstiene(tmp_path):
    lib = _biblioteca(tmp_path)

    def roto(c, s):
        raise ValueError("json inválido")
    d = lib.decide("precio de SKU-123", ModeloDoble(roto))
    assert not d.ok and "no dio una decisión válida" in d.reason


# ---- caché de decisiones --------------------------------------------------------------------------------------
def test_cache_misma_decision_sin_llamar_al_llm_y_se_invalida_al_cambiar_la_receta(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m = ModeloDoble(_por_regla)
    a = lib.decide("precio de SKU-123", m)
    b = lib.decide("  PRECIO de SKU-123?? ", m)                  # mismo pedido normalizado (el valor, tal cual)
    assert a.ok and b.ok and b.source == "cache" and b.recipe == "precio" and b.params == {"sku": "SKU-123"}
    assert len(m.llamadas) == 1 and b.usage["input_tokens"] == 0
    # persistida: otra biblioteca sobre la misma carpeta la reutiliza
    lib2 = RecipeLibrary(tmp_path / "lib", cache=True)
    assert lib2.decide("precio de SKU-123", m).source == "cache" and len(m.llamadas) == 1
    # cambiar una receta cambia la huella del catálogo → se vuelve a decidir
    r = Recipe.load(tmp_path / "lib" / "stock.json")
    r.description = "otra cosa"
    r.save(tmp_path / "lib" / "stock.json")
    assert RecipeLibrary(tmp_path / "lib", cache=True).decide("precio de SKU-123", m).source == "llm"
    # una abstención no se guarda en caché
    lib.decide("cuéntame un chiste", m)
    lib.decide("cuéntame un chiste", m)
    assert len(m.llamadas) == 4


def test_sin_cache_siempre_llama(tmp_path):
    lib = _biblioteca(tmp_path)
    m = ModeloDoble(_por_regla)
    lib.decide("precio de SKU-123", m)
    lib.decide("precio de SKU-123", m)
    assert len(m.llamadas) == 2 and not (tmp_path / "lib" / ".talos").exists()


# ---- Talos.do -------------------------------------------------------------------------------------------------
def test_do_decide_y_corre_la_receta_con_los_parametros(tmp_path):
    corridas = []
    t = _talos_falso(corridas)
    lib = _biblioteca(tmp_path)
    r = t.do("precio de SKU-123", library=lib, model=ModeloDoble(_por_regla))
    assert r.ok and r.data == {"precio": "9"} and r.recipe == "precio"
    assert corridas[0][0] == "precio" and corridas[0][2]["params"] == {"sku": "SKU-123"}
    assert corridas[0][2]["allow_mutation"] is False
    assert r.usage["input_tokens"] == 100
    q = t.do("busca zapatos", library=str(tmp_path / "lib"), model=ModeloDoble(_por_regla))   # la ruta también vale
    assert q.ok and corridas[1][1] == "zapatos"


def test_do_no_corre_nada_si_no_encaja_si_falta_un_dato_o_si_escribe(tmp_path):
    corridas = []
    t = _talos_falso(corridas)
    lib = _biblioteca(tmp_path)
    m = ModeloDoble(_por_regla)
    for pedido, esperado in (("un chiste", "nada encaja"), ("precio del producto", "faltan"),
                             ("cancela el pedido 7", "ESCRIBE")):
        r = t.do(pedido, library=lib, model=m)
        assert not r.ok and esperado in r.error and r.run is None
    assert t.do("precio del producto", library=lib, model=m).missing == ["sku"]
    assert corridas == []
    ok = t.do("cancela el pedido 7", library=lib, model=m, allow_write=True)
    assert ok.ok and corridas[0][2]["allow_mutation"] is True and "submit_ledger" in corridas[0][2]


def test_do_sin_modelo():
    r = Talos().do("x", library=".")
    assert not r.ok and "modelo" in r.error


def test_do_learn_explora_guarda_con_descripcion_y_corre(tmp_path, monkeypatch):
    from talos import agent
    corridas = []
    t = _talos_falso(corridas)
    lib = _biblioteca(tmp_path)
    visto = {}

    def explore_falso(objetivo, url, modelo, **kw):
        visto.update(objetivo=objetivo, url=url, mutacion=kw.get("allow_mutation"))
        rec = Recipe(name="titulo de la pagina", start_url=url, steps=[Step(action="goto", url=url)],
                     fields=[Field(name="titulo")])
        return agent.ExploreResult(recipe=rec, ok=True, note="ok")
    monkeypatch.setattr(agent, "explore", explore_falso)

    def respuesta(c, s):
        if s is DescripcionGenerada:
            return {"description": "Lee el título de la página de ejemplo", "param_docs": {}}
        return _por_regla(c, s)
    m = ModeloDoble(respuesta)
    sin = t.do("dime el titulo de https://ejemplo.test/x", library=lib, model=m)
    assert not sin.ok and not sin.learned and visto == {}                  # learn apagado: no explora
    r = t.do("dime el titulo de https://ejemplo.test/x", library=lib, model=m, learn=True)
    assert r.ok and r.learned and visto["mutacion"] is False and visto["url"] == "https://ejemplo.test/x"
    guardada = lib.get(r.recipe)
    assert guardada is not None and guardada.recipe.description == "Lee el título de la página de ejemplo"
    assert r.usage["calls"] == 2                                           # decisión + descripción
    assert corridas[-1][0] == "titulo de la pagina"


def test_do_learn_no_guarda_recetas_que_escriben_ni_sin_url(tmp_path, monkeypatch):
    from talos import agent
    t = _talos_falso([])
    lib = _biblioteca(tmp_path)
    n0 = len(lib.entries())

    def escribe(objetivo, url, modelo, **kw):
        rec = Recipe(name="x", start_url=url, steps=[Step(action="click", target="b", submit=True)],
                     fields=[Field(name="a")])
        return agent.ExploreResult(recipe=rec, ok=True)
    monkeypatch.setattr(agent, "explore", escribe)
    m = ModeloDoble(_por_regla)
    r = t.do("mira https://ejemplo.test/x", library=lib, model=m, learn=True)
    assert not r.ok and len(lib.entries()) == n0
    r2 = t.do("algo sin url", library=lib, model=m, learn=True)           # sin URL en el pedido: no hay dónde explorar
    assert not r2.ok and len(lib.entries()) == n0


# ---- describe_recipe ------------------------------------------------------------------------------------------
def test_describe_recipe_no_inventa_y_dice_lo_que_no_pudo_inferir():
    rec = Recipe(name="r", params=["sku", "color"], start_url="http://127.0.0.1:1/",
                 steps=[Step(action="fill", target="caja de SKU", value="{sku}")], fields=[Field(name="precio")])
    m = ModeloDoble(lambda c, s: {"description": " Consulta el precio de un SKU. ",
                                  "param_docs": {"sku": "código del producto", "color": "", "otro": "inventado"}})
    d = describe_recipe(rec, m)
    assert d.description == "Consulta el precio de un SKU."
    assert d.param_docs == {"sku": "código del producto"}                 # vacío y ajeno descartados
    assert d.sin_documentar == ["color"] and d.usage["calls"] == 1
    assert rec.description == ""                                          # solo propone
    contenido = m.llamadas[0][0]
    assert "caja de SKU" in contenido and "{sku}" in contenido and "precio" in contenido


def test_cli_record_description_y_describe(tmp_path, monkeypatch, capsys):
    from talos import cli
    f = tmp_path / "r.json"
    Recipe(name="r", params=["sku"], steps=[], fields=[Field(name="precio")]).save(f)
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: ModeloDoble(
        lambda c, s: {"description": "Precio de un SKU", "param_docs": {"sku": "código"}}))
    cli.main(["describe", str(f)])                                         # solo propone
    salida = json.loads(capsys.readouterr().out)
    assert salida["description"] == "Precio de un SKU" and Recipe.load(f).description == ""
    cli.main(["describe", str(f), "--write"])
    assert Recipe.load(f).description == "Precio de un SKU" and Recipe.load(f).param_docs == {"sku": "código"}
    r = Recipe.load(f)
    r.description = "escrita a mano"
    r.save(f)
    cli.main(["describe", str(f), "--write"])                              # no pisa lo escrito a mano
    assert Recipe.load(f).description == "escrita a mano"
    cli.main(["describe", str(f), "--write", "--overwrite"])
    assert Recipe.load(f).description == "Precio de un SKU"


def test_cli_record_acepta_description():
    from talos import cli
    args = cli._parser().parse_args(["record", "http://x", "n", "--description", "hace algo"])
    assert args.description == "hace algo"


def test_el_modulo_no_importa_el_sdk_mcp():
    codigo = "import sys; sys.modules['mcp'] = None; import talos.library, talos.mcp.server"
    r = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
