"""Micro-banco del camino feliz de ``resolve_selector`` (selector cacheado válido, firma igual).

Compara, en la MISMA tanda y alternando, el camino de siempre (count + is_visible + evaluate = 3 idas y vueltas)
con el camino rápido (``healing.CACHED_FAST_PATH``: 1 ida y vuelta). Mide también cada ida y vuelta suelta.
Uso: PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/paso_rapido.py [--n 200]
"""
from __future__ import annotations

import argparse
import statistics as stt
import time

from playwright.sync_api import sync_playwright

from talos import healing as H

HTML = ('<!doctype html><body><form><label for="doc">Número de documento</label>'
        '<input id="doc" name="documento" type="text"><button id="go" type="submit">Consultar</button></form></body>')


def _ms(fn, n):
    xs = []
    for _ in range(n):
        t = time.perf_counter()
        fn()
        xs.append((time.perf_counter() - t) * 1000)
    return stt.median(xs), stt.mean(xs)


def main(n):
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        pg.set_content(HTML)
        sig = H.element_signature(pg.locator("#doc"))
        loc = pg.locator("#doc")
        print("ida y vuelta suelta (mediana ms): count %.2f | is_visible %.2f | evaluate(firma) %.2f | evaluate_all(rápido) %.2f" % (
            _ms(lambda: loc.count(), n)[0], _ms(lambda: loc.first.is_visible(), n)[0],
            _ms(lambda: H.element_signature(loc.first), n)[0],
            _ms(lambda: loc.evaluate_all(H._CACHED_FAST_JS), n)[0]))
        res = {True: [], False: []}
        for _ in range(5):                       # tandas alternadas
            for flag in (False, True):
                H.CACHED_FAST_PATH = flag
                m = _ms(lambda: H.resolve_selector(pg, "Número de documento", cached="#doc", cached_sig=sig), n // 5)
                res[flag].append(m[1])
        H.CACHED_FAST_PATH = True
        a, b = stt.mean(res[False]), stt.mean(res[True])
        print("resolve_selector camino feliz (media ms): antes %.2f | después %.2f | razón %.2fx" % (a, b, a / b))
        br.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    main(ap.parse_args().n)
