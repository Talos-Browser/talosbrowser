"""Revisión hostil de ``import_profile(overwrite=True)`` : candado, cortes, restos y zips hostiles.

Sin red ni Chromium. Lo de Windows (rutas largas, uniones) se omite fuera de Windows."""
from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest

from talos import profilelock as PL
from talos import session as SES
from talos.profilelock import COLA_DIR, GEN_NAME, LOCK_NAME, ProfileInUseError, ProfileLock
from talos.session import export_profile, import_profile

VIEJO = "estado-viejo-r5-DE-OTRA-CUENTA-9c41"


def _perfil(storage: Path, nombre: str, *, valor="uno") -> Path:
    prof = SES._largo(storage / nombre)
    (prof / "Default").mkdir(parents=True, exist_ok=True)
    (prof / "Default" / "Cookies").write_text(f"cookies-{valor}")
    (prof / "Local State").write_text(f"{{\"v\": \"{valor}\"}}")
    return storage / nombre


def _zip(tmp_path: Path, valor="nuevo") -> Path:
    _perfil(tmp_path / "o", "a", valor=valor)
    return export_profile(tmp_path / "o", "a", tmp_path / "p.zip")


def _hermanas(storage: Path) -> list:
    """Lo que hay en ``storage`` salvo el candado hermano ``.<carpeta>.cambio`` (no se borra nunca)."""
    return sorted(p.name for p in SES._largo(storage).iterdir() if not p.name.endswith(".cambio"))


# ---- candado: quien abrió .talos.lock antes del cambio --------------------------------------------------------------
def test_quien_abrio_el_candado_antes_del_cambio_no_es_un_segundo_dueno(tmp_path):
    """POSIX: el candado es un ``flock`` sobre el inodo de ``<perfil>/.talos.lock``. Otro proceso que abrió esa ruta justo
    antes del cambio de carpeta (y aún no la bloqueó) queda con el inodo de la carpeta vieja; si al bloquearlo ya no es
    el de la ruta, él y el siguiente que abra la ruta se creen dueños a la vez (dos Chromium en un perfil). En Windows
    el archivo abierto impide renombrar la carpeta y el import da ``ProfileInUseError``."""
    z = _zip(tmp_path)
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO)
    ProfileLock(dest, "a").acquire(0).release()           # el archivo del candado existe (el perfil ya se usó)
    fd = os.open(str(dest / LOCK_NAME), os.O_RDWR)          # B abrió la ruta y todavía no hizo el flock
    try:
        try:
            import_profile(tmp_path / "d", "a", z, overwrite=True)
        except ProfileInUseError:
            assert os.name == "nt"
        assert PL._os_trylock(fd)                           # B bloquea su descriptor: se cree dueño
        with pytest.raises(ProfileInUseError):
            ProfileLock(dest, "a").acquire(0)               # nadie más puede serlo a la vez
    finally:
        os.close(fd)


# ---- zip hostil: el candado o la cola dentro del zip ------------------------------------------------------------
def _zip_con(tmp_path: Path, extra: dict) -> Path:
    z = tmp_path / "hostil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("Default/Cookies", "cookies-nuevo")
        zf.writestr("Local State", "{}")
        for nombre, datos in extra.items():
            zf.writestr(nombre, datos)
    return z


@pytest.mark.parametrize("overwrite", [False, True])
def test_un_zip_con_el_candado_como_carpeta_no_inutiliza_el_perfil(tmp_path, overwrite):
    """Un ``.talos.lock/`` (carpeta) en el zip dejaba el perfil sin candado posible: cada apertura fallaba con
    ``IsADirectoryError``/``PermissionError`` en vez de abrir. ``export_profile`` nunca lo exporta."""
    z = _zip_con(tmp_path, {f"{LOCK_NAME}/x": "basura"})
    if overwrite:
        _perfil(tmp_path / "d", "a", valor=VIEJO)
    import_profile(tmp_path / "d", "a", z, overwrite=overwrite)
    dest = tmp_path / "d" / "a"
    ProfileLock(dest, "a").acquire(0).release()
    assert (dest / "Default" / "Cookies").read_text() == "cookies-nuevo"


@pytest.mark.parametrize("overwrite", [False, True])
def test_un_zip_con_un_turno_de_cola_plantado_no_bloquea_la_espera_justa(tmp_path, overwrite):
    """Un turno de ``.talos.cola`` con la marca de tiempo en el futuro contaba siempre como vivo y delante: la espera
    justa (``fair=True``) no tomaba nunca el perfil libre y acababa en ``ProfileInUseError``."""
    turno = f"{COLA_DIR}/{0:020d}-1-1-abcdef"
    z = _zip_con(tmp_path, {turno: f"{9_999_999_999:020.3f}\n"})
    if overwrite:
        _perfil(tmp_path / "d", "a", valor=VIEJO)
    import_profile(tmp_path / "d", "a", z, overwrite=overwrite)
    dest = tmp_path / "d" / "a"
    ProfileLock(dest, "a").acquire(1.5, fair=True).release()


def test_el_export_no_lleva_los_turnos_de_la_cola(tmp_path):
    prof = _perfil(tmp_path / "o", "a")
    (prof / COLA_DIR).mkdir()
    (prof / COLA_DIR / f"{1:020d}-2-3-abcdef").write_text("x")
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip")
    with zipfile.ZipFile(z) as zf:
        assert not [n for n in zf.namelist() if n.startswith(COLA_DIR)]


# ---- Windows: rutas largas ---------------------------------------------------------------------------------------
@pytest.mark.skipif(os.name != "nt", reason="el límite de 260 caracteres es de Windows")
def test_overwrite_con_un_perfil_cerca_del_limite_de_ruta(tmp_path):
    """La carpeta hermana ``.<carpeta>.imp-<n>`` es 14 caracteres más larga que el perfil: sin ``LongPathsEnabled`` y
    con el perfil entre 235 y 247 caracteres, crearla sin el prefijo ``\\\\?\\`` fallaba y ``overwrite=True`` ya no
    importaba (antes sí)."""
    base = len(str(tmp_path / "d")) + 1
    nombre = "a" * (240 - base)
    z = tmp_path / "p.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("Default/Cookies", "cookies-nuevo")
    _perfil(tmp_path / "d", nombre, valor=VIEJO)
    assert len(str(tmp_path / "d" / nombre)) == 240
    import_profile(tmp_path / "d", nombre, z, overwrite=True)
    assert (SES._largo(tmp_path / "d" / nombre) / "Default" / "Cookies").read_text() == "cookies-nuevo"
    assert _hermanas(tmp_path / "d") == [nombre]


# ---- identidad nueva: dos imports a la vez, o un import con el navegador abriéndola -----------------------------
def _zip_cuenta(tmp_path: Path, cuenta: str) -> Path:
    z = tmp_path / f"{cuenta}.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("Default/Cookies", f"cookies-{cuenta}")
        zf.writestr(f"Default/Solo_{cuenta}", "x")
    return z


def _archivos(d: Path) -> set:
    """Lo de la cuenta: sin el candado ni la ficha que deja el import, que son de Talos."""
    return {p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file() and p.name not in (LOCK_NAME, GEN_NAME)}


@pytest.mark.parametrize("overwrite", [False, True])
def test_dos_imports_a_la_vez_en_una_identidad_nueva_no_se_mezclan(tmp_path, monkeypatch, overwrite):
    """Con el destino vacío o sin crear, el import extraía SIN candado: otro import (u otro proceso que abre el
    navegador con esa identidad nueva) escribía en la misma carpeta a la vez y quedaban las dos cuentas mezcladas."""
    zx, zy = _zip_cuenta(tmp_path, "x"), _zip_cuenta(tmp_path, "y")
    real = SES._extraer
    otro: list = []

    def con_otro(*a, **k):
        if not otro:                                          # B entra cuando A ya creó la carpeta y va a escribir
            otro.append(None)
            try:
                import_profile(tmp_path / "d", "a", zy, overwrite=overwrite)
            except (ProfileInUseError, FileExistsError) as exc:
                otro.append(exc)
        return real(*a, **k)

    monkeypatch.setattr(SES, "_extraer", con_otro)
    try:
        import_profile(tmp_path / "d", "a", zx, overwrite=overwrite)
    except (ProfileInUseError, FileExistsError):
        pass
    monkeypatch.undo()
    hay = _archivos(tmp_path / "d" / "a")
    assert hay in ({"Default/Cookies", "Default/Solo_x"}, {"Default/Cookies", "Default/Solo_y"}), hay
    assert len(otro) == 2 and isinstance(otro[1], (ProfileInUseError, FileExistsError))   # B no escribió debajo
    ProfileLock(tmp_path / "d" / "a", "a").acquire(0).release()


# ---- el hueco entre los dos cambios -------------------------------------------------------------------------------
def test_otro_proceso_que_crea_el_perfil_en_el_hueco_da_profile_in_use(tmp_path, monkeypatch):
    """Entre apartar la vieja y poner la nueva, la ruta del perfil no existe. Otro proceso que abre la identidad justo
    entonces la crea (``ProfileLock`` hace ``mkdir``) y toma su candado: el segundo cambio falla y la vuelta atrás
    también. Salía el ``PermissionError``/``OSError`` crudo de la vuelta atrás y quedaban las dos carpetas (la nueva,
    con las cookies en claro, sin que nadie la borrara). Ahora: ``ProfileInUseError`` que dice dónde quedó la vieja
    (entera: es su única copia), la nueva se borra y el candado del otro sigue siendo suyo."""
    z = _zip(tmp_path)
    dest = _perfil(tmp_path / "d", "a", valor=VIEJO)
    real = os.replace
    llamadas = []
    fds = []

    def con_intruso(a, b):
        llamadas.append((a, b))
        real(a, b)
        if len(llamadas) == 1:                               # la vieja ya se apartó: entra otro proceso
            os.makedirs(dest)
            fd = os.open(str(dest / LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
            assert PL._os_trylock(fd)
            fds.append(fd)

    monkeypatch.setattr(SES.os, "replace", con_intruso)
    try:
        with pytest.raises(ProfileInUseError, match=r"\.<carpeta>\.viejo-") as ei:
            import_profile(tmp_path / "d", "a", z, overwrite=True)
        monkeypatch.undo()
        assert "cookies" not in str(ei.value) and str(tmp_path) not in str(ei.value)
        viejas = [n for n in _hermanas(tmp_path / "d") if n != "a"]
        assert len(viejas) == 1 and viejas[0].startswith(".a.viejo-")                  # sin .imp- con cookies
        assert (tmp_path / "d" / viejas[0] / "Default" / "Cookies").read_text() == f"cookies-{VIEJO}"
        assert sorted(p.name for p in dest.iterdir()) == [LOCK_NAME]                     # lo del otro, intacto
        with pytest.raises(ProfileInUseError):
            ProfileLock(dest, "a").acquire(0)
    finally:
        monkeypatch.undo()
        for fd in fds:
            os.close(fd)
