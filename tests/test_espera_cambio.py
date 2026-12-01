"""La espera justa ya no hace fallar el import en Windows, y la espera a un cambio de carpeta tiene tope propio.

* **La cola de la espera justa** (``identity_fair_wait``) iba dentro del perfil, ``<carpeta>/.talos.cola``. Un turno es
  un archivo abierto, y Windows no renombra una carpeta con un archivo abierto dentro: ``import_profile(overwrite=True)``
  fallaba justo porque alguien esperaba a que terminara. Ahora va en ``<padre>/.<carpeta>.cola``.
* **La espera al candado hermano** (un import cambiando la carpeta) era de hasta 10 s en cada intento, también con
  ``wait_s=0`` y fuera de ``wait_s``. Ahora va dentro de ``wait_s`` y, con menos, hasta ``_CAMBIO_PISO_S``.
* El import borra la copia que descarta tras soltar los candados (antes, con el hermano tomado).

Sin red ni Chromium."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from talos import profilelock as PL
from talos import session as SES
from talos.browser import _safe_identity
from talos.profilelock import COLA_DIR, ProfileInUseError, ProfileLock
from talos.session import export_profile, import_profile


def _perfil(storage: Path, nombre: str, valor: str) -> Path:
    prof = SES._largo(storage / nombre)
    (prof / "Default").mkdir(parents=True, exist_ok=True)
    (prof / "Default" / "Cookies").write_text(f"cookies-{valor}")
    return storage / nombre


def _valor(prof: Path) -> str:
    return (SES._largo(prof) / "Default" / "Cookies").read_text()


def _zip(tmp_path: Path, valor: str) -> Path:
    _perfil(tmp_path / "o", "a", valor)
    return export_profile(tmp_path / "o", "a", tmp_path / "p.zip")


def _abrir(prof: Path, wait_s: float = 0.0, **kw) -> ProfileLock:
    """La apertura de ``TalosBrowser.context`` sin Chromium."""
    return ProfileLock(prof, prof.name, swap_guard=True,
                       prepare=lambda: prof.mkdir(parents=True, exist_ok=True)).acquire(wait_s, **kw)


def _en_hilo(fn):
    caja: dict = {}

    def correr():
        try:
            caja["r"] = fn()
        except BaseException as exc:  # noqa: BLE001
            caja["exc"] = exc
    h = threading.Thread(target=correr)
    h.start()
    return h, caja


def _turnos(d: Path) -> list:
    try:
        return os.listdir(d)
    except OSError:
        return []


def _hasta(cond, plazo: float = 20.0) -> None:
    fin = time.monotonic() + plazo
    while not cond():
        assert time.monotonic() < fin, "no se cumplió a tiempo"
        time.sleep(0.01)


# ---- la cola de la espera justa, fuera de la carpeta ------------------------------------------------------------
def test_los_turnos_de_un_perfil_de_identidad_van_fuera_de_su_carpeta(tmp_path):
    prof = tmp_path / "d" / "a"
    dueño = _abrir(prof)
    h, caja = _en_hilo(lambda: _abrir(prof, 20, fair=True))
    try:
        _hasta(lambda: len(_turnos(tmp_path / "d" / ".a.cola")) == 1)
        assert PL.fair_queue_path(prof) == tmp_path / "d" / ".a.cola"
        assert not (prof / COLA_DIR).exists()                  # antes: <perfil>/.talos.cola
    finally:
        dueño.release()
    h.join(30)
    assert "r" in caja, caja.get("exc")
    caja["r"].release()
    assert _turnos(tmp_path / "d" / ".a.cola") == []           # el turno se va; la carpeta queda, como el hermano


def test_un_import_con_alguien_en_la_espera_justa_cambia_el_perfil(tmp_path, monkeypatch):
    """El caso de Windows: el import tiene el perfil, otro espera por turno detrás de él y el import renombra la
    carpeta. Con el turno dentro, Windows no la dejaba renombrar y el import daba ``ProfileInUseError`` («un proceso
    tiene archivos del perfil abiertos»); en POSIX ya pasaba. Quien esperaba abre el perfil nuevo."""
    storage = tmp_path / "d"
    prof = _perfil(storage, "a", "viejo")
    z = _zip(tmp_path, "nuevo")
    llegó, seguir = threading.Event(), threading.Event()
    real = SES._fsync_arbol

    def pausa(p):                                   # el import ya tiene el candado del perfil y armó la carpeta nueva
        llegó.set()
        assert seguir.wait(30)
        real(p)
    monkeypatch.setattr(SES, "_fsync_arbol", pausa)
    h_imp, imp = _en_hilo(lambda: import_profile(storage, "a", z, overwrite=True))
    assert llegó.wait(30), imp.get("exc")
    h_esp, esp = _en_hilo(lambda: _abrir(prof, 30, fair=True))
    try:
        _hasta(lambda: _turnos(storage / ".a.cola") or _turnos(prof / COLA_DIR) or "exc" in esp)
        assert "exc" not in esp, esp.get("exc")
    finally:
        seguir.set()
        h_imp.join(60)
        h_esp.join(60)
    assert "exc" not in imp, imp.get("exc")
    assert "r" in esp, esp.get("exc")
    try:
        assert _valor(prof) == "cookies-nuevo"
    finally:
        esp["r"].release()


def test_si_el_padre_no_deja_crear_la_cola_va_dentro_como_antes(tmp_path):
    """Un ``storage_dir`` que no deja crear la cola a su lado (aquí, un archivo con ese nombre; también uno de solo
    lectura con la carpeta montada aparte, donde tampoco hay cambio de carpeta): la espera justa sigue, dentro."""
    prof = _perfil(tmp_path / "d", "a", "uno")
    (tmp_path / "d" / ".a.cola").write_text("no soy una carpeta")
    dueño = _abrir(prof)
    h, caja = _en_hilo(lambda: _abrir(prof, 20, fair=True))
    try:
        _hasta(lambda: len(_turnos(prof / COLA_DIR)) == 1 or "exc" in caja)
        assert "exc" not in caja, caja.get("exc")
    finally:
        dueño.release()
    h.join(30)
    assert "r" in caja, caja.get("exc")
    caja["r"].release()


def test_una_identidad_con_la_forma_de_la_cola_va_al_nombre_con_hash():
    assert _safe_identity(".a.cola").startswith("id_")
    assert _safe_identity(".A.COLA").startswith("id_")
    assert _safe_identity("a.cola") == "a.cola"                # sin el punto delante no choca con nada


# ---- la espera a un cambio de carpeta en curso --------------------------------------------------------------------
def test_el_piso_cubre_los_dos_renombres_con_sus_reintentos():
    assert PL._CAMBIO_PISO_S >= 2 * SES._RENOMBRE_ESPERA_S + 1.0
    assert PL._CAMBIO_PISO_S < PL._CAMBIO_ESPERA_S


def test_con_wait_0_un_cambio_que_no_termina_falla_al_piso_y_no_a_los_10_s(tmp_path, monkeypatch):
    monkeypatch.setattr(PL, "_CAMBIO_PISO_S", 0.3, raising=False)
    prof = tmp_path / "d" / "a"
    prof.parent.mkdir(parents=True)
    hermano = PL._tomar_cambio(prof, "a")                      # un cambio que no termina (proceso suspendido)
    try:
        t0 = time.monotonic()
        h, caja = _en_hilo(lambda: _abrir(prof))
        h.join(30)
        tardó = time.monotonic() - t0
    finally:
        hermano.release()
    assert isinstance(caja.get("exc"), ProfileInUseError), caja
    assert "cambiando la carpeta" in str(caja["exc"])          # antes: «otro navegador lo tiene abierto», a los 10 s
    assert 0.25 <= tardó < 3.0
    assert not prof.exists()


def test_con_wait_s_la_espera_al_cambio_va_dentro_del_plazo(tmp_path, monkeypatch):
    monkeypatch.setattr(PL, "_CAMBIO_PISO_S", 0.3, raising=False)
    prof = tmp_path / "d" / "a"
    prof.parent.mkdir(parents=True)
    hermano = PL._tomar_cambio(prof, "a")
    try:
        for fair in (False, True):
            t0 = time.monotonic()
            h, caja = _en_hilo(lambda: _abrir(prof, 1.2, fair=fair))
            h.join(30)
            tardó = time.monotonic() - t0
            assert isinstance(caja.get("exc"), ProfileInUseError), (fair, caja)
            assert 1.0 <= tardó < 4.0, (fair, tardó)           # antes: 10 s (el intento esperaba al hermano entero)
    finally:
        hermano.release()


def test_un_cambio_que_termina_dentro_del_piso_se_espera_y_se_abre(tmp_path):
    prof = _perfil(tmp_path / "d", "a", "uno")
    hermano = PL._tomar_cambio(prof, "a")
    threading.Timer(0.3, hermano.release).start()
    t0 = time.monotonic()
    h, caja = _en_hilo(lambda: _abrir(prof))
    h.join(30)
    assert "r" in caja, caja.get("exc")
    caja["r"].release()
    assert time.monotonic() - t0 >= 0.25                       # esperó al cambio, con wait_s=0


# ---- la copia descartada se borra sin el hermano tomado -------------------------------------------------------------
def test_la_copia_que_descarta_el_import_se_borra_ya_sin_el_hermano(tmp_path, monkeypatch):
    """El segundo renombre falla: la vieja vuelve y la nueva se descarta. Su borrado (un perfil entero) se hacía con el
    candado hermano tomado, y quien abría la identidad esperaba a que terminara."""
    storage = tmp_path / "d"
    prof = _perfil(storage, "a", "viejo")
    z = _zip(tmp_path, "nuevo")
    monkeypatch.setattr(SES, "_RENOMBRE_ESPERA_S", 0.0)
    real_replace, real_rmtree = os.replace, SES.shutil.rmtree

    def replace(a, b, *r, **k):
        if os.path.basename(str(a)).startswith(".a.imp-") and os.path.basename(str(b)) == "a":
            raise PermissionError(13, "simulado: el segundo renombre")
        return real_replace(a, b, *r, **k)
    visto: dict = {}

    def rmtree(p, *r, **k):
        if os.path.basename(str(p)).startswith(".a.descarte-"):
            h, caja = _en_hilo(lambda: PL._tomar_cambio(prof, "a", ocupado_es_none=True, espera_s=0))
            h.join(10)
            visto["hermano"] = caja.get("r")
            if visto["hermano"] is not None:
                visto["hermano"].release()
        return real_rmtree(p, *r, **k)
    monkeypatch.setattr(SES.os, "replace", replace)
    monkeypatch.setattr(SES.shutil, "rmtree", rmtree)
    with pytest.raises(PermissionError):
        import_profile(storage, "a", z, overwrite=True)
    monkeypatch.undo()
    assert "hermano" in visto                                  # se descartó por .descarte-
    assert visto["hermano"] is not None                        # libre mientras se borraba (antes: tomado)
    assert _valor(prof) == "cookies-viejo"
    assert not [n for n in os.listdir(storage) if n.startswith((".a.descarte-", ".a.imp-", ".a.viejo-"))]
