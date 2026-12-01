"""Perfil de Chromium sellado en reposo (``Config.seal_profile``, ``talos/sealedprofile.py``), sin Chromium.

Se simula «fuera de Windows» con ``talos.seal.has_dpapi`` → ``False`` y una carpeta temporal como «RAM»
(``seal_profile_dir``). Las pruebas con Chromium real están en ``test_perfil_sellado_real.py``."""
from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from _fake_pw import FakeContext, browser_with
from talos import seal
from talos import sealedprofile as SP
from talos.config import Config
from talos.profilelock import ProfileInUseError
from talos.seal import SealKeyError
from talos.sealedprofile import SEALED_NAME, SealedProfile, SealedProfileError

CENTINELA = b"CENTINELA_T16_unit"


@pytest.fixture(autouse=True)
def _posix(monkeypatch):
    """Sin DPAPI (como Linux) y sin claves del entorno."""
    monkeypatch.setattr(seal, "has_dpapi", lambda: False)
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)


class _Lista(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lineas: list = []

    def emit(self, record):
        self.lineas.append(record.getMessage())

    @property
    def text(self) -> str:
        return "\n".join(self.lineas)


@pytest.fixture
def registros():
    """Lo que se loguea bajo ``talos`` (el logger raíz de Talos no propaga, así que caplog no lo ve)."""
    from talos.metrics import get_logger
    get_logger("talos.sealedprofile")
    h = _Lista()
    lg = logging.getLogger("talos")
    lg.addHandler(h)
    try:
        yield h
    finally:
        lg.removeHandler(h)


@pytest.fixture
def clave():
    return seal.generate_key()


@pytest.fixture
def ram(tmp_path):
    d = tmp_path / "ram"
    d.mkdir()
    return d


def _perfil_chromium(d: Path) -> None:
    """Un perfil de juguete con la forma del de Chromium."""
    (d / "Default" / "Local Storage" / "leveldb").mkdir(parents=True)
    (d / "Default" / "Local Storage" / "leveldb" / "000003.log").write_bytes(b"tok=" + CENTINELA + b"_LS")
    (d / "Default" / "Cookies").write_bytes(b"SQLite format 3\0" + CENTINELA + b"_CK")
    (d / "Default" / "IndexedDB" / "vacia").mkdir(parents=True)
    (d / "Default" / "Cache" / "Cache_Data").mkdir(parents=True)
    (d / "Default" / "Cache" / "Cache_Data" / "f_0").write_bytes(b"cache " + CENTINELA)
    (d / "Default" / "GPUCache").mkdir()
    (d / "Default" / "GPUCache" / "data_0").write_bytes(b"\0" * 1000)
    (d / "BrowserMetrics").mkdir()
    (d / "BrowserMetrics" / "x.pma").write_bytes(b"\0" * 100)
    (d / "Local State").write_text('{"os_crypt": {}}', encoding="utf-8")
    (d / "fp.json").write_text("{}", encoding="utf-8")
    (d / "ñandú ü.bin").write_bytes(os.urandom(300_000))         # nombre no ASCII, binario que no comprime
    (d / "SingletonLock").write_text("host-1", encoding="utf-8")


def _arbol(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): (p.read_bytes() if p.is_file() else None)
            for p in sorted(d.rglob("*"))}


def _sin_centinela(d: Path) -> list:
    return [p for p in d.rglob("*") if p.is_file() and CENTINELA in p.read_bytes()]


def _abierto(tmp_path, ram, clave, nombre="cuenta_a"):
    prof = tmp_path / "storage" / nombre
    prof.mkdir(parents=True, exist_ok=True)
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    return prof, sp, sp.open()


# ---- formato: ida y vuelta, exclusiones, trozos -------------------------------------------------------------------
def test_ida_y_vuelta_de_una_carpeta_en_muchos_trozos(tmp_path, clave):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    _perfil_chromium(src)
    os.utime(src / "fp.json", (1_700_000_000, 1_700_000_000))
    k = seal.coerce_key(clave)
    st = SP.seal_dir(src, tmp_path / "s.bin", k, "cuenta_a", trozo=4096)
    assert st["bytes_sealed"] > 300_000 // 4096 * 4096          # el binario aleatorio no comprime: muchos trozos
    SP.open_dir(tmp_path / "s.bin", dst, k, "cuenta_a")
    esperado = {r: v for r, v in _arbol(src).items()
                if not r.startswith(("Default/Cache", "Default/GPUCache", "BrowserMetrics", "SingletonLock"))}
    assert _arbol(dst) == esperado
    assert int((dst / "fp.json").stat().st_mtime) == 1_700_000_000


def test_el_archivo_sellado_no_lleva_nada_en_claro(tmp_path, clave):
    src = tmp_path / "src"
    src.mkdir()
    _perfil_chromium(src)
    SP.seal_dir(src, tmp_path / "s.bin", seal.coerce_key(clave), "cuenta_a")
    crudo = (tmp_path / "s.bin").read_bytes()
    assert CENTINELA not in crudo and b"Local Storage" not in crudo and b"fp.json" not in crudo
    assert crudo.startswith(b"TSP1")


def test_destino_rechaza_rutas_que_escapan(tmp_path):
    for malo in ("../x", "/etc/passwd", "a/../../b", "a\\b", ""):
        with pytest.raises(SealedProfileError):
            SP._destino(tmp_path, malo)
    assert SP._destino(tmp_path, "Default/Cookies") == tmp_path / "Default" / "Cookies"


def test_fs_type_lee_mountinfo():
    mi = ("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
          "30 22 0:5 / /dev/shm rw,nosuid - tmpfs none rw\n"
          "31 22 0:6 / /run/mi\\040ram rw - tmpfs tmpfs rw\n")
    assert SP.fs_type("/dev/shm/talos-1/x", mi) == "tmpfs"
    assert SP.fs_type("/dev/shmx", mi) == "ext4"
    assert SP.fs_type("/run/mi ram/a", mi) == "tmpfs"
    assert SP.fs_type("/home/dev", mi) == "ext4"


def test_sin_carpeta_en_ram_es_error_claro(monkeypatch):
    monkeypatch.setattr(SP, "_es_ram", lambda p: False)
    with pytest.raises(SealedProfileError, match="seal_profile_dir"):
        SP._ram_base(None)


# ---- clave e identidad ------------------------------------------------------------------------------------------
def test_sin_clave_error_claro_y_nada_tocado(tmp_path, ram):
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    with pytest.raises(SealKeyError, match="TALOS_SEAL_KEY"):
        SealedProfile(prof, ram_dir=ram)
    assert list(prof.iterdir()) == [] and list(ram.iterdir()) == []


def test_clave_del_entorno_vale(tmp_path, ram, clave, monkeypatch):
    monkeypatch.setenv(seal.ENV_KEY, clave)
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    sp = SealedProfile(prof, ram_dir=ram)
    sp.open()
    sp.close()
    assert (prof / SEALED_NAME).exists()


def test_otra_clave_o_sin_ella_no_abre_y_el_sellado_queda_intacto(tmp_path, ram, clave):
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    (datos / "x").write_bytes(CENTINELA)
    sp.close()
    antes = (prof / SEALED_NAME).read_bytes()
    with pytest.raises(SealedProfileError, match="otra clave"):
        SealedProfile(prof, key=seal.generate_key(), ram_dir=ram).open()
    with pytest.raises(SealedProfileError, match="no hay clave"):
        SP.open_dir(prof / SEALED_NAME, tmp_path, None, prof.name)
    assert (prof / SEALED_NAME).read_bytes() == antes
    assert list((ram / f"talos-{SP._uid()}").iterdir()) == []          # nada en claro quedó en la RAM
    sp2 = SealedProfile(prof, key=clave, ram_dir=ram)
    assert (sp2.open() / "x").read_bytes() == CENTINELA                 # con la buena, abre


def test_el_sellado_de_otra_identidad_no_abre(tmp_path, ram, clave):
    prof, sp, datos = _abierto(tmp_path, ram, clave, "cuenta_a")
    (datos / "x").write_bytes(CENTINELA)
    sp.close()
    otro = tmp_path / "storage" / "cuenta_b"
    otro.mkdir()
    shutil.copy2(prof / SEALED_NAME, otro / SEALED_NAME)
    with pytest.raises(SealedProfileError, match="otra identidad"):
        SealedProfile(otro, key=clave, ram_dir=ram).open()


def test_worker_sembrado_de_un_perfil_sellado_abre_con_lo_de_la_base(tmp_path, ram, clave):
    """``run_concurrent`` siembra el perfil del worker re-sellando el de la base para la carpeta del worker (copiado
    tal cual daría el error de otra identidad): abre con lo de la base y no deja nada en claro. Más casos en
    ``test_perfil_sellado_bordes.py``."""
    from talos.concurrent import _seed_worker_profile
    prof, sp, datos = _abierto(tmp_path, ram, clave, "cuenta_a")
    (datos / "x").write_bytes(CENTINELA)
    sp.close()
    _seed_worker_profile(tmp_path / "storage", "cuenta_a", "cuenta_a#w1", config=_cfg(tmp_path, ram, clave))
    # .cuenta_a#w1.cambio es el candado hermano con el que se publica la carpeta (r6), como el que deja abrir el perfil
    (worker,) = [p for p in (tmp_path / "storage").iterdir() if p.name != "cuenta_a" and not p.name.endswith(".cambio")]
    assert sorted(p.name for p in worker.iterdir()) == [SEALED_NAME]
    sp2 = SealedProfile(worker, key=clave, ram_dir=ram)
    assert (sp2.open() / "x").read_bytes() == CENTINELA
    sp2.close()
    assert not _sin_centinela(tmp_path / "storage")


@pytest.mark.parametrize("dano", ["voltear", "cortar_final", "quitar_ultimo", "permutar", "basura_al_final",
                                  "cabecera"])
def test_alterado_o_truncado_no_abre_y_no_deja_claro(tmp_path, ram, clave, dano):
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    sp = SealedProfile(prof, key=clave, ram_dir=ram, chunk=4096)
    datos = sp.open()
    (datos / "grande.bin").write_bytes(os.urandom(40_000))
    sp.close()
    p = prof / SEALED_NAME
    b = bytearray(p.read_bytes())
    trozos, i = [], SP._CABECERA                        # (inicio, fin) de cada trozo
    while i < len(b):
        n = int.from_bytes(b[i + 1:i + 5], "big")
        trozos.append((i, i + 5 + n))
        i += 5 + n
    assert len(trozos) >= 5
    if dano == "voltear":
        b[trozos[2][0] + 40] ^= 1
    elif dano == "cortar_final":
        b = b[:-7]
    elif dano == "quitar_ultimo":
        b = b[:trozos[-1][0]]
    elif dano == "permutar":
        (a0, a1), (b0, b1) = trozos[1], trozos[2]
        b = b[:a0] + b[b0:b1] + b[a0:a1] + b[b1:]
    elif dano == "basura_al_final":
        b += b"\x01" + (10).to_bytes(4, "big") + b"0123456789"
    else:
        b[5] ^= 1                                       # id del archivo: cambia el contexto de todos los trozos
    p.write_bytes(bytes(b))
    with pytest.raises(SealedProfileError):
        SealedProfile(prof, key=clave, ram_dir=ram, chunk=4096).open()
    assert list((ram / f"talos-{SP._uid()}").iterdir()) == []


# ---- recuperación (corte a mitad) -----------------------------------------------------------------------------------
def test_tmp_huerfano_se_borra_al_abrir(tmp_path, ram, clave):
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    sp.close()
    (prof / ".talos_profile.tmp").write_bytes(b"TSP1 a medias")
    SealedProfile(prof, key=clave, ram_dir=ram).open()
    assert not (prof / ".talos_profile.tmp").exists()


def test_carpeta_en_ram_con_marca_de_un_dueno_muerto_se_reusa(tmp_path, ram, clave):
    """Corte durante la sesión: el claro de RAM (con su marca) es lo más nuevo; el sellado de disco, el último cierre."""
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    (datos / "viejo").write_bytes(b"1")
    sp.close()
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    datos = sp.open()
    (datos / "nuevo").write_bytes(CENTINELA)              # ... y el proceso muere aquí, sin close()
    del sp
    sp2 = SealedProfile(prof, key=clave, ram_dir=ram)
    d2 = sp2.open()
    assert sp2.stats["recovered"] is True
    assert (d2 / "nuevo").read_bytes() == CENTINELA and (d2 / "viejo").exists()
    sp2.close()
    sp3 = SealedProfile(prof, key=clave, ram_dir=ram)
    assert (sp3.open() / "nuevo").read_bytes() == CENTINELA and sp3.stats["recovered"] is False


def test_reusar_la_ram_exige_la_clave_del_sellado(tmp_path, ram, clave):
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    sp.close()
    SealedProfile(prof, key=clave, ram_dir=ram).open()     # muere sin cerrar
    with pytest.raises(SealedProfileError, match="otra clave"):
        SealedProfile(prof, key=seal.generate_key(), ram_dir=ram).open()


def test_carpeta_en_ram_sin_marca_se_descarta(tmp_path, ram, clave):
    """Corte durante la extracción (o mientras se borraba): sin la marca no se reusa, se extrae de nuevo."""
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    (datos / "bueno").write_bytes(b"ok")
    sp.close()
    raiz = SP._raiz_por_perfil(ram, prof)
    (raiz / "datos").mkdir(parents=True)
    (raiz / "datos" / "a_medias").write_bytes(b"?")
    d = SealedProfile(prof, key=clave, ram_dir=ram).open()
    assert (d / "bueno").read_bytes() == b"ok" and not (d / "a_medias").exists()


def test_corte_al_sellar_deja_el_sellado_anterior_y_el_claro_solo_en_ram(tmp_path, ram, clave, monkeypatch):
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    (datos / "v1").write_bytes(b"1")
    sp.close()
    antes = (prof / SEALED_NAME).read_bytes()
    sp = SealedProfile(prof, key=clave, ram_dir=ram, chunk=4096)
    datos = sp.open()
    (datos / "v2").write_bytes(os.urandom(50_000))
    original = SP._Escritor._emitir
    cuenta = {"n": 0}

    def emitir(self, datos, ultimo):
        cuenta["n"] += 1
        if cuenta["n"] == 3:
            raise OSError(28, "No space left on device")  # el disco se llena a mitad del sellado
        return original(self, datos, ultimo)

    monkeypatch.setattr(SP._Escritor, "_emitir", emitir)
    with pytest.raises(OSError):
        sp.close()
    assert (prof / SEALED_NAME).read_bytes() == antes        # el anterior, entero
    assert not (prof / ".talos_profile.tmp").exists()
    assert (SP._raiz_por_perfil(ram, prof) / ".completo").exists()
    monkeypatch.setattr(SP._Escritor, "_emitir", original)
    sp2 = SealedProfile(prof, key=clave, ram_dir=ram)
    d2 = sp2.open()
    assert sp2.stats["recovered"] and (d2 / "v2").exists()     # nada se perdió: vuelve desde la RAM


def test_corte_tras_publicar_y_antes_de_borrar_la_ram(tmp_path, ram, clave, monkeypatch):
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    (datos / "v").write_bytes(b"2")
    with monkeypatch.context() as m:
        m.setattr(SP.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        m.setattr(SP, "_quitar", lambda p: None)                 # tampoco llegó a borrar la marca
        with pytest.raises(KeyboardInterrupt):
            sp.close()
    d = SealedProfile(prof, key=clave, ram_dir=ram).open()
    assert (d / "v").read_bytes() == b"2"


# ---- migración desde un perfil en claro ------------------------------------------------------------------------------
def test_migra_un_perfil_en_claro_y_lo_borra_del_disco(tmp_path, ram, clave):
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    _perfil_chromium(prof)
    (prof / ".talos.lock").write_bytes(b"123\n")
    (prof / ".talos_session").write_bytes(b"TSK1 sellado aparte")
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    datos = sp.open()
    assert sorted(p.name for p in prof.iterdir()) == [".talos.lock", SEALED_NAME, ".talos_session"]
    assert _sin_centinela(prof) == []
    assert (datos / "Default" / "Local Storage" / "leveldb" / "000003.log").read_bytes().endswith(b"_LS")
    assert not (datos / "Default" / "Cache").exists()        # la caché no se migra


def test_migracion_cortada_tras_publicar_solo_borra_el_claro(tmp_path, ram, clave):
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    _perfil_chromium(prof)
    tmp = tmp_path / "s.bin"
    SP.seal_dir(prof, tmp, seal.coerce_key(clave), prof.name)
    os.replace(tmp, prof / SEALED_NAME)
    (prof / ".talos_profile.migrando").write_bytes(b"")       # murió antes de borrar el claro
    datos = SealedProfile(prof, key=clave, ram_dir=ram).open()
    assert _sin_centinela(prof) == [] and not (prof / ".talos_profile.migrando").exists()
    assert (datos / "fp.json").exists()


def test_migracion_cortada_antes_de_publicar_se_repite(tmp_path, ram, clave):
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    _perfil_chromium(prof)
    (prof / ".talos_profile.migrando").write_bytes(b"")
    (prof / ".talos_profile.tmp").write_bytes(b"TSP1 a medias")
    datos = SealedProfile(prof, key=clave, ram_dir=ram).open()
    assert _sin_centinela(prof) == [] and (datos / "Default" / "Cookies").exists()


def test_claro_junto_al_sellado_sin_marca_es_error(tmp_path, ram, clave):
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    sp.close()
    (prof / "Default").mkdir()
    (prof / "Default" / "Cookies").write_bytes(b"nuevo en claro")
    with pytest.raises(SealedProfileError, match="en claro junto al sellado"):
        SealedProfile(prof, key=clave, ram_dir=ram).open()
    assert (prof / "Default" / "Cookies").exists()            # no se borra nada sin saber cuál manda


# ---- carpeta en RAM ----------------------------------------------------------------------------------------------
@pytest.mark.skipif(os.name == "nt", reason="dueño y enlaces POSIX")
def test_raiz_en_ram_ajena_o_enlace_se_rechaza(tmp_path, clave):
    base = tmp_path / "shm"
    base.mkdir()
    (tmp_path / "otro").mkdir()
    os.symlink(tmp_path / "otro", base / f"talos-{os.getuid()}")
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    with pytest.raises(SealedProfileError, match="enlace"):
        SealedProfile(prof, key=clave, ram_dir=base).open()


@pytest.mark.skipif(os.name == "nt", reason="permisos POSIX")
def test_permisos_de_la_carpeta_en_ram_y_del_sellado(tmp_path, ram, clave):
    prof, sp, datos = _abierto(tmp_path, ram, clave)
    (datos / "Default").mkdir()
    (datos / "Default" / "x").write_bytes(b"1")
    sp.close()
    assert (prof / SEALED_NAME).stat().st_mode & 0o777 == 0o600
    d = SealedProfile(prof, key=clave, ram_dir=ram).open()
    assert (ram / f"talos-{os.getuid()}").stat().st_mode & 0o777 == 0o700
    assert (d / "Default").stat().st_mode & 0o777 == 0o700
    assert (d / "Default" / "x").stat().st_mode & 0o777 == 0o600


def test_data_dir_for(tmp_path, ram, clave):
    prof = tmp_path / "storage" / "a"
    assert SP.data_dir_for(Config(storage_dir=tmp_path / "storage"), prof) == prof
    cfg = Config(storage_dir=tmp_path / "storage", seal_profile=True, seal_profile_dir=str(ram), seal_key=clave)
    assert SP.data_dir_for(cfg, prof) == SP._raiz_por_perfil(ram, prof) / "datos"


# ---- TalosBrowser.context ---------------------------------------------------------------------------------------
class _Escribe(FakeContext):
    """Simula a Chromium: escribe en su user-data-dir al cerrar."""
    datos: Path = None

    def close(self):
        if _Escribe.datos is not None:
            (_Escribe.datos / "Default").mkdir(exist_ok=True)
            (_Escribe.datos / "Default" / "Cookies").write_bytes(CENTINELA + b"_CK")
        super().close()


def _cfg(tmp_path, ram, clave, **kw):
    return Config(storage_dir=tmp_path / "storage", seal_profile=True, seal_profile_dir=str(ram), seal_key=clave,
                  **kw)


def test_context_lanza_chromium_en_ram_y_deja_solo_el_sellado_en_disco(tmp_path, ram, clave):
    br = browser_with(_cfg(tmp_path, ram, clave), factory=_Escribe)
    with br.context("cuenta_a") as ctx:
        udd = Path(br._pw.chromium.launches[0][0])
        _Escribe.datos = udd
        assert udd == SP._raiz_por_perfil(ram, br.profile_dir("cuenta_a")) / "datos" and udd.is_dir()
    _Escribe.datos = None
    prof = br.profile_dir("cuenta_a")
    assert ctx.closed
    assert sorted(p.name for p in prof.iterdir()) == [".talos.lock", SEALED_NAME]
    assert _sin_centinela(prof) == [] and not udd.exists()
    br2 = browser_with(_cfg(tmp_path, ram, clave))
    with br2.context("cuenta_a"):
        udd2 = Path(br2._pw.chromium.launches[0][0])
        assert (udd2 / "Default" / "Cookies").read_bytes() == CENTINELA + b"_CK"


def test_context_sin_clave_falla_antes_de_lanzar_y_suelta_el_candado(tmp_path, ram, clave):
    cfg = Config(storage_dir=tmp_path / "storage", seal_profile=True, seal_profile_dir=str(ram))
    br = browser_with(cfg)
    with pytest.raises(SealKeyError):
        with br.context("a"):
            pass
    assert br._pw.chromium.launches == []
    br2 = browser_with(_cfg(tmp_path, ram, clave))
    with br2.context("a"):                                     # el candado quedó libre
        pass


def test_context_con_otra_clave_no_lanza_ni_pisa_el_sellado(tmp_path, ram, clave):
    br = browser_with(_cfg(tmp_path, ram, clave))
    with br.context("a"):
        pass
    sellado = br.profile_dir("a") / SEALED_NAME
    antes = sellado.read_bytes()
    br2 = browser_with(_cfg(tmp_path, ram, seal.generate_key()))
    with pytest.raises(SealedProfileError, match="otra clave"):
        with br2.context("a"):
            pass
    assert br2._pw.chromium.launches == [] and sellado.read_bytes() == antes


def test_flag_apagado_sin_sellado_es_como_antes(tmp_path):
    br = browser_with(Config(storage_dir=tmp_path / "storage"))
    with br.context("a"):
        pass
    assert Path(br._pw.chromium.launches[0][0]) == br.profile_dir("a")
    assert not (br.profile_dir("a") / SEALED_NAME).exists()


def test_flag_apagado_con_un_perfil_sellado_se_niega(tmp_path, ram, clave):
    br = browser_with(_cfg(tmp_path, ram, clave))
    with br.context("a"):
        pass
    br2 = browser_with(Config(storage_dir=tmp_path / "storage"))
    with pytest.raises(SealedProfileError, match="está sellado"):
        with br2.context("a"):
            pass
    assert br2._pw.chromium.launches == []


def test_en_windows_no_cambia_nada(tmp_path, ram, clave, monkeypatch, registros):
    monkeypatch.setattr(seal, "has_dpapi", lambda: True)
    monkeypatch.setattr(SP, "_AVISO_WINDOWS", threading.Event())
    br = browser_with(Config(storage_dir=tmp_path / "storage", seal_profile=True, seal_profile_dir=str(ram)))
    with br.context("a"):
        pass
    assert Path(br._pw.chromium.launches[0][0]) == br.profile_dir("a")
    assert not (br.profile_dir("a") / SEALED_NAME).exists() and list(ram.iterdir()) == []
    assert "seal_profile_not_applied" in registros.text


def test_si_falla_el_sellado_se_avisa_y_el_claro_queda_solo_en_ram(tmp_path, ram, clave, monkeypatch, registros):
    br = browser_with(_cfg(tmp_path, ram, clave))
    with monkeypatch.context() as m:
        m.setattr(SP, "seal_dir", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "lleno")))
        with br.context("a"):
            udd = Path(br._pw.chromium.launches[0][0])
            (udd / "x").write_bytes(CENTINELA)
    assert "profile_seal_failed" in registros.text and "OSError" in registros.text
    assert not (br.profile_dir("a") / SEALED_NAME).exists() and (udd / "x").exists()
    br2 = browser_with(_cfg(tmp_path, ram, clave))
    with br2.context("a"):                                     # el candado se soltó y lo de RAM vuelve
        assert (Path(br2._pw.chromium.launches[0][0]) / "x").read_bytes() == CENTINELA


def test_dos_duenos_el_segundo_espera_y_abre_lo_que_sello_el_primero(tmp_path, ram, clave):
    """Carrera «B extrae mientras A sella»: A sella ANTES de soltar el candado, así que B (que espera el candado) abre
    lo que A acaba de sellar, nunca el sellado anterior ni una carpeta a medias."""
    cfg = _cfg(tmp_path, ram, clave, identity_wait_s=20)
    dentro, fuera = threading.Event(), threading.Event()
    vio: dict = {}

    def a():
        br = browser_with(cfg)
        with br.context("compartida"):
            (Path(br._pw.chromium.launches[0][0]) / "de_a").write_bytes(b"A")
            dentro.set()
            time.sleep(0.4)

    def b():
        dentro.wait(5)
        br = browser_with(cfg)
        with br.context("compartida"):
            udd = Path(br._pw.chromium.launches[0][0])
            vio["b"] = (udd / "de_a").read_bytes()
            time.sleep(0.3)                     # si A borrara la RAM tras soltar el candado, se la quitaría a B aquí
            (udd / "de_b").write_bytes(b"B")
        fuera.set()

    ta, tb = threading.Thread(target=a), threading.Thread(target=b)
    ta.start()
    tb.start()
    ta.join(30)
    tb.join(30)
    assert fuera.is_set() and vio["b"] == b"A"
    br = browser_with(cfg)
    with br.context("compartida"):                # lo de los dos quedó sellado
        udd = Path(br._pw.chromium.launches[0][0])
        assert (udd / "de_a").read_bytes() == b"A" and (udd / "de_b").read_bytes() == b"B"


def test_mismo_perfil_sin_espera_da_profile_in_use(tmp_path, ram, clave):
    cfg = _cfg(tmp_path, ram, clave)
    br = browser_with(cfg)
    with br.context("a"):
        err: list = []

        def otro():
            try:
                with browser_with(cfg).context("a"):
                    pass
            except ProfileInUseError as exc:
                err.append(exc)

        t = threading.Thread(target=otro)
        t.start()
        t.join(10)
        assert len(err) == 1


def test_cache_de_recursos_por_identidad_con_perfil_sellado_va_en_la_ram_sin_aviso(tmp_path, ram, clave, registros):
    """Con el perfil sellado la caché por identidad no se apaga ni avisa: su carpeta va dentro de la carpeta en RAM
    de la identidad (fuera del sellado) y desaparece al cerrar; en el perfil de disco no queda nada."""
    from _fake_pw import browser_with
    from talos import resourcecache as rc

    class _Con(FakeContext):
        def on(self, evento, fn):
            pass
    br = browser_with(_cfg(tmp_path, ram, clave, resource_cache=True, resource_cache_mode="always", resource_cache_scope="identity"),
                      factory=_Con)
    with br.context("a") as ctx:
        cache = ctx.talos_resource_cache
        assert cache is not None and cache.disco is not None
        carpeta = Path(cache.carpeta).resolve()
        assert str(carpeta).startswith(str(ram.resolve())) and carpeta.name == "TalosResourceCache"
        assert carpeta.exists()
    assert not carpeta.exists()                               # la RAM se borró al cerrar
    assert not any(p.name == "TalosResourceCache" for p in br.profile_dir("a").rglob("*"))
    assert "resource_cache_off_sealed_profile" not in registros.text
    assert rc.ResourceCache._registro == {} or all(c is not cache for c in rc.ResourceCache._registro.values())
    with br.context("a") as ctx2:                              # reabrir: caché nueva sobre la carpeta nueva
        assert ctx2.talos_resource_cache is not cache and ctx2.talos_resource_cache.disco is not None


def test_cache_de_recursos_con_perfil_sellado_y_modelo_shared_es_solo_ram(tmp_path, ram, clave):
    """``shared`` no abre el perfil sellado (Chromium no usa su carpeta): la caché no puede ir al disco en claro."""
    br = browser_with(_cfg(tmp_path, ram, clave, resource_cache=True, resource_cache_mode="always", resource_cache_scope="identity",
                           browser_model="shared"))
    c = br._cache_recursos("a")
    assert c is not None and c.disco is None and c.ram is not None
    assert not (br.profile_dir("a") / "TalosResourceCache").exists()


def test_cache_de_recursos_sin_sellar_sigue_en_el_perfil(tmp_path):
    br2 = browser_with(Config(storage_dir=tmp_path / "storage", resource_cache=True, resource_cache_mode="always", resource_cache_scope="identity"))
    c = br2._cache_recursos("a")
    assert c is not None and c.carpeta.parent.name == "a" and c.disco is not None


def test_cookies_de_sesion_siguen_en_el_perfil_de_disco_selladas(tmp_path, ram, clave):
    jar = [{"name": "sid", "value": "CENTINELA_T16_unit_S", "domain": "a.test", "path": "/", "expires": -1,
            "httpOnly": True, "secure": True, "sameSite": "Lax"}]
    br = browser_with(_cfg(tmp_path, ram, clave, persist_session_cookies=True), factory=lambda: FakeContext(jar=jar))
    with br.context("a"):
        pass
    prof = br.profile_dir("a")
    assert (prof / ".talos_session").exists() and seal.file_is_sealed(prof / ".talos_session")
    assert _sin_centinela(prof) == []


@pytest.mark.skipif(sys.platform != "linux", reason="tmpfs por defecto solo en Linux")
def test_por_defecto_usa_dev_shm_en_linux(tmp_path, clave):
    prof = tmp_path / "storage" / "a"
    prof.mkdir(parents=True)
    sp = SealedProfile(prof, key=clave)
    d = sp.open()
    try:
        assert SP.fs_type(d) in ("tmpfs", "ramfs")
    finally:
        sp.close()
