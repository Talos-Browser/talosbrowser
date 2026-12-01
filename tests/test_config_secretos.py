"""Identidad oculta y secretos: ``Config`` con un ``proxy`` que no es texto.

``proxy`` va fuera del ``repr`` (lleva credenciales), pero el aviso ``ConfigWarning`` «se esperaba un texto o None»
y el ``ValueError`` de ``strict_config`` lo mostraban entero: un dict al estilo de Playwright
(``{"server", "username", "password"}``) dejaba la contraseña en stderr y en los logs que recogen los avisos."""
from __future__ import annotations

import warnings

import pytest

from talos.config import Config, ConfigWarning

CLAVE = "Cl4v3-sintetica-f4"
PROXY = {"server": "http://127.0.0.1:8899", "username": "u", "password": CLAVE}


def test_el_aviso_no_muestra_un_proxy_que_no_es_texto():
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        c = Config(proxy=PROXY)
    textos = [str(a.message) for a in avisos if issubclass(a.category, ConfigWarning)]
    assert any(t.startswith("Config.proxy: se esperaba un texto o None") for t in textos)    # el aviso sigue
    assert all(CLAVE not in t for t in textos)
    assert CLAVE not in repr(c)


def test_strict_config_no_muestra_un_proxy_que_no_es_texto():
    with pytest.raises(ValueError) as e:
        Config(proxy=PROXY, strict_config=True)
    assert "proxy: se esperaba un texto o None" in str(e.value) and "dict" in str(e.value)
    assert CLAVE not in str(e.value)


def test_caso_bueno_los_campos_con_repr_siguen_mostrando_el_valor():
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        Config(seal_profile_dir=9222)                   # cdp_url y provenance_tsa_url salieron del repr
    assert any("seal_profile_dir: se esperaba un texto o None (es 9222)" in str(a.message) for a in avisos)


def test_la_url_de_la_tsa_con_credenciales_no_sale_en_el_repr():
    c = Config(provenance_tsa_url=f"https://u:{CLAVE}@tsa.example/")
    assert CLAVE not in repr(c) and c.provenance_tsa_url.endswith("@tsa.example/")
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        Config(provenance_tsa_url={"url": CLAVE})
    assert avisos and all(CLAVE not in str(a.message) for a in avisos)
