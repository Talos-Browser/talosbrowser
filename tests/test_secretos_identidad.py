"""Secretos e identidad: con ``Config.hide_identity``, el ``repr`` de ``SealedProfile`` y el error de un
perfil sellado con datos en claro al lado nombran el alias, no la identidad (el error llega a ``RunResult.error``). Sin
``hide_identity`` (nada anotado), igual que antes. Clave sintética; sin red."""
from __future__ import annotations

import base64
import json

import pytest

from talos.browser import profile_path_for
from talos.config import Config

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


# ---- 2. hide_identity: SealedProfile nombra el alias ------------------------------------------------------------------
def _clave():
    return base64.b64encode(b"\x07" * 32).decode("ascii")             # clave sintética de 32 bytes


def _perfil_oculto(tmp_path, nombre):
    prof = profile_path_for(Config(storage_dir=tmp_path / "st", hide_identity=True), nombre)   # anota el alias
    prof.mkdir(parents=True)
    return prof


def test_hide_identity_el_repr_de_sealedprofile_nombra_el_alias(tmp_path):
    from talos.sealedprofile import SealedProfile
    prof = _perfil_oculto(tmp_path, "cuenta_secreta_f6a")
    sp = SealedProfile(prof, identity="cuenta_secreta_f6a", key=_clave(), ram_dir=tmp_path / "ram")
    assert "cuenta_secreta_f6a" not in repr(sp) and prof.name in repr(sp)


def test_hide_identity_el_error_de_claro_junto_al_sellado_nombra_el_alias(tmp_path):
    from talos.sealedprofile import SEALED_NAME, SealedProfile, SealedProfileError
    prof = _perfil_oculto(tmp_path, "cuenta_secreta_f6b")
    (prof / SEALED_NAME).write_bytes(b"x")
    (prof / "Cookies").write_bytes(b"claro")                           # perfil en claro junto al sellado
    sp = SealedProfile(prof, identity="cuenta_secreta_f6b", key=_clave(), ram_dir=tmp_path / "ram")
    with pytest.raises(SealedProfileError) as e:
        sp._migrar()
    assert "cuenta_secreta_f6b" not in str(e.value) and prof.name in str(e.value)


def test_caso_bueno_sin_hide_identity_sealedprofile_nombra_la_identidad(tmp_path):
    from talos.sealedprofile import SEALED_NAME, SealedProfile, SealedProfileError
    prof = tmp_path / "st" / "cuenta_visible_f6"
    prof.mkdir(parents=True)
    (prof / SEALED_NAME).write_bytes(b"x")
    (prof / "Cookies").write_bytes(b"claro")
    sp = SealedProfile(prof, identity="cuenta_visible_f6", key=_clave(), ram_dir=tmp_path / "ram")
    assert "cuenta_visible_f6" in repr(sp)
    with pytest.raises(SealedProfileError) as e:
        sp._migrar()
    assert "cuenta_visible_f6" in str(e.value)
    assert json.dumps(str(e.value))                                    # mensaje serializable (va a RunResult.error)
