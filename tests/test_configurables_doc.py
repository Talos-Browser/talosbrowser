"""``docs/configurables.md`` es la lista viva de lo configurable: sus tablas se generan del código y no envejecen.

Si una prueba falla tras agregar o cambiar una opción: ``python docs/generar_configurables.py`` y revisar el diff.
"""
import importlib.util
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


def _gen():
    spec = importlib.util.spec_from_file_location("generar_configurables", RAIZ / "docs" / "generar_configurables.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_las_tablas_estan_al_dia():
    gen = _gen()
    assert gen.generar() == gen.DOC.read_text(encoding="utf-8"), \
        "docs/configurables.md está desactualizado: correr python docs/generar_configurables.py"


def test_toda_variable_de_entorno_esta_descrita():
    assert "(sin describir)" not in _gen().generar()


def test_todo_campo_de_config_tiene_fila_en_el_readme():
    from talos.config import Config
    import dataclasses
    txt = _gen().generar()
    for f in dataclasses.fields(Config):
        assert f"| `{f.name}` |" in txt
    assert "**falta**" not in txt
