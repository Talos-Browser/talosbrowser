"""Techo de seguridad (t21), sin Chromium: lo que hereda Chromium del entorno (``Config.browser_env_scrub``) y dónde
quedan las descargas con el perfil sellado (``downloads_path`` en la RAM).

Las pruebas con Chromium real (memoria de cada proceso, ``kill -9`` con ``kill_on_close``) están en
``test_seguridad_cuentas_real.py``. Ver ``docs/DISENO.md``."""
from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest

from _fake_pw import FakeContext, browser_with
from talos import seal
from talos import sealedprofile as SP
from talos.config import Config

CLAVE_ENV = "TALOS_SEAL_KEY"


@pytest.fixture
def clave():
    return seal.generate_key()


def _env_del_lanzamiento(br) -> "dict | None":
    return br._pw.chromium.launches[0][1].get("env")


# ---- el entorno de Chromium -----------------------------------------------------------------------------------------
def test_chromium_no_recibe_la_clave_de_sellado_ni_las_api_keys(tmp_path, monkeypatch, clave):
    monkeypatch.setenv(CLAVE_ENV, clave)
    monkeypatch.setenv("TALOS_SEAL_KEY_FILE", str(tmp_path / "clave"))
    monkeypatch.setenv("TALOS_API_KEY", "api-del-llm")
    monkeypatch.setenv("FIREWORKS_API_KEY", "otra-api")
    monkeypatch.setenv("T21_INOCUA", "se-queda")
    br = browser_with(Config(storage_dir=tmp_path / "s"))
    with br.context("cuenta_a"):
        pass
    env = _env_del_lanzamiento(br)
    assert env is not None, "sin env, Playwright le pasa a Chromium el entorno entero del driver (con la clave)"
    for nombre in (CLAVE_ENV, "TALOS_SEAL_KEY_FILE", "TALOS_API_KEY", "FIREWORKS_API_KEY"):
        assert nombre not in env
    assert clave not in "".join(env.values())
    assert env["T21_INOCUA"] == "se-queda"                     # el resto del entorno, tal cual
    assert env.get("PATH") == os.environ.get("PATH")
    assert os.environ[CLAVE_ENV] == clave                      # Python conserva su clave: solo cambia Chromium


def test_sin_secretos_en_el_entorno_no_se_pasa_env(tmp_path, monkeypatch):
    """Nada que quitar → el lanzamiento es el de siempre (Chromium hereda el entorno del driver)."""
    for nombre in Config().browser_env_scrub:
        monkeypatch.delenv(nombre, raising=False)
    br = browser_with(Config(storage_dir=tmp_path / "s"))
    with br.context("cuenta_a"):
        pass
    assert "env" not in br._pw.chromium.launches[0][1]


def test_browser_env_scrub_vacio_hereda_todo_como_antes(tmp_path, monkeypatch, clave):
    monkeypatch.setenv(CLAVE_ENV, clave)
    br = browser_with(Config(storage_dir=tmp_path / "s", browser_env_scrub=()))
    with br.context("cuenta_a"):
        pass
    assert "env" not in br._pw.chromium.launches[0][1]


def test_browser_env_scrub_admite_patrones(monkeypatch):
    from talos.browser import _entorno_chromium
    monkeypatch.setenv("T21_MI_TOKEN", "x")
    monkeypatch.setenv("T21_OTRO", "y")
    env = _entorno_chromium(Config(browser_env_scrub=("*_TOKEN",)))
    assert env is not None and "T21_MI_TOKEN" not in env and env["T21_OTRO"] == "y"
    env = _entorno_chromium(Config(browser_env_scrub="T21_MI_TOKEN"))      # un solo nombre como texto
    assert env is not None and "T21_MI_TOKEN" not in env and "T21_OTRO" in env


@pytest.mark.skipif(os.name != "nt", reason="en Windows los nombres de variables no distinguen mayúsculas")
def test_en_windows_el_patron_no_distingue_mayusculas(monkeypatch):
    from talos.browser import _entorno_chromium
    monkeypatch.setenv("T21_SECRETO", "x")
    env = _entorno_chromium(Config(browser_env_scrub=("t21_secreto",)))
    assert env is not None and not any(k.upper() == "T21_SECRETO" for k in env)


# ---- descargas con el perfil sellado ------------------------------------------------------------------------------
@pytest.fixture
def posix(monkeypatch, tmp_path):
    """«Fuera de Windows» simulado y una carpeta temporal como RAM (como ``test_perfil_sellado.py``)."""
    monkeypatch.setattr(seal, "has_dpapi", lambda: False)
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)
    ram = tmp_path / "ram"
    ram.mkdir()
    return ram


class _Descarga(FakeContext):
    """Simula una descarga de Chromium: escribe en ``downloads_path`` mientras el contexto está abierto."""
    carpeta: "Path | None" = None

    def close(self):
        if _Descarga.carpeta is not None:
            (_Descarga.carpeta / "guid-de-playwright").write_bytes(b"CENTINELA_T21_descarga")
        super().close()


def test_perfil_sellado_descarga_en_la_ram_y_se_borra_al_cerrar(tmp_path, posix, clave):
    cfg = Config(storage_dir=tmp_path / "s", seal_profile=True, seal_profile_dir=str(posix), seal_key=clave)
    br = browser_with(cfg, factory=_Descarga)
    with br.context("cuenta_a"):
        kw = br._pw.chromium.launches[0][1]
        assert "downloads_path" in kw, "sin downloads_path, Playwright descarga en su temporal (/tmp, en el disco)"
        dl = Path(kw["downloads_path"])
        raiz = SP._raiz_por_perfil(posix, br.profile_dir("cuenta_a"))
        assert dl == raiz / "descargas" and dl.is_dir()
        assert Path(br._pw.chromium.launches[0][0]) == raiz / "datos"     # fuera de datos: no entra al sellado
        if os.name != "nt":
            assert stat.S_IMODE(dl.stat().st_mode) == 0o700
        _Descarga.carpeta = dl
    _Descarga.carpeta = None
    assert not raiz.exists()                                       # se fue con la carpeta en RAM
    prof = br.profile_dir("cuenta_a")
    assert not any(b"CENTINELA_T21_descarga" in p.read_bytes() for p in prof.rglob("*") if p.is_file())


def test_sin_sellar_las_descargas_siguen_en_el_temporal_de_playwright(tmp_path):
    br = browser_with(Config(storage_dir=tmp_path / "s"))
    with br.context("cuenta_a"):
        pass
    assert "downloads_path" not in br._pw.chromium.launches[0][1]


class _Lista(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lineas: list = []

    def emit(self, record):
        self.lineas.append(record.getMessage())


def test_aviso_si_el_temporal_no_es_tmpfs(monkeypatch, tmp_path):
    from talos.metrics import get_logger
    get_logger("talos.sealedprofile")
    h = _Lista()
    lg = logging.getLogger("talos")
    lg.addHandler(h)
    try:
        monkeypatch.setattr(SP, "_AVISO_TMP", type(SP._AVISO_TMP)())
        monkeypatch.setattr(SP, "_es_ram", lambda p: True)
        assert SP._avisar_tmp_en_disco(str(tmp_path)) is False             # tmpfs: nada que avisar
        monkeypatch.setattr(SP, "_es_ram", lambda p: None)
        assert SP._avisar_tmp_en_disco(str(tmp_path)) is False             # no se sabe (otro SO): sin aviso
        monkeypatch.setattr(SP, "_es_ram", lambda p: False)
        assert SP._avisar_tmp_en_disco(str(tmp_path)) is True
        assert SP._avisar_tmp_en_disco(str(tmp_path)) is False             # uno por proceso
    finally:
        lg.removeHandler(h)
    assert sum("seal_profile_tmp_on_disk" in ln for ln in h.lineas) == 1
