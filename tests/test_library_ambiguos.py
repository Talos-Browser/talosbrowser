"""t27b del enrutador: ambiguos con candidatos, mensaje de «falta» y caché de decisiones atómica (sin red)."""
import json
import threading
from unittest import mock

from talos import library as lib_mod
from talos.library import RecipeLibrary
from tests.test_library import ModeloDoble, _biblioteca, _por_regla, _talos_falso


def _con_alternativas(alternativas, elegida="precio"):
    def f(c, s):
        return {"recipe": elegida, "params": {"sku": "SKU-1"}, "alternatives": alternativas, "reason": "x"}
    return f


def test_ask_when_ambiguous_apagado_ignora_alternativas_y_no_cambia_la_instruccion(tmp_path):
    lib = _biblioteca(tmp_path)
    m = ModeloDoble(_con_alternativas(["stock"]))
    d = lib.decide("precio sku-1", m)
    assert d.ok and d.recipe == "precio" and d.candidates == []
    assert m.llamadas[0][2] == lib_mod._INSTRUCCION_RUTA


def test_ask_when_ambiguous_se_abstiene_con_candidatos(tmp_path):
    lib = _biblioteca(tmp_path, ask_when_ambiguous=True)
    m = ModeloDoble(_con_alternativas(["stock", "precio", "no_existe", "stock"]))
    d = lib.decide("info de sku-1", m)
    assert not d.ok and d.candidates == ["precio", "stock"] and d.chosen == "precio" and d.recipe is None
    assert "ambiguo" in d.reason and "alternatives" in m.llamadas[0][2]
    # Talos.do deja los candidatos a quien llama y no corre nada
    corridas = []
    r = lib_mod.do(_talos_falso(corridas), "info de sku-1", library=lib, model=m)
    assert not r.ok and r.candidates == ["precio", "stock"] and corridas == []


def test_ask_when_ambiguous_ignora_alternativas_sin_ambiguedad_real(tmp_path):
    lib = _biblioteca(tmp_path, ask_when_ambiguous=True)
    # vacía, inexistente o de escritura sin allow_write: no hay ambigüedad real
    for alt in ([], ["no_existe"], ["cancelar"]):
        d = lib.decide("precio sku-1", ModeloDoble(_con_alternativas(alt)))
        assert d.ok and d.recipe == "precio" and d.candidates == []
    # con allow_write la de escritura sí es una alternativa
    d = lib.decide("precio sku-1", ModeloDoble(_con_alternativas(["cancelar"])), allow_write=True)
    assert not d.ok and d.candidates == ["precio", "cancelar"]


def test_precise_missing_solo_agrega_su_clausula(tmp_path):
    m = ModeloDoble(_por_regla)
    _biblioteca(tmp_path, precise_missing=True).decide("precio sku-1", m)
    instr = m.llamadas[0][2]
    assert instr.startswith(lib_mod._INSTRUCCION_RUTA) and "'missing'" in instr[len(lib_mod._INSTRUCCION_RUTA):]
    assert "alternatives" not in instr


def test_falta_de_parametro_nombra_receta_y_dato(tmp_path):
    lib = _biblioteca(tmp_path, precise_missing=True)
    d = lib.decide("precio del producto", ModeloDoble(
        lambda c, s: {"recipe": "precio", "params": {}, "missing": ["sku"], "reason": "x"}))
    assert not d.ok and d.recipe == "precio" and d.missing == ["sku"] and "precio" in d.reason and "sku" in d.reason


def test_guardar_cache_es_atomico_y_no_deja_temporales(tmp_path):
    lib = _biblioteca(tmp_path, cache=True)
    m = ModeloDoble(_por_regla)
    assert lib.decide("precio de SKU-123", m).ok
    f = tmp_path / "lib" / ".talos" / "decisiones.json"
    antes = f.read_bytes()
    assert list(f.parent.glob("*.tmp")) == []
    # si el reemplazo falla, el archivo anterior queda intacto y no sobra el temporal
    with mock.patch.object(lib_mod.os, "replace", side_effect=OSError("disco")):
        assert lib.decide("precio de SKU-123 de nuevo", m).ok
    assert f.read_bytes() == antes and list(f.parent.glob("*.tmp")) == []


def test_guardar_cache_con_dos_escritores_nunca_deja_json_roto(tmp_path):
    lib_a = _biblioteca(tmp_path, cache=True)
    lib_b = RecipeLibrary(tmp_path / "lib", cache=True)
    f = tmp_path / "lib" / ".talos" / "decisiones.json"
    errores, parar = [], threading.Event()

    def escribir(lib, tag):
        lib._cargar_cache()
        for i in range(150):
            lib._decisiones[f"{tag}{i}"] = {"recipe": "precio", "params": {"sku": "x" * 200}, "query": ""}
            lib._guardar_cache()

    def leer():
        while not parar.is_set():
            try:
                json.loads(f.read_text(encoding="utf-8"))
            except (FileNotFoundError, PermissionError):     # PermissionError: Windows mientras se reemplaza
                pass
            except ValueError as e:                 # JSON a medias
                errores.append(e)

    ts = [threading.Thread(target=escribir, args=(lib_a, "a")), threading.Thread(target=escribir, args=(lib_b, "b"))]
    lector = threading.Thread(target=leer)
    lector.start()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    parar.set()
    lector.join()
    assert errores == []
    assert isinstance(json.loads(f.read_text(encoding="utf-8")), dict) and list(f.parent.glob("*.tmp")) == []
