"""Memoria del driver node de Playwright segun NODE_OPTIONS (el driver hereda el entorno de Python).

    python bench/recursos_driver.py [--reps 5]

Carga: 1 Chromium (headless-shell), 30 navegaciones, 300 evaluate, 10 content() y 5 capturas full_page.
Reporta USS del driver (final y pico muestreado) y el tiempo de la carga.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))
from recursos_lib import servidores  # noqa: E402

VARIANTES = [("defecto", None),
             ("--max-old-space-size=64", "--max-old-space-size=64"),
             ("old=64 + semi=1 + v8-pool-size=0", "--max-old-space-size=64 --max-semi-space-size=1 --v8-pool-size=0"),
             ("--jitless (+old=64)", "--jitless --max-old-space-size=64")]


def una(url, node_options):
    from playwright.sync_api import sync_playwright
    if node_options:
        os.environ["NODE_OPTIONS"] = node_options
    else:
        os.environ.pop("NODE_OPTIONS", None)
    me = psutil.Process()
    pico = [0.0]
    parar = threading.Event()

    def muestrear():
        while not parar.is_set():
            for c in me.children():
                try:
                    if c.name().lower().startswith("node"):
                        pico[0] = max(pico[0], c.memory_full_info().uss / 1048576)
                except psutil.Error:
                    pass
            time.sleep(0.2)

    th = threading.Thread(target=muestrear, daemon=True)
    th.start()
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        pg = b.new_context().new_page()
        t0 = time.perf_counter()
        for _ in range(30):
            pg.goto(url, wait_until="load")
        for _ in range(300):
            pg.evaluate("()=>document.title")
        for _ in range(10):
            pg.content()
        for _ in range(5):
            pg.screenshot(full_page=True)
        dur = time.perf_counter() - t0
        time.sleep(1)
        node = [c for c in me.children() if c.name().lower().startswith("node")]
        fin = sum(c.memory_full_info().uss for c in node) / 1048576
        b.close()
    parar.set()
    th.join()
    os.environ.pop("NODE_OPTIONS", None)
    return fin, pico[0], dur


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=5)
    o = ap.parse_args()
    urls, cerrar = servidores(("127.0.0.1",))
    try:
        for nom, opt in VARIANTES:
            f = []
            for _ in range(o.reps):
                try:
                    f.append(una(urls[0], opt))
                except Exception as exc:  # noqa: BLE001
                    print("  fallo", nom, type(exc).__name__, str(exc)[:100])
            if f:
                print(json.dumps({"variante": nom, "reps": len(f),
                                  "uss_final_mb": round(statistics.median(x[0] for x in f), 1),
                                  "uss_pico_mb": round(statistics.median(x[1] for x in f), 1),
                                  "carga_s": round(statistics.median(x[2] for x in f), 2)}, ensure_ascii=False),
                      flush=True)
    finally:
        cerrar()


if __name__ == "__main__":
    main()
