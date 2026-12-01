"""Chromium que sale con ``exitCode=21`` (``RESULT_CODE_PROFILE_IN_USE``) al lanzar: el anterior del mismo perfil, de
otro proceso que ya soltó el ``ProfileLock``, todavía no terminaba de salir (medido con ``browser_model='driver'``: 3 de
160 lanzamientos, ``docs/DISENO.md`` §3). Talos espera y relanza, acotado; cualquier otro
fallo sube tal cual. Playwright falso: sin Chromium."""
import pytest

import talos.browser as B
from _fake_pw import FakeContext, browser_with
from talos.config import Config
from talos.profilelock import ProfileInUseError

_EN_USO = ("BrowserType.launch_persistent_context: Target page, context or browser has been closed\n"
           "Browser logs:\n\n<launching> chrome.exe --user-data-dir=perfil\n"
           "<process did exit: exitCode=21, signal=null>\n=========================== logs ===========================")


def _secuencia(*cosas):
    """Fábrica para ``FakeChromium``: devuelve (o lanza) cada cosa en orden; la última se repite."""
    cola = list(cosas)

    def fabrica():
        c = cola.pop(0) if len(cola) > 1 else cola[0]
        return c() if isinstance(c, type) and not issubclass(c, BaseException) else c
    return fabrica


@pytest.fixture(autouse=True)
def _sin_esperas(monkeypatch):
    monkeypatch.setattr(B, "_REINTENTOS_PERFIL_EN_USO_S", (0.0, 0.0))


def _cfg(tmp_path):
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev")


def test_un_21_se_relanza_y_el_contexto_abre(tmp_path):
    br = browser_with(_cfg(tmp_path), _secuencia(RuntimeError(_EN_USO), FakeContext))
    with br.context("a") as ctx:
        assert isinstance(ctx, FakeContext)
    assert len(br._pw.chromium.launches) == 2


def test_otro_codigo_de_salida_no_se_reintenta(tmp_path):
    br = browser_with(_cfg(tmp_path), _secuencia(RuntimeError(_EN_USO.replace("exitCode=21", "exitCode=1")),
                                                 FakeContext))
    with pytest.raises(RuntimeError, match="exitCode=1,"):
        with br.context("a"):
            pass
    assert len(br._pw.chromium.launches) == 1


def test_210_no_es_21(tmp_path):
    br = browser_with(_cfg(tmp_path), _secuencia(RuntimeError(_EN_USO.replace("exitCode=21", "exitCode=210")),
                                                 FakeContext))
    with pytest.raises(RuntimeError):
        with br.context("a"):
            pass
    assert len(br._pw.chromium.launches) == 1


def test_siempre_21_da_profile_in_use_y_suelta_el_candado(tmp_path):
    br = browser_with(_cfg(tmp_path), _secuencia(RuntimeError(_EN_USO)))
    with pytest.raises(ProfileInUseError) as e:
        with br.context("a"):
            pass
    assert e.value.reason == "chromium_alive" and "exitCode=21" in str(e.value.__cause__)
    assert len(br._pw.chromium.launches) == 1 + 2
    br2 = browser_with(_cfg(tmp_path), FakeContext)     # el candado del perfil quedó libre
    with br2.context("a") as ctx:
        assert isinstance(ctx, FakeContext)


def test_un_fallo_distinto_en_el_reintento_sube_tal_cual(tmp_path):
    br = browser_with(_cfg(tmp_path), _secuencia(RuntimeError(_EN_USO), ValueError("otra cosa"), FakeContext))
    with pytest.raises(ValueError, match="otra cosa"):
        with br.context("a"):
            pass
    assert len(br._pw.chromium.launches) == 2


def test_el_reintento_espera_lo_configurado(tmp_path, monkeypatch):
    esperas = []
    monkeypatch.setattr(B, "_REINTENTOS_PERFIL_EN_USO_S", (0.5, 1.5))
    monkeypatch.setattr(B.time, "sleep", lambda s: esperas.append(s))
    br = browser_with(_cfg(tmp_path), _secuencia(RuntimeError(_EN_USO), RuntimeError(_EN_USO), FakeContext))
    with br.context("a"):
        pass
    assert esperas[:2] == [0.5, 1.5] and len(br._pw.chromium.launches) == 3
