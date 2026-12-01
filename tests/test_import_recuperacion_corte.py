"""``import_profile(overwrite=True)``: un corte a mitad del cambio se recupera solo, y nadie abre en el hueco.

El cambio de carpeta (``session._reemplazar_carpeta``) arma la nueva en ``.<carpeta>.imp-<m>``, aparta la vieja a
``.<carpeta>.viejo-<m>``, pone la nueva en su sitio y borra la vieja. Antes:

* **Corte entre los dos renombres**: quedaban las dos carpetas apartadas y ninguna en su sitio; la siguiente apertura
  creaba un perfil VACÍO (sin la sesión de la cuenta) y nadie recuperaba nada.
* **El hueco**: otro proceso que abría la identidad entre los dos renombres creaba la carpeta vacía y corría sin
  sesión; el import fallaba con ``ProfileInUseError`` y el perfil quedaba en ``.viejo-<m>``.

Ahora los renombres se hacen con el candado hermano ``.<carpeta>.cambio`` tomado, quien abre lo toma un instante (y
espera si está tomado), y con él tomado se termina o se deshace lo que un corte dejó (``profilelock.recover_swap``).

Los cortes son de verdad: un subproceso hace el import y se mata con ``os._exit`` en cada punto. Lo que abre Chromium se
omite si no está disponible."""
from __future__ import annotations

import io
import logging
import os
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
from talos import seal as SEAL  # noqa: E402
from talos import session as SES  # noqa: E402
from talos import session_cookies as S  # noqa: E402
from talos.profilelock import GEN_NAME, LOCK_NAME, SWAP_MARK, ProfileInUseError, ProfileLock  # noqa: E402
from talos.session import export_profile, import_profile  # noqa: E402

NUEVO = "sesion-nueva-i4-sintetica-7f2c"
VIEJO = "sesion-vieja-i4-DE-LA-CUENTA-ANTERIOR-c31e"
CORTE = 17                                       # código de salida del hijo cuando el gancho lo mata


# ---- el hijo: hace el import y se mata en un punto ------------------------------------------------------------------
def _hijo(argv: list) -> None:
    """``corte <storage> <identidad> <zip> <punto>`` o ``hueco <storage> <identidad> <zip> <señal> <pausa_s>``.

    Ganchos sobre ``os.replace``, ``shutil.rmtree`` y ``shutil.copyfileobj`` (los usan el código de antes y el de
    ahora): ``llenando`` (a mitad de extraer), ``armada`` (nueva entera, antes del primer renombre), ``apartada`` (entre
    los dos renombres), ``puesta`` (tras el segundo), ``borrando`` (a mitad de borrar la vieja), ``borrada`` (tras
    borrarla). ``hueco``: tras el primer renombre crea la señal y duerme ``pausa_s``, y sigue."""
    import shutil
    modo, storage, ident, zipp, *extra = argv
    punto = extra[0] if modo == "corte" else None
    real_replace, real_rmtree, real_copy = os.replace, shutil.rmtree, shutil.copyfileobj

    def replace(a, b):
        na, nb = os.path.basename(str(a)), os.path.basename(str(b))
        primero = na == ident and ".viejo-" in nb
        segundo = ".imp-" in na and nb == ident
        if primero and punto == "armada":
            os._exit(CORTE)
        real_replace(a, b)
        if primero and punto == "apartada":
            os._exit(CORTE)
        if primero and modo == "hueco":
            Path(extra[0]).write_text("x")
            time.sleep(float(extra[1]))
        if segundo and punto == "puesta":
            os._exit(CORTE)

    def rmtree(p, *a, **k):
        if ".viejo-" in os.path.basename(str(p)):
            if punto == "borrando":                  # borra una parte y corta
                for q in sorted(Path(p).rglob("*")):
                    if q.is_file():
                        q.unlink()
                        break
                os._exit(CORTE)
            real_rmtree(p, *a, **k)
            if punto == "borrada":
                os._exit(CORTE)
            return None
        return real_rmtree(p, *a, **k)

    n = [0]

    def copy(fi, fo, *a, **k):
        n[0] += 1
        if punto == "llenando" and n[0] == 2:
            os._exit(CORTE)
        return real_copy(fi, fo, *a, **k)

    os.replace, shutil.rmtree, shutil.copyfileobj = replace, rmtree, copy
    import_profile(storage, ident, zipp, overwrite=True)


def _lanzar(*args) -> subprocess.Popen:
    env = dict(os.environ, PYTHONPATH=str(RAIZ_REPO))
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *map(str, args)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def _correr(*args) -> tuple:
    p = _lanzar(*args)
    out, _ = p.communicate(timeout=120)
    return p.returncode, out.decode("utf-8", "replace")


# ---- perfiles sintéticos ------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _sin_entorno(monkeypatch):
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)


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


def _perfil(storage: Path, nombre: str, valor: str, *, extra=()) -> Path:
    prof = storage / nombre
    for sub in ("Default", "Default/Local Storage", "Otra"):
        (prof / sub).mkdir(parents=True, exist_ok=True)
    (prof / "Default" / "Cookies").write_text(f"cookies-{valor}")
    (prof / "Default" / "Local Storage" / "000003.log").write_text(f"ls-{valor}")
    (prof / "Otra" / "dato.bin").write_bytes(valor.encode() * 50)
    (prof / "Local State").write_text(f"{{\"v\": \"{valor}\"}}")
    for rel in extra:
        (prof / rel).write_text("x")
    S.write_records(prof, _rec(valor))
    return prof


def _arbol(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in sorted(d.rglob("*"))
            if p.is_file() and p.name not in (LOCK_NAME, GEN_NAME)}         # candado y ficha del cambio


def _hermanas(storage: Path) -> list:
    return sorted(p.name for p in storage.iterdir() if not p.name.endswith(".cambio"))


def _abrir(prof: Path, identity: str = "a", wait_s: float = 0.0, **kw) -> ProfileLock:
    """La apertura de ``TalosBrowser.context`` sin Chromium: candado del perfil con el hermano y la carpeta creada bajo
    él (``prepare``)."""
    return ProfileLock(prof, identity, swap_guard=True,
                       prepare=lambda: prof.mkdir(parents=True, exist_ok=True)).acquire(wait_s, **kw)


@pytest.fixture
def montaje(tmp_path):
    """(storage, zip con el perfil nuevo, árbol nuevo, árbol viejo): el destino ``d/a`` tiene la cuenta anterior."""
    _perfil(tmp_path / "o", "a", NUEVO)
    z = export_profile(tmp_path / "o", "a", tmp_path / "p.zip", include_session=True)
    nuevo = _arbol(tmp_path / "o" / "a")
    _perfil(tmp_path / "d", "a", VIEJO, extra=("Default/Solo_vieja.db",))
    viejo = _arbol(tmp_path / "d" / "a")
    return tmp_path / "d", z, nuevo, viejo


# ---- 1. corte de verdad en cada punto: la siguiente apertura recupera ------------------------------------------------
@pytest.mark.parametrize("punto, queda", [("llenando", "viejo"), ("armada", "viejo"), ("apartada", "nuevo"),
                                          ("puesta", "nuevo"), ("borrando", "nuevo"), ("borrada", "nuevo")])
def test_un_corte_en_cada_punto_lo_recupera_la_siguiente_apertura(montaje, punto, queda):
    storage, z, nuevo, viejo = montaje
    rc, out = _correr("corte", storage, "a", z, punto)
    assert rc == CORTE, out
    if punto == "apartada":                                   # el estado que antes dejaba un perfil vacío
        assert not (storage / "a").exists()
        assert sorted(n.split("-")[0] for n in _hermanas(storage)) == [".a.imp", ".a.viejo"]
    lk = _abrir(storage / "a")
    try:
        assert _arbol(storage / "a") == (nuevo if queda == "nuevo" else viejo)
        assert S.read_records(storage / "a")[0]["cookie"]["value"] == (NUEVO if queda == "nuevo" else VIEJO)
        assert _hermanas(storage) == ["a"]                     # ni .imp-, ni .viejo-, ni .descarte-
        assert not [p for p in (storage / "a").iterdir() if p.name.startswith(SWAP_MARK)]
    finally:
        lk.release()


def test_tras_un_corte_entre_renombres_el_import_sin_overwrite_ve_el_perfil(montaje):
    """``import_profile`` sin ``overwrite`` miraba si existía ANTES de recuperar: veía la carpeta ausente, la creaba
    vacía y metía el zip. Ahora termina el cambio y dice que el perfil existe."""
    storage, z, nuevo, _ = montaje
    assert _correr("corte", storage, "a", z, "apartada")[0] == CORTE
    with pytest.raises(FileExistsError):
        import_profile(storage, "a", z)
    assert _arbol(storage / "a") == nuevo and _hermanas(storage) == ["a"]   # y la vieja ya se borró


def test_tras_un_corte_entre_renombres_el_export_saca_el_perfil_nuevo(montaje, tmp_path):
    """``export_profile`` daba ``FileNotFoundError`` (no había carpeta)."""
    storage, z, nuevo, _ = montaje
    assert _correr("corte", storage, "a", z, "apartada")[0] == CORTE
    z2 = export_profile(storage, "a", tmp_path / "otra.zip", include_session=True)
    with zipfile.ZipFile(z2) as zf:
        assert zf.read("Default/Cookies") == nuevo["Default/Cookies"]
        assert not [n for n in zf.namelist() if SWAP_MARK in n]


# ---- 2. el hueco: quien abre entre los dos renombres espera y abre el nuevo ------------------------------------------
def _esperar(señal: Path, hijo: subprocess.Popen, plazo: float = 60.0) -> None:
    fin = time.monotonic() + plazo
    while not señal.exists():
        assert hijo.poll() is None, hijo.communicate()[0]
        assert time.monotonic() < fin, "el hijo no llegó al hueco"
        time.sleep(0.005)


def test_otro_proceso_que_abre_en_el_hueco_espera_y_abre_el_perfil_nuevo(montaje, tmp_path):
    storage, z, nuevo, _ = montaje
    señal = tmp_path / "en_el_hueco"
    hijo = _lanzar("hueco", storage, "a", z, señal, 0.8)          # menos que PL._CAMBIO_PISO_S (2 s en POSIX)
    try:
        _esperar(señal, hijo)
        assert not (storage / "a").exists()                    # de verdad en el hueco
        t0 = time.monotonic()
        lk = _abrir(storage / "a")                             # sin espera propia: el hermano lo ordena
        esperado = time.monotonic() - t0
        try:
            assert _arbol(storage / "a") == nuevo              # nunca uno vacío
            assert S.read_records(storage / "a")[0]["cookie"]["value"] == NUEVO
        finally:
            lk.release()
        out, _ = hijo.communicate(timeout=60)
        assert hijo.returncode == 0, out.decode("utf-8", "replace")    # el import terminó bien
        assert esperado > 0.2                                  # esperó al cambio (dormía 0,8 s en el hueco)
        assert _hermanas(storage) == ["a"]
    finally:
        if hijo.poll() is None:
            hijo.kill()


def test_la_espera_justa_tampoco_crea_la_carpeta_en_el_hueco(tmp_path):
    """Con ``identity_fair_wait`` la cola (``<perfil>/.talos.cola``) se creaba con ``mkdir(parents=True)``: en el hueco
    creaba la carpeta del perfil. Luego se creó con el hermano tomado, y ahora va fuera de la carpeta
    (``<padre>/.<carpeta>.cola``): tampoco la crea."""
    prof = tmp_path / "d" / "a"
    prof.parent.mkdir(parents=True)
    hermano = PL._tomar_cambio(prof, "a")                      # como el import entre los dos renombres
    caja: dict = {}

    def abrir():
        try:
            caja["lk"] = _abrir(prof, wait_s=20, fair=True)
        except BaseException as exc:  # noqa: BLE001
            caja["exc"] = exc

    h = threading.Thread(target=abrir)
    h.start()
    try:
        time.sleep(0.4)
        assert not prof.exists() and "lk" not in caja         # espera sin crear nada
    finally:
        hermano.release()
    h.join(30)
    assert "lk" in caja, caja.get("exc")
    caja["lk"].release()


def test_un_hermano_que_no_se_suelta_da_profile_in_use_sin_crear_nada(tmp_path, monkeypatch):
    monkeypatch.setattr(PL, "_CAMBIO_ESPERA_S", 0.3)
    prof = tmp_path / "d" / "a"
    prof.parent.mkdir(parents=True)
    hermano = PL._tomar_cambio(prof, "a")
    try:
        with pytest.raises(ProfileInUseError):
            _abrir(prof)
        assert not prof.exists()
    finally:
        hermano.release()
    _abrir(prof).release()


def test_sin_poder_crear_el_hermano_se_abre_como_antes_y_el_import_no_cambia_nada(montaje, talos_log):
    """``storage_dir`` donde no se puede crear ``.<carpeta>.cambio`` (de solo lectura con el perfil montado aparte; aquí,
    el nombre ocupado por una carpeta): quien abre sigue como antes de la recuperación y avisa; el import con ``overwrite`` no puede
    tomarlo y falla antes de apartar nada (sin cambio no hay hueco)."""
    storage, z, _, viejo = montaje
    (storage / ".a.cambio").mkdir()
    _abrir(storage / "a").release()
    assert "profile_swap_lock_unavailable" in talos_log.getvalue()
    with pytest.raises(OSError):
        import_profile(storage, "a", z, overwrite=True)
    assert _arbol(storage / "a") == viejo
    assert _hermanas(storage) == ["a"]


def test_un_hermano_que_existe_y_no_se_abre_se_reintenta_y_si_sigue_sube_el_error(tmp_path, monkeypatch):
    """Un fallo pasajero al abrir un hermano que existe (antivirus, sin descriptores) no hace seguir sin él: se reintenta;
    si dura todo el plazo, sube el ``OSError`` (no un «ocupado» que no es)."""
    prof = tmp_path / "d" / "a"
    _abrir(prof).release()                               # deja creado .a.cambio
    real_open = os.open
    fallos = {"n": 3}

    def open_que_falla(path, *a, **k):
        if str(path).endswith(".a.cambio") and fallos["n"] > 0:
            fallos["n"] -= 1
            raise PermissionError(13, "simulado")
        return real_open(path, *a, **k)
    monkeypatch.setattr(PL.os, "open", open_que_falla)
    _abrir(prof).release()
    assert fallos["n"] == 0
    monkeypatch.setattr(PL, "_CAMBIO_ESPERA_S", 0.2)
    fallos["n"] = 10 ** 6
    with pytest.raises(PermissionError):
        _abrir(prof)
    fallos["n"] = 0
    _abrir(prof).release()


# ---- 3. restos que no se sabe interpretar: no se tocan (RN-02) -----------------------------------------------------
def _hermana(storage: Path, parte: str, marca: str, valor: str) -> Path:
    """Un perfil de «a» apartado como hace el cambio (armado con el nombre «a»: la sesión va atada a esa carpeta)."""
    d = storage / f".a.{parte}-{marca}"
    tmp = storage.parent / f"armado-{parte}-{marca}"
    os.replace(_perfil(tmp, "a", valor), d)
    return d


def test_una_vieja_sin_la_marca_junto_a_la_carpeta_no_se_borra_y_se_avisa(tmp_path, talos_log):
    """Lo que dejaba el hueco antes de la recuperación: la carpeta la creó otro proceso (vacía) y la cuenta quedó en ``.viejo-``.
    Borrarla «porque el cambio terminó» perdía la única copia de la cuenta."""
    storage = tmp_path / "d"
    (storage / "a").mkdir(parents=True)
    vieja = _hermana(storage, "viejo", "0123abcd", VIEJO)
    _abrir(storage / "a").release()
    assert (vieja / "Default" / "Cookies").read_text() == f"cookies-{VIEJO}"
    log = talos_log.getvalue()
    assert "profile_swap_leftovers" in log and ".a.viejo-0123abcd" in log
    assert VIEJO not in log and "cookies" not in log


def test_sin_carpeta_y_con_dos_viejas_no_se_adivina(tmp_path, talos_log):
    storage = tmp_path / "d"
    storage.mkdir()
    for marca in ("0123abcd", "4567cdef"):
        _hermana(storage, "viejo", marca, VIEJO)
    _abrir(storage / "a").release()                           # se abre como antes (perfil nuevo)
    assert _hermanas(storage) == [".a.viejo-0123abcd", ".a.viejo-4567cdef", "a"]
    assert "profile_swap_leftovers" in talos_log.getvalue()


def test_una_nueva_sin_vieja_ni_carpeta_es_una_copia_del_zip_y_se_borra(tmp_path, talos_log):
    """El cambio no llegó a hacerse (no hay ``.viejo-``): la ``.imp-`` es una copia del zip, nada único."""
    storage = tmp_path / "d"
    storage.mkdir()
    _hermana(storage, "imp", "0123abcd", NUEVO)
    _abrir(storage / "a").release()
    assert _hermanas(storage) == ["a"] and "profile_swap_leftovers" not in talos_log.getvalue()


def test_solo_la_vieja_sin_carpeta_vuelve_a_su_sitio(tmp_path, talos_log):
    storage = tmp_path / "d"
    storage.mkdir()
    _hermana(storage, "viejo", "0123abcd", VIEJO)
    _abrir(storage / "a").release()
    assert S.read_records(storage / "a")[0]["cookie"]["value"] == VIEJO
    assert _hermanas(storage) == ["a"] and "profile_swap_rolled_back" in talos_log.getvalue()


def test_lo_descartado_y_una_marca_suelta_se_borran(tmp_path):
    storage = tmp_path / "d"
    _perfil(storage, "a", VIEJO)
    _hermana(storage, "descarte", "0123abcd", NUEVO)
    (storage / "a" / f"{SWAP_MARK}89abcdef").write_bytes(b"")
    _abrir(storage / "a").release()
    assert _hermanas(storage) == ["a"]
    assert not [p for p in (storage / "a").iterdir() if p.name.startswith(SWAP_MARK)]


def test_un_cambio_en_marcha_no_lo_toca_quien_abre(montaje, monkeypatch):
    """Mientras el import arma la nueva tiene el candado de dentro: quien abre recibe ``ProfileInUseError`` y no borra
    la ``.imp-`` del import vivo."""
    storage, z, nuevo, _ = montaje
    real = SES._extraer
    vistos: list = []

    def con_otro(*a, **k):
        r = real(*a, **k)
        imp = [n for n in os.listdir(storage) if ".imp-" in n]
        with pytest.raises(ProfileInUseError):
            _abrir(storage / "a")
        vistos.append([n for n in os.listdir(storage) if ".imp-" in n] == imp != [])
        return r

    monkeypatch.setattr(SES, "_extraer", con_otro)
    import_profile(storage, "a", z, overwrite=True)
    assert vistos == [True] and _arbol(storage / "a") == nuevo


# ---- 4. nombres reservados, zips hostiles ------------------------------------------------------------------------
@pytest.mark.parametrize("nombre", [".a.cambio", ".a.viejo-0123abcd", ".a.imp-0123abcd", ".a.descarte-0123abcd",
                                    ".A.VIEJO-0123ABCD"])
def test_una_identidad_no_puede_llamarse_como_una_hermana_del_cambio(nombre):
    """La identidad «.a.viejo-<m>» abría el perfil anterior de «a», y la recuperación de «a» movía o borraba la
    carpeta de esa otra identidad."""
    from talos.browser import _safe_identity
    assert _safe_identity(nombre).startswith("id_")


@pytest.mark.parametrize("nombre", ["a.cambio", "cuenta.viejo", "a.imp-xyz"])
def test_las_identidades_parecidas_siguen_con_su_nombre(nombre):
    from talos.browser import _safe_identity
    assert _safe_identity(nombre) == nombre


@pytest.mark.parametrize("overwrite", [False, True])
def test_un_zip_con_la_marca_plantada_no_la_extrae(tmp_path, overwrite):
    z = tmp_path / "hostil.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("Default/Cookies", "cookies-nuevo")
        zf.writestr(f"{SWAP_MARK}0123abcd", "")
    if overwrite:
        _perfil(tmp_path / "d", "a", VIEJO)
    import_profile(tmp_path / "d", "a", z, overwrite=overwrite)
    assert not [p for p in (tmp_path / "d" / "a").iterdir() if p.name.startswith(SWAP_MARK)]


def test_no_hay_listado_de_identidades_que_muestre_las_hermanas():
    """Lo que lista identidades no debe mostrar ``.imp-``/``.viejo-``/``.cambio``: Talos no tiene esa
    función (ni en la API, ni en la CLI ni en el MCP). Si alguien la añade, esta prueba avisa para filtrarlas."""
    import talos
    nombres = [n for n in dir(talos) if "profiles" in n.lower() or "identities" in n.lower()]
    assert nombres == []


# ---- 5. Chromium real: el perfil importado abre con su sesión, no vacío -------------------------------------------
@pytest.fixture(scope="module")
def chromium():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception:  # noqa: BLE001
        pytest.skip("Chromium de Playwright no disponible")


def _cfg(storage: Path):
    from talos.config import Config
    return Config(storage_dir=storage, headless=True, persist_session_cookies=True)


def _cookies(ctx) -> dict:
    return {c["name"]: c["value"] for c in ctx.cookies("http://127.0.0.1/")}


@pytest.fixture
def zip_real(chromium, tmp_path, monkeypatch):
    """Un perfil hecho por Chromium (cookie de sesión en ``.talos_session`` y una persistente en su base) exportado con
    la sesión; el destino ``d/a`` es otro perfil de Chromium con otra cuenta."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    from talos.browser import TalosBrowser
    for storage, valor in ((tmp_path / "o", NUEVO), (tmp_path / "d", VIEJO)):
        with TalosBrowser(_cfg(storage)) as br, br.context("a") as ctx:
            ctx.add_cookies([{"name": "sesion", "value": valor, "url": "http://127.0.0.1/"},
                             {"name": "dura", "value": valor, "url": "http://127.0.0.1/",
                              "expires": int(time.time()) + 86400}])
    assert (tmp_path / "o" / "a" / S.SESSION_FILE).exists()
    return tmp_path / "d", export_profile(tmp_path / "o", "a", tmp_path / "p.zip", include_session=True)


def test_corte_entre_renombres_un_navegador_real_abre_el_perfil_importado_con_su_sesion(zip_real):
    storage, z = zip_real
    assert _correr("corte", storage, "a", z, "apartada")[0] == CORTE
    assert not (storage / "a").exists()
    from talos.browser import TalosBrowser
    with TalosBrowser(_cfg(storage)) as br, br.context("a") as ctx:
        assert _cookies(ctx) == {"sesion": NUEVO, "dura": NUEVO}
    assert _hermanas(storage) == ["a"]


def test_un_navegador_real_que_abre_en_el_hueco_abre_el_perfil_importado(zip_real, tmp_path):
    storage, z = zip_real
    señal = tmp_path / "en_el_hueco"
    from talos.browser import TalosBrowser
    with TalosBrowser(_cfg(storage)) as br:                    # arrancado antes: el contexto se pide en el hueco
        hijo = _lanzar("hueco", storage, "a", z, señal, 0.8)      # menos que PL._CAMBIO_PISO_S (2 s en POSIX)
        try:
            _esperar(señal, hijo)
            assert not (storage / "a").exists()
            with br.context("a") as ctx:
                assert _cookies(ctx) == {"sesion": NUEVO, "dura": NUEVO}
            out, _ = hijo.communicate(timeout=60)
            assert hijo.returncode == 0, out.decode("utf-8", "replace")
        finally:
            if hijo.poll() is None:
                hijo.kill()
    assert _hermanas(storage) == ["a"]


if __name__ == "__main__":
    _hijo(sys.argv[1:])
