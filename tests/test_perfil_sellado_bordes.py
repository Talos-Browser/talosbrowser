"""Bordes del perfil sellado (``Config.seal_profile``): re-sellado para otra carpeta, siembra de los workers de
``run_concurrent``, marcador del watchdog de ``item_budget_s``, ``export_profile``/``import_profile`` y la marca de la
RAM con el id del sellado. Sin Chromium: «fuera de Windows» simulado (``talos.seal.has_dpapi`` → ``False``) y una
carpeta temporal como RAM. Con Chromium real: ``test_perfil_sellado_bordes_real.py``."""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from _fake_pw import browser_with
from talos import seal
from talos import sealedprofile as SP
from talos.config import Config
from talos.profilelock import ProfileInUseError, ProfileLock
from talos.seal import SealKeyError
from talos.sealedprofile import SEALED_NAME, SealedProfile, SealedProfileError

CENT = b"CENTINELA_T19_unit"


@pytest.fixture(autouse=True)
def _posix(monkeypatch):
    monkeypatch.setattr(seal, "has_dpapi", lambda: False)
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)


@pytest.fixture
def clave():
    return seal.generate_key()


@pytest.fixture
def ram(tmp_path):
    d = tmp_path / "ram"
    d.mkdir()
    return d


class _Lista(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lineas: list = []

    def emit(self, record):
        self.lineas.append(record.getMessage())


@pytest.fixture
def registros():
    from talos.metrics import get_logger
    get_logger("talos.sealedprofile")
    h = _Lista()
    lg = logging.getLogger("talos")
    lg.addHandler(h)
    try:
        yield h
    finally:
        lg.removeHandler(h)


def _con_centinela(d: Path) -> list:
    """Archivos bajo ``d`` que llevan el centinela en claro (UTF-8 o UTF-16)."""
    agujas = (CENT, CENT.decode().encode("utf-16-le"))
    out = []
    for p in d.rglob("*"):
        if p.is_file() and not p.is_symlink():
            b = p.read_bytes()
            if any(a in b for a in agujas):
                out.append(p)
    return out


def _cfg(tmp_path, ram, clave, **kw):
    return Config(storage_dir=tmp_path / "storage", seal_profile=True, seal_profile_dir=str(ram), seal_key=clave, **kw)


def _base_sellada(tmp_path, ram, clave, nombre="cuenta_a", valor=b"v1") -> Path:
    """Perfil ``nombre`` sellado con ``x`` = centinela + valor y una carpeta ``Default``."""
    prof = tmp_path / "storage" / nombre
    prof.mkdir(parents=True, exist_ok=True)
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    d = sp.open()
    (d / "Default").mkdir(exist_ok=True)
    (d / "Default" / "Cookies").write_bytes(CENT + b"_CK_" + valor)
    (d / "x").write_bytes(CENT + b"_" + valor)
    sp.close()
    return prof


def _leer(prof: Path, ram, clave, archivo="x") -> bytes:
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    try:
        return (sp.open() / archivo).read_bytes()
    finally:
        sp.close()


# ---- reseal_file ----------------------------------------------------------------------------------------------------
def test_resellar_para_otra_carpeta_abre_alli_y_ya_no_en_la_de_origen(tmp_path, ram, clave):
    prof = _base_sellada(tmp_path, ram, clave)
    src = prof / SEALED_NAME
    dst = tmp_path / "otro.sellado"
    st = SP.reseal_file(src, dst, seal.coerce_key(clave), "cuenta_a", "cuenta_b")
    assert st["chunks"] >= 1 and dst.stat().st_size == st["bytes_sealed"]
    assert SP._id_archivo(dst) != SP._id_archivo(src)                     # archivo nuevo, id nuevo
    assert CENT not in dst.read_bytes()
    out = tmp_path / "ext"
    out.mkdir()
    SP.open_dir(dst, out, seal.coerce_key(clave), "cuenta_b")
    assert (out / "x").read_bytes() == CENT + b"_v1"
    with pytest.raises(SealedProfileError, match="otra identidad"):
        SP.check_key(dst, seal.coerce_key(clave), "cuenta_a")              # ya no es de la carpeta de origen


def test_resellar_en_muchos_trozos_conserva_todo(tmp_path, clave):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "azar.bin").write_bytes(os.urandom(200_000))
    (src_dir / "sub").mkdir()
    (src_dir / "sub" / "c").write_bytes(CENT)
    sellado = tmp_path / "a.sellado"
    SP.seal_dir(src_dir, sellado, seal.coerce_key(clave), "a", trozo=4096)
    st = SP.reseal_file(sellado, tmp_path / "b.sellado", seal.coerce_key(clave), "a", "b")
    assert st["chunks"] > 20
    out = tmp_path / "out"
    out.mkdir()
    SP.open_dir(tmp_path / "b.sellado", out, seal.coerce_key(clave), "b")
    assert (out / "azar.bin").read_bytes() == (src_dir / "azar.bin").read_bytes()
    assert (out / "sub" / "c").read_bytes() == CENT


def test_resellar_con_otra_clave_u_otro_origen_falla_y_no_deja_destino(tmp_path, ram, clave):
    prof = _base_sellada(tmp_path, ram, clave)
    dst = tmp_path / "otro.sellado"
    with pytest.raises(SealedProfileError, match="otra clave"):
        SP.reseal_file(prof / SEALED_NAME, dst, seal.coerce_key(seal.generate_key()), "cuenta_a", "cuenta_b")
    assert not dst.exists()
    with pytest.raises(SealedProfileError, match="otra identidad"):
        SP.reseal_file(prof / SEALED_NAME, dst, seal.coerce_key(clave), "cuenta_z", "cuenta_b")
    assert not dst.exists()


@pytest.mark.parametrize("dano", ["cortar_final", "basura_al_final", "voltear_ultimo"])
def test_resellar_un_sellado_alterado_falla_y_no_deja_destino(tmp_path, clave, dano):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "azar.bin").write_bytes(os.urandom(50_000))
    sellado = tmp_path / "a.sellado"
    SP.seal_dir(src_dir, sellado, seal.coerce_key(clave), "a", trozo=4096)
    b = bytearray(sellado.read_bytes())
    if dano == "cortar_final":
        b = b[:-10]
    elif dano == "basura_al_final":
        b += b"x"
    else:
        b[-5] ^= 1
    sellado.write_bytes(bytes(b))
    dst = tmp_path / "b.sellado"
    with pytest.raises(SealedProfileError):
        SP.reseal_file(sellado, dst, seal.coerce_key(clave), "a", "b")
    assert not dst.exists()


# ---- siembra de los workers de run_concurrent ------------------------------------------------------------------------
def test_worker_sembrado_de_una_base_sellada_abre_con_lo_de_la_base(tmp_path, ram, clave):
    from talos.concurrent import _seed_worker_profile
    _base_sellada(tmp_path, ram, clave)
    storage = tmp_path / "storage"
    _seed_worker_profile(storage, "cuenta_a", "cuenta_a#w1", config=_cfg(tmp_path, ram, clave))
    worker = storage / "cuenta_a#w1"
    assert sorted(p.name for p in worker.iterdir()) == [SEALED_NAME]       # ni claro, ni candado copiado
    assert _leer(worker, ram, clave) == CENT + b"_v1"
    assert _leer(storage / "cuenta_a", ram, clave) == CENT + b"_v1"         # la base sigue abriendo
    assert _con_centinela(storage) == [] and list(ram.rglob("datos")) == []
    assert not list(storage.glob("*.tmp-*"))


def test_worker_sin_config_copia_como_antes(tmp_path, ram, clave):
    """Sin ``config`` (o con el flag apagado) la siembra es la copia de siempre: el sellado copiado tal cual sigue
    atado a la carpeta de la base y no abre en el worker (nunca abre uno vacío ni en claro)."""
    from talos.concurrent import _seed_worker_profile
    _base_sellada(tmp_path, ram, clave)
    storage = tmp_path / "storage"
    _seed_worker_profile(storage, "cuenta_a", "cuenta_a#w1")
    assert (storage / "cuenta_a#w1" / SEALED_NAME).read_bytes() == (storage / "cuenta_a" / SEALED_NAME).read_bytes()
    with pytest.raises(SealedProfileError, match="otra identidad"):
        SealedProfile(storage / "cuenta_a#w1", key=clave, ram_dir=ram).open()


def test_worker_de_una_base_en_claro_se_siembra_sellado_sin_copiar_el_claro(tmp_path, ram, clave):
    from talos.concurrent import _seed_worker_profile
    storage = tmp_path / "storage"
    base = storage / "cuenta_a"
    (base / "Default").mkdir(parents=True)
    (base / "Default" / "Cookies").write_bytes(CENT + b"_CK")
    (base / "Default" / "Cache").mkdir()
    (base / "Default" / "Cache" / "f_0").write_bytes(b"cache")
    (base / "x").write_bytes(CENT + b"_claro")
    _seed_worker_profile(storage, "cuenta_a", "cuenta_a#w1", config=_cfg(tmp_path, ram, clave))
    worker = storage / "cuenta_a#w1"
    assert sorted(p.name for p in worker.iterdir()) == [SEALED_NAME]
    assert _con_centinela(worker) == []
    assert _leer(worker, ram, clave) == CENT + b"_claro"
    sp = SealedProfile(worker, key=clave, ram_dir=ram)
    assert not (sp.open() / "Default" / "Cache").exists()               # la caché no viaja
    sp.close()
    assert (base / "x").exists()                                         # la base la migra su dueño, no la siembra


def test_siembra_espera_a_que_termine_la_migracion_en_curso(tmp_path, ram, clave):
    storage = tmp_path / "storage"
    base = storage / "cuenta_a"
    base.mkdir(parents=True)
    (base / ".talos_profile.migrando").write_bytes(b"")                  # otro está migrando la base ahora mismo
    hecho = tmp_path / "hecho"
    hecho.mkdir()
    (hecho / "x").write_bytes(CENT + b"_migrado")

    def migrador():
        time.sleep(0.3)
        SP.seal_dir(hecho, base / ".talos_profile.tmp", seal.coerce_key(clave), "cuenta_a")
        os.replace(base / ".talos_profile.tmp", base / SEALED_NAME)

    t = threading.Thread(target=migrador)
    t.start()
    dst = tmp_path / "w"
    dst.mkdir()
    st = SP.seed_copy(base, dst, "w", key=clave, wait_s=10)
    t.join(10)
    assert st is not None and st["source"] == "sealed"
    assert _leer(dst, ram, clave) == CENT + b"_migrado"


def test_siembra_sin_sellado_que_llegue_no_siembra(tmp_path, ram, clave):
    from talos.concurrent import _seed_worker_profile
    storage = tmp_path / "storage"
    base = storage / "cuenta_a"
    base.mkdir(parents=True)
    (base / ".talos_profile.migrando").write_bytes(b"")                  # migración muerta antes de publicar
    dst = tmp_path / "w"
    dst.mkdir()
    t0 = time.monotonic()
    assert SP.seed_copy(base, dst, "w", key=clave, wait_s=0.3) is None
    assert time.monotonic() - t0 < 5 and list(dst.iterdir()) == []
    (base / ".talos_profile.migrando").unlink()
    _seed_worker_profile(storage, "cuenta_a", "cuenta_a#w1", config=_cfg(tmp_path, ram, clave))
    assert not (storage / "cuenta_a#w1").exists()                       # base vacía: el worker empieza de cero
    assert not list(storage.glob("*.tmp-*"))


def test_siembra_que_se_cruza_con_la_migracion_descarta_lo_leido(tmp_path, ram, clave, monkeypatch):
    """La base en claro empieza a migrarse mientras se lee: lo leído puede ir a medias, así que se descarta y se
    re-sella el sellado que publicó la migración."""
    base = tmp_path / "storage" / "cuenta_a"
    base.mkdir(parents=True)
    (base / "x").write_bytes(CENT + b"_claro")
    original = SP.seal_dir

    def seal_dir_y_migra(src, dst, key, context, **kw):
        st = original(src, dst, key, context, **kw)
        if Path(src) == base:                       # «el dueño» migra mientras la siembra leía
            original(base, base / ".talos_profile.tmp", key, "cuenta_a")
            os.replace(base / ".talos_profile.tmp", base / SEALED_NAME)
            (base / "x").unlink()
        return st

    monkeypatch.setattr(SP, "seal_dir", seal_dir_y_migra)
    dst = tmp_path / "w"
    dst.mkdir()
    st = SP.seed_copy(base, dst, "w", key=clave)
    assert st["source"] == "sealed"
    assert _leer(dst, ram, clave) == CENT + b"_claro"


def test_siembra_re_sella_las_cookies_de_sesion(tmp_path, ram, clave):
    from talos import session_cookies as SC
    from talos.concurrent import _seed_worker_profile
    base = _base_sellada(tmp_path, ram, clave)
    rec = [{"cookie": {"name": "sid", "value": CENT.decode() + "_S", "domain": "a.test", "path": "/", "expires": -1,
                       "httpOnly": True, "secure": True, "sameSite": "Lax"}, "seen_at": time.time()}]
    SC.write_records(base, rec, key=clave)
    storage = tmp_path / "storage"
    _seed_worker_profile(storage, "cuenta_a", "cuenta_a#w1", config=_cfg(tmp_path, ram, clave))
    worker = storage / "cuenta_a#w1"
    assert sorted(p.name for p in worker.iterdir()) == [SEALED_NAME, ".talos_session"]
    (got,) = SC.read_records(worker, key=clave)
    assert got["cookie"]["value"] == CENT.decode() + "_S"
    assert _con_centinela(storage) == []


def test_siembra_sin_clave_no_crea_el_worker(tmp_path, ram, clave, registros):
    from talos.concurrent import ParallelBatch
    _base_sellada(tmp_path, ram, clave)
    storage = tmp_path / "storage"
    cfg = Config(storage_dir=storage, seal_profile=True, seal_profile_dir=str(ram))      # sin clave

    class _T:
        config = cfg

    class _R:
        identity = "cuenta_a"

    assert ParallelBatch._worker_identity(_T(), _R(), 1) == "cuenta_a#w1"
    assert not (storage / "cuenta_a#w1").exists() and not list(storage.glob("*.tmp-*"))
    assert any("no se pudo sembrar" in ln for ln in registros.lineas)


@pytest.mark.skipif(sys.platform != "linux", reason="en Windows os.replace no reemplaza un archivo abierto")
def test_siembra_sin_candado_mientras_la_base_sella_una_y_otra_vez(tmp_path, ram, clave):
    """Dos escritores: el dueño de la base cierra (re-sella) en bucle y, a la vez, se siembran 15 workers sin candado.
    Cada siembra lee un sellado entero (el viejo o el nuevo, nunca a medias) y el worker abre una versión válida."""
    base = _base_sellada(tmp_path, ram, clave, valor=b"0")
    parar = threading.Event()
    versiones: list = []

    def dueno():
        i = 0
        while not parar.is_set():
            i += 1
            lock = ProfileLock(base, "cuenta_a").acquire(5)
            try:
                sp = SealedProfile(base, key=clave, ram_dir=ram)
                d = sp.open()
                (d / "x").write_bytes(CENT + b"_" + str(i).encode())
                (d / "relleno").write_bytes(os.urandom(300_000))
                sp.close()
            finally:
                lock.release()
            versiones.append(i)

    t = threading.Thread(target=dueno)
    t.start()
    try:
        vistas = []
        for n in range(15):
            dst = tmp_path / f"w{n}"
            dst.mkdir()
            SP.seed_copy(base, dst, f"w{n}", key=clave)
            vistas.append(_leer(dst, ram, clave))
    finally:
        parar.set()
        t.join(30)
    assert len(versiones) >= 2
    validas = {CENT + b"_" + str(i).encode() for i in [0] + versiones}
    assert all(v in validas for v in vistas), vistas


@pytest.mark.skipif(sys.platform != "linux", reason="en Windows os.replace no reemplaza un archivo que otro hilo lee "
                                                    "(seal_profile no aplica allí; solo se simula)")
def test_parallel_batch_con_perfil_sellado_cada_worker_abre_lo_de_la_base(tmp_path, ram, clave):
    """Lote de 6 consultas con 3 workers sobre ``TalosBrowser.context`` (candado + perfil sellado de verdad; Playwright
    falso): los tres perfiles abren con lo de la base y en disco solo quedan sellados."""
    from talos.concurrent import ParallelBatch
    from talos.runner import RunResult
    _base_sellada(tmp_path, ram, clave)
    cfg = _cfg(tmp_path, ram, clave)
    vistos: dict = {}
    barrera = threading.Barrier(3)

    class _Talos:
        config = cfg

        def run_recipe(self, recipe, query, params=None, identity=None, **kw):
            br = browser_with(cfg)
            ident = identity or recipe.identity
            with br.context(ident):
                udd = Path(br._pw.chromium.launches[-1][0])
                dato = (udd / "x").read_bytes()
                (udd / "x").write_bytes(dato + b"+" + str(query).encode())     # lo que aprende el worker, en SU perfil
            try:
                barrera.wait(5)                      # los tres workers existen a la vez
            except threading.BrokenBarrierError:
                pass
            vistos.setdefault(ident, []).append(dato.split(b"+")[0])
            return RunResult(recipe.name, query, ok=True, data={"x": dato.decode()})

    class _Receta:
        name, identity = "r", "cuenta_a"

    res = ParallelBatch(lambda: _Talos(), max_workers=3).run(_Receta(), [str(i) for i in range(6)])
    assert all(r.ok for r in res), [r.error for r in res]
    assert set(vistos) == {"cuenta_a", "cuenta_a#w1", "cuenta_a#w2"}
    assert all(v == CENT + b"_v1" for vs in vistos.values() for v in vs)
    storage = tmp_path / "storage"
    for nombre in ("cuenta_a", "cuenta_a#w1", "cuenta_a#w2"):
        assert sorted(p.name for p in (storage / nombre).iterdir()) == [".talos.lock", SEALED_NAME]
    assert _con_centinela(storage) == [] and list(ram.rglob("datos")) == []


# ---- watchdog de item_budget_s ---------------------------------------------------------------------------------------
class _WD:
    instancias: list = []

    def __init__(self, budget_s):
        self.budget_s, self.fired, self.profile_marker = budget_s, False, ""
        _WD.instancias.append(self)

    def start(self):
        pass

    def cancel(self):
        pass


@pytest.mark.parametrize("sellado", [True, False])
def test_marcador_del_watchdog_es_el_user_data_dir_que_ve_chromium(monkeypatch, tmp_path, ram, clave, sellado):
    from test_cobertura_runner import CPage, _install_browser

    from talos import runner as R
    from talos.browser import profile_path
    from talos.recipe import Recipe
    from talos.runner import RecipeRunner
    from talos.talos import Talos
    _WD.instancias.clear()
    monkeypatch.setattr(R, "_Watchdog", _WD)
    _install_browser(monkeypatch, CPage({"#d": [{"text": "V"}]}))
    extra = dict(seal_profile=True, seal_profile_dir=str(ram), seal_key=clave) if sellado else {}
    t = Talos(config=Config(storage_dir=tmp_path / "storage", min_delay_ms=0, max_delay_ms=0, learn_transport=False,
                            evidence_dir=tmp_path / "ev", **extra))
    t.capture_evidence = False
    r = Recipe("lec", start_url="https://p/x", identity="cuenta_a")
    r.goto("https://p/x")
    r.add_field("dato", "el dato", selector="#d", optional=False)
    RecipeRunner(t).run(r, "q", item_budget_s=5)
    disco = profile_path(tmp_path / "storage", "cuenta_a")
    esperado = SP._raiz_por_perfil(ram, disco) / "datos" if sellado else disco
    assert _WD.instancias[0].profile_marker == str(esperado)


# ---- export_profile / import_profile ---------------------------------------------------------------------------------
def test_export_de_un_perfil_sellado_lleva_solo_el_sellado_y_nunca_el_claro(tmp_path, ram, clave):
    from talos.session import export_profile
    prof = _base_sellada(tmp_path, ram, clave)
    (prof / "Default").mkdir()
    (prof / "Default" / "Cookies").write_bytes(CENT + b"_resto_en_claro")       # resto en claro (no debería estar)
    (prof / ".talos_profile.tmp").write_bytes(b"trozos")
    z = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "e.zip")
    with zipfile.ZipFile(z) as zf:
        assert sorted(zf.namelist()) == [".talos_export.json", SEALED_NAME]
        assert json.loads(zf.read(".talos_export.json")) == {"format": 1, "sealed_context": "cuenta_a"}
        assert zf.read(SEALED_NAME) == (prof / SEALED_NAME).read_bytes()        # tal cual
        assert all(CENT not in zf.read(n) for n in zf.namelist())
    assert CENT not in z.read_bytes()


def test_export_import_ida_y_vuelta_en_otra_identidad_y_otra_carpeta(tmp_path, ram, clave):
    from talos import session_cookies as SC
    from talos.session import export_profile, import_profile
    prof = _base_sellada(tmp_path, ram, clave)
    rec = [{"cookie": {"name": "sid", "value": "S", "domain": "a.test", "path": "/", "expires": -1}, "seen_at": 1.0}]
    SC.write_records(prof, rec, key=clave)
    z = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "e.zip", include_session=True)
    otro = tmp_path / "otro_storage"
    dest = import_profile(otro, "cuenta_b", z, seal_key=clave)
    assert sorted(p.name for p in dest.iterdir()) == sorted([".talos.gen", ".talos.lock", ".talos_session", SEALED_NAME])
    assert _leer(dest, ram, clave) == CENT + b"_v1"
    assert SC.read_records(dest, key=clave)[0]["cookie"]["value"] == "S"
    with pytest.raises(SealedProfileError, match="otra identidad"):
        SP.check_key(dest / SEALED_NAME, seal.coerce_key(clave), "cuenta_a")
    br = browser_with(Config(storage_dir=otro, seal_profile=True, seal_profile_dir=str(ram), seal_key=clave))
    with br.context("cuenta_b"):                                                 # y con TalosBrowser.context
        assert (Path(br._pw.chromium.launches[0][0]) / "x").read_bytes() == CENT + b"_v1"
    same = import_profile(tmp_path / "tercero", "cuenta_a", z, seal_key=clave)    # misma carpeta: también vale
    assert _leer(same, ram, clave) == CENT + b"_v1"


def test_import_con_otra_clave_o_sin_ella_falla_claro_sin_crear_nada(tmp_path, ram, clave, monkeypatch):
    from talos.session import export_profile, import_profile
    _base_sellada(tmp_path, ram, clave)
    z = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "e.zip")
    otro = tmp_path / "otro"
    with pytest.raises(SealedProfileError, match="otra clave"):
        import_profile(otro, "cuenta_b", z, seal_key=seal.generate_key())
    with pytest.raises(SealedProfileError, match="otra clave"):
        import_profile(otro, "cuenta_a", z, seal_key=seal.generate_key())        # misma carpeta: también
    with pytest.raises(SealKeyError, match="re-sellarlo"):
        import_profile(otro, "cuenta_b", z)
    assert not otro.exists()
    monkeypatch.setenv(seal.ENV_KEY, seal.generate_key())                      # la del entorno, si es otra, falla
    with pytest.raises(SealedProfileError, match="otra clave"):
        import_profile(otro, "cuenta_b", z)
    assert not otro.exists()
    monkeypatch.setenv(seal.ENV_KEY, clave)
    assert _leer(import_profile(otro, "cuenta_b", z), ram, clave) == CENT + b"_v1"


def test_import_sin_clave_en_la_misma_carpeta_copia_el_sellado_tal_cual(tmp_path, ram, clave):
    from talos.session import export_profile, import_profile
    prof = _base_sellada(tmp_path, ram, clave)
    z = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "e.zip")
    dest = import_profile(tmp_path / "otro", "cuenta_a", z)
    assert (dest / SEALED_NAME).read_bytes() == (prof / SEALED_NAME).read_bytes()
    assert _leer(dest, ram, clave) == CENT + b"_v1"


def test_import_sobre_un_perfil_abierto_da_profile_in_use_y_no_toca_el_sellado(tmp_path, ram, clave):
    from talos.session import export_profile, import_profile
    _base_sellada(tmp_path, ram, clave)
    z = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "e.zip")
    dest = _base_sellada(tmp_path, ram, clave, nombre="cuenta_b", valor=b"b")
    antes = (dest / SEALED_NAME).read_bytes()
    dentro, fuera = threading.Event(), threading.Event()

    def abierto():
        br = browser_with(_cfg(tmp_path, ram, clave))
        with br.context("cuenta_b"):
            dentro.set()
            fuera.wait(10)

    t = threading.Thread(target=abierto)
    t.start()
    try:
        assert dentro.wait(10)
        with pytest.raises(ProfileInUseError):
            import_profile(tmp_path / "storage", "cuenta_b", z, overwrite=True, seal_key=clave)
        assert (dest / SEALED_NAME).read_bytes() == antes
    finally:
        fuera.set()
        t.join(10)


def test_import_encima_de_la_ram_de_un_dueno_muerto_manda_lo_importado(tmp_path, ram, clave, registros):
    """El dueño del destino murió con el perfil abierto (RAM con marca). Sin el id del sellado en la marca, la
    siguiente apertura reusaba esa RAM y lo importado se perdía en silencio al cerrar."""
    from talos.session import export_profile, import_profile
    _base_sellada(tmp_path, ram, clave, valor=b"importado")
    z = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "e.zip")
    dest = _base_sellada(tmp_path, ram, clave, nombre="cuenta_b", valor=b"viejo")
    SealedProfile(dest, key=clave, ram_dir=ram).open()                          # ... y muere sin cerrar
    import_profile(tmp_path / "storage", "cuenta_b", z, overwrite=True, seal_key=clave)
    sp = SealedProfile(dest, key=clave, ram_dir=ram)
    assert (sp.open() / "x").read_bytes() == CENT + b"_importado"
    assert sp.stats["recovered"] is False
    sp.close()
    assert any("profile_seal_ram_stale" in ln for ln in registros.lineas)


def test_import_rechaza_mezclar_claro_y_sellado(tmp_path, ram, clave):
    from talos.session import export_profile, import_profile
    _base_sellada(tmp_path, ram, clave)
    z = export_profile(tmp_path / "storage", "cuenta_a", tmp_path / "e.zip")
    mezcla = tmp_path / "mezcla.zip"
    with zipfile.ZipFile(z) as zi, zipfile.ZipFile(mezcla, "w") as zo:
        for n in zi.namelist():
            zo.writestr(n, zi.read(n))
        zo.writestr("Default/Cookies", b"en claro")
    with pytest.raises(SealedProfileError, match="no se mezclan"):
        import_profile(tmp_path / "otro", "cuenta_b", mezcla, seal_key=clave)
    destino_claro = tmp_path / "otro2" / "cuenta_b"
    destino_claro.mkdir(parents=True)
    (destino_claro / "Local State").write_text("{}", encoding="utf-8")
    # Desde 0.2.0, overwrite=True REEMPLAZA el destino (no lo mezcla): el claro de antes desaparece y queda solo el sellado.
    import_profile(tmp_path / "otro2", "cuenta_b", z, overwrite=True, seal_key=clave)
    assert sorted(p.name for p in destino_claro.iterdir()
                  if p.name not in (".talos.lock", ".talos.gen")) == [SEALED_NAME]   # POSIX: candado; y la ficha (r9)


def test_import_sin_manifiesto_asume_la_misma_carpeta(tmp_path, ram, clave):
    from talos.session import import_profile
    prof = _base_sellada(tmp_path, ram, clave)
    z = tmp_path / "a_mano.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.write(prof / SEALED_NAME, SEALED_NAME)
    assert _leer(import_profile(tmp_path / "otro", "cuenta_a", z, seal_key=clave), ram, clave) == CENT + b"_v1"
    with pytest.raises(SealedProfileError, match="otra identidad"):
        import_profile(tmp_path / "otro", "cuenta_b", z, seal_key=clave)


def test_cli_export_e_import_de_un_perfil_sellado(tmp_path, ram, clave, monkeypatch, capsys):
    from talos.cli import main
    _base_sellada(tmp_path, ram, clave)
    monkeypatch.setenv(seal.ENV_KEY, clave)
    z = tmp_path / "e.zip"
    main(["export-profile", "cuenta_a", str(z), "--storage-dir", str(tmp_path / "storage")])
    main(["import-profile", "cuenta_b", str(z), "--storage-dir", str(tmp_path / "otro")])
    assert "importado" in capsys.readouterr().out
    assert _leer(tmp_path / "otro" / "cuenta_b", ram, clave) == CENT + b"_v1"
    monkeypatch.setenv(seal.ENV_KEY, seal.generate_key())
    with pytest.raises(SystemExit) as e:                      # la CLI: mensaje y código 1, sin traza
        main(["import-profile", "cuenta_c", str(z), "--storage-dir", str(tmp_path / "otro")])
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "otra clave" in err and "Traceback" not in err
    assert not (tmp_path / "otro" / "cuenta_c").exists()


def test_nombre_del_sellado_coincide_en_session():
    from talos import session
    assert session._SELLADO == SEALED_NAME


# ---- la marca de la RAM guarda el id del sellado ---------------------------------------------------------------------
def test_marca_de_ram_de_antes_sin_id_se_sigue_reusando(tmp_path, ram, clave):
    prof = _base_sellada(tmp_path, ram, clave)
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    (sp.open() / "x").write_bytes(CENT + b"_ram")                              # muere sin cerrar
    (sp.root / ".completo").write_bytes(b"")                                   # marca como la escribía t16
    sp2 = SealedProfile(prof, key=clave, ram_dir=ram)
    assert (sp2.open() / "x").read_bytes() == CENT + b"_ram" and sp2.stats["recovered"] is True
    sp2.close()


def test_marca_de_ram_con_el_mismo_id_se_reusa_y_con_otro_se_descarta(tmp_path, ram, clave):
    prof = _base_sellada(tmp_path, ram, clave)
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    (sp.open() / "x").write_bytes(CENT + b"_ram")                              # muere sin cerrar
    assert (sp.root / ".completo").read_bytes() == b"TSP1:" + SP._id_archivo(prof / SEALED_NAME).hex().encode()
    sp2 = SealedProfile(prof, key=clave, ram_dir=ram)
    assert (sp2.open() / "x").read_bytes() == CENT + b"_ram" and sp2.stats["recovered"]
    # vuelve a morir; alguien pone otro sellado de esta identidad en el disco: manda el disco
    otra = tmp_path / "otra"
    otra.mkdir()
    (otra / "x").write_bytes(CENT + b"_disco")
    SP.seal_dir(otra, prof / ".talos_profile.tmp", seal.coerce_key(clave), "cuenta_a")
    os.replace(prof / ".talos_profile.tmp", prof / SEALED_NAME)
    sp3 = SealedProfile(prof, key=clave, ram_dir=ram)
    assert (sp3.open() / "x").read_bytes() == CENT + b"_disco" and sp3.stats["recovered"] is False
    sp3.close()


def test_rollback_a_un_sellado_viejo_no_se_detecta(tmp_path, ram, clave):
    """Límite documentado (docs/GUIA.md y docstring): copiar encima un sellado viejo de la misma identidad vuelve a ese
    estado sin aviso. Cualquier contador en el mismo volumen se copia con él."""
    prof = _base_sellada(tmp_path, ram, clave, valor=b"viejo")
    viejo = (prof / SEALED_NAME).read_bytes()
    sp = SealedProfile(prof, key=clave, ram_dir=ram)
    (sp.open() / "x").write_bytes(CENT + b"_nuevo")
    sp.close()
    (prof / SEALED_NAME).write_bytes(viejo)
    assert _leer(prof, ram, clave) == CENT + b"_viejo"
