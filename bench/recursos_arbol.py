"""Arbol de procesos en Windows: huerfanos con y sin Job Object (kill-on-close) y tope de memoria del job.

    python bench/recursos_arbol.py huerfanos     # mata al supervisor / al driver y cuenta sobrevivientes
    python bench/recursos_arbol.py tope          # tope de commit del job: que muere y que sobrevive

El "supervisor" es un proceso python que lanza Chromium con Playwright (como lo hace Talos); el que prueba lo mata
con TerminateProcess (psutil.kill), que es lo que pasa en un crash duro o un taskkill /f. Solo Windows.
"""
from __future__ import annotations

import ctypes
import json
import shutil
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JobObjectExtendedLimitInformation = 9


class _BASIC(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _IO(ctypes.Structure):
    _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]


class _EXT(ctypes.Structure):
    _fields_ = [("Basic", _BASIC), ("Io", _IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


def crear_job(kill_on_close=True, tope_commit_mb: int | None = None):
    """Crea un Job Object y mete en el a ESTE proceso (sus hijos lo heredan). Devuelve el handle (no cerrarlo)."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    h = k.CreateJobObjectW(None, None)
    info = _EXT()
    if kill_on_close:
        info.Basic.LimitFlags |= JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if tope_commit_mb:
        info.Basic.LimitFlags |= JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = tope_commit_mb * 1048576
    if not k.SetInformationJobObject(h, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)):
        raise OSError(ctypes.get_last_error(), "SetInformationJobObject")
    if not k.AssignProcessToJobObject(h, k.GetCurrentProcess()):
        raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")
    return h


def supervisor(job: str, tmp: str, salida: str, tope: str):
    """Hijo: opcionalmente se mete en un job, lanza Chromium (modo NEW de Talos) y se queda esperando."""
    from playwright.sync_api import sync_playwright
    from talos.config import Config, Headless
    from recursos_lib import servidores
    h = None
    if job == "1":
        h = crear_job(True, int(tope) if tope != "0" else None)
    urls, _ = servidores(("127.0.0.1",))
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(tmp, headless=False,
                                                    args=Config(headless=Headless.NEW).launch_args())
        pg = ctx.pages[0]
        pg.on("crash", lambda *_: print("CRASH_RENDERER", flush=True))
        pg.goto(urls[0], wait_until="load")
        me = psutil.Process()
        node = [p.pid for p in me.children() if p.name().lower().startswith("node")]
        Path(salida).write_text(json.dumps({"sup": me.pid, "node": node}), encoding="utf-8")
        if tope != "0":                                   # prueba de tope: pedir mucha memoria al renderer
            for i in range(40):
                try:
                    pg.evaluate("()=>{(window.hog=window.hog||[]).push(new Uint8Array(100*1024*1024).fill(1));}")
                except Exception as exc:  # noqa: BLE001
                    print("EVAL_FALLO", i, type(exc).__name__, str(exc)[:80], flush=True)
                    break
            try:
                nuevo = ctx.new_page()
                nuevo.goto(urls[0], wait_until="load", timeout=8000)
                print("PAGINA_NUEVA_OK", flush=True)
            except Exception as exc:  # noqa: BLE001
                print("PAGINA_NUEVA_FALLO", type(exc).__name__, flush=True)
            print("FIN", flush=True)
        time.sleep(600)


def chrome_de(sup_pid: int) -> list[psutil.Process]:
    """Descendientes Chrome del supervisor (se toman ANTES de matar nada: los huerfanos pierden el padre)."""
    try:
        return [c for c in psutil.Process(sup_pid).children(recursive=True)
                if "chrom" in c.name().lower() or "headless" in c.name().lower()]
    except psutil.NoSuchProcess:
        return []


def vivos(procs) -> list[psutil.Process]:
    return [p for p in procs if p.is_running() and p.status() != psutil.STATUS_ZOMBIE]


def limpiar(procs):
    for p in vivos(procs):
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass


def caso(nombre: str, job: str, matar: str) -> dict:
    tmp = tempfile.mkdtemp(prefix="talos_arb_")
    salida = str(Path(tmp + "_pids.json"))
    p = subprocess.Popen([sys.executable, __file__, "sup", job, tmp, salida, "0"], stdout=subprocess.DEVNULL)
    for _ in range(120):
        if Path(salida).exists():
            break
        time.sleep(0.25)
    time.sleep(2)
    info = json.loads(Path(salida).read_text(encoding="utf-8"))
    antes = chrome_de(info["sup"])
    if matar == "supervisor":
        psutil.Process(info["sup"]).kill()
    else:
        for n in info["node"]:
            psutil.Process(n).kill()
    time.sleep(4)
    quedan = vivos(antes)
    r = {"caso": nombre, "chrome_antes": len(antes), "sobreviven_chrome": len(quedan),
         "sup_vivo": psutil.pid_exists(info["sup"])}
    if quedan:
        r["uss_huerfanos_mb"] = round(sum(q.memory_full_info().uss for q in quedan) / 1048576, 1)
    limpiar(antes)
    try:
        psutil.Process(info["sup"]).kill()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(1.5)
    shutil.rmtree(tmp, ignore_errors=True)
    Path(salida).unlink(missing_ok=True)
    return r


def tope(mb: int):
    tmp = tempfile.mkdtemp(prefix="talos_tope_")
    salida = str(Path(tmp + "_pids.json"))
    p = subprocess.Popen([sys.executable, __file__, "sup", "1", tmp, salida, str(mb)], stdout=subprocess.PIPE,
                         text=True)
    t0 = time.time()
    lineas = []
    while time.time() - t0 < 120:
        ln = p.stdout.readline()
        if not ln:
            break
        lineas.append(ln.strip())
        if ln.startswith("FIN"):
            break
    try:
        hijos = chrome_de(json.loads(Path(salida).read_text(encoding="utf-8"))["sup"])
    except Exception:  # noqa: BLE001
        hijos = []
    quedan = len(vivos(hijos))
    limpiar(hijos)
    try:
        p.kill()
    except Exception:  # noqa: BLE001
        pass
    time.sleep(1.5)
    shutil.rmtree(tmp, ignore_errors=True)
    Path(salida).unlink(missing_ok=True)
    return {"tope_mb": mb, "salida": lineas, "procesos_chrome_al_final": quedan}


if __name__ == "__main__":
    if sys.argv[1] == "sup":
        supervisor(*sys.argv[2:6])
    elif sys.argv[1] == "huerfanos":
        for _ in range(int(sys.argv[2]) if len(sys.argv) > 2 else 3):
            for nom, job, matar in (("sin job, mato supervisor", "0", "supervisor"),
                                    ("sin job, mato el driver node", "0", "driver"),
                                    ("CON job kill-on-close, mato supervisor", "1", "supervisor"),
                                    ("CON job, mato el driver node", "1", "driver")):
                print(json.dumps(caso(nom, job, matar), ensure_ascii=False), flush=True)
    elif sys.argv[1] == "tope":
        for mb in (int(a) for a in sys.argv[2:]):
            print(json.dumps(tope(mb), ensure_ascii=False), flush=True)
