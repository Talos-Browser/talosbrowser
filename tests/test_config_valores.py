"""`Config` avisa de los valores sin sentido (`ConfigWarning`) y, con `strict_config=True`, los rechaza (`ValueError`).

Ver `docs/DISENO.md`: `min_delay_ms=-1`, `min_delay_ms > max_delay_ms`, `proxy=5`, tiempos
negativos, tipos imposibles y enums como texto inválido construían una `Config` sin decir nada. Lo que ya daba
`ValueError` se queda igual; una `Config` sana no avisa; los presets tampoco.
"""
from __future__ import annotations

import dataclasses
import warnings

import pytest

from talos.config import Config, ConfigWarning, Headless


def _avisos(**kw) -> list[str]:
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        Config(**kw)
    return [str(x.message) for x in w if issubclass(x.category, ConfigWarning)]


def test_config_sana_no_avisa():
    assert _avisos() == []
    for preset in (Config.fast, Config.stealth, Config.lean):
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            preset()
        assert [x for x in w if issubclass(x.category, ConfigWarning)] == []


def test_valores_sanos_poco_comunes_no_avisan():
    assert _avisos(min_delay_ms=0, max_delay_ms=0, proxy="http://127.0.0.1:8080", locale="es-CO",
                   viewport=(800, 600), headless="new", session_cookies_max_age_s=None, memory_limit_mb=None,
                   block_resources=["image", "font"], http_cache="cache", render_predictor=True,
                   nav_timeout_ms=0) == []


def test_browser_env_scrub_como_texto_suelto_no_avisa():
    """Un solo nombre como texto es un uso admitido (``tests/test_seguridad_cuentas.py``), no un valor sin sentido."""
    assert _avisos(browser_env_scrub="MI_TOKEN") == []
    assert _avisos(browser_env_scrub=("MI_*", 3)) != []


@pytest.mark.parametrize("kw, campo", [
    ({"min_delay_ms": -1}, "min_delay_ms"),
    ({"nav_timeout_ms": -5}, "nav_timeout_ms"),
    ({"identity_wait_s": -1.0}, "identity_wait_s"),
    ({"throttle_floor_ms": -3}, "throttle_floor_ms"),
    ({"min_delay_ms": "400"}, "min_delay_ms"),
    ({"proxy": 5}, "proxy"),
    ({"cdp_url": 9222}, "cdp_url"),
    ({"trace": "false"}, "trace"),
    ({"block_resources": "image"}, "block_resources"),
    ({"extra_args": "--mute-audio"}, "extra_args"),
    ({"secret_params": ("password", 3)}, "secret_params"),
    ({"headless": "invisible2"}, "headless"),
    ({"headless": 1}, "headless"),
    ({"viewport": (0, 600)}, "viewport"),
    ({"viewport": (800,)}, "viewport"),
    ({"locale": "es_CO"}, "locale"),
    ({"timezone": ""}, "timezone"),
    ({"storage_dir": 7}, "storage_dir"),
    ({"corpus_dir": 7}, "corpus_dir"),
    ({"http_cache": 3}, "http_cache"),
    ({"parallel_workers": -1}, "parallel_workers"),
])
def test_valor_sin_sentido_avisa_con_el_campo(kw, campo):
    avisos = _avisos(**kw)
    assert len(avisos) == 1, avisos
    assert avisos[0].startswith(f"Config.{campo}:"), avisos[0]
    assert "se esperaba" in avisos[0]


def test_min_mayor_que_max_avisa():
    avisos = _avisos(min_delay_ms=900, max_delay_ms=100)
    assert len(avisos) == 1
    assert "min_delay_ms" in avisos[0] and "max_delay_ms" in avisos[0] and "900" in avisos[0]


def test_el_aviso_apunta_a_quien_construye_la_config():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        Config(proxy=5)      # <- esta línea
    assert w and w[0].filename == __file__


def test_varios_problemas_son_varios_avisos():
    avisos = _avisos(min_delay_ms=-1, proxy=5, locale="es_CO")
    assert len(avisos) == 3


def test_strict_config_lanza_valueerror_con_todos_los_problemas():
    with pytest.raises(ValueError) as e:
        Config(min_delay_ms=900, max_delay_ms=100, proxy=5, strict_config=True)
    msg = str(e.value)
    assert "strict_config=True" in msg and "proxy:" in msg and "min_delay_ms:" in msg


def test_strict_config_con_config_sana_construye_sin_avisar():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cfg = Config(strict_config=True, proxy="http://127.0.0.1:8080")
    assert cfg.strict_config is True


def test_strict_config_apagado_por_defecto_y_no_lanza():
    assert Config().strict_config is False
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cfg = Config(proxy=5, min_delay_ms=-1)
    assert cfg.proxy == 5 and cfg.min_delay_ms == -1       # sin strict_config la Config se construye igual


def test_lo_que_ya_daba_valueerror_se_queda_igual():
    with pytest.raises(ValueError, match="browser_model"):
        Config(browser_model="otro")
    with pytest.raises(ValueError, match="shared_contexts_per_browser"):
        Config(shared_contexts_per_browser=0)
    with pytest.raises(ValueError, match="resource_cache_mode"):
        Config(resource_cache_mode="x")


def test_replace_y_fields_siguen_funcionando():
    cfg = Config(min_delay_ms=0, max_delay_ms=0)
    otra = dataclasses.replace(cfg, locale="es-CO")
    assert otra.locale == "es-CO"
    assert "strict_config" in {f.name for f in dataclasses.fields(Config)}
    with pytest.raises(ValueError):
        dataclasses.replace(cfg, strict_config=True, proxy=5)


def test_headless_enum_y_texto_valido():
    assert _avisos(headless=Headless.OLD) == []
    assert _avisos(headless="visible") == []


def test_headless_booleano_como_en_playwright():
    """``True`` es sin ventana (``NEW``) y ``False`` con ventana; antes ``True`` caía en el caso de ``VISIBLE``."""
    assert _avisos(headless=True) == [] and _avisos(headless=False) == []
    si, no = Config(headless=True), Config(headless=False)
    assert si.headless is Headless.NEW and "--headless=new" in si.launch_args() and not si.playwright_headless
    assert no.headless is Headless.VISIBLE and not any(a.startswith("--headless") for a in no.launch_args())
    assert dataclasses.replace(Config(), headless=True).headless is Headless.NEW
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        Config(headless=True, strict_config=True)
