"""Un ``TSC1D`` (DPAPI de antes del atado) no abre por defecto, ni la primera vez.

Con el payload no se distingue un ``TSC1D`` propio de uno copiado de otra cuenta, así que falla cerrado:
``TALOS_DPAPI_REJECT_V1=0`` lo admite (migración consciente), ``migrate_v1`` / ``talos migrate-dpapi`` /
``SessionHost.migrate_dpapi_v1`` lo atan de una vez. Sin red ni Chromium; lo de DPAPI se omite fuera de Windows."""
from __future__ import annotations

import io
import logging
import os

import pytest
from _fake_pw import FakeContext

from talos import seal as SEAL
from talos import session_cookies as S
from talos.account import AccountSnapshot, _AccountStore
from talos.cli import main
from talos.concurrent import _seed_worker_profile  # noqa: F401  (el clon usa reseal_clone_dpapi)
from talos.profilelock import ProfileLock

SECRETO = "cookie-sintetica-i1-NO-DEBE-FILTRARSE-5e1a"
_ENTROPIA_V1 = b"TalosBrowser/session-cookies/v1"
_ENV = "TALOS_DPAPI_REJECT_V1"
solo_windows = pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")


@pytest.fixture(autouse=True)
def _entorno(monkeypatch):
    monkeypatch.delenv(_ENV, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)
    monkeypatch.setattr(S, "_V1_AVISADO", False)


@pytest.fixture
def talos_log():
    lg = logging.getLogger("talos")
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setLevel(logging.DEBUG)
    old = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    yield buf
    lg.removeHandler(h)
    lg.setLevel(old)


def _rec(value=SECRETO):
    return [{"cookie": {"name": "sesion", "value": value, "domain": "127.0.0.1", "path": "/", "expires": -1,
                        "httpOnly": True, "secure": False, "sameSite": "Lax"}, "seen_at": S._now()}]


def _snap(rev=1):
    return AccountSnapshot(records=({"name": "sid", "value": SECRETO, "domain": "127.0.0.1", "path": "/",
                                     "expires": -1},), rev=rev, epoch=1)


def _a_v1(raw: bytes, *, purpose: str, context: str) -> bytes:
    return b"TSC1D" + S._dpapi(S._unseal(raw, purpose=purpose, context=context), protect=True,
                               entropy=_ENTROPIA_V1)


def _sesion_v1(prof, *, desde=None):
    """``prof/.talos_session`` en TSC1D con la sesión de la carpeta ``desde`` (por defecto, la propia)."""
    prof.mkdir(parents=True, exist_ok=True)
    S.write_records(prof, _rec())
    raw = _a_v1((prof / S.SESSION_FILE).read_bytes(), purpose="session-cookies", context=prof.name)
    (prof / S.SESSION_FILE).write_bytes(raw)
    return raw


def _copia_de_otra(tmp_path, a="cuenta_a", b="cuenta_b"):
    """La sesión TSC1D de A copiada a la carpeta de B ANTES de que B la lea."""
    raw = _sesion_v1(tmp_path / a)
    (tmp_path / b).mkdir()
    (tmp_path / b / S.SESSION_FILE).write_bytes(raw)
    return raw


def _almacen_v1(tmp_path, nombre="cuenta_a"):
    st = _AccountStore(tmp_path / nombre, nombre)
    st.transact(lambda cur: _snap())
    st.path.write_bytes(_a_v1(st.path.read_bytes(), purpose="account", context=nombre))
    return st


# ---- por defecto no abre, ni la primera vez ------------------------------------------------------------------------
@solo_windows
def test_la_copia_tsc1d_de_otra_cuenta_no_abre_en_b_por_defecto(tmp_path, talos_log):
    raw = _copia_de_otra(tmp_path)
    ctx = FakeContext()
    assert S.SessionCookieKeeper(tmp_path / "cuenta_b", "cuenta_b", max_age_s=None).restore(ctx)["restored"] == 0
    assert not ctx.jar
    assert (tmp_path / "cuenta_b" / S.SESSION_FILE).read_bytes() == raw       # no se reescribió ni se borró
    with pytest.raises(S.SessionFileError, match="TSC1D"):
        S.read_records(tmp_path / "cuenta_b")
    assert SECRETO not in talos_log.getvalue()


@solo_windows
def test_el_tsc1d_propio_tampoco_abre_por_defecto_y_el_siguiente_guardado_lo_ata(tmp_path):
    prof = tmp_path / "cuenta_a"
    _sesion_v1(prof)
    assert S.SessionCookieKeeper(prof, "cuenta_a", max_age_s=None).restore(FakeContext())["restored"] == 0
    S.write_records(prof, _rec())
    assert (prof / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    assert S.read_records(prof)[0]["cookie"]["value"] == SECRETO


@solo_windows
def test_el_almacen_tsc1d_copiado_a_otra_cuenta_no_abre_por_defecto(tmp_path):
    st = _almacen_v1(tmp_path, "cuenta_a")
    otra = _AccountStore(tmp_path / "cuenta_b", "cuenta_b")
    otra.folder.mkdir()
    otra.path.write_bytes(st.path.read_bytes())
    assert otra.read() == AccountSnapshot()
    assert otra.path.read_bytes().startswith(b"TSC1D")              # nada se reescribe al rechazar


@solo_windows
@pytest.mark.parametrize("valor", ["0", "false", "no", "off", "OFF"])
def test_con_cero_abre_y_queda_atado(tmp_path, monkeypatch, valor):
    monkeypatch.setenv(_ENV, valor)
    _copia_de_otra(tmp_path)
    ctx = FakeContext()
    assert S.SessionCookieKeeper(tmp_path / "cuenta_b", "cuenta_b", max_age_s=None).restore(ctx)["restored"] == 1
    assert (tmp_path / "cuenta_b" / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    st = _almacen_v1(tmp_path, "cuenta_c")
    assert st.read().rev == 1 and st.path.read_bytes().startswith(b"TSC2D")


@solo_windows
def test_reseal_blob_y_el_clon_siguen_la_misma_regla(tmp_path, monkeypatch):
    raw = _sesion_v1(tmp_path / "base")
    with pytest.raises(S.SessionFileError, match="TSC1D"):
        S.reseal_blob(raw, source="base", target="otra")
    clon = tmp_path / "clon"
    clon.mkdir()
    (clon / S.SESSION_FILE).write_bytes(raw)
    assert S.reseal_clone_dpapi(clon, source="base", target="base#w1") is False
    assert (clon / S.SESSION_FILE).read_bytes() == raw
    monkeypatch.setenv(_ENV, "0")
    assert S.reseal_blob(raw, source="base", target="otra").startswith(b"TSC2D")
    assert S.reseal_clone_dpapi(clon, source="base", target="base#w1") is True
    assert (clon / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")


# ---- el aviso -------------------------------------------------------------------------------------------------------
@solo_windows
def test_el_aviso_sale_una_vez_por_proceso_y_sin_contenido(tmp_path, talos_log):
    raw = _copia_de_otra(tmp_path)
    for _ in range(3):
        S.SessionCookieKeeper(tmp_path / "cuenta_b", "cuenta_b", max_age_s=None).restore(FakeContext())
    log = talos_log.getvalue()
    assert log.count("se rechazó un archivo DPAPI") == 1
    assert _ENV in log and SECRETO not in log
    assert raw[5:20].hex() not in log


# ---- migrate_v1 -----------------------------------------------------------------------------------------------------
@solo_windows
def test_migrate_v1_ata_salta_el_que_esta_en_uso_y_no_toca_tsc2d(tmp_path):
    base = tmp_path / "perfiles"
    _sesion_v1(base / "ana")
    _sesion_v1(base / "luis")
    (base / "eva").mkdir()
    S.write_records(base / "eva", _rec())                                   # ya TSC2D
    antes = (base / "eva" / S.SESSION_FILE).read_bytes()
    uso = ProfileLock(base / "luis", "luis").acquire(0)
    try:
        informe = S.migrate_v1(base)
    finally:
        uso.release()
    assert informe == {"ana": "atado", "eva": "sin TSC1D", "luis": "en uso"}
    assert (base / "ana" / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    assert S.read_records(base / "ana")[0]["cookie"]["value"] == SECRETO
    assert (base / "eva" / S.SESSION_FILE).read_bytes() == antes
    assert (base / "luis" / S.SESSION_FILE).read_bytes().startswith(b"TSC1D")
    assert S.migrate_v1(base, ["ana", "luis", "nadie"]) == {"ana": "sin TSC1D", "luis": "atado", "nadie": "sin TSC1D"}


@solo_windows
def test_migrate_v1_no_recorre_las_carpetas_de_paso_del_import(tmp_path):
    base = tmp_path / "perfiles"
    _sesion_v1(base / "ana")
    _sesion_v1(base / ".ana.imp-0a1b2c3d")
    antes = (base / ".ana.imp-0a1b2c3d" / S.SESSION_FILE).read_bytes()
    assert S.migrate_v1(base) == {"ana": "atado"}
    assert (base / ".ana.imp-0a1b2c3d" / S.SESSION_FILE).read_bytes() == antes


def test_migrate_v1_fuera_de_windows_o_sin_dpapi_no_hace_nada(tmp_path, monkeypatch):
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    (tmp_path / "ana").mkdir()
    (tmp_path / "ana" / S.SESSION_FILE).write_bytes(b"TSC1D" + b"\x01" * 40)
    assert S.migrate_v1(tmp_path) == {"ana": "sin TSC1D"}
    assert (tmp_path / "ana" / S.SESSION_FILE).read_bytes() == b"TSC1D" + b"\x01" * 40


def test_migrate_v1_de_un_blob_ilegible_informa_el_error_sin_contenido(tmp_path):
    if os.name != "nt":
        pytest.skip("DPAPI solo existe en Windows")
    (tmp_path / "ana").mkdir()
    (tmp_path / "ana" / S.SESSION_FILE).write_bytes(b"TSC1D" + b"\x01" * 40)
    informe = S.migrate_v1(tmp_path)
    assert informe["ana"].startswith("error: ") and (tmp_path / "ana" / S.SESSION_FILE).read_bytes()[:5] == b"TSC1D"


@solo_windows
def test_el_almacen_de_la_cuenta_se_migra_con_su_metodo(tmp_path):
    from talos.account import SessionHost
    host = SessionHost("cuenta_a", storage_dir=tmp_path, check_url="http://127.0.0.1:9/",
                       login_when=lambda r: False, login=lambda ctx: None)
    try:
        st = host._store
        st.transact(lambda cur: _snap())
        st.path.write_bytes(_a_v1(st.path.read_bytes(), purpose="account", context="cuenta_a"))
        assert host.snapshot() == AccountSnapshot()
        assert host.migrate_dpapi_v1() == "atado"
        assert host.snapshot().rev == 1 and st.path.read_bytes().startswith(b"TSC2D")
        assert host.migrate_dpapi_v1() == "sin TSC1D"
    finally:
        host.close()


# ---- CLI ------------------------------------------------------------------------------------------------------------
@solo_windows
def test_cli_migrate_dpapi(tmp_path, capsys):
    base = tmp_path / "perfiles"
    _sesion_v1(base / "ana")
    _sesion_v1(base / "luis")
    main(["migrate-dpapi", str(base), "--identity", "ana"])
    out = capsys.readouterr().out
    assert "ana: atado" in out and "luis" not in out and SECRETO not in out
    main(["migrate-dpapi", str(base)])
    out = capsys.readouterr().out
    assert "ana: sin TSC1D" in out and "luis: atado" in out


@solo_windows
def test_cli_migrate_dpapi_con_hide_identity(tmp_path, capsys):
    from talos.session import _carpeta
    base = tmp_path / "perfiles"
    d = _carpeta(base, "ana", True, None)
    assert d.name != "ana"
    _sesion_v1(d)
    main(["migrate-dpapi", str(base), "--identity", "ana"])
    assert "ana: sin TSC1D" in capsys.readouterr().out          # sin la opción, busca la carpeta «ana»
    main(["migrate-dpapi", str(base), "--identity", "ana", "--hide-identity"])
    assert "ana: atado" in capsys.readouterr().out
    assert (d / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")


def test_cli_migrate_dpapi_sin_perfiles(tmp_path, capsys):
    main(["migrate-dpapi", str(tmp_path / "vacio")])
    assert "No hay perfiles" in capsys.readouterr().out
