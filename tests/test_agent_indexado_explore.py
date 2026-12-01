"""El modo indexado de punta a punta con ``explore`` y con el runner (cada uno abre su propio Playwright: por eso van en
un archivo aparte, sin el navegador de módulo de ``test_agent_indexado.py``)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from portales_agente import servir  # noqa: E402
from test_agent_indexado import Guion, _dec, _drive_indexado, _n  # noqa: E402

from talos.agent import IndexedField, IndexedFields, ProposedFields, explore  # noqa: E402
from talos.recipe import CLICK, FILL  # noqa: E402


@pytest.fixture(scope="module")
def sitio():
    with servir() as s:
        yield s



def test_la_receta_con_frame_emitida_por_el_lazo_corre_en_el_runner(sitio, tmp_path):
    """Lo emitido por el modo indexado sirve para el runner determinista: el paso opera DENTRO del iframe."""
    from talos import Talos
    from talos.config import Config, Headless
    from talos.recipe import Recipe

    with sync_playwright() as pw:
        b = pw.chromium.launch()
        p = b.new_page()
        p.goto(sitio.url("iframe"))
        modelo = Guion(
            lambda c: _dec(action="fill", index=_n(c, "campo", "Número de documento"), value="1001"),
            lambda c: _dec(action="click", index=_n(c, "botón", "Consultar")),
            lambda c: _dec(action="arrived"))
        steps, note, _, _ = _drive_indexado(p, modelo, params={"documento": "1001"})
        b.close()
    assert note == "arrived"
    receta = Recipe("iframe_indexado", start_url=sitio.url("iframe"), params=["documento"])
    receta.goto().wait("domcontentloaded")
    receta.steps.extend(steps)
    receta.wait(".estado")
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev")
    res = Talos(config=cfg, capture_evidence=False).run_recipe(receta, query="1002", params={"documento": "1002"})
    assert not [e for e in (res.error or "").splitlines() if "fill" in e or "click" in e], res.error


def test_explore_indexado_punta_a_punta_con_respuesta(sitio, tmp_path):
    from talos.config import Config, Headless
    modelo = Guion(
        lambda c: _dec(action="fill", index=_n(c, "campo", "Número de documento"), value="1001"),
        lambda c: _dec(action="click", index=_n(c, "botón", "Consultar")),
        lambda c: _dec(action="arrived", answer="VIGENTE res. 4417", quote="Estado: VIGENTE res. 4417"),
        lambda c: IndexedFields(fields=[]))
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    r = explore("Consulta el documento {documento} y dame su estado", sitio.url("iframe"), modelo, config=cfg,
                params={"documento": "1001"}, observation="indexed")
    assert r.answer == "VIGENTE res. 4417" and r.answer_quote == "Estado: VIGENTE res. 4417"
    assert [s.frame for s in r.recipe.steps if s.action in (FILL, CLICK)] == ["#marco", "#marco"]
    assert modelo.llamadas[-1]["schema"] is IndexedFields
    assert "VIGENTE res. 4417" in modelo.llamadas[-1]["content"] and "(en un iframe)" in modelo.llamadas[-1]["content"]


def _modelo_ficha(campos):
    return Guion(
        lambda c: _dec(action="fill", index=_n(c, "campo", "Número de documento"), value="1001"),
        lambda c: _dec(action="click", index=_n(c, "botón", "Consultar")),
        lambda c: _dec(action="arrived"),
        campos)


def _n_texto(content: str, texto: str) -> int:
    for m in re.finditer(r"^\[(\d+)\] «(.+?)»", content, re.M):
        if m.group(2) == texto:
            return int(m.group(1))
    raise AssertionError(texto)


def test_campos_por_indice_el_modelo_dice_n_y_talos_deriva_un_selector_anclado(sitio, tmp_path):
    from talos.config import Config, Headless
    pedido = {}

    def campos(c):
        pedido["content"] = c
        return IndexedFields(fields=[IndexedField(name="valor_comercial", description="Valor comercial vigente",
                                                  index=_n_texto(c, "$ 412.900.000"))])
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    r = explore("Consulta el predio del documento {documento} y dame el valor comercial vigente", sitio.url("ficha"),
                _modelo_ficha(campos), config=cfg, params={"documento": "1001"}, observation="indexed")
    f = r.recipe.fields[0]
    assert f.selector == 'dt:text-is("Valor comercial") + dd'           # anclado a la etiqueta, sin que el modelo escriba CSS
    assert "junto a «Valor comercial»" in f.description
    assert r.ok is True                                                   # el selector verificado casa en vivo
    assert "ELEMENTOS CON TEXTO" in pedido["content"] and "bajo «Consulta»" in pedido["content"]


def test_el_ancla_es_el_texto_exacto_y_aguanta_las_filas_en_otro_orden(sitio, tmp_path):
    """«Valor comercial» y «Valor comercial anterior»: con ``:has-text`` (subcadena) el ancla casaba con las dos y, con
    las filas invertidas (variante ``estructura``), la receta daba el valor ANTERIOR. Con el texto exacto da el vigente."""
    import re as _re
    from portales_agente import REGISTROS
    from talos import Talos
    from talos.config import Config, Headless
    from talos.recipe import Recipe

    def campos(c):
        return IndexedFields(fields=[IndexedField(name="valor_comercial", description="Valor comercial vigente",
                                                  index=_n_texto(c, "$ 412.900.000"))])
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    r = explore("Consulta el predio del documento {documento} y dame el valor comercial vigente", sitio.url("ficha"),
                _modelo_ficha(campos), config=cfg, params={"documento": "1001"}, observation="indexed")
    otra = Recipe.from_json(_re.sub(r"/base/", "/estructura/", r.recipe.to_json()))
    res = Talos(config=cfg, capture_evidence=False).run_recipe(otra, query="1002", params={"documento": "1002"})
    assert res.data.get("valor_comercial") == f"$ {REGISTROS['1002']['vcom']}", (res.data, res.error)


def test_campo_dentro_de_un_iframe_sale_con_frame_y_el_runner_lo_lee(sitio, tmp_path):
    """El dato vive en un iframe: el campo por índice sale con ``Field.frame`` y un selector verificado DENTRO del
    iframe, y la receta emitida lo lee con el runner para OTRA consulta (antes el campo quedaba sin selector)."""
    from talos import Talos
    from talos.config import Config, Headless

    def campos(c):
        return IndexedFields(fields=[IndexedField(name="estado", description="Estado del documento",
                                                  index=_n_texto(c, "VIGENTE res. 4417"))])
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    r = explore("Consulta el documento {documento} y dame su estado", sitio.url("iframe"), _modelo_ficha(campos),
                config=cfg, params={"documento": "1001"}, observation="indexed")
    f = r.recipe.fields[0]
    assert f.frame == "#marco" and f.selector and r.ok is True
    res = Talos(config=cfg, capture_evidence=False).run_recipe(r.recipe, query="1002", params={"documento": "1002"})
    assert res.data.get("estado") == "SUSPENDIDO res. 5230", (res.data, res.error)


def test_sin_observation_explore_usa_la_del_config_indexed_por_defecto_y_classic_la_apaga(sitio, tmp_path):
    """Decisión del dueño (2026-10-23): ``indexed`` por defecto; ``Config(explore_observation="classic")`` vuelve a la de
    antes y un ``observation=`` explícito manda sobre el ``Config``."""
    from talos.agent import AgentDecision, IndexedDecision
    from talos.config import Config, Headless

    def cfg(**kw):
        return Config(headless=Headless.NEW, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", **kw)

    def esquemas(config, **kw):
        m = Guion(lambda c: AgentDecision(thought="t", action="give_up"), lambda c: ProposedFields(fields=[]))
        explore("obj {documento}", sitio.url("ficha"), m, config=config, params={"documento": "1001"}, **kw)
        return m.llamadas[0]["schema"], "[1]" in m.llamadas[0]["content"]

    assert Config().explore_observation == "indexed"
    assert esquemas(cfg()) == (IndexedDecision, True)                       # controles por número
    assert esquemas(cfg(explore_observation="classic")) == (AgentDecision, False)
    assert esquemas(cfg(explore_observation="classic"), observation="indexed") == (IndexedDecision, True)
    assert esquemas(cfg(), observation="classic") == (AgentDecision, False)
    with pytest.raises(ValueError, match="explore_observation"):
        Config(explore_observation="vision")


def test_los_modos_de_ablacion_cambian_solo_lo_que_dicen(sitio, tmp_path):
    """indexed_ctx: contexto sin campos por índice (fase clásica); indexed_basic: ni contexto ni campos por índice."""
    from talos.config import Config, Headless
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    visto = {}
    for modo in ("indexed_ctx", "indexed_basic"):
        m = _modelo_ficha(lambda c: ProposedFields(fields=[]))
        explore("obj {documento}", sitio.url("ficha"), m, config=cfg, params={"documento": "1001"}, observation=modo)
        visto[modo] = ("bajo «Consulta»" in m.llamadas[0]["content"], m.llamadas[-1]["schema"] is ProposedFields)
    assert visto == {"indexed_ctx": (True, True), "indexed_basic": (False, True)}
