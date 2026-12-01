"""Tests de sesión: export/import de perfil (roundtrip, sin navegador)."""
import zipfile

import pytest

from talos.session import export_profile, import_profile


def test_export_import_roundtrip(tmp_path):
    storage = tmp_path / "profiles"
    prof = storage / "mi_id"
    (prof / "Default").mkdir(parents=True)
    (prof / "Default" / "Cookies").write_text("cookie-data")
    (prof / "SingletonLock").write_text("lock")                       # volátil → NO se exporta
    (prof / "Default" / "Cache").mkdir()
    (prof / "Default" / "Cache" / "x").write_text("cache")            # caché → NO se exporta

    zip_path = tmp_path / "mi_id.zip"
    export_profile(storage, "mi_id", zip_path)
    names = zipfile.ZipFile(zip_path).namelist()
    assert "Default/Cookies" in names
    assert not any("SingletonLock" in n for n in names)               # lock excluido
    assert not any("Cache" in n for n in names)                       # caché excluida

    storage2 = tmp_path / "prod"                                      # importar a OTRO entorno
    import_profile(storage2, "mi_id", zip_path)
    assert (storage2 / "mi_id" / "Default" / "Cookies").read_text() == "cookie-data"


@pytest.mark.parametrize("carpeta", ["TalosResourceCache", "Default/DawnGraphiteCache", "Default/DawnWebGPUCache",
                                     "Default/GPUPersistentCache"])
def test_export_excluye_las_otras_caches(tmp_path, carpeta):
    # La caché inyectada por identidad (``resource_cache_scope="identity"``) y las de GPU son descartables como
    # ``Cache``: no viajan en el zip del perfil.
    prof = tmp_path / "p" / "id"
    (prof / "Default").mkdir(parents=True)
    (prof / "Default" / "Cookies").write_text("x")
    (prof / carpeta).mkdir(parents=True)
    (prof / carpeta / "indice.sqlite").write_text("cache")
    z = tmp_path / "id.zip"
    export_profile(tmp_path / "p", "id", z)
    names = zipfile.ZipFile(z).namelist()
    assert "Default/Cookies" in names
    assert not any(carpeta.split("/")[-1] in n for n in names)


def test_import_no_overwrite(tmp_path):
    storage = tmp_path / "p"
    (storage / "id" / "Default").mkdir(parents=True)
    (storage / "id" / "Default" / "Cookies").write_text("x")
    z = tmp_path / "id.zip"
    export_profile(storage, "id", z)
    with pytest.raises(FileExistsError):
        import_profile(storage, "id", z)                             # ya existe → sin overwrite falla
    import_profile(storage, "id", z, overwrite=True)                 # con overwrite ok


def test_export_missing_profile(tmp_path):
    with pytest.raises(FileNotFoundError):
        export_profile(tmp_path, "no-existe", tmp_path / "x.zip")
