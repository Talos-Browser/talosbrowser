"""Escenario «la documentación contra el código»: lo que docs/GUIA.md, docs/opciones.md y la guía de Docker
prometen y el código no cumplía."""
from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from talos.config import Config

RAIZ = Path(__file__).resolve().parent.parent


def test_el_numero_de_opciones_de_config_de_la_doc_es_el_del_codigo():
    n = len([f for f in dataclasses.fields(Config) if not f.name.startswith("_")])
    for ruta in ("docs/GUIA.md", "docs/opciones.md"):
        txt = (RAIZ / ruta).read_text(encoding="utf-8")
        dichos = {int(m) for m in re.findall(r"\b(\d+) (?:opciones de `Config`|opciones, una por una|campos\))", txt)}
        assert dichos, f"{ruta}: ya no dice cuántas opciones tiene Config"
        assert dichos == {n}, f"{ruta} dice {sorted(dichos)} y Config tiene {n}"


def _receta_en(tmp_path: Path) -> Path:
    from talos.recipe import Recipe
    ruta = tmp_path / "r.json"
    Recipe("demo", start_url="http://127.0.0.1:9/").save(ruta)
    return ruta


def _talos_falso(monkeypatch, recipe_cls):
    import talos.talos as T
    res = SimpleNamespace(ok=True, error=None, data={"estado": "ok"}, meta={}, updated_recipe=recipe_cls("demo", start_url="http://127.0.0.1:9/"))
    monkeypatch.setattr(T.Talos, "run_recipe", lambda self, *a, **k: res)


def test_run_save_en_carpeta_de_solo_lectura_no_pierde_el_dato(tmp_path, monkeypatch, capsys):
    from talos import cli
    from talos.recipe import Recipe
    ruta = _receta_en(tmp_path)
    _talos_falso(monkeypatch, Recipe)

    def sin_permiso(self, path):
        raise PermissionError("carpeta de solo lectura")
    monkeypatch.setattr(Recipe, "save", sin_permiso)
    with pytest.raises(SystemExit) as e:
        cli.main(["run", str(ruta), "--save", "--storage-dir", str(tmp_path / "p")])
    out = capsys.readouterr()
    assert e.value.code == 1                                   # lo pedido (guardar) no se hizo: no es un éxito mudo
    assert json.loads(out.out)["data"] == {"estado": "ok"}     # pero el dato que ya se obtuvo se imprime
    assert "No se guardó" in out.err and "PermissionError" in out.err


def test_run_save_en_carpeta_escribible_sigue_igual(tmp_path, monkeypatch, capsys):
    from talos import cli
    from talos.recipe import Recipe
    ruta = _receta_en(tmp_path)
    _talos_falso(monkeypatch, Recipe)
    guardadas = []
    monkeypatch.setattr(Recipe, "save", lambda self, path: guardadas.append(str(path)))
    cli.main(["run", str(ruta), "--save", "--storage-dir", str(tmp_path / "p")])        # sin SystemExit
    out = capsys.readouterr()
    assert guardadas == [str(ruta)]
    assert json.loads(out.out)["ok"] is True and out.err == ""
