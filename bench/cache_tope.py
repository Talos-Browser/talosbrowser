"""¿Chromium respeta ``--disk-cache-size``? ¿Y el tope de Talos (``Config.profile_cache_max_mb``)?

Perfil persistente, N lanzamientos seguidos; en cada uno, una página con 12 recursos NUEVOS y cacheables de 512 KiB
(6 MiB por lanzamiento: 4 imágenes, 4 scripts, 4 css), visitada dos veces (la segunda ejecuta el JS desde
``Code Cache``). Al cerrar mide ``Default/Cache``, ``Default/Code Cache`` y ``Default/GPUCache``. Servidor local en
127.0.0.1 con puerto libre; nada sale a la red.

    # Chromium directo (Playwright), con o sin --disk-cache-size en bytes (0 = sin la bandera):
    python bench/cache_tope.py chromium <carpeta> --tope-bytes 8388608 --modo shell|nuevo|ventana
    # Por Talos (TalosBrowser.context), con el tope de Talos en MiB (0 = sin tope):
    python bench/cache_tope.py talos <carpeta> --tope-mb 16 --lanzamientos 12

Imprime una línea JSON por lanzamiento. ``ventana`` abre Chrome con ventana fuera de la pantalla.
"""
from __future__ import annotations

import argparse
import http.server
import json
import sys
import threading
import time
from pathlib import Path

KB = 1024


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        p = self.path
        if p.startswith("/pag/"):
            n = p.split("/")[2]
            partes = []
            for i in range(4):
                partes.append(f"<img src='/r/{n}_{i}.png'>")
                partes.append(f"<script src='/r/{n}_{i}.js'></script>")
                partes.append(f"<link rel=stylesheet href='/r/{n}_{i}.css'>")
            cuerpo = ("<html><body>" + "".join(partes) + "</body></html>").encode()
            tipo = "text/html"
        elif not p.startswith("/r/"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        else:
            ext = p.rsplit(".", 1)[1]
            tipo = {"png": "image/png", "js": "application/javascript", "css": "text/css"}[ext]
            if ext == "js":
                cuerpo = (f"var v_{abs(hash(p))}=[" + ",".join(str(i) for i in range(90000)) + "];").encode()
                cuerpo = cuerpo[: 512 * KB - 2] + b";"
            elif ext == "css":
                cuerpo = b"/*" + b"c" * (512 * KB - 4) + b"*/"
            else:
                cuerpo = b"\x89PNG" + b"\0" * (512 * KB - 4)
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)


def tam(d: Path) -> int:
    return sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) if d.exists() else 0


def fila(lanz: int, d: Path) -> dict:
    return {"lanz": lanz, "cache_mb": round(tam(d / "Cache") / 2**20, 1),
            "code_mb": round(tam(d / "Code Cache") / 2**20, 1), "gpu_mb": round(tam(d / "GPUCache") / 2**20, 2)}


def visitar(pg, url: str, lanz: int) -> None:
    for _ in range(2):                                  # la 2.a ejecuta el JS desde caché (Code Cache)
        pg.goto(f"{url}/pag/{lanz}", wait_until="load")
    time.sleep(0.5)


def por_chromium(base: Path, url: str, tope: int, modo: str, n: int) -> None:
    from playwright.sync_api import sync_playwright
    kw = {"shell": dict(headless=True), "nuevo": dict(headless=True, channel="chromium"),
          "ventana": dict(headless=False)}[modo]
    args = ([f"--disk-cache-size={tope}"] if tope else []) + (["--window-position=-32000,-32000"] if modo == "ventana" else [])
    with sync_playwright() as pw:
        for lanz in range(n):
            ctx = pw.chromium.launch_persistent_context(str(base), args=args, **kw)
            visitar(ctx.pages[0] if ctx.pages else ctx.new_page(), url, lanz)
            ctx.close()
            print(json.dumps(fila(lanz + 1, base / "Default")), flush=True)


def por_talos(base: Path, url: str, tope_mb: int, n: int) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from talos.browser import TalosBrowser
    from talos.config import Config, Headless
    cfg = Config(headless=Headless.NEW, storage_dir=base, profile_cache_max_mb=tope_mb or None)
    with TalosBrowser(cfg) as br:
        for lanz in range(n):
            with br.context("bench") as ctx:
                visitar(ctx.pages[0] if ctx.pages else ctx.new_page(), url, lanz)
            print(json.dumps(fila(lanz + 1, br.profile_dir("bench") / "Default")), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("via", choices=["chromium", "talos"])
    ap.add_argument("carpeta", type=Path)
    ap.add_argument("--tope-bytes", type=int, default=0, help="chromium: --disk-cache-size (0 = sin la bandera)")
    ap.add_argument("--tope-mb", type=int, default=0, help="talos: profile_cache_max_mb (0 = sin tope)")
    ap.add_argument("--modo", choices=["shell", "nuevo", "ventana"], default="shell")
    ap.add_argument("--lanzamientos", type=int, default=8)
    a = ap.parse_args()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        if a.via == "chromium":
            por_chromium(a.carpeta, url, a.tope_bytes, a.modo, a.lanzamientos)
        else:
            por_talos(a.carpeta, url, a.tope_mb, a.lanzamientos)
    finally:
        srv.shutdown()


if __name__ == "__main__":
    main()
