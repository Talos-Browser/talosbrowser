"""El clon del perfil de un worker no falla con un ``storage_dir`` largo (Windows sin ``LongPathsEnabled``).

El temporal ``<id>.tmp-<pid>`` es más largo que el destino: una carpeta del perfil que cabe en 248 caracteres bajo
``default`` deja de caber bajo ``default#w1.tmp-<pid>`` y ``copytree`` daba ``WinError 206``.
"""
import os

import pytest

import talos.concurrent as C


def _arbol(tmp_path, largo_dir=None):
    """Un perfil base cuya carpeta más honda mide ``largo_dir`` caracteres (ruta absoluta; None = corta)."""
    storage = tmp_path / "s"
    hondo = storage / "default" / "Default" / "Local Storage"
    falta = 12 if largo_dir is None else largo_dir - len(str(hondo.resolve())) - 1
    assert falta > 10, "tmp_path demasiado largo para el montaje"
    hondo = hondo / ("x" * falta)
    hondo.mkdir(parents=True)
    (hondo / "a.ldb").write_bytes(b"sesion")
    (storage / "default" / "GPUPersistentCache" / "DawnGraphiteCache").mkdir(parents=True)
    (storage / "default" / "GPUPersistentCache" / "DawnGraphiteCache" / "cache.db").write_bytes(b"gpu")
    return storage, hondo


@pytest.mark.skipif(os.name != "nt", reason="el límite de 260 caracteres es de Windows")
def test_clon_con_ruta_larga_no_falla(tmp_path):
    storage, hondo = _arbol(tmp_path, 238)            # cabe bajo default (238) y bajo default#w1 (241), no en el tmp
    C._seed_worker_profile(storage, "default", "default#w1")
    clon = storage / "default#w1" / hondo.relative_to(storage / "default")
    assert (clon / "a.ldb").read_bytes() == b"sesion"
    assert not list(storage.glob("*.tmp-*"))


def test_el_clon_no_lleva_las_caches_de_gpu(tmp_path):
    storage, _ = _arbol(tmp_path)
    C._seed_worker_profile(storage, "default", "default#w1")
    assert not (storage / "default#w1" / "GPUPersistentCache").exists()
    assert (storage / "default#w1" / "Default" / "Local Storage").is_dir()


def test_ruta_extendida(tmp_path):
    s = C._ruta_extendida(tmp_path)
    if os.name == "nt":
        assert s.startswith("\\\\?\\") and s.endswith(str(tmp_path.resolve())[2:])
        assert C._ruta_extendida(type(tmp_path)(s)) == s                  # idempotente
    else:
        assert s == str(tmp_path.resolve())
