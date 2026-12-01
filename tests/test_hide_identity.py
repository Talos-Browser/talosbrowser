"""Con ``Config.hide_identity`` los mensajes de error y el ``repr`` nombran el alias, no la identidad.

Los logs de Talos ya la nombraban con su alias, pero ``ProfileInUseError`` (que el runner copia en ``RunResult.error``
y de ahí a la DLQ), ``SealedProfileError``, el ``ValueError`` de ``SessionHost.shared`` y el ``repr`` de
``SessionHost``/``Account`` llevaban el nombre real. Sin ``hide_identity`` (nada anotado) todo sigue igual."""
from __future__ import annotations

import pytest

from talos.browser import profile_path_for
from talos.config import Config
from talos.profilelock import ProfileInUseError, ProfileLock

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


def _oculta(tmp_path, nombre):
    prof = profile_path_for(Config(storage_dir=tmp_path / "st", hide_identity=True), nombre)   # anota el alias
    prof.mkdir(parents=True)
    return prof


def test_profile_in_use_nombra_el_alias(tmp_path):
    prof = _oculta(tmp_path, "cuenta_secreta_f4a")
    with ProfileLock(prof, "cuenta_secreta_f4a"):
        with pytest.raises(ProfileInUseError) as e:
            ProfileLock(prof, "cuenta_secreta_f4a").acquire(0)
    assert "cuenta_secreta_f4a" not in str(e.value) and prof.name in str(e.value)
    assert e.value.identity == "cuenta_secreta_f4a"                 # el atributo sigue siendo la de quien llamó


def test_perfil_sellado_nombra_el_alias(tmp_path):
    from talos.sealedprofile import SEALED_NAME, SealedProfileError, refuse_if_sealed
    prof = _oculta(tmp_path, "cuenta_secreta_f4b")
    (prof / SEALED_NAME).write_bytes(b"x")
    with pytest.raises(SealedProfileError) as e:
        refuse_if_sealed(prof, "cuenta_secreta_f4b")
    assert "cuenta_secreta_f4b" not in str(e.value) and prof.name in str(e.value)


def test_session_host_repr_y_error_nombran_el_alias(tmp_path):
    from talos.account import Account, SessionHost
    prof = _oculta(tmp_path, "cuenta_secreta_f4c")
    kw = dict(storage_dir=tmp_path / "st", check_url="http://127.0.0.1:9/", login_when="never",
              folder_name=prof.name, http_check=False)
    h = SessionHost.shared("cuenta_secreta_f4c", **kw)
    try:
        assert "cuenta_secreta_f4c" not in repr(h) and prof.name in repr(h)
        assert "cuenta_secreta_f4c" not in repr(Account(h, None))
        with pytest.raises(ValueError) as e:
            SessionHost.shared("cuenta_secreta_f4c", **{**kw, "max_concurrent": 2})
        assert "cuenta_secreta_f4c" not in str(e.value) and prof.name in str(e.value)
    finally:
        h.close()


def test_caso_bueno_sin_hide_identity_el_mensaje_nombra_la_identidad(tmp_path):
    prof = tmp_path / "st" / "cuenta_visible_f4"
    prof.mkdir(parents=True)
    with ProfileLock(prof, "cuenta_visible_f4"):
        with pytest.raises(ProfileInUseError) as e:
            ProfileLock(prof, "cuenta_visible_f4").acquire(0)
    assert "'cuenta_visible_f4'" in str(e.value)
