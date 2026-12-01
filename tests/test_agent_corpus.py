"""Tests del cableado OPT-IN del CORPUS de recetas en el modo AGENTE (``talos.agent``).

Se prueban los DOS lados, ambos best-effort y gateados por ``Config.corpus_dir`` (None = off):

  - ESCRITOR: tras un ``explore`` OK/verificado, la receta emitida ENGORDA el corpus.
  - LECTOR (few-shot): al armar el prompt del lazo, se recuperan recetas de portales parecidos y se inyectan
    como EJEMPLOS. Sin ``corpus_dir`` el prompt es IDÉNTICO al clásico y el corpus no se toca.

Sin red ni navegador: modelo FALSO (``ScriptedModel``) + navegador FALSO (monkeypatch de ``TalosBrowser``) +
corpus temporal (``tmp_path``). Con ``corpus_dir=None`` se afirma que NADA cambia (no-regresión)."""
from contextlib import contextmanager
from pathlib import Path

from _fakes import FakePage, ScriptedModel

from talos.agent import (AgentDecision, ProposedField, ProposedFields, _corpus_add, _corpus_priors, _drive,
                         explore)
from talos.config import Config, Headless
from talos.corpus import RecipeCorpus
from talos.recipe import Recipe


# --- helpers ---------------------------------------------------------------------------------------
def _receta(name, start_url, fields=("estado",), targets=("Consultar",)):
    """Receta mínima con campos (por nombre) y pasos (por target) para poblar el corpus / la firma."""
    r = Recipe(name, start_url=start_url)
    for fn in fields:
        r.add_field(fn, f"descripción de {fn}")
    for t in targets:
        r.click(t)
    return r


class _FakeCtx:
    """Contexto de navegador falso: entrega SIEMPRE la misma página guionizada."""

    def __init__(self, page):
        self._page = page
        self.pages = [page]

    def new_page(self):
        return self._page


class _FakeBrowser:
    """TalosBrowser falso (context manager) que sirve un contexto con la página falsa. Sin red ni Chromium."""

    def __init__(self, page):
        self._page = page

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        yield _FakeCtx(self._page)


def _patch_browser(monkeypatch, page):
    """Sustituye ``talos.browser.TalosBrowser`` por una factoría que devuelve el navegador falso con ``page``."""
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda cfg: _FakeBrowser(page))


def _explorable_page():
    """Página falsa donde un fill+click llega a resultados con un selector de campo verificable."""
    return FakePage(
        dom={"#doc": [{"visible": True}], "#buscar": [{"visible": True}],
             ".estado": [{"visible": True, "text": "VIGENTE"}]},
        url="https://portal.example/consulta",
        eval_value="## Resultados\nEstado: VIGENTE",
    )


def _guion_exito():
    """Guion del modelo: llenar → consultar → arrived → proponer un campo con selector verificable."""
    return ScriptedModel([
        AgentDecision(thought="lleno doc", action="fill", target="Documento", selector="#doc", value="123"),
        AgentDecision(thought="clic buscar", action="click", target="Consultar", selector="#buscar"),
        AgentDecision(thought="ya veo datos", action="arrived"),
        ProposedFields(fields=[ProposedField(name="estado", description="Estado del antecedente",
                                             selector=".estado")]),
    ])


# --- LECTOR: _corpus_priors ------------------------------------------------------------------------
def test_corpus_priors_off_devuelve_vacio():
    # corpus_dir=None → "" sin tocar disco (prompt IDÉNTICO al clásico).
    assert _corpus_priors(Config(corpus_dir=None), "https://x.example", "objetivo") == ""


def test_corpus_priors_recupera_ejemplos(tmp_path: Path):
    d = tmp_path / "corpus"
    RecipeCorpus(d).add(_receta("portal", "https://portal.example/otra", fields=("estado", "cedula")))
    cfg = Config(corpus_dir=d)
    priors = _corpus_priors(cfg, "https://portal.example/consulta", "consultar estado por cedula")
    assert "EJEMPLOS" in priors                       # bloque few-shot presente
    assert "https://portal.example/otra" in priors     # con la receta parecida del MISMO host
    assert "estado" in priors                          # y sus campos como guía


def test_corpus_priors_sin_parecidos_devuelve_vacio(tmp_path: Path):
    d = tmp_path / "corpus"
    RecipeCorpus(d).add(_receta("otra", "https://distinto.com/x", fields=("foo",)))
    # host distinto y labels sin solape → sin priors → "" (prompt clásico).
    assert _corpus_priors(Config(corpus_dir=d), "https://portal.example", "zzz qqq") == ""


# --- ESCRITOR: _corpus_add -------------------------------------------------------------------------
def test_corpus_add_off_noop(tmp_path: Path):
    d = tmp_path / "corpus"
    _corpus_add(Config(corpus_dir=None), _receta("r", "https://x.example"))
    assert not d.exists()                              # nada escrito (no-op puro)


def test_corpus_add_persiste(tmp_path: Path):
    d = tmp_path / "corpus"
    r = _receta("r", "https://x.example")
    _corpus_add(Config(corpus_dir=d), r)
    reopened = RecipeCorpus(d)                         # al reabrir, la receta quedó indexada
    assert len(reopened) == 1 and r in reopened


def test_corpus_add_best_effort_no_lanza():
    # Un corpus_dir imposible NO debe propagar excepción (best-effort: degrada silencioso).
    _corpus_add(Config(corpus_dir=Path("\0inexistente")), _receta("r", "https://x.example"))


# --- LECTOR: inyección en el prompt de _drive ------------------------------------------------------
def test_drive_inyecta_priors_en_el_prompt():
    page = FakePage(dom={"#doc": [{"visible": True}]}, eval_value="x")
    model = ScriptedModel([AgentDecision(thought="", action="arrived")])
    _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=4, transcript=[],
           priors="EJEMPLOS demo\n  start_url: https://prev.example")
    assert "EJEMPLOS demo" in model.calls[0]["content"]      # los priors entraron al prompt


def test_drive_sin_priors_prompt_clasico():
    page = FakePage(dom={"#doc": [{"visible": True}]}, eval_value="x")
    model = ScriptedModel([AgentDecision(thought="", action="arrived")])
    _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=4, transcript=[])
    content = model.calls[0]["content"]
    assert "EJEMPLOS" not in content                          # sin corpus → prompt IDÉNTICO
    assert content.startswith("OBJETIVO: obj")                # arranca igual que hoy


# --- INTEGRACIÓN: explore end-to-end con navegador FALSO -------------------------------------------
def test_explore_off_no_toca_el_corpus(monkeypatch, tmp_path: Path):
    d = tmp_path / "corpus"
    seed = _receta("seed", "https://portal.example/seed")
    RecipeCorpus(d).add(seed)                          # 1 receta pre-sembrada
    page = _explorable_page()
    model = _guion_exito()
    _patch_browser(monkeypatch, page)

    # corpus_dir=None → NI lee (sin priors en el prompt) NI escribe (corpus intacto).
    res = explore("consultar estado por cedula", "https://portal.example/consulta", model,
                  config=Config(headless=Headless.NEW, corpus_dir=None, explore_observation="classic"))
    assert res.ok
    assert "EJEMPLOS" not in model.calls[0]["content"]         # LECTOR apagado
    assert len(RecipeCorpus(d)) == 1                            # ESCRITOR apagado (solo el seed)


def test_explore_on_lee_priors_y_escribe(monkeypatch, tmp_path: Path):
    d = tmp_path / "corpus"
    seed = _receta("seed", "https://portal.example/seed", fields=("estado", "cedula"))
    RecipeCorpus(d).add(seed)                          # receta parecida (mismo host) → será prior
    page = _explorable_page()
    model = _guion_exito()
    _patch_browser(monkeypatch, page)

    res = explore("consultar estado por cedula", "https://portal.example/consulta", model,
                  config=Config(headless=Headless.NEW, corpus_dir=d, explore_observation="classic"))
    assert res.ok
    # LECTOR: el prompt del lazo trae los EJEMPLOS del corpus (few-shot con la receta sembrada).
    assert "EJEMPLOS" in model.calls[0]["content"]
    assert "https://portal.example/seed" in model.calls[0]["content"]
    # ESCRITOR: la receta recién autorada engordó el corpus (seed + nueva = 2).
    reopened = RecipeCorpus(d)
    assert len(reopened) == 2 and res.recipe in reopened


def test_explore_fallido_no_escribe(monkeypatch, tmp_path: Path):
    d = tmp_path / "corpus"
    page = _explorable_page()
    # El modelo se rinde (give_up) → note != 'arrived' → ok=False → NO se añade al corpus.
    model = ScriptedModel([AgentDecision(thought="no hay ruta de lectura", action="give_up"),
                           ProposedFields(fields=[])])
    _patch_browser(monkeypatch, page)

    res = explore("consultar estado", "https://portal.example/consulta", model,
                  config=Config(headless=Headless.NEW, corpus_dir=d, explore_observation="classic"))
    assert not res.ok
    # el corpus puede no existir aún (nunca se escribió) o estar vacío → longitud 0.
    assert len(RecipeCorpus(d)) == 0
