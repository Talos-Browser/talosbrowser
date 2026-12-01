"""``TALOS_DRIVER``: qué paquete de driver usa Talos (``talos/_driver.py``)."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

import talos
from talos import _driver

RAIZ = Path(talos.__file__).resolve().parents[1]


@pytest.fixture
def limpio(monkeypatch):
    _driver.elegido.cache_clear()
    yield monkeypatch
    _driver.elegido.cache_clear()


def _patchright_falso(monkeypatch):
    raiz = types.ModuleType("patchright")
    sync = types.ModuleType("patchright.sync_api")
    raiz.sync_api = sync
    monkeypatch.setitem(sys.modules, "patchright", raiz)
    monkeypatch.setitem(sys.modules, "patchright.sync_api", sync)


@pytest.mark.parametrize("valor", [None, "", "auto", " AUTO "])
def test_sin_pedido_usa_patchright_si_se_puede_importar(limpio, valor):
    _patchright_falso(limpio)
    if valor is None:
        limpio.delenv("TALOS_DRIVER", raising=False)
    else:
        limpio.setenv("TALOS_DRIVER", valor)
    assert _driver.elegido() == "patchright"


def test_sin_patchright_usa_playwright(limpio):
    limpio.delenv("TALOS_DRIVER", raising=False)
    limpio.setitem(sys.modules, "patchright", None)       # None en sys.modules = ImportError al importarlo
    assert _driver.elegido() == "playwright"


@pytest.mark.parametrize("valor", ["playwright", "Playwright"])
def test_talos_driver_playwright_manda_aunque_patchright_este(limpio, valor):
    _patchright_falso(limpio)
    limpio.setenv("TALOS_DRIVER", valor)
    assert _driver.elegido() == "playwright"


def test_talos_driver_patchright_lo_exige(limpio):
    limpio.setitem(sys.modules, "patchright", None)
    limpio.setenv("TALOS_DRIVER", "patchright")
    assert _driver.elegido() == "patchright"              # sin él, el import de talos.browser falla con su error


def test_valor_invalido_da_error_claro(limpio):
    limpio.setenv("TALOS_DRIVER", "chromium")
    with pytest.raises(ValueError, match="TALOS_DRIVER='chromium' no es válido"):
        _driver.elegido()


def _importar_con_patchright_trampa(tmp_path: Path, driver: str | None) -> subprocess.CompletedProcess:
    """Un ``patchright`` que revienta al importarse va primero en la ruta: si algo de Talos lo importa, se nota."""
    paquete = tmp_path / "patchright"
    paquete.mkdir()
    (paquete / "__init__.py").write_text("raise RuntimeError('patchright importado')\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "TALOS_DRIVER"}
    if driver is not None:
        env["TALOS_DRIVER"] = driver
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(RAIZ)])
    codigo = ("import talos.browser as b, talos.puente, talos.config as c\n"
              "print(b._STEALTH_DRIVER, c.playwright_features()[2].split(':')[0])\n")
    return subprocess.run([sys.executable, "-c", codigo], env=env, capture_output=True, text=True, timeout=120,
                          cwd=str(tmp_path))


def test_con_talos_driver_playwright_nada_importa_patchright(tmp_path):
    r = _importar_con_patchright_trampa(tmp_path, "playwright")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["playwright", "playwright"]


def test_sin_talos_driver_el_patchright_instalado_se_importa(tmp_path):
    r = _importar_con_patchright_trampa(tmp_path, None)
    assert r.returncode != 0 and "patchright importado" in r.stderr
