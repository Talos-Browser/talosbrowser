"""Mide RAM del arbol del navegador (USS por proceso con psutil + commit global del SO) para las hipotesis de
``docs/DISENO.md``. NO toca el codigo de talos/ (usa solo ``Config.launch_args``).

    python bench/recursos_medir.py binario [--reps 5]     # headless-shell vs new vs invisible vs headed
    python bench/recursos_medir.py modelo  [--reps 5]     # N perfiles persistentes vs 1 Chromium con N contextos
    python bench/recursos_medir.py flags   [--reps 5]     # una flag de Chromium a la vez sobre la base de Talos

Servidores solo en 127.0.0.x con puerto libre; navegadores en perfiles temporales que se borran al final.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from recursos_lib import arbol, mediana, servidores, sistema  # noqa: E402
from talos.config import Config, Headless  # noqa: E402

CLAVES = ("chrome_uss", "chrome_priv", "node_uss", "commit_mb", "n_proc", "hilos", "handles")


def _args(modo: str, extra=()) -> list[str]:
    """Los argumentos de lanzamiento EXACTOS de Talos para ese modo (+ extra)."""
    return Config(headless=Headless(modo)).launch_args() + list(extra)


def medir_una(urls, *, modo="new", extra=(), n=1, modelo="persistente", tabs=1, shell=False, espera=3.0,
              pw_headless=None) -> dict:
    """Una repeticion: lanza, carga, espera, mide, cierra. ``shell``: chromium-headless-shell (headless=True).
    ``modelo``: 'persistente' (n launch_persistent_context) o 'compartido' (1 launch + n new_context)."""
    from playwright.sync_api import sync_playwright
    base = sistema()
    tmp = Path(tempfile.mkdtemp(prefix="talos_rec_"))
    marca = str(tmp)
    ctxs, brs = [], []
    t0 = time.perf_counter()
    with sync_playwright() as pw:
        try:
            if shell:
                kw = dict(headless=True)
                args = [a for a in _args("new", extra) if not a.startswith("--headless")]
            else:
                kw = dict(headless=bool(pw_headless))
                args = _args(modo, extra)
            if modelo == "persistente":
                for i in range(n):
                    ctxs.append(pw.chromium.launch_persistent_context(str(tmp / f"p{i}"), args=args, **kw))
            else:
                b = pw.chromium.launch(args=args, **kw)
                brs.append(b)
                for i in range(n):
                    ctxs.append(b.new_context())
            t_lanz = time.perf_counter() - t0
            for i, c in enumerate(ctxs):
                for j in range(tabs):
                    pg = c.pages[0] if (j == 0 and c.pages) else c.new_page()
                    pg.goto(urls[(i + j) % len(urls)], wait_until="load")
                    pg.wait_for_function("window.data!==undefined", timeout=15000)
            time.sleep(espera)
            a = arbol(marca=None)            # todo descendiente de este proceso: es lo unico que hay
            s = sistema()
            fila = {"chrome_uss": a["chrome"]["uss"], "chrome_priv": a["chrome"]["priv"], "node_uss": a["node"]["uss"],
                    "commit_mb": s["commit_mb"] - base["commit_mb"], "n_proc": a["chrome"]["n"],
                    "hilos": a["chrome"]["thr"], "handles": a["chrome"]["handles"], "lanz_s": t_lanz,
                    "np_mb": s["kernel_nonpaged_mb"] - base["kernel_nonpaged_mb"],
                    "sys_handles": s["handles"] - base["handles"],
                    "tipos": a["tipos"]}
        finally:
            for c in ctxs:
                try:
                    c.close()
                except Exception:
                    pass
            for b in brs:
                try:
                    b.close()
                except Exception:
                    pass
    time.sleep(1.0)
    resto = [p for p in psutil.Process().children(recursive=True)]
    fila["huerfanos"] = len(resto)
    fin = sistema()
    fila["commit_residual_mb"] = fin["commit_mb"] - base["commit_mb"]
    fila["np_residual_mb"] = fin["kernel_nonpaged_mb"] - base["kernel_nonpaged_mb"]
    fila["handles_residual"] = fin["handles"] - base["handles"]
    shutil.rmtree(tmp, ignore_errors=True)
    return fila


def correr(nombre, reps, **kw):
    urls = kw.pop("urls")
    filas = []
    for _ in range(reps):
        try:
            filas.append(medir_una(urls, **kw))
        except Exception as exc:  # noqa: BLE001
            print(f"  [{nombre}] fallo: {type(exc).__name__}: {str(exc)[:150]}", flush=True)
    if not filas:
        return {"nombre": nombre, "reps": 0}
    med = {k: round(mediana([f[k] for f in filas]), 1) for k in CLAVES}
    med["lanz_s"] = round(mediana([f["lanz_s"] for f in filas]), 2)
    med["commit_residual_mb"] = round(mediana([f["commit_residual_mb"] for f in filas]), 1)
    for k in ("np_mb", "sys_handles", "np_residual_mb", "handles_residual"):
        med[k] = round(mediana([f[k] for f in filas]), 1)
    med["huerfanos_max"] = max(f["huerfanos"] for f in filas)
    med["tipos"] = filas[-1]["tipos"]
    med["uss_min_max"] = [round(min(f["chrome_uss"] for f in filas), 1), round(max(f["chrome_uss"] for f in filas), 1)]
    med.update(nombre=nombre, reps=len(filas))
    print(json.dumps(med, ensure_ascii=False), flush=True)
    return med


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("escenario", choices=["binario", "modelo", "flags", "kernel"])
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--out", default=None)
    o = ap.parse_args()
    urls, cerrar = servidores()
    res = []
    try:
        if o.escenario == "binario":
            vs = [("headless-shell", dict(shell=True)),
                  ("talos NEW (chrome completo --headless=new)", dict(modo="new")),
                  ("talos INVISIBLE (headed fuera de pantalla)", dict(modo="invisible")),
                  ("headed VISIBLE (sin flags de ocultar)", dict(modo="visible"))]
            for nom, kw in vs:
                res.append(correr(nom, o.reps, urls=urls, **kw))
        elif o.escenario == "kernel":      # pool no paginado y handles del SO (memoria que ningun proceso reclama)
            for nom, kw in (("headless-shell", dict(shell=True)), ("talos NEW", dict(modo="new")),
                            ("talos INVISIBLE", dict(modo="invisible"))):
                res.append(correr(f"{nom} N=4 persistente", o.reps, urls=urls, n=4, **kw))
        elif o.escenario == "modelo":
            for n in (1, 4, 8):
                for nom, kw in (("persistente", dict(modelo="persistente")), ("compartido", dict(modelo="compartido"))):
                    res.append(correr(f"{nom} N={n} (NEW)", o.reps, urls=urls, n=n, modo="new", **kw))
            for nom, kw in (("persistente", dict(modelo="persistente")), ("compartido", dict(modelo="compartido"))):
                res.append(correr(f"{nom} N=4 (headless-shell)", o.reps, urls=urls, n=4, shell=True, **kw))
        else:
            F = [("base (Talos NEW)", []),
                 ("--renderer-process-limit=1", ["--renderer-process-limit=1"]),
                 ("--disable-site-isolation-trials + site-per-process off",
                  ["--disable-site-isolation-trials", "--disable-features=IsolateOrigins,site-per-process"]),
                 ("--process-per-site", ["--process-per-site"]),
                 ("--js-flags=--max-old-space-size=64", ["--js-flags=--max-old-space-size=64"]),
                 ("--disk-cache-size=1", ["--disk-cache-size=1", "--media-cache-size=1"]),
                 ("--disable-gpu", ["--disable-gpu"]),
                 ("--disable-gpu --disable-software-rasterizer", ["--disable-gpu", "--disable-software-rasterizer"]),
                 ("--in-process-gpu", ["--in-process-gpu"]),
                 ("--disable-extensions (ya lo pone Playwright)", ["--disable-extensions"]),
                 ("--disable-background-networking --disable-component-update --disable-sync",
                  ["--disable-background-networking", "--disable-component-update", "--disable-sync"]),
                 ("--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication,"
                  "CertificateTransparencyComponentUpdater,InterestFeedContentSuggestions",
                  ["--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication,"
                   "CertificateTransparencyComponentUpdater,InterestFeedContentSuggestions"]),
                 ("--disable-breakpad --disable-crash-reporter", ["--disable-breakpad", "--disable-crash-reporter"]),
                 ("--blink-settings=imagesEnabled=false", ["--blink-settings=imagesEnabled=false"]),
                 ("--enable-low-end-device-mode", ["--enable-low-end-device-mode"]),
                 ("--disable-lcd-text --disable-smooth-scrolling", ["--disable-lcd-text", "--disable-smooth-scrolling"]),
                 ("--disable-features=SpareRendererForSitePerProcess,BackForwardCache,PreloadMediaEngagementData",
                  ["--disable-features=SpareRendererForSitePerProcess,BackForwardCache"]),
                 ("--single-process (NO soportado)", ["--single-process"]),
                 ("COMBO minimo seguro (gpu off+bg off+features off+js 256)",
                  ["--disable-gpu", "--disable-software-rasterizer", "--disable-background-networking",
                   "--disable-component-update", "--disable-sync", "--disable-breakpad", "--no-first-run",
                   "--disable-features=Translate,MediaRouter,OptimizationHints,AutofillServerCommunication,"
                   "SpareRendererForSitePerProcess,BackForwardCache",
                   "--js-flags=--max-old-space-size=256", "--disk-cache-size=1"])]
            for nom, extra in F:
                res.append(correr(nom, o.reps, urls=urls, modo="new", extra=extra, tabs=3))
    finally:
        cerrar()
    if o.out:
        Path(o.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    left = psutil.Process().children(recursive=True)
    print("procesos hijos vivos al terminar:", len(left))


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    main()
