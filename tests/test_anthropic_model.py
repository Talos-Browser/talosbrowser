"""AnthropicModel (t36) con un cliente falso, sin red y SIN el paquete ``anthropic``. La compatibilidad con el SDK real
está en la última prueba (se omite si el paquete no está)."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Optional

import pytest
from pydantic import BaseModel, Field

from talos import _usage
from talos.models.anthropic_model import (FALLBACK_BETA, AnthropicModel, ModelRefusalError, ModelTruncatedError)

PNG = b"\x89PNG-sintetico"


def _resp(texto="", stop="end_turn", tin=11, tout=7):
    return SimpleNamespace(
        stop_reason=stop, content=[SimpleNamespace(type="thinking", thinking="..."),
                                   SimpleNamespace(type="text", text=texto)],
        usage=SimpleNamespace(input_tokens=tin, output_tokens=tout))


class _Msgs:
    def __init__(self, respuestas, llamadas):
        self._r, self.llamadas = list(respuestas), llamadas

    def create(self, **kw):
        self.llamadas.append(kw)
        r = self._r.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Cliente:
    """Doble de ``anthropic.Anthropic``: ``messages`` y ``beta.messages`` registran los argumentos."""
    def __init__(self, *respuestas):
        self.llamadas: list = []
        self.messages = _Msgs(respuestas, self.llamadas)
        self.beta = SimpleNamespace(messages=_Msgs(respuestas, self.llamadas))
        self.beta.messages.beta = True


class Dato(BaseModel):
    titulo: Optional[str] = Field(default=None, description="titulo")
    tags: Optional[list[str]] = Field(default=None, description="etiquetas")


def _modelo(*resps, **kw):
    kw.setdefault("fallbacks", None)
    c = Cliente(*resps)
    return AnthropicModel(client=c, **kw), c


def test_extract_forma_exacta_de_la_peticion():
    m, c = _modelo(_resp('{"titulo": "T", "tags": ["a"]}'))
    out = m.extract("CONTENIDO X", Dato, "Instruccion Y")
    assert out == Dato(titulo="T", tags=["a"])
    kw = c.llamadas[0]
    assert kw["model"] == "claude-opus-5-5" and kw["max_tokens"] == 16000
    for prohibido in ("temperature", "top_p", "top_k", "thinking"):
        assert prohibido not in kw
    assert kw["output_config"]["effort"] == "low"
    fmt = kw["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    assert "Instruccion Y" in kw["system"] and "CONTENIDO X" in kw["messages"][0]["content"]
    assert kw["messages"][-1]["role"] == "user"                  # sin prefill del asistente


def test_effort_none_no_se_manda_y_otro_valor_va_tal_cual():
    m, c = _modelo(_resp("{}"), effort=None)
    m.extract("x", Dato)
    assert "effort" not in c.llamadas[0]["output_config"]
    m, c = _modelo(_resp("{}"), effort="high")
    m.extract("x", Dato)
    assert c.llamadas[0]["output_config"]["effort"] == "high"


def test_captcha_sin_formato_y_bloque_de_imagen_antes_del_texto():
    m, c = _modelo(_resp(" ab C 1\n"))
    assert m.read_captcha(PNG, hint="4 letras") == "abC1"
    kw = c.llamadas[0]
    assert kw["output_config"] == {"effort": "low"}
    bloques = kw["messages"][0]["content"]
    assert bloques[0] == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                      "data": base64.b64encode(PNG).decode()}}
    assert bloques[1]["type"] == "text" and "4 letras" in bloques[1]["text"]
    assert kw["max_tokens"] >= 1024                              # el razonamiento gasta del mismo cupo


def test_read_field_conserva_espacios_y_no_encontrado_es_vacio():
    m, _ = _modelo(_resp("Juan Perez"), _resp("NO_ENCONTRADO."))
    assert m.read_field(PNG, "nombre") == "Juan Perez"
    assert m.read_field(PNG, "nombre") == ""


def test_ask_text_ask_image_y_classify_grid():
    m, c = _modelo(_resp("pensando\nBogota"), _resp("si"), _resp('{"celdas":[1,4]}'))
    assert m.ask_text("capital?") == "Bogota"
    assert m.ask_image(PNG, "hay un semaforo?") == "si"
    assert "celdas" in m.classify_grid(PNG, "semaforos", 3, 3, False, temperature=0.35)
    assert all("temperature" not in kw for kw in c.llamadas)
    assert c.llamadas[0]["messages"] == [{"role": "user", "content": "capital?"}]


def test_rechazo_y_max_tokens_son_excepcion_nunca_datos():
    m, _ = _modelo(_resp("", stop="refusal"), _resp('{"titulo": "a', stop="max_tokens"), _resp("x", stop="refusal"))
    with pytest.raises(ModelRefusalError):
        m.extract("x", Dato)
    with pytest.raises(ModelTruncatedError):
        m.extract("x", Dato)
    with pytest.raises(ModelRefusalError):
        m.read_captcha(PNG)


def test_uso_se_anota_en_el_log_y_en_la_corrida():
    m, _ = _modelo(_resp("{}", tin=100, tout=9), _resp("z", tin=5, tout=2))
    with _usage.run_scope(m) as amb:
        m.extract("x", Dato)
        m.ask_text("p")
        uso = _usage.merge_usage([m])
    assert m.usage_log == [{"purpose": "extract", "prompt_tokens": 100, "completion_tokens": 9},
                           {"purpose": "ask_text", "prompt_tokens": 5, "completion_tokens": 2}]
    assert uso["calls"] == 2 and uso["input_tokens"] == 105 and uso["output_tokens"] == 11
    assert m.usage_totals()["by_purpose"]["extract"] == {"calls": 1, "input_tokens": 100, "output_tokens": 9}
    assert m.reset_usage() and m.usage_log == []
    assert AnthropicModel._talos_usage_scope is True and amb is not None


def test_usage_log_acotado():
    m, _ = _modelo(*[_resp("{}") for _ in range(5)])
    m._usage_cap = 3
    for _ in range(5):
        m.extract("x", Dato)
    assert len(m.usage_log) == 3


def test_respaldo_json_si_la_api_rechaza_el_esquema_y_se_recuerda():
    class E400(Exception):
        status_code = 400
    m, c = _modelo(E400("invalid output_config.format schema"), _resp('{"titulo": "T"}'), _resp('```json\n{"titulo": "U"}\n```'))
    assert m.extract("x", Dato).titulo == "T"
    assert "format" in c.llamadas[0]["output_config"] and "format" not in c.llamadas[1]["output_config"]
    assert m._schema_ok is False
    assert m.extract("x", Dato).titulo == "U"                    # ya no vuelve a pagar el 400
    assert "format" not in c.llamadas[2]["output_config"]
    assert "SCHEMA" in c.llamadas[1]["messages"][0]["content"]


def test_otros_errores_se_propagan():
    class E500(Exception):
        status_code = 500
    class E400otro(Exception):
        status_code = 400
    for exc in (E500("schema"), E400otro("credit balance too low"), ConnectionError("red")):
        m, c = _modelo(exc)
        with pytest.raises(type(exc)):
            m.extract("x", Dato)
        assert len(c.llamadas) == 1 and m._schema_ok is True


def test_respaldo_de_servidor_usa_la_beta():
    m, c = _modelo(_resp("{}"), fallbacks="default")
    m.extract("x", Dato)
    assert c.messages.llamadas is c.beta.messages.llamadas
    assert c.llamadas[0]["fallbacks"] == "default" and c.llamadas[0]["betas"] == [FALLBACK_BETA]
    m2, c2 = _modelo(_resp("{}"))
    m2.extract("x", Dato)
    assert "fallbacks" not in c2.llamadas[0] and "betas" not in c2.llamadas[0]


def test_json_vacio_o_invalido_no_inventa():
    m, _ = _modelo(_resp(""), _resp("no es json"))
    assert m.extract("x", Dato) == Dato()                        # vacío = {} = todo None
    with pytest.raises(ValueError):
        m.extract("x", Dato)


def test_repr_sin_clave_y_sin_el_paquete(monkeypatch):
    m = AnthropicModel(client=Cliente(), api_key="clave-sintetica")
    assert "clave-sintetica" not in repr(m) and "claude-opus-5-5" in repr(m)
    import builtins
    real = builtins.__import__

    def sin_anthropic(nombre, *a, **k):
        if nombre == "anthropic":
            raise ImportError(nombre)
        return real(nombre, *a, **k)
    monkeypatch.setattr(builtins, "__import__", sin_anthropic)
    with pytest.raises(ImportError, match=r"talosbrowser\[anthropic\]"):
        AnthropicModel()


def test_esquema_de_respaldo_sin_sdk_cierra_los_objetos(monkeypatch):
    import builtins
    real = builtins.__import__
    monkeypatch.setattr(builtins, "__import__", lambda n, *a, **k: (_ for _ in ()).throw(ImportError(n))
                        if n == "anthropic" else real(n, *a, **k))
    from talos.models.anthropic_model import _esquema_para_api

    class Anidado(BaseModel):
        n: int = Field(ge=1, le=5)
        d: Dato

    esq = _esquema_para_api(Anidado)
    assert esq["additionalProperties"] is False and esq["$defs"]["Dato"]["additionalProperties"] is False
    assert "minimum" not in json.dumps(esq) and "maximum" not in json.dumps(esq)


# --- Compatibilidad con el SDK real (sin red); se omite sin el paquete ---------------------------------------------
def _esquemas_de_talos():
    from talos.agent import AgentDecision, IndexedDecision, IndexedFields, ProposedFields, RepairProposal
    from talos.healing import HealedLocator
    from talos.ladder import _build_model
    from talos.library import Decision, DescripcionGenerada
    from talos.models.openai_compat import SCHEMA_STYLE_ATTR
    from talos.recipe import Field as CampoReceta

    dinamico, _ = _build_model([CampoReceta("titulo", description="el titulo", selector="#t"),
                                CampoReceta("items", description="los items", selector=".i", many=True)])
    compacto, _ = _build_model([CampoReceta("a", selector="#a")])
    setattr(compacto, SCHEMA_STYLE_ATTR, "compact")
    return [dinamico, compacto, Decision, DescripcionGenerada, AgentDecision, IndexedDecision, ProposedFields,
            IndexedFields, RepairProposal, HealedLocator]


def _objetos_cerrados(nodo, ruta="$"):
    if isinstance(nodo, dict):
        if nodo.get("type") == "object" or "properties" in nodo:
            assert nodo.get("additionalProperties") is False, ruta
        for k in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems"):
            assert k not in nodo, f"{ruta}.{k}"
        for k, v in nodo.items():
            _objetos_cerrados(v, f"{ruta}.{k}")
    elif isinstance(nodo, list):
        for i, v in enumerate(nodo):
            _objetos_cerrados(v, f"{ruta}[{i}]")


def test_compatibilidad_con_el_sdk_real():
    anthropic = pytest.importorskip("anthropic")
    from talos.models.anthropic_model import _esquema_para_api

    # 1) Los esquemas reales de Talos pasan la transformación del SDK y quedan en la forma que pide la API.
    for esq in _esquemas_de_talos():
        _objetos_cerrados(_esquema_para_api(esq), esq.__name__)

    # 2) La petición de AnthropicModel viaja bien por el SDK real (se corta justo antes de la red).
    cap: dict = {}

    def envio(request, **kw):
        cap.update(url=str(request.url), body=json.loads(request.content), beta=request.headers.get("anthropic-beta"))
        raise RuntimeError("corte antes de la red")

    for fallbacks in (None, "default"):
        cli = anthropic.Anthropic(api_key="clave-sintetica", base_url="http://127.0.0.1:9", max_retries=0)
        cli._client.send = envio
        m = AnthropicModel(client=cli, fallbacks=fallbacks)
        with pytest.raises(anthropic.APIConnectionError):
            m.extract("contenido", Dato, "instr")
        cuerpo = cap["body"]
        assert cuerpo["model"] == "claude-opus-5-5" and cuerpo["output_config"]["effort"] == "low"
        assert cuerpo["output_config"]["format"]["type"] == "json_schema"
        assert not {"temperature", "top_p", "top_k", "thinking"} & set(cuerpo)
        if fallbacks:
            # La beta viaja en la cabecera; el «?beta=true» de la URL lo ponía el SDK hasta la 2.2 y la 2.3 ya no.
            assert cap["url"].split("?")[0].endswith("/v1/messages") and cuerpo["fallbacks"] == "default"
            assert cap["beta"] == FALLBACK_BETA
        else:
            assert cap["url"].endswith("/v1/messages") and "fallbacks" not in cuerpo

    # 3) Una respuesta real (objeto Message del SDK) se lee igual que el doble.
    msg = anthropic.types.Message.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": '{"titulo": "T", "tags": null}'}], "stop_reason": "end_turn",
        "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 2}})
    m, _ = _modelo(msg)
    assert m.extract("x", Dato).titulo == "T" and m.usage_log[0]["prompt_tokens"] == 3
