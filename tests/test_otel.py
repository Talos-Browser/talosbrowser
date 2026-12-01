"""OpenTelemetry opcional: spans run_recipe -> paso -> fetch, sin datos sensibles y con cero costo apagado."""
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from _fakes import FakePage

from talos.config import Config
from talos.http import make_fetcher
from talos.recipe import Recipe
from talos.runner import RecipeRunner, RunResult


class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        cuerpo = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture(scope="module")
def exportador():
    pytest.importorskip("opentelemetry.sdk.trace")
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exp = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(SimpleSpanProcessor(exp))
    trace.set_tracer_provider(prov)
    return exp


def _correr(monkeypatch, base, otel, secreto="tok3n-SECRETO"):
    talos = types.SimpleNamespace(config=Config(otel=otel))
    rr = RecipeRunner(talos)
    nombre, get = make_fetcher()
    receta = Recipe("demo", start_url=base).goto()

    def impl(recipe, query, params, **kw):
        rr._exec_with_policy(FakePage(), recipe, 0, recipe.steps[0], {"start_url": base, "query": query}, True)
        get(f"{base}/fuera/ruta?token={secreto}#frag")                      # un fetch directo, fuera de un paso
        return RunResult(recipe.name, query, ok=True, data={"a": "VALOR-SECRETO"})

    def paso(page, recipe, i, step, vals, allow, accum=None, meta=None):
        get(f"{base}/en/paso?q={secreto}")                                  # un fetch dentro del paso

    monkeypatch.setattr(rr, "_run_impl", impl)
    monkeypatch.setattr(rr, "_exec_step", paso)
    return rr.run(receta, secreto)


def test_spans_anidados_y_sin_datos_sensibles(monkeypatch, base, exportador):
    exportador.clear()
    res = _correr(monkeypatch, base, otel=True)
    assert res.ok
    spans = exportador.get_finished_spans()
    por = {}
    for s in spans:
        por.setdefault(s.name, []).append(s)
    assert len(por["talos.run_recipe"]) == 1 and len(por["talos.step"]) == 1 and len(por["talos.fetch"]) == 2
    run, paso = por["talos.run_recipe"][0], por["talos.step"][0]
    assert paso.parent.span_id == run.context.span_id
    en_paso = [f for f in por["talos.fetch"] if f.parent.span_id == paso.context.span_id]
    fuera = [f for f in por["talos.fetch"] if f.parent.span_id == run.context.span_id]
    assert len(en_paso) == 1 and len(fuera) == 1
    assert en_paso[0].attributes["url.path"] == "/en/paso"
    assert fuera[0].attributes["url.path"] == "/fuera/ruta"
    assert fuera[0].attributes["server.address"] == "127.0.0.1"
    assert fuera[0].attributes["http.response.status_code"] == 200
    assert fuera[0].attributes["talos.total_ms"] >= 0
    assert fuera[0].attributes["network.protocol.version"] == "1.1"
    assert isinstance(fuera[0].attributes["talos.connection_reused"], bool)
    assert run.attributes["talos.ok"] is True
    # nada sensible en ningún atributo ni nombre
    volcado = repr([(s.name, dict(s.attributes)) for s in spans])
    for prohibido in ("SECRETO", "tok3n", "token=", "frag", "q="):
        assert prohibido not in volcado


def test_apagado_no_emite_nada(monkeypatch, base, exportador):
    exportador.clear()
    res = _correr(monkeypatch, base, otel=False)
    assert res.ok
    assert exportador.get_finished_spans() == ()


def test_error_del_paso_marca_el_span_sin_mensaje(monkeypatch, base, exportador):
    exportador.clear()
    talos = types.SimpleNamespace(config=Config(otel=True))
    rr = RecipeRunner(talos)
    receta = Recipe("demo", start_url=base).goto()

    def impl(recipe, query, params, **kw):
        with pytest.raises(RuntimeError):
            rr._exec_with_policy(FakePage(), recipe, 0, recipe.steps[0], {}, True)
        return RunResult(recipe.name, query, ok=False)

    def paso(*a, **k):
        raise RuntimeError("detalle con valor-privado")

    monkeypatch.setattr(rr, "_run_impl", impl)
    monkeypatch.setattr(rr, "_exec_step", paso)
    rr.run(receta, "q")
    s = next(x for x in exportador.get_finished_spans() if x.name == "talos.step")
    assert s.attributes["error.type"] == "RuntimeError"
    assert "valor-privado" not in repr(dict(s.attributes)) and s.status.status_code.name == "ERROR"


def test_sin_el_paquete_otel_true_no_rompe(monkeypatch, base):
    import builtins
    import talos.otel as o
    real = builtins.__import__

    def sin_otel(nombre, *a, **k):
        if nombre.startswith("opentelemetry"):
            raise ImportError("simulado")
        return real(nombre, *a, **k)

    monkeypatch.setattr(builtins, "__import__", sin_otel)
    monkeypatch.setattr(o, "_avisado", False)
    res = _correr(monkeypatch, base, otel=True)
    assert res.ok


def test_apagado_no_importa_opentelemetry():
    """Proceso aparte: cargar Talos y correr con otel apagado no deja `opentelemetry` en sys.modules."""
    codigo = (
        "import sys, types\n"
        "from talos.config import Config\n"
        "from talos.recipe import Recipe\n"
        "from talos.runner import RecipeRunner, RunResult\n"
        "rr = RecipeRunner(types.SimpleNamespace(config=Config(otel=False)))\n"
        "rr._run_impl = lambda r, q, p, **k: RunResult(r.name, q, ok=True)\n"
        "rr.run(Recipe('d', start_url='http://127.0.0.1:1/'), 'q')\n"
        "assert not any(m.startswith('opentelemetry') for m in sys.modules), 'importó opentelemetry'\n"
    )
    r = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-600:]


def test_url_segura_no_filtra_identificadores_de_la_ruta():
    # una receta que pone el parametro en la ruta (cedula, uuid) no debe sacarlo en el atributo url.path
    from talos.otel import url_segura
    a = url_segura("https://sitio.test/personas/1012345678/estado?q=zzz#f")
    assert a == {"server.address": "sitio.test", "url.path": "/personas/{n}/estado"}
    b = url_segura("https://u:p@sitio.test/t/123e4567-e89b-12d3-a456-426614174000")
    assert b["url.path"] == "/t/{n}" and "p@" not in str(b)
    assert url_segura("https://sitio.test/api/v2/consulta")["url.path"] == "/api/v2/consulta"