"""``docs/opciones.md`` es el inventario para quien usa Talos: cada opción con qué hace, para qué sirve, sus valores, su
valor por defecto y un ejemplo. Estas pruebas fallan si falta una opción nueva, si el valor por defecto escrito ya no es
el del código, si algo encendido por defecto no está en su tabla o si un ejemplo ``Config(...)`` ya no construye.

Si una falla tras agregar o cambiar una opción: escribir o corregir su entrada en ``docs/opciones.md``.
"""
import argparse
import ast
import dataclasses
import importlib.util
import re
import warnings
from pathlib import Path

from talos.config import Config, Headless

RAIZ = Path(__file__).resolve().parent.parent
DOC = RAIZ / "docs" / "opciones.md"

# Lo que actúa por defecto sin ser un bool en True (el resto de la tabla lo da el código: todo bool que viene en True).
ACTIVOS_NO_BOOL = ("learned_state", "explore_observation", "profile_cache_max_mb", "browser_env_scrub",
                   "min_delay_ms", "max_delay_ms")
# Ejemplos que el documento escribe para mostrar un error.
ERRORES_A_PROPOSITO = {"Config(heal_frme=False)"}


def _gen():
    spec = importlib.util.spec_from_file_location("generar_configurables", RAIZ / "docs" / "generar_configurables.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _txt() -> str:
    return DOC.read_text(encoding="utf-8")


def _campos() -> list:
    return [f for f in dataclasses.fields(Config) if not f.name.startswith("_")]


def _entradas(txt: str) -> dict:
    """``{campo: texto}`` de cada encabezado ``### `campo``` del documento."""
    partes = re.split(r"^### `([a-z_]+)`[ \t]*$", txt, flags=re.M)
    return {partes[i]: partes[i + 1] for i in range(1, len(partes), 2)}


def _llamadas_config(txt: str) -> list:
    """Cada ``Config(...)`` escrito en el documento, con su paréntesis de cierre (pueden ocupar varias líneas)."""
    out = []
    for m in re.finditer(r"(?<![\w.])Config\(", txt):
        j, prof = m.end(), 1
        while j < len(txt) and prof:
            prof += {"(": 1, ")": -1}.get(txt[j], 0)
            j += 1
        out.append(txt[m.start():j])
    return out


def _literal(nodo) -> bool:
    """¿El valor se puede evaluar sin nada de afuera? Constantes, tuplas, listas, aritmética y ``Headless.X``."""
    if isinstance(nodo, ast.Constant):
        return True
    if isinstance(nodo, (ast.Tuple, ast.List)):
        return all(_literal(e) for e in nodo.elts)
    if isinstance(nodo, ast.BinOp):
        return _literal(nodo.left) and _literal(nodo.right)
    if isinstance(nodo, ast.UnaryOp):
        return _literal(nodo.operand)
    return isinstance(nodo, ast.Attribute) and isinstance(nodo.value, ast.Name) and nodo.value.id == "Headless"


def test_cada_campo_de_config_tiene_su_entrada_y_ninguna_sobra():
    ent = _entradas(_txt())
    nombres = {f.name for f in _campos()}
    assert not sorted(nombres - set(ent)), "campos de Config sin entrada en docs/opciones.md"
    assert not sorted(set(ent) - nombres), "entradas de docs/opciones.md que ya no son campos de Config"


def test_cada_entrada_trae_defecto_explicacion_y_ejemplo():
    for nombre, texto in _entradas(_txt()).items():
        assert "**Por defecto:**" in texto, nombre
        assert "**Ejemplo:**" in texto, nombre
        assert f"{nombre}=" in texto, f"{nombre}: el ejemplo no usa el campo"
        cuerpo = [ln for ln in texto.splitlines() if ln.strip() and not ln.startswith("**Por defecto:**")]
        assert len(" ".join(cuerpo)) > 80, f"{nombre}: falta decir qué hace"


def test_el_defecto_escrito_es_el_del_codigo():
    gen, ent = _gen(), _entradas(_txt())
    for f in _campos():
        m = re.search(r"\*\*Por defecto:\*\* `(.*?)`(?: ·|[ \t]*$)", ent[f.name], flags=re.M)
        assert m, f"{f.name}: sin «Por defecto»"
        assert m.group(1) == gen._default(f), f"{f.name}: dice {m.group(1)}, el código {gen._default(f)}"


def test_lo_encendido_por_defecto_esta_en_su_tabla():
    tabla = _txt().split("## Encendido por defecto", 1)[1].split("\n## ", 1)[0]
    for f in _campos():
        if f.default is True:
            assert f"`{f.name}=True`" in tabla, f"{f.name} viene encendido y no está en «Encendido por defecto»"
    for nombre in ACTIVOS_NO_BOOL:
        assert f"`{nombre}=" in tabla, nombre


def test_cada_variable_de_entorno_esta():
    txt, usadas = _txt(), set()
    for py in (RAIZ / "talos").rglob("*.py"):
        usadas.update(re.findall(r"\"(TALOS_[A-Z0-9_]+)\"", py.read_text(encoding="utf-8")))
    assert usadas
    assert not sorted(v for v in usadas if f"`{v}`" not in txt), "variables de entorno sin describir"


def test_cada_subcomando_de_la_cli_esta():
    from talos.cli import _parser
    sub = next(a for a in _parser()._actions if isinstance(a, argparse._SubParsersAction))
    txt = _txt()
    assert not [n for n in sub.choices if f"| `{n}` |" not in txt], "subcomandos de la CLI sin fila"


def test_los_ejemplos_config_construyen_sin_avisos():
    probados = 0
    for texto in _llamadas_config(_txt()):
        if texto in ERRORES_A_PROPOSITO:
            continue
        try:
            nodo = ast.parse(texto, mode="eval").body
        except SyntaxError:
            continue
        if nodo.args or not all(_literal(k.value) for k in nodo.keywords):
            continue                      # Config(...) en prosa, os.environ[...] o una función: no se evalúan aquí
        kw = {k.arg: eval(compile(ast.Expression(k.value), "<opciones.md>", "eval"), {"Headless": Headless})
              for k in nodo.keywords}
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            Config(**{"strict_config": True, **kw})
        probados += 1
    assert probados >= 80, probados       # el extractor sigue encontrando los ejemplos


def test_el_readme_y_el_error_de_campo_apuntan_al_inventario():
    assert "docs/opciones.md" in (RAIZ / "README.md").read_text(encoding="utf-8")
    try:
        Config(campo_que_no_existe_ni_se_parece=1)
    except TypeError as e:
        assert "docs/opciones.md" in str(e)
