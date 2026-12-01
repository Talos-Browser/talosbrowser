"""Coste del perfil sellado (``Config.seal_profile``): tamaño, tiempo de sellar/abrir y de una sesión completa.

Arma un perfil «típico» con Chromium real contra un sitio sintético LOCAL (127.0.0.1, puerto libre): ``--paginas``
navegaciones con imágenes y favicon (historial, caché), 40 cookies persistentes, ~200 KB en ``localStorage``, ~2 MB
en IndexedDB y ~1 MB en CacheStorage de un service worker. Luego mide, con ese perfil:

* tamaño en disco (total y sin las cachés que el sellado descarta) y del archivo sellado con zlib nivel 0, 1 y 6
  (``--datos aleatorio``, por defecto: valores hex al azar, que zlib apenas reduce a la mitad; ``repetido``: el caso
  optimista);
* ``seal_dir``/``open_dir`` (mediana de ``--reps``) por nivel;
* una sesión completa con ``TalosBrowser.context`` abrir+cerrar (sin navegar), con y sin ``seal_profile``.

La CPU del servidor es compartida: compare razones dentro de la misma corrida.

    python bench/perfil_sellado.py                 # Linux: la RAM de fábrica (/dev/shm)
    python bench/perfil_sellado.py --reps 7 --json out.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

from talos import seal  # noqa: E402
from talos import sealedprofile as SP  # noqa: E402
from talos.config import Config  # noqa: E402

PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")

PAGINA = """<!doctype html><html><head><title>p%(n)d</title><link rel="icon" href="/favicon.png"></head><body>
%(imgs)s<script>
const n = %(n)d;
// datos «aleatorios» (hex: ~2:1 con zlib, el caso pesimista) o «repetidos» (se comprimen casi del todo)
const ALEATORIO = %(aleatorio)s;
const dato = largo => ALEATORIO
  ? Array.from(crypto.getRandomValues(new Uint8Array(Math.ceil(largo / 2))),
               b => b.toString(16).padStart(2, '0')).join('').slice(0, largo)
  : 'x'.repeat(largo);
for (let i = 0; i < 4; i++) localStorage.setItem('k' + n + '_' + i, dato(1700));
for (let i = 0; i < 2; i++) document.cookie = 'c' + n + '_' + i + '=' + dato(60) + '; max-age=86400; path=/';
const r = indexedDB.open('datos', 1);
r.onupgradeneeded = e => e.target.result.createObjectStore('s');
r.onsuccess = e => {
  const t = e.target.result.transaction('s', 'readwrite');
  const filas = [];
  for (let i = 0; i < 20; i++) filas.push({n, i, texto: 'registro ' + n + ' ' + i + ' ' + dato(3000)});
  t.objectStore('s').put(filas, 'p' + n);
  t.oncomplete = async () => {
    if (n === 0 && 'serviceWorker' in navigator) {
      await navigator.serviceWorker.register('/sw.js');
      const c = await caches.open('v1');
      for (let i = 0; i < 10; i++) await c.put('/blob' + i, new Response(dato(100000)));
    }
    document.title = 'ok';
  };
};
</script></body></html>"""


class _H(BaseHTTPRequestHandler):
    aleatorio = True

    def do_GET(self):
        if self.path.startswith("/img") or self.path.startswith("/favicon"):
            cuerpo, tipo = PNG + os.urandom(20000), "image/png"
        elif self.path == "/sw.js":
            cuerpo, tipo = b"self.addEventListener('fetch', () => {});", "text/javascript"
        else:
            n = int(self.path.strip("/").split("?")[0] or 0)
            imgs = "".join(f'<img src="/img{n}_{i}.png">' for i in range(3))
            cuerpo, tipo = (PAGINA % {"n": n, "imgs": imgs,
                                      "aleatorio": "true" if self.aleatorio else "false"}).encode(), "text/html"
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Cache-Control", "max-age=86400")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, *a):
        pass


def _tam(d: Path, solo_sellable: bool = False) -> int:
    if not solo_sellable:
        return sum(p.stat().st_size for p in d.rglob("*") if p.is_file() and not p.is_symlink())
    return sum(p.stat().st_size for partes, p, carpeta in SP._recorrer(d) if not carpeta)


def armar_perfil(destino: Path, paginas: int, aleatorio: bool = True) -> None:
    from playwright.sync_api import sync_playwright
    _H.aleatorio = aleatorio
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(str(destino), headless=True)
            pg = ctx.new_page()
            for n in range(paginas):
                pg.goto(f"{url}/{n}")
                pg.wait_for_function("document.title == 'ok'", timeout=30000)
            time.sleep(6)                                    # localStorage se escribe en lotes
            ctx.close()
    finally:
        srv.shutdown()
        srv.server_close()


def _mediana(f, reps: int) -> float:
    ts = []
    for _ in range(reps):
        t0 = time.perf_counter()
        f()
        ts.append(time.perf_counter() - t0)
    return statistics.median(ts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--paginas", type=int, default=30)
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--json")
    ap.add_argument("--datos", choices=("aleatorio", "repetido"), default="aleatorio")
    a = ap.parse_args()
    import talos
    print("talos:", talos.__file__)
    if os.name == "nt":
        seal.has_dpapi = lambda: False                       # simular «sin DPAPI» (en Windows no aplica)
    trabajo = Path(tempfile.mkdtemp(prefix="talos-bench-"))
    ram = None if os.name != "nt" else str(trabajo / "ram")
    clave = seal.coerce_key(seal.generate_key())
    out: dict = {"platform": sys.platform, "datos": a.datos}
    try:
        base = trabajo / "base"
        t0 = time.perf_counter()
        armar_perfil(base, a.paginas, a.datos == "aleatorio")
        out["armar_s"] = round(time.perf_counter() - t0, 1)
        out["perfil_total_mb"] = round(_tam(base) / 2**20, 2)
        out["perfil_sellable_mb"] = round(_tam(base, True) / 2**20, 2)
        out["niveles"] = {}
        for nivel in (0, 1, 6):
            s = trabajo / f"s{nivel}.bin"
            t_sel = _mediana(lambda: SP.seal_dir(base, s, clave, "base", nivel=nivel), a.reps)

            def abrir():
                d = trabajo / "abierto"
                shutil.rmtree(d, ignore_errors=True)
                d.mkdir()
                SP.open_dir(s, d, clave, "base")
            t_abr = _mediana(abrir, a.reps)
            out["niveles"][nivel] = {"sellado_mb": round(s.stat().st_size / 2**20, 2),
                                     "sellar_s": round(t_sel, 3), "abrir_s": round(t_abr, 3)}
        # sesión completa con TalosBrowser (abrir + cerrar el contexto, sin navegar)
        from talos.browser import TalosBrowser
        for sellar in (False, True):
            storage = trabajo / f"storage_{int(sellar)}"
            prof = storage / "cuenta"
            shutil.copytree(base, prof, ignore=shutil.ignore_patterns("Singleton*"))
            cfg = Config(storage_dir=storage, seal_profile=sellar, seal_profile_dir=ram,
                         seal_key=seal.generate_key() if sellar else None)
            with TalosBrowser(cfg) as br:
                with br.context("cuenta"):                   # la primera migra el perfil en claro (no se cuenta)
                    pass

                def ciclo():
                    with br.context("cuenta"):
                        pass
                out[f"contexto_{'sellado' if sellar else 'normal'}_s"] = round(_mediana(ciclo, a.reps), 3)
            if sellar:
                out["sellado_en_disco_mb"] = round((prof / SP.SEALED_NAME).stat().st_size / 2**20, 2)
                out["disco_tras_cerrar"] = sorted(p.name for p in prof.iterdir())
    finally:
        shutil.rmtree(trabajo, ignore_errors=True)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
