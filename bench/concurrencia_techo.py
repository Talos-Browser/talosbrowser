"""Techo de concurrencia sobre las MISMAS identidades: N procesos x M hilos, matar a mitad, lote y latido.

    PY=.venv/Scripts/python.exe   (con PYTHONPATH=<raíz> se usa el talos de este árbol y no uno instalado)
    $PY bench/concurrencia_techo.py host       [--procs 4 --hilos 4 --rondas 6 --reps 3]   # SessionHost, sin Chromium
    $PY bench/concurrencia_techo.py matar      [--reps 3]          # TerminateProcess con un préstamo / un inicio tomado
    $PY bench/concurrencia_techo.py nav        [--via directo|host --modelo driver|persistent --procs 4 --hilos 4]
    $PY bench/concurrencia_techo.py nav-matar  [--modelo driver|persistent --reps 2]   # mata con el perfil tomado
    $PY bench/concurrencia_techo.py lote       [--workers 4 --items 40 --reps 2]       # ParallelBatch driver/persistent
    $PY bench/concurrencia_techo.py lote-matar [--workers 4]       # mata al padre del lote: huérfanos y recuperación
    $PY bench/concurrencia_techo.py latido     [--procs 4 --hilos 2 --dur 20]          # latido con contención

Todo es local: servidores en 127.0.0.1 (puerto libre, ``tests/_login_site.py``: cuenta los inicios, una sesión por
usuario, vence por inactividad), perfiles en un directorio temporal, credenciales sintéticas. Cada proceso hijo es
``python bench/concurrencia_techo.py _hijo <rol> <json>`` y se mata con ``Popen.kill()`` (``TerminateProcess`` en
Windows). La coordinación es por ARCHIVOS (listo/go/salida), no por ``multiprocessing``: un proceso muerto con el
candado interno de una ``Queue`` o un ``Event`` colgaría al resto. Los tiempos son de pared (``time.time``), comunes a
los procesos de la máquina. La CPU del servidor está compartida: comparar razones dentro de una misma tanda.
Resultados: ``bench/resultados_concurrencia/<escenario>.json``.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

AQUI = Path(__file__).resolve().parent
RAIZ = AQUI.parent
sys.path.insert(0, str(RAIZ / "tests"))       # _login_site / _http_ctx (dobles locales de las pruebas)
SALIDA = AQUI / "resultados_concurrencia"
PY = sys.executable


# ---- utilidades de coordinación (archivos) --------------------------------------------------------------------------
def _marcar(p: str, datos: dict | None = None) -> None:
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(datos or {}, f)
    os.replace(tmp, p)


def _esperar(p: str, timeout: float = 300.0) -> bool:
    t0 = time.monotonic()
    while not os.path.exists(p):
        if time.monotonic() - t0 > timeout:
            return False
        time.sleep(0.01)
    return True


def _leer(p: str) -> dict:
    for _ in range(200):                      # Windows: abrir justo durante el os.replace del hijo da PermissionError
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except (PermissionError, json.JSONDecodeError):
            time.sleep(0.05)
    return {"error": "salida ilegible"}


def _lanzar(rol: str, args: dict) -> subprocess.Popen:
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(RAIZ), str(RAIZ / "tests")]))
    return subprocess.Popen([PY, str(Path(__file__).resolve()), "_hijo", rol, json.dumps(args)], cwd=str(RAIZ),
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {}
    s = sorted(xs)
    pct = lambda q: s[min(len(s) - 1, int(round(q * (len(s) - 1))))]  # noqa: E731
    return {"n": len(s), "media": round(statistics.fmean(s), 3), "p50": round(pct(0.5), 3),
            "p95": round(pct(0.95), 3), "max": round(s[-1], 3)}


def _solape_max(intervalos: list[tuple[float, float]]) -> int:
    ev = sorted([(a, 1) for a, _ in intervalos] + [(b, -1) for _, b in intervalos], key=lambda e: (e[0], e[1]))
    cur = best = 0
    for _, d in ev:
        cur += d
        best = max(best, cur)
    return best


def _es_navegador(p) -> bool:
    try:
        n = p.name().lower()
    except Exception:  # noqa: BLE001
        return False
    return n.startswith("chrome") or "headless_shell" in n or n.startswith("node")


def _descendientes(pid: int) -> list:
    import psutil
    try:
        return psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return []


def _nombre(p) -> str:
    try:
        return p.name()
    except Exception:  # noqa: BLE001 — ya murió
        return "?"


def _vivos(procs: list) -> list:
    out = []
    for p in procs:
        try:
            if p.is_running() and p.status() != "zombie":
                out.append(p)
        except Exception:  # noqa: BLE001
            pass
    return out


def _matar(procs: list) -> None:
    for p in procs:
        try:
            p.kill()
        except Exception:  # noqa: BLE001
            pass


def _cfg(storage: str, modelo: str):
    from talos import Config, Headless
    return Config(headless=Headless.NEW, storage_dir=storage, min_delay_ms=0, max_delay_ms=0, browser_model=modelo)


def _login_form(base: str):
    """``login(page)`` con Chromium real sobre el formulario del sitio local (credenciales sintéticas)."""
    def _login(page):
        page.goto(base + "/login")
        page.fill("#u", "demo")
        page.fill("#p", "demo")
        page.click("#entrar")
        page.wait_for_load_state("load")
    return _login


def _host(acc: str, base: str, storage: str, *, nav: bool = False, **kw):
    from _http_ctx import login_http
    from talos.account import SessionHost
    return SessionHost(acc, storage_dir=storage, check_url=base + "/panel", login_when="url:/login",
                       login=kw.pop("login", None) or (_login_form(base) if nav else login_http(base)), **kw)


# ---- roles de los procesos hijos ------------------------------------------------------------------------------------
def rol_host_hilos(a: dict) -> dict:
    """M hilos; cada uno ``rondas`` préstamos alternando las cuentas (contexto HTTP falso, sin Chromium)."""
    from _http_ctx import HttpContext
    hosts = {acc: _host(acc, b, a["storage"], max_concurrent=a["max_conc"], machine_wide=a["machine_wide"],
                        lease_timeout_s=a["timeout"], login_timeout_s=a["timeout"]) for acc, b in a["bases"].items()}
    cuentas = sorted(hosts)
    filas, mu = [], threading.Lock()

    def hilo(h: int) -> None:
        for r in range(a["rondas"]):
            acc = cuentas[(h + r + a["pidx"]) % len(cuentas)]
            t0 = time.time()
            fila = {"acc": acc, "hilo": h, "t0": t0}
            try:
                with hosts[acc].lease(HttpContext()) as ls:
                    t1 = time.time()
                    ls.page.goto(a["bases"][acc] + "/dato")
                    ok = "DATO-42" in ls.page.content()
                    time.sleep(a["hold_s"])
                    t2 = time.time()
                fila.update(espera=t1 - t0, t1=t1, t2=t2, ok=ok, err=None)
            except Exception as exc:  # noqa: BLE001
                fila.update(espera=time.time() - t0, ok=False, err=type(exc).__name__)
            with mu:
                filas.append(fila)
    hs = [threading.Thread(target=hilo, args=(h,)) for h in range(a["hilos"])]
    _marcar(a["ready"])
    _esperar(a["go"])
    for h in hs:
        h.start()
    for h in hs:
        h.join()
    logins = {acc: h.logins for acc, h in hosts.items()}
    for h in hosts.values():
        h.close()
    return {"pid": os.getpid(), "filas": filas, "logins": logins}


def rol_host_retener(a: dict) -> dict:
    """Toma un préstamo (``que=lease``) o el candado de inicio (``que=login``: el login se cuelga) y espera a morir."""
    from _http_ctx import HttpContext
    if a["que"] == "lease":
        host = _host(a["acc"], a["base"], a["storage"], max_concurrent=1, machine_wide=True)
        with host.lease(HttpContext(), timeout_s=60):
            _marcar(a["ready"])
            time.sleep(600)
    else:
        def colgado(page):
            _marcar(a["ready"])
            time.sleep(600)
        host = _host(a["acc"], a["base"], a["storage"], login=colgado, max_concurrent=1, machine_wide=True)
        host.ensure_login(HttpContext(), timeout_s=60)
    return {}


def rol_host_esperar(a: dict) -> dict:
    from _http_ctx import HttpContext
    host = _host(a["acc"], a["base"], a["storage"], max_concurrent=1, machine_wide=True)
    _marcar(a["ready"])
    _esperar(a["go"])
    t0 = time.time()
    try:
        if a["que"] == "lease":
            with host.lease(HttpContext(), timeout_s=60) as ls:
                t1 = time.time()
                ls.page.goto(a["base"] + "/dato")
                ok = "DATO-42" in ls.page.content()
        else:
            ctx = HttpContext()
            host.ensure_login(ctx, timeout_s=60)
            t1 = time.time()
            p = ctx.new_page()
            p.goto(a["base"] + "/dato")
            ok = "DATO-42" in p.content()
        return {"t0": t0, "t1": t1, "ok": ok, "err": None, "logins": host.logins}
    except Exception as exc:  # noqa: BLE001
        return {"t0": t0, "t1": time.time(), "ok": False, "err": type(exc).__name__, "logins": host.logins}


def rol_nav_hilos(a: dict) -> dict:
    """M hilos, cada uno con su TalosBrowser (con ``driver`` comparten el driver del proceso), ``rondas`` contextos
    alternando las 2 identidades: ``via=directo`` con ``identity_wait_s``; ``via=host`` con ``SessionHost.lease``."""
    from talos.browser import TalosBrowser
    cfg = _cfg(a["storage"], a["modelo"])
    ids = sorted(a["bases"])
    hosts = {}
    if a["via"] == "host":
        hosts = {acc: _host(acc, b, a["storage"], nav=True, max_concurrent=1, machine_wide=True,
                            lease_timeout_s=a["wait_s"], login_timeout_s=a["wait_s"], confirm_wait="load")
                 for acc, b in a["bases"].items()}
    filas, mu = [], threading.Lock()
    listos = threading.Barrier(a["hilos"] + 1)

    def hilo(h: int) -> None:
        try:
            b = TalosBrowser(cfg).start()
        except Exception as exc:  # noqa: BLE001
            with mu:
                filas.append({"hilo": h, "ok": False, "err": "start:" + type(exc).__name__})
            listos.wait()
            return
        try:
            listos.wait()
            for r in range(a["rondas"]):
                ident = ids[(h + r + a["pidx"]) % len(ids)]
                base = a["bases"][ident]
                t0 = time.time()
                fila = {"acc": ident, "hilo": h, "t0": t0}
                t1 = None
                try:
                    if a["via"] == "directo":
                        with b.context(ident, identity_wait_s=a["wait_s"]) as ctx:
                            t1 = time.time()
                            p = ctx.new_page()
                            p.goto(base + "/login")
                            ok = "Iniciar sesion" in p.content()
                            time.sleep(a["hold_s"])
                            t2 = time.time()
                    else:
                        with hosts[ident].lease(b) as ls:
                            t1 = time.time()
                            ls.page.goto(base + "/dato")
                            ok = "DATO-42" in ls.page.content()
                            time.sleep(a["hold_s"])
                            t2 = time.time()
                    fila.update(espera=t1 - t0, t1=t1, t2=t2, ok=ok, err=None)
                except Exception as exc:  # noqa: BLE001
                    fila.update(espera=time.time() - t0, ok=False, err=type(exc).__name__,
                                reason=getattr(exc, "reason", None), msg=str(exc)[:150] + " ... " + str(exc)[-900:],
                                fase="abrir" if t1 is None else "usar")
                with mu:
                    filas.append(fila)
        finally:
            b.__exit__(None, None, None)
    hs = [threading.Thread(target=hilo, args=(h,)) for h in range(a["hilos"])]
    for h in hs:
        h.start()
    listos.wait()                     # todos los navegadores arrancados: la espera medida es solo la del perfil
    _marcar(a["ready"])
    _esperar(a["go"])
    for h in hs:
        h.join()
    logins = {acc: h.logins for acc, h in hosts.items()}
    for h in hosts.values():
        h.close()
    return {"pid": os.getpid(), "filas": filas, "logins": logins}


def rol_nav_retener(a: dict) -> dict:
    from talos.browser import TalosBrowser
    b = TalosBrowser(_cfg(a["storage"], a["modelo"])).start()
    with b.context(a["ident"]) as ctx:
        ctx.new_page().goto(a["base"] + "/login")
        _marcar(a["ready"])
        time.sleep(600)
    return {}


def rol_nav_esperar(a: dict) -> dict:
    from talos.browser import TalosBrowser
    b = TalosBrowser(_cfg(a["storage"], a["modelo"])).start()
    try:
        _marcar(a["ready"])
        _esperar(a["go"])
        t0 = time.time()
        try:
            with b.context(a["ident"], identity_wait_s=a["wait_s"]) as ctx:
                t1 = time.time()
                p = ctx.new_page()
                p.goto(a["base"] + "/login")
                ok = "Iniciar sesion" in p.content()
            return {"t0": t0, "t1": t1, "ok": ok, "err": None}
        except Exception as exc:  # noqa: BLE001
            return {"t0": t0, "t1": time.time(), "ok": False, "err": type(exc).__name__,
                    "reason": getattr(exc, "reason", None)}
    finally:
        b.__exit__(None, None, None)


def rol_lote(a: dict) -> dict:
    from talos import Talos
    from talos.concurrent import ParallelBatch
    from talos.recipe import Recipe
    cfg = _cfg(a["storage"], a["modelo"])
    r = Recipe("lectura", start_url=a["base"] + "/login")
    r.goto(url="{start_url}")
    r.add_step("extract")
    r.add_field("titulo", selector="h1")
    _marcar(a["ready"])
    t0 = time.perf_counter()
    out = ParallelBatch(lambda: Talos(config=cfg), max_workers=a["workers"]).run(r, [f"q{i}" for i in
                                                                                       range(a["items"])])
    dt = time.perf_counter() - t0
    ok = sum(1 for x in out if x.ok and (x.data or {}).get("titulo") == "Iniciar sesion")
    if a["modelo"] == "driver":
        from talos import puente
        puente.shutdown_bridge()
    time.sleep(1.0)
    import psutil
    return {"items": a["items"], "ok": ok, "s": round(dt, 2), "items_s": round(a["items"] / dt, 3),
            "errores": sorted(Counter((x.error or "")[:70] for x in out if not x.ok).items())[:4],
            "hijos_vivos_al_final": len(psutil.Process().children(recursive=True))}


def rol_latido(a: dict) -> dict:
    """M hilos piden préstamos durante ``dur`` s con el latido encendido en el proceso (``machine_wide``)."""
    import random
    from _http_ctx import HttpContext
    host = _host("cuenta", a["base"], a["storage"], max_concurrent=2, machine_wide=True, lease_timeout_s=60,
                 login_timeout_s=60, beat_while_busy=bool(a.get("beat_busy")))
    filas, mu = [], threading.Lock()
    dueño = {"desde": None}
    fin = [0.0]
    rnd = random.Random(a["pidx"])

    def vigia() -> None:
        while time.time() < fin[0]:
            lk = host._beat_owner
            if dueño["desde"] is None and lk is not None and lk.held:
                dueño["desde"] = time.time()
            time.sleep(0.02)

    def hilo(h: int) -> None:
        while time.time() < fin[0]:
            t0 = time.time()
            try:
                with host.lease(HttpContext()) as ls:
                    if not a["ocioso"]:
                        ls.page.goto(a["base"] + "/dato")
                    time.sleep(rnd.uniform(*a["hold"]))
                filas.append({"t0": t0, "ok": True, "err": None})
            except Exception as exc:  # noqa: BLE001
                with mu:
                    filas.append({"t0": t0, "ok": False, "err": type(exc).__name__})
            time.sleep(rnd.uniform(*a["pausa"]))
    _marcar(a["ready"])
    _esperar(a["go"])
    fin[0] = time.time() + a["dur"]
    host.start_heartbeat(a["every_s"])
    hs = [threading.Thread(target=hilo, args=(h,)) for h in range(a["hilos"])] + [threading.Thread(target=vigia)]
    for h in hs:
        h.start()
    for h in hs:
        h.join()
    cuentas = dict(host.heartbeat.counts) if host.heartbeat is not None else {}
    logins = host.logins
    host.close()
    return {"pid": os.getpid(), "filas": filas, "latido": cuentas, "logins": logins, "dueño_desde": dueño["desde"]}


ROLES = {"host_hilos": rol_host_hilos, "host_retener": rol_host_retener, "host_esperar": rol_host_esperar,
         "nav_hilos": rol_nav_hilos, "nav_retener": rol_nav_retener, "nav_esperar": rol_nav_esperar,
         "lote": rol_lote, "latido": rol_latido}


def _hijo(rol: str, args: dict) -> None:
    import logging
    logging.disable(logging.WARNING)
    if args.get("justo"):                         # --justo: espera por turno FIFO (opt-in) en perfiles y puestos
        import functools

        from talos.account import SessionHost
        from talos.profilelock import ProfileLock
        ProfileLock.acquire = functools.partialmethod(ProfileLock.acquire, fair=True)
        _init = SessionHost.__init__
        SessionHost.__init__ = lambda self, *a, **kw: _init(self, *a, **{**kw, "fair_wait": True})
    import talos.browser as _B                    # cuenta los lanzamientos que salieron con exitCode=21 (perfil en uso)
    cuenta = {"n": 0}
    _orig = getattr(_B, "_perfil_en_uso", None)
    if _orig is not None:
        def _contar(exc):
            r = _orig(exc)
            cuenta["n"] += int(r)
            return r
        _B._perfil_en_uso = _contar
    res = ROLES[rol](args)
    if isinstance(res, dict):
        res["relanzamientos_21"] = cuenta["n"]
    if args.get("out"):
        _marcar(args["out"], res)


# ---- escenarios (proceso padre) -------------------------------------------------------------------------------------
class _Tanda:
    """Directorio temporal + servidores locales por cuenta; al salir lo borra todo y mata lo que quede vivo."""

    def __init__(self, cuentas=("cuenta_a", "cuenta_b"), **sitio_kw):
        from _login_site import Sitio
        self.sitios = {c: Sitio(**sitio_kw) for c in cuentas}
        self.cuentas = cuentas
        self.procs: list[subprocess.Popen] = []

    def __enter__(self):
        import contextlib

        from _login_site import servir
        self.dir = tempfile.mkdtemp(prefix="talos_conc_")
        self.storage = os.path.join(self.dir, "perfiles")
        self._stack = contextlib.ExitStack()
        self.bases = {c: self._stack.enter_context(servir(s)) for c, s in self.sitios.items()}
        return self

    def f(self, nombre: str) -> str:
        return os.path.join(self.dir, nombre)

    def lanzar(self, rol: str, args: dict) -> subprocess.Popen:
        p = _lanzar(rol, args)
        self.procs.append(p)
        return p

    def __exit__(self, *e):
        import psutil
        for p in self.procs:
            if p.poll() is None:
                _matar(_descendientes(p.pid))
                p.kill()
            try:
                p.wait(10)
            except Exception:  # noqa: BLE001
                pass
        for q in psutil.process_iter(["cmdline"]):     # Chromium que haya quedado con un perfil de esta tanda
            try:
                if any(self.dir in (c or "") for c in (q.info["cmdline"] or [])):
                    q.kill()
            except Exception:  # noqa: BLE001
                pass
        self._stack.close()
        time.sleep(0.5)
        shutil.rmtree(self.dir, ignore_errors=True)
        return False


def _juntar(t: _Tanda, salidas: list[str], timeout: float) -> list[dict]:
    res = []
    for s in salidas:
        res.append(_leer(s) if _esperar(s, timeout) else {"error": "sin salida"})
    for p in t.procs:
        if p.poll() is None:
            p.wait(30)
        if p.returncode not in (0, None):
            err = (p.stderr.read() if p.stderr else "")[-600:]
            res.append({"error_proceso": p.returncode, "stderr": err})
    return res


def _resumen_filas(res: list[dict], hold_s: float, contendientes: float) -> dict:
    filas = [f for r in res for f in r.get("filas", [])]
    esperas = [f["espera"] for f in filas if f.get("err") is None]
    por_acc = {}
    for acc in sorted({f["acc"] for f in filas if "acc" in f}):
        iv = [(f["t1"], f["t2"]) for f in filas if f.get("acc") == acc and "t2" in f]
        por_acc[acc] = {"simultaneos_max": _solape_max(iv)}
    st = _stats(esperas)
    return {"prestamos": len(filas), "ok": sum(1 for f in filas if f.get("ok")),
            "errores": dict(Counter(f["err"] for f in filas if f.get("err"))),
            "espera_s": st, "por_cuenta": por_acc,
            "relanzamientos_21": sum(int(r.get("relanzamientos_21", 0) or 0) for r in res),
            "espera_max_sobre_fifo": (round(st["max"] / (hold_s * contendientes), 2) if st and hold_s else None),
            "fallos_proceso": [r for r in res if "error_proceso" in r or "error" in r],
            "detalle_errores": [{k: f.get(k) for k in ("acc", "hilo", "t0", "fase", "reason", "msg")}
                                for f in filas if f.get("err")][:6]}


def esc_host(o) -> dict:
    tandas = []
    for machine_wide in (True, False):
        for rep in range(o.reps):
            with _Tanda() as t:
                sal = []
                go = t.f("go")
                for i in range(o.procs):
                    rd, out = t.f(f"ready{i}"), t.f(f"out{i}")
                    t.lanzar("host_hilos", dict(storage=t.storage, bases=t.bases, hilos=o.hilos, rondas=o.rondas,
                                                hold_s=o.hold, machine_wide=machine_wide, max_conc=2, timeout=120,
                                                pidx=i, ready=rd, go=go, out=out))
                    sal.append(out)
                for i in range(o.procs):
                    _esperar(t.f(f"ready{i}"), 120)
                t0 = time.time()
                _marcar(go)
                res = _juntar(t, sal, 600)
                dt = time.time() - t0
                # Contendientes por puesto: los hilos se reparten entre 2 cuentas y cada cuenta tiene 2 puestos
                # (machine_wide) o 2 por proceso (sin él): la espera máxima FIFO sería ~ (contendientes - 1) * hold.
                cont = (o.procs * o.hilos / 2) / (2 if machine_wide else 2 * o.procs)
                fila = {"machine_wide": machine_wide, "rep": rep, "s": round(dt, 2),
                        "inicios_sitio": {c: s.inicios for c, s in t.sitios.items()},
                        "logins_procesos": [r.get("logins") for r in res if "logins" in r],
                        **_resumen_filas(res, o.hold, max(1.0, cont - 1))}
                tandas.append(fila)
                print(json.dumps(fila, ensure_ascii=False))
    return {"procs": o.procs, "hilos": o.hilos, "rondas": o.rondas, "hold_s": o.hold, "justo": o.justo,
            "tandas": tandas}


def esc_matar(o) -> dict:
    filas = []
    for que in ("lease", "login"):
        for rep in range(o.reps):
            with _Tanda(cuentas=("cuenta_a",)) as t:
                base = t.bases["cuenta_a"]
                k = t.lanzar("host_retener", dict(storage=t.storage, base=base, acc="cuenta_a", que=que,
                                                  ready=t.f("kready")))
                if not _esperar(t.f("kready"), 60):
                    filas.append({"que": que, "error": "el retenedor no llegó"})
                    continue
                t.lanzar("host_esperar", dict(storage=t.storage, base=base, acc="cuenta_a", que=que,
                                              ready=t.f("wready"), go=t.f("go"), out=t.f("wout")))
                _esperar(t.f("wready"), 60)
                _marcar(t.f("go"))
                time.sleep(1.0)                           # el que espera ya está sondeando
                t_kill = time.time()
                k.kill()                                  # TerminateProcess en Windows
                w = _leer(t.f("wout")) if _esperar(t.f("wout"), 90) else {"err": "sin salida"}
                fila = {"que": que, "rep": rep, "ok": w.get("ok"), "err": w.get("err"),
                        "recupera_s": round(w["t1"] - t_kill, 3) if "t1" in w else None,
                        "inicios_sitio": t.sitios["cuenta_a"].inicios}
                filas.append(fila)
                print(json.dumps(fila, ensure_ascii=False))
    return {"filas": filas}


def esc_nav(o) -> dict:
    tandas = []
    for rep in range(o.reps):
        with _Tanda() as t:
            sal, go = [], t.f("go")
            for i in range(o.procs):
                out = t.f(f"out{i}")
                t.lanzar("nav_hilos", dict(storage=t.storage, bases=t.bases, hilos=o.hilos, rondas=o.rondas,
                                           hold_s=o.hold, modelo=o.modelo, via=o.via, wait_s=600, pidx=i,
                                           ready=t.f(f"ready{i}"), go=go, out=out))
                sal.append(out)
            for i in range(o.procs):
                _esperar(t.f(f"ready{i}"), 300)
            t0 = time.time()
            _marcar(go)
            res = _juntar(t, sal, 1800)
            dt = time.time() - t0
            filas = [f for r in res for f in r.get("filas", [])]
            dur = [f["t2"] - f["t1"] for f in filas if "t2" in f]
            uso = statistics.fmean(dur) if dur else 0.0       # tiempo que un contexto tiene el perfil
            cont = o.procs * o.hilos / 2                      # contendientes por identidad (1 perfil cada una)
            fila = {"via": o.via, "modelo": o.modelo, "rep": rep, "s": round(dt, 2),
                    "inicios_sitio": {c: s.inicios for c, s in t.sitios.items()},
                    "uso_perfil_s": _stats(dur), **_resumen_filas(res, uso, max(1.0, cont - 1))}
            tandas.append(fila)
            print(json.dumps(fila, ensure_ascii=False))
    return {"procs": o.procs, "hilos": o.hilos, "rondas": o.rondas, "hold_s": o.hold, "justo": o.justo,
            "modelo": o.modelo, "via": o.via, "tandas": tandas}


def esc_nav_matar(o) -> dict:
    import psutil
    filas = []
    for rep in range(o.reps):
        with _Tanda(cuentas=("cuenta_a",)) as t:
            base = t.bases["cuenta_a"]
            k = t.lanzar("nav_retener", dict(storage=t.storage, base=base, ident="idA", modelo=o.modelo,
                                             ready=t.f("kready")))
            if not _esperar(t.f("kready"), 120):
                filas.append({"error": "el retenedor no llegó"})
                continue
            wp = t.lanzar("nav_esperar", dict(storage=t.storage, base=base, ident="idA", modelo=o.modelo, wait_s=60,
                                         ready=t.f("wready"), go=t.f("go"), out=t.f("wout")))
            _esperar(t.f("wready"), 120)
            _marcar(t.f("go"))
            time.sleep(1.5)
            arbol = _descendientes(k.pid)
            nombres_arbol = dict(Counter(_nombre(p) for p in arbol))
            t_kill = time.time()
            k.kill()
            muertos_en = None
            while time.time() - t_kill < 20:
                if not _vivos(arbol):
                    muertos_en = round(time.time() - t_kill, 2)
                    break
                time.sleep(0.1)
            quedan = _vivos(arbol)
            nombres = Counter(_nombre(p) for p in quedan)
            w = _leer(t.f("wout")) if _esperar(t.f("wout"), 120) else {"err": "sin salida"}
            if w.get("err") == "sin salida":           # diagnóstico: lo último que escribió el que esperaba
                wp.kill()
                try:
                    w["stderr"] = (wp.communicate(timeout=20)[1] or "")[-1500:]
                except Exception as exc:  # noqa: BLE001
                    w["stderr"] = f"sin stderr ({type(exc).__name__})"
            fila = {"modelo": o.modelo, "stderr": w.get("stderr"), "rep": rep, "arbol": nombres_arbol,
                    "arbol_muerto_en_s": muertos_en, "huerfanos_a_20s": dict(nombres), "ok": w.get("ok"),
                    "err": w.get("err"), "reason": w.get("reason"),
                    "recupera_s": round(w["t1"] - t_kill, 3) if "t1" in w else None}
            _matar(quedan)
            filas.append(fila)
            print(json.dumps(fila, ensure_ascii=False))
    del psutil
    return {"filas": filas}


def _vigilar_arbol(pid: int, parar: threading.Event, vistos: dict) -> None:
    while not parar.is_set():
        for p in _descendientes(pid):
            try:
                vistos[(p.pid, p.create_time())] = p
            except Exception:  # noqa: BLE001
                pass
        parar.wait(0.5)


def esc_lote(o) -> dict:
    filas = []
    for rep in range(o.reps):
        for modelo in ("persistent", "driver"):
            with _Tanda(cuentas=("cuenta_a",)) as t:
                p = t.lanzar("lote", dict(storage=t.storage, base=t.bases["cuenta_a"], modelo=modelo,
                                          workers=o.workers, items=o.items, ready=t.f("ready"), out=t.f("out")))
                vistos: dict = {}
                parar = threading.Event()
                hv = threading.Thread(target=_vigilar_arbol, args=(p.pid, parar, vistos), daemon=True)
                hv.start()
                r = _juntar(t, [t.f("out")], 1200)[0]
                parar.set()
                hv.join()
                time.sleep(2.0)
                quedan = [q for q in _vivos(list(vistos.values())) if _es_navegador(q)]
                fila = {"modelo": modelo, "rep": rep, **r, "procesos_vistos": len(vistos),
                        "huerfanos_tras_salir": len(quedan)}
                _matar(quedan)
                filas.append(fila)
                print(json.dumps(fila, ensure_ascii=False))
    return {"workers": o.workers, "items": o.items, "filas": filas}


def esc_lote_matar(o) -> dict:
    filas = []
    for modelo in ("persistent", "driver"):
        with _Tanda(cuentas=("cuenta_a",)) as t:
            p = t.lanzar("lote", dict(storage=t.storage, base=t.bases["cuenta_a"], modelo=modelo,
                                      workers=o.workers, items=400, ready=t.f("ready"), out=t.f("out")))
            t0 = time.time()
            arbol: list = []
            while time.time() - t0 < 180:                 # matar cuando están los N Chromium del lote
                arbol = _descendientes(p.pid)
                if sum(1 for q in arbol if _nombre(q).lower().startswith("chrome")) >= o.workers * 2:
                    break
                time.sleep(0.5)
            time.sleep(2.0)
            arbol = _descendientes(p.pid)
            nombres_arbol = dict(Counter(_nombre(q) for q in arbol))
            t_kill = time.time()
            p.kill()
            muertos_en = None
            while time.time() - t_kill < 30:
                if not _vivos(arbol):
                    muertos_en = round(time.time() - t_kill, 2)
                    break
                time.sleep(0.2)
            quedan = _vivos(arbol)
            fila = {"modelo": modelo, "arbol": nombres_arbol, "arbol_muerto_en_s": muertos_en,
                    "huerfanos_a_30s": dict(Counter(_nombre(q) for q in quedan))}
            _matar(quedan)
            time.sleep(1.0)
            # ¿El siguiente lote sobre los MISMOS perfiles se recupera? (candados de Chromium rancios, clones a medias)
            p2 = t.lanzar("lote", dict(storage=t.storage, base=t.bases["cuenta_a"], modelo=modelo,
                                       workers=o.workers, items=o.workers * 4, ready=t.f("ready2"), out=t.f("out2")))
            r2 = _leer(t.f("out2")) if _esperar(t.f("out2"), 600) else {"error": "sin salida"}
            p2.wait(60)
            fila["siguiente_lote"] = {k: r2.get(k) for k in ("items", "ok", "items_s", "errores")}
            filas.append(fila)
            print(json.dumps(fila, ensure_ascii=False))
    return {"workers": o.workers, "filas": filas}


def esc_latido(o) -> dict:
    filas = []
    variantes = [("activo", False, (0.2, 0.6), (0.0, 0.8)), ("ocioso", True, (2.5, 2.5), (0.0, 0.0))]
    for nombre, ocioso, hold, pausa in variantes:
        for matar in (False, True):
            with _Tanda(cuentas=("cuenta",), inactividad_s=1.5) as t:
                base = t.bases["cuenta"]
                sal, go = [], t.f("go")
                for i in range(o.procs):
                    out = t.f(f"out{i}")
                    t.lanzar("latido", dict(storage=t.storage, base=base, hilos=o.hilos, dur=o.dur, hold=hold,
                                            beat_busy=o.beat_busy,
                                            pausa=pausa, ocioso=ocioso, every_s=0.4, pidx=i,
                                            ready=t.f(f"ready{i}"), go=go, out=out))
                    sal.append(out)
                for i in range(o.procs):
                    _esperar(t.f(f"ready{i}"), 120)
                _marcar(go)
                t_kill = None
                if matar:
                    time.sleep(o.dur / 2)
                    t_kill = time.time()
                    t.procs[0].kill()
                    sal = sal[1:]
                res = [_leer(s) if _esperar(s, o.dur + 120) else {"error": "sin salida"} for s in sal]
                for p in t.procs:
                    p.wait(60)
                lat = Counter()
                for r in res:
                    lat.update(r.get("latido", {}))
                relevo = None
                if t_kill is not None:
                    tras = [r["dueño_desde"] for r in res if r.get("dueño_desde") and r["dueño_desde"] > t_kill]
                    relevo = round(min(tras) - t_kill, 3) if tras else None
                f2 = [f for r in res for f in r.get("filas", [])]
                fila = {"variante": nombre, "matar_un_proceso": matar, "inicios_sitio": t.sitios["cuenta"].inicios,
                        "prestamos": len(f2), "errores": dict(Counter(f["err"] for f in f2 if f["err"])),
                        "latido": dict(lat), "relevo_del_latido_s": relevo}
                filas.append(fila)
                print(json.dumps(fila, ensure_ascii=False))
    return {"procs": o.procs, "hilos": o.hilos, "dur_s": o.dur, "inactividad_s": 1.5, "every_s": 0.4,
            "beat_while_busy": o.beat_busy,
            "filas": filas}


ESCENARIOS = {"host": esc_host, "matar": esc_matar, "nav": esc_nav, "nav-matar": esc_nav_matar, "lote": esc_lote,
              "lote-matar": esc_lote_matar, "latido": esc_latido}


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "_hijo":
        _hijo(sys.argv[2], json.loads(sys.argv[3]))
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("escenario", choices=sorted(ESCENARIOS))
    ap.add_argument("--procs", type=int, default=4)
    ap.add_argument("--hilos", type=int, default=4)
    ap.add_argument("--rondas", type=int, default=6)
    ap.add_argument("--hold", type=float, default=0.2)
    ap.add_argument("--reps", type=int, default=2)
    ap.add_argument("--via", choices=("directo", "host"), default="directo")
    ap.add_argument("--modelo", choices=("driver", "persistent"), default="driver")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--items", type=int, default=40)
    ap.add_argument("--dur", type=float, default=20.0)
    ap.add_argument("--etiqueta", default="")
    ap.add_argument("--beat-busy", dest="beat_busy", action="store_true",
                    help="latido: SessionHost(beat_while_busy=True)")
    ap.add_argument("--justo", action="store_true", help="espera por turno FIFO (fair=True / fair_wait=True)")
    o = ap.parse_args()
    _lanzar_orig = globals()["_lanzar"]
    globals()["_lanzar"] = lambda rol, args: _lanzar_orig(rol, {**args, "justo": o.justo})
    import talos
    print(f"talos desde {talos.__file__}", file=sys.stderr)
    res = ESCENARIOS[o.escenario](o)
    res["fecha"] = time.strftime("%Y-%m-%d %H:%M")
    SALIDA.mkdir(exist_ok=True)
    nombre = o.escenario + (f"_{o.etiqueta}" if o.etiqueta else "")
    (SALIDA / f"{nombre}.json").write_bytes(json.dumps(res, ensure_ascii=False, indent=1).encode("utf-8"))


if __name__ == "__main__":
    main()
