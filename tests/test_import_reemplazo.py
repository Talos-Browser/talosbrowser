"""Tres bordes de ``import_profile``.

1. ``overwrite=True`` REEMPLAZA el perfil (antes escribía el zip encima y dejaba lo que el zip no trae: la sesión vieja,
   las bases de Chromium, ``.talos_state``; estado de otra cuenta en el perfil importado). Ahora se arma al lado y se
   cambia de lugar con la carpeta vieja, con el candado del perfil tomado.
2. ``.talos_state`` (``browser_model="shared"``) se re-sella para la carpeta de destino si el nombre cambia.
3. En un zip sellado, la ``.talos_session`` con DPAPI (atada a la carpeta de origen) se re-sella para el destino.

Sin red ni Chromium. Lo de DPAPI se omite fuera de Windows; lo del AES corre en todos los SO."""
from __future__ import annotations

import io
import logging
import os
import zipfile
from pathlib import Path

import pytest

from talos import seal as SEAL
from talos import session as SES
from talos import session_cookies as S
from talos import shared_state as SS
from talos.profilelock import GEN_NAME, ProfileInUseError, ProfileLock
from talos.session import export_profile, import_profile

SECRETO = "cookie-sintetica-h5-NO-DEBE-FILTRARSE-3b7d"
VIEJO = "estado-viejo-h5-DE-OTRA-CUENTA-51aa"


@pytest.fixture(autouse=True)
def _sin_entorno(monkeypatch):
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)


@pytest.fixture(params=["dpapi", "aes"])
def modo(request, monkeypatch):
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


def _estado(value):
    return {"cookies": [{"name": "k", "value": value, "domain": "127.0.0.1", "path": "/", "expires": 4102444800,
                         "httpOnly": False, "secure": False, "sameSite": "Lax"}], "origins": []}


def _perfil(storage: Path, nombre: str, *, valor="uno", sesion=True, estado=False, extra=()):
    prof = storage / nombre
    (prof / "Default").mkdir(parents=True, exist_ok=True)
    (prof / "Default" / "Cookies").write_text(f"cookies-{valor}")
    (prof / "Local State").write_text(f"{{\"v\": \"{valor}\"}}")
    if sesion:
        S.write_records(prof, _rec(valor))
    if estado:
        SS.write_state(prof, _estado(valor))
    for rel in extra:
        (prof / rel).parent.mkdir(parents=True, exist_ok=True)
        (prof / rel).write_text("x")
    return prof


def _arbol(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in sorted(d.rglob("*"))
            if p.is_file() and p.name not in (".talos.lock", GEN_NAME)}      # candado y ficha del cambio


def _hermanas(storage: Path) -> list:
    """Lo que hay en ``storage`` salvo el candado hermano ``.<carpeta>.cambio`` (no se borra nunca, como
    ``.talos.lock``)."""
    return sorted(p.name for p in storage.iterdir() if not p.name.endswith(".cambio"))


# ---- 1. overwrite=True reemplaza ---------------------------------------------------------------------------------
def test_overwrite_un_zip_sin_sesion_no_deja_la_sesion_vieja(tmp_path):
    _perfil(tmp_path / "o", "a", valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip", include_session=True)
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO, sesion=True, estado=True)
    assert (dest / S.SESSION_FILE).exists()
    assert import_profile(tmp_path / "d", "a", z, overwrite=True) == dest
    assert not (dest / S.SESSION_FILE).exists() and not (dest / SS.STATE_FILE).exists()
    assert (dest / "Default" / "Cookies").read_text() == "cookies-nuevo"


def test_overwrite_lo_que_el_zip_no_trae_desaparece(tmp_path):
    _perfil(tmp_path / "o", "a", valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO, extra=("Default/Extra.db", "Otra/cosa.bin", ".talos_learned/z.json"))
    import_profile(tmp_path / "d", "a", z, overwrite=True)
    assert sorted(_arbol(dest)) == ["Default/Cookies", "Local State"]
    assert VIEJO not in (dest / "Local State").read_text()
    assert _hermanas(tmp_path / "d") == ["a"]                        # sin carpetas temporales ni la vieja


def test_overwrite_sin_destino_o_vacio_importa_como_siempre(tmp_path):
    _perfil(tmp_path / "o", "a", valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    d1 = import_profile(tmp_path / "d1", "a", z, overwrite=True)
    (tmp_path / "d2" / "a").mkdir(parents=True)
    d2 = import_profile(tmp_path / "d2", "a", z, overwrite=True)
    assert _arbol(d1) == _arbol(d2) and (d1 / "Local State").exists()


def test_overwrite_false_sigue_igual(tmp_path):
    _perfil(tmp_path / "o", "a", valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO)
    antes = _arbol(dest)
    with pytest.raises(FileExistsError):
        import_profile(tmp_path / "d", "a", z)
    assert _arbol(dest) == antes


def test_overwrite_un_corte_en_el_cambio_deja_el_perfil_viejo_entero(tmp_path, monkeypatch):
    _perfil(tmp_path / "o", "a", valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO, estado=True)
    antes = _arbol(dest)
    real = os.replace
    llamadas = []

    def falla_el_segundo(a, b):
        llamadas.append((a, b))
        if len(llamadas) == 2:                                      # nueva → su sitio: ya se había apartado la vieja
            raise OSError("corte simulado")
        return real(a, b)

    monkeypatch.setattr(SES.os, "replace", falla_el_segundo)
    with pytest.raises(OSError, match="corte simulado"):
        import_profile(tmp_path / "d", "a", z, overwrite=True)
    monkeypatch.undo()
    assert len(llamadas) >= 2
    assert _arbol(dest) == antes                                    # la vieja, entera
    assert _hermanas(tmp_path / "d") == ["a"]


def test_overwrite_un_corte_armando_la_nueva_deja_la_vieja_entera(tmp_path, monkeypatch):
    _perfil(tmp_path / "o", "a", valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO)
    antes = _arbol(dest)

    def cae(*a, **k):
        raise OSError("disco lleno simulado")

    monkeypatch.setattr(SES, "_extraer", cae)
    with pytest.raises(OSError, match="disco lleno"):
        import_profile(tmp_path / "d", "a", z, overwrite=True)
    assert _arbol(dest) == antes and _hermanas(tmp_path / "d") == ["a"]


def test_overwrite_funciona_dos_veces_seguidas_y_suelta_el_candado(tmp_path):
    for valor in ("uno", "dos"):
        _perfil(tmp_path / "o", "a", valor=valor, sesion=False)
        z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
        dest = _perfil(tmp_path / "d", "a", valor=VIEJO) if valor == "uno" else tmp_path / "d" / "a"
        import_profile(tmp_path / "d", "a", z, overwrite=True)
        assert (dest / "Default" / "Cookies").read_text() == f"cookies-{valor}"
        ProfileLock(dest, "a").acquire(0).release()                 # el candado quedó libre


def test_overwrite_con_el_perfil_en_uso_da_profile_in_use_y_no_toca_nada(tmp_path):
    _perfil(tmp_path / "o", "a", valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO, estado=True)
    antes = _arbol(dest)
    lock = ProfileLock(dest, "a").acquire(0)
    try:
        with pytest.raises(ProfileInUseError):
            import_profile(tmp_path / "d", "a", z, overwrite=True)
    finally:
        lock.release()
    assert _arbol(dest) == antes and _hermanas(tmp_path / "d") == ["a"]


def test_overwrite_con_hide_identity_reemplaza_la_carpeta_alias(tmp_path):
    ao = SES._carpeta(tmp_path / "o", "cuenta", True, None).name      # el alias depende de la sal de cada storage
    ad = SES._carpeta(tmp_path / "d", "cuenta", True, None).name
    assert ao != "cuenta" and ad != "cuenta"
    _perfil(tmp_path / "o", ao, valor="nuevo", sesion=False)
    z = export_profile(tmp_path / "o", "cuenta", tmp_path / "p.zip", hide_identity=True)
    dest = _perfil(tmp_path / "d", ad, valor=VIEJO, estado=True)
    assert import_profile(tmp_path / "d", "cuenta", z, overwrite=True, hide_identity=True) == dest
    assert sorted(_arbol(dest)) == ["Default/Cookies", "Local State"]
    assert [n for n in _hermanas(tmp_path / "d") if n != ".talos_names"] == [ad]


# ---- 1 (sellado). overwrite=True sobre un perfil sellado --------------------------------------------------------
@pytest.fixture
def clave(monkeypatch):
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    monkeypatch.setattr(SEAL, "_AVISADOS", set())
    return SEAL.generate_key()


def _sellada(storage: Path, nombre: str, clave, *, valor: bytes, sesion=False):
    from talos.sealedprofile import SealedProfile
    prof = storage / nombre
    prof.mkdir(parents=True, exist_ok=True)
    ram = storage.parent / f"ram_{nombre}"
    ram.mkdir(exist_ok=True)
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    (sp.open() / "x").write_bytes(valor)
    sp.close()
    if sesion:
        S.write_records(prof, _rec(valor.decode()), key=clave)
    return prof


def test_overwrite_sellado_reemplaza_y_no_deja_lo_viejo(tmp_path, clave):
    _sellada(tmp_path / "o", "a", clave, valor=b"nuevo")
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _sellada(tmp_path / "d", "a", clave, valor=b"viejo", sesion=True)
    SS.write_state(dest, _estado(VIEJO), key=clave)
    (dest / "claro.txt").write_text("de otra cuenta")
    import_profile(tmp_path / "d", "a", z, overwrite=True, seal_key=clave)
    # En POSIX la carpeta nueva lleva el mismo inodo del candado (enlace duro): queda como en un import sin overwrite
    assert sorted(p.name for p in dest.iterdir() if p.name not in (".talos.lock", GEN_NAME)) == [".talos_profile"]
    assert _hermanas(tmp_path / "d") == ["a"]
    ProfileLock(dest, "a").acquire(0).release()


def test_overwrite_sellado_con_otra_clave_falla_sin_tocar_el_destino(tmp_path, clave):
    from talos.sealedprofile import SealedProfileError
    _sellada(tmp_path / "o", "a", clave, valor=b"nuevo")
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _sellada(tmp_path / "d", "a", clave, valor=b"viejo", sesion=True)
    antes = _arbol(dest)
    with pytest.raises(SealedProfileError):
        import_profile(tmp_path / "d", "a", z, overwrite=True, seal_key=SEAL.generate_key())
    assert _arbol(dest) == antes and _hermanas(tmp_path / "d") == ["a"]


def test_overwrite_sellado_en_uso_da_profile_in_use(tmp_path, clave):
    _sellada(tmp_path / "o", "a", clave, valor=b"nuevo")
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    dest = _sellada(tmp_path / "d", "a", clave, valor=b"viejo")
    antes = _arbol(dest)
    lock = ProfileLock(dest, "a").acquire(0)
    try:
        with pytest.raises(ProfileInUseError):
            import_profile(tmp_path / "d", "a", z, overwrite=True, seal_key=clave)
    finally:
        lock.release()
    assert _arbol(dest) == antes


# ---- 2. .talos_state con otro nombre -----------------------------------------------------------------------------
def test_el_export_anota_el_manifiesto_si_viaja_el_estado(tmp_path):
    _perfil(tmp_path / "o", "a", sesion=False, estado=True)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    with zipfile.ZipFile(z) as zf:
        assert SS.STATE_FILE in zf.namelist() and SES._MANIFIESTO in zf.namelist()
        assert zf.read(SES._MANIFIESTO) == b'{"format": 1, "context": "a"}'


def test_el_export_sin_sesion_ni_estado_no_lleva_manifiesto(tmp_path):
    _perfil(tmp_path / "o", "a", sesion=False)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    assert SES._MANIFIESTO not in zipfile.ZipFile(z).namelist()


def test_el_estado_importado_con_otro_nombre_se_resella_y_abre(modo, tmp_path):
    _perfil(tmp_path / "o", "id1", valor="uno", sesion=False, estado=True)
    z = export_profile(tmp_path / "o", "id1", tmp_path / "p.zip")
    dest = import_profile(tmp_path / "d", "id2", z)
    assert SS.read_state(dest)["cookies"][0]["value"] == "uno"
    assert SES._MANIFIESTO not in {p.name for p in dest.iterdir()}


def test_el_estado_importado_con_overwrite_y_otro_nombre_tambien_abre(modo, tmp_path):
    _perfil(tmp_path / "o", "id1", valor="nuevo", sesion=True, estado=True)
    z = export_profile(tmp_path / "o", "id1", tmp_path / "p.zip", include_session=True)
    dest = _perfil(tmp_path / "d", "id2", valor=VIEJO, estado=True)
    import_profile(tmp_path / "d", "id2", z, overwrite=True)
    assert SS.read_state(dest)["cookies"][0]["value"] == "nuevo"
    assert S.read_records(dest)[0]["cookie"]["value"] == "nuevo"


def test_el_estado_con_el_mismo_nombre_se_copia_tal_cual(modo, tmp_path):
    _perfil(tmp_path / "o", "id1", valor="uno", sesion=False, estado=True)
    z = export_profile(tmp_path / "o", "id1", tmp_path / "p.zip")
    dest = import_profile(tmp_path / "d", "id1", z)
    assert (dest / SS.STATE_FILE).read_bytes() == (tmp_path / "o" / "id1" / SS.STATE_FILE).read_bytes()


def test_el_estado_que_no_abre_se_deja_como_viene_y_avisa_sin_contenido(tmp_path, monkeypatch, talos_log):
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    monkeypatch.setattr(SEAL, "_AVISADOS", set())
    monkeypatch.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    _perfil(tmp_path / "o", "id1", valor=SECRETO, sesion=False, estado=True)
    z = export_profile(tmp_path / "o", "id1", tmp_path / "p.zip")
    monkeypatch.setenv(SEAL.ENV_KEY, SEAL.generate_key())            # otra clave en el destino
    dest = import_profile(tmp_path / "d", "id2", z)
    assert (dest / SS.STATE_FILE).read_bytes() == (tmp_path / "o" / "id1" / SS.STATE_FILE).read_bytes()
    log = talos_log.getvalue()
    assert "profile_import_state_not_resealed" in log and SECRETO not in log


def test_un_zip_sin_manifiesto_con_estado_se_importa_como_antes(tmp_path):
    z = tmp_path / "viejo.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr(SS.STATE_FILE, b"TSS1P{}")
        zf.writestr("Local State", b"{}")
    dest = import_profile(tmp_path / "d", "id2", z)
    assert (dest / SS.STATE_FILE).read_bytes() == b"TSS1P{}"


# ---- 3. zip sellado con .talos_session DPAPI importado con otro nombre ------------------------------------------
@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")
def test_zip_sellado_con_sesion_dpapi_con_otro_nombre_se_resella(tmp_path, clave, monkeypatch):
    monkeypatch.undo()                                               # DPAPI real para la sesión
    monkeypatch.setattr(SEAL, "_AVISADOS", set())
    prof = _sellada(tmp_path / "o", "ida", clave, valor=b"uno")
    S.write_records(prof, _rec(SECRETO))                              # sin clave en el entorno: DPAPI (TSC2D)
    assert (prof / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    z = export_profile(tmp_path / "o", "ida", tmp_path / "p.zip", include_session=True)
    dest = import_profile(tmp_path / "d", "idb", z, seal_key=clave)
    assert S.read_records(dest)[0]["cookie"]["value"] == SECRETO


@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")
def test_zip_sellado_con_sesion_dpapi_y_overwrite_se_resella(tmp_path, clave, monkeypatch):
    monkeypatch.undo()
    prof = _sellada(tmp_path / "o", "ida", clave, valor=b"uno")
    S.write_records(prof, _rec(SECRETO))
    z = export_profile(tmp_path / "o", "ida", tmp_path / "p.zip", include_session=True)
    _sellada(tmp_path / "d", "idb", clave, valor=b"viejo", sesion=True)
    dest = import_profile(tmp_path / "d", "idb", z, seal_key=clave, overwrite=True)
    assert S.read_records(dest)[0]["cookie"]["value"] == SECRETO


def test_zip_sellado_con_sesion_dpapi_que_no_abre_avisa_y_se_escribe_como_viene(tmp_path, clave, talos_log):
    """Fuera de Windows (o con otro usuario) un ``TSC2D`` no se abre: se escribe tal cual y se avisa, no se pierde el
    perfil sellado ni se aborta el import."""
    prof = _sellada(tmp_path / "o", "ida", clave, valor=b"uno")
    falso = b"TSC2D" + b"\x01" * 40
    (prof / S.SESSION_FILE).write_bytes(falso)
    z = export_profile(tmp_path / "o", "ida", tmp_path / "p.zip", include_session=True)
    dest = import_profile(tmp_path / "d", "idb", z, seal_key=clave)
    assert (dest / S.SESSION_FILE).read_bytes() == falso
    assert "profile_import_session_not_resealed" in talos_log.getvalue()
