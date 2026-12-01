"""Concurrencia y recursos: las sospechas que se reprodujeron, cada una con la carrera o el
recurso que cubre su arreglo."""
from __future__ import annotations

import http.server
import os
import threading
import time

import pytest

from talos import download as D
from talos.download import page_download

TROZO = 64 * 1024
GRANDE_TROZOS = 640                       # 40 MiB


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="module")
def navegador():
    if not _chromium_ok():
        pytest.skip("Chromium de Playwright no disponible")
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        try:
            yield b
        finally:
            b.close()


@pytest.fixture
def servidor_con_pausa():
    """``/pausa.bin``: un trozo, una pausa de ``visto["pausa"]`` s y después 40 MiB (sin ``Content-Length``)."""
    visto = {"enviado": 0, "cortado": False, "fin": threading.Event(), "pausa": 2.0, "trozos": GRANDE_TROZOS}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            if self.path == "/":
                b = b'<a id="pausa" href="/pausa.bin">p</a>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="pausa.bin"')
            if visto.get("cortar"):                      # promete 10 MiB, manda un trozo y cierra: descarga fallida
                self.send_header("Content-Length", str(160 * TROZO))
                self.end_headers()
                self.wfile.write(b"\0" * TROZO)
                self.wfile.flush()
                self.close_connection = True
                visto["fin"].set()
                return
            self.end_headers()
            try:
                self.wfile.write(b"\0" * TROZO)
                self.wfile.flush()
                visto["enviado"] += TROZO
                time.sleep(visto["pausa"])               # el servidor se detiene más que la ventana «quieto»
                for _ in range(visto["trozos"]):
                    self.wfile.write(b"\0" * TROZO)
                    self.wfile.flush()
                    visto["enviado"] += TROZO
                    time.sleep(0.002)
            except OSError:
                visto["cortado"] = True
            finally:
                visto["fin"].set()

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{s.server_address[1]}", visto
    finally:
        s.shutdown()
        s.server_close()


# ---- C10 · descargas: una pausa del servidor más larga que la ventana «quieto» desarmaba el tope -----------------
def test_tope_de_descarga_aguanta_una_pausa_del_servidor(navegador, servidor_con_pausa, tmp_path, monkeypatch):
    """Recurso: el disco. El vigía soltaba la descarga tras ``_VIGIA_QUIETO_S`` (10 s) sin crecer y ``failure()``
    esperaba el archivo entero: un servidor que se detiene más que eso y sigue mandando llenaba el disco (40 MiB con
    ``max_bytes`` de 1 MiB) antes de dar ``too_large``. La ventana se acorta aquí a 0,5 s para no esperar 10 s."""
    monkeypatch.setattr(D, "_VIGIA_QUIETO_S", 0.5)
    base, visto = servidor_con_pausa
    ctx = navegador.new_context(accept_downloads=True)
    try:
        pg = ctx.new_page()
        pg.goto(base + "/")
        r = page_download(pg, "#pausa", tmp_path / "d", max_bytes=1 << 20, timeout=20)
    finally:
        ctx.close()
    visto["fin"].wait(60)
    assert not r.ok and r.reason == "too_large" and r.path is None
    assert visto["cortado"], f"el servidor mandó {visto['enviado']} bytes sin corte"
    assert visto["enviado"] < GRANDE_TROZOS * TROZO // 2


def test_descarga_con_pausa_bajo_el_tope_sigue_igual(navegador, servidor_con_pausa, tmp_path, monkeypatch):
    """Uso legítimo: la misma pausa en una descarga que termina dentro del tope se guarda entera, como antes."""
    monkeypatch.setattr(D, "_VIGIA_QUIETO_S", 0.5)
    base, visto = servidor_con_pausa
    visto["trozos"] = 3                                  # 4 trozos en total: 256 KiB
    ctx = navegador.new_context(accept_downloads=True)
    try:
        pg = ctx.new_page()
        pg.goto(base + "/")
        r = page_download(pg, "#pausa", tmp_path / "d", max_bytes=1 << 20, timeout=20)
    finally:
        ctx.close()
    assert r.ok, (r.reason, r.detail)
    assert r.size == 4 * TROZO and r.path.read_bytes() == b"\0" * (4 * TROZO)


def test_descarga_que_falla_a_mitad_no_deja_al_vigia_esperando(navegador, servidor_con_pausa, tmp_path, monkeypatch):
    """El vigía ya no suelta una descarga quieta mientras sigue en curso; una que FALLÓ (el servidor cerró antes del
    ``Content-Length``) termina enseguida con ``error``, como antes, y no se queda mirando el parcial."""
    monkeypatch.setattr(D, "_VIGIA_QUIETO_S", 0.5)
    base, visto = servidor_con_pausa
    visto["cortar"] = True
    ctx = navegador.new_context(accept_downloads=True)
    try:
        pg = ctx.new_page()
        pg.goto(base + "/")
        t0 = time.monotonic()
        r = page_download(pg, "#pausa", tmp_path / "d", max_bytes=1 << 20, timeout=20)
        dt = time.monotonic() - t0
    finally:
        ctx.close()
    assert not r.ok and r.reason == "error" and r.path is None
    assert dt < 15, dt


# ---- C9 · journal: el temporal del checkpoint tenía nombre fijo -------------------------------------------------
def _dos_escritores(fn, n=150):
    errores: list = []
    barrera = threading.Barrier(2)

    def correr(i):
        barrera.wait()
        for k in range(n):
            try:
                fn(i, k)
            except Exception as exc:  # noqa: BLE001
                errores.append(type(exc).__name__)
    hilos = [threading.Thread(target=correr, args=(i,)) for i in range(2)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(60)
    return errores


def test_dos_escritores_del_mismo_checkpoint_no_fallan_ni_dejan_basura(tmp_path):
    """Carrera: dos corridas con el mismo ``checkpoint_path`` (un reintento mientras la anterior sigue, dos procesos).
    Con ``<checkpoint>.tmp`` fijo, uno truncaba el temporal que el otro iba a publicar: ``save`` lanzaba
    (``FileNotFoundError``; en Windows también ``PermissionError``) y la corrida caía, o se publicaba un JSON a
    medias que la reanudación tomaba como corrupto y empezaba de cero."""
    from talos.journal import Journal
    p = tmp_path / "cp.json"
    diarios = [Journal(recipe_name=f"r{i}", query="q", recipe_hash="h") for i in range(2)]
    for j in diarios:
        j.meta["relleno"] = "x" * 20000                  # que escribir tarde lo bastante para cruzarse

    errores = _dos_escritores(lambda i, k: diarios[i].save(p))
    assert errores == []
    assert Journal.load(p).recipe_name in ("r0", "r1")   # siempre un diario entero
    assert sorted(x.name for x in tmp_path.iterdir()) == ["cp.json"]


def test_checkpoint_de_un_solo_escritor_sigue_igual(tmp_path):
    from talos.journal import Journal
    p = tmp_path / "cp.json"
    j = Journal(recipe_name="r", query="q", recipe_hash="h")
    j.save(p)
    j.save(p)
    assert Journal.load(p).to_dict() == j.to_dict()
    assert sorted(x.name for x in tmp_path.iterdir()) == ["cp.json"]


# ---- C4 · proxypool: rotate devolvía el mismo endpoint si no estaba en cooldown ---------------------------------
def _pool_ab(**kw):
    from talos.proxypool import ProxyEndpoint, ProxyPool
    a = ProxyEndpoint("http://a:3128", label="A")
    b = ProxyEndpoint("http://b:3128", label="B")
    return ProxyPool([a, b], clock=lambda: 1000.0, **kw), a, b


@pytest.mark.parametrize("spread", [True, False])
def test_rotate_mueve_a_otro_endpoint_aunque_el_viejo_siga_sano(spread):
    """``rotate`` promete «el próximo acquire le asigna OTRO endpoint sano». Sin cooldown del viejo (la cuenta se
    quemó sin un freno sistémico: captchas más duros), acquire volvía a elegir el mismo: el de menos identidades
    (acababa de quedar con cero) o el primero de la lista. La cuenta seguía en la misma IP sin aviso."""
    pool, a, b = _pool_ab(spread_identities=spread)
    assert pool.acquire("cuenta") == a
    pool.rotate("cuenta")
    assert pool.acquire("cuenta") == b
    assert pool.acquire("cuenta") == b                   # y queda fijada (sticky) en el nuevo


def test_rotate_sin_alternativa_sigue_en_el_mismo(caplog):
    """Pool de uno (la IP institucional): no hay otro sano, la identidad vuelve al mismo (nunca a la IP directa)."""
    from talos.proxypool import ProxyEndpoint, ProxyPool
    inst = ProxyEndpoint("http://inst:3128", trusted=True)
    pool = ProxyPool([inst], clock=lambda: 1000.0)
    pool.acquire("cuenta")
    pool.rotate("cuenta")
    with caplog.at_level("WARNING", logger="talos.proxypool"):
        assert pool.acquire("cuenta") == inst
    assert "sin otro endpoint sano" in caplog.text


def test_identidad_nueva_sin_rotar_elige_como_antes():
    pool, a, b = _pool_ab()
    assert [pool.acquire(f"c{i}") for i in range(4)] == [a, b, a, b]


# ---- C6 · _vigia: los hijos que nacen de un proceso ya huérfano -------------------------------------------------
def _vigia_con_fotos(monkeypatch, fotos, vueltas):
    """Corre ``_vigia.main`` con ``/proc`` simulado: ``fotos`` en orden (la última se repite), ``vueltas`` sondeos
    antes del EOF del pipe. Devuelve lo que mataría (sin ``os.kill``: corre también en Windows)."""
    from talos import _vigia as V
    cola = list(fotos)
    monkeypatch.setattr(V, "_foto", lambda: dict(cola.pop(0) if len(cola) > 1 else cola[0]))
    pasos = {"n": 0}

    def select(r, w, x, t):
        pasos["n"] += 1
        return (r, [], []) if pasos["n"] > vueltas else ([], [], [])
    monkeypatch.setattr(V.select, "select", select)
    monkeypatch.setattr(V.os, "read", lambda fd, n: b"")
    monkeypatch.setattr(V.time, "sleep", lambda s: None)
    muertos: set = set()
    monkeypatch.setattr(V, "_matar", lambda pids: muertos.update(pids))
    assert V.main(["_vigia.py", "100", "0"]) == 0
    return muertos


def test_vigia_mata_los_hijos_nuevos_de_un_huerfano(monkeypatch):
    """Recurso: procesos y memoria del contenedor. El driver (100) muere y Chromium (200) queda huérfano (ppid 1); el
    vigía lo recordaba, pero un renderer que Chromium lanza DESPUÉS (300) no colgaba de la raíz y no se veía: al cerrar
    Python no se mataba (ni contaba para el tope de memoria)."""
    vivo = {1: (0, "1", 0, False), 100: (1, "10", 0, False), 200: (100, "20", 0, False)}
    huerfano = {1: (0, "1", 0, False), 200: (1, "20", 0, False), 300: (200, "30", 0, False)}
    muertos = _vigia_con_fotos(monkeypatch, [vivo, huerfano, huerfano], vueltas=2)
    assert {200, 300} <= muertos
    assert 1 not in muertos


def test_vigia_no_toca_un_pid_reutilizado_ni_lo_que_cuelga_de_el(monkeypatch):
    """Lo de siempre: un pid recordado que el SO reutilizó (otro inicio) no se mata, ni sus hijos."""
    vivo = {1: (0, "1", 0, False), 100: (1, "10", 0, False), 200: (100, "20", 0, False)}
    ajeno = {1: (0, "1", 0, False), 200: (1, "99", 0, False), 300: (200, "30", 0, False)}
    muertos = _vigia_con_fotos(monkeypatch, [vivo, ajeno, ajeno], vueltas=2)
    assert not muertos & {1, 200, 300}


# ---- C5 · profilelock tras fork (POSIX) --------------------------------------------------------------------------
solo_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="fork solo existe en POSIX")


def _hijo(fn) -> int:
    """Corre ``fn()`` en un hijo de ``fork`` y devuelve su código de salida (0 = ``fn`` no lanzó)."""
    pid = os.fork()
    if pid == 0:                                         # pragma: no cover — corre en el hijo
        code = 1
        try:
            fn()
            code = 0
        finally:
            os._exit(code)
    _, st = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(st)


@solo_fork
def test_release_en_el_hijo_de_fork_no_le_quita_el_candado_al_padre(tmp_path):
    """Carrera «dos dueños del mismo perfil» a través de un fork: el hijo hereda el descriptor y el ``flock`` es de la
    descripción de archivo compartida, así que su ``release()`` (al salir de un ``with`` heredado, un cierre en
    ``atexit``) le soltaba el candado al padre con su Chromium vivo; otro proceso podía tomar el perfil."""
    from talos.profilelock import ProfileLock, _os_trylock
    lk = ProfileLock(tmp_path, "cuenta").acquire()
    try:
        assert _hijo(lk.release) == 0
        fd = os.open(str(lk.path), os.O_RDWR)
        try:
            assert not _os_trylock(fd), "el candado del padre quedó libre tras el release del hijo"
        finally:
            os.close(fd)
    finally:
        lk.release()


@solo_fork
def test_hijo_de_fork_abre_el_perfil_que_el_padre_ya_solto(tmp_path):
    """El hijo heredaba ``_HELD``: un perfil que el padre tenía al hacer fork y soltó después le seguía pareciendo
    ocupado («reentrante» si el fork salió del mismo hilo) para siempre."""
    from talos.profilelock import ProfileLock
    lk = ProfileLock(tmp_path, "cuenta").acquire()
    r, w = os.pipe()

    def en_el_hijo():
        os.close(w)
        os.read(r, 1)                                    # espera a que el padre suelte
        ProfileLock(tmp_path, "cuenta").acquire().release()
    pid = os.fork()
    if pid == 0:                                         # pragma: no cover — corre en el hijo
        code = 1
        try:
            en_el_hijo()
            code = 0
        finally:
            os._exit(code)
    os.close(r)
    lk.release()
    os.write(w, b"x")
    os.close(w)
    _, st = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(st) == 0


@solo_fork
def test_hijo_de_fork_sigue_viendo_ocupado_lo_que_el_padre_tiene(tmp_path):
    """Uso legítimo: lo que el padre sigue teniendo abierto el hijo no lo puede tomar (lo dice el SO)."""
    from talos.profilelock import ProfileInUseError, ProfileLock

    def tomar():
        try:
            ProfileLock(tmp_path, "cuenta").acquire()
        except ProfileInUseError:
            return
        raise AssertionError("el hijo tomó un perfil que el padre tiene abierto")
    lk = ProfileLock(tmp_path, "cuenta").acquire()
    try:
        assert _hijo(tomar) == 0
    finally:
        lk.release()


def test_sin_fork_el_candado_sigue_igual(tmp_path):
    """En el mismo proceso nada cambia: el segundo dueño falla, al soltar se puede volver a tomar."""
    from talos.profilelock import ProfileLock
    lk = ProfileLock(tmp_path, "cuenta").acquire()
    hilo_err: list = []
    t = threading.Thread(target=lambda: hilo_err.append(_tomar_o_error(ProfileLock(tmp_path, "cuenta"))))
    t.start()
    t.join(10)
    assert hilo_err == ["ProfileInUseError"]
    lk.release()
    ProfileLock(tmp_path, "cuenta").acquire().release()


def _tomar_o_error(lk):
    try:
        lk.acquire()
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__
    lk.release()
    return "ok"
