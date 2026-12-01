"""Cobertura de ``OpenAICompatModel`` contra un servidor FALSO en 127.0.0.1 (puerto libre), nunca una API real.

El servidor responde en formato OpenAI y guarda cada cuerpo recibido, de modo que las pruebas afirman tanto lo
que el modelo envia (prompt, reasoning_effort, response_format) como lo que devuelve.
"""
from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from pydantic import BaseModel, ValidationError

openai = pytest.importorskip("openai")

from talos.models import openai_compat as oc  # noqa: E402
from talos.models.openai_compat import OpenAICompatModel  # noqa: E402


class _Schema(BaseModel):
    nombre: str | None = None


class _Servidor:
    """Cola de respuestas: cada elemento es (status, dict_json). Si se agota, repite la ultima."""

    def __init__(self):
        self.cuerpos: list[dict] = []
        self.cabeceras: list[dict] = []
        self.respuestas: list[tuple[int, dict]] = []
        outer = self

        class _H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                outer.cuerpos.append(json.loads(self.rfile.read(n) or b"{}"))
                outer.cabeceras.append(dict(self.headers))
                idx = min(len(outer.cuerpos) - 1, len(outer.respuestas) - 1)
                status, data = outer.respuestas[idx]
                raw = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        self.hilo = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.hilo.start()

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.hilo.join(timeout=5)


def _ok(content="", reasoning=None, usage=(7, 3)):
    msg = {"role": "assistant", "content": content}
    if reasoning is not None:
        msg["reasoning_content"] = reasoning
    d = {"id": "x", "object": "chat.completion", "created": 0, "model": "m",
         "choices": [{"index": 0, "finish_reason": "stop", "message": msg}]}
    if usage:
        d["usage"] = {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)}
    return 200, d


_RECHAZO = (400, {"error": {"message": "parametro no soportado", "type": "invalid_request_error"}})


@pytest.fixture
def srv():
    s = _Servidor()
    yield s
    s.cerrar()


def _modelo(srv, **kw):
    return OpenAICompatModel("m-falso", srv.url, api_key="clave-sintetica-xyz", **kw)


PNG = b"\x89PNG-sintetico"


def test_sin_paquete_openai_pide_el_extra(monkeypatch):
    monkeypatch.setattr(oc, "OpenAI", None)
    with pytest.raises(ImportError, match="vision"):
        OpenAICompatModel("m", "http://127.0.0.1:9/v1")


def test_repr_no_expone_la_clave(srv):
    m = _modelo(srv)
    assert "clave-sintetica-xyz" not in repr(m) and "clave-sintetica-xyz" not in str(m.__dict__.get("model"))


def test_read_captcha_envia_imagen_y_pista_y_limpia_la_respuesta(srv):
    srv.respuestas = [_ok("Pensando...\n  aB 3 x  ")]
    m = _modelo(srv)
    assert m.read_captcha(PNG, hint="4 letras") == "aB3x"       # ultima linea, sin espacios
    body = srv.cuerpos[0]
    assert body["model"] == "m-falso" and body["temperature"] == 0.0 and body["max_tokens"] == 256
    assert body["reasoning_effort"] == "none"                   # extra_body se aplana en el JSON
    partes = body["messages"][0]["content"]
    assert "Pista: 4 letras." in partes[0]["text"]
    assert partes[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(PNG).decode()
    assert {k.lower(): v for k, v in srv.cabeceras[0].items()}["authorization"] == "Bearer clave-sintetica-xyz"
    assert m.usage_totals()["by_purpose"]["captcha_text"] == {"calls": 1, "input_tokens": 7, "output_tokens": 3}


def test_read_captcha_cae_a_reasoning_content_y_vacio_da_cadena_vacia(srv):
    srv.respuestas = [_ok("", reasoning="razono\nQ7P2")]
    assert _modelo(srv).read_captcha(PNG) == "Q7P2"
    srv.respuestas = [_ok("")]
    srv.cuerpos.clear()
    assert _modelo(srv).read_captcha(PNG) == ""                  # RN-02: nada leido = vacio, no inventado


def test_reasoning_effort_none_no_se_envia(srv):
    srv.respuestas = [_ok("ab")]
    _modelo(srv, captcha_reasoning_effort=None).read_captcha(PNG)
    assert "reasoning_effort" not in srv.cuerpos[0]


def test_read_field_conserva_espacios_y_no_encontrado_es_vacio(srv):
    srv.respuestas = [_ok("Juan Perez Gomez")]
    m = _modelo(srv)
    assert m.read_field(PNG, "Nombre", max_tokens=99) == "Juan Perez Gomez"
    assert srv.cuerpos[0]["max_tokens"] == 99
    assert "Nombre" in srv.cuerpos[0]["messages"][0]["content"][0]["text"]
    for crudo in ("NO_ENCONTRADO", "no_encontrado.", ""):
        srv.respuestas = [_ok(crudo)]
        assert m.read_field(PNG, "Nombre") == ""
    srv.respuestas = [_ok("", reasoning="x\nValor")]
    assert m.read_field(PNG, "Nombre") == "Valor"
    assert srv.cuerpos[-1]["max_tokens"] == 256                  # por defecto, el cupo de captcha
    assert m.usage_totals()["by_purpose"]["field_vision"]["calls"] == 5


def test_ask_image_devuelve_contenido_o_razonamiento(srv):
    srv.respuestas = [_ok("  si  ")]
    m = _modelo(srv)
    assert m.ask_image(PNG, "es un semaforo?") == "si"
    assert srv.cuerpos[0]["max_tokens"] == 64
    srv.respuestas = [_ok("", reasoning="  no  ")]
    assert m.ask_image(PNG, "p", max_tokens=8) == "no"
    assert srv.cuerpos[1]["max_tokens"] == 8
    assert m.usage_totals()["by_purpose"]["captcha_tile"]["calls"] == 2


def test_classify_grid_arma_el_prompt_segun_filas_columnas_y_dinamico(srv):
    srv.respuestas = [_ok('{"celdas":[1,4]}')]
    m = _modelo(srv)
    out = m.classify_grid(PNG, "semaforos", 3, 3, dynamic=False)
    assert out == '{"celdas":[1,4]}'
    b = srv.cuerpos[0]
    txt = b["messages"][0]["content"][0]["text"]
    assert "3x3" in txt and "1 al 9" in txt and "semaforos" in txt and "EJEMPLO" not in txt
    assert b["temperature"] == 0.35 and b["max_tokens"] == 512 and b["reasoning_effort"] == "low"
    m.classify_grid(PNG, "buses", 4, 4, dynamic=True, temperature=0.7, reasoning_effort="none", max_tokens=9)
    b2 = srv.cuerpos[1]
    assert "EJEMPLO" in b2["messages"][0]["content"][0]["text"] and "1 al 16" in b2["messages"][0]["content"][0]["text"]
    assert (b2["temperature"], b2["max_tokens"], b2["reasoning_effort"]) == (0.7, 9, "none")


def test_classify_grid_reintenta_sin_razonamiento_si_el_endpoint_rechaza(srv):
    srv.respuestas = [_RECHAZO, _ok("[2]")]
    m = _modelo(srv)
    assert m.classify_grid(PNG, "w", 2, 2, False) == "[2]"
    assert [c.get("reasoning_effort") for c in srv.cuerpos] == ["low", "none"]


def test_classify_grid_propaga_si_tambien_falla_el_reintento_o_no_hay_razonamiento(srv):
    srv.respuestas = [_RECHAZO, _RECHAZO]
    m = _modelo(srv)
    with pytest.raises(openai.BadRequestError):
        m.classify_grid(PNG, "w", 2, 2, False)
    assert len(srv.cuerpos) == 2                                 # un solo reintento
    srv.cuerpos.clear()
    srv.respuestas = [_RECHAZO]
    with pytest.raises(openai.BadRequestError):
        m.classify_grid(PNG, "w", 2, 2, False, reasoning_effort="none")
    assert len(srv.cuerpos) == 1                                 # con 'none' no hay a que degradar
    srv.cuerpos.clear()
    with pytest.raises(openai.BadRequestError):
        m.classify_grid(PNG, "w", 2, 2, False, reasoning_effort=None)
    assert len(srv.cuerpos) == 1 and "reasoning_effort" not in srv.cuerpos[0]


def test_classify_grid_vacio_da_cadena_vacia(srv):
    srv.respuestas = [_ok("")]
    assert _modelo(srv).classify_grid(PNG, "w", 2, 2, False) == ""


def test_ask_text_devuelve_la_ultima_linea(srv):
    srv.respuestas = [_ok("a\n\n  Bogota  \n")]
    m = _modelo(srv)
    assert m.ask_text("capital de Colombia?") == "Bogota"
    assert srv.cuerpos[0]["messages"] == [{"role": "user", "content": "capital de Colombia?"}]
    srv.respuestas = [_ok("", reasoning="x\ny")]
    assert m.ask_text("p", max_tokens=5) == "y"
    srv.respuestas = [_ok("")]
    assert m.ask_text("p") == ""


def test_extract_json_mode_valida_con_pydantic_y_tolera_fences(srv):
    srv.respuestas = [_ok('```json\n{"nombre": "Ana"}\n```')]
    m = _modelo(srv, extract_max_tokens=50, extract_reasoning_effort="none")
    r = m.extract("texto", _Schema, instruction="Solo mayusculas")
    assert r.nombre == "Ana"
    b = srv.cuerpos[0]
    assert b["response_format"] == {"type": "json_object"} and b["max_tokens"] == 50
    assert b["reasoning_effort"] == "none"
    assert "Solo mayusculas" in b["messages"][0]["content"] and "texto" in b["messages"][1]["content"]
    srv.respuestas = [_ok('```\n{"nombre": "B"}\n```')]
    assert m.extract("t", _Schema).nombre == "B"


def test_extract_vacio_es_objeto_vacio_con_none_rn02(srv):
    srv.respuestas = [_ok("")]
    assert _modelo(srv).extract("t", _Schema).nombre is None
    srv.respuestas = [_ok("", reasoning='{"nombre": "R"}')]
    assert _modelo(srv).extract("t", _Schema).nombre == "R"


def test_extract_respuesta_invalida_lanza_y_no_inventa(srv):
    srv.respuestas = [_ok("esto no es json")]
    with pytest.raises(ValidationError):
        _modelo(srv).extract("t", _Schema)


def test_extract_memoiza_el_rechazo_de_json_mode(srv):
    srv.respuestas = [_RECHAZO, _ok('{"nombre": "A"}'), _ok('{"nombre": "B"}')]
    m = _modelo(srv)
    assert m.extract("t", _Schema).nombre == "A"
    assert m._json_mode is False
    assert m.extract("t", _Schema).nombre == "B"
    formatos = ["response_format" in c for c in srv.cuerpos]
    assert formatos == [True, False, False]                      # la segunda vez ya no gasta el round-trip 400


def test_extract_si_fallan_ambos_intentos_propaga(srv):
    srv.respuestas = [_RECHAZO, _RECHAZO]
    m = _modelo(srv)
    with pytest.raises(openai.BadRequestError):
        m.extract("t", _Schema)
    assert m._json_mode is True                                  # no memoiza un error real


def test_extract_usa_el_param_del_error_de_openai_para_quitar_temperature(srv):
    # El cuerpo del 400 como lo manda OpenAI: el SDK deja ``param`` en la excepción y manda sobre el mensaje.
    srv.respuestas = [(400, {"error": {"message": "Unsupported value for this model.", "type": "invalid_request_error",
                                       "param": "temperature", "code": "unsupported_value"}}),
                      _ok('{"nombre": "T"}')]
    m = _modelo(srv)
    assert m.extract("t", _Schema).nombre == "T"
    assert "temperature" in srv.cuerpos[0] and "temperature" not in srv.cuerpos[1]
    assert srv.cuerpos[1]["reasoning_effort"] == "none" and srv.cuerpos[1]["response_format"] == {"type": "json_object"}


def test_usage_se_acota_y_el_fallo_de_telemetria_no_tumba_la_llamada(srv):
    m = _modelo(srv)
    m._usage_cap = 3
    for i in range(5):
        m._record_usage(type("R", (), {"usage": type("U", (), {"prompt_tokens": i, "completion_tokens": 1})()})(), "p")
    assert [e["prompt_tokens"] for e in m.usage_log] == [2, 3, 4]
    assert m.usage_totals()["input_tokens"] == 9
    # usage con valores no numericos: se traga la excepcion
    m._record_usage(type("R", (), {"usage": type("U", (), {"prompt_tokens": "x", "completion_tokens": 1})()})(), "p")
    assert len(m.usage_log) == 3
    prev = m.reset_usage()
    assert len(prev) == 3 and m.usage_log == []


def test_respuesta_sin_usage_no_registra(srv):
    srv.respuestas = [_ok("ab", usage=None)]
    m = _modelo(srv)
    m.read_captcha(PNG)
    assert m.usage_log == [] and m.usage_totals()["calls"] == 0
