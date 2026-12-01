"""Una identidad que se llama como una carpeta interna de ``storage_dir`` no la usa como perfil.

Antes: la identidad ``.talos_accounts`` abría como perfil la carpeta de los almacenes de TODAS las cuentas, y
``export_profile(".talos_accounts")`` los empaquetaba (lo de una cuenta llegaba a otra). Lo mismo con ``http_cache``,
``resource_cache`` y ``.talos_learned``. En Windows, «foo.» abría la carpeta de «foo» (Windows quita el punto final) y
la segunda corrida fallaba por carpeta confundida. Ahora esos nombres van al stem hasheado, como una identidad con
separadores; los nombres normales siguen igual."""
from __future__ import annotations

import os
import zipfile

import pytest

from talos.browser import profile_path


@pytest.mark.parametrize("nombre", [".talos_accounts", ".talos_learned", ".talos_names", "http_cache", "resource_cache",
                                    ".TALOS_ACCOUNTS", "HTTP_CACHE", ".talos_names.lock"])
def test_nombre_de_carpeta_interna_va_al_stem_hasheado(tmp_path, nombre):
    d = profile_path(tmp_path, nombre)
    assert d.parent == tmp_path.resolve() and d.name.startswith("id_") and d.name != nombre


@pytest.mark.parametrize("nombre", ["ana", "base#w1", "a.b", "talos", "http_cache2", "mi.talos", "default", "_talos"])
def test_nombres_normales_siguen_igual(tmp_path, nombre):
    assert profile_path(tmp_path, nombre).name == nombre


@pytest.mark.skipif(os.name != "nt", reason="Windows quita el punto final; en POSIX «foo.» es su propia carpeta")
def test_identidad_con_punto_final_no_abre_la_carpeta_de_otra_en_windows(tmp_path):
    a = profile_path(tmp_path, "foo")
    a.mkdir(parents=True)
    b = profile_path(tmp_path, "foo.")
    b.mkdir(parents=True)
    assert b != a and b.name.startswith("id_")
    assert profile_path(tmp_path, "foo.") == b                 # estable: la segunda corrida vuelve a la misma


def test_export_profile_de_talos_accounts_no_empaqueta_las_demas_cuentas(tmp_path):
    from talos.session import export_profile
    st = tmp_path / "st"
    almacen = st / ".talos_accounts" / "cuentaB"
    almacen.mkdir(parents=True)
    (almacen / ".talos_account").write_bytes(b"almacen-sintetico-de-cuentaB")
    try:
        z = export_profile(st, ".talos_accounts", tmp_path / "x.zip")
    except (FileNotFoundError, ValueError, OSError):
        return                                              # no hay perfil con ese nombre: nada que exportar
    with zipfile.ZipFile(z) as zf:
        assert not any("cuentaB" in n or n.endswith(".talos_account") for n in zf.namelist())
