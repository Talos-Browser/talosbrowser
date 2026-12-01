"""Contenido del wheel: lleva ``py.typed`` (PEP 561) y no lleva los pesos que el detector descarga junto al paquete."""
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def entradas_del_wheel(tmp_path_factory):
    pytest.importorskip("hatchling")          # sin hatchling no hay forma de construir sin red
    # Un peso descargado en tiempo de ejecución (objectdet._weights_dir) se siembra para que la prueba discrimine
    # también en un checkout limpio; el nombre lleva el pid porque varios entornos corren sobre el mismo repo.
    pesos = RAIZ / "talos" / "captcha" / "_weights"
    creada = not pesos.exists()
    pesos.mkdir(exist_ok=True)
    sembrado = pesos / f"_empaquetado_{os.getpid()}.onnx"
    sembrado.write_bytes(b"\0" * 64)
    d = tmp_path_factory.mktemp("whl")
    try:
        # Se construye con el backend directamente (no hace falta pip, que los venv de uv no traen).
        r = subprocess.run([sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(d)],
                           cwd=RAIZ, capture_output=True, text=True, timeout=300)
    finally:
        sembrado.unlink(missing_ok=True)
        if creada:
            try:
                pesos.rmdir()
            except OSError:
                pass                          # otro entorno dejó algo dentro mientras tanto
    assert r.returncode == 0, (r.stdout + r.stderr)[-500:]
    return zipfile.ZipFile(next(d.glob("*.whl"))).namelist()


def test_py_typed_existe_en_el_paquete():
    assert (RAIZ / "talos" / "py.typed").is_file()


def test_el_wheel_incluye_py_typed(entradas_del_wheel):
    assert "talos/py.typed" in entradas_del_wheel


_DATOS = {"talos/py.typed", "talos/data/public_suffix_list.dat"}


def test_el_wheel_no_lleva_pesos_descargados(entradas_del_wheel):
    assert not [n for n in entradas_del_wheel if "/_weights/" in n]
    fuera = [n for n in entradas_del_wheel
             if ".dist-info/" not in n and not n.endswith(".py") and n not in _DATOS]
    assert fuera == []                        # solo código y _DATOS: el JS va embebido en los .py


def test_el_wheel_lleva_la_lista_de_sufijos_y_su_aviso(entradas_del_wheel):
    """Sin la lista, ``talos.psl`` cae a la heurística (con un aviso): el wheel la debe llevar, con el NOTICE que la
    atribuye (MPL-2.0, sin modificar)."""
    assert "talos/data/public_suffix_list.dat" in entradas_del_wheel
    assert any(n.endswith(".dist-info/licenses/NOTICE") for n in entradas_del_wheel)
