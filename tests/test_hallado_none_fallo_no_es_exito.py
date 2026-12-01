"""Lo no hallado es None y un fallo nunca sale como éxito."""
from types import SimpleNamespace

import pytest

from tests.test_cobertura_reader import _http, _nav, _Page, _Resp


# --- read(): un PDF de error no es una lectura ------------------------------------------------------------
@pytest.mark.parametrize("status", [403, 404, 500])
def test_http_pdf_con_error_http_se_abstiene(monkeypatch, tmp_path, status):
    r, _ = _http(monkeypatch, tmp_path, _Resp(content=b"%PDF-1.4 x", ctype="application/pdf", status=status))
    assert r is None                                  # el navegador lo intenta; nunca ok=True con un error del sitio


def test_http_pdf_200_sigue_siendo_lectura(monkeypatch, tmp_path):
    r, _ = _http(monkeypatch, tmp_path, _Resp(content=b"%PDF-1.4 x", ctype="application/pdf", status=200))
    assert r is not None and r.ok and r.meta["is_pdf"]


class _PagePdf(_Page):
    """El PDF se baja por la sesión del contexto; esa segunda petición puede devolver un error (token vencido)."""

    def __init__(self, status, cuerpo=b"<html>forbidden</html>", **kw):
        super().__init__(ctype="application/pdf", cuerpo_pdf=cuerpo, **kw)
        outer = self

        class _Req:
            def get(self, u, **k):
                return SimpleNamespace(status=status, body=lambda: outer.cuerpo_pdf)

        self.context = SimpleNamespace(request=_Req())


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_navegador_pdf_cuyo_get_da_error_no_es_exito(monkeypatch, tmp_path, status):
    r, _t, _reg = _nav(tmp_path, _PagePdf(status), monkeypatch)
    assert r.ok is False and str(status) in r.error
    assert not r.markdown                              # el HTML del error no se presenta como texto del PDF


def test_navegador_pdf_200_sigue_siendo_exito(monkeypatch, tmp_path):
    r, _t, _reg = _nav(tmp_path, _PagePdf(200, cuerpo=b"%PDF-1.4 x"), monkeypatch)
    assert r.ok is True and r.meta["is_pdf"]


# --- servidor local mínimo --------------------------------------------------------------------------------
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


@pytest.fixture
def servidor():
    """``servidor[ruta] = (status, ctype, cuerpo)``; ``servidor["__base__"]`` es ``http://127.0.0.1:<puerto>``."""
    rutas: dict = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            st, ct, body = rutas.get(self.path.split("?")[0], (404, "text/plain", "no"))
            b = body.encode() if isinstance(body, str) else body
            self.send_response(st)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    rutas["__base__"] = f"http://127.0.0.1:{srv.server_address[1]}"
    yield rutas
    srv.shutdown()
    srv.server_close()


# --- fast-path: Field.pattern es un contrato también sin navegador ----------------------------------------
def _receta_pattern(base):
    from talos.recipe import Field, Recipe
    r = Recipe("p", start_url=base + "/estado")
    r.goto(base + "/estado")
    r.fields = [Field(name="estado", selector="#estado", optional=False, pattern=r"^(VIGENTE|CANCELADA)$")]
    return r


def test_fastpath_valor_que_viola_el_pattern_no_se_entrega(servidor):
    pytest.importorskip("selectolax")
    from talos.fastpath import http_extract
    servidor["/estado"] = (200, "text/html", "<html><body><b id=estado>Mantenimiento programado</b></body></html>")
    res = http_extract(_receta_pattern(servidor["__base__"]), "x")
    assert res is not None
    assert not (res.ok and res.data.get("estado") == "Mantenimiento programado")   # valor de la celda equivocada


def _receta_transporte():
    from talos.recipe import Field, Recipe, Transport
    return Recipe(name="t", fields=[Field(name="estado", optional=False, pattern=r"^(VIGENTE|CANCELADA)$")],
                  transport=Transport(method="GET", url="https://p.test/api?d={query}", kind="json",
                                      map={"estado": ["r", "estado"]}))


class _RespJson:
    def __init__(self, texto, status=200):
        self.text, self.status_code, self.headers = texto, status, {"content-type": "application/json"}
        self.content = texto.encode()


def test_transporte_valor_que_viola_el_pattern_no_se_entrega():
    from talos.transport import replay_transport
    res = replay_transport(_receta_transporte(), "1", requester=lambda *a, **k: _RespJson('{"r":{"estado":"EN MANTENIMIENTO"}}'))
    assert not res.ok                                  # el navegador lo anularía; aquí se abstiene


def test_transporte_valor_que_cumple_el_pattern_sigue_igual():
    from talos.transport import replay_transport
    res = replay_transport(_receta_transporte(), "1", requester=lambda *a, **k: _RespJson('{"r":{"estado":"VIGENTE"}}'))
    assert res.ok and res.data == {"estado": "VIGENTE"}


def test_pattern_violations_listas_y_patron_roto():
    from talos.fastpath import pattern_violations
    from talos.recipe import Field
    campos = [Field(name="a", pattern=r"^\d+$", many=True), Field(name="b", pattern="(", ), Field(name="c")]
    assert pattern_violations(campos, {"a": ["1", "x"], "b": "z", "c": "lo que sea"}) == ["a", "b"]
    assert pattern_violations(campos, {"a": ["1", "2"], "b": None, "c": None}) == []     # None = no hallado, no viola


# --- change-tracking: un run con todos los campos vacíos no es «el registro cambió» -----------------------
def test_track_run_sin_ningun_dato_hallado_no_baja_la_base(tmp_path):
    from talos.changes import SnapshotStore, track
    from talos.runner import RunResult
    s = SnapshotStore(tmp_path / "base")
    assert track(RunResult("r", "1", ok=True, data={"estado": "VIGENTE", "plazo": "12"}), s).status == "new"
    # selector roto / página vacía con campos opcionales: ok=True pero nada hallado
    assert track(RunResult("r", "1", ok=True, data={"estado": None, "plazo": "  "}), s) is None
    assert track(RunResult("r", "1", ok=True, data={"estado": [], "plazo": None}), s) is None
    cs = track(RunResult("r", "1", ok=True, data={"estado": "VIGENTE", "plazo": "12"}), s)
    assert cs.status == "same"                           # la base sigue intacta: no hubo «changed» falso de ida y vuelta


def test_track_un_campo_que_desaparece_con_otros_presentes_sigue_siendo_cambio(tmp_path):
    from talos.changes import SnapshotStore, track
    from talos.runner import RunResult
    s = SnapshotStore(tmp_path / "base")
    track(RunResult("r", "1", ok=True, data={"estado": "VIGENTE", "plazo": "12"}), s)
    cs = track(RunResult("r", "1", ok=True, data={"estado": "VIGENTE", "plazo": None}), s)
    assert cs.status == "changed" and [c["field"] for c in cs.changes] == ["plazo"]


def test_fastpath_valor_que_cumple_el_pattern_sigue_igual(servidor):
    pytest.importorskip("selectolax")
    from talos.fastpath import http_extract
    servidor["/estado"] = (200, "text/html", "<html><body><b id=estado>VIGENTE</b></body></html>")
    res = http_extract(_receta_pattern(servidor["__base__"]), "x")
    assert res.ok and res.data == {"estado": "VIGENTE"}
