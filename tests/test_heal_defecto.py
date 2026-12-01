"""Defecto ``heal_fingerprint=True``: la receta aprende la huella en TODA corrida, así
que guardarla no puede romper nada: el runner nunca escribe la receta, ``Recipe.save`` es atómico, la huella no mueve el
hash estructural y el texto visible puede guardarse como hashes (``heal_fingerprint_text``)."""
from __future__ import annotations

import json
import threading
import types

import pytest
from playwright.sync_api import sync_playwright

from talos import structfp
from talos.config import Config
from talos.recipe import Recipe
from talos.runner import RecipeRunner

PAGINA = """<body><a id="cta" href="#" class="menu">Cuenta 4471</a>
<form><label for="ced">Número de documento</label><input id="ced" name="documento"></form></body>"""
CAMBIADA = """<body><a id="zz" href="#" class="menu">Cuenta 9902</a>
<form><label for="n9">Identificación</label><input id="n9" name="documento"></form></body>"""


@pytest.fixture(scope="module")
def pw_page():
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        yield pg
        br.close()


def _runner(**cfg):
    return RecipeRunner(types.SimpleNamespace(model=None, config=Config(**cfg)))


def _act(rr, page, recipe):
    rr._act(page, recipe, 0, recipe.steps[0], {"v": "x"}, {"selector_sources": {}})


def test_defectos_del_dueno():
    c = Config()
    assert c.heal_fingerprint is True and c.heal_fingerprint_text == "plain" and c.resource_cache_mode == "auto"
    assert Config(heal_fingerprint=False).heal_fingerprint is False
    with pytest.raises(ValueError, match="heal_fingerprint_text"):
        Config(heal_fingerprint_text="x")


def test_el_runner_no_escribe_la_receta_en_disco(pw_page, tmp_path):
    """Receta cargada de una carpeta (p. ej. montada ``:ro``): correr aprende la huella en MEMORIA y no toca el disco."""
    ruta = tmp_path / "r.json"
    Recipe("t").fill("Número de documento", "{v}").save(ruta)
    antes, listado = ruta.read_bytes(), sorted(p.name for p in tmp_path.iterdir())
    r = Recipe.load(ruta)
    pw_page.set_content(PAGINA)
    _act(_runner(), pw_page, r)
    assert r.steps[0].fingerprint                                       # aprendida en memoria (defecto encendido)
    assert ruta.read_bytes() == antes and sorted(p.name for p in tmp_path.iterdir()) == listado


def test_guardar_la_huella_no_cambia_el_hash_estructural(pw_page):
    pw_page.set_content(PAGINA)
    r = Recipe("t").fill("Número de documento", "{v}")
    h = r.structural_hash()
    _act(_runner(), pw_page, r)
    assert r.steps[0].fingerprint and r.structural_hash() == h


def test_save_es_atomico_y_un_fallo_deja_la_receta_anterior_sin_temporales(tmp_path, monkeypatch):
    ruta = tmp_path / "r.json"
    Recipe("vieja").save(ruta)
    antes = ruta.read_bytes()

    def falla(*a, **k):
        raise PermissionError("solo lectura")
    monkeypatch.setattr("talos.recipe.os.replace", falla)
    monkeypatch.setattr("talos.recipe._REPLACE_WAIT_S", 0)       # el reintento de Windows vive en _atomico.reemplazar
    with pytest.raises(PermissionError):
        Recipe("nueva").save(ruta)
    monkeypatch.undo()
    assert ruta.read_bytes() == antes and [p.name for p in tmp_path.iterdir()] == ["r.json"]


def test_save_con_escritores_simultaneos_deja_un_json_completo(tmp_path):
    ruta = tmp_path / "r.json"
    errores = []

    def escribe(n):
        try:
            for k in range(25):
                Recipe(f"w{n}-{k}").save(ruta)
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)
    hilos = [threading.Thread(target=escribe, args=(n,)) for n in range(6)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert not errores
    assert Recipe.load(ruta).name.startswith("w") and [p.name for p in tmp_path.iterdir()] == ["r.json"]


@pytest.mark.parametrize("modo", ["hashed", "none"])
def test_el_texto_no_queda_legible_en_la_huella(pw_page, modo):
    pw_page.set_content(PAGINA)
    fp = structfp.element_fingerprint(pw_page.locator("#cta"), pw_page, text=modo)
    blob = json.dumps(fp, ensure_ascii=False)
    assert "4471" not in blob and "Cuenta" not in blob and "txt" not in fp
    assert ("txth" in fp) == (modo == "hashed") and fp.get("notxt") is (True if modo == "none" else None)


def test_plain_guarda_el_texto_como_siempre(pw_page):
    pw_page.set_content(PAGINA)
    assert structfp.element_fingerprint(pw_page.locator("#cta"), pw_page)["txt"] == "Cuenta 4471"


@pytest.mark.parametrize("modo", ["hashed", "none"])
def test_la_huella_sin_texto_legible_sigue_hallando_el_elemento(pw_page, modo):
    """Mismo enlace con otro número de cuenta y otro id: por clases, ancestros, rol y (hashed) la palabra «cuenta»."""
    pw_page.set_content(PAGINA)
    r = Recipe("t").add_step("click", target="Cuenta 4471")
    rr = _runner(heal_fingerprint_text=modo)
    _act(rr, pw_page, r)
    assert r.steps[0].fingerprint and "4471" not in json.dumps(r.steps[0].fingerprint)
    pw_page.set_content(CAMBIADA)
    meta = {"selector_sources": {}}
    rr._act(pw_page, r, 0, r.steps[0], {"v": "x"}, meta)
    assert meta["selector_sources"][0] == "fingerprint", (meta, r.steps[0].fingerprint)
    assert pw_page.locator("#zz").count() == 1


def test_jaccard_de_palabras_hasheadas():
    fp = {"tag": "a", "role": "link", "txth": sorted({structfp._wh(w) for w in ["cuenta", "principal"]})}
    c_igual = {"tag": "a", "role": "link", "txt": "Principal cuenta", "vis": True}
    c_otro = {"tag": "a", "role": "link", "txt": "Salir", "vis": True}
    assert structfp.score(fp, c_igual) > structfp.score(fp, c_otro)
