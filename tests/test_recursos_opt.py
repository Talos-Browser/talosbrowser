"""Opciones de recursos y seguridad (opt-in): sandbox de Chromium, modo de poca memoria, headless-shell, ``lean()``
y Job Object (``kill_on_close`` / ``memory_limit_mb``). Las pruebas reales abren Chromium y leen con psutil el
cmdline de SUS procesos (filtrados por su ``--user-data-dir`` único); nunca tocan procesos ajenos."""
import contextlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from talos import jobobject as J
from talos.browser import TalosBrowser, profile_path, shutdown_shared_driver
from talos.config import Config, Headless

psutil = pytest.importorskip("psutil")
_HIJO = Path(__file__).resolve().parent / "_job_child.py"


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


real = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
solo_windows = pytest.mark.skipif(sys.platform != "win32", reason="Job Object: solo Windows")


def _procesos_de(marca: str) -> list:
    """Procesos cuyo cmdline contiene ``marca`` (el user-data-dir único de la prueba)."""
    out = []
    for p in psutil.process_iter(["pid", "cmdline"]):
        try:
            if marca in " ".join(p.info["cmdline"] or []):
                out.append(p)
        except (psutil.Error, OSError):
            continue
    return out


@contextlib.contextmanager
def _servidor():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            cuerpo = b"<html><body>ok</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


def _cfg(tmp_path, **kw) -> Config:
    kw.setdefault("headless", Headless.NEW)
    return Config(storage_dir=tmp_path / "pf", evidence_dir=tmp_path / "ev", **kw)


# ---- sin navegador: flags apagados = idéntico ---------------------------------------------------------------
def test_defaults_apagados_y_args_sin_cambios():
    c = Config()
    assert c.chromium_sandbox is False and c.low_end_device_mode is False
    assert c.kill_on_close is False and c.memory_limit_mb is None and c.job_object is False
    assert "--enable-low-end-device-mode" not in c.launch_args()
    assert Config(low_end_device_mode=True).launch_args().count("--enable-low-end-device-mode") == 1
    # si el usuario ya lo puso en extra_args no se duplica
    c2 = Config(low_end_device_mode=True, extra_args=["--enable-low-end-device-mode"])
    assert c2.launch_args().count("--enable-low-end-device-mode") == 1


def test_memory_limit_implica_kill_on_close():
    assert Config(memory_limit_mb=2048).job_object is True
    assert Config(kill_on_close=True).job_object is True


def test_preset_lean_y_overrides():
    c = Config.lean()
    assert c.headless == Headless.OLD and c.low_end_device_mode and c.reuse_driver
    assert c.playwright_headless is True
    c2 = Config.lean(headless=Headless.NEW, reuse_driver=False)
    assert c2.headless == Headless.NEW and c2.reuse_driver is False and c2.low_end_device_mode
    assert Config.lean(proxy=None).chromium_sandbox is False


def test_sin_job_no_se_usa_jobobject(monkeypatch):
    import talos.browser as B

    class PW:
        def start(self):
            return self

        def stop(self):
            pass
    monkeypatch.setattr(B, "sync_playwright", lambda: PW())
    monkeypatch.setattr(J, "poner_driver_en_job", lambda *a, **k: pytest.fail("no debía crear un job"))
    b = TalosBrowser(Config()).start()
    assert b._job is None
    b.stop()


def test_job_se_cierra_al_parar_el_driver_propio_y_el_compartido(monkeypatch):
    import talos.browser as B
    cerrados = []

    class PW:
        def start(self):
            return self

        def stop(self):
            pass
    monkeypatch.setattr(B, "sync_playwright", lambda: PW())
    monkeypatch.setattr(J, "disponible", lambda: True)
    monkeypatch.setattr(J, "pid_driver_nuevo", lambda antes, pw=None: 4242)
    monkeypatch.setattr(J, "poner_driver_en_job", lambda pid, k, m: ("H", pid, k, m))
    monkeypatch.setattr(J, "cerrar_job", lambda h: cerrados.append(h))
    b = TalosBrowser(Config(memory_limit_mb=1500)).start()
    assert b._job == ("H", 4242, True, 1500)
    b.stop()
    assert cerrados == [("H", 4242, True, 1500)] and b._job is None
    shutdown_shared_driver()
    cerrados.clear()
    cfg = Config(kill_on_close=True, reuse_driver=True)
    b1 = TalosBrowser(cfg).start()
    b1.stop()
    TalosBrowser(cfg).start().stop()            # un solo job por driver compartido
    assert cerrados == []
    shutdown_shared_driver()
    assert cerrados == [("H", 4242, True, None)]
    shutdown_shared_driver()
    assert len(cerrados) == 1


def test_fuera_de_windows_no_hace_nada_y_avisa_una_vez(monkeypatch, caplog):
    monkeypatch.setattr(J, "disponible", lambda: False)
    monkeypatch.setattr(J, "_avisado", set())
    with caplog.at_level("WARNING", logger="talos.jobobject"):
        assert J.poner_driver_en_job(123, True, None) is None
        assert J.poner_driver_en_job(123, True, 100) is None
    assert len([r for r in caplog.records if r.name == "talos.jobobject"]) == 1
    assert J.poner_driver_en_job(123, False, None) is None      # sin pedirlo, ni avisa


def test_fallo_de_asignacion_degrada_con_un_aviso(monkeypatch, caplog):
    monkeypatch.setattr(J, "disponible", lambda: True)
    monkeypatch.setattr(J, "_es_windows", lambda: True)         # la ruta del Job Object, también en Linux
    monkeypatch.setattr(J, "_avisado", set())
    monkeypatch.setattr(J, "crear_job", lambda k, m: "H")
    monkeypatch.setattr(J, "cerrar_job", lambda h: None)

    def falla(h, pid):
        raise OSError(5, "acceso denegado")
    monkeypatch.setattr(J, "_asignar", falla)
    with caplog.at_level("WARNING", logger="talos.jobobject"):
        assert J.poner_driver_en_job(1, True, None) is None
        assert J.poner_driver_en_job(1, True, None) is None
    assert len(caplog.records) == 1


# ---- Chromium real ---------------------------------------------------------------------------------------------
def _sandbox_posible() -> bool:
    """Linux: ¿un proceso de aquí puede crear un espacio de usuarios y hacer ``chroot`` dentro (lo que pide el sandbox
    de Chromium)? Se prueba en un hijo, porque ``unshare`` cambia al proceso. El perfil seccomp por defecto de Docker
    lo niega sin ``CAP_SYS_ADMIN``; ``examples/docker/seccomp-chromium.json`` lo deja (docs/GUIA.md, «Sandbox de Chromium»)."""
    codigo = ("import ctypes, os; l = ctypes.CDLL(None, use_errno=True); "
              "assert l.unshare(0x10000000) == 0, ctypes.get_errno(); os.chroot('/')")      # CLONE_NEWUSER
    return subprocess.run([sys.executable, "-c", codigo], capture_output=True, timeout=30).returncode == 0


def _ns_usuario(pid: int) -> "str | None":
    try:
        return str(Path(f"/proc/{pid}/ns/user").readlink())
    except OSError:
        return None


@real
@pytest.mark.parametrize("sandbox", [False, True])
def test_chromium_sandbox_en_el_cmdline_de_los_procesos(tmp_path, sandbox):
    if sandbox and sys.platform == "linux" and not _sandbox_posible():
        pytest.skip("aquí no se puede crear un espacio de usuarios con chroot (p. ej. Docker con su seccomp por "
                    "defecto): el sandbox de Chromium no arranca (docs/GUIA.md, «Sandbox de Chromium»)")
    cfg = _cfg(tmp_path, chromium_sandbox=sandbox)
    marca = str(profile_path(cfg.storage_dir, "sbx"))
    with TalosBrowser(cfg) as b:
        with b.context("sbx") as ctx:
            ctx.new_page().goto("about:blank")
            procs = _procesos_de(marca)
            assert procs, "no se halló el Chromium de la prueba por su user-data-dir"
            hay = [("--no-sandbox" in (p.info["cmdline"] or [])) for p in procs]
            assert (not any(hay)) if sandbox else any(hay)
            if sys.platform == "linux":
                # El sandbox de verdad: los hijos de Chromium (zygote, renderers) corren en otro espacio de usuarios.
                propio = _ns_usuario(os.getpid())
                hijos = {h.pid for p in procs for h in p.children(recursive=True)}
                otros = {pid for pid in hijos if _ns_usuario(pid) not in (None, propio)}
                assert bool(otros) is sandbox, (propio, {pid: _ns_usuario(pid) for pid in hijos})


@real
def test_headless_old_lanza_chrome_headless_shell(tmp_path):
    cfg = _cfg(tmp_path, headless=Headless.OLD)
    marca = str(profile_path(cfg.storage_dir, "shell"))
    with TalosBrowser(cfg) as b:
        with b.context("shell") as ctx:
            ctx.new_page().goto("about:blank")
            exes = {Path(p.exe()).name.lower() for p in _procesos_de(marca)}
    assert exes == {"chrome-headless-shell.exe"} or exes == {"headless_shell"} or all("headless" in e for e in exes)


@real
def test_low_end_device_mode_en_cmdline_y_device_memory(tmp_path):
    vistos = {}
    with _servidor() as url:
        for flag in (False, True):
            cfg = _cfg(tmp_path / str(flag), low_end_device_mode=flag)
            marca = str(profile_path(cfg.storage_dir, "le"))
            with TalosBrowser(cfg) as b:
                with b.context("le") as ctx:
                    pg = ctx.new_page()
                    pg.goto(url)
                    vistos[flag] = pg.evaluate("navigator.deviceMemory")
                    cmd = " ".join(" ".join(p.info["cmdline"] or []) for p in _procesos_de(marca))
                    assert ("--enable-low-end-device-mode" in cmd) is flag
    print("deviceMemory sin/con flag:", vistos)
    assert vistos[False] is not None and vistos[True] is not None
    assert vistos[True] <= vistos[False]


# ---- Job Object (Windows) ----------------------------------------------------------------------------------------
def _en_job(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
    assert h
    try:
        r = wintypes.BOOL()
        assert k.IsProcessInJob(h, None, ctypes.byref(r))
        return bool(r.value)
    finally:
        k.CloseHandle(h)


@real
@solo_windows
def test_job_cubre_driver_y_chromium_y_un_subproceso_matado_no_deja_chromium(tmp_path):
    storage = tmp_path / "pf"
    listo = tmp_path / "listo.json"
    marca = str(profile_path(storage, "hijo"))
    p = subprocess.Popen([sys.executable, str(_HIJO), str(storage), str(listo), "1"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    mios = []
    try:
        for _ in range(240):
            if listo.exists() or p.poll() is not None:
                break
            time.sleep(0.25)
        assert listo.exists(), "el hijo no llegó a abrir Chromium"
        # en un venv ``sys.executable`` es un lanzador: el python real es el pid que el hijo escribió
        hijo = psutil.Process(json.loads(listo.read_text(encoding="utf-8"))["pid"])
        mios = _procesos_de(marca)
        assert mios
        nodes = [c for c in hijo.children() if c.name().lower().startswith("node")]
        assert len(nodes) == 1 and _en_job(nodes[0].pid)       # el driver está en un job
        assert all(_en_job(c.pid) for c in mios[:3])           # y Chromium lo heredó
        hijo.kill()                                            # TerminateProcess: nada de cierre ordenado
        for _ in range(40):
            if not [c for c in _procesos_de(marca) if c.is_running()]:
                break
            time.sleep(0.25)
        quedan = [c.pid for c in _procesos_de(marca)]
        assert quedan == [], f"quedaron procesos de Chromium vivos: {quedan}"
    finally:
        for c in _procesos_de(marca):                          # solo los de esta prueba (su user-data-dir)
            with contextlib.suppress(Exception):
                c.kill()
        with contextlib.suppress(Exception):
            p.kill()
        p.wait(10)


@real
@solo_windows
def test_sin_kill_on_close_el_driver_no_esta_en_job_propio(tmp_path):
    """Control: con el flag apagado Talos no crea ningún job (``_job`` None)."""
    with TalosBrowser(_cfg(tmp_path)) as b:
        assert b._job is None


@real
@solo_windows
def test_memory_limit_una_reserva_enorme_falla_y_el_navegador_sigue_vivo(tmp_path):
    cfg = _cfg(tmp_path, memory_limit_mb=3000)
    with TalosBrowser(cfg) as b:
        assert b._job
        with b.context("mem") as ctx:
            pg = ctx.new_page()
            pg.goto("about:blank")
            fallo = None
            for i in range(60):
                try:
                    pg.evaluate("()=>{(window.hog=window.hog||[]).push(new Uint8Array(100*1024*1024).fill(1));}")
                except Exception as exc:  # noqa: BLE001
                    fallo = (i, type(exc).__name__)
                    break
            assert fallo is not None, "la reserva de 6 GB no fue frenada por el tope del job"
            pg.evaluate("()=>{window.hog=null}")
            # el navegador y el contexto siguen vivos y respondiendo
            assert pg.evaluate("1+1") == 2


@real
@solo_windows
def test_memory_limit_alto_no_estorba(tmp_path):
    cfg = _cfg(tmp_path, memory_limit_mb=16000)
    with _servidor() as url:
        with TalosBrowser(cfg) as b:
            with b.context("memok") as ctx:
                pg = ctx.new_page()
                pg.goto(url)
                assert pg.inner_text("body") == "ok"


def test_pid_del_driver_prefiere_el_del_transporte_aunque_otro_hilo_arranque_a_la_vez(monkeypatch):
    """Otro hilo arranca un driver SIN job en la misma ventana: la foto de ``antes`` ve dos ``node`` nuevos (o uno
    ajeno). El pid del transporte, si es un hijo ``node``, decide; sin él y con dos candidatos no se adivina."""
    monkeypatch.setattr(J, "_nodes_hijos", lambda: {100, 200})
    monkeypatch.setattr(J, "_pid_privado", lambda pw: 200)
    assert J.pid_driver_nuevo(set(), pw=object()) == 200
    assert J.pid_driver_nuevo({100}, pw=object()) == 200
    monkeypatch.setattr(J, "_pid_privado", lambda pw: None)
    assert J.pid_driver_nuevo(set(), pw=object()) is None          # dos candidatos: no concluyente
    assert J.pid_driver_nuevo({100}, pw=object()) == 200            # uno solo nuevo
    monkeypatch.setattr(J, "_pid_privado", lambda pw: 999)          # el del transporte no es un hijo node: se ignora
    assert J.pid_driver_nuevo({100}, pw=object()) == 200
