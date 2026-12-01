"""En un archivo compartido, la identidad de un proceso es ``proceso_id()`` (``<pid>.<16 hex>``), no el PID.

Medido en Docker: dos contenedores de la imagen con el mismo volumen tenían el mismo PID, y el
segundo recibía «otro hilo de este proceso lo tiene abierto» por un perfil que tenía el primero. Con el PID solo se
confundían también el dueño de la prueba de HostGate (salían los dos contenedores), el turno muerto de la espera justa
(no se barría nunca) y el temporal de la siembra de run_concurrent (uno borraba la copia a medias del otro). El plazo
del inicio de sesión (account) está en ``test_cobertura_account.py``. Aquí «otro contenedor» es el mismo PID con
otro ``proceso_id``."""
import errno
import os
import re
import signal
import threading
import time
import warnings
from pathlib import Path

import pytest

from talos import _hilo as H
from talos import concurrent as C
from talos import hostgate as hg
from talos import profilelock as PL
from talos import session_cookies as SC
from talos.browser import _safe_identity
from talos.profilelock import FairQueue, ProfileInUseError, ProfileLock

OTRO = f"{os.getpid()}.{'ab' * 8}"          # otro contenedor: mi PID, otra identidad de proceso
URL = "https://app.portal.test/consulta?id=1"


def _en_hilo(fn):
    caja = {}

    def correr():
        try:
            caja["r"] = fn()
        except BaseException as exc:  # noqa: BLE001
            caja["e"] = exc
    t = threading.Thread(target=correr)
    t.start()
    t.join(15)
    assert not t.is_alive()
    return caja


def _como(monkeypatch, ident: str) -> None:
    """Este proceso se presenta como ``ident`` (otro contenedor con mi PID) hasta deshacer el parche. ``raising=False``:
    la ablación (código anterior) no tiene ``_PROCESO`` y la prueba falla por lo que hace, no por el parche."""
    H.proceso_id()                    # ya calculado: deshacer el parche no lo deja «sin calcular» (cambiaría de id)
    monkeypatch.setattr(H, "_PROCESO", (os.getpid(), ident), raising=False)


# ---- proceso_id ----------------------------------------------------------------------------------------------------
def test_proceso_id_es_estable_sin_guiones_y_se_rehace_si_cambia_el_pid(monkeypatch):
    pid = H.proceso_id()
    assert re.fullmatch(rf"{os.getpid()}\.[0-9a-f]{{16}}", pid) and H.proceso_id() == pid
    assert _en_hilo(H.proceso_id)["r"] == pid                        # el mismo en todos los hilos
    monkeypatch.setattr(H, "_PROCESO", (-1, "-1.0000000000000000"))   # como tras un fork: el PID guardado no es el mío
    nuevo = H.proceso_id()
    assert nuevo != pid and nuevo.startswith(f"{os.getpid()}.") and H.proceso_id() == nuevo


@pytest.mark.skipif(not hasattr(os, "fork"), reason="sin fork (Windows)")
def test_un_fork_tiene_su_propio_proceso_id():
    import select
    padre = H.proceso_id()
    r, w = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)          # 3.12+: fork con hilos vivos; el hijo solo escribe
        pid = os.fork()
    if pid == 0:
        try:
            os.write(w, H.proceso_id().encode("ascii"))
        finally:
            os._exit(0)
    os.close(w)
    listo, _, _ = select.select([r], [], [], 20)
    hijo = os.read(r, 100).decode("ascii") if listo else ""
    os.close(r)
    if not listo:
        os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    assert hijo.startswith(f"{pid}.") and hijo != padre


# ---- candado del perfil --------------------------------------------------------------------------------------------
def test_el_dueño_de_otro_contenedor_con_mi_pid_no_sale_como_otro_hilo_de_este_proceso(tmp_path, monkeypatch):
    _como(monkeypatch, OTRO)                                 # el dueño deja en el candado su identidad, no la mía
    dueño = ProfileLock(tmp_path, "a").acquire(0)
    monkeypatch.undo()
    try:
        e = _en_hilo(lambda: ProfileLock(tmp_path, "a").acquire(0))["e"]
        assert isinstance(e, ProfileInUseError) and e.reason == "locked"
        assert "otro navegador" in str(e) and f"dueño pid={os.getpid()}" in str(e) and "este proceso" not in str(e)
        assert e.holder_pid == os.getpid() and e.same_process is False
    finally:
        dueño.release()


def test_otro_hilo_de_este_proceso_sigue_saliendo_como_tal(tmp_path):
    dueño = ProfileLock(tmp_path, "a").acquire(0)
    try:
        e = _en_hilo(lambda: ProfileLock(tmp_path, "a").acquire(0))["e"]
        assert isinstance(e, ProfileInUseError) and e.same_process is True
        assert "otro hilo de este proceso" in str(e) and "dueño pid" not in str(e)
    finally:
        dueño.release()


def test_lo_que_el_dueño_dejó_en_el_candado(tmp_path):
    lock = ProfileLock(tmp_path, "a")
    assert lock._dueño() == (None, None)                            # sin archivo
    for txt, esperado in (("4242\n", (4242, None)),                 # candado de antes del cambio: solo el PID
                          (f"4242 {OTRO}\n", (4242, OTRO)), ("basura", (None, None)), ("", (None, None))):
        lock.path.write_text(txt, encoding="ascii")
        assert lock._dueño() == esperado and lock.holder_pid() == esperado[0]
    lock.acquire(0)
    try:
        assert lock._dueño() == (os.getpid(), H.proceso_id())
    finally:
        lock.release()


# ---- espera justa --------------------------------------------------------------------------------------------------
def test_el_turno_muerto_de_otro_contenedor_con_mi_pid_se_barre(tmp_path):
    cola = tmp_path / ".a.cola"
    cola.mkdir()
    marca = f"{time.time() - 1.2:020.3f}\n"   # entre _COLA_VIVO_S y _COLA_RANCIO_S: decide su candado (libre = muerto)
    viejo = cola / f"{0:020d}-{os.getpid()}-1-abcdef"               # nombre de antes del cambio, con mi PID
    nuevo = cola / f"{1:020d}-{OTRO}-1-abcdef"
    propio = cola / f"{2:020d}-{H.proceso_id()}-1-abcdef"           # de este proceso: lo borra su hilo al salir
    for p in (viejo, nuevo, propio):
        p.write_text(marca, encoding="ascii")
    q = FairQueue(tmp_path, queue_dir=cola)
    try:
        assert q.ahead() == 1
        assert not viejo.exists() and not nuevo.exists() and propio.exists()
    finally:
        q.close()
        propio.unlink()


# ---- HostGate ------------------------------------------------------------------------------------------------------
class _Reloj:
    t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def test_la_prueba_del_grupo_no_la_toman_dos_contenedores_con_el_mismo_pid(tmp_path, monkeypatch):
    reloj = _Reloj()
    a = hg.HostGate(shared_file=tmp_path / "alto.json", jitter_s=0.0, clock=reloj)
    b = hg.HostGate(shared_file=tmp_path / "alto.json", jitter_s=0.0, clock=reloj)
    a.report(URL, 429)
    reloj.t += 60                                                    # venció el alto: falta la petición de prueba
    _como(monkeypatch, f"{os.getpid()}.{'a' * 16}")
    assert a.wait(URL, timeout=0) == 0 and a.stats["probes"] == 1   # el contenedor A la toma
    _como(monkeypatch, f"{os.getpid()}.{'b' * 16}")
    with pytest.raises(hg.HostBlocked):                              # B (mismo PID, mismo hilo n.º) espera su resultado
        b.wait(URL, timeout=0)
    assert b.stats["probes"] == 0
    monkeypatch.undo()
    assert hg._yo() == f"{H.proceso_id()}:{H.hilo_id()}"


# ---- siembra de run_concurrent -------------------------------------------------------------------------------------
def test_la_siembra_no_pisa_el_temporal_de_otro_contenedor_con_mi_pid(tmp_path, monkeypatch):
    (tmp_path / "cuenta").mkdir()
    (tmp_path / "cuenta" / "dato").write_text("x", encoding="utf-8")
    ajeno = tmp_path / f"cuenta#w1.tmp-{os.getpid()}"                # la copia a medias del otro (nombre de antes)
    ajeno.mkdir()
    (ajeno / "a_medias").write_text("y", encoding="utf-8")
    destinos = []
    real = C.shutil.copytree

    def copiar(src, dst, *a, **k):
        destinos.append(Path(dst).name)
        return real(src, dst, *a, **k)
    monkeypatch.setattr(C.shutil, "copytree", copiar)
    C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    assert destinos == [f"cuenta#w1.tmp-{H.proceso_id()}"]
    assert (tmp_path / "cuenta#w1" / "dato").read_text(encoding="utf-8") == "x"
    assert (ajeno / "a_medias").read_text(encoding="utf-8") == "y"   # la del otro sigue entera


def _residuo(storage: Path, nombre: str, *, marca: bool = True) -> Path:
    d = storage / nombre
    (d / "Default").mkdir(parents=True)
    (d / "Default" / "Cookies").write_bytes(b"x")
    if marca:
        (storage / f"{nombre}.lock").write_bytes(b"")
    return d


def test_la_siembra_barre_lo_que_dejo_una_siembra_cortada_y_respeta_la_que_sigue(tmp_path):
    """Con el PID solo, el residuo de una siembra cortada (SIGKILL, OOM) lo borraba el intento siguiente con el mismo
    PID, que en un contenedor se repite. Con el ``proceso_id`` el nombre no se repite: lo barre la marca de vida."""
    (tmp_path / "cuenta").mkdir()
    (tmp_path / "cuenta" / "dato").write_text("x", encoding="utf-8")
    muerta = _residuo(tmp_path, f"cuenta#w1.tmp-{OTRO}")                   # su dueño murió: la marca se deja tomar
    viva = _residuo(tmp_path, f"cuenta#w1.tmp-{os.getpid()}.{'cd' * 8}")  # su dueño sigue copiando
    vieja = _residuo(tmp_path, "cuenta#w1.tmp-4242", marca=False)         # de antes del cambio, de hace una hora
    nueva = _residuo(tmp_path, "cuenta#w1.tmp-4343", marca=False)         # de antes del cambio, recién empezada
    suelta = tmp_path / f"cuenta#w1.tmp-1.{'ef' * 8}.lock"                 # marca sin temporal
    suelta.write_bytes(b"")
    ajena = _residuo(tmp_path, f"otra#w1.tmp-{OTRO}")                      # de otra carpeta: no se mira
    hace_una_hora = time.time() - 3600
    os.utime(vieja, (hace_una_hora, hace_una_hora))
    fd = os.open(str(tmp_path / f"{viva.name}.lock"), os.O_RDWR)
    assert PL._os_trylock(fd)
    try:
        C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
        assert (tmp_path / "cuenta#w1" / "dato").read_text(encoding="utf-8") == "x"
        assert not muerta.exists() and not (tmp_path / f"{muerta.name}.lock").exists()
        assert not vieja.exists() and not suelta.exists()
        assert viva.exists() and (tmp_path / f"{viva.name}.lock").exists() and nueva.exists() and ajena.exists()
        assert not (tmp_path / f"cuenta#w1.tmp-{H.proceso_id()}.lock").exists()   # la propia se suelta al terminar
        otra = _residuo(tmp_path, f"cuenta#w1.tmp-9.{'01' * 8}")
        C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")        # el worker ya tiene perfil: igual se barre
        assert not otra.exists() and viva.exists()
    finally:
        PL._os_unlock(fd)
        os.close(fd)


def test_la_marca_de_vida_esta_tomada_mientras_se_copia(tmp_path, monkeypatch):
    (tmp_path / "cuenta").mkdir()
    (tmp_path / "cuenta" / "dato").write_text("x", encoding="utf-8")
    visto = {}
    real = C.shutil.copytree

    def copiar(src, dst, *a, **k):
        fd = os.open(f"{dst}.lock", os.O_RDWR)
        try:
            visto["tomada"] = not PL._os_trylock(fd)
        finally:
            os.close(fd)
        return real(src, dst, *a, **k)
    monkeypatch.setattr(C.shutil, "copytree", copiar)
    C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    assert visto == {"tomada": True}
    assert (tmp_path / "cuenta#w1" / "dato").exists() and not list(tmp_path.glob("*.tmp-*"))   # ni temporal ni marca


def _barrer_como_otro(storage: Path, nombre: str = "cuenta#w1") -> None:
    """``_barrer_siembras`` como lo correría otro proceso (otro ``proceso_id``) sobre el mismo ``storage``."""
    guardado = H._PROCESO
    H._PROCESO = (os.getpid(), f"{os.getpid()}.{'77' * 8}")
    try:
        C._barrer_siembras(storage, nombre)
    finally:
        H._PROCESO = guardado


def _perfil_base(storage: Path) -> None:
    (storage / "cuenta").mkdir()
    (storage / "cuenta" / "dato").write_text("x", encoding="utf-8")


def _mismo_archivo(fd: int, ruta: str) -> bool:
    try:
        a, b = os.fstat(fd), os.stat(ruta)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def test_quien_barre_entre_el_open_y_el_candado_del_que_siembra_no_le_borra_la_copia(tmp_path, monkeypatch):
    """En POSIX la marca se deja borrar abierta: quien barría entre el ``open`` y el ``flock`` del que siembra la tomaba
    y la borraba, y el que siembra se quedaba con el candado de un inodo huérfano; su copia, sin marca en la ruta, se
    barría en cuanto pasaba de los 600 s."""
    _perfil_base(tmp_path)
    marca = str(tmp_path / f"cuenta#w1.tmp-{H.proceso_id()}.lock")
    real_lock, real_copia = PL._os_trylock, C.shutil.copytree
    visto = {}

    def trylock(fd):
        if "barrio" not in visto and _mismo_archivo(fd, marca):   # el del que siembra, antes de su candado
            visto["barrio"] = True
            _barrer_como_otro(tmp_path)
        return real_lock(fd)

    def copiar(src, dst, *a, **k):
        r = real_copia(src, dst, *a, **k)
        viejo = time.time() - 3600
        os.utime(dst, (viejo, viejo))                             # una copia larga: su carpeta, sin tocar 1 h
        _barrer_como_otro(tmp_path)
        visto["sigue"] = os.path.exists(os.path.join(dst, "dato"))
        return r
    monkeypatch.setattr(PL, "_os_trylock", trylock)
    monkeypatch.setattr(C.shutil, "copytree", copiar)
    try:
        C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    except OSError as exc:
        visto["error"] = repr(exc)
    assert visto == {"barrio": True, "sigue": True}
    assert (tmp_path / "cuenta#w1" / "dato").read_text(encoding="utf-8") == "x"


def test_quien_tenia_abierta_la_marca_de_una_siembra_ya_suelta_no_barre_la_siguiente(tmp_path, monkeypatch):
    """El que siembra soltaba la marca antes de borrarla: quien barre y ya la tenía abierta tomaba el inodo viejo y
    borraba, a mitad de su copia, el temporal de la siembra siguiente del mismo proceso (el mismo nombre)."""
    _perfil_base(tmp_path)
    marca = str(tmp_path / f"cuenta#w1.tmp-{H.proceso_id()}.lock")
    real_open, real_copia = os.open, C.shutil.copytree
    visto = {"copias": 0}

    def abrir(ruta, banderas, *a, **k):                             # quien barre usa el descriptor de antes
        if not k and str(ruta).endswith(".lock") and not banderas & os.O_CREAT:
            return os.dup(visto["fd"])
        return real_open(ruta, banderas, *a, **k)

    def copiar(src, dst, *a, **k):
        visto["copias"] += 1
        if visto["copias"] == 1:                                    # quien barre abre la marca; la siembra se corta
            visto["fd"] = real_open(marca, os.O_RDWR | getattr(os, "O_BINARY", 0))
            raise OSError(errno.EIO, "corte a mitad de la copia")
        r = real_copia(src, dst, *a, **k)
        monkeypatch.setattr(os, "open", abrir)
        try:
            _barrer_como_otro(tmp_path)
        finally:
            monkeypatch.setattr(os, "open", real_open)
        visto["sigue"] = os.path.exists(os.path.join(dst, "dato"))
        return r
    monkeypatch.setattr(C.shutil, "copytree", copiar)
    try:
        with pytest.raises(OSError, match="corte"):
            C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
        try:
            C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
        except OSError as exc:
            visto["error"] = repr(exc)
    finally:
        os.close(visto["fd"])
    assert visto.get("sigue") is True and "error" not in visto
    assert (tmp_path / "cuenta#w1" / "dato").read_text(encoding="utf-8") == "x"


def _enlace_a_carpeta(destino: Path, enlace: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(destino), str(enlace))         # una unión no pide privilegios
    else:
        os.symlink(destino, enlace, target_is_directory=True)


def test_un_enlace_con_nombre_de_temporal_o_de_marca_no_hace_borrar_su_destino(tmp_path):
    """``_ruta_extendida`` resuelve: con un enlace (o una unión de Windows) con nombre de temporal, el ``rmtree``
    borraba la carpeta de fuera de ``storage_dir``; con uno con nombre de marca, el ``unlink`` borraba el archivo."""
    storage, fuera = tmp_path / "st", tmp_path / "fuera"
    storage.mkdir()
    fuera.mkdir()
    (fuera / "importante.txt").write_text("no se borra", encoding="utf-8")
    viejo = time.time() - 3600
    os.utime(fuera, (viejo, viejo))
    _enlace_a_carpeta(fuera, storage / "cuenta#w1.tmp-4242")         # sin marca y «de hace una hora»
    if os.name != "nt":
        os.symlink(fuera / "importante.txt", storage / f"cuenta#w1.tmp-1.{'ef' * 8}.lock")
    _barrer_como_otro(storage)
    assert (fuera / "importante.txt").read_text(encoding="utf-8") == "no se borra"


def test_un_enlace_con_el_nombre_del_temporal_propio_se_quita_sin_borrar_su_destino(tmp_path):
    """La siembra limpia el residuo de su propio temporal antes de copiar; antes lo hacía con la ruta resuelta y,
    con un enlace con ese nombre (en un contenedor el PID se adivina), borraba la carpeta de destino del enlace."""
    storage, fuera = tmp_path / "st", tmp_path / "fuera"
    storage.mkdir()
    fuera.mkdir()
    (fuera / "importante.txt").write_text("no se borra", encoding="utf-8")
    _perfil_base(storage)
    for nombre in (f"cuenta#w1.tmp-{os.getpid()}", f"cuenta#w1.tmp-{H.proceso_id()}"):
        _enlace_a_carpeta(fuera, storage / nombre)
    C._seed_worker_profile(storage, "cuenta", "cuenta#w1")
    assert (fuera / "importante.txt").read_text(encoding="utf-8") == "no se borra"
    assert (storage / "cuenta#w1" / "dato").read_text(encoding="utf-8") == "x"
    assert not os.path.lexists(storage / f"cuenta#w1.tmp-{H.proceso_id()}")


def test_con_candados_por_proceso_como_en_nfs_otro_hilo_no_pisa_la_siembra_viva(tmp_path, monkeypatch):
    """En NFS ``flock`` se emula con candados por proceso, que no separan hilos: otro hilo del mismo proceso tomaba la
    marca y, al sembrar el mismo worker o al barrer, borraba la copia viva. Aquí el candado del SO siempre se da."""
    _perfil_base(tmp_path)
    monkeypatch.setattr(PL, "_os_trylock", lambda fd: True)
    monkeypatch.setattr(PL, "_os_unlock", lambda fd: None)
    real_copia = C.shutil.copytree
    visto = {}

    def copiar(src, dst, *a, **k):
        r = real_copia(src, dst, *a, **k)
        if not visto:
            visto["en_curso"] = True
            visto["otro"] = _en_hilo(lambda: C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1"))
            _en_hilo(lambda: C._barrer_siembras(tmp_path, "cuenta#w1"))
            visto["sigue"] = os.path.exists(os.path.join(dst, "dato"))
        return r
    monkeypatch.setattr(C.shutil, "copytree", copiar)
    C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    assert visto["sigue"] is True
    assert isinstance(visto["otro"].get("e"), ProfileInUseError) and "otro hilo" in str(visto["otro"]["e"])
    assert (tmp_path / "cuenta#w1" / "dato").read_text(encoding="utf-8") == "x"


def test_la_siembra_espera_a_que_suelte_su_marca_otro_proceso_que_barre(tmp_path):
    """Quien barre tiene un instante la marca que cree de un muerto; la siembra que llega entonces espera (hasta
    ``_SIEMBRA_ESPERA_S``) en vez de fallar con «otro hilo de este proceso»."""
    _perfil_base(tmp_path)
    ruta = str(tmp_path / f"cuenta#w1.tmp-{H.proceso_id()}.lock")
    fd = os.open(ruta, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    assert PL._os_trylock(fd)

    def soltar():                                                   # como quien barre: borra con el candado (POSIX)
        time.sleep(0.3)
        if os.name != "nt":
            os.unlink(ruta)
        PL._os_unlock(fd)
        os.close(fd)
        if os.name == "nt":
            try:
                os.unlink(ruta)
            except OSError:
                pass
    h = threading.Thread(target=soltar)
    h.start()
    t0 = time.monotonic()
    try:
        C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    finally:
        h.join(10)
    assert time.monotonic() - t0 >= 0.25
    assert (tmp_path / "cuenta#w1" / "dato").read_text(encoding="utf-8") == "x"
    assert not list(tmp_path.glob("*.tmp-*"))


def test_un_error_del_candado_al_marcar_no_deja_la_marca_abierta_ni_tomada(tmp_path, monkeypatch):
    _perfil_base(tmp_path)
    real = PL._os_trylock
    abiertos = (lambda: len(os.listdir("/proc/self/fd"))) if os.path.isdir("/proc/self/fd") else (lambda: 0)

    def roto(fd):
        raise OSError(errno.EIO, "candado roto")
    monkeypatch.setattr(PL, "_os_trylock", roto)
    antes = abiertos()
    with pytest.raises(OSError, match="candado roto"):
        C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    assert abiertos() == antes                                       # POSIX: sin descriptor perdido
    monkeypatch.setattr(PL, "_os_trylock", real)
    C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")            # ni el registro ni la marca quedan tomados
    assert (tmp_path / "cuenta#w1" / "dato").exists()
    assert not list(tmp_path.glob("*.tmp-*"))                        # Windows: abierta, no se dejaba borrar


def test_una_identidad_con_la_forma_del_temporal_nuevo_no_es_una_carpeta_de_perfil():
    t = f"a#w1.tmp-{H.proceso_id()}"
    assert _safe_identity(t).startswith("id_") and SC._SIEMBRA.fullmatch(t)
    assert _safe_identity(f"{t}.lock").startswith("id_")                 # ni su marca de vida
    assert _safe_identity("a#w1.tmp-12.cafe") == "a#w1.tmp-12.cafe"   # sin los 16 hex no es un nombre de Talos
