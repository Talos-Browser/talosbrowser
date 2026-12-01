"""``HostGate`` con el archivo compartido ocupado.

Antes: si otro programa tenía abierta la ranura (en Windows, un antivirus) o el bloqueo, ``report`` se rendía a los
~10 ms con ``False`` (igual que «no fue freno») y el aviso solo se publicaba en el próximo ``wait()`` de ESE proceso;
los demás seguían viendo la prueba del *half-open* en curso hasta que vencía. Cada prueba nombra la carrera que cubre.
El archivo «ocupado» se simula de dos formas: el bloqueo del SO tomado por otro descriptor u otro proceso (en todo
sistema) y las dos ranuras abiertas sin compartir con ``CreateFileW`` (solo Windows, como el antivirus)."""
import os
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path

import pytest

from talos import hostgate as hg
from talos.hostgate import HostBlocked, HostGate, ReportResult

RAIZ = Path(__file__).resolve().parents[1]
HIJO = Path(__file__).resolve().parent / "_hostgate_child.py"
URL = "https://app.portal.example/consulta?id=1"
HILO = "talos-hostgate-publica"
solo_windows = pytest.mark.skipif(sys.platform != "win32", reason="ranura abierta sin compartir: CreateFileW")


class Reloj:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _abierto(archivo, url=URL) -> bool:
    """¿Otro proceso (otro ``HostGate`` sobre el archivo) sale ya, sin esperar? ``False`` = sigue el alto/la prueba.
    En OTRO hilo: el dueño de la prueba es el hilo, y este hilo puede serlo."""
    caja = {}

    def mirar():
        try:
            HostGate(shared_file=archivo, jitter_s=0.0, background_publish_s=0).wait(url, timeout=0)
            caja["r"] = True
        except HostBlocked:
            caja["r"] = False
    h = threading.Thread(target=mirar)
    h.start()
    h.join(10)
    return caja["r"]


def _hasta(cond, plazo: float) -> bool:
    fin = time.monotonic() + plazo
    while time.monotonic() < fin:
        if cond():
            return True
        time.sleep(0.005)
    return cond()


def _ocupar_ranuras(archivo, segundos: float) -> dict:
    """Abre ``<archivo>.0`` y ``.1`` SIN compartir (como un antivirus) y las suelta a los ``segundos``. Devuelve un
    dict que, al soltar, recibe ``soltado`` (monotonic)."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    invalido = ctypes.c_void_p(-1).value
    rutas = [Path(f"{archivo}.0"), Path(f"{archivo}.1")]
    handles = [k32.CreateFileW(str(r), 0x80000000, 0, None, 3, 0, None) for r in rutas if r.exists()]
    assert len(handles) == 2 and all(h not in (None, 0, invalido) for h in handles), handles
    marca: dict = {}

    def soltar():
        for h in handles:
            k32.CloseHandle(h)
        marca["soltado"] = time.monotonic()
    threading.Timer(segundos, soltar).start()
    return marca


def _con_prueba_tomada(archivo, **kw) -> HostGate:
    """Un ``HostGate`` que frenó (alto de 0,3 s), esperó y tiene la prueba del *half-open*."""
    g = HostGate(shared_file=archivo, base_s=0.3, jitter_s=0.0, forbidden="always", probe_timeout_s=10, **kw)
    g.report(URL, 403, sent_at=time.time())
    g.wait(URL, timeout=5)
    assert g.stats["probes"] == 1 and not _abierto(archivo)
    return g


# ---- ranura ocupada por otro programa (Windows) ---------------------------------------------------------------
@solo_windows
def test_report_reintenta_mientras_la_ranura_esta_ocupada_y_publica(tmp_path):
    """Carrera: el antivirus suelta la ranura a los 60 ms. ``report`` reintenta (hasta ``publish_retry_s``) y publica:
    el otro proceso sale apenas vuelve ``report``, y nada queda pendiente ni arranca un hilo."""
    archivo = tmp_path / "alto"
    g = _con_prueba_tomada(archivo)
    _ocupar_ranuras(archivo, 0.06)
    t0 = time.monotonic()
    r = g.report_detail(URL, 200, sent_at=time.time())
    dur = time.monotonic() - t0
    assert r == ReportResult(brake=False, deferred=False, pending=0), r
    assert 0.03 <= dur < g.publish_retry_s + 0.3, dur          # esperó a que se soltara, no más
    assert _abierto(archivo) and g._pub_hilo is None


@solo_windows
def test_ranura_ocupada_mas_que_el_reintento_la_publica_el_hilo_sin_otro_wait(tmp_path):
    """Carrera: la ranura sigue ocupada 0,7 s, más que ``publish_retry_s``. ``report`` vuelve acotado y DICE que no
    publicó (``deferred``); el hilo de fondo publica apenas se suelta, sin que este proceso llame a ``wait()``."""
    archivo = tmp_path / "alto"
    g = _con_prueba_tomada(archivo)
    marca = _ocupar_ranuras(archivo, 0.7)
    t0 = time.monotonic()
    r = g.report_detail(URL, 200, sent_at=time.time())
    dur = time.monotonic() - t0
    assert not r and r.deferred and r.pending == 1 and g.pending == 1, r
    assert g.publish_retry_s - 0.05 <= dur < 0.6, dur          # acotado: no espera a que se suelte
    assert _hasta(lambda: "soltado" in marca, 5)
    assert _hasta(lambda: _abierto(archivo), 1.0), "no se publicó 1 s después de soltar la ranura"
    lag = time.monotonic() - marca["soltado"]
    assert g.pending == 0 and _hasta(lambda: g._pub_hilo is None, 1.0)
    print(f"\n[hostgate ranura ocupada] report {dur * 1000:.0f} ms (deferred); publicado <= {lag * 1000:.0f} ms "
          "después de soltar, sin wait()")


@solo_windows
def test_sin_reintento_ni_hilo_es_como_antes(tmp_path):
    """Apagado (``publish_retry_s=0``, ``background_publish_s=0``): un intento, el aviso pendiente, y lo publica el
    próximo ``wait()``. Con el reintento apagado y el hilo encendido, lo publica el hilo."""
    archivo = tmp_path / "alto"
    g = _con_prueba_tomada(archivo, publish_retry_s=0, background_publish_s=0)
    marca = _ocupar_ranuras(archivo, 0.1)
    t0 = time.monotonic()
    r = g.report_detail(URL, 200, sent_at=time.time())
    assert time.monotonic() - t0 < 0.08 and r.deferred and r.pending == 1
    assert _hasta(lambda: "soltado" in marca, 5)
    time.sleep(0.3)
    assert g._pub_hilo is None and g.pending == 1 and not _abierto(archivo)    # nadie lo publicó solo
    g.wait("https://otro.example/", timeout=0)
    assert g.pending == 0 and _abierto(archivo)


# ---- bloqueo tomado por otro proceso (todo sistema), con procesos hijos reales ---------------------------------
def _env():
    env = dict(os.environ)
    env["PYTHONPATH"] = str(RAIZ) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def _hijo(*args):
    return subprocess.Popen([sys.executable, str(HIJO), *map(str, args)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_env(), cwd=str(RAIZ))


def _linea(p, plazo=60):
    caja = {}
    h = threading.Thread(target=lambda: caja.setdefault("l", p.stdout.readline()), daemon=True)
    h.start()
    h.join(plazo)
    if "l" not in caja:
        p.kill()
        raise AssertionError("el hijo no respondió")
    return caja["l"].strip()


def _ordenar(p, orden: str) -> None:
    p.stdin.write(orden + "\n")
    p.stdin.flush()


def _hijo_con_aviso_pendiente(archivo):
    """Un hijo que tiene la prueba e informa su éxito mientras OTRO proceso (esta prueba) tiene el bloqueo del archivo.
    Devuelve ``(hijo, bloqueo)``: el bloqueo sigue tomado hasta que la prueba lo suelte."""
    g = HostGate(shared_file=archivo, base_s=0.3, jitter_s=0.0)
    g.report(URL, 429)                                          # alto de 0,3 s, publicado
    p = _hijo("probe_report_idle", archivo, URL)
    assert _linea(p) == "listo"
    assert _linea(p) == "prueba"                                # el hijo tiene la prueba del half-open
    bloqueo = hg._Archivo(archivo).bloqueo(True)
    assert bloqueo.__enter__()
    _ordenar(p, "informa")
    assert _linea(p).split() == ["informado", "0", "1", "1"]    # no fue freno, pero quedó sin publicar
    time.sleep(0.3)
    assert not _abierto(archivo)                                # los demás ven la prueba en curso
    return p, bloqueo


def test_el_hijo_que_confirma_la_reanudacion_la_publica_sin_otro_wait(tmp_path):
    """Carrera entre procesos: el dueño de la prueba informa el éxito con el archivo ocupado y ya no vuelve
    a llamar a ``wait()``. Su hilo de fondo lo publica apenas el archivo se suelta; ``close`` no deja hilos vivos."""
    archivo = tmp_path / "alto"
    p, bloqueo = _hijo_con_aviso_pendiente(archivo)
    try:
        bloqueo.__exit__(None, None, None)
        soltado = time.monotonic()
        assert _hasta(lambda: _abierto(archivo), 1.0), "el éxito del hijo no se publicó tras soltar el archivo"
        lag = time.monotonic() - soltado
        _ordenar(p, "cerrar")
        assert _linea(p).split() == ["cerrado", "1", "0", "0"]  # nada pendiente, ningún hilo de fondo vivo
        assert p.wait(30) == 0
        print(f"\n[hostgate entre procesos] éxito publicado por el hilo del hijo <= {lag * 1000:.0f} ms tras soltar")
    finally:
        if p.poll() is None:
            p.kill()


def test_el_hijo_que_sale_publica_lo_pendiente_al_salir(tmp_path):
    """Carrera: el dueño de la prueba termina su trabajo (sale) con el aviso aún sin publicar. ``atexit`` lo publica
    apenas el archivo se suelta, y el proceso sale enseguida."""
    archivo = tmp_path / "alto"
    p, bloqueo = _hijo_con_aviso_pendiente(archivo)
    try:
        _ordenar(p, "salir")
        time.sleep(0.4)
        assert p.poll() is None                                  # al salir, espera para publicar…
        bloqueo.__exit__(None, None, None)
        soltado = time.monotonic()
        assert p.wait(10) == 0
        assert time.monotonic() - soltado < 1.5
        assert _abierto(archivo)                                 # …y lo publicó
    finally:
        if p.poll() is None:
            p.kill()


def test_al_salir_no_se_cuelga_si_el_archivo_sigue_ocupado(tmp_path):
    """Al salir, publicar lo pendiente tiene tope (2 s): con el archivo ocupado todo el tiempo, el proceso sale igual y
    el aviso no se da por publicado (los demás siguen viendo la prueba, que vencerá)."""
    archivo = tmp_path / "alto"
    p, bloqueo = _hijo_con_aviso_pendiente(archivo)
    try:
        t0 = time.monotonic()
        _ordenar(p, "salir")
        assert p.wait(20) == 0
        dur = time.monotonic() - t0
        assert 1.5 <= dur < 6.0, dur
        assert not _abierto(archivo)
    finally:
        bloqueo.__exit__(None, None, None)
        if p.poll() is None:
            p.kill()


# ---- orden, hilos y API ---------------------------------------------------------------------------------------
def test_un_alto_viejo_no_pisa_una_reanudacion_nueva(tmp_path):
    """Carrera: un hilo informa un 429 (llegó a T+5, en vuelo) y espera el bloqueo del archivo; mientras, el manejador
    del navegador informa que la prueba volvió bien (T+16) y queda pendiente ANTES que el 429. Se publican por su
    hora: el 429 alarga el alto hasta T+15 y la reanudación de T+16 lo abre. En el orden de la lista, el alto viejo
    volvería a cerrar el grupo."""
    archivo = tmp_path / "alto"
    r = Reloj(time.time())
    g = HostGate(shared_file=archivo, clock=r, jitter_s=0.0, base_s=10.0)
    g._archivo.lock_timeout_s = 0.3
    t = r()
    g.report(URL, 429)                                           # alto publicado: T → T+10
    grupo = g.group_of(URL)
    with hg._Archivo(archivo).bloqueo(True) as tomado:           # otro proceso tiene el bloqueo
        assert tomado
        r.t = t + 5
        caja = {}
        hx = threading.Thread(target=lambda: caja.setdefault("r", g.report_detail(URL, 429)))
        hx.start()
        assert _hasta(g._io.locked, 5)                           # el 429 (T+5) ya tiene el turno del proceso
        r.t = t + 16
        ry = g.report_detail(URL, 200, resource_type="document", via="browser", blocking=False)
        hx.join(10)
        assert caja["r"].brake and caja["r"].deferred and not ry.brake and ry.deferred
        with g._cond:
            assert [ev[0] for ev in g._pendientes] == ["ok", "freno"]   # en la lista, al revés de su hora
    assert g.flush(5)
    st = hg._Archivo(archivo).leer()[grupo]
    assert st.until == pytest.approx(t + 15, abs=1e-6) and not st.half_open, st
    g.close()


def test_hilo_de_fondo_y_wait_report_de_varios_hilos_no_pierden_avisos(tmp_path):
    """Carrera: otro proceso toma y suelta el bloqueo sin parar; 4 hilos informan frenos (bloqueantes y del manejador)
    y otro llama a ``wait()``, a la vez que el hilo de fondo publica. Ningún aviso se pierde, nada lanza, y tras
    ``close`` no queda el hilo vivo."""
    archivo = tmp_path / "alto"
    g = HostGate(shared_file=archivo, jitter_s=0.0, base_s=60.0, forbidden="always", publish_retry_s=0.02)
    g._archivo.lock_timeout_s = 0.03
    otro = hg._Archivo(archivo)
    fin = time.monotonic() + 1.2
    errores, grupos, hilos = [], set(), set()
    candado = threading.Lock()

    def acaparar():
        while time.monotonic() < fin:
            with otro.bloqueo(True):
                time.sleep(0.015)
            time.sleep(0.005)

    def informar(i):
        n = 0
        while time.monotonic() < fin:
            nombre = f"g{i}-{n}"
            try:
                g.report(URL, 429, group=nombre, blocking=n % 2 == 0)
                with candado:
                    grupos.add(nombre)
            except Exception as exc:  # noqa: BLE001
                errores.append(exc)
            n += 1
            time.sleep(0.01)

    def esperar():
        while time.monotonic() < fin:
            try:
                g.wait("https://libre.example/", timeout=0)
            except Exception as exc:  # noqa: BLE001
                errores.append(exc)
            h = g._pub_hilo
            if h is not None:
                hilos.add(h)
            time.sleep(0.002)
    hs = [threading.Thread(target=acaparar), threading.Thread(target=esperar)]
    hs += [threading.Thread(target=informar, args=(i,)) for i in range(4)]
    for h in hs:
        h.start()
    for h in hs:
        h.join(30)
    assert not errores, errores[:3]
    assert g.close(5)
    publicados = set(hg._Archivo(archivo).leer() or {})
    assert grupos and grupos <= publicados, sorted(grupos - publicados)[:5]
    assert hilos and not any(h.is_alive() for h in hilos) and g._pub_hilo is None
    print(f"\n[hostgate hilos] {len(grupos)} frenos con el bloqueo intermitente: todos publicados, "
          f"{len(hilos)} hilo(s) de fondo, ninguno vivo tras close()")


def test_report_sigue_siendo_bool_y_report_detail_distingue(tmp_path):
    g = HostGate(jitter_s=0.0)                                   # sin archivo: nunca queda nada pendiente
    assert g.report(URL, 200) is False and g.report(URL, 429) is True
    d = g.report_detail(URL, 404)
    assert d == ReportResult(False, False, 0) and not d
    assert g.report_detail(URL, 429) and g.pending == 0 and g.flush() and g.close()
    with pytest.raises(AttributeError):
        g.pending = 1                                            # solo lectura
    archivo = tmp_path / "alto"
    with HostGate(shared_file=archivo, jitter_s=0.0) as h:
        with hg._Archivo(archivo).bloqueo(True):
            assert h.report(URL, 429, blocking=False) is True    # el bool de siempre…
            d = h.report_detail("https://otro.example/", 429, blocking=False)
            assert d.brake and d.deferred and d.pending == 2     # …y el detalle: no se pudo publicar todavía
        assert _hasta(lambda: h.pending == 0, 2.0)               # lo publica el hilo de fondo
    assert h._pub_hilo is None and HostGate(shared_file=archivo).blocked_until("https://otro.example/")


def test_sin_hilo_de_fondo_lo_publica_el_proximo_wait(tmp_path):
    archivo = tmp_path / "alto"
    g = HostGate(shared_file=archivo, jitter_s=0.0, background_publish_s=0)
    with hg._Archivo(archivo).bloqueo(True):
        assert g.report_detail(URL, 429, blocking=False).deferred
    time.sleep(0.3)
    assert g._pub_hilo is None and g.pending == 1
    assert HostGate(shared_file=archivo).blocked_until(URL) is None     # los demás aún no lo ven
    g.wait("https://otro.example/", timeout=0)
    assert g.pending == 0 and HostGate(shared_file=archivo).blocked_until(URL) is not None


def test_tras_fork_rehace_los_candados_y_suelta_lo_pendiente(tmp_path):
    """En el hijo de un ``fork`` solo vive el hilo que lo hizo: un ``_io`` tomado por otro hilo quedaría tomado para
    siempre, y los avisos pendientes son del padre (los publica él)."""
    g = HostGate(shared_file=tmp_path / "alto", jitter_s=0.0, background_publish_s=0)
    with hg._Archivo(tmp_path / "alto").bloqueo(True):
        assert g.report_detail(URL, 429, blocking=False).deferred
    assert g._io.acquire(blocking=False)                         # el turno, tomado al hacer el fork
    g._tras_fork()
    assert g._io.acquire(blocking=False) and g.pending == 0 and g._pub_hilo is None
    g._io.release()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork solo en POSIX")
def test_hijo_de_fork_real_no_hereda_el_turno_ni_lo_pendiente(tmp_path):
    archivo = tmp_path / "alto"
    g = HostGate(shared_file=archivo, jitter_s=0.0)
    with hg._Archivo(archivo).bloqueo(True):
        assert g.report_detail(URL, 429, blocking=False).deferred
        g._io.acquire()                                          # otro hilo tiene el turno en el momento del fork
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)   # «proceso con hilos»: es lo que se prueba
                pid = os.fork()
            if pid == 0:
                ok = g._io.acquire(blocking=False) and g.pending == 0 and g._pub_hilo is None
                os._exit(0 if ok else 1)
        finally:
            g._io.release()
        _, estado = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(estado) == 0
    assert g.close(5)
