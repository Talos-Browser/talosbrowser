"""Auditoría del enrutador (``talos.library``): la caché de decisiones no guarda ``secret_params`` y no devuelve los
parámetros de OTRO pedido que solo se parece al normalizar. Modelo doble determinista, sin red ni navegador."""
import json
import re
from types import SimpleNamespace

from talos import Talos
from talos.config import Config
from talos.library import Decision, RecipeLibrary
from talos.recipe import Field, Recipe, Step

SECRETO = "S3cr3t-Clave-77"


class ModeloDoble:
    """``extract`` determinista: la respuesta sale de una función del PEDIDO; cuenta las llamadas."""

    def __init__(self, respuesta):
        self.respuesta = respuesta
        self.llamadas = []

    def extract(self, content, schema, instruction=None):
        pedido = content.split("PEDIDO:\n", 1)[1]
        self.llamadas.append(pedido)
        assert schema is Decision
        return schema.model_validate(self.respuesta(pedido))


def _biblioteca(tmp_path, **kw):
    d = tmp_path / "lib"
    d.mkdir()
    Recipe(name="saldo", description="Saldo de la cuenta con usuario y clave", params=["usuario", "clave"],
           start_url="http://127.0.0.1:1/", steps=[Step(action="goto", url="http://127.0.0.1:1/")],
           fields=[Field(name="saldo")]).save(d / "saldo.json")
    Recipe(name="precio", description="Precio de un producto por SKU", params=["sku"], start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/{sku}")], fields=[Field(name="precio")]).save(d / "precio.json")
    Recipe(name="titular", description="Titular de un número de teléfono", params=["telefono"],
           start_url="http://127.0.0.1:1/", steps=[Step(action="goto", url="http://127.0.0.1:1/t/{telefono}")],
           fields=[Field(name="titular")]).save(d / "titular.json")
    Recipe(name="persona", description="Ficha de una persona por apellido", params=["apellido"],
           start_url="http://127.0.0.1:1/", steps=[Step(action="goto", url="http://127.0.0.1:1/p/{apellido}")],
           fields=[Field(name="ficha")]).save(d / "persona.json")
    return RecipeLibrary(d, **kw)


def _literal(pedido):
    """Como un LLM bueno: copia el valor TAL CUAL aparece en el pedido."""
    m = re.search(r"usuario (\S+) y clave (\S+)", pedido)
    if m:
        return {"recipe": "saldo", "params": {"usuario": m.group(1), "clave": m.group(2)}}
    m = re.search(r"(?i)sku-\w+", pedido)
    if m:
        return {"recipe": "precio", "params": {"sku": m.group(0)}}
    m = re.search(r"\+?\d{10,}", pedido)
    if m:
        return {"recipe": "titular", "params": {"telefono": m.group(0)}}
    m = re.search(r"apellido (\w+)", pedido)
    if m:
        return {"recipe": "persona", "params": {"apellido": m.group(1)}}
    return {"recipe": None}


def _talos(corridas, **cfg):
    t = Talos(config=Config(**cfg)) if cfg else Talos()

    def run_recipe(recipe, query="", **kw):
        corridas.append((recipe.name, kw.get("params")))
        return SimpleNamespace(ok=True, data={"saldo": "1"}, error=None, evidence=None)
    t.run_recipe = run_recipe
    return t


# ---- 1. secret_params no llega a decisiones.json ---------------------------------------------------------------------
def test_un_secret_param_no_queda_en_decisiones_json(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m, corridas = ModeloDoble(_literal), []
    t = _talos(corridas, secret_params=("clave",))
    pedido = f"saldo con usuario ana y clave {SECRETO}"
    r = t.do(pedido, library=lib, model=m)
    assert r.ok and r.params == {"usuario": "ana", "clave": SECRETO}       # el dato sigue llegando a la receta
    assert corridas[-1] == ("saldo", {"usuario": "ana", "clave": SECRETO})
    f = lib.state_dir / "decisiones.json"
    assert not f.exists() or SECRETO not in f.read_text(encoding="utf-8")
    assert all(SECRETO not in json.dumps(v) for v in lib._cargar_cache().values())   # ni en memoria
    # sin caché para ese pedido: el segundo vuelve a preguntar (y sigue bien)
    r2 = t.do(pedido, library=lib, model=m)
    assert r2.ok and r2.params["clave"] == SECRETO and len(m.llamadas) == 2


def test_sin_secret_params_la_decision_se_cachea_como_antes(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m, corridas = ModeloDoble(_literal), []
    t = _talos(corridas)
    pedido = f"saldo con usuario ana y clave {SECRETO}"
    assert t.do(pedido, library=lib, model=m).ok
    r2 = t.do(pedido, library=lib, model=m)
    assert r2.ok and r2.decision.source == "cache" and len(m.llamadas) == 1
    assert SECRETO in (lib.state_dir / "decisiones.json").read_text(encoding="utf-8")   # sin declararlo, como antes


def test_un_secret_param_de_otra_receta_no_impide_cachear(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m, corridas = ModeloDoble(_literal), []
    t = _talos(corridas, secret_params=("clave",))
    assert t.do("precio de SKU-123", library=lib, model=m).ok
    assert t.do("precio de SKU-123", library=lib, model=m).decision.source == "cache"


def test_decide_directo_con_secret_params(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m = ModeloDoble(_literal)
    d = lib.decide(f"saldo con usuario ana y clave {SECRETO}", m, secret_params=("clave",))
    assert d.ok and d.params["clave"] == SECRETO
    assert not (lib.state_dir / "decisiones.json").exists()


# ---- 2. la caché no devuelve los parámetros de otro pedido -----------------------------------------------------------
def test_mayusculas_distintas_en_el_valor_no_reusan_la_decision(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m = ModeloDoble(_literal)
    assert lib.decide("precio de SKU-abc", m).params == {"sku": "SKU-abc"}
    d = lib.decide("precio de SKU-ABC", m)          # el mismo pedido normalizado, OTRO código
    assert d.ok and d.params == {"sku": "SKU-ABC"} and d.source == "llm"


def test_un_signo_que_la_normalizacion_borra_no_reusa_la_decision(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m = ModeloDoble(_literal)
    assert lib.decide("titular del +573001234567", m).params == {"telefono": "+573001234567"}
    d = lib.decide("titular del 573001234567", m)
    assert d.ok and d.params == {"telefono": "573001234567"} and d.source == "llm"
    assert lib.decide("titular del 573001234567", m).source == "cache"          # y ahora ése queda cacheado
    d = lib.decide("titular del +573001234567", m)       # el valor cacheado está DENTRO, pero con un «+» pegado
    assert d.params == {"telefono": "+573001234567"} and d.source == "llm"


def test_una_tilde_en_el_valor_no_reusa_la_decision(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m = ModeloDoble(_literal)
    assert lib.decide("ficha del apellido Peña", m).params == {"apellido": "Peña"}
    d = lib.decide("ficha del apellido Pena", m)
    assert d.params == {"apellido": "Pena"} and d.source == "llm"


def test_la_caché_sigue_sirviendo_si_solo_cambia_lo_que_no_es_valor(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m = ModeloDoble(_literal)
    assert lib.decide("¿Precio de SKU-123?", m).ok
    d = lib.decide("precio de SKU-123", m)               # mayúsculas y signos FUERA del valor: misma decisión
    assert d.ok and d.source == "cache" and d.params == {"sku": "SKU-123"} and len(m.llamadas) == 1
    d = lib.decide("PRECIO, de SKU-123?", m)
    assert d.source == "cache" and len(m.llamadas) == 1
