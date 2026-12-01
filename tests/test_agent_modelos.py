"""Agente y modelos: reparación, respuesta citada y modelo OpenAI-compatible."""
import types

import pytest
from pydantic import BaseModel

from talos import agent as A
from talos import agent_indexed as AI
from talos.recipe import Recipe


def _receta(*, submit_en_1=False):
    r = Recipe("t", start_url="http://127.0.0.1:9/")
    r.goto()
    r.click("Enviar")
    r.click("Siguiente")
    r.steps[1].submit = submit_en_1
    return r


@pytest.mark.parametrize("accion", ["foreach"])
def test_repair_accion_que_exige_spec_es_inaplicable_no_excepcion(accion):
    p = A.RepairProposal(diagnosis="x", fix_kind="insert_before", action=accion, target="algo")
    assert A._apply_repair(_receta(), 1, p) is None


@pytest.mark.parametrize("kind", ["insert_before", "replace_step"])
def test_repair_goto_sin_url_no_es_un_arreglo(kind):
    p = A.RepairProposal(diagnosis="x", fix_kind=kind, action="goto")
    assert A._apply_repair(_receta(), 2, p) is None


def test_repair_new_selector_sobre_goto_sin_url_sigue_valiendo():
    r = Recipe("t", start_url="http://127.0.0.1:9/")
    r.goto()                                              # goto sin url = start_url
    p = A.RepairProposal(diagnosis="x", fix_kind="new_selector", selector="#a")
    assert A._apply_repair(r, 0, p) is not None


def test_replay_no_reproduce_el_paso_submit(monkeypatch):
    vistos = []
    monkeypatch.setattr(A, "_do_action", lambda page, d, params, model, allow_mutation=False: vistos.append(d.target))
    A._replay(object(), _receta(submit_en_1=True), 3, None, {})
    assert "Enviar" not in vistos and "Siguiente" in vistos


@pytest.mark.parametrize("resp,cita", [("5", "Total: 15"), ("ana", "Banana split")])
def test_respuesta_a_mitad_de_palabra_o_cifra_se_rechaza(resp, cita):
    assert AI.verificar_respuesta(resp, cita, cita) == (None, "la respuesta no está dentro de la cita")


def test_respuesta_entera_dentro_de_la_cita_vale():
    assert AI.verificar_respuesta("Total", "Total: 15", "Total: 15")[0] == "Total"
    assert AI.verificar_respuesta("15", "Total: 15", "Total: 15")[0] == "15"
    # separadores de miles: la respuesta une cifras enteras y seguidas de la cita
    assert AI.verificar_respuesta("1284350", "Votos: 1.284.350", "Votos: 1.284.350")[0] == "1284350"
    assert AI.verificar_respuesta("84350", "Votos: 1.284.350", "Votos: 1.284.350")[0] is None


# ---- OpenAICompatModel
openai = pytest.importorskip("openai")
from talos.models.openai_compat import OpenAICompatModel  # noqa: E402


class _S(BaseModel):
    x: int | None = None


def _resp(content, reasoning=None, finish="stop"):
    msg = types.SimpleNamespace(content=content, reasoning_content=reasoning)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg, finish_reason=finish)], usage=None)


def _modelo(create):
    m = OpenAICompatModel("m", "http://x", api_key="k")
    m._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    return m


class _Err429(Exception):
    status_code = 429


def test_un_429_no_apaga_el_modo_json_para_siempre():
    n = {"i": 0}

    def create(**kw):
        n["i"] += 1
        if n["i"] == 1:
            raise _Err429("rate limit")
        return _resp('{"x": 1}')

    m = _modelo(create)
    assert m.extract("c", _S).x == 1          # el reintento sin response_format sigue existiendo…
    assert m._json_mode is True               # …pero un 429 no apaga el modo JSON
    assert m.extract("c", _S).x == 1 and m._json_mode is True


def test_read_field_cortado_por_tope_no_usa_el_razonamiento_como_valor():
    m = _modelo(lambda **kw: _resp("", reasoning="veamos... quizá el total es 42", finish="length"))
    assert m.read_field(b"img", "total") == ""
    m2 = _modelo(lambda **kw: _resp("", reasoning="42", finish="stop"))
    assert m2.read_field(b"img", "total") == "42"          # lo de antes se conserva si terminó bien
