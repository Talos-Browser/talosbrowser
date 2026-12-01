"""Portabilidad: lo que `pyproject` promete (Python 3.10+, Linux) y que no depende del SO donde se desarrolla."""
import os
import zipfile
from pathlib import Path

import pytest

from talos.captcha import objectdet


def test_pesos_en_la_carpeta_del_paquete_si_se_puede_escribir(monkeypatch):
    monkeypatch.delenv("TALOS_WEIGHTS_DIR", raising=False)
    assert objectdet._weights_dir() == Path(objectdet.__file__).resolve().parent / "_weights"


def test_pesos_van_a_la_cache_del_usuario_si_el_paquete_es_de_solo_lectura(monkeypatch, tmp_path):
    monkeypatch.delenv("TALOS_WEIGHTS_DIR", raising=False)
    monkeypatch.setattr(objectdet, "__file__", str(tmp_path / "pkg" / "objectdet.py"))   # sin _weights junto
    monkeypatch.setattr(objectdet.os, "access", lambda *a, **k: False)                  # site-packages de solo lectura
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert objectdet._weights_dir() == tmp_path / "cache" / "talosbrowser" / "weights"


def test_pesos_dir_forzada_por_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("TALOS_WEIGHTS_DIR", str(tmp_path / "w"))
    assert objectdet._weights_dir() == tmp_path / "w"


@pytest.mark.parametrize("nombre", ["..\\fuera.txt", "C:/abs.txt", "c:rel.txt"])
def test_import_profile_rechaza_rutas_de_otro_so_en_cualquier_so(tmp_path, nombre):
    from talos.session import import_profile
    zin = tmp_path / "mal.zip"
    with zipfile.ZipFile(zin, "w") as z:
        z.writestr(nombre, b"x")
    with pytest.raises(ValueError, match="traversal"):
        import_profile(tmp_path / "perfiles", "id1", zin)
    assert not os.path.exists(tmp_path / "perfiles" / "id1" / nombre)
