"""``explore(site_manual=...)``: el mapa del sitio como contexto del agente (opt-in). Sin manual el prompt y el flujo son los
de siempre (byte a byte); con manual va en el prompt de decisión y/o una llamada elige la página de inicio."""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fakes import FakePage, ScriptedModel  # noqa: E402
from portales_agente import PORTALES, servir  # noqa: E402

from talos import agent as ag  # noqa: E402
from talos.agent import AgentDecision, ProposedFields, _InicioElegido, _drive, _elegir_inicio, explore  # noqa: E402
from talos.config import Config, Headless  # noqa: E402
from talos.survey import PageInfo, SiteManual, survey  # noqa: E402


def _manual():
    return SiteManual(origin="http://127.0.0.1:9", start_url="/", pages=[
        PageInfo(url="/", title="Inicio"), PageInfo(url="/consultas/licencias", title="Licencias"),
        PageInfo(url="/ficha/{id}", title="Ficha")])


# ------------------------------------------------------------------------------------------------ el prompt
@pytest.fixture
def lazo(monkeypatch):
    monkeypatch.setattr(ag, "_observe", lambda page, rich=False: "OBS")
    monkeypatch.setattr(ag, "_detect_captcha", lambda page: False)

    def correr(**kw):
        modelo = ScriptedModel([AgentDecision(thought="listo", action="arrived")])
        _drive(FakePage(), modelo, "obj", params={}, allow_mutation=False, max_steps=3, transcript=[], **kw)
        return modelo.calls[0]["content"]
    return correr


_BASE = ("OBJETIVO: obj\nPARÁMETROS disponibles (úsalos como value): {}\nMODO: SOLO LECTURA (rehúsa mutar estado)\n"
         "HISTORIAL de tus acciones:\n(aún nada)\n\nPÁGINA ACTUAL:\nOBS")


def test_sin_manual_el_prompt_es_byte_a_byte_el_de_siempre(lazo):
    assert lazo() == _BASE
    assert lazo(manual="") == _BASE
    assert lazo(priors="EJEMPLOS") == "EJEMPLOS\n\n" + _BASE


def test_con_manual_va_arriba_y_despues_de_los_ejemplos(lazo):
    assert lazo(manual="MAPA DEL SITIO x") == "MAPA DEL SITIO x\n\n" + _BASE
    assert lazo(priors="EJEMPLOS", manual="MAPA") == "EJEMPLOS\n\nMAPA\n\n" + _BASE


def test_la_firma_de_explore_deja_el_manual_apagado():
    p = inspect.signature(explore).parameters
    assert p["site_manual"].default is None and p["manual_use"].default == "prompt"


def test_manual_use_invalido_se_rechaza():
    with pytest.raises(ValueError, match="manual_use"):
        explore("o", "http://127.0.0.1:1/", ScriptedModel(), site_manual=_manual(), manual_use="otro")


# ------------------------------------------------------------------------------------------------ elegir el inicio
def test_elegir_inicio_devuelve_la_url_real_de_una_pagina_del_manual():
    m = ScriptedModel([_InicioElegido(pagina="/consultas/licencias", razon="tiene el formulario")])
    url = _elegir_inicio(_manual(), "consulta {doc}", {"doc": "1"}, m, "http://127.0.0.1:9/")
    assert url == "http://127.0.0.1:9/consultas/licencias"
    c = m.calls[0]
    assert c["schema"] == "_InicioElegido" and "MAPA DEL SITIO" in c["content"] and "consulta {doc}" in c["content"]


@pytest.mark.parametrize("respuesta", [
    _InicioElegido(pagina=None), _InicioElegido(pagina="/inventada"), _InicioElegido(pagina="/ficha/{id}"),
    _InicioElegido(pagina="/"), RuntimeError("429")])
def test_elegir_inicio_sin_eleccion_valida_no_mueve_el_inicio(respuesta):
    assert _elegir_inicio(_manual(), "o", {}, ScriptedModel([respuesta]), "http://127.0.0.1:9/") is None


def test_un_manual_en_texto_no_sirve_para_elegir_inicio():
    m = ScriptedModel()
    assert _elegir_inicio("MAPA en texto", "o", {}, m, "http://x/") is None and not m.calls


# ------------------------------------------------------------------------------------------------ de punta a punta
@pytest.fixture(scope="module")
def sitio():
    with servir() as s:
        yield s


def _cfg(tmp_path):
    return Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                  min_delay_ms=0, max_delay_ms=0)


def test_el_portal_profundo_esta_en_el_banco():
    assert "profundo" in PORTALES and len(PORTALES) == 9


def test_survey_del_portal_profundo_encuentra_la_consulta_y_su_endpoint(sitio, tmp_path):
    m = survey(sitio.url("profundo"), config=_cfg(tmp_path), params={"documento": "1001"}, submit_search=True)
    urls = [p.url for p in m.pages]
    assert "/base/profundo/consultas/licencias" in urls and "/base/profundo/tramites/licencia" in urls
    lic = next(p for p in m.pages if p.url == "/base/profundo/consultas/licencias")
    assert lic.title == "Consulta de licencias" and lic.consulta_probada is True and lic.forms[0].formless
    assert any(e.url == "/base/profundo/api/licencias?doc" and e.shape == {"dato": "string", "vence": "string"}
               for e in m.endpoints)
    assert sitio.contadores["profundo:radicar"] == 0                      # el POST de «Radicar solicitud» no se envía
    assert "1001" not in m.to_json() and "VIGENTE" not in m.to_json()


def _decisiones():
    return [AgentDecision(thought="escribo", action="fill", target="Número de documento", value="1001"),
            AgentDecision(thought="busco", action="click", target="Consultar"),
            AgentDecision(thought="listo", action="arrived"),
            ProposedFields(fields=[])]


def test_explore_con_manual_en_el_prompt_y_sin_cambiar_el_inicio(sitio, tmp_path):
    manual = survey(sitio.url("profundo"), config=_cfg(tmp_path), max_pages=6, max_depth=1)
    m = ScriptedModel([AgentDecision(thought="listo", action="arrived"), ProposedFields(fields=[])])
    r = explore("Consulta el documento {documento}", sitio.url("profundo"), m, config=_cfg(tmp_path),
                params={"documento": "1001"}, site_manual=manual)
    assert r.recipe.start_url == sitio.url("profundo")
    assert m.calls[0]["content"].startswith("MAPA DEL SITIO") and "Consultas" in m.calls[0]["content"]
    assert not any(t.get("manual") for t in r.transcript)


def test_explore_inicio_arranca_en_la_pagina_elegida_y_la_receta_la_conserva(sitio, tmp_path):
    lic = "/base/profundo/consultas/licencias"
    manual = SiteManual(origin=f"http://127.0.0.1:{sitio.puerto}", start_url="/base/profundo/",
                        pages=[PageInfo(url="/base/profundo/", title="Sede"), PageInfo(url=lic, title="Licencias")])
    m = ScriptedModel([_InicioElegido(pagina=lic, razon="x")] + _decisiones())
    r = explore("Consulta el documento {documento} y dame el estado de su licencia", sitio.url("profundo"), m,
                config=_cfg(tmp_path), params={"documento": "1001"}, site_manual=manual, manual_use="inicio")
    assert r.recipe.start_url == sitio.url("profundo").replace("/base/profundo/", lic)
    assert r.recipe.steps[0].action == "goto" and [s.value for s in r.recipe.steps if s.action == "fill"] == ["{documento}"]
    assert r.note == "arrived"
    assert m.calls[0]["schema"] == "_InicioElegido" and "MAPA DEL SITIO" not in m.calls[1]["content"]   # solo inicio
    assert r.transcript[0] == {"manual": "inicio", "elegida": f"http://127.0.0.1:{sitio.puerto}{lic}"}


def test_explore_ambos_pone_el_manual_en_el_prompt_y_elige_inicio(sitio, tmp_path):
    lic = "/base/profundo/consultas/licencias"
    manual = SiteManual(origin=f"http://127.0.0.1:{sitio.puerto}", start_url="/base/profundo/",
                        pages=[PageInfo(url="/base/profundo/", title="Sede"), PageInfo(url=lic, title="Licencias")])
    m = ScriptedModel([_InicioElegido(pagina="/inventada")] + _decisiones())
    r = explore("o {documento}", sitio.url("profundo"), m, config=_cfg(tmp_path), params={"documento": "1001"},
                site_manual=manual, manual_use="ambos")
    assert r.recipe.start_url == sitio.url("profundo")             # la elección inválida no mueve el inicio
    assert m.calls[1]["content"].startswith("MAPA DEL SITIO")


def test_cli_explore_con_manual_lo_carga_y_lo_pasa(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from talos import cli
    from talos.recipe import Recipe
    vistos = {}

    def falso(objective, url, model, **kw):
        vistos.update(kw)
        return SimpleNamespace(recipe=Recipe("r", start_url=url), ok=True, note="n")
    monkeypatch.setattr("talos.agent.explore", falso)
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: None)
    ruta = tmp_path / "m.json"
    _manual().save(ruta)
    cli.main(["explore", "http://x/", "obj", "--manual", str(ruta), "--manual-use", "ambos"])
    assert isinstance(vistos["site_manual"], SiteManual) and vistos["manual_use"] == "ambos"
    vistos.clear()
    cli.main(["explore", "http://x/", "obj"])
    assert "site_manual" not in vistos and "manual_use" not in vistos       # sin --manual, explore se llama como siempre
