"""Medición del puente async frente al modelo de hoy (un ``sync_playwright`` y un Chromium persistente por hilo).

    python bench/puente_async_medir.py ram         [--reps 5]   # 8 hilos x 8 identidades: USS del árbol + rendimiento
    python bench/puente_async_medir.py latencia    [--reps 3]   # costo de una llamada cruzada (1 y 8 hilos)
    python bench/puente_async_medir.py lote        [--reps 3]   # ParallelBatch real (run_recipe por ítem), 8 workers
    python bench/puente_async_medir.py lote --modelos hoy,driver --reps 2   # Config(browser_model='driver') integrado
    python bench/puente_async_medir.py lote --modelos hoy,driver,shared,shared_c8 --reps 3   # 'shared' integrado
        (shared = Config(browser_model='shared') con su shared_contexts_per_browser por defecto; shared_cN = N)
    python bench/puente_async_medir.py lote --filas 60 ...   # página de 60 filas (~1 pantalla) en vez de 3000
        (la evidencia del runner es una captura de página COMPLETA: con 3000 filas mide 1265 x 54492 px)

Cada repetición corre en un SUBPROCESO nuevo (así el USS de Python es limpio y nada se arrastra) y los modelos se
alternan dentro de cada repetición (la CPU del servidor la cargan otras sesiones: valen las razones de la tanda).
Las dos variantes pasan por el MISMO código de Talos (``TalosBrowser.context``): el puente entra solo cambiando
``talos.browser.sync_playwright`` (``puente_async.instalar()``). Resultados crudos: ``bench/resultados_recursos/``.
"""
from __future__ import annotations

import argparse
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

AQUI = Path(__file__).resolve().parent
sys.path.insert(0, str(AQUI))
from recursos_lib import arbol, servidores  # noqa: E402

N_HILOS = 8
ITEMS_POR_HILO = 15


def _cfg(tmp: Path, **kw):
    from talos import Config, Headless
    return Config(headless=Headless.NEW, storage_dir=tmp, min_delay_ms=0, max_delay_ms=0, **kw)


def _instalar(modelo: str):
    """'hoy' = sin puente; 'puente' = un driver + un Chromium + contextos; 'puente_persistente' = un driver + un
    Chromium persistente por identidad."""
    if modelo.startswith("puente"):
        import os

        import puente_async
        os.environ["PUENTE_MODELO"] = "persistente" if modelo == "puente_persistente" else "compartido"
        puente_async.instalar()
        return puente_async
    return None


def _cerrar(mod) -> None:
    if mod is not None:
        mod.cerrar_global()


def _cfg_modelo(tmp: Path, modelo: str, **kw):
    """Config del modelo integrado en talos: 'driver', 'shared' (defecto de shared_contexts_per_browser) o
    'shared_cN' (N contextos por Chromium). Cualquier otro: el Config de siempre."""
    if modelo == "driver":
        return _cfg(tmp, browser_model="driver", **kw)
    if modelo == "shared":
        return _cfg(tmp, browser_model="shared", **kw)
    if modelo.startswith("shared_c"):
        return _cfg(tmp, browser_model="shared", shared_contexts_per_browser=int(modelo[len("shared_c"):]), **kw)
    return _cfg(tmp, **kw)


def _integrado(modelo: str) -> bool:
    return modelo == "driver" or modelo.startswith("shared")


def _cerrar_integrado(modelo: str, fila: dict) -> None:
    """Stats del puente de talos (lag, lanzamientos, Chromium compartidos) y su cierre."""
    if not _integrado(modelo):
        return
    from talos import puente
    br = puente.bridge_if_running()
    if br is not None:
        fila["lanzamientos"] = br.stats["lanzamientos"]
        fila["lag_max_ms"] = round(br.stats["lag_max_ms"], 1)
        if modelo.startswith("shared"):
            fila["navegadores_compartidos"] = br.stats["navegadores_compartidos"]
    puente.shutdown_bridge()


class _Pico:
    """Pico de USS (Chrome + node) del árbol de ESTE proceso, muestreado desde OTRO proceso: ``psutil`` retiene el
    GIL (medido: ``arbol()`` tarda ~0,6 s con 11 procesos y mete hasta ~190 ms de lag a otro hilo), así que muestrear
    desde dentro sesgaría el rendimiento, y más al puente (un solo loop)."""

    def __enter__(self):
        import os
        self.p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_pico", str(os.getpid())],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.valor = None
        return self

    def __exit__(self, *e):
        out, _ = self.p.communicate("fin\n", timeout=60)
        lineas = [ln for ln in out.splitlines() if ln.startswith("{")]
        d = json.loads(lineas[-1]) if lineas else {}
        self.valor = d.get("pico")
        self.extra = {k: v for k, v in d.items() if k != "pico"}   # media y conteos (el pico solo es ruidoso)
        return False


def _pico(pid: int) -> None:
    raiz = psutil.Process(pid)
    pico = 0.0
    muestras: list = []
    n_chrome = n_node = 0
    fin = threading.Event()
    threading.Thread(target=lambda: (sys.stdin.readline(), fin.set()), daemon=True).start()
    while not fin.is_set():
        a = arbol(raiz)
        pico = max(pico, a["chrome"]["uss"] + a["node"]["uss"])
        muestras.append((a["chrome"]["uss"] + a["node"]["uss"], a["node"]["uss"]))
        n_chrome, n_node = max(n_chrome, a["chrome"]["n"]), max(n_node, a["node"]["n"])
        fin.wait(0.5)
    media = statistics.fmean(m[0] for m in muestras) if muestras else None
    node_media = statistics.fmean(m[1] for m in muestras) if muestras else None
    print(json.dumps({"pico": pico, "media_chrome_node_uss": media, "media_node_uss": node_media,
                      "max_procesos_chrome": n_chrome, "max_procesos_node": n_node, "muestras": len(muestras)}),
          flush=True)


def _item(page, url: str) -> None:
    """Un «ítem» de lectura: navegar, esperar el dato del XHR y extraer con locator + evaluate."""
    page.goto(url, wait_until="load")
    page.wait_for_function("window.data !== undefined", timeout=15000)
    assert page.locator("#h").text_content().startswith("ok")
    assert page.evaluate("document.querySelectorAll('.f').length") == 3000
    page.locator(".f").nth(5).inner_text()


# ---- una repetición de 'ram' (8 hilos x 8 identidades + rendimiento) ------------------------------------------------
def una_ram(modelo: str) -> dict:
    from talos.browser import TalosBrowser
    mod = _instalar(modelo)
    urls, cerrar_srv = servidores()
    tmp = Path(tempfile.mkdtemp(prefix="talos_puente_"))
    cfg = _cfg_modelo(tmp, modelo)                       # 'driver'/'shared*' = talos.puente
    cargados = threading.Barrier(N_HILOS + 1)
    medido = threading.Barrier(N_HILOS + 1)
    terminado = threading.Barrier(N_HILOS + 1)
    errores: list = []
    llamadas0 = {}

    def worker(i: int) -> None:
        try:
            with TalosBrowser(cfg) as nav, nav.context(f"id{i}") as ctx:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                _item(page, urls[i % len(urls)])
                cargados.wait(120)
                medido.wait(120)
                for k in range(ITEMS_POR_HILO):
                    _item(page, urls[(i + k) % len(urls)])
                terminado.wait(300)
        except Exception as exc:  # noqa: BLE001
            errores.append(f"{type(exc).__name__}: {exc}")
            for b in (cargados, medido, terminado):
                b.abort()

    t0 = time.perf_counter()
    hs = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(N_HILOS)]
    for h in hs:
        h.start()
    fila: dict = {"modelo": modelo}
    try:
        cargados.wait(180)
        fila["listo_s"] = time.perf_counter() - t0
        time.sleep(3.0)
        a = arbol()
        me = psutil.Process().memory_full_info()
        fila.update(chrome_uss=a["chrome"]["uss"], chrome_priv=a["chrome"]["priv"], node_uss=a["node"]["uss"],
                    node_n=a["node"]["n"], chrome_n=a["chrome"]["n"], hilos=a["chrome"]["thr"],
                    handles=a["chrome"]["handles"], python_uss=me.uss / 1048576,
                    python_hilos=psutil.Process().num_threads())
        fila["total_uss"] = fila["chrome_uss"] + fila["node_uss"] + fila["python_uss"]
        if mod is not None:
            llamadas0 = dict(mod.puente_global().stats)
            mod.puente_global().stats["lag_max_ms"] = 0.0          # lag solo de la fase de ítems
        with _Pico() as pico:
            t1 = time.perf_counter()
            medido.wait(60)
            terminado.wait(600)
            dt = time.perf_counter() - t1
        fila["items"] = N_HILOS * ITEMS_POR_HILO
        fila["items_s"] = fila["items"] / dt
        fila["pico_chrome_node_uss"] = pico.valor
        if mod is not None:
            st = mod.puente_global().stats
            fila["llamadas_por_item"] = (st["llamadas"] - llamadas0["llamadas"]) / fila["items"]
            fila["lag_max_ms"] = st["lag_max_ms"]
            fila["handlers"] = {"dueno": st["handlers_dueno"], "executor": st["handlers_executor"]}
    except threading.BrokenBarrierError:
        fila["error"] = errores[:3] or ["barrera rota"]
    t2 = time.perf_counter()                                   # cierre = contextos (en cada hilo) + driver(s)
    for h in hs:
        h.join(60)
    fila["cierre_hilos_s"] = time.perf_counter() - t2
    st_cierre = mod.puente_global().stats if mod is not None else None
    _cerrar_integrado(modelo, fila)
    _cerrar(mod)
    fila["cierre_s"] = time.perf_counter() - t2
    if st_cierre is not None:
        fila.update({k: v for k, v in st_cierre.items() if k.startswith("cierre")})
    cerrar_srv()
    time.sleep(1.0)
    fila["huerfanos"] = len(psutil.Process().children(recursive=True))
    shutil.rmtree(tmp, ignore_errors=True)
    if errores:
        fila["errores"] = errores[:3]
    return fila


# ---- una repetición de 'latencia' ------------------------------------------------------------------------------------
def una_latencia(modelo: str) -> dict:
    from talos.browser import TalosBrowser
    mod = _instalar(modelo)
    urls, cerrar_srv = servidores(("127.0.0.1",))
    tmp = Path(tempfile.mkdtemp(prefix="talos_puente_"))
    cfg = _cfg(tmp)
    fila: dict = {"modelo": modelo}

    def us(fn, n):
        t0 = time.perf_counter()
        for _ in range(n):
            fn()
        return (time.perf_counter() - t0) / n * 1e6

    with TalosBrowser(cfg) as nav, nav.context("lat") as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(urls[0])
        page.wait_for_function("window.data !== undefined")
        fila["is_closed_us"] = us(page.is_closed, 2000)            # sync local en la API sync: aquí cruza de hilo
        fila["url_us"] = us(lambda: page.url, 2000)                # propiedad
        fila["locator_us"] = us(lambda: page.locator("#h"), 2000)  # crea objeto, sin protocolo
        fila["evaluate_us"] = us(lambda: page.evaluate("1"), 300)  # ida y vuelta al navegador
        fila["text_content_us"] = us(lambda: page.locator("#h").text_content(), 300)
    # 8 hilos a la vez, cada uno con su identidad: evaluate("1") x 200
    res: list = []
    barrera = threading.Barrier(N_HILOS)

    def w(i):
        with TalosBrowser(cfg) as nav, nav.context(f"lat{i}") as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(urls[0])
            barrera.wait(120)
            res.append(us(lambda: page.evaluate("1"), 200))
            barrera.wait(120)
    hs = [threading.Thread(target=w, args=(i,)) for i in range(N_HILOS)]
    for h in hs:
        h.start()
    for h in hs:
        h.join(300)
    fila["evaluate_8hilos_us"] = statistics.median(res) if res else None
    fila["evaluate_8hilos_llamadas_s"] = (N_HILOS * 1e6 / statistics.median(res)) if res else None
    _cerrar(mod)
    cerrar_srv()
    shutil.rmtree(tmp, ignore_errors=True)
    return fila


# ---- una repetición de 'lote' (ParallelBatch real) -------------------------------------------------------------------
def una_lote(modelo: str) -> dict:
    from talos import Talos
    from talos.concurrent import ParallelBatch
    from talos.recipe import Recipe
    mod = _instalar(modelo)
    urls, cerrar_srv = servidores(("127.0.0.1",))
    tmp = Path(tempfile.mkdtemp(prefix="talos_puente_"))
    if _integrado(modelo):                                   # el modelo integrado en talos (talos.puente)
        cfg = _cfg_modelo(tmp, modelo)
    else:
        cfg = _cfg(tmp, reuse_driver=(modelo == "hoy_reuse"))
    import os
    filas = os.environ.get("TALOS_BENCH_FILAS", "")
    r = Recipe("lectura", start_url=urls[0] + (f"?filas={int(filas)}" if filas else ""))
    r.goto(url="{start_url}")
    r.add_step("extract")
    r.add_field("titulo", selector="#h")
    n = 40
    proc = psutil.Process()
    cpu0 = proc.cpu_times()
    hilos0 = {t.id: t.user_time + t.system_time for t in proc.threads()}
    with _Pico() as pico:
        t0 = time.perf_counter()
        out = ParallelBatch(lambda: Talos(config=cfg), max_workers=N_HILOS).run(r, [f"q{i}" for i in range(n)])
        dt = time.perf_counter() - t0
    cpu1 = proc.cpu_times()
    hilos1 = {t.id: t.user_time + t.system_time for t in proc.threads()}
    ok = sum(1 for x in out if x.ok and (x.data or {}).get("titulo"))
    fila = {"modelo": modelo, "items": n, "ok": ok, "items_s": n / dt, "pico_chrome_node_uss": pico.valor,
            "filas_pagina": int(filas) if filas else 3000,
            "errores": sorted({(x.error or "")[:80] for x in out if not x.ok})[:3], **pico.extra}
    if mod is not None:
        fila["lanzamientos"] = mod.puente_global().stats["lanzamientos"]
        fila["contextos"] = mod.puente_global().stats["contextos"]
    if _integrado(modelo):
        from talos import puente
        br = puente.bridge_if_running()
        if br is not None:
            fila["lag_mayor_100ms"] = br.stats["lag_mayor_100ms"]
            tid = br._thread.native_id               # CPU del hilo del loop durante el lote (cuello de botella si ~ wall)
            fila["loop_cpu_s"] = round(hilos1.get(tid, 0.0) - hilos0.get(tid, 0.0), 2)
    _cerrar_integrado(modelo, fila)
    fila["wall_s"] = round(dt, 2)
    fila["python_cpu_s"] = round((cpu1.user + cpu1.system) - (cpu0.user + cpu0.system), 2)
    fila["hilos_cpu_max_s"] = round(max((hilos1[k] - hilos0.get(k, 0.0) for k in hilos1), default=0.0), 2)
    _cerrar(mod)
    cerrar_srv()
    time.sleep(1.0)
    fila["huerfanos"] = len(psutil.Process().children(recursive=True))
    shutil.rmtree(tmp, ignore_errors=True)
    return fila


_UNA = {"ram": una_ram, "latencia": una_latencia, "lote": una_lote}
_MODELOS = {"ram": ("hoy", "puente_persistente", "puente"), "latencia": ("hoy", "puente"),
            "lote": ("hoy", "hoy_reuse", "puente_persistente", "puente")}


def _subproceso(escenario: str, modelo: str) -> dict:
    import os
    env = dict(os.environ, PYTHONPATH=str(AQUI.parent))      # el talos del árbol de trabajo, no el editable del .venv
    p = subprocess.run([sys.executable, str(Path(__file__).resolve()), "_una", escenario, modelo], capture_output=True,
                       text=True, timeout=1200, cwd=str(AQUI.parent), env=env)
    lineas = [ln for ln in p.stdout.splitlines() if ln.startswith("{")]
    if not lineas:
        return {"modelo": modelo, "error": (p.stderr or p.stdout)[-800:]}
    return json.loads(lineas[-1])


def _med(filas, k):
    xs = [f[k] for f in filas if isinstance(f.get(k), (int, float))]
    return round(statistics.median(xs), 2) if xs else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("escenario", choices=["ram", "latencia", "lote", "_una", "_pico"])
    ap.add_argument("resto", nargs="*")
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--modelos", default="", help="subconjunto separado por comas (p. ej. hoy,driver)")
    ap.add_argument("--filas", type=int, default=0, help="lote: filas de la página (0 = 3000, la de siempre)")
    o = ap.parse_args()
    if o.filas:
        import os
        os.environ["TALOS_BENCH_FILAS"] = str(o.filas)    # lo heredan los subprocesos
    if o.escenario == "_pico":
        _pico(int(o.resto[0]))
        return
    if o.escenario == "_una":
        esc, modelo = o.resto
        import talos
        fila = _UNA[esc](modelo)
        fila["talos"] = str(Path(talos.__file__).parent)
        print(json.dumps(fila, default=str), flush=True)
        return
    modelos = tuple(o.modelos.split(",")) if o.modelos else _MODELOS[o.escenario]
    filas: dict = {m: [] for m in modelos}
    for rep in range(o.reps):
        orden = modelos if rep % 2 == 0 else tuple(reversed(modelos))
        for m in orden:
            f = _subproceso(o.escenario, m)
            filas[m].append(f)
            print(f"rep {rep + 1} {m}: {json.dumps(f, default=str)[:400]}", flush=True)
    claves = sorted({k for fs in filas.values() for f in fs for k, v in f.items() if isinstance(v, (int, float))})
    resumen = {m: {k: _med(fs, k) for k in claves} for m, fs in filas.items()}
    print(json.dumps(resumen, indent=1))
    sufijo = ("_" + "_".join(modelos)) if o.modelos else ""
    sufijo += f"_filas{o.filas}" if o.filas else ""
    salida = AQUI / "resultados_recursos" / f"puente_async_{o.escenario}{sufijo}.json"
    salida.write_text(json.dumps({"reps": o.reps, "resumen": resumen, "crudo": filas}, indent=1, default=str),
                      encoding="utf-8", newline="\n")
    print(f"-> {salida}")


if __name__ == "__main__":
    main()
