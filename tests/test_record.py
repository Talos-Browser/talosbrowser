"""Tests del modo GRABAR (Fase 3): el ensamblado receta ← acciones (función pura, sin navegador)."""
from talos.record import _slug, assemble_recipe
from talos.recipe import CLICK, FILL, GOTO, WAIT, Recipe


def test_assemble_basic():
    actions = [
        {"kind": "fill", "selector": "#cedula", "label": "Número de documento", "value": "123"},
        {"kind": "click", "selector": "#buscar", "label": "Consultar"},
        {"kind": "field", "selector": ".resultado .estado", "label": "Estado", "value": "VIGENTE"},
    ]
    r = assemble_recipe("mi_fuente", "https://e.com", actions)
    assert [s.action for s in r.steps] == [GOTO, WAIT, FILL, CLICK]
    assert r.steps[2].selector == "#cedula" and r.steps[2].target == "Número de documento"
    assert r.steps[3].selector == "#buscar"
    assert len(r.fields) == 1
    assert r.fields[0].name == "estado" and r.fields[0].selector == ".resultado .estado"
    # la receta grabada es válida y hace roundtrip JSON
    assert Recipe.from_json(r.to_json()).to_dict() == r.to_dict()


def test_assemble_dedup_field_names():
    actions = [
        {"kind": "field", "selector": ".a", "label": "Estado"},
        {"kind": "field", "selector": ".b", "label": "Estado"},
    ]
    r = assemble_recipe("x", "https://e.com", actions)
    names = [f.name for f in r.fields]
    assert len(names) == 2 and len(set(names)) == 2       # sin nombres duplicados


def test_slug():
    assert _slug("Estado del Documento!") == "estado_del_documento"
    assert _slug("  ") == ""


def test_assemble_captura_upload():
    # el grabador captura una SUBIDA de archivo (filechooser) → paso upload con {param} como valor
    actions = [{"kind": "upload", "selector": "#file", "label": "Adjuntar", "value": "{archivo}"}]
    r = assemble_recipe("carga", "https://e.com", actions)
    ups = [s for s in r.steps if s.action == "upload"]
    assert ups and ups[0].selector == "#file" and ups[0].value == "{archivo}"
