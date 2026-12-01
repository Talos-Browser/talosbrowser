"""Identidades coherentes (sigilo F7): generación determinista + validación de coherencia."""
from dataclasses import replace

import pytest

from talos import fingerprint as F


# ---- determinismo y variedad -------------------------------------------------------------------------------
def test_determinista_por_identidad():
    a = F.generate("acme", locale="es-CO")
    b = F.generate("acme", locale="es-CO")
    assert a == b                                        # misma identidad → misma huella SIEMPRE (frozen == por campos)


def test_hay_variedad_entre_identidades():
    huellas = {F.generate(f"id-{i}").user_agent + str(F.generate(f'id-{i}').screen) for i in range(50)}
    assert len(huellas) >= 2                             # no todas iguales


# ---- TODO lo generado es coherente (la propiedad central) -------------------------------------------------
@pytest.mark.parametrize("locale", ["en-US", "es-CO", "es-ES", "pt-BR", "en-GB", "fr-FR"])
def test_todo_lo_generado_es_coherente(locale):
    for i in range(30):
        fp = F.generate(f"id-{i}", locale=locale)
        assert F.is_coherent(fp), F.check_coherence(fp)


def test_todos_los_perfiles_generan_coherente():
    for prof in F.DEVICE_PROFILES:
        fp = F.generate("x", profile_key=prof.key)
        assert fp.profile_key == prof.key and F.is_coherent(fp)


# ---- coherencia geo --------------------------------------------------------------------------------------
def test_timezone_coherente_con_locale():
    assert F.generate("x", locale="es-CO").timezone == "America/Bogota"
    assert F.generate("x", locale="pt-BR").timezone == "America/Sao_Paulo"


def test_timezone_explicito_se_respeta_pero_el_validador_lo_juzga():
    fp = F.generate("x", locale="en-US", timezone="Europe/Madrid")   # el operador lo forzó
    assert fp.timezone == "Europe/Madrid"                            # generate HONRA lo explícito
    assert "geo incoherente" in " ".join(F.check_coherence(fp))      # ...pero check lo delata (Madrid ∉ en-US)


def test_locale_sin_mapa_cae_a_utc():
    fp = F.generate("x", locale="de-DE")                            # no está en LOCALE_TZ
    assert fp.timezone == "UTC"


# ---- el validador atrapa incoherencias inyectadas ---------------------------------------------------------
def test_platform_ua_incoherente():
    fp = F.generate("x", profile_key="win10-chrome")
    roto = replace(fp, platform="MacIntel")                        # Win UA + platform Mac
    assert any("platform" in p for p in F.check_coherence(roto))


def test_viewport_mayor_que_pantalla():
    fp = F.generate("x")
    roto = replace(fp, viewport=(fp.screen[0] + 100, fp.screen[1]))
    assert any("viewport" in p for p in F.check_coherence(roto))


def test_language_incoherente_con_locale():
    fp = F.generate("x", locale="es-CO")
    roto = replace(fp, languages=("ja-JP", "ja"))
    assert any("Accept-Language" in p for p in F.check_coherence(roto))


def test_hardware_y_webgl_implausibles():
    fp = F.generate("x")
    assert any("hardware_concurrency" in p for p in F.check_coherence(replace(fp, hardware_concurrency=999)))
    assert any("device_memory" in p for p in F.check_coherence(replace(fp, device_memory=7)))
    assert any("WebGL" in p for p in F.check_coherence(replace(fp, webgl_renderer="")))


# ---- opciones nativas de Playwright ----------------------------------------------------------------------
def test_context_options_solo_claves_nativas():
    opts = F.generate("x", locale="es-CO").context_options()
    assert set(opts) == {"user_agent", "locale", "timezone_id", "viewport", "screen", "device_scale_factor"}
    assert opts["viewport"]["width"] > 0 and opts["screen"]["height"] > 0
    assert opts["locale"] == "es-CO" and opts["timezone_id"] == "America/Bogota"


def test_profile_key_desconocido_lanza():
    with pytest.raises(ValueError):
        F.generate("x", profile_key="no-existe")
