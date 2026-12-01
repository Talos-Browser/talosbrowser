"""Tests de la receta (el artefacto de datos de la Fase 0)."""
import pytest

from talos.recipe import FILL, GOTO, Field, Recipe, Step, render_template


def test_roundtrip_json():
    r = Recipe("demo", start_url="https://e.com", identity="id1", requires_captcha=True)
    r.add_step(GOTO, url="{start_url}").add_step(FILL, target="Cédula", value="{query}", selector="#c", optional=True)
    r.add_field("nombre", "Nombre del titular").add_field("items", "Lista", many=True)
    r2 = Recipe.from_json(r.to_json())
    assert r2.to_dict() == r.to_dict()                 # ida y vuelta byte-idéntica
    assert r2.requires_captcha and r2.identity == "id1"
    assert len(r2.steps) == 2 and len(r2.fields) == 2
    assert r2.steps[1].optional and r2.fields[1].many


def test_contract_fields_roundtrip_y_hash():
    r = Recipe("x", start_url="https://e.com")
    r.blocked_when = "#error-throttle"
    r.confirm_field = "cedula_eco"
    r.result_is_pdf = True
    r.add_field("estado", "Estado", pattern=r"VIGENTE|SUSPENDIDO")
    r2 = Recipe.from_json(r.to_json())
    assert r2.blocked_when == "#error-throttle" and r2.confirm_field == "cedula_eco"
    assert r2.result_is_pdf is True
    assert r2.fields[0].pattern == r"VIGENTE|SUSPENDIDO"
    # el contrato es ESTRUCTURAL: cambiarlo invalida un diario viejo
    r3 = r.copy(); r3.blocked_when = "#otro"
    assert r3.structural_hash() != r.structural_hash()


def test_write_primitives_roundtrip():
    from talos.recipe import UPLOAD
    r = Recipe("carga", start_url="https://e.com", params=["archivo"])
    r.upload("Adjuntar soporte", "{archivo}", selector="#f")
    r.click("Enviar", skip_when="visible:#radicado", submit=True)
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].action == UPLOAD and r2.steps[0].value == "{archivo}"
    assert r2.steps[1].skip_when == "visible:#radicado" and r2.steps[1].submit is True
    # el submit/skip_when son ESTRUCTURALES (cambian el hash)
    r3 = r.copy(); r3.steps[1].submit = False
    assert r3.structural_hash() != r.structural_hash()


def test_control_flow_roundtrip_y_hash():
    r = Recipe("x", start_url="https://e.com")
    r.add_step(GOTO, url="https://e.com")
    r.add_step("click", target="Cerrar aviso", when="visible:#modal", optional=True)
    r.add_step("click", target="Consultar", on_fail="retry:3")
    r.add_step("click", target="Cargar más", repeat={"until": "absent:#more", "max": 10})
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[1].when == "visible:#modal"
    assert r2.steps[2].on_fail == "retry:3"
    assert r2.steps[3].repeat == {"until": "absent:#more", "max": 10}
    # el control de flujo es ESTRUCTURAL (cambia el hash → invalida diario viejo)
    r3 = r.copy(); r3.steps[2].on_fail = "abort"
    assert r3.structural_hash() != r.structural_hash()


def test_paginate_roundtrip():
    r = Recipe("demo", start_url="https://e.com")
    r.add_field("items", "Lista", many=True).paginate("a.next", max_pages=8, page_wait="networkidle")
    assert r.pagination == {"next_selector": "a.next", "max_pages": 8, "page_wait": "networkidle"}
    r2 = Recipe.from_json(r.to_json())
    assert r2.pagination == r.pagination                # la paginación sobrevive el roundtrip JSON
    # sin paginar, el campo es None (opt-in) y no ensucia el JSON viejo
    assert Recipe.from_json(Recipe("x").to_json()).pagination is None


def test_render_template():
    assert render_template("{start_url}/x?q={query}", {"start_url": "https://e.com", "query": "5"}) == "https://e.com/x?q=5"
    assert render_template(None, {}) is None
    assert render_template("{ausente}", {}) == "{ausente}"   # clave ausente → literal (no rompe)


def test_step_validation():
    with pytest.raises(ValueError):
        Step(action="explota")


def test_cache_selectors():
    r = Recipe("d")
    r.add_step(FILL, target="X")
    r.add_field("a", "campo a")
    r.cache_step_selector(0, "#x")
    r.cache_field_selector("a", "#a")
    assert r.steps[0].selector == "#x"
    assert r.fields[0].selector == "#a"
    r.cache_step_selector(99, "#nope")          # fuera de rango → no-op, no explota
    r.cache_field_selector("inexistente", "#z")  # campo ausente → no-op


def test_field_defaults_rn02():
    # Por defecto un campo es OPCIONAL (RN-02: no hallado → None, no bloquea).
    assert Field("x").optional is True
    assert Field("x", optional=False).optional is False


@pytest.mark.parametrize("dato, antes", [
    ({}, KeyError),                                        # sin «name»
    ({"name": "r", "steps": [1]}, (TypeError, AttributeError)),
    ({"name": "r", "params": 5}, TypeError),
])
def test_receta_mal_formada_da_recipeerror_y_conserva_el_tipo_de_antes(dato, antes):
    """``RecipeError`` (``TalosError`` y ``ValueError``) y además el tipo crudo que salía antes: un ``except KeyError``
    de quien ya usaba ``from_dict`` sigue atrapándolo. Se puede pasar entre procesos (pickle) y el mensaje se lee."""
    import pickle

    from talos.errors import TalosError
    from talos.recipe import RecipeError
    with pytest.raises(antes) as e:
        Recipe.from_dict(dato)
    assert isinstance(e.value, RecipeError) and isinstance(e.value, TalosError) and isinstance(e.value, ValueError)
    assert str(e.value).startswith("receta inválida")
    otra = pickle.loads(pickle.dumps(e.value))
    assert type(otra) is type(e.value) and str(otra) == str(e.value)
