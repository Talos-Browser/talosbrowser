"""Crecimiento de memoria del arbol Chromium segun la politica de paginas (reciclado). Modo NEW de Talos.

    python bench/recursos_reciclado.py [--reps 3] [--navs 120]

A) una pagina reusada, goto repetido  B) pagina nueva + close() por tarea  C) A + goto('about:blank') tras cada tarea
D) A y, cada 40 tareas, se cierra y relanza el navegador (reciclado por conteo)
Mide chrome_uss/priv (suma del arbol) cada 30 navegaciones.
"""
from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from recursos_lib import arbol, servidores  # noqa: E402
from talos.config import Config, Headless  # noqa: E402


def una(urls, politica: str, navs: int) -> list[tuple[int, float, float]]:
    from playwright.sync_api import sync_playwright
    tmp = Path(tempfile.mkdtemp(prefix="talos_rec_"))
    args = Config(headless=Headless.NEW).launch_args()
    serie = []
    with sync_playwright() as pw:
        def abrir():
            return pw.chromium.launch_persistent_context(str(tmp / "p"), args=args, headless=False)
        ctx = abrir()
        pg = ctx.pages[0]
        for i in range(1, navs + 1):
            u = urls[i % len(urls)]
            if politica == "B":
                p2 = ctx.new_page()
                p2.goto(u, wait_until="load")
                p2.close()
            else:
                pg.goto(u, wait_until="load")
                if politica == "C":
                    pg.goto("about:blank")
            if politica == "D" and i % 40 == 0:
                ctx.close()
                ctx = abrir()
                pg = ctx.pages[0]
            if i % 30 == 0:
                time.sleep(1.5)
                a = arbol()
                serie.append((i, a["chrome"]["uss"], a["chrome"]["priv"]))
        ctx.close()
    shutil.rmtree(tmp, ignore_errors=True)
    return serie


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--navs", type=int, default=120)
    o = ap.parse_args()
    urls, cerrar = servidores()
    try:
        for pol, nom in (("A", "pagina reusada"), ("B", "pagina nueva + close"), ("C", "reusada + about:blank"),
                         ("D", "reciclar navegador cada 40")):
            reps = [una(urls, pol, o.navs) for _ in range(o.reps)]
            med = [(reps[0][k][0], round(statistics.median(r[k][1] for r in reps), 1),
                    round(statistics.median(r[k][2] for r in reps), 1)) for k in range(len(reps[0]))]
            print(json.dumps({"politica": nom, "reps": o.reps, "serie_(nav,uss_mb,priv_mb)": med}), flush=True)
    finally:
        cerrar()


if __name__ == "__main__":
    main()
