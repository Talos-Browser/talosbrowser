"""Tests de OpenAICompatModel: contabilidad de tokens (instrumentación P0) + decodificación restringida.

Simulan el cliente OpenAI (sin red): se inyecta un `create` falso que registra los kwargs y devuelve una
respuesta canónica con `.usage`. Verifican que se pide JSON mode, que hay fallback si el endpoint lo rechaza,
y que el usage se acumula/resetea bien."""
import types

import pytest
from pydantic import BaseModel

pytest.importorskip("openai")  # el modelo requiere el extra [vision]
from talos.models.openai_compat import OpenAICompatModel  # noqa: E402


class _Schema(BaseModel):
    x: int | None = None


def _resp(content: str, pt: int = 10, ct: int = 5):
    msg = types.SimpleNamespace(content=content, reasoning_content=None)
    usage = types.SimpleNamespace(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)], usage=usage)


def _with_client(model: OpenAICompatModel, create):
    model._client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    return model


def _model(**kw) -> OpenAICompatModel:
    return OpenAICompatModel("m", "http://x", api_key="k", **kw)


def test_extract_pide_json_mode_y_contabiliza_usage():
    calls: list = []
    _model_ = _with_client(_model(), lambda **kw: (calls.append(kw), _resp('{"x": 7}'))[1])
    out = _model_.extract("contenido", _Schema)
    assert out.x == 7
    assert calls[0].get("response_format") == {"type": "json_object"}     # decodificación restringida
    tot = _model_.usage_totals()
    assert tot["calls"] == 1 and tot["input_tokens"] == 10 and tot["output_tokens"] == 5
    assert tot["by_purpose"]["extract"]["calls"] == 1


def test_extract_fallback_si_endpoint_rechaza_response_format():
    calls: list = []

    def create(**kw):
        calls.append(kw)
        if "response_format" in kw:
            raise RuntimeError("este endpoint no soporta response_format")
        return _resp('{"x": 3}')

    m = _with_client(_model(), create)
    out = m.extract("c", _Schema)
    assert out.x == 3
    assert len(calls) == 2 and "response_format" not in calls[1]          # reintentó sin él
    assert m.usage_totals()["calls"] == 1                                 # solo la llamada exitosa contó
    m.extract("c2", _Schema)                                             # 2ª llamada: ya MEMOIZÓ el rechazo
    assert len(calls) == 3 and "response_format" not in calls[2]          # no re-paga el round-trip 400


def test_reset_usage_vacia_y_devuelve():
    m = _with_client(_model(), lambda **kw: _resp("{}"))
    m.extract("c", _Schema)
    prev = m.reset_usage()
    assert len(prev) == 1 and m.usage_totals()["calls"] == 0             # el runner resetea por corrida


def test_extract_cap_y_razonamiento_configurables_por_instancia():
    calls: list = []
    m = _model(extract_max_tokens=1234, extract_reasoning_effort="none")
    _with_client(m, lambda **kw: (calls.append(kw), _resp('{"x":1}'))[1])
    m.extract("c", _Schema)
    assert calls[0]["max_tokens"] == 1234
    assert calls[0]["extra_body"] == {"reasoning_effort": "none"}         # base para el enrutamiento por tarea


def test_razonamiento_apagado_por_defecto_y_none_no_lo_manda():
    calls: list = []
    m = _with_client(_model(), lambda **kw: (calls.append(kw), _resp('{"x":1}'))[1])
    m.extract("c", _Schema)
    assert calls[0]["extra_body"] == {"reasoning_effort": "none"}
    m2 = _with_client(_model(extract_reasoning_effort=None), lambda **kw: (calls.append(kw), _resp('{"x":1}'))[1])
    m2.extract("c", _Schema)
    assert "extra_body" not in calls[1]                                   # None = decide el proveedor
    m3 = _with_client(_model(extract_reasoning_effort="low"), lambda **kw: (calls.append(kw), _resp('{"x":1}'))[1])
    m3.extract("c", _Schema)
    assert calls[2]["extra_body"] == {"reasoning_effort": "low"}


def test_endpoint_que_rechaza_reasoning_effort_reintenta_sin_el_y_lo_recuerda():
    calls: list = []

    def create(**kw):
        calls.append(kw)
        if "extra_body" in kw:
            raise RuntimeError("Unrecognized request argument supplied: reasoning_effort")
        return _resp('{"x": 4}')

    m = _with_client(_model(), create)
    assert m.extract("c", _Schema).x == 4
    assert len(calls) == 2 and "extra_body" not in calls[1]
    assert calls[1].get("response_format") == {"type": "json_object"}     # el JSON mode no se pierde por esto
    m.extract("c2", _Schema)
    assert len(calls) == 3 and "extra_body" not in calls[2]               # no re-paga el 400
    assert m.usage_totals()["calls"] == 2


def test_otro_error_con_razonamiento_no_lo_apaga():
    calls: list = []

    def create(**kw):
        calls.append(kw)
        if "response_format" in kw:
            raise RuntimeError("este endpoint no soporta response_format")
        return _resp('{"x": 5}')

    m = _with_client(_model(), create)
    assert m.extract("c", _Schema).x == 5
    assert calls[1]["extra_body"] == {"reasoning_effort": "none"} and m._reasoning_ok


def test_endpoint_que_rechaza_temperature_reintenta_sin_ella_y_conserva_el_razonamiento():
    # Mensaje de los modelos de razonamiento de OpenAI (sin «reasoning» en el texto): se quita solo temperature.
    calls: list = []

    def create(**kw):
        calls.append(kw)
        if "temperature" in kw:
            raise RuntimeError("Unsupported value: 'temperature' does not support 0.0 with this model. "
                               "Only the default (1) value is supported.")
        return _resp('{"x": 6}')

    m = _with_client(_model(), create)
    assert m.extract("c", _Schema).x == 6
    assert len(calls) == 2 and "temperature" not in calls[1]
    assert calls[1]["extra_body"] == {"reasoning_effort": "none"} and m._reasoning_ok
    assert calls[1].get("response_format") == {"type": "json_object"} and m._json_mode
    m.extract("c2", _Schema)
    assert len(calls) == 3 and "temperature" not in calls[2]              # no re-paga el 400


def test_endpoint_que_pide_max_completion_tokens_lo_recibe():
    calls: list = []

    def create(**kw):
        calls.append(kw)
        if "max_tokens" in kw:
            raise RuntimeError("Unsupported parameter: 'max_tokens' is not supported with this model. "
                               "Use 'max_completion_tokens' instead.")
        return _resp('{"x": 8}')

    m = _with_client(_model(extract_max_tokens=300), create)
    assert m.extract("c", _Schema).x == 8
    assert "max_tokens" not in calls[1] and calls[1]["max_completion_tokens"] == 300
    m.extract("c2", _Schema)
    assert len(calls) == 3 and calls[2]["max_completion_tokens"] == 300


def test_max_tokens_rechazado_sin_pedir_max_completion_tokens_propaga():
    def create(**kw):
        raise RuntimeError("max_tokens is too large: 999999")

    m = _with_client(_model(extract_max_tokens=999999, extract_reasoning_effort=None), create)
    with pytest.raises(RuntimeError, match="too large"):
        m.extract("c", _Schema)
    assert not m._max_completion


def test_usage_ausente_no_rompe():
    def create(**kw):
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="{}", reasoning_content=None))],
            usage=None)

    m = _with_client(_model(), create)
    m.extract("c", _Schema)                                              # endpoint sin usage → no lanza
    assert m.usage_totals()["calls"] == 0
