"""Observación del agente (``explore(rich_observation=...)``): el inspector clásico solo lista los controles dentro de un
``<form>`` y no las opciones de un ``<select>``; un asistente o una SPA sin ``<form>`` quedaban ciegos (hallado con
``bench/agente_receta.py``). Apagado, el prompt es el de siempre. Chromium real y portal sintético local."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))

from portales_agente import servir  # noqa: E402

from talos.agent import _observe, _observe_controls, _observe_html  # noqa: E402


@pytest.fixture(scope="module")
def pagina():
    with servir() as sitio, sync_playwright() as pw:
        b = pw.chromium.launch()
        p = b.new_page()
        p.goto(sitio.url("asistente"))
        yield p
        b.close()


def test_apagado_no_ve_el_select_ni_los_controles_fuera_de_form(pagina):
    obs = _observe(pagina)
    assert "CONTROLES VISIBLES" not in obs
    assert "Estado de cuenta" not in obs.split("CONTENIDO:")[0]          # la estructura clásica no lista las opciones


def test_rica_lista_el_select_con_sus_opciones_y_omite_lo_oculto(pagina):
    obs = _observe(pagina, rich=True)
    assert "CONTROLES VISIBLES" in obs
    controles = obs.split("CONTROLES VISIBLES: ")[1].split("\n")[0]
    assert "Estado de cuenta" in controles and "Paz y salvo" in controles          # opciones del <select>
    assert "Continuar" in controles
    assert '"id": "doc"' not in controles                                          # el paso 2 está oculto


def test_html_simplificado_sin_scripts_y_con_ids(pagina):
    html = _observe_html(pagina)
    assert 'id="tipo"' in html and "<script" not in html and "function ir" not in html
    assert "onclick" not in html                                                   # atributos fuera de la lista blanca
    assert len(_observe_html(pagina, 200)) <= 200


def test_observacion_nunca_lanza_con_una_pagina_rota():
    class Rota:
        url = "x"

        def evaluate(self, *a, **k):
            raise RuntimeError("sin pagina")

    assert _observe_controls(Rota()) == "" and _observe_html(Rota()) == ""
    assert "URL: x" in _observe(Rota(), rich=True)
