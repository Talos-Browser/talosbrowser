"""`Config(headles=True)` sigue siendo un `TypeError`, ahora con el campo más parecido.

La firma y el carácter de dataclass de `Config` no cambian: `inspect.signature`, `dataclasses.fields`/`replace`,
`copy` y `pickle` siguen igual.
"""
from __future__ import annotations

import copy
import dataclasses
import inspect
import pickle
import warnings

import pytest

from talos.config import Config


def test_campo_mal_escrito_sugiere_el_parecido_y_sigue_siendo_typeerror():
    with pytest.raises(TypeError) as e:
        Config(headles=True)
    assert "'headles'" in str(e.value) and "'headless'" in str(e.value)
    assert "Quiso decir" in str(e.value)


@pytest.mark.parametrize("mal, bien", [
    ("min_delay", "min_delay_ms"), ("storage_dirr", "storage_dir"), ("proxxy", "proxy"),
    ("persist_session_cookie", "persist_session_cookies"), ("Headless", "headless"),
])
def test_otras_erratas(mal, bien):
    with pytest.raises(TypeError) as e:
        Config(**{mal: 1})
    assert repr(bien) in str(e.value)


def test_sin_parecido_remite_a_la_lista_de_campos():
    with pytest.raises(TypeError) as e:
        Config(zzzzzzzz=1)
    assert "zzzzzzzz" in str(e.value) and "docs/opciones.md" in str(e.value)
    assert "Quiso decir" not in str(e.value)


def test_otros_typeerror_quedan_tal_cual():
    with pytest.raises(TypeError) as e:
        Config(*([0] * 200))                     # demasiados posicionales: mensaje original de Python
    assert "positional" in str(e.value)


def test_un_typeerror_de_dentro_de_post_init_no_se_toma_por_errata(monkeypatch):
    """Solo es errata si el nombre sobrante lo pasó el llamador; si sale de una llamada interna, va tal cual."""
    import talos.config as tc

    def _interno(cfg):
        raise TypeError("f() got an unexpected keyword argument 'otro'")

    monkeypatch.setattr(tc, "validar_config", _interno)
    with pytest.raises(TypeError) as e:
        Config()
    assert str(e.value) == "f() got an unexpected keyword argument 'otro'"


def test_la_firma_sigue_siendo_la_del_dataclass():
    params = list(inspect.signature(Config).parameters)
    assert params == [f.name for f in dataclasses.fields(Config) if f.init]
    assert dataclasses.is_dataclass(Config)


def test_replace_copy_y_pickle():
    cfg = Config(min_delay_ms=0, max_delay_ms=0, locale="es-CO")
    assert dataclasses.replace(cfg, locale="en-US").locale == "en-US"
    assert copy.deepcopy(cfg) == cfg
    assert pickle.loads(pickle.dumps(cfg)) == cfg
    with pytest.raises(TypeError, match="Quiso decir"):
        dataclasses.replace(cfg, localee="x")


def test_presets_admiten_la_errata_con_la_misma_pista():
    with pytest.raises(TypeError, match="'proxy'"):
        Config.stealth(proxxy="http://127.0.0.1:1")


def test_el_aviso_de_valores_sigue_apuntando_al_llamador():
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        Config(min_delay_ms=-1)
    assert w and w[0].filename == __file__
