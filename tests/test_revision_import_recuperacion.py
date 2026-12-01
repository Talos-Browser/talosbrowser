"""Revisión hostil del candado hermano y de la recuperación del cambio de carpeta (``import_profile``).

Cada prueba falla con el código anterior y pasa con el arreglo:

* **Una ``.viejo-`` rancia y un corte entre renombres**: si el borrado de la vieja no termina (Windows: un antivirus o
  un indexador con un archivo abierto; ``rmtree`` con ``ignore_errors``) y el import siguiente se corta entre sus dos
  renombres, quedaban dos ``.viejo-`` y la recuperación «no adivinaba»: se abría un perfil VACÍO. El par
  ``.imp-``/``.viejo-`` del mismo cambio no es ambiguo: se termina.
* **Una señal justo al volver de ``os.replace``** (Ctrl+C, o SIGTERM con ``graceful_signals``: Python la lanza en ese
  punto): tras el segundo renombre la señal se cambiaba por ``ProfileInUseError``; tras el primero, la nueva iba a
  ``_descartar`` y, si su renombre fallaba, quedaba a medias en ``.imp-`` junto a la vieja y la siguiente apertura ponía
  esa nueva incompleta y borraba la vieja.
* **Quien crea la carpeta del perfil sin el hermano**: ``learned.save`` y ``concurrent._seed_worker_profile``, en el
  hueco de un cambio o tras uno cortado.
* **``export_profile`` en un ``storage_dir`` de solo lectura** con restos: esperaba 10 s al hermano y fallaba."""
from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

RAIZ_REPO = Path(__file__).resolve().parent.parent
if __name__ == "__main__":                       # hijo: el talos de este árbol (PYTHONPATH), no uno instalado
    sys.path.insert(0, str(RAIZ_REPO))

from talos import profilelock as PL  # noqa: E402
from talos import session_cookies as S  # noqa: E402
from talos.profilelock import SWAP_MARK, swap_sibling  # noqa: E402
from talos.session import export_profile, import_profile  # noqa: E402

if __name__ != "__main__":
    from tests.test_import_recuperacion_corte import (  # noqa: E402, F401  (fixtures)
        NUEVO, VIEJO, _abrir, _arbol, _hermanas, _perfil, _sin_entorno, montaje, talos_log)

CORTE = 17


def _hijo(argv: list) -> None:
    """``retenida <storage> <identidad> <zip>``: el import no puede borrar ninguna ``.viejo-`` (un archivo abierto por
    otro) y el proceso muere justo después del primer renombre."""
    modo, storage, ident, zipp = argv
    real_replace = os.replace

    def replace(a, b):
        real_replace(a, b)
        if os.path.basename(str(a)) == ident and ".viejo-" in os.path.basename(str(b)):
            os._exit(CORTE)

    def rmtree(p, *a, **k):
        if ".viejo-" in os.path.basename(str(p)):
            return None
        return real_rmtree(p, *a, **k)

    real_rmtree = shutil.rmtree
    os.replace, shutil.rmtree = replace, rmtree
    import_profile(storage, ident, zipp, overwrite=True)


def _correr(*args) -> tuple:
    env = dict(os.environ, PYTHONPATH=str(RAIZ_REPO))
    p = subprocess.run([sys.executable, str(Path(__file__).resolve()), *map(str, args)], env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def _zip(tmp: Path, valor: str) -> Path:
    _perfil(tmp / f"o-{valor}", "a", valor)
    return export_profile(tmp / f"o-{valor}", "a", tmp / f"{valor}.zip", include_session=True)


def _apartar(storage: Path, nombre: str, parte: str, marca: str, valor: str, *, con_marca: bool = False) -> Path:
    """Un perfil de ``nombre`` (armado con ese nombre: la sesión va atada a la carpeta) puesto en su hermana."""
    d = swap_sibling(storage / nombre, parte, marca)
    storage.mkdir(parents=True, exist_ok=True)
    armado = _perfil(storage.parent / f"armado-{parte}-{marca}", nombre, valor)
    if con_marca:
        (armado / f"{SWAP_MARK}{marca}").write_bytes(b"")
    os.replace(armado, d)
    return d


def _valor(prof: Path):
    recs = S.read_records(prof)
    return recs[0]["cookie"]["value"] if recs else None


# ---- 1. una .viejo- rancia no convierte un corte entre renombres en un perfil vacío ---------------------------------
def test_con_una_vieja_que_no_se_pudo_borrar_un_corte_entre_renombres_abre_el_perfil_nuevo(tmp_path, monkeypatch,
                                                                                          talos_log):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    z1, z2 = _zip(tmp_path, "nuevo-uno-r6"), _zip(tmp_path, "nuevo-dos-r6")
    nuevo2 = _arbol(tmp_path / "o-nuevo-dos-r6" / "a")
    real_rmtree = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda p, *a, **k: None if ".viejo-" in os.path.basename(str(p))
                        else real_rmtree(p, *a, **k))
    import_profile(storage, "a", z1, overwrite=True)          # terminó, pero la vieja no se pudo borrar
    monkeypatch.undo()
    viejas = [n for n in _hermanas(storage) if ".viejo-" in n]
    assert len(viejas) == 1
    rc, out = _correr("retenida", storage, "a", z2)            # el siguiente import muere entre sus dos renombres
    assert rc == CORTE, out
    assert not (storage / "a").exists()
    assert sorted(n.split("-")[0] for n in _hermanas(storage)) == [".a.imp", ".a.viejo", ".a.viejo"]
    lk = _abrir(storage / "a")
    try:
        assert _arbol(storage / "a") == nuevo2                 # antes: {} (perfil vacío, sin la sesión)
        assert _valor(storage / "a") == "nuevo-dos-r6"
    finally:
        lk.release()
    # La vieja rancia (de dos cambios atrás) no se adivina: queda entera y se avisa; la del cambio cortado se borró.
    assert [n for n in _hermanas(storage) if n != "a"] == viejas
    assert (storage / viejas[0] / "Default" / "Cookies").read_text() == f"cookies-{VIEJO}"
    assert "profile_swap_leftovers" in talos_log.getvalue()


def test_dos_pares_sin_carpeta_siguen_sin_adivinarse(tmp_path, talos_log):
    storage = tmp_path / "d"
    storage.mkdir()
    for m in ("0123abcd", "4567cdef"):
        _apartar(storage, "a", "imp", m, NUEVO)
        _apartar(storage, "a", "viejo", m, VIEJO)
    _abrir(storage / "a").release()
    assert len(_hermanas(storage)) == 5 and _valor(storage / "a") is None
    assert "profile_swap_leftovers" in talos_log.getvalue()


# ---- 2. una señal justo al volver de os.replace --------------------------------------------------------------------
def _señal_tras(monkeypatch, cual: str, ident: str = "a"):
    real = os.replace

    def replace(a, b):
        na, nb = os.path.basename(str(a)), os.path.basename(str(b))
        real(a, b)
        if (cual == "primero" and na == ident and ".viejo-" in nb) or \
                (cual == "segundo" and ".imp-" in na and nb == ident):
            raise KeyboardInterrupt
    monkeypatch.setattr(os, "replace", replace)


def test_una_senal_justo_tras_el_segundo_renombre_no_se_cambia_por_profile_in_use(montaje, monkeypatch):
    storage, z, nuevo, _ = montaje
    _señal_tras(monkeypatch, "segundo")
    with pytest.raises(KeyboardInterrupt):                     # antes: ProfileInUseError («otro proceso lo abrió»)
        import_profile(storage, "a", z, overwrite=True)
    monkeypatch.undo()
    assert _arbol(storage / "a") == {**nuevo, **{n: b"" for n in _marcas(storage / "a")}}
    _abrir(storage / "a").release()
    assert _hermanas(storage) == ["a"] and _arbol(storage / "a") == nuevo


def _marcas(prof: Path) -> list:
    return [p.name for p in prof.iterdir() if p.name.startswith(SWAP_MARK)]


def test_una_senal_justo_tras_el_primer_renombre_devuelve_la_vieja_y_no_deja_una_nueva_a_medias(montaje, monkeypatch):
    """Y el renombre de la nueva a ``.descarte-`` falla (Windows: un archivo abierto por el antivirus), así que se borra
    en su sitio y a medias. Antes quedaban la vieja en ``.viejo-`` y la nueva incompleta en ``.imp-``: la siguiente
    apertura ponía esa nueva sin ``Default/Cookies`` y borraba la vieja."""
    storage, z, _, viejo = montaje
    _señal_tras(monkeypatch, "primero")
    real_replace, real_rmtree = os.replace, shutil.rmtree

    def replace(a, b):
        if ".descarte-" in os.path.basename(str(b)):
            raise PermissionError(errno.EACCES, "simulado: un archivo abierto por otro proceso")
        return real_replace(a, b)

    def rmtree(p, *a, **k):
        if ".imp-" in os.path.basename(str(p)):
            os.unlink(os.path.join(str(p), "Default", "Cookies"))   # borra una parte y no puede con el resto
            return None
        return real_rmtree(p, *a, **k)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(shutil, "rmtree", rmtree)
    with pytest.raises(KeyboardInterrupt):
        import_profile(storage, "a", z, overwrite=True)
    monkeypatch.undo()
    assert _arbol(storage / "a") == viejo                      # la vieja volvió en el acto
    _abrir(storage / "a").release()
    assert _arbol(storage / "a") == viejo and _hermanas(storage) == ["a"]


def test_una_senal_al_soltar_el_candado_del_perfil_no_deja_tomado_el_hermano(montaje, monkeypatch):
    """Si ``lock.release()`` lanzaba (una señal en ese instante) no se soltaba el hermano: mientras viviera el proceso
    (uno que atrapa ``KeyboardInterrupt`` y sigue), nadie abría la identidad: 10 s de espera y ``ProfileInUseError``."""
    from talos.profilelock import LOCK_NAME
    storage, z, nuevo, _ = montaje
    real_release, real_replace = PL.ProfileLock.release, os.replace
    estado = {"segundo": False, "lanzada": False}

    def replace(a, b):
        real_replace(a, b)
        if ".imp-" in os.path.basename(str(a)) and os.path.basename(str(b)) == "a":
            estado["segundo"] = True

    def release(self):
        real_release(self)
        if estado["segundo"] and not estado["lanzada"] and self.path.name == LOCK_NAME:
            estado["lanzada"] = True
            raise KeyboardInterrupt
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(PL.ProfileLock, "release", release)
    with pytest.raises(KeyboardInterrupt):
        import_profile(storage, "a", z, overwrite=True)
    monkeypatch.undo()
    assert estado["lanzada"]
    monkeypatch.setattr(PL, "_CAMBIO_ESPERA_S", 0.3)
    h, caja = _en_hilo(lambda: PL._tomar_cambio(storage / "a", "a"))     # otro hilo: el registro es por proceso
    h.join(10)
    assert "exc" not in caja, caja.get("exc")
    caja["r"].release()
    _abrir(storage / "a").release()
    assert _arbol(storage / "a") == nuevo and _hermanas(storage) == ["a"]


# ---- 3. quien crea la carpeta del perfil sin el hermano --------------------------------------------------------------
def _cortado(storage: Path, nombre: str) -> None:
    """Lo que deja un import cortado entre sus dos renombres: la nueva (con la marca) y la vieja, sin carpeta."""
    _apartar(storage, nombre, "imp", "0123abcd", NUEVO, con_marca=True)
    _apartar(storage, nombre, "viejo", "0123abcd", VIEJO)


def _cfg(storage: Path):
    from talos.config import Config
    return Config(storage_dir=storage)


HASH = "ab" * 32


def test_lo_aprendido_tras_un_cambio_cortado_lo_termina_en_vez_de_crear_un_perfil_vacio(tmp_path):
    from talos import learned
    storage = tmp_path / "d"
    _cortado(storage, "a")
    assert learned.save(_cfg(storage), "a", HASH, {"steps": []}) is True
    assert _valor(storage / "a") == NUEVO                      # antes: la carpeta con solo .talos_learned
    assert (storage / "a" / learned.DIR_NAME / f"{HASH}.json").is_file()
    _abrir(storage / "a").release()
    assert _hermanas(storage) == ["a"] and _valor(storage / "a") == NUEVO


def _en_hilo(fn) -> tuple:
    caja: dict = {}

    def correr():
        try:
            caja["r"] = fn()
        except BaseException as exc:  # noqa: BLE001
            caja["exc"] = exc
    h = threading.Thread(target=correr)
    h.start()
    return h, caja


def _hueco(storage: Path, nombre: str):
    """El import entre sus dos renombres: el hermano tomado (por este hilo) y la carpeta fuera."""
    _cortado(storage, nombre)
    return PL._tomar_cambio(storage / nombre, nombre)


def _terminar(storage: Path, nombre: str, hermano) -> None:
    os.replace(swap_sibling(storage / nombre, "imp", "0123abcd"), storage / nombre)    # el segundo renombre
    hermano.release()


def test_lo_aprendido_no_crea_la_carpeta_del_perfil_en_el_hueco(tmp_path):
    from talos import learned
    storage = tmp_path / "d"
    hermano = _hueco(storage, "a")
    h, caja = _en_hilo(lambda: learned.save(_cfg(storage), "a", HASH, {"steps": []}))
    try:
        time.sleep(0.4)
        assert not (storage / "a").exists()                    # antes: la creaba y el segundo renombre fallaba
    finally:
        _terminar(storage, "a", hermano)
    h.join(30)
    assert caja.get("r") is True, caja.get("exc")
    assert _valor(storage / "a") == NUEVO
    assert (storage / "a" / learned.DIR_NAME / f"{HASH}.json").is_file()


def test_lo_aprendido_en_modo_shared_crea_su_carpeta(tmp_path):
    from talos import learned
    from talos.config import Config
    storage = tmp_path / "nuevo"
    assert learned.save(Config(storage_dir=storage, learned_state="shared"), "a", HASH, {"steps": []}) is True
    assert sorted(p.name for p in storage.iterdir()) == [learned.DIR_NAME]


def test_sembrar_un_worker_tras_un_import_cortado_termina_el_cambio(tmp_path):
    from talos.concurrent import _seed_worker_profile
    storage = tmp_path / "d"
    _perfil(storage, "b", "perfil-de-la-base-r6")
    _cortado(storage, "b#w1")
    _seed_worker_profile(storage, "b", "b#w1")
    assert _valor(storage / "b#w1") == NUEVO                   # antes: el clon de la base, y el importado apartado
    _abrir(storage / "b#w1", "b#w1").release()
    assert sorted(_hermanas(storage)) == ["b", "b#w1"]


def test_sembrar_un_worker_no_publica_su_carpeta_en_el_hueco(tmp_path):
    from talos.concurrent import _seed_worker_profile
    storage = tmp_path / "d"
    _perfil(storage, "b", "perfil-de-la-base-r6")
    hermano = _hueco(storage, "b#w1")
    h, caja = _en_hilo(lambda: _seed_worker_profile(storage, "b", "b#w1"))
    try:
        time.sleep(0.4)
        assert not (storage / "b#w1").exists()
    finally:
        _terminar(storage, "b#w1", hermano)
    h.join(30)
    assert "exc" not in caja, caja.get("exc")
    assert _valor(storage / "b#w1") == NUEVO
    assert not [n for n in os.listdir(storage) if ".tmp-" in n]


# ---- 4. export de un storage_dir de solo lectura con restos -----------------------------------------------------
def test_exportar_de_un_storage_de_solo_lectura_con_restos_no_espera_ni_falla(tmp_path, monkeypatch):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    _abrir(storage / "a").release()                            # deja creado .a.cambio
    _apartar(storage, "a", "viejo", "0123abcd", NUEVO)         # un resto que no se adivina (sin la marca): queda
    real_open = os.open

    def open_ro(path, flags, *a, **k):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) and str(path).endswith((".a.cambio", ".talos.lock")):
            raise OSError(errno.EROFS, "simulado: sistema de archivos de solo lectura")
        return real_open(path, flags, *a, **k)
    monkeypatch.setattr(os, "open", open_ro)
    monkeypatch.setattr(PL, "_CAMBIO_ESPERA_S", 2.0)
    t0 = time.monotonic()
    z = export_profile(storage, "a", tmp_path / "copia.zip", include_session=True)   # antes: OSError a los 2 s
    assert time.monotonic() - t0 < 2.0
    with zipfile.ZipFile(z) as zf:
        assert zf.read("Default/Cookies") == f"cookies-{VIEJO}".encode()


if __name__ == "__main__":
    _hijo(sys.argv[1:])
