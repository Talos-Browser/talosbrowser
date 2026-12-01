"""Cobertura de ``talos/pool.py``: BatchRunner (navegador compartido) y RecipeBatchRunner (alertas best-effort).

Sin navegador real: un TalosBrowser falso y un servidor HTTP local en 127.0.0.1 (puerto libre)."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import talos.pool as P
from _fakes import FakePage
from talos.config import Config
from talos.result import Evidence


class _Ctx:
    def __init__(self, page):
        self._page = page

    def new_page(self):
        return self._page


class _Browser:
    """TalosBrowser falso: cuenta lanzamientos y contextos."""
    launches = 0
    contexts: list = []

    def __init__(self, config=None):
        type(self).launches += 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        type(self).contexts.append(identity)
        yield _Ctx(FakePage())


class _Src:
    name = "s"
    identity = "idA"

    def __init__(self, boom=None):
        self.boom = boom
        self.submitted = 0

    def navigate(self, page, query):
        if self.boom:
            raise self.boom
        page.goto("https://x.test/" + query)

    def submit(self, page):
        self.submitted += 1

    def success_check(self):
        return None

    def extract(self, page):
        return {"url": page.url}


class _Engine:
    def __init__(self, res):
        self.res = res

    def maybe_solve(self, page, success_check=None, *, submit=True, refill=None):
        return dict(self.res)


def _talos(src=None, cap=None, evidence=False, cfg=None):
    return SimpleNamespace(config=cfg or Config(), _sources={"s": src} if src else {},
                           captcha=_Engine(cap or {"solved": True, "reason": "sin_captcha", "attempts": 0}),
                           capture_evidence=evidence)


@pytest.fixture(autouse=True)
def _fake_browser(monkeypatch):
    _Browser.launches = 0
    _Browser.contexts = []
    monkeypatch.setattr(P, "TalosBrowser", _Browser)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)


# --- BatchRunner ---------------------------------------------------------------------------------------------

def test_get_source_sin_registro_dict_es_none():
    r = P.BatchRunner(SimpleNamespace(config=Config(), _sources=None))
    assert r._get_source("s") is None
    r2 = P.BatchRunner(SimpleNamespace(config=Config()))
    assert r2._get_source("s") is None


def test_polite_delay_normaliza_config_invertida_y_cero_no_duerme(monkeypatch):
    dormido = []
    monkeypatch.setattr(P.time, "sleep", dormido.append)
    r = P.BatchRunner(_talos(cfg=SimpleNamespace(min_delay_ms=500, max_delay_ms=100)))
    r._polite_delay()
    assert len(dormido) == 1 and 0.1 <= dormido[0] <= 0.5      # invertida: se normaliza
    dormido.clear()
    r = P.BatchRunner(_talos(cfg=SimpleNamespace(min_delay_ms=0, max_delay_ms=0)))
    r._polite_delay()
    assert dormido == []


def test_run_many_fuente_ausente_da_error_por_consulta_sin_lanzar_navegador():
    out = P.BatchRunner(_talos()).run_many("nope", ["a", "b"])
    assert [r.ok for r in out] == [False, False] and all("no registrada" in r.error for r in out)
    assert _Browser.launches == 0


def test_run_many_lista_vacia_no_lanza_navegador():
    assert P.BatchRunner(_talos(_Src())).run_many("s", []) == []
    assert _Browser.launches == 0


def test_run_many_un_solo_lanzamiento_y_orden_y_pausa_entre_consultas(monkeypatch):
    dormido = []
    monkeypatch.setattr(P.time, "sleep", dormido.append)
    src = _Src()
    cfg = Config()
    cfg.min_delay_ms, cfg.max_delay_ms = 10, 20
    out = P.BatchRunner(_talos(src, cfg=cfg)).run_many("s", ["a", "b", "c"])
    assert _Browser.launches == 1
    assert [r.query for r in out] == ["a", "b", "c"] and all(r.ok for r in out)
    assert out[1].data == {"url": "https://x.test/b"}
    assert len(dormido) == 2                      # solo ENTRE consultas
    assert _Browser.contexts == ["idA"] * 3
    assert src.submitted == 3                     # sin captcha -> se envía


def test_run_one_con_captcha_resuelto_no_reenvia_y_con_captcha_fallido_ok_false():
    src = _Src()
    ok = P.BatchRunner(_talos(src, cap={"solved": True, "reason": "x", "attempts": 2})).run_many("s", ["q"])[0]
    assert ok.ok is True and ok.captcha_attempts == 2 and src.submitted == 0
    # RN-02: captcha NO resuelto nunca es éxito aunque se extraiga un dato
    mal = P.BatchRunner(_talos(src, cap={"solved": False, "reason": "agotado", "attempts": 3})).run_many("s", ["q"])[0]
    assert mal.ok is False and mal.meta["captcha"]["reason"] == "agotado"
    # 'solved' truthy pero no True no cuenta
    raro = P.BatchRunner(_talos(src, cap={"solved": "si", "reason": "x"})).run_many("s", ["q"])[0]
    assert raro.ok is False


def test_run_one_captura_evidencia_en_exito_y_en_error(monkeypatch):
    etiquetas = []

    def _cap(page, d, label):
        etiquetas.append(label)
        return Evidence(sha256="h")
    monkeypatch.setattr(P, "capture", _cap)
    cfg = Config()
    ok = P.BatchRunner(_talos(_Src(), evidence=True, cfg=cfg)).run_many("s", ["q"])[0]
    assert ok.ok and ok.evidence.sha256 == "h"
    err = P.BatchRunner(_talos(_Src(boom=RuntimeError("fallo")), evidence=True, cfg=cfg)).run_many("s", ["q"])[0]
    assert err.ok is False and err.error == "fallo" and err.evidence.sha256 == "h"
    assert etiquetas == ["s", "s_error"]


def test_run_one_error_sin_evidencia_no_tumba_el_lote():
    src = _Src(boom=RuntimeError("x"))
    out = P.BatchRunner(_talos(src)).run_many("s", ["a", "b"])
    assert [r.ok for r in out] == [False, False] and out[0].evidence is None


# --- RecipeBatchRunner ---------------------------------------------------------------------------------------

class _Srv:
    """Servidor local que registra las peticiones."""

    def __init__(self, status=200):
        outer = self
        self.hits: list = []

        class H(BaseHTTPRequestHandler):
            def _h(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode() if n else ""
                outer.hits.append((self.command, self.path, body))
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_GET = do_POST = _h

            def log_message(self, *a):
                pass
        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.t.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.t.join(5)


@pytest.fixture
def srv():
    s = _Srv()
    yield s
    s.close()


def _res(ok=True, outcome=None, quarantined=False, error=""):
    return SimpleNamespace(ok=ok, meta={"submit_outcome": outcome} if outcome else {}, ambiguous=False,
                           quarantined=quarantined, error=error)


class _Runner:
    def __init__(self, items):
        self.items = list(items)
        self.calls = []

    def run(self, recipe, **kw):
        self.calls.append(kw)
        it = self.items.pop(0)
        if isinstance(it, BaseException):
            raise it
        return it


_R = SimpleNamespace(steps=[], identity="portalX")
_RW = SimpleNamespace(steps=[SimpleNamespace(submit=True)], identity="portalX")


def test_require_alerting_en_escritura_sin_canal_falla_antes_de_correr():
    rb = P.RecipeBatchRunner(object(), require_alerting=True)
    with pytest.raises(ValueError):
        rb.run_many(_RW, ["1"], _runner=_Runner([]))
    # una LECTURA con require_alerting no exige canal
    assert rb.run_many(_R, ["1"], _runner=_Runner([_res()])) != []


def test_error_de_un_item_no_tumba_el_lote_y_abre_el_breaker_con_eventos(srv):
    rb = P.RecipeBatchRunner(object(), breaker_threshold=2, webhook=srv.url, uniform_results=False)
    runner = _Runner([RuntimeError("c" * 300), RuntimeError("otra"), _res()])
    out = rb.run_many(_R, ["1", "2", "3"], _runner=runner, params_list=[{"a": 1}])
    assert [o["status"] for o in out] == ["error", "error", "not_attempted"]
    assert len(out[0]["error"]) == 200                      # el error se trunca
    assert runner.calls[0]["params"] == {"a": 1} and runner.calls[1]["params"] is None
    eventos = [json.loads(b)["event"] for (_m, _p, b) in srv.hits]
    assert eventos == ["error", "error", "breaker_open", "not_attempted"]


def test_breaker_abre_tras_resultados_sistemicos_y_emite_breaker_open(srv):
    rb = P.RecipeBatchRunner(object(), breaker_threshold=2, webhook=srv.url, uniform_results=False)
    out = rb.run_many(_R, ["1", "2", "3"], _runner=_Runner([_res(ok=False), _res(ok=False), _res()]))
    assert out[2] == {"query": "3", "status": "not_attempted"}
    assert [json.loads(b)["event"] for (_m, _p, b) in srv.hits] == ["item", "item", "breaker_open", "not_attempted"]


def test_lote_uniforme_por_defecto_runresult_en_error_y_no_intentado():
    from talos.runner import RunResult
    rb = P.RecipeBatchRunner(object(), breaker_threshold=2)
    runner = _Runner([RuntimeError("c" * 300), RuntimeError("otra"), _res()])
    out = rb.run_many(SimpleNamespace(steps=[], identity="p", name="mi_receta"), ["1", "2", "3"], _runner=runner)
    assert all(isinstance(r, RunResult) and r.ok is False for r in out)
    assert [r.meta["batch_status"] for r in out] == ["error", "error", "not_attempted"]
    assert len(out[0].error) == 200 and out[2].error and out[2].recipe == "mi_receta"
    assert [r.query for r in out] == ["1", "2", "3"]


def test_heartbeat_ok_y_fail_segun_outcome(srv):
    rb = P.RecipeBatchRunner(object(), heartbeat_url=srv.url + "/hb/")
    rb.run_many(_R, ["1", "2", "3"], _runner=_Runner([_res(outcome="committed"), _res(ok=False), _res()]))
    paths = [p for (_m, p, _b) in srv.hits]
    assert paths == ["/hb/", "/hb/fail", "/hb/"]     # committed ok; no-ok -> /fail; lectura sana -> ok


def test_redact_pii_enmascara_query_y_error_en_el_payload(srv):
    rb = P.RecipeBatchRunner(object(), webhook=srv.url)
    rb.run_many(_R, ["1234567455"], _runner=_Runner([RuntimeError("no existe persona 1234567455")]),
                redact_pii=True)
    cuerpo = srv.hits[0][2]
    assert "1234567455" not in cuerpo and "7455" in cuerpo


def test_sin_redact_pii_la_query_viaja_tal_cual(srv):
    rb = P.RecipeBatchRunner(object(), webhook=srv.url)
    rb.run_many(_R, ["abc"], _runner=_Runner([_res()]))
    assert json.loads(srv.hits[0][2])["query"] == "abc"


def test_egreso_fail_closed_con_require_proxy_sin_proxy_no_envia_nada(srv):
    talos = SimpleNamespace(config=SimpleNamespace(proxy=None, require_proxy=True))
    rb = P.RecipeBatchRunner(talos, webhook=srv.url, heartbeat_url=srv.url)
    assert rb._egress() is None
    rb.run_many(_R, ["1"], _runner=_Runner([_res()]))
    assert srv.hits == []                                    # jamás por la IP directa


def test_post_y_get_no_lanzan_si_el_requester_revienta(monkeypatch):
    rb = P.RecipeBatchRunner(object())

    def _boom(*a, **k):
        raise OSError("red caída")
    monkeypatch.setattr(rb, "_egress", lambda: ("x", _boom))
    rb._post("http://127.0.0.1:9/", {"a": 1})
    rb._get("http://127.0.0.1:9/")


def test_post_y_get_sin_cliente_http_son_noop(monkeypatch):
    rb = P.RecipeBatchRunner(object())
    monkeypatch.setattr(rb, "_egress", lambda: None)
    rb._post("http://127.0.0.1:9/", {})
    rb._get("http://127.0.0.1:9/")


def test_runner_por_defecto_es_recipe_runner(monkeypatch):
    import talos.runner as R
    visto = {}

    class _RR:
        def __init__(self, talos):
            visto["talos"] = talos

        def run(self, recipe, **kw):
            return _res()
    monkeypatch.setattr(R, "RecipeRunner", _RR)
    t = object()
    out = P.RecipeBatchRunner(t).run_many(_R, ["1"])
    assert visto["talos"] is t and len(out) == 1
