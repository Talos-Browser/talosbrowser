"""Lo que quedaba abierto del cambio de carpeta de ``import_profile`` y un aviso del egreso.

* **``export_profile`` a la vez que un import**: no toma candados y recorre la carpeta por su ruta; si un
  ``import_profile(overwrite=True)`` la cambiaba a mitad, el zip llevaba archivos de las dos (de dos cuentas). Ahora
  compara la carpeta antes y después y, si cambió, empaqueta de nuevo; si no para de cambiar, falla sin dejar zip.
* **Los renombres del cambio en Windows**: un antivirus o el indexador abren los archivos recién escritos y la carpeta
  no se renombra mientras tanto (``PermissionError``): el import fallaba al primer intento. Ahora reintenta un rato.
* **El aviso de ``brotli`` viejo**: «una vez por proceso» se miraba y se anotaba sin candado; dos hilos a la vez lo
  daban dos veces."""
from __future__ import annotations

import errno
import logging
import os
import stat
import threading
import time
import zipfile

import pytest

from talos import session as SES
from talos.profilelock import ProfileInUseError
from talos.session import export_profile, import_profile
from tests.test_import_recuperacion_corte import NUEVO, VIEJO, _hermanas, _perfil, _sin_entorno  # noqa: F401  (fixtures)
from tests.test_revision_import_recuperacion import _valor, _zip


def _valores(zipp) -> set:
    """El valor de la cuenta en cada archivo en claro del zip (``_perfil`` los escribe con él)."""
    with zipfile.ZipFile(zipp) as z:
        vals = {z.read("Default/Cookies").decode().removeprefix("cookies-"),
                z.read("Default/Local Storage/000003.log").decode().removeprefix("ls-"),
                z.read("Local State").decode().split('"v": "')[1].split('"')[0]}
        dato = z.read("Otra/dato.bin")
    vals |= {v for v in (VIEJO, NUEVO) if dato == v.encode() * 50}
    return vals


def _import_a_mitad(monkeypatch, storage, zipp, *, en=(2,)):
    """Un ``import_profile(overwrite=True)`` en la escritura ``en`` del zip del export (cuenta las de todos sus
    intentos)."""
    real = zipfile.ZipFile.write
    n = {"c": 0, "imports": 0}

    def write(self, filename, *a, **k):
        n["c"] += 1
        if n["c"] in en:
            import_profile(storage, "a", zipp, overwrite=True)
            n["imports"] += 1
        return real(self, filename, *a, **k)
    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    return n


def test_export_durante_un_import_no_mezcla_las_dos_carpetas(tmp_path, monkeypatch):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    n = _import_a_mitad(monkeypatch, storage, zipp)
    out = export_profile(storage, "a", tmp_path / "out.zip")
    monkeypatch.undo()
    assert n["imports"] == 1
    assert _valores(out) == {NUEVO}                     # antes: {VIEJO, NUEVO}, el primero de la de antes
    assert _valor(storage / "a") == NUEVO


def test_export_que_no_para_de_cambiar_falla_y_no_deja_zip(tmp_path, monkeypatch):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    out = tmp_path / "out.zip"
    out.write_bytes(b"un zip anterior")
    n = _import_a_mitad(monkeypatch, storage, zipp, en=range(2, 10 ** 6, 2))
    with pytest.raises(ProfileInUseError, match="mientras se exportaba"):
        export_profile(storage, "a", out)
    monkeypatch.undo()
    assert n["imports"] >= SES._EXPORT_INTENTOS
    assert not out.exists()                             # ni el mezclado ni uno a medias


def test_export_sin_cambios_es_como_antes(tmp_path):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    out = export_profile(storage, "a", tmp_path / "out.zip")
    assert _valores(out) == {VIEJO}
    with pytest.raises(FileNotFoundError):
        export_profile(storage, "nadie", tmp_path / "otro.zip")
    assert not (tmp_path / "otro.zip").exists()


def test_un_error_del_export_no_deja_un_zip_a_medias(tmp_path, monkeypatch):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    real = zipfile.ZipFile.write

    def write(self, filename, *a, **k):
        if str(filename).endswith("dato.bin"):
            raise OSError(errno.EIO, "simulado: error de lectura")
        return real(self, filename, *a, **k)
    monkeypatch.setattr(zipfile.ZipFile, "write", write)
    with pytest.raises(OSError, match="simulado"):
        export_profile(storage, "a", tmp_path / "out.zip")
    assert not (tmp_path / "out.zip").exists()


# ---- los renombres del cambio ------------------------------------------------------------------------------------
def _replace_que_falla(monkeypatch, veces: int):
    """Cada renombre del cambio (a ``.viejo-`` y de ``.imp-`` a su sitio) da ``PermissionError`` ``veces`` veces."""
    real = os.replace
    fallos: dict = {}

    def replace(a, b):
        nb, na = os.path.basename(str(b)), os.path.basename(str(a))
        if ".viejo-" in nb or ".imp-" in na:
            clave = "viejo" if ".viejo-" in nb else "imp"
            if fallos.get(clave, 0) < veces:
                fallos[clave] = fallos.get(clave, 0) + 1
                raise PermissionError(errno.EACCES, "simulado: un antivirus con un archivo abierto")
        return real(a, b)
    monkeypatch.setattr(SES.os, "replace", replace)
    return fallos


def test_el_cambio_reintenta_un_permiso_pasajero(tmp_path, monkeypatch):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    monkeypatch.setattr(SES, "_RENOMBRE_ESPERA_S", 5.0)
    fallos = _replace_que_falla(monkeypatch, 3)
    import_profile(storage, "a", zipp, overwrite=True)
    monkeypatch.undo()
    assert fallos == {"viejo": 3, "imp": 3}
    assert _valor(storage / "a") == NUEVO and _hermanas(storage) == ["a"]


def test_si_el_permiso_no_vuelve_falla_y_la_vieja_queda(tmp_path, monkeypatch):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    monkeypatch.setattr(SES, "_RENOMBRE_ESPERA_S", 0.3)
    _replace_que_falla(monkeypatch, 10 ** 6)
    t0 = time.monotonic()
    with pytest.raises(ProfileInUseError, match="archivos del perfil abiertos"):
        import_profile(storage, "a", zipp, overwrite=True)
    assert time.monotonic() - t0 < 5
    monkeypatch.undo()
    assert _valor(storage / "a") == VIEJO and _hermanas(storage) == ["a"]


def test_con_el_destino_ocupado_no_reintenta(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    monkeypatch.setattr(SES, "_RENOMBRE_ESPERA_S", 30.0)
    llamadas = []

    def replace(x, y):
        llamadas.append(y)
        raise PermissionError(errno.EACCES, "simulado")
    monkeypatch.setattr(SES.os, "replace", replace)
    t0 = time.monotonic()
    with pytest.raises(PermissionError):
        SES._renombrar(str(a), str(b))
    assert len(llamadas) == 1 and time.monotonic() - t0 < 1


# ---- el aviso de brotli viejo ------------------------------------------------------------------------------------
class _Lenta(list):
    """La bandera del aviso, que tarda en leerse: así dos hilos la leen a la vez antes de que uno la anote."""

    def __getitem__(self, i):
        v = super().__getitem__(i)
        time.sleep(0.05)
        return v


def test_el_aviso_de_brotli_viejo_sale_una_vez_con_varios_hilos(monkeypatch, caplog):
    from talos import http as _http
    monkeypatch.setattr(_http, "_AVISO_BROTLI_VIEJO", _Lenta([False]))
    barrera = threading.Barrier(4)

    def avisar():
        barrera.wait(10)
        _http._avisa_brotli_viejo()
    with caplog.at_level(logging.WARNING, logger="talos.http"):
        hilos = [threading.Thread(target=avisar) for _ in range(4)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(30)
    assert [r.getMessage()[:22] for r in caplog.records if "brotli" in r.getMessage()] == ["brotli sin output_buff"]


# ---- la ficha del cambio: el inodo solo no basta -----------------------------------------------------------------
@pytest.fixture
def mismo_inodo(monkeypatch):
    """Toda carpeta con el mismo ``(st_dev, st_ino)``: lo que da POSIX cuando reutiliza el inodo de la que se borró
    (ext4 lo hacía en la prueba de arriba con dos imports en un mismo recorrido)."""
    monkeypatch.setattr(os, "stat", _stat_con_mismo_inodo(os.stat))


def _stat_con_mismo_inodo(real):
    class _St:
        """El ``stat_result`` real con ``st_dev`` 1 y ``st_ino`` 7."""

        def __init__(self, st):
            self._st = st

        def __getattr__(self, nombre):
            return {"st_dev": 1, "st_ino": 7}.get(nombre, getattr(self._st, nombre)) if nombre.startswith("st_")                 else getattr(self._st, nombre)

    def stat_(p, *a, **k):
        st = real(p, *a, **k)
        return _St(st) if stat.S_ISDIR(st.st_mode) else st
    return stat_


def test_dos_imports_con_el_mismo_inodo_igual_cambian_la_carpeta(tmp_path, mismo_inodo):
    from talos.profilelock import _id_carpeta
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    ids = [_id_carpeta(storage / "a")]
    for _ in range(2):
        import_profile(storage, "a", zipp, overwrite=True)
        ids.append(_id_carpeta(storage / "a"))
    assert ids[0][:2] == ids[1][:2] == ids[2][:2] == (1, 7)          # el inodo no lo dice
    assert len(set(ids)) == 3                                        # la ficha sí


def test_export_con_dos_imports_y_el_mismo_inodo_no_mezcla(tmp_path, mismo_inodo, monkeypatch):
    """Lo que falló en Linux con el inodo solo: dos imports en un mismo recorrido y la carpeta con el inodo de antes."""
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    zipp = _zip(tmp_path, NUEVO)
    n = _import_a_mitad(monkeypatch, storage, zipp, en=(2, 3))
    out = export_profile(storage, "a", tmp_path / "out.zip")
    monkeypatch.undo()
    assert n["imports"] == 2 and _valores(out) == {NUEVO}


def test_la_ficha_no_viaja_en_el_zip_ni_se_extrae_de_el(tmp_path):
    from talos.profilelock import GEN_NAME
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    import_profile(storage, "a", _zip(tmp_path, NUEVO), overwrite=True)
    assert (storage / "a" / GEN_NAME).is_file()
    out = export_profile(storage, "a", tmp_path / "out.zip")
    with zipfile.ZipFile(out) as z:
        assert GEN_NAME not in z.namelist()
    with zipfile.ZipFile(out, "a") as z:                             # un zip que la trae igual (hecho a mano)
        z.writestr(GEN_NAME, "ficha-de-otro")
    import_profile(storage, "nueva", out)                            # identidad nueva: la suya, no la del zip
    assert (storage / "nueva" / GEN_NAME).read_bytes() not in (b"", b"ficha-de-otro")
    import_profile(storage, "a", out, overwrite=True)                # con cambio: la suya, nunca la del zip
    assert (storage / "a" / GEN_NAME).read_bytes() != b"ficha-de-otro"
