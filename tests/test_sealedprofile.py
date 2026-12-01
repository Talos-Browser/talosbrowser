"""Auditoría de ``talos/sealedprofile.py``: bordes que las pruebas de antes no cubrían (sin Chromium)."""
from __future__ import annotations

import os
import threading

import pytest

from talos import seal
from talos import sealedprofile as SP


@pytest.fixture(autouse=True)
def _posix(monkeypatch):
    """Sin DPAPI (como Linux) y sin claves del entorno."""
    monkeypatch.setattr(seal, "has_dpapi", lambda: False)
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)


def test_seal_file_dos_a_la_vez_al_mismo_destino(tmp_path, monkeypatch):
    """Dos trazas con la misma etiqueta (dos workers con la misma receta y ``trace``) se sellan a la vez en el mismo
    ``<receta>_trace.zip.sealed``. Antes las dos escribían el MISMO ``.tmp``: una de las dos lanzaba (su
    ``os.replace`` ya no hallaba el temporal, o en Windows lo hallaba abierto) y lo publicado podía quedar con trozos
    de las dos, ilegible. Ahora cada una usa su temporal: las dos terminan y lo publicado abre entero (gana la
    última, como sin sellado)."""
    clave = seal.coerce_key(seal.generate_key())
    a, b = tmp_path / "a.zip", tmp_path / "b.zip"
    a.write_bytes(os.urandom(300_000))
    b.write_bytes(os.urandom(200_000))
    dst = tmp_path / "receta_trace.zip.sealed"
    barrera = threading.Barrier(2, timeout=20)
    original = SP._Escritor.terminar

    def terminar(self):
        barrera.wait()                    # los dos ya abrieron su temporal y escribieron su traza
        original(self)

    monkeypatch.setattr(SP._Escritor, "terminar", terminar)
    errores: list = []

    def sellar(src):
        try:
            SP.seal_file(src, dst, clave, SP._CTX_TRAZA)
        except BaseException as exc:  # noqa: BLE001
            errores.append(exc)

    hilos = [threading.Thread(target=sellar, args=(s,)) for s in (a, b)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(30)
    assert errores == []
    abierta = tmp_path / "abierta.zip"
    SP.open_file(dst, abierta, clave, SP._CTX_TRAZA)
    assert abierta.read_bytes() in (a.read_bytes(), b.read_bytes())
    assert not [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_seal_file_a_la_vez_repetido_no_da_permiso_denegado(tmp_path, monkeypatch):
    """En Windows, ``os.replace`` da ``PermissionError`` mientras otro hilo reemplaza el mismo destino: medido, 21 de
    200 parejas fallaban (y la prueba de arriba, una de cada diez). Ahora se reintenta por plazo; 40 parejas seguidas
    terminan sin error y lo publicado abre entero."""
    clave = seal.coerce_key(seal.generate_key())
    a, b = tmp_path / "a.zip", tmp_path / "b.zip"
    a.write_bytes(os.urandom(300_000))
    b.write_bytes(os.urandom(200_000))
    dst = tmp_path / "receta_trace.zip.sealed"
    original = SP._Escritor.terminar
    errores: list = []
    for _ in range(40):
        barrera = threading.Barrier(2, timeout=20)

        def terminar(self, barrera=barrera):
            barrera.wait()
            original(self)

        monkeypatch.setattr(SP._Escritor, "terminar", terminar)

        def sellar(src):
            try:
                SP.seal_file(src, dst, clave, SP._CTX_TRAZA)
            except BaseException as exc:  # noqa: BLE001
                errores.append(exc)

        hilos = [threading.Thread(target=sellar, args=(s,)) for s in (a, b)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(30)
    assert errores == []
    monkeypatch.setattr(SP._Escritor, "terminar", original)
    abierta = tmp_path / "abierta.zip"
    SP.open_file(dst, abierta, clave, SP._CTX_TRAZA)
    assert abierta.read_bytes() in (a.read_bytes(), b.read_bytes())
    assert not [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def _perfil_con_dato(tmp_path):
    clave = seal.generate_key()
    prof, ram = tmp_path / "storage" / "cuenta_a", tmp_path / "ram"
    prof.mkdir(parents=True)
    sp = SP.SealedProfile(prof, key=clave, ram_dir=ram)
    d = sp.open()
    (d / "Default").mkdir()
    (d / "Default" / "Cookies").write_bytes(b"sesion de la cuenta")
    sp.close()
    return prof, ram, clave


@pytest.mark.parametrize("que", ["raiz", "datos"])
def test_close_sin_la_carpeta_en_ram_no_pisa_el_sellado(tmp_path, que):
    """La carpeta en RAM desaparece con el perfil abierto (``RemoveIPC`` de systemd-logind borra lo del usuario en
    ``/dev/shm`` al cerrar su última sesión, y ``$XDG_RUNTIME_DIR`` se borra entero; alguien la limpió a mano). Antes
    ``close()`` sellaba una carpeta que ya no estaba como un perfil VACÍO y lo publicaba encima del bueno: la cuenta
    perdía su sesión sin aviso. Ahora falla y el sellado anterior queda intacto."""
    import shutil
    prof, ram, clave = _perfil_con_dato(tmp_path)
    sp = SP.SealedProfile(prof, key=clave, ram_dir=ram)
    sp.open()
    shutil.rmtree(sp.root if que == "raiz" else sp.dir)
    antes = (prof / SP.SEALED_NAME).read_bytes()
    with pytest.raises(SP.SealedProfileError):
        sp.close()
    assert (prof / SP.SEALED_NAME).read_bytes() == antes
    sp2 = SP.SealedProfile(prof, key=clave, ram_dir=ram)
    d = sp2.open()
    assert (d / "Default" / "Cookies").read_bytes() == b"sesion de la cuenta"
    sp2.close()


def test_open_no_recupera_una_ram_sin_datos(tmp_path):
    """Dueño muerto (sin ``close``) cuya carpeta ``datos`` se borró después: queda la marca sola. Antes se «recuperaba»
    esa RAM y Chromium abría un perfil vacío (que luego se sellaba encima). Ahora se extrae el sellado del disco."""
    import shutil
    prof, ram, clave = _perfil_con_dato(tmp_path)
    muerto = SP.SealedProfile(prof, key=clave, ram_dir=ram)
    muerto.open()                                      # y el proceso «muere» sin close()
    shutil.rmtree(muerto.dir)
    sp = SP.SealedProfile(prof, key=clave, ram_dir=ram)
    d = sp.open()
    assert sp.stats["recovered"] is False
    assert (d / "Default" / "Cookies").read_bytes() == b"sesion de la cuenta"
    sp.close()


def test_close_normal_sigue_sellando(tmp_path):
    prof, ram, clave = _perfil_con_dato(tmp_path)
    sp = SP.SealedProfile(prof, key=clave, ram_dir=ram)
    d = sp.open()
    (d / "Default" / "Cookies").write_bytes(b"renovada")
    sp.close()
    assert not sp.root.exists()
    sp2 = SP.SealedProfile(prof, key=clave, ram_dir=ram)
    assert (sp2.open() / "Default" / "Cookies").read_bytes() == b"renovada"
    sp2.close()


def test_seal_file_fallo_no_deja_temporal(tmp_path, monkeypatch):
    """Si el sellado falla a mitad, ``dst`` no cambia y no queda ningún temporal (tampoco con el nombre único)."""
    clave = seal.coerce_key(seal.generate_key())
    src = tmp_path / "t.zip"
    src.write_bytes(b"x" * 1000)
    dst = tmp_path / "t.zip.sealed"
    dst.write_bytes(b"anterior")

    def roto(self):
        raise OSError(28, "sin espacio")

    monkeypatch.setattr(SP._Escritor, "terminar", roto)
    with pytest.raises(OSError):
        SP.seal_file(src, dst, clave, SP._CTX_TRAZA)
    assert dst.read_bytes() == b"anterior"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["t.zip", "t.zip.sealed"]


def test_shared_con_seal_profile_avisa_si_el_temporal_no_es_ram(tmp_path, monkeypatch):
    """Con ``browser_model="shared"`` no hay perfil abierto en RAM: las descargas y los archivos de trabajo de las
    trazas van al temporal de Playwright. docs/GUIA.md promete el aviso ``seal_profile_tmp_on_disk`` si ``/tmp`` no es
    tmpfs, pero solo lo daba ``SealedProfile.downloads_dir()``, que ``shared`` nunca llama: justo donde más falta,
    ningún aviso. Ahora se avisa también ahí (una vez por proceso)."""
    import logging

    from _fake_pw import browser_with
    from talos import browser as B
    from talos.config import Config

    monkeypatch.setattr(SP, "_AVISO_TMP", threading.Event())
    monkeypatch.setattr(SP, "_es_ram", lambda p: False)

    class _Corta(Exception):
        pass

    def _open_context(self, *a, **k):
        raise _Corta()                    # basta con llegar hasta aquí: el aviso es antes de lanzar

    monkeypatch.setattr(B.TalosBrowser, "_open_context", _open_context)
    lineas: list = []

    class _H(logging.Handler):
        def emit(self, record):
            lineas.append(record.getMessage())

    h = _H(logging.DEBUG)
    lg = logging.getLogger("talos")
    lg.addHandler(h)
    try:
        br = browser_with(Config(storage_dir=tmp_path / "st", browser_model="shared", seal_profile=True,
                                 seal_key=seal.generate_key(), min_delay_ms=0, max_delay_ms=0))
        with pytest.raises(_Corta):
            with br.context("a"):
                pass
    finally:
        lg.removeHandler(h)
    assert sum("seal_profile_tmp_on_disk" in ln for ln in lineas) == 1
