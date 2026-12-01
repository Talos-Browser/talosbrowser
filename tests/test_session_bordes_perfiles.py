"""Auditoría de ``talos/session.py`` (export/import de perfiles): bordes que las pruebas de antes no cubrían."""
from __future__ import annotations

import os
import zipfile

import pytest

from talos.session import import_profile


def _zip(path, entradas: dict) -> None:
    with zipfile.ZipFile(path, "w") as z:
        for nombre, datos in entradas.items():
            z.writestr(nombre, datos)


@pytest.mark.skipif(os.name == "nt", reason="los bits de modo solo dicen algo en POSIX")
def test_import_en_claro_deja_los_archivos_0600(tmp_path):
    """Un perfil en claro importado (``.talos_session`` sin clave, la base ``Cookies`` de Chromium) quedaba con el
    modo del umask (0644): cualquier usuario del equipo leía la sesión. Ahora 0600, como los escribe Talos."""
    z = tmp_path / "p.zip"
    _zip(z, {".talos_session": b"TSC1P{}", "Default/Cookies": b"sqlite", "Local State": b"{}"})
    os.umask(0o022)
    dest = import_profile(tmp_path / "st", "cuenta_a", z)
    for rel in (".talos_session", "Default/Cookies", "Local State"):
        assert (dest / rel).stat().st_mode & 0o777 == 0o600, rel


@pytest.mark.skipif(os.name == "nt", reason="los bits de modo solo dicen algo en POSIX")
def test_import_overwrite_corrige_el_modo_de_lo_que_ya_estaba(tmp_path):
    z = tmp_path / "p.zip"
    _zip(z, {".talos_session": b"TSC1P{}"})
    prof = tmp_path / "st" / "cuenta_a"
    prof.mkdir(parents=True)
    (prof / ".talos_session").write_bytes(b"viejo")
    os.chmod(prof / ".talos_session", 0o644)
    import_profile(tmp_path / "st", "cuenta_a", z, overwrite=True)
    assert (prof / ".talos_session").read_bytes() == b"TSC1P{}"
    assert (prof / ".talos_session").stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name == "nt", reason="los bits de modo solo dicen algo en POSIX")
@pytest.mark.parametrize("sellado", [False, True])
def test_export_deja_el_zip_0600(tmp_path, sellado):
    """El zip lleva la base ``Cookies`` y, con ``include_session``, la sesión: salía con el umask (0644) y otro
    usuario del equipo lo leía. Ahora 0600, también si el zip ya existía con 0644."""
    from talos.session import export_profile
    prof = tmp_path / "st" / "cuenta_a"
    prof.mkdir(parents=True)
    (prof / (".talos_profile" if sellado else "Cookies")).write_bytes(b"datos")
    destino = tmp_path / "o.zip"
    destino.write_bytes(b"viejo")
    os.chmod(destino, 0o644)
    os.umask(0o022)
    z = export_profile(tmp_path / "st", "cuenta_a", destino)
    assert z.stat().st_mode & 0o777 == 0o600
    with zipfile.ZipFile(z) as zz:                         # caso bueno: el zip se lee igual que antes
        assert (".talos_profile" if sellado else "Cookies") in zz.namelist()


def test_import_en_claro_sigue_escribiendo_el_contenido(tmp_path):
    """En cualquier SO: el contenido y las subcarpetas llegan igual que antes."""
    z = tmp_path / "p.zip"
    _zip(z, {"Default/Local Storage/leveldb/000003.log": b"x" * 5000, "Local State": b"{}"})
    dest = import_profile(tmp_path / "st", "cuenta_a", z)
    assert (dest / "Default" / "Local Storage" / "leveldb" / "000003.log").read_bytes() == b"x" * 5000
    assert (dest / "Local State").read_bytes() == b"{}"


# ---- la carpeta del perfil: la misma que abre el navegador ----------------------------------------------------
def test_import_con_identidad_que_sube_no_escribe_fuera_de_storage_dir(tmp_path):
    """``identity`` es dato: ``import_profile(storage, "../fuera", zip)`` escribía en ``<tmp>/fuera``, fuera de
    ``storage_dir``. Ahora va a la carpeta saneada de ``talos.browser.profile_path`` (la que abriría el navegador)."""
    from talos.browser import profile_path
    z = tmp_path / "p.zip"
    _zip(z, {"Local State": b"{}"})
    st = tmp_path / "st"
    for ident in ("../fuera", "a/../../fuera2", str(tmp_path / "absoluta")):
        dest = import_profile(st, ident, z)
        assert dest.parent == st and dest.name == profile_path(st, ident).name
        assert (dest / "Local State").read_bytes() == b"{}"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["p.zip", "st"]


def test_export_con_identidad_que_sube_no_lee_una_carpeta_ajena(tmp_path):
    from talos.session import export_profile
    ajena = tmp_path / "ajena"
    ajena.mkdir()
    (ajena / "secreto.txt").write_text("x")
    (tmp_path / "st").mkdir()
    for ident in ("../ajena", str(ajena)):
        with pytest.raises(FileNotFoundError):
            export_profile(tmp_path / "st", ident, tmp_path / "o.zip")
    assert not (tmp_path / "o.zip").exists()


def test_identidad_con_espacios_va_a_la_carpeta_del_navegador(tmp_path):
    """El navegador abre ``id_<hash>`` para "cuenta a"; ``import_profile`` restauraba en "cuenta a" (un perfil que el
    navegador nunca abre: el import «salía bien» y la cuenta arrancaba fría) y ``export_profile`` no lo encontraba."""
    from talos.browser import profile_path_for
    from talos.config import Config
    from talos.session import export_profile
    st = tmp_path / "st"
    nav = profile_path_for(Config(storage_dir=st), "cuenta a")
    nav.mkdir(parents=True)
    (nav / "Local State").write_bytes(b"{}")
    z = export_profile(st, "cuenta a", tmp_path / "o.zip")
    assert zipfile.ZipFile(z).namelist() == ["Local State"]
    dest = import_profile(tmp_path / "st2", "cuenta a", z)
    assert dest.name == nav.name


@pytest.mark.filterwarnings("ignore::UserWarning")
def test_hide_identity_exporta_e_importa_la_carpeta_con_alias(tmp_path):
    from talos.browser import profile_path_for
    from talos.config import Config
    from talos.session import export_profile
    st = tmp_path / "st"
    nav = profile_path_for(Config(storage_dir=st, hide_identity=True), "cuenta_oculta")
    assert nav.name.startswith("h_")
    nav.mkdir(parents=True)
    (nav / "Local State").write_bytes(b"{}")
    with pytest.raises(FileNotFoundError):                        # sin el flag busca "cuenta_oculta" (no existe)
        export_profile(st, "cuenta_oculta", tmp_path / "o.zip")
    z = export_profile(st, "cuenta_oculta", tmp_path / "o.zip", hide_identity=True)
    assert zipfile.ZipFile(z).namelist() == ["Local State"]
    st2 = tmp_path / "st2"
    dest = import_profile(st2, "cuenta_oculta", z, hide_identity=True)
    assert dest == st2 / profile_path_for(Config(storage_dir=st2, hide_identity=True), "cuenta_oculta").name
    assert not (st2 / "cuenta_oculta").exists()


def test_caso_bueno_identidad_limpia_igual_que_antes(tmp_path):
    """Una identidad limpia ('cuenta_a', 'base#w1') sigue en ``<storage_dir>/<identidad>`` en las dos direcciones."""
    from talos.session import export_profile
    st = tmp_path / "st"
    for ident in ("cuenta_a", "base#w1", "a.b-c"):
        (st / ident).mkdir(parents=True)
        (st / ident / "Local State").write_bytes(ident.encode())
        z = export_profile(st, ident, tmp_path / f"{ident}.zip")
        dest = import_profile(tmp_path / "st2", ident, z)
        assert dest == tmp_path / "st2" / ident
        assert (dest / "Local State").read_bytes() == ident.encode()
