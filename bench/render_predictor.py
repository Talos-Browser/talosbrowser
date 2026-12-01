"""Banco del predictor de render por ruta (``Config.render_predictor``).

Servidor local (127.0.0.1, puerto 0) con rutas estáticas (``/s/<n>``) y rutas que pintan por JS (``/j/<n>``: un
cascarón vacío + script que arma el texto). N lecturas con ``talos.read`` (Chromium real para las que caen al
navegador), SIN y CON predictor, en la misma tanda y alternando fases. Mide intentos HTTP (contados en el
``make_fetcher`` del lector), tiempo total (se reporta como RAZÓN con/sin: la CPU del servidor es compartida) y,
tras cambiar ``/j`` de JS a estática, las mispredicciones y cuántas lecturas tardó en volver a HTTP.
``--demora`` suma una latencia fija por petición HTTP al servidor (0 = loopback puro).

Uso: PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/render_predictor.py [--n 10] [--demora 0.1]
"""
from __future__ import annotations

import argparse
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from talos import Talos
from talos import reader as RD
from talos import renderpredict as RP
from talos.config import Config

TEXTO = " ".join(f"Cláusula {i}: el contrato detalla las obligaciones del contratista y los plazos." for i in range(12))
ESTATICA = f"<!doctype html><html><head><title>E</title></head><body><main><h1>Estática</h1><p>{TEXTO}</p></main></body></html>"
JS = ("<!doctype html><html><head><title>J</title></head><body><div id='root'></div><script>"
      f"document.getElementById('root').innerHTML='<main><h1>JS</h1><p>{TEXTO}</p></main>';</script></body></html>")


def servidor(demora, estado):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(demora)
            cuerpo = (ESTATICA if self.path.startswith("/s/") or estado["j_estatica"] else JS).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    class S(ThreadingHTTPServer):
        def handle_error(self, request, client_address):      # el navegador cierra conexiones a medias: ruido
            pass

    srv = S(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def tanda(base, n, predictor, carpeta, cambio=None):
    """n lecturas a /s/i y n a /j/i. Devuelve (intentos_http, segundos, rutas_por_vía)."""
    cfg = Config(storage_dir=carpeta, render_predictor=(str(carpeta / "rp.json") if predictor else False))
    t = Talos(config=cfg)
    pred = RP.para_config(cfg)
    if pred is not None:
        pred.sample = 0.0
    cuenta = {"http": 0}
    orig = RD.make_fetcher

    def contado(*a, **k):
        f = orig(*a, **k)
        if f is None:
            return f
        nombre, get = f

        def g(*x, **y):
            cuenta["http"] += 1
            return get(*x, **y)
        return nombre, g
    RD.make_fetcher = contado
    vias = {"http": 0, "browser": 0}
    t0 = time.perf_counter()
    try:
        for i in range(n):
            for ruta in ("s", "j"):
                r = t.read(f"{base}/{ruta}/{i}")
                assert r.ok and "contratista" in (r.markdown or ""), (ruta, i, r.error)
                vias[r.meta.get("path", "?")] = vias.get(r.meta.get("path", "?"), 0) + 1
    finally:
        RD.make_fetcher = orig
    return cuenta["http"], time.perf_counter() - t0, vias, pred


def main(n, demora):
    estado = {"j_estatica": False}
    srv = servidor(demora, estado)
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "a").mkdir()
            (d / "b").mkdir()
            h0, s0, v0, _ = tanda(base, n, False, d / "a")
            h1, s1, v1, pred = tanda(base, n, True, d / "b")
            print(f"N={n} por tipo ({2 * n} lecturas), demora HTTP {demora}s")
            print(f"sin predictor: intentos HTTP {h0}, {s0:.1f}s, vías {v0}")
            print(f"con predictor: intentos HTTP {h1}, {s1:.1f}s, vías {v1}; ahorrados {h0 - h1}; razón tiempo con/sin {s1 / s0:.2f}")
            print("stats /j:", pred.stats(f"{base}/j/0"))
            # fase 2: /j pasa a estática; el predictor (muestreo 0.25) debe darse cuenta
            estado["j_estatica"] = True
            pred.sample = 0.25
            cfg = Config(storage_dir=d / "b", render_predictor=str(d / "b" / "rp.json"))
            t = Talos(config=cfg)
            lecturas = 0
            via = None
            for i in range(60):
                lecturas += 1
                via = t.read(f"{base}/j/{100 + i}").meta.get("path")
                if pred.mispredictions and via == "http":
                    break
            print(f"tras el cambio JS->estática: mispredicciones {pred.mispredictions}, lecturas hasta detectarlo {lecturas} (muestreo 0.25), vía final {via}")
            sig = [t.read(f"{base}/j/{200 + i}").meta.get("path") for i in range(5)]
            print("siguientes 5 lecturas:", sig)
    finally:
        srv.shutdown()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--demora", type=float, default=0.1)
    a = ap.parse_args()
    main(a.n, a.demora)
