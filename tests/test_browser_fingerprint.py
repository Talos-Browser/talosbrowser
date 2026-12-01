"""Tests del cableado de fingerprint en TalosBrowser (sigilo F7): coherencia por defecto y ANCLAJE al perfil.

Sin navegador ni red: se ejercitan las piezas PURAS —``_fingerprint_for`` (usa sólo ``self.config`` y el
filesystem vía ``tmp_path``) y el round-trip de serialización ``fp.json``— que no requieren arrancar Playwright.
"""
from dataclasses import replace

from talos.browser import TalosBrowser, _fingerprint_from_dict, _fingerprint_to_dict
from talos.config import Config
from talos.fingerprint import generate, is_coherent


def test_fp_dict_roundtrip_preserva_campos_y_tuplas():
    fp = generate("acme", locale="es-CO", profile_key="mac-chrome")
    back = _fingerprint_from_dict(_fingerprint_to_dict(fp))
    assert back == fp                                   # dataclass frozen: igualdad por valor
    assert isinstance(back.languages, tuple) and isinstance(back.screen, tuple) and isinstance(back.viewport, tuple)


def test_fp_from_dict_descarta_claves_desconocidas():
    fp = generate("x")
    d = _fingerprint_to_dict(fp)
    d["campo_de_otra_version"] = 123                    # una clave que el dataclass no conoce
    back = _fingerprint_from_dict(d)                    # no debe reventar
    assert back == fp


def test_defaults_incoherentes_se_corrigen_a_tz_del_locale(tmp_path):
    # Hallazgo media: Config() por defecto (locale='en-US', timezone='UTC') generaba un fp que su propio
    # check_coherence marca incoherente (UTC no casa con en-US). _fingerprint_for debe entregar uno COHERENTE.
    br = TalosBrowser(Config(storage_dir=tmp_path, locale="en-US", timezone="UTC", spoof_fingerprint=True))
    prof = br.profile_dir("acme")
    fp = br._fingerprint_for(prof, "acme")
    assert fp is not None and is_coherent(fp)           # coherente pese al UTC-con-en-US del config
    assert fp.timezone != "UTC"                         # se eligió un tz plausible del locale (no el UTC delator)


def test_tz_explicito_coherente_se_respeta(tmp_path):
    br = TalosBrowser(Config(storage_dir=tmp_path, locale="es-CO", timezone="America/Bogota",
                             spoof_fingerprint=True))
    fp = br._fingerprint_for(br.profile_dir("p"), "p")
    assert fp is not None and fp.timezone == "America/Bogota"   # tz coherente → intacto


def test_fp_se_ancla_al_perfil_y_no_cambia_con_el_locale(tmp_path):
    # Hallazgo media: el fp NO debe regenerarse desde config en cada corrida. Una vez anclado (fp.json), cambiar
    # config.locale NO debe mutar el UA/OS/GPU del perfil (continuidad de identidad / device-binding).
    cfg = Config(storage_dir=tmp_path, locale="en-US", timezone="UTC", spoof_fingerprint=True)
    br = TalosBrowser(cfg)
    prof = br.profile_dir("test1")
    fp1 = br._fingerprint_for(prof, "test1")
    assert (prof / "fp.json").exists()                  # se persistió el ancla

    # Cambiar el locale del config (antes re-tiraba el DeviceProfile Win32<->MacIntel<->Linux).
    br.config = replace(cfg, locale="es-CO")
    fp2 = br._fingerprint_for(prof, "test1")
    assert fp2 == fp1                                   # REUSA el anclado: mismo UA/platform/GPU pese al locale nuevo


def test_fp_json_ilegible_se_regenera(tmp_path):
    br = TalosBrowser(Config(storage_dir=tmp_path, spoof_fingerprint=True))
    prof = br.profile_dir("p")
    (prof / "fp.json").write_text("{ no es json", encoding="utf-8")
    fp = br._fingerprint_for(prof, "p")                 # ilegible → regenera sin romper
    assert fp is not None and is_coherent(fp)
