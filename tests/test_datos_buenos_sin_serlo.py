"""Un dato o una corrida que pasan por buenos sin serlo: lo no hallado no es un éxito."""
from types import SimpleNamespace

import pytest

from talos import embedded as E
from talos import fastpath as FP
from talos import runner as R
from talos.library import RecipeLibrary
from talos.recipe import Field, Recipe, Step

HTML = "<html><body><p id=x>ZK-1</p></body></html>"


def _resp(html=HTML):
    return SimpleNamespace(status_code=200, headers={"content-type": "text/html"}, text=html,
                           content=html.encode("utf-8"))


def _receta(**kw):
    return Recipe(name="r", start_url="http://127.0.0.1:1/", fields=[Field(name="x", selector="#x", optional=False)],
                  **kw).goto("http://127.0.0.1:1/")


# ---- blocked_when que no se puede evaluar (fast-path y JSON embebido) ----------------------------------
def test_fastpath_blocked_when_ilegible_no_es_exito(monkeypatch):
    pytest.importorskip("selectolax")
    monkeypatch.setattr(FP, "make_fetcher", lambda *a, **k: ("fake", lambda url, lang, to: _resp()))

    def roto(*a, **k):
        raise RuntimeError("selector")
    monkeypatch.setattr(FP, "_find", roto)
    res = FP.http_extract(_receta(blocked_when="#bloqueo"), "")
    assert res is not None and res.ok is False and "blocked_when no se pudo evaluar" in res.error


def test_fastpath_blocked_when_legible_y_ausente_sigue_igual(monkeypatch):
    pytest.importorskip("selectolax")
    monkeypatch.setattr(FP, "make_fetcher", lambda *a, **k: ("fake", lambda url, lang, to: _resp()))
    res = FP.http_extract(_receta(blocked_when="#bloqueo"), "")
    assert res.ok and res.data == {"x": "ZK-1"}


def test_embedded_blocked_when_ilegible_no_es_exito(monkeypatch):
    pytest.importorskip("selectolax")
    html = '<html><body><script type="application/ld+json">{"sku": "ZK-1"}</script></body></html>'

    def roto(*a, **k):
        raise RuntimeError("selector")
    monkeypatch.setattr(E, "_find", roto)
    r = _receta(blocked_when="#bloqueo", embedded={"map": {"x": ["ld:0", "sku"]}})
    res = E.embedded_extract(r, "", fetch=lambda url, lang, to: _resp(html))
    assert res is not None and res.ok is False and "blocked_when no se pudo evaluar" in res.error


def test_embedded_pattern_que_no_compila_no_da_el_valor_por_bueno():
    pytest.importorskip("selectolax")
    html = '<html><body><script type="application/ld+json">{"sku": "ZK-1"}</script></body></html>'
    r = _receta(embedded={"map": {"x": ["ld:0", "sku"]}})
    r.fields = [Field(name="x", selector="#x", optional=False, pattern="(")]
    res = E.embedded_extract(r, "", fetch=lambda url, lang, to: _resp(html))
    assert res.ok is False
    bueno = _receta(embedded={"map": {"x": ["ld:0", "sku"]}})
    bueno.fields = [Field(name="x", selector="#x", optional=False, pattern=r"^ZK-\d$")]
    assert E.embedded_extract(bueno, "", fetch=lambda url, lang, to: _resp(html)).ok


# ---- runner: pattern que no compila ----------------------------------------------------------------------
def test_runner_pattern_que_no_compila_anula_el_valor():
    rr = R.RecipeRunner(SimpleNamespace())
    rec = Recipe("r", fields=[Field(name="i", pattern="("), Field(name="ok", pattern=r"^\d+$")])
    accum = {"i": "abc", "ok": "12"}
    c = rr._check_contracts(SimpleNamespace(), rec, accum, "", {})
    assert accum == {"i": None, "ok": "12"} and c["pattern_violations"] == ["i"]


# ---- runner: skip_when con una forma desconocida no salta ------------------------------------------------
def test_skip_when_forma_desconocida_no_es_verdadero():
    rr = R.RecipeRunner(SimpleNamespace())
    pg = SimpleNamespace(url="http://127.0.0.1:1/")
    assert rr._eval_guard_ex(pg, "visibel:#x", {}) is None            # el paso NO se salta con `is True`
    assert rr._eval_guard_ex(pg, "url:127.0.0.1", {}) is True         # el uso legítimo sigue saltando


# ---- biblioteca: strict_params compara tal cual -----------------------------------------------------------
class _Modelo:
    def __init__(self, params):
        self.params = params

    def extract(self, content, schema, instruction=None):
        return schema.model_validate({"recipe": "r", "params": self.params})

    def reset_usage(self):
        pass

    def usage_totals(self):
        return {"calls": 0, "input_tokens": 0, "output_tokens": 0}


def _lib(tmp_path, **kw):
    d = tmp_path / "lib"
    d.mkdir()
    Recipe(name="r", params=["apellido"], start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/")]).save(d / "r.json")
    return RecipeLibrary(d, **kw)


def test_strict_params_no_confunde_pena_con_pena(tmp_path):
    lib = _lib(tmp_path, strict_params=True)
    d = lib.decide("busca a la familia Peña", _Modelo({"apellido": "Pena"}))
    assert not d.ok and d.missing == ["apellido"]
    d2 = lib.decide("busca a la familia Peña", _Modelo({"apellido": "Peña"}))
    assert d2.ok and d2.params == {"apellido": "Peña"}


def test_strict_params_no_confunde_mayusculas_ni_signo_pegado(tmp_path):
    lib = _lib(tmp_path, strict_params=True)
    assert not lib.decide("sku ABC", _Modelo({"apellido": "abc"})).ok
    assert not lib.decide("telefono +57300", _Modelo({"apellido": "57300"})).ok
    assert lib.decide("busca a Gomez, por favor", _Modelo({"apellido": "Gomez"})).ok


def test_param_pattern_que_no_compila_no_aprueba(tmp_path):
    d = tmp_path / "lib"
    d.mkdir()
    Recipe(name="r", params=["c"], param_patterns={"c": "("}, start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/")]).save(d / "r.json")
    res = RecipeLibrary(d).decide("x", _Modelo({"c": "123"}))
    assert not res.ok and res.missing == ["c"]


# ---- readable: un filtro que no se puede aplicar no entrega la página sin filtrar -------------------------
def test_to_markdown_filtro_invalido_falla_en_vez_de_dejar_pasar_lo_excluido():
    pytest.importorskip("selectolax")
    from talos.readable import to_markdown
    h = "<html><body><p>publico</p><div class=sec>SECRETO</div></body></html>"
    with pytest.raises(ValueError):
        to_markdown(h, main_content=False, exclude_tags=["div[["])
    with pytest.raises(ValueError):
        to_markdown(h, main_content=False, include_tags=["p[["])
    assert "SECRETO" not in to_markdown(h, main_content=False, exclude_tags=[".sec"]).markdown     # uso legítimo
