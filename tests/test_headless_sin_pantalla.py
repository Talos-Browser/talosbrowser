"""Config() sin pantalla en Linux cae a un headless que funciona; con pantalla o explícito, no cambia."""
import pytest

from talos import config as C
from talos.config import Config, Headless


def _entorno(monkeypatch, plataforma, display=None, wayland=None):
    monkeypatch.setattr("sys.platform", plataforma)
    for k, v in (("DISPLAY", display), ("WAYLAND_DISPLAY", wayland)):
        if v is None:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)


def test_linux_sin_pantalla_cae_a_new(monkeypatch):
    _entorno(monkeypatch, "linux")
    cfg = Config()
    assert cfg.headless is Headless.NEW
    assert "--headless=new" in cfg.launch_args()


@pytest.mark.parametrize("display,wayland", [(":0", None), (None, "wayland-0"), ("", "wayland-0")])
def test_linux_con_pantalla_sigue_invisible(monkeypatch, display, wayland):
    _entorno(monkeypatch, "linux", display, wayland)
    assert Config().headless is Headless.INVISIBLE


@pytest.mark.parametrize("plataforma", ["win32", "darwin"])
def test_otras_plataformas_siguen_invisible(monkeypatch, plataforma):
    _entorno(monkeypatch, plataforma)
    assert C.headless_por_defecto() is Headless.INVISIBLE


def test_explicito_manda_sin_pantalla(monkeypatch):
    _entorno(monkeypatch, "linux")
    assert Config(headless=Headless.INVISIBLE).headless is Headless.INVISIBLE
    assert Config(headless=Headless.OLD).headless is Headless.OLD
    assert Config(headless=False).headless is Headless.VISIBLE
