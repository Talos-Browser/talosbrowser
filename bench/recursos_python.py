"""Lado Python: coste de hilos/temporizadores y de la fragmentacion del asignador. Sin navegador.

    python bench/recursos_python.py hilos        # coste por hilo vivo (Timer del watchdog, hilo lector, etc.)
    python bench/recursos_python.py malloc <pymalloc|malloc>   # USS tras liberar cuerpos HTML (correr con PYTHONMALLOC)
"""
from __future__ import annotations

import gc
import statistics
import sys
import threading
import time

import psutil


def _mem():
    m = psutil.Process().memory_full_info()
    return m.uss / 1048576, getattr(m, "private", m.uss) / 1048576


def hilos(n=500, reps=5):
    res = {"timer": [], "thread_sleep": [], "thread_stack_pequena": []}
    for _ in range(reps):
        for clave in res:
            gc.collect()
            u0, p0 = _mem()
            ev = threading.Event()
            if clave == "thread_stack_pequena":
                threading.stack_size(256 * 1024)
            else:
                threading.stack_size(0)
            hs = []
            for _ in range(n):
                if clave == "timer":
                    t = threading.Timer(600, lambda: None)
                    t.daemon = True
                else:
                    t = threading.Thread(target=ev.wait, daemon=True)
                t.start()
                hs.append(t)
            time.sleep(0.5)
            u1, p1 = _mem()
            res[clave].append(((u1 - u0) / n * 1024, (p1 - p0) / n * 1024))
            if clave == "timer":
                for t in hs:
                    t.cancel()
            ev.set()
            for t in hs:
                t.join()
            threading.stack_size(0)
    for k, v in res.items():
        print(f"{k}: USS {statistics.median(a for a, _ in v):.0f} KiB/hilo, commit privado "
              f"{statistics.median(b for _, b in v):.0f} KiB/hilo (n={n}, mediana de {reps})")


def malloc(reps=5):
    """Simula 'cuerpos HTML retenidos y soltados': 300 cadenas de 200 KB..2 MB, soltar 90 %, medir USS residual."""
    filas = []
    for _ in range(reps):
        gc.collect()
        u0, _p = _mem()
        cuerpos = [("<div>" + "x" * (200_000 + (i * 6000))).encode() .decode() for i in range(300)]
        pico = _mem()[0]
        cuerpos = cuerpos[::10]
        gc.collect()
        filas.append((pico - u0, _mem()[0] - u0))
        del cuerpos
    print(f"PYTHONMALLOC={sys.argv[2] if len(sys.argv) > 2 else 'default'}: pico +{statistics.median(a for a, _ in filas):.0f} MB, "
          f"tras soltar 90 % +{statistics.median(b for _, b in filas):.0f} MB (mediana de {reps})")


if __name__ == "__main__":
    {"hilos": hilos, "malloc": malloc}[sys.argv[1]]()
