"""Predictor de render por ruta: patrón, historia, muestreo, persistencia, hilos e integración (read y fast-path)."""
import json
import threading


import talos.fastpath as fp
from talos import reader as RD
from talos import renderpredict as RP
from talos.config import Config
from talos.reader import ReadResult, read
from talos.recipe import Recipe
from talos.renderpredict import HTTP, PROBE, SKIP, RenderPredictor, patron_ruta
from tests._fakes import FakeTalos
from tests.test_reader import _HTML, FakeResp, FakeTalosR
from talos.runner import RecipeRunner


def test_patron_normaliza_ids():
    assert patron_ruta("https://E.com/p/123") == patron_ruta("https://e.com/p/456?x=1") == ("e.com", "/p/{n}")
    assert patron_ruta("https://e.com/p/550e8400-e29b-41d4-a716-446655440000/x") == ("e.com", "/p/{n}/x")
    assert patron_ruta("https://e.com/buscar")[1] == "/buscar"
    assert patron_ruta("https://a.com/p/1") != patron_ruta("https://b.com/p/1")


def test_historia_salto_y_muestreo():
    p = RenderPredictor(min_history=3, sample=0.0)
    u = "https://e.com/js/1"
    assert p.decide(u) == HTTP
    for _i in range(2):
        p.record(u, False)
    assert p.decide(u) == HTTP                          # historia insuficiente
    p.record("https://e.com/js/2", False)               # mismo patrón
    assert p.decide(u) == SKIP and p.stats(u)["saltos"] == 1
    # con muestreo 1.0 siempre sondea; si HTTP bastó es una mispredicción y la racha se reinicia
    p.sample = 1.0
    d = p.decide(u)
    assert d == PROBE
    p.record(u, True, d)
    assert p.mispredictions == 1 and p.decide(u) == HTTP
    # una sonda que falla confirma la predicción: sin mispredicción
    for _ in range(3):
        p.record(u, False)
    d = p.decide(u)
    p.record(u, False, d)
    assert d == PROBE and p.mispredictions == 1


def test_persistencia_atomica_y_archivo_danado(tmp_path):
    f = tmp_path / "sub" / "rp.json"
    p = RenderPredictor(f, min_history=1, sample=0.0)
    p.record("https://e.com/a/9", False)
    assert json.loads(f.read_text(encoding="utf-8"))["rutas"][p._key("https://e.com/a/9")]["racha"] == 1
    assert not list(f.parent.glob("*.tmp"))
    assert RenderPredictor(f, min_history=1, sample=0.0).decide("https://e.com/a/5") == SKIP
    f.write_text("{no es json", encoding="utf-8")
    assert RenderPredictor(f).decide("https://e.com/a/5") == HTTP     # dañado: se parte de cero


def test_hilos_sin_perder_cuentas(tmp_path):
    p = RenderPredictor(tmp_path / "rp.json", min_history=1000)
    def w():
        for _ in range(50):
            p.record("https://e.com/x/1", False)
    ts = [threading.Thread(target=w) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert p.stats("https://e.com/x/1")["http_fail"] == 400


def test_para_config(tmp_path):
    assert RP.para_config(Config()) is None and RP.para_config(Config(render_predictor=False)) is None
    a = RP.para_config(Config(storage_dir=tmp_path, render_predictor=True))
    assert a is RP.para_config(Config(storage_dir=tmp_path, render_predictor=True))
    assert a.path == tmp_path / "render_predictor.json"
    assert RP.para_config(Config(render_predictor=str(tmp_path / "o.json"))).path == tmp_path / "o.json"


# ---- integración en read() ----------------------------------------------------------------------
def _read_con(monkeypatch, tmp_path, resp, **cfg):
    llamadas = {"http": 0, "nav": 0}

    def fetcher(proxy=None, **kw):
        def get(url, lang, timeout):
            llamadas["http"] += 1
            return resp
        return ("fake", get)

    def nav(talos, url, fmts, **kw):
        llamadas["nav"] += 1
        return ReadResult(url=url, final_url=url, ok=True, markdown="del navegador", meta={"path": "browser"})

    monkeypatch.setattr(RD, "make_fetcher", fetcher)
    monkeypatch.setattr(RD, "_read_browser", nav)
    t = FakeTalosR(tmp_path)
    t.config = Config(evidence_dir=tmp_path, **cfg)
    return t, llamadas


_SHELL = "<html><body><div id='root'></div><script src='/app.js'></script></body></html>"


def test_read_apagado_intenta_http_siempre(monkeypatch, tmp_path):
    t, n = _read_con(monkeypatch, tmp_path, FakeResp(_SHELL))
    for i in range(6):
        assert read(t, f"https://e.com/js/{i}").ok
    assert n == {"http": 6, "nav": 6}


def test_read_encendido_salta_http_en_ruta_js(monkeypatch, tmp_path):
    t, n = _read_con(monkeypatch, tmp_path, FakeResp(_SHELL), render_predictor=str(tmp_path / "rp.json"))
    RP.para_config(t.config).sample = 0.0
    for i in range(10):
        r = read(t, f"https://e.com/js/{i}")
        assert r.ok and r.markdown == "del navegador"            # el resultado es el del navegador, igual que antes
    assert n["nav"] == 10 and n["http"] == 3                    # 3 intentos de historia y 7 saltados


def test_read_ruta_estatica_sigue_por_http(monkeypatch, tmp_path):
    t, n = _read_con(monkeypatch, tmp_path, FakeResp(_HTML), render_predictor=str(tmp_path / "rp2.json"))
    for i in range(5):
        assert read(t, f"https://e.com/est/{i}").meta["path"] == "http"
    assert n == {"http": 5, "nav": 0}


def test_read_sonda_detecta_ruta_cambiada(monkeypatch, tmp_path):
    resp = {"r": FakeResp(_SHELL)}
    t, n = _read_con(monkeypatch, tmp_path, resp["r"], render_predictor=str(tmp_path / "rp3.json"))
    pred = RP.para_config(t.config)
    pred.sample = 0.0
    monkeypatch.setattr(RD, "make_fetcher", lambda proxy=None, **kw: ("fake", lambda u, l, to: resp["r"]))
    for i in range(4):
        read(t, f"https://e.com/cambia/{i}")
    resp["r"] = FakeResp(_HTML)                                 # la ruta pasó de JS a estática
    pred.sample = 1.0                                           # la siguiente lectura sondea
    r = read(t, "https://e.com/cambia/9")
    assert r.meta["path"] == "http" and pred.mispredictions == 1
    assert pred.decide("https://e.com/cambia/10") == HTTP        # la racha se reinició


# ---- integración en el fast-path del runner -------------------------------------------------------
def _runner_pred(tmp_path, activo):
    ft = FakeTalos()
    ft.config = Config(storage_dir=tmp_path, render_predictor=(str(tmp_path / "rpf.json") if activo else False))
    return RecipeRunner(ft)


def test_fast_path_salta_y_nunca_convierte_fallo_en_exito(monkeypatch, tmp_path):
    n = {"c": 0}

    def http_extract(recipe, query="", params=None, **kw):
        n["c"] += 1
        return fp.FastResult(ok=False, data={}, url="u", status=200)

    monkeypatch.setattr(fp, "http_extract", http_extract)
    r = _runner_pred(tmp_path, True)
    RP.para_config(r.talos.config).sample = 0.0
    rec = Recipe("d", start_url="https://e.com/lista/7")
    for _ in range(8):
        assert r._try_fast_path(rec, "q", {}) is None            # RN-02: sigue sin ser éxito, ahora sin pagar HTTP
    assert n["c"] == 3
    n["c"] = 0
    r2 = _runner_pred(tmp_path, False)
    for _ in range(8):
        assert r2._try_fast_path(rec, "q", {}) is None
    assert n["c"] == 8                                           # apagado = comportamiento anterior


def test_fast_path_exito_no_se_salta(monkeypatch, tmp_path):
    monkeypatch.setattr(fp, "http_extract", lambda recipe, query="", params=None, **kw:
                        fp.FastResult(ok=True, data={"x": 1}, url="u", status=200))
    r = _runner_pred(tmp_path, True)
    rec = Recipe("d", start_url="https://e.com/ok/1")
    for _ in range(6):
        assert r._try_fast_path(rec, "q", {}).data == {"x": 1}


def test_fast_path_un_freno_no_ensena_navegador(monkeypatch, tmp_path):
    n = {"c": 0}

    def http_extract(recipe, query="", params=None, **kw):
        n["c"] += 1
        return fp.FastResult(ok=False, data={}, url="u", status=429, blocked=True)

    monkeypatch.setattr(fp, "http_extract", http_extract)
    r = _runner_pred(tmp_path, True)
    RP.para_config(r.talos.config).sample = 0.0
    rec = Recipe("d", start_url="https://e.com/frenada/7")
    for _ in range(6):
        assert r._try_fast_path(rec, "q", {}) is None
    assert n["c"] == 6                                           # un 429 no es una ruta de JS: se sigue probando HTTP


def test_tope_de_rutas_lru(monkeypatch, tmp_path):
    monkeypatch.setattr(RP, "MAX_RUTAS", 3)
    p = RenderPredictor(tmp_path / "rp.json")
    for s in ("a", "b", "c"):
        p.record(f"https://e.com/{s}", False)
    p.decide("https://e.com/a")                                  # «a» pasa a ser la más reciente
    p.record("https://e.com/d", False)                           # sale «b», la menos usada
    assert list(p._d) == [p._key(f"https://e.com/{s}") for s in ("c", "a", "d")]
    assert len(json.loads((tmp_path / "rp.json").read_text(encoding="utf-8"))["rutas"]) == 3
