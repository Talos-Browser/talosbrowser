"""Cobertura de ``talos/talos.py`` (fachada ``Talos`` con la ruta Source), sin navegador real."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

import talos.talos as T
from _fakes import FakePage
from talos.config import Config


class _Ctx:
    def new_page(self):
        return FakePage()


class _Browser:
    trace = None
    abiertos = 0

    def __init__(self, config=None):
        self.last_trace = type(self).trace

    def __enter__(self):
        type(self).abiertos += 1
        return self

    def __exit__(self, *a):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        yield _Ctx()


class _Src(T.Source):
    name = "s"
    start_url = "https://x.test"

    def __init__(self, boom=None, requires_captcha=True):
        self.boom = boom
        self.requires_captcha = requires_captcha
        self.submitted = 0
        self.navegado = []

    def navigate(self, page, query):
        self.navegado.append(query)
        if self.boom:
            raise self.boom

    def submit(self, page):
        self.submitted += 1

    def extract(self, page):
        return "dato"


class _Engine:
    def __init__(self, res):
        self.res = res

    def maybe_solve(self, page, success_check=None, *, submit=True, refill=None):
        return dict(self.res)


class _EngineViejo:
    """Motor de terceros con la firma vieja (sin ``refill``)."""
    def __init__(self):
        self.args = None

    def maybe_solve(self, page, success_check):
        self.args = (page, success_check)
        return {"solved": True, "reason": "sin_captcha"}


@pytest.fixture(autouse=True)
def _browser(monkeypatch, tmp_path):
    _Browser.trace = None
    _Browser.abiertos = 0
    monkeypatch.setattr(T, "TalosBrowser", _Browser)
    monkeypatch.setattr(T, "capture", lambda page, d, label: None)


def _talos(src=None, **kw):
    cfg = kw.pop("config", None) or Config()
    t = T.Talos(sources=[src] if src else [], config=cfg, solvers=[], **kw)
    return t


def test_motor_con_firma_vieja_se_llama_sin_refill():
    motor = _EngineViejo()
    r = T._solve_source_captcha(motor, FakePage(), _Src(), "q")
    assert r["solved"] is True and motor.args[1] is None


def test_refill_vuelve_a_navegar_con_la_misma_consulta():
    src = _Src()
    T._source_refill(src, "consulta")(FakePage())
    assert src.navegado == ["consulta"]


def test_register_y_sources():
    t = _talos()
    assert t.sources == []
    t.register(_Src())
    assert t.sources == ["s"]


def test_fuente_no_registrada_es_error_sin_inventar_dato():
    r = _talos().run("nada", "q")
    assert r.ok is False and r.data is None and "no registrada" in r.error


def test_require_proxy_sin_proxy_es_fail_closed_sin_abrir_navegador():
    cfg = Config(require_proxy=True)
    r = _talos(_Src(), config=cfg).run("s", "q")
    assert r.ok is False and r.error and _Browser.abiertos == 0


def test_trace_se_reporta_en_meta():
    _Browser.trace = Path("t.zip")
    t = _talos(_Src(requires_captcha=False))
    r = t.run("s", "q")
    assert r.meta["trace"] == "t.zip"


def test_portal_sin_captcha_envia_y_extrae():
    src = _Src(requires_captcha=False)
    r = _talos(src).run("s", "q")
    assert r.ok is True and r.data == "dato" and src.submitted == 1
    assert r.meta["captcha"]["reason"] == "sin_captcha"
    assert "llm" in r.meta and "elapsed_ms" in r.meta


def test_captcha_no_resuelto_nunca_es_exito_y_no_envia():
    src = _Src()
    t = _talos(src)
    t.captcha = _Engine({"solved": False, "reason": "agotado", "attempts": 4})
    r = t.run("s", "q")
    assert r.ok is False and src.submitted == 0 and r.captcha_attempts == 4


def test_captcha_sin_captcha_envia_con_el_motor():
    src = _Src()
    t = _talos(src)
    t.captcha = _Engine({"solved": True, "reason": "sin_captcha", "attempts": 0})
    assert t.run("s", "q").ok is True and src.submitted == 1


class _RC:
    def __init__(self, res):
        self.res = res

    def solve(self, page):
        return self.res


def test_recaptcha_resuelto_envia_y_no_resuelto_no_es_exito():
    src = _Src()
    t = _talos(src, recaptcha_solver=_RC({"ok": True, "reason": "grid", "rounds": 2}))
    t.captcha = _Engine({"solved": False, "reason": "requiere_servicio:recaptcha"})
    r = t.run("s", "q")
    assert r.ok is True and src.submitted == 1 and r.captcha_attempts == 2
    assert r.meta["captcha"]["reason"] == "recaptcha:grid"

    src2 = _Src()
    t2 = _talos(src2, recaptcha_solver=_RC({"ok": False, "reason": "timeout", "rounds": 5}))
    t2.captcha = _Engine({"solved": False, "reason": "requiere_servicio:recaptcha"})
    r2 = t2.run("s", "q")
    assert r2.ok is False and src2.submitted == 0     # RN-02


def test_recaptcha_sin_solver_queda_no_resuelto():
    src = _Src()
    t = _talos(src)
    t.captcha = _Engine({"solved": False, "reason": "requiere_servicio:recaptcha"})
    r = t.run("s", "q")
    assert r.ok is False and src.submitted == 0


def test_excepcion_en_la_fuente_da_error_y_evidencia_de_error(monkeypatch):
    etiquetas = []
    monkeypatch.setattr(T, "capture", lambda page, d, label: etiquetas.append(label))
    t = _talos(_Src(boom=RuntimeError("se cayó")))
    r = t.run("s", "q")
    assert r.ok is False and r.error == "se cayó" and r.data is None
    assert etiquetas == ["s_error"]
    assert "elapsed_ms" in r.meta


def test_capture_evidence_apagado_no_captura(monkeypatch):
    llamadas = []
    monkeypatch.setattr(T, "capture", lambda *a: llamadas.append(a))
    _talos(_Src(boom=RuntimeError("x")), capture_evidence=False).run("s", "q")
    _talos(_Src(requires_captcha=False), capture_evidence=False).run("s", "q")
    assert llamadas == []


def test_throttle_gobierna_con_el_ritmo_y_tolera_que_falle(monkeypatch):
    t = _talos(_Src(requires_captcha=False))
    vistos = []

    class _Lim:
        def wait(self, url):
            vistos.append(url)
            raise RuntimeError("no debe romper")
    t._rate_limiter = _Lim()
    r = t.run("s", "q", throttle=True)
    assert r.ok is True and vistos == ["https://x.test"]


def test_govern_crea_el_limitador_una_sola_vez():
    t = _talos()
    t._govern(None)
    lim = t._rate_limiter
    t._govern(None)
    assert t._rate_limiter is lim


def test_modelo_que_no_puede_resetear_usage_no_rompe_la_corrida():
    class _M:
        def reset_usage(self):
            raise RuntimeError("x")

        def usage_totals(self):
            raise RuntimeError("y")
    t = _talos(_Src(requires_captcha=False), model=_M())
    r = t.run("s", "q")
    assert r.ok is True and r.meta["llm"]["calls"] == 0


def test_fuente_que_rechaza_el_modelo_sigue():
    class _Slots(T.Source):
        name = "s"
        requires_captcha = False

        def __setattr__(self, k, v):
            raise AttributeError(k)

        def navigate(self, page, query):
            pass

        def extract(self, page):
            return 1
    r = _talos(_Slots()).run("s", "q")
    assert r.ok is True and r.data == 1


def test_modelo_con_ask_image_arma_solver_recaptcha_y_degrada_sin_detector(monkeypatch):
    import talos.captcha.objectdet as OD

    def _boom(**k):
        raise RuntimeError("sin onnx")
    monkeypatch.setattr(OD, "get_default_detector", _boom)

    class _VM:
        def ask_image(self, *a, **k):
            return ""
    t = T.Talos(model=_VM(), config=Config(), solvers=[])
    assert t.recaptcha_solver is not None


def test_con_proxy_no_descarga_pesos_del_detector(monkeypatch):
    import talos.captcha.objectdet as OD
    kws = []
    monkeypatch.setattr(OD, "get_default_detector", lambda **k: kws.append(k))

    class _VM:
        def ask_image(self, *a, **k):
            return ""
    T.Talos(model=_VM(), config=Config(proxy="http://127.0.0.1:9"), solvers=[])
    assert kws == [{"allow_download": False}]


def test_run_recipe_y_read_delegan(monkeypatch):
    import talos.reader as RD
    import talos.runner as RN
    visto = {}

    class _RR:
        def __init__(self, talos):
            visto["rr"] = talos

        def run(self, recipe, query, **kw):
            visto["run"] = (recipe, query, kw)
            return "RES"
    monkeypatch.setattr(RN, "RecipeRunner", _RR)
    monkeypatch.setattr(RD, "read", lambda t, url, **kw: ("READ", url, kw))
    t = _talos()
    assert t.run_recipe("rec", "q", a=1) == "RES" and visto["run"] == ("rec", "q", {"a": 1})
    assert t.read("https://x.test", fmt="md") == ("READ", "https://x.test", {"fmt": "md"})


def test_solvers_por_defecto_son_ocr_y_vision_si_hay_modelo():
    class _VM:
        pass
    t = T.Talos(model=_VM(), config=Config())
    nombres = [type(s).__name__ for s in t.captcha.solvers]
    assert nombres == ["OcrSolver", "VisionSolver"]
    assert [type(s).__name__ for s in T.Talos(config=Config()).captcha.solvers] == ["OcrSolver"]
