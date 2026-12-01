"""Runner, clave de idempotencia del envío."""
from __future__ import annotations

import pytest

from talos.recipe import Recipe
from talos.runner import RecipeRunner


def test_idem_key_sin_plantilla_ni_query_falla_cerrado():
    # Antes: la clave era ["w", ""] para todo envío de la receta; el primero pasaba y los demás (otros params) se
    # saltaban como «ya enviado» con ok=True sin enviarse.
    r = Recipe("w")
    with pytest.raises(ValueError, match="sin idempotency_key"):
        RecipeRunner._idem_key(r, "", {"query": "", "cedula": "1"}, estricta=True)
    with pytest.raises(ValueError):
        RecipeRunner._idem_key(r, "   ", {"query": "   ", "cedula": "1"}, estricta=True)


def test_idem_key_sin_params_o_sin_ledger_conserva_su_clave():
    # Una receta sin params es UN envío (at-most-once con la clave [receta, ""]); sin ledger la clave no se usa y no
    # debe cuarentenar un envío corriente.
    r = Recipe("w")
    assert RecipeRunner._idem_key(r, "", {"query": "", "start_url": "https://e.test"}, estricta=True) == '["w", ""]'
    assert RecipeRunner._idem_key(r, "", {"query": "", "cedula": "1"}) == '["w", ""]'


def test_idem_key_plantilla_que_da_vacio_sin_query_tambien_falla():
    r = Recipe("w")
    r.submit_gate = {"idempotency_key": "{cedula}"}
    with pytest.raises(ValueError):
        RecipeRunner._idem_key(r, "", {"query": "", "cedula": "", "monto": "5"}, estricta=True)


def test_idem_key_con_plantilla_y_query_vacia_sigue_valiendo():
    r = Recipe("w")
    r.submit_gate = {"idempotency_key": "{cedula}:{periodo}"}
    a = RecipeRunner._idem_key(r, "", {"cedula": "1", "periodo": "2026"})
    b = RecipeRunner._idem_key(r, "", {"cedula": "2", "periodo": "2026"})
    assert a != b


def test_receta_json_con_bom_se_carga(tmp_path):
    # PowerShell 5 (`>`, Out-File) y el Bloc de notas guardan UTF-8 con BOM; json.loads lo rechazaba.
    p = tmp_path / "r.json"
    p.write_bytes(b"\xef\xbb\xbf" + Recipe("con_bom", start_url="https://e.test").to_json().encode("utf-8"))
    assert Recipe.load(p).name == "con_bom"
