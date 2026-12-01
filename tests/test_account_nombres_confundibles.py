"""Dos cuentas o identidades con nombres que el sistema de archivos confunde (``Cuenta`` y ``cuenta`` en
Windows, macOS o un montaje de Docker Desktop; ``cuenta.`` y ``cuenta`` en Windows) no comparten carpeta, sesión,
cookies ni candado. Donde el sistema sí las distingue (ext4 en Linux) cada una sigue con su carpeta: nada se mueve.

Las pruebas miran cómo se comporta el sistema de archivos de ``tmp_path`` y comprueban lo que corresponde allí; en
Linux se corren dos veces: en ext4 y con ``--basetemp`` en un sistema de archivos que no distingue mayúsculas.
Cookies sintéticas."""
import os
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

from talos import browser as B
from talos.account import AccountError, SessionHost
from talos.browser import TalosBrowser, profile_path
from talos.concurrent import _seed_worker_profile
from talos.config import Config

COOKIE = [{"name": "sid", "value": "SECRETO-DE-CUENTA-MAYUSCULA", "domain": "127.0.0.1", "path": "/",
           "expires": -1}]


def _confunde_mayusculas(d: Path) -> bool:
    (d / "SondaFS").mkdir()
    try:
        return (d / "sondafs").exists()
    finally:
        (d / "SondaFS").rmdir()


def _host(tmp_path, nombre):
    return SessionHost(nombre, storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when="url:/login")


# ---- perfiles del navegador ----------------------------------------------------------------------------------
def test_identidad_que_el_fs_confunde_no_reusa_el_perfil_de_otra(tmp_path):
    profile_path(tmp_path, "Cuenta").mkdir()
    if _confunde_mayusculas(tmp_path):
        with pytest.raises(ValueError, match="no tiene carpeta propia") as e:
            profile_path(tmp_path, "cuenta")
        assert "Cuenta" in str(e.value)
    else:                                             # ext4: dos carpetas, como siempre
        otra = profile_path(tmp_path, "cuenta")
        otra.mkdir()
        assert otra != profile_path(tmp_path, "Cuenta") and sorted(os.listdir(tmp_path)) == ["Cuenta", "cuenta"]


def test_la_misma_identidad_reabre_su_perfil(tmp_path):
    """Caso bueno: el nombre exacto sigue valiendo, una y otra vez (y con el navegador, que la crea)."""
    nav = SimpleNamespace(config=Config(storage_dir=str(tmp_path)))
    d = TalosBrowser.profile_dir(nav, "Cuenta")
    (d / "fp.json").write_text("{}", encoding="utf-8")
    assert TalosBrowser.profile_dir(nav, "Cuenta") == d == profile_path(tmp_path, "Cuenta")
    assert (d / "fp.json").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows recorta el punto final del nombre")
def test_punto_final_no_comparte_perfil_en_windows(tmp_path):
    # «cuenta.» va al stem hasheado (antes: error si «cuenta» ya existía, y si «cuenta.» corría primero creaba la
    # carpeta «cuenta», que después abría la identidad «cuenta» con lo de la otra).
    profile_path(tmp_path, "cuenta").mkdir()
    d = profile_path(tmp_path, "cuenta.")
    assert d.name.startswith("id_") and d != profile_path(tmp_path, "cuenta")


@pytest.mark.skipif(os.name != "nt", reason="nombres reservados de Windows")
def test_nombre_reservado_da_un_error_claro_en_windows(tmp_path):
    with pytest.raises(ValueError, match="reservado"):
        profile_path(tmp_path, "NUL")


def test_carrera_al_crear_el_perfil(tmp_path, monkeypatch):
    """Dos identidades que el sistema confunde crean su perfil a la vez: la que pierde no abre la carpeta de la otra."""
    real = B.profile_path_for
    llamadas = []

    def con_otro_creando(config, identity):
        d = real(config, identity)
        if not llamadas:
            (tmp_path / "Cuenta").mkdir()            # el otro proceso gana entre el cálculo y el mkdir
        llamadas.append(identity)
        return d
    monkeypatch.setattr(B, "profile_path_for", con_otro_creando)
    nav = SimpleNamespace(config=Config(storage_dir=str(tmp_path)))
    if _confunde_mayusculas(tmp_path):
        with pytest.raises(ValueError, match="no tiene carpeta propia"):
            TalosBrowser.profile_dir(nav, "cuenta")
    else:
        assert TalosBrowser.profile_dir(nav, "cuenta").name == "cuenta"


def test_nfc_y_nfd_son_carpetas_distintas_y_ascii(tmp_path):
    """Sospecha que no se reproduce: un nombre con tildes va a un stem hasheado (ASCII) por sus bytes, así
    que NFC y NFD nunca caen en la misma carpeta ni el sistema de archivos los normaliza."""
    nfc, nfd = unicodedata.normalize("NFC", "Cuénta"), unicodedata.normalize("NFD", "Cuénta")
    a, b = profile_path(tmp_path, nfc), profile_path(tmp_path, nfd)
    a.mkdir()
    b.mkdir()
    assert a != b and a.name.isascii() and b.name.isascii() and len(os.listdir(tmp_path)) == 2


# ---- cuentas (SessionHost) -----------------------------------------------------------------------------------
def test_cuenta_que_el_fs_confunde_no_lee_la_sesion_de_otra(tmp_path):
    _host(tmp_path, "Cuenta").adopt_session(COOKIE)
    if _confunde_mayusculas(tmp_path):
        with pytest.raises(ValueError, match="no tiene carpeta propia"):
            _host(tmp_path, "cuenta")
    else:
        otra = _host(tmp_path, "cuenta")
        assert otra.snapshot().records == () and otra.folder != _host(tmp_path, "Cuenta").folder


def test_carrera_entre_dos_cuentas_que_aun_no_tienen_carpeta(tmp_path):
    """Las dos se arman antes de que exista ninguna carpeta (dos procesos que arrancan a la vez); una inicia sesión
    primero. La otra no lee esa sesión ni escribe la suya encima."""
    a, b = _host(tmp_path, "Cuenta"), _host(tmp_path, "cuenta")
    a.adopt_session(COOKIE)
    if _confunde_mayusculas(tmp_path):
        assert b.snapshot().records == ()
        with pytest.raises(AccountError, match="no tiene carpeta propia"):
            b.adopt_session([dict(COOKIE[0], value="DE-LA-OTRA")])
        assert a.snapshot().records[0]["value"] == "SECRETO-DE-CUENTA-MAYUSCULA"
    else:
        b.adopt_session([dict(COOKIE[0], value="DE-LA-OTRA")])
        assert a.snapshot().records[0]["value"] == "SECRETO-DE-CUENTA-MAYUSCULA"
        assert b.snapshot().records[0]["value"] == "DE-LA-OTRA"


def test_shared_no_presta_el_dueño_de_otra_cuenta(tmp_path):
    """En el mismo proceso, el registro de ``shared`` usa ``normcase``: en Windows 'cuenta' recibía el dueño de
    'Cuenta' (con su sesión) aunque la carpeta aún no existiera."""
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when="url:/login")
    h = SessionHost.shared("Cuenta", **kw)
    try:
        assert SessionHost.shared("Cuenta", **kw) is h                 # caso bueno: mismo nombre, mismo dueño
        if os.name == "nt":
            with pytest.raises(ValueError, match="misma carpeta"):
                SessionHost.shared("cuenta", **kw)
        else:
            otro = SessionHost.shared("cuenta", **kw)
            try:
                assert otro is not h and otro.name == "cuenta"
            finally:
                otro.close()
    finally:
        h.close()


# ---- workers de run_concurrent ------------------------------------------------------------------------------
def test_worker_no_se_siembra_con_el_perfil_de_otra_cuenta(tmp_path):
    (tmp_path / "Cuenta" / "Default").mkdir(parents=True)
    (tmp_path / "Cuenta" / "Default" / "Cookies").write_bytes(b"cookies-de-Cuenta")
    if _confunde_mayusculas(tmp_path):
        with pytest.raises(ValueError, match="no tiene carpeta propia"):
            _seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
        assert not (tmp_path / "cuenta#w1").exists()
    else:
        _seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")          # 'cuenta' no existe: nada que sembrar
        assert not (tmp_path / "cuenta#w1").exists()
    _seed_worker_profile(tmp_path, "Cuenta", "Cuenta#w1")              # caso bueno: su propia base sí
    assert (tmp_path / "Cuenta#w1" / "Default" / "Cookies").read_bytes() == b"cookies-de-Cuenta"
