"""Vigía POSIX de ``kill_on_close`` / ``memory_limit_mb`` (``talos/_vigia.py``) y búsqueda del driver sin psutil.

Los árboles son sintéticos (procesos ``python`` que duermen); la prueba con Chromium real vive en
``docs/DISENO.md`` (medición en Linux). Solo Linux: leen ``/proc``.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from talos import jobobject as J

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="usa /proc")
_RAIZ_REPO = str(Path(__file__).resolve().parent.parent)

# La «raíz» hace de driver: lanza un hijo y un nieto en OTRA sesión (como Chromium, que se desprende) y duerme.
_RAIZ = r"""
import subprocess, sys, time
dormir = [sys.executable, "-c", "import time; time.sleep(120)"]
hijo = subprocess.Popen(dormir)
nieto = subprocess.Popen(dormir, start_new_session=True)
print(hijo.pid, nieto.pid, flush=True)
time.sleep(120)
"""

# El «padre» hace de Python con Talos: arranca la raíz, le pone el vigía y avisa los pids.
_PADRE = r"""
import json, subprocess, sys, time
from talos import jobobject as J
raiz = subprocess.Popen([sys.executable, "-c", sys.argv[1]], stdout=subprocess.PIPE, text=True)
hijo, nieto = map(int, raiz.stdout.readline().split())
v = J._lanzar_vigia(raiz.pid, None)
assert v is not None
print(json.dumps([raiz.pid, hijo, nieto, v.proc.pid]), flush=True)
time.sleep(120)
"""


def _vivo(pid: int) -> bool:
    """Vivo y no zombi (un zombi sin padre que lo recoja ya no ejecuta nada)."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            return f.read().decode("utf-8", "replace").rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return False


def _esperar(cond, plazo=10.0):
    t = time.monotonic()
    while time.monotonic() - t < plazo:
        if cond():
            return True
        time.sleep(0.05)
    return cond()


def _entorno():
    env = dict(os.environ)
    env["PYTHONPATH"] = _RAIZ_REPO + os.pathsep + env.get("PYTHONPATH", "")
    return env


@linux
def test_si_python_muere_con_sigkill_el_arbol_muere_aunque_este_desprendido():
    padre = subprocess.Popen([sys.executable, "-c", _PADRE, _RAIZ], stdout=subprocess.PIPE, text=True,
                             env=_entorno())
    try:
        raiz, hijo, nieto, vigia = json.loads(padre.stdout.readline())
        assert all(_vivo(p) for p in (raiz, hijo, nieto, vigia))
        padre.send_signal(signal.SIGKILL)
        padre.wait(10)
        assert _esperar(lambda: not any(_vivo(p) for p in (raiz, hijo, nieto, vigia)), 10), \
            "quedó algo vivo del árbol tras matar a Python"
    finally:
        padre.kill()
        padre.wait()


# Igual que ``_PADRE``, pero tras poner el vigía hace ``fork`` (como ``multiprocessing`` con «fork»): el hijo
# hereda el extremo de escritura del pipe y debe soltarlo, o la muerte del padre no llegaría al vigía.
_PADRE_FORK = _PADRE.replace("print(json.dumps([raiz.pid, hijo, nieto, v.proc.pid]), flush=True)", """
import os
f = os.fork()
if f == 0:
    time.sleep(120)
    os._exit(0)
print(json.dumps([raiz.pid, hijo, nieto, v.proc.pid, f]), flush=True)""")


@linux
def test_un_fork_de_python_no_retiene_el_pipe_del_vigia():
    padre = subprocess.Popen([sys.executable, "-c", _PADRE_FORK, _RAIZ], stdout=subprocess.PIPE, text=True,
                             env=_entorno())
    forkeado = None
    try:
        raiz, hijo, nieto, vigia, forkeado = json.loads(padre.stdout.readline())
        assert all(_vivo(p) for p in (raiz, hijo, nieto, vigia, forkeado))
        padre.send_signal(signal.SIGKILL)
        padre.wait(10)
        assert _vivo(forkeado), "el hijo del fork debía seguir vivo (es lo que retendría el pipe)"
        assert _esperar(lambda: not any(_vivo(p) for p in (raiz, hijo, nieto, vigia)), 10),             "el fork de Python retuvo el pipe: el árbol quedó vivo"
    finally:
        padre.kill()
        padre.wait()
        if forkeado:
            try:
                os.kill(forkeado, signal.SIGKILL)
            except OSError:
                pass


def test_fallo_al_lanzar_el_vigia_degrada_con_un_aviso(monkeypatch, caplog):
    monkeypatch.setattr(J, "disponible", lambda: True)
    monkeypatch.setattr(J, "_es_windows", lambda: False)
    monkeypatch.setattr(J, "_avisado", set())

    def falla(*a, **k):
        raise OSError("sin procesos")
    monkeypatch.setattr(J.subprocess, "Popen", falla)
    with caplog.at_level("WARNING", logger="talos.jobobject"):
        assert J.poner_driver_en_job(123, True, None) is None
        assert J.poner_driver_en_job(123, True, 100) is None
    assert len([r for r in caplog.records if r.name == "talos.jobobject"]) == 1


@linux
def test_cerrar_mata_el_arbol_y_es_idempotente():
    raiz = subprocess.Popen([sys.executable, "-c", _RAIZ], stdout=subprocess.PIPE, text=True)
    try:
        hijo, nieto = map(int, raiz.stdout.readline().split())
        v = J.poner_driver_en_job(raiz.pid, True, None)
        assert isinstance(v, J.Vigia)
        time.sleep(0.5)                       # el vigía anota el árbol antes del cierre
        J.cerrar_job(v)
        J.cerrar_job(v)
        assert _esperar(lambda: raiz.poll() is not None and not _vivo(hijo) and not _vivo(nieto), 5)
    finally:
        raiz.kill()
        raiz.wait()


@linux
def test_tope_de_memoria_mata_el_proceso_grande_y_deja_la_raiz():
    codigo = r"""
import subprocess, sys, time
grande = subprocess.Popen([sys.executable, "-c",
    "b = bytearray(400 * 1024 * 1024)\nfor i in range(0, len(b), 4096): b[i] = 1\nimport time; time.sleep(120)"])
print(grande.pid, 0, flush=True)
time.sleep(120)
"""
    raiz = subprocess.Popen([sys.executable, "-c", codigo], stdout=subprocess.PIPE, text=True)
    v = None
    try:
        grande = int(raiz.stdout.readline().split()[0])
        v = J.poner_driver_en_job(raiz.pid, True, 200)
        assert _esperar(lambda: not _vivo(grande), 10), "el proceso que pasó el tope sigue vivo"
        assert _vivo(raiz.pid)
    finally:
        J.cerrar_job(v)
        raiz.kill()
        raiz.wait()


@linux
def test_tope_de_memoria_no_toca_un_arbol_chico():
    raiz = subprocess.Popen([sys.executable, "-c", _RAIZ], stdout=subprocess.PIPE, text=True)
    v = None
    try:
        hijo, nieto = map(int, raiz.stdout.readline().split())
        v = J.poner_driver_en_job(raiz.pid, True, 4000)
        time.sleep(1.0)
        assert _vivo(raiz.pid) and _vivo(hijo) and _vivo(nieto)
    finally:
        J.cerrar_job(v)
        raiz.kill()
        raiz.wait()


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@linux
def test_chromium_real_colgado_y_python_matado_no_deja_huerfanos(tmp_path):
    """Un navegador colgado (SIGSTOP) no ve el EOF de su pipe: sin vigía sobrevive a ``kill -9`` de Python."""
    psutil = pytest.importorskip("psutil")
    if not _chromium_ok():
        pytest.skip("Chromium de Playwright no disponible")
    listo = tmp_path / "listo.json"
    hijo_py = Path(__file__).resolve().parent / "_job_child.py"
    p = subprocess.Popen([sys.executable, str(hijo_py), str(tmp_path / "pf"), str(listo), "1"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_entorno())
    arbol: list[int] = []
    try:
        assert _esperar(lambda: listo.exists() or p.poll() is not None, 60) and listo.exists()
        hijo = psutil.Process(json.loads(listo.read_text(encoding="utf-8"))["pid"])
        time.sleep(1.0)
        arbol = [c.pid for c in hijo.children(recursive=True) if "_vigia" not in " ".join(c.cmdline())]
        assert len(arbol) >= 3
        for pid in arbol:
            os.kill(pid, signal.SIGSTOP)
        os.kill(hijo.pid, signal.SIGKILL)
        assert _esperar(lambda: not any(_vivo(q) for q in arbol), 10), "quedaron procesos del navegador"
    finally:
        for pid in arbol:                      # solo los de esta prueba
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        p.kill()
        p.wait()


@linux
def test_memory_limit_chromium_real_mata_el_renderer_y_el_navegador_sigue(tmp_path):
    pytest.importorskip("psutil")
    if not _chromium_ok():
        pytest.skip("Chromium de Playwright no disponible")
    from talos.browser import TalosBrowser
    from talos.config import Config, Headless
    cfg = Config(storage_dir=tmp_path / "pf", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                 memory_limit_mb=900)
    with TalosBrowser(cfg) as b:
        assert isinstance(b._job, J.Vigia)
        with b.context("mem") as ctx:
            pg = ctx.new_page()
            pg.goto("about:blank")
            cayo = []
            pg.on("crash", lambda _p: cayo.append(1))
            # La página reserva sola (un evaluate EN VUELO contra un renderer matado no vuelve nunca: es de
            # Playwright/Chromium, igual que con el OOM killer), y el test espera el evento «crash».
            pg.evaluate("()=>{window.hog=[];window.t=setInterval(()=>window.hog.push("
                        "new Uint8Array(100*1024*1024).fill(1)),150);}")
            for _ in range(200):
                try:
                    pg.wait_for_timeout(100)
                except Exception as exc:  # noqa: BLE001 — «Page crashed»
                    assert "crash" in str(exc).lower()
                    cayo.append(1)
                if cayo:
                    break
            assert cayo, "el tope de memoria no frenó la reserva"
            p2 = ctx.new_page()                # el navegador sigue vivo
            p2.goto("about:blank")
            assert p2.evaluate("1+1") == 2


@pytest.mark.skipif(sys.platform != "win32", reason="Toolhelp32: solo Windows")
def test_pid_driver_nuevo_sin_psutil_en_windows(tmp_path, monkeypatch):
    """Sin psutil el ``node`` hijo se halla con Toolhelp32 (antes no había Job Object sin psutil)."""
    monkeypatch.setitem(sys.modules, "psutil", None)
    falso = tmp_path / "node.exe"
    shutil.copy2(Path(sys.base_prefix) / "python.exe", falso)
    for dll in Path(sys.base_prefix).glob("*.dll"):      # el Python de uv no deja pythonXY.dll en System32
        shutil.copy2(dll, tmp_path / dll.name)
    antes = J.instantanea_drivers()
    p = subprocess.Popen([str(falso), "-c", "import time; time.sleep(30)"],
                         env={**os.environ, "PYTHONHOME": sys.base_prefix})
    try:
        fin = time.monotonic() + 15            # con la CPU al 100 % el hijo tardó más de 0,5 s en aparecer (py311)
        hallado = None
        while hallado is None and time.monotonic() < fin:
            time.sleep(0.2)
            hallado = J.pid_driver_nuevo(antes)
        assert hallado == p.pid
    finally:
        p.kill()
        p.wait()


@linux
@pytest.mark.parametrize("con_psutil", [True, False])
def test_driver_con_comm_renombrado_se_halla_por_argv0(con_psutil, monkeypatch):
    """El ``node`` del driver de Playwright renombra su ``comm`` en Linux (medido): se identifica por ``argv[0]``."""
    if not con_psutil:
        monkeypatch.setitem(sys.modules, "psutil", None)
    else:
        pytest.importorskip("psutil")
    antes = J.instantanea_drivers()
    p = subprocess.Popen(["bash", "-c", "exec -a /opt/x/node sleep 30"])      # argv[0]=node, comm=sleep
    try:
        assert _esperar(lambda: open(f"/proc/{p.pid}/comm").read().strip() == "sleep", 5)
        assert J.pid_driver_nuevo(antes) == p.pid
    finally:
        p.kill()
        p.wait()


@linux
def test_pid_driver_nuevo_sin_psutil(tmp_path, monkeypatch):
    """Sin psutil el descubrimiento del ``node`` hijo sigue funcionando (vía ``/proc``)."""
    monkeypatch.setitem(sys.modules, "psutil", None)       # ``import psutil`` falla
    falso = tmp_path / "node"
    os.symlink(shutil.which("sleep") or "/bin/sleep", falso)
    antes = J.instantanea_drivers()
    p = subprocess.Popen([str(falso), "30"])
    try:
        assert J.pid_driver_nuevo(antes) == p.pid
        assert p.pid not in antes
    finally:
        p.kill()
        p.wait()
