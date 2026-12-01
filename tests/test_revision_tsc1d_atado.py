"""Revisión hostil del TSC1D atado (el ``TSC1D`` atado en la primera lectura y la sesión re-sellada al importar).

A. La reescritura del ``TSC1D`` del almacén de una cuenta fuera de :meth:`_AccountStore.transact` toma el candado SIN
   esperar. Si el SO no deja tomarlo (``OSError``: carpeta de solo lectura, archivo en borrado, acceso denegado), la
   lectura tiene que seguir dando la foto: reatar es un extra, y ``rebind_v1`` promete que un fallo no tumba la
   lectura.
B. Zips hostiles para :func:`import_profile`: un manifiesto que nombra a otra identidad, la sesión fuera de la raíz o
   repetida, un manifiesto de perfil no sellado dentro de un zip sellado.
C. ``hide_identity``: el alias como origen y como destino.
D. Lo que queda tras un corte: el temporal de la reescritura lo borra la limpieza de cada almacén.
E. POSIX: la sesión re-sellada al importar queda 0600 y es del usuario que importa.

Sin red ni Chromium. Lo de DPAPI se omite fuera de Windows; lo del AES corre en todos los SO."""
from __future__ import annotations

import io
import json
import logging
import os
import time
import zipfile

import pytest
from _fake_pw import FakeContext

from talos import seal as SEAL
from talos import session_cookies as S
from talos.account import AccountSnapshot, _AccountStore
from talos.browser import profile_path_for
from talos.config import Config
from talos.httpcache import HttpCache
from talos.profilelock import ProfileLock
from talos.session import export_profile, import_profile
from talos.session_cookies import SessionFileError

SECRETO_A = "cookie-sintetica-r3-A-NO-DEBE-FILTRARSE-41d7"
SECRETO_B = "cookie-sintetica-r3-B-NO-DEBE-FILTRARSE-8e03"
_ENTROPIA_V1 = b"TalosBrowser/session-cookies/v1"       # la fija de antes (literal: no depende de la constante)
solo_windows = pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")


@pytest.fixture(autouse=True)
def _sin_entorno(monkeypatch):
    monkeypatch.setenv(S.ENV_REJECT_V1, "0")   # por defecto un TSC1D no abre; aquí se mide la migración consciente
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)


@pytest.fixture(params=["dpapi", "aes"])
def modo(request, monkeypatch):
    """``dpapi``: Windows tal cual (se omite en los demás SO). ``aes``: sin DPAPI y con clave, como en Linux."""
    if request.param == "dpapi":
        if os.name != "nt":
            pytest.skip("DPAPI solo existe en Windows")
    else:
        monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
        monkeypatch.setattr(SEAL, "_AVISADOS", set())
        monkeypatch.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    return request.param


@pytest.fixture
def talos_log():
    """El logger ``talos`` no propaga al raíz: se captura aparte."""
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


def _rec(value):
    return [{"cookie": {"name": "sesion", "value": value, "domain": "127.0.0.1", "path": "/", "expires": -1,
                        "httpOnly": True, "secure": False, "sameSite": "Lax"}, "seen_at": S._now()}]


def _a_v1(raw: bytes, *, purpose: str, context: str) -> bytes:
    """El mismo contenido en el formato de antes del atado: ``TSC1D`` + DPAPI con la entropía fija."""
    return b"TSC1D" + S._dpapi(S._unseal(raw, purpose=purpose, context=context), protect=True,
                               entropy=_ENTROPIA_V1)


def _almacen_v1(tmp_path, nombre="cuenta_a"):
    st = _AccountStore(tmp_path / nombre, nombre)
    st.transact(lambda cur: AccountSnapshot(records=({"name": "sid", "value": SECRETO_A, "domain": "127.0.0.1",
                                                      "path": "/", "expires": -1},), rev=1, epoch=1))
    st.path.write_bytes(_a_v1(st.path.read_bytes(), purpose="account", context=nombre))
    return st


def _perfil(storage, ident, value, cfg=None):
    prof = profile_path_for(cfg, ident) if cfg is not None else storage / ident
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "Preferences").write_text("{}")
    S.write_records(prof, _rec(value))
    return prof


def _zip(destino, entradas):
    """Zip a mano con ``entradas`` (lista de pares nombre-bytes, en ese orden; se admiten nombres repetidos)."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")                     # «Duplicate name»: es lo que se prueba
        with zipfile.ZipFile(destino, "w") as z:
            for n, datos in entradas:
                z.writestr(n, datos)
    return destino


def _manifiesto(contexto):
    return json.dumps({"format": 1, "context": contexto}).encode()


# ---- A. el candado oportunista no tumba la lectura --------------------------------------------------------------
@solo_windows
def test_leer_un_almacen_tsc1d_no_falla_si_el_so_no_deja_tomar_el_candado(tmp_path, monkeypatch, talos_log):
    """Fuera de ``transact`` la reescritura toma el candado del almacén sin esperar. Si el SO no deja (aquí un
    ``PermissionError`` como el de una carpeta de solo lectura o un archivo en borrado), la lectura da la foto igual y
    el archivo queda como estaba; antes subía el ``PermissionError`` y ``read()`` (``SessionHost.peek``, ``lease``...)
    fallaba por un extra."""
    st = _almacen_v1(tmp_path)
    viejo = st.path.read_bytes()

    def _sin_permiso(self):
        raise PermissionError(13, "Acceso denegado", str(self.path))

    real = ProfileLock._try_acquire
    monkeypatch.setattr(ProfileLock, "_try_acquire", _sin_permiso)
    snap = st.read()
    assert snap.rev == 1 and snap.records[0]["value"] == SECRETO_A
    assert st.path.read_bytes() == viejo                            # sin candado no se reescribe
    assert SECRETO_A not in talos_log.getvalue() and str(tmp_path) not in talos_log.getvalue()
    monkeypatch.setattr(ProfileLock, "_try_acquire", real)
    assert st.read().rev == 1 and st.path.read_bytes().startswith(b"TSC2D")   # con el candado libre, se ata


# ---- B. zips hostiles --------------------------------------------------------------------------------------------
def test_manifiesto_con_otra_identidad_no_abre_la_sesion_ajena(modo, tmp_path, talos_log):
    """El zip lleva la sesión de B y un manifiesto que dice «A»: al importar como C no se puede abrir como A (va atada
    a B), así que se deja como viene y en C no abre. Con «C» en el manifiesto (el mismo destino) tampoco."""
    _perfil(tmp_path / "s1", "A", SECRETO_A)
    prof_b = _perfil(tmp_path / "s1", "B", SECRETO_B)
    sesion_b = (prof_b / S.SESSION_FILE).read_bytes()
    for i, contexto in enumerate(("A", "C")):
        z = _zip(tmp_path / f"h{i}.zip", [("Preferences", b"{}"), (S.SESSION_FILE, sesion_b),
                                          (".talos_export.json", _manifiesto(contexto))])
        dest = import_profile(tmp_path / f"s{i + 2}", "C", z)
        assert (dest / S.SESSION_FILE).read_bytes() == sesion_b
        with pytest.raises(SessionFileError):
            S.read_records(dest)
        assert S.SessionCookieKeeper(dest, "C", max_age_s=None).restore(FakeContext())["restored"] == 0
    texto = talos_log.getvalue()
    assert "profile_import_session_not_resealed" in texto
    assert SECRETO_A not in texto and SECRETO_B not in texto


def test_sesion_fuera_de_la_raiz_no_se_resella_ni_abre(modo, tmp_path):
    """Solo ``.talos_session`` en la raíz es la sesión. Una en una subcarpeta, o la raíz escrita como
    ``./.talos_session``, se copia como viene: atada a A, en C no abre (nunca se re-sella lo que no es la sesión)."""
    sesion_a = (_perfil(tmp_path / "s1", "A", SECRETO_A) / S.SESSION_FILE).read_bytes()
    z = _zip(tmp_path / "h.zip", [("Preferences", b"{}"), ("sub/" + S.SESSION_FILE, sesion_a),
                                  (".talos_export.json", _manifiesto("A"))])
    dest = import_profile(tmp_path / "s2", "C", z)
    assert not (dest / S.SESSION_FILE).exists() and S.read_records(dest) == []
    assert (dest / "sub" / S.SESSION_FILE).read_bytes() == sesion_a
    z = _zip(tmp_path / "h2.zip", [("Preferences", b"{}"), ("./" + S.SESSION_FILE, sesion_a),
                                   (".talos_export.json", _manifiesto("A"))])
    dest = import_profile(tmp_path / "s3", "C", z)
    assert (dest / S.SESSION_FILE).read_bytes() == sesion_a
    with pytest.raises(SessionFileError):
        S.read_records(dest)


def test_sesion_repetida_en_el_zip_no_cuela_la_primera(modo, tmp_path):
    """Dos ``.talos_session`` en el zip (la de B y luego la de A, manifiesto «A»): se re-sella la que ``zipfile``
    lee (la última) y esa misma se escribe en las dos pasadas; lo de B nunca llega al destino."""
    sesion_a = (_perfil(tmp_path / "s1", "A", SECRETO_A) / S.SESSION_FILE).read_bytes()
    sesion_b = (_perfil(tmp_path / "s1", "B", SECRETO_B) / S.SESSION_FILE).read_bytes()
    z = _zip(tmp_path / "h.zip", [(S.SESSION_FILE, sesion_b), ("Preferences", b"{}"), (S.SESSION_FILE, sesion_a),
                                  (".talos_export.json", _manifiesto("A"))])
    dest = import_profile(tmp_path / "s2", "C", z)
    assert [r["cookie"]["value"] for r in S.read_records(dest)] == [SECRETO_A]
    assert (dest / S.SESSION_FILE).read_bytes() not in (sesion_a, sesion_b)


def test_manifiesto_de_perfil_no_sellado_en_un_zip_sellado_se_rechaza(modo, tmp_path):
    """Un zip con ``.talos_profile`` y un manifiesto con ``context`` (el del perfil no sellado) no se importa: el
    sellado exige ``sealed_context``. Nada se crea en el destino."""
    from talos.sealedprofile import SealedProfileError
    sesion_a = (_perfil(tmp_path / "s1", "A", SECRETO_A) / S.SESSION_FILE).read_bytes()
    z = _zip(tmp_path / "h.zip", [(".talos_profile", b"TSPx" + b"\0" * 64), (S.SESSION_FILE, sesion_a),
                                  (".talos_export.json", _manifiesto("A"))])
    with pytest.raises(SealedProfileError, match="manifiesto"):
        import_profile(tmp_path / "s2", "C", z)
    assert not (tmp_path / "s2" / "C").exists()


# ---- C. hide_identity: el alias como origen y como destino ---------------------------------------------------------
def test_alias_como_origen_y_como_destino(modo, tmp_path):
    """Del alias de «a» al alias de «b» en el MISMO almacén (y al nombre llano «c»): la sesión se re-sella para cada
    carpeta, el navegador la repone allí y en la carpeta de origen la copia no abre."""
    cfg = Config(storage_dir=tmp_path / "s1", hide_identity=True)
    prof_a = _perfil(tmp_path / "s1", "a", SECRETO_A, cfg=cfg)
    z = export_profile(tmp_path / "s1", "a", tmp_path / "p.zip", include_session=True, hide_identity=True)
    dest_b = import_profile(tmp_path / "s1", "b", z, hide_identity=True)
    assert dest_b == profile_path_for(cfg, "b") and dest_b.name != prof_a.name
    dest_c = import_profile(tmp_path / "s1", "c", z)
    assert dest_c.name == "c"
    for dest, ident in ((dest_b, "b"), (dest_c, "c")):
        assert S.SessionCookieKeeper(dest, ident, max_age_s=None).restore(FakeContext())["restored"] == 1
        copia = tmp_path / "copias" / prof_a.name
        copia.mkdir(parents=True, exist_ok=True)
        (copia / S.SESSION_FILE).write_bytes((dest / S.SESSION_FILE).read_bytes())
        with pytest.raises(SessionFileError):
            S.read_records(copia)
    assert S.read_records(prof_a)[0]["cookie"]["value"] == SECRETO_A     # el origen sigue con la suya


# ---- D. lo que queda tras un corte ----------------------------------------------------------------------------------
@solo_windows
def test_el_temporal_de_la_reescritura_lo_borra_la_limpieza_de_cada_almacen(tmp_path, monkeypatch):
    """Un proceso muerto entre escribir el temporal y publicarlo deja el temporal. Se le da el nombre que pone
    ``rebind_v1`` en cada sitio y se comprueba que la limpieza de ese sitio lo reconoce y lo borra."""
    nombres: list = []
    real = S.reemplazar

    def _corte(tmp, destino, plazo_s=None):
        nombres.append((os.path.basename(tmp), os.path.dirname(tmp)))
        raise OSError("corte simulado")

    monkeypatch.setattr(S, "reemplazar", _corte)
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec(SECRETO_A))
    (prof / S.SESSION_FILE).write_bytes(_a_v1((prof / S.SESSION_FILE).read_bytes(), purpose="session-cookies",
                                              context="id1"))
    S.read_records(prof, rebind=True)
    st = _almacen_v1(tmp_path)
    st.read()
    c = HttpCache(tmp_path / "hc")
    clave = "b" * 64
    assert c.guardar(clave, url="http://ejemplo.invalid/x", cuerpo=b"x", headers={}, etag='"1"', last_modified=None,
                     vary={})
    p = tmp_path / "hc" / f"{clave}.meta"
    p.write_bytes(_a_v1(p.read_bytes(), purpose="http-cache", context=p.name))
    assert c.buscar(clave) is not None
    monkeypatch.setattr(S, "reemplazar", real)
    assert len(nombres) == 3
    viejo = time.time() - 3600
    for nombre, carpeta in nombres:                       # lo que dejaría el proceso muerto
        t = os.path.join(carpeta, nombre)
        with open(t, "wb") as f:
            f.write(b"TSC2D-a-medias")
        os.utime(t, (viejo, viejo))
    assert S.cleanup_stale_tmp(prof) == 1
    st._limpiar_temporales()
    c._recortar()
    for nombre, carpeta in nombres:
        assert not os.path.exists(os.path.join(carpeta, nombre)), nombre


# ---- E. POSIX: permisos y dueño de lo importado --------------------------------------------------------------------
@pytest.mark.skipif(os.name == "nt", reason="permisos y dueño POSIX")
def test_posix_la_sesion_resellada_queda_0600_y_del_usuario(modo, tmp_path):
    viejo = os.umask(0o022)
    try:
        _perfil(tmp_path / "s1", "A", SECRETO_A)
        z = export_profile(tmp_path / "s1", "A", tmp_path / "p.zip", include_session=True)
        dest = import_profile(tmp_path / "s2", "C", z)
        st = os.stat(dest / S.SESSION_FILE)
        assert st.st_mode & 0o777 == 0o600 and st.st_uid == os.getuid()
        os.chmod(dest / S.SESSION_FILE, 0o644)                      # overwrite=True sobre una 0644: vuelve a 0600
        assert import_profile(tmp_path / "s2", "C", z, overwrite=True) == dest
        assert os.stat(dest / S.SESSION_FILE).st_mode & 0o777 == 0o600
        assert S.read_records(dest)[0]["cookie"]["value"] == SECRETO_A
    finally:
        os.umask(viejo)
