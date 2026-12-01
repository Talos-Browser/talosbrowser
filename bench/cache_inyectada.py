"""Caché inyectada de Talos (``Config.resource_cache``) frente a la caché propia de Chromium.

Servidor local (127.0.0.1, puerto libre) con latencia por recurso. La página trae ``--grandes`` recursos de 512 KiB
(js/css/png), ``--chicos`` de 2 KiB con extensión y ``--sin-ext`` de 2 KiB sin extensión (no pasan por la caché
inyectada). Por variante: ``--vueltas`` aperturas del mismo perfil; se mide el tiempo de ``goto`` (mediana de las
vueltas calientes) y cuántos pedidos llegan al servidor. Variantes: caché apagada (la nativa de Chromium), ``always`` y
``auto`` (``resource_cache_mode``), sin y con ``block_resources``. Al final, varias identidades (alcance ``identity``):
visita fría, visita caliente y bytes en disco.

    python bench/cache_inyectada.py <carpeta> [--latencia-ms 40] [--vueltas 5] [--identidades 4]
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from talos.browser import TalosBrowser  # noqa: E402
from talos.config import Config, Headless  # noqa: E402

KB = 1024


def servidor(latencia_s: float, grandes: int, chicos: int, sin_ext: int):
    golpes: list = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            p = self.path
            golpes.append(p)
            if p.startswith("/pag"):
                partes = []
                for i in range(grandes):
                    ext = ("js", "css", "png")[i % 3]
                    partes.append({"js": f"<script src='/g/{i}.js'></script>",
                                   "css": f"<link rel=stylesheet href='/g/{i}.css'>",
                                   "png": f"<img src='/g/{i}.png'>"}[ext])
                partes += [f"<img src='/c/{i}.png'>" for i in range(chicos)]
                partes += [f"<img src='/s/{i}'>" for i in range(sin_ext)]
                cuerpo = ("<html><body>" + "".join(partes) + "</body></html>").encode()
                tipo = "text/html"
            elif p.startswith(("/g/", "/c/", "/s/")):
                time.sleep(latencia_s)
                n = 512 * KB if p.startswith("/g/") else 2 * KB
                ext = p.rsplit(".", 1)[1] if "." in p else "png"
                tipo = {"png": "image/png", "js": "application/javascript", "css": "text/css"}[ext]
                marca = p.encode().ljust(32, b"_")           # cuerpo distinto por URL: sin deduplicar de más
                cuerpo = {"js": b"var x=1;//" + marca + b" " * (n - 42),
                          "css": b"/*" + marca + b"c" * (n - 36) + b"*/",
                          "png": b"\x89PNG" + marca + b"\0" * (n - 36)}[ext]
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", tipo)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", golpes


def tam(d: Path) -> int:
    if not d.exists():
        return 0
    # En Windows, con el prefijo \\?\: pasado MAX_PATH (260) is_file() da False y los cuerpos hondos no se contaban.
    raiz = "\\\\?\\" + os.path.abspath(d) if os.name == "nt" else str(d)
    return sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(raiz) for f in fs)


def variante(nombre: str, base: Path, url: str, golpes: list, vueltas: int, **kw) -> dict:
    cfg = Config(headless=Headless.NEW, storage_dir=base / nombre, **kw)
    tiempos, pedidos = [], []
    with TalosBrowser(cfg) as br:
        for _ in range(vueltas):
            golpes.clear()
            with br.context("bench") as ctx:
                pg = ctx.pages[0] if ctx.pages else ctx.new_page()
                t = time.perf_counter()
                pg.goto(f"{url}/pag", wait_until="load")
                tiempos.append((time.perf_counter() - t) * 1000)
                pg.wait_for_timeout(200)
                rc = getattr(ctx, "talos_resource_cache", None)
            pedidos.append(len(golpes))
    fila = {"variante": nombre, "fria_ms": round(tiempos[0], 1),
            "caliente_ms": round(statistics.median(tiempos[1:]), 1), "pedidos_fria": pedidos[0],
            "pedidos_caliente": pedidos[-1]}
    if rc is not None:
        fila["stats"] = dict(rc.stats)
    return fila


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("carpeta", type=Path)
    ap.add_argument("--latencia-ms", type=float, default=40)
    ap.add_argument("--grandes", type=int, default=12)
    ap.add_argument("--chicos", type=int, default=60)
    ap.add_argument("--sin-ext", type=int, default=20)
    ap.add_argument("--vueltas", type=int, default=5)
    ap.add_argument("--identidades", type=int, default=4)
    a = ap.parse_args()
    srv, url, golpes = servidor(a.latencia_ms / 1000, a.grandes, a.chicos, a.sin_ext)
    # (nombre, kwargs): apagada (caché nativa de Chromium), siempre inyectada y «auto», sin y con block_resources
    modos = [("apagada", dict(resource_cache=None)),
             ("always", dict(resource_cache=True, resource_cache_mode="always")),
             ("auto", dict(resource_cache=True, resource_cache_mode="auto"))]
    combos = [(f"{m}{'+block' if blk else ''}", {**kw, **(dict(block_resources=("media",)) if blk else {})})
              for blk in (False, True) for m, kw in modos]
    try:
        for nombre, kw in combos:
            print(json.dumps(variante(nombre, a.carpeta, url, golpes, a.vueltas, **kw)), flush=True)
        for nombre, kw in combos:                              # N identidades, una visita cada una (alcance identity)
            base = a.carpeta / f"multi_{nombre}"
            cfg = Config(headless=Headless.NEW, storage_dir=base, **kw)
            golpes.clear()
            t_goto = 0.0
            with TalosBrowser(cfg) as br:
                for i in range(a.identidades):
                    with br.context(f"id{i}") as ctx:
                        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
                        t = time.perf_counter()
                        pg.goto(f"{url}/pag", wait_until="load")
                        t_goto += (time.perf_counter() - t) * 1000
                        pg.wait_for_timeout(200)
            disco = sum(tam(base / f"id{i}" / "TalosResourceCache") for i in range(a.identidades))
            print(json.dumps({"multi": nombre, "identidades": a.identidades, "pedidos_al_servidor": len(golpes),
                              "goto_total_ms": round(t_goto, 1), "disco_cache_mb": round(disco / 2**20, 1)}),
                  flush=True)
        # Segunda ronda de las mismas identidades (visita caliente de cada una)
        for nombre, kw in combos:
            base = a.carpeta / f"multi_{nombre}"
            cfg = Config(headless=Headless.NEW, storage_dir=base, **kw)
            golpes.clear()
            t_goto = 0.0
            with TalosBrowser(cfg) as br:
                for i in range(a.identidades):
                    with br.context(f"id{i}") as ctx:
                        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
                        t = time.perf_counter()
                        pg.goto(f"{url}/pag", wait_until="load")
                        t_goto += (time.perf_counter() - t) * 1000
                        pg.wait_for_timeout(200)
            print(json.dumps({"multi_caliente": nombre, "identidades": a.identidades,
                              "pedidos_al_servidor": len(golpes), "goto_total_ms": round(t_goto, 1)}), flush=True)
    finally:
        srv.shutdown()


if __name__ == "__main__":
    main()
