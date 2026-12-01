"""Complemento de cobertura de ``ladder`` y ``healing``: ramas de éxito barato (sin modelo), pares clave-valor que
no casan y defensas en profundidad. Reusa los dobles de ``test_cobertura_ladder``."""
from __future__ import annotations

from _fakes import FakeLocator, ScriptedModel
from test_cobertura_ladder import PageEval, SemPage, VisionModel, _ch, _els, _patch_inspect

from talos import healing as H
from talos import ladder as ld
from talos.recipe import Field


def test_heal_fill_y_click_no_consultan_al_modelo_si_el_localizador_semantico_basta(monkeypatch):
    monkeypatch.setattr(H.L, "smart_fill", lambda page, d, v: True)
    monkeypatch.setattr(H.L, "smart_click", lambda page, d: True)

    class _NoDebeLlamarse:
        def extract(self, *a, **k):
            raise AssertionError("el modelo cuesta: no se consulta si ya se resolvió")

    assert H.heal_fill(SemPage(), "Cédula", "1", _NoDebeLlamarse()) is True
    assert H.heal_click(SemPage(), "Consultar", _NoDebeLlamarse()) is True


def test_resolve_selector_semantico_unico_y_visible_es_barato_y_no_usa_modelo():
    pg = SemPage(dom={"#cedula": [{"visible": True, "eval": "#cedula"}]})
    pg.get_by_label = lambda *a, **k: FakeLocator(pg, "lbl", [{"visible": True, "eval": "#cedula"}])

    class _NoDebeLlamarse:
        def extract(self, *a, **k):
            raise AssertionError("no debe pagarse LLM")

    r = H.resolve_selector(pg, "Cédula", model=_NoDebeLlamarse())
    assert r is not None and r.selector == "#cedula" and r.source == "semantic"


def test_resolve_selector_eleccion_cuyo_selector_no_es_visible_cae_al_respaldo(monkeypatch):
    _patch_inspect(monkeypatch)
    # el modelo ELIGE '#btn' pero en el sondeo final ya no hay nodo: no se acepta, y el respaldo redactado tampoco casa
    pg = SemPage(dom={}, eval_value=_els())
    real = pg.locator
    visto = {"n": 0}

    def loc(sel):
        if sel == "#btn":
            visto["n"] += 1
            if visto["n"] == 1:                                  # 1er sondeo (validación en _choose_element): existe
                return FakeLocator(pg, sel, [{"visible": True}])
            return FakeLocator(pg, sel, [])                        # 2º sondeo (resolve_selector): ya no
        return real(sel)

    pg.locator = loc
    redactado = H.HealedLocator(razon="r", selector="#nada", confianza=0.9)
    assert H.resolve_selector(pg, "Consultar", "botón", ScriptedModel([_ch(), redactado])) is None


def test_kv_con_pares_que_no_casan_deja_el_campo_en_none_sin_inventar():
    pg = PageEval(dom={}, handlers={"querySelectorAll('tr')": [["Cédula", "123"]]})
    vals, sels, prov = ld.extract_fields(pg, [Field(name="Estado")])
    assert vals == {"Estado": None} and sels == {} and prov == {}      # hay pares, pero ninguno es «Estado»


def test_extract_fields_si_vision_read_revienta_se_salta_el_campo_y_no_gasta_presupuesto(monkeypatch):
    # vision_read ya se blinda por dentro; el try de la escalera es defensa en profundidad (si alguien lo cambia)
    llamadas = []

    def _vr(page, prompt, model):
        llamadas.append(prompt)
        if prompt == "f0":
            raise RuntimeError("explotó")
        return "ok-" + prompt

    monkeypatch.setattr(ld, "vision_read", _vr)
    pg = PageEval(dom={}, eval_value="")
    vals, _, prov = ld.extract_fields(pg, [Field(name=f"f{i}") for i in range(5)], VisionModel(lambda p: p))
    assert vals["f0"] is None and "f0" not in prov
    assert [vals[f"f{i}"] for i in (1, 2, 3)] == ["ok-f1", "ok-f2", "ok-f3"]
    assert vals["f4"] is None and llamadas == ["f0", "f1", "f2", "f3"]   # f0 no gastó presupuesto; el tope sigue en 3
