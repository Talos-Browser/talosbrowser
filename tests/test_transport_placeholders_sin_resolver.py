"""El transporte no envía placeholders sin resolver ni entrega NaN como texto; el relevo de
``Source`` no da por enviado un formulario si no pudo leer el origen del documento."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from talos import Talos
from talos.config import Config
from talos.recipe import Field, Recipe, Transport
from talos.transport import replay_transport


class _Srv(BaseHTTPRequestHandler):
    cuerpo = b'{"v": NaN, "w": "ok"}'
    vistos: list = []
    cuerpos: list = []

    def do_GET(self):                                    # noqa: N802
        type(self).vistos.append(self.path)
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(type(self).cuerpo)

    def do_POST(self):                                   # noqa: N802
        n = int(self.headers.get("content-length") or 0)
        type(self).cuerpos.append(json.loads(self.rfile.read(n) or b"null"))
        self.do_GET()

    def log_message(self, *a):
        pass


@pytest.fixture()
def srv():
    _Srv.vistos = []
    _Srv.cuerpos = []
    s = HTTPServer(("127.0.0.1", 0), _Srv)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}", _Srv
    s.shutdown()
    s.server_close()


def _receta(url, body=None, ct=None, campos=("w",), mapa=None, params=("sede",)):
    return Recipe(name="r", fields=[Field(name=n, optional=False) for n in campos], params=list(params),
                  transport=Transport(url=url, kind="json", method="POST" if body else "GET", body=body,
                                      content_type=ct, map=mapa or {"w": ["w"]}))


@pytest.mark.parametrize("cliente", ["httpx", "curl_cffi"])
def test_param_ausente_no_se_envia_literal(srv, monkeypatch, cliente):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    base, h = srv
    r = _receta(base + "/api?q={query}&sede={sede}")
    assert replay_transport(r, query="1", params={}, block_private=False) is None
    assert replay_transport(r, query="1", params={"sede": None}) is None
    rb = _receta(base + "/api", body='{"sede":"{sede}"}', ct="application/json")
    assert replay_transport(rb, query="1", params={}) is None
    assert h.vistos == []                                # nada llegó al servidor
    # caso bueno: con el parámetro presente SÍ reejecuta
    res = replay_transport(r, query="1", params={"sede": "7"})
    assert res is not None and res.ok and res.data["w"] == "ok"
    assert h.vistos == ["/api?q=1&sede=7"]


@pytest.mark.parametrize("cliente", ["httpx", "curl_cffi"])
def test_llaves_que_no_son_parametro_se_envian_literales(srv, monkeypatch, cliente):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    base, h = srv
    # GraphQL compacto: {login} no es un parámetro de la receta, son llaves del lenguaje y se envían tal cual
    rb = _receta(base + "/api", body='{"query":"{viewer{login}}","variables":{"q":"{query}"}}',
                 ct="application/json", params=())
    res = replay_transport(rb, query="1", params={}, block_private=False)
    assert res is not None and res.ok and res.data["w"] == "ok"
    assert h.cuerpos[-1] == {"query": "{viewer{login}}", "variables": {"q": "1"}}


@pytest.mark.parametrize("cliente", ["httpx", "curl_cffi"])
def test_nan_del_json_es_none_no_texto(srv, monkeypatch, cliente):
    pytest.importorskip(cliente)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    base, _ = srv
    r = _receta(base + "/api?q={query}", campos=("v",), mapa={"v": ["v"]})
    res = replay_transport(r, query="1")
    assert res is not None and res.data["v"] is None and res.ok is False      # obligatorio sin dato: no es éxito
    r2 = _receta(base + "/api?q={query}", campos=("w",), mapa={"v": ["v"], "w": ["w"]})
    res2 = replay_transport(r2, query="1")
    assert res2.data == {"v": None, "w": "ok"}


class _PagSinOrigen:
    def evaluate(self, js):
        raise RuntimeError("sin evaluate")


class _Src:
    def __init__(self, chk=None):
        self._chk = chk

    def success_check(self):
        return self._chk


def _relevo(src, tmp_path):
    t = Talos(config=Config(), sources=[], solvers=[])

    class _R:
        ok = True

        def as_meta(self):
            return {"ok": True}
    t.handoff = lambda *a, **k: _R()
    return t._relevo_source(_PagSinOrigen(), src, {"reason": "x"}, False, None, {})


def test_relevo_sin_origen_no_da_por_enviado(tmp_path):
    cap, needs_submit = _relevo(_Src(), tmp_path)
    assert cap["solved"] is True and needs_submit is True       # sin saber, Talos envía (o falla), no extrae en vacío
    cap, needs_submit = _relevo(_Src(lambda pg: True), tmp_path)
    assert needs_submit is False                                 # success_check confirma que ya se envió
    cap, needs_submit = _relevo(_Src(lambda pg: False), tmp_path)
    assert needs_submit is True
