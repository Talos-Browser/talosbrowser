"""Secretos e identidad: ``explore`` con ``Config.secret_params`` recortaba el texto de un error (el
historial que vuelve al modelo a 100 caracteres, el transcript a 160) ANTES de tapar el secreto. Si el corte caía a
mitad del valor, quedaba su comienzo, que el tapado ya no reconocía: el modelo y el transcript veían «S3cr3t-».
Ahora se tapa antes de recortar. Sin ``secret_params``, el texto es el de siempre. Navegador y modelo falsos."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from _fakes import FakePage, ScriptedModel

from talos.agent import AgentDecision, ProposedFields, explore
from talos.config import Config, Headless

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")

SECRETO = "S3cr3t-Clave-f6r"
PREFIJO = SECRETO[:6]
_PRE = "page.goto: net::ERR_NAME_NOT_RESOLVED at "
_BASE = "https://portal.test/"
_Q = "?clave="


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


def _url_con_corte(corte: int, plantilla: bool) -> str:
    """URL cuyo error de navegación deja el valor empezando 7 caracteres antes de ``corte``."""
    k = corte - 7 - len(_PRE) - len(_BASE) - len(_Q)
    return _BASE + "p" * k + _Q + ("{clave}" if plantilla else SECRETO)


def _explorar(monkeypatch, cfg):
    page = FakePage(url="https://portal.test/entrar")

    def _goto(url, **kw):
        if _Q in url:
            raise RuntimeError(f"{_PRE}{url}")
        page.url = url

    page.goto = _goto
    model = ScriptedModel([
        AgentDecision(thought="voy", action="goto", url=_url_con_corte(160, True)),   # corte del transcript
        AgentDecision(thought="otra", action="goto", url=_url_con_corte(100, True)),  # corte del historial
        AgentDecision(thought="listo", action="arrived"),
        ProposedFields(fields=[]),
    ])
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda c: _Nav(page))
    res = explore("consultar el estado", "https://portal.test/entrar", model, config=cfg,
                  params={"clave": SECRETO})
    return res, model


def test_explore_un_recorte_a_mitad_del_secreto_no_deja_su_comienzo(monkeypatch):
    res, model = _explorar(monkeypatch, Config(headless=Headless.NEW, explore_observation="classic",
                                               secret_params=("clave",)))
    errores = [t for t in res.transcript if t.get("ok") is False and "error" in t]
    assert len(errores) == 2 and all("ERR_NAME_NOT_RESOLVED" in t["error"] for t in errores)
    assert PREFIJO not in json.dumps(res.transcript, ensure_ascii=False)
    assert len(model.calls) >= 3 and all(PREFIJO not in c["content"] for c in model.calls)
    assert "FALLÓ" in model.calls[2]["content"]                       # el modelo sigue viendo que falló


def test_caso_bueno_sin_secret_params_el_error_es_el_de_siempre(monkeypatch):
    res, model = _explorar(monkeypatch, Config(headless=Headless.NEW, explore_observation="classic"))
    errores = [t["error"] for t in res.transcript if t.get("ok") is False and "error" in t]
    assert errores[0] == (_PRE + _url_con_corte(160, False))[:160]
    assert f"FALLÓ: {(_PRE + _url_con_corte(100, False))[:100]}" in model.calls[2]["content"]
