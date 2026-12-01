"""``explore`` con ``Config.secret_params``. El modelo ve el NOMBRE del parámetro secreto (``{clave}``),
nunca su valor, y el valor no queda en el transcript, la nota ni la receta. Navegador y modelo falsos, sin red."""
import json
from contextlib import contextmanager

from _fakes import FakePage, ScriptedModel

from talos.agent import AgentDecision, ProposedField, ProposedFields, explore
from talos.config import Config, Headless
from talos.survey import SiteManual

SECRETO = "S3cr3t-Clave-77"
PARAMS = {"usuario": "ana", "clave": SECRETO}


class _Ctx:
    def __init__(self, page):
        self.pages = [page]


class _Nav:
    def __init__(self, page):
        self._page = page

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        yield _Ctx(self._page)


def _pagina():
    # Tras el goto la URL trae la clave (un login por GET) y la página la repite: la observación los llevaría al modelo.
    return FakePage(dom={"#clave": [{"visible": True}], ".estado": [{"visible": True, "text": "VIGENTE"}]},
                    url="https://portal.test/entrar", eval_value=f"## Resultados\nEstado: VIGENTE\nclave usada: {SECRETO}")


def _guion():
    return ScriptedModel([
        AgentDecision(thought="lleno la clave", action="fill", target="Clave", selector="#clave", value="{clave}"),
        # un modelo que copia la URL de la página (con el valor) a un goto
        AgentDecision(thought="voy al panel", action="goto", url=f"https://portal.test/panel?clave={SECRETO}&v=1"),
        AgentDecision(thought="no está", action="fill", target="Campo inexistente", selector="#nada", value=SECRETO),
        AgentDecision(thought="ya veo datos", action="arrived"),
        ProposedFields(fields=[ProposedField(name="estado", description="Estado", selector=".estado")]),
    ])


def _explorar(monkeypatch, cfg, **kw):
    page, model = _pagina(), _guion()
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda c: _Nav(page))
    res = explore(f"consultar el estado de ana con la clave {SECRETO}", "https://portal.test/entrar", model,
                  config=cfg, params=dict(PARAMS), **kw)
    return res, page, model


def test_el_modelo_ve_el_nombre_y_no_el_valor_del_secreto(monkeypatch):
    cfg = Config(headless=Headless.NEW, explore_observation="classic", secret_params=("clave",))
    res, page, model = _explorar(monkeypatch, cfg)
    assert res.ok
    assert ("fill", "#clave", SECRETO) in page.actions             # en vivo se tecleó el valor REAL
    assert model.calls and all(SECRETO not in (c["content"] + (c["instruction"] or "")) for c in model.calls)
    assert "{clave}" in model.calls[0]["content"] and "'usuario': 'ana'" in model.calls[0]["content"]
    assert SECRETO not in json.dumps(res.transcript, ensure_ascii=False)
    assert SECRETO not in res.note and SECRETO not in res.recipe.to_json()
    assert any(s.value == "{clave}" for s in res.recipe.steps)      # la receta queda con el marcador, reusable


def test_el_manual_para_elegir_el_inicio_tampoco_lleva_el_valor(monkeypatch):
    cfg = Config(headless=Headless.NEW, explore_observation="classic", secret_params=("clave",))
    manual = SiteManual(origin="https://portal.test", start_url="/entrar")
    res, page, model = _explorar(monkeypatch, cfg, site_manual=manual, manual_use="inicio")
    assert model.calls[0]["schema"] == "_InicioElegido"
    assert all(SECRETO not in c["content"] for c in model.calls)


def test_sin_secret_params_el_prompt_es_el_de_siempre(monkeypatch):
    cfg = Config(headless=Headless.NEW, explore_observation="classic")
    res, page, model = _explorar(monkeypatch, cfg)
    assert res.ok
    c0 = model.calls[0]["content"]
    assert f"PARÁMETROS disponibles (úsalos como value): {PARAMS}\n" in c0     # sin declararlo, como antes
    assert any(f"URL: https://portal.test/panel?clave={SECRETO}&v=1" in c["content"] for c in model.calls)
    assert any(t.get("url") and SECRETO in t["url"] for t in res.transcript)
