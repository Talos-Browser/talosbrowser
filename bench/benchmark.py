"""Benchmark REPRODUCIBLE de las mejoras de Talos, contra un servidor LOCAL (sin red externa).

Mide, con Chromium real y timings de reloj de pared (medianas de varias corridas), cuánto ganan de VERDAD las
piezas de velocidad. No inventa números: si el navegador no se puede lanzar en este entorno, reporta lo que sí
pudo medir y lo dice.

    .venv/Scripts/python.exe bench/benchmark.py

Escenarios:
  A) Transporte directo (HTTP) vs navegador (page-load + extracción)  → el salto L1
  B) Bloqueo de recursos (imágenes/fuentes) on vs off                 → L3
  C) Concurrencia por hilos (ParallelBatch) vs serial                 → L3
  D) Throttle adaptativo: retardo pagado a riesgo 1.0 vs 0.0          → L2 (determinista)
  E) Fast-path HTTP (HTML estático, XPath) vs navegador, por el runner → run(prefer_http=True)
  F) Preset Config() vs Config.fast() en el runner real               → lo que el preset ahorra DE VERDAD
"""
from __future__ import annotations

import json
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_IMG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20000          # ~20 KB "imagen" (bytes) para el escenario de bloqueo
_N_IMAGES = 15
_LAT = {"ms": 0}                                       # latencia de red SIMULADA por round-trip (/ y /api)


def _page_with_xhr(doc: str) -> str:
    # El dato NO está en el HTML: llega por fetch a /api (como un portal real). Talos lo extrae del DOM.
    return f"""<!doctype html><html><head><meta charset=utf-8><title>bench</title></head><body>
<div id="estado">cargando...</div>
<script>
fetch('/api?doc={doc}').then(r=>r.json()).then(j=>{{document.getElementById('estado').textContent=j.estado;}});
</script></body></html>"""


def _heavy_page(prefix="/img") -> str:
    imgs = "".join(f'<img src="{prefix}/{i}.png" width=10 height=10>' for i in range(_N_IMAGES))
    return f"<!doctype html><html><head><meta charset=utf-8></head><body><h1>heavy</h1>{imgs}</body></html>"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silencio
        return

    def _send(self, status, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            time.sleep(_LAT["ms"] / 1000.0)                        # round-trip del HTML
            self._send(200, _page_with_xhr((q.get("doc") or ["0"])[0]), "text/html; charset=utf-8")
        elif u.path == "/api":
            time.sleep(_LAT["ms"] / 1000.0)                        # round-trip del XHR (el navegador paga ESTE además)
            doc = (q.get("doc") or ["0"])[0]
            self._send(200, json.dumps({"estado": "VIGENTE", "doc": doc}), "application/json")
        elif u.path == "/static":
            time.sleep(_LAT["ms"] / 1000.0)                        # HTML estático server-rendered (sin XHR)
            doc = (q.get("doc") or ["0"])[0]
            self._send(200, "<!doctype html><html><head><meta charset=utf-8></head><body><table>"
                            f"<tr><th>Documento</th><td>{doc}</td></tr><tr><th>Estado</th><td>VIGENTE</td></tr>"
                            "</table></body></html>", "text/html; charset=utf-8")
        elif u.path == "/heavy":
            self._send(200, _heavy_page("/img"), "text/html; charset=utf-8")
        elif u.path == "/heavyslow":
            self._send(200, _heavy_page("/imgslow"), "text/html; charset=utf-8")
        elif u.path.startswith("/imgslow/"):
            time.sleep(0.025)                                       # ~25 ms/imagen: simula descarga por red real
            self._send(200, _IMG, "image/png")
        elif u.path.startswith("/img/"):
            self._send(200, _IMG, "image/png")
        elif u.path == "/slow":
            time.sleep(int((q.get("ms") or ["200"])[0]) / 1000.0)   # latencia simulada por-consulta
            self._send(200, json.dumps({"estado": "VIGENTE"}), "application/json")
        else:
            self._send(404, "no", "text/plain")


def _serve():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _median_ms(fn, n=7, warmup=1):
    for _ in range(warmup):
        fn()
    xs = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        xs.append((time.perf_counter() - t0) * 1000)
    return statistics.median(xs)


def _pct(base, mejor):
    """Reducción % del tiempo y factor de aceleración."""
    red = 100.0 * (base - mejor) / base if base else 0.0
    fac = base / mejor if mejor else float("inf")
    return red, fac


# --------------------------------------------------------------------------
def bench_transport_vs_browser(base):
    """A) Transporte (HTTP, sin navegador) vs navegador (goto + esperar XHR + extraer), a VARIAS latencias de red.

    El ratio DEPENDE de la red, y esto lo hace explícito: a 0 ms es el overhead FIJO del navegador (engañoso, no
    sobrevive a un sitio real); con latencia real converge al ratio de round-trips — el navegador paga ≥2 (HTML +
    XHR) y el transporte 1 → ~2× en esta página mínima, y MÁS cuanto más pesada la página real (más JS/round-trips
    que el transporte se salta). Navegador CALIENTE (reusado): se mide el costo POR CONSULTA, no el arranque."""
    from playwright.sync_api import sync_playwright

    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport

    recipe = Recipe(name="bench", fields=[Field(name="estado", optional=False)],
                    transport=Transport(url=base + "/api?doc={query}", kind="json", map={"estado": ["estado"]}))

    def do_transport():
        r = replay_transport(recipe, query="123")
        assert r and r.ok and r.data["estado"] == "VIGENTE", r

    out = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()

        def do_browser():
            page.goto(base + "/?doc=123", wait_until="domcontentloaded")
            page.wait_for_function("document.getElementById('estado').textContent === 'VIGENTE'")

        for lat in (0, 50, 100, 200):
            _LAT["ms"] = lat
            tb = _median_ms(do_browser, n=7)
            tt = _median_ms(do_transport, n=11)
            out[f"latencia_{lat}ms"] = {"navegador_ms": round(tb, 1), "transporte_ms": round(tt, 1),
                                        "aceleracion_x": round(tb / tt, 1) if tt else None}
        _LAT["ms"] = 0
        browser.close()
    return out


def bench_resource_block(base):
    """B) Página con 15 imágenes, con y sin bloqueo. DOS variantes: imágenes gratis (localhost) e imágenes con
    latencia de red simulada (~25 ms c/u) — el bloqueo solo paga cuando los assets CUESTAN de verdad."""
    from playwright.sync_api import sync_playwright

    from talos.runner import _make_resource_blocker

    out = {}
    with sync_playwright() as p:
        browser = p.chromium.launch()

        def load(path, block):
            page = browser.new_page()
            if block:
                page.route("**/*", _make_resource_blocker(("image", "media", "font")))
            page.goto(base + path, wait_until="load")
            page.close()

        for etiqueta, path in (("assets_gratis", "/heavy"), ("assets_con_latencia", "/heavyslow")):
            t_off = _median_ms(lambda: load(path, False), n=7)
            t_on = _median_ms(lambda: load(path, True), n=7)
            red, fac = _pct(t_off, t_on)
            out[etiqueta] = {"sin_bloqueo_ms": round(t_off, 1), "con_bloqueo_ms": round(t_on, 1),
                             "reduccion_pct": round(red, 1), "aceleracion_x": round(fac, 1)}
        browser.close()
    return out


def bench_concurrency(base):
    """C) ParallelBatch (hilos) vs serial, sobre consultas con latencia real (/slow). Mide el orquestador REAL."""
    import types

    from talos.concurrent import ParallelBatch
    from talos.http import make_requester
    from talos.runner import RunResult

    N, WORKERS, MS = 8, 4, 200
    made = make_requester()
    _name, request = made

    def run_recipe(recipe, query, **kw):
        request("GET", base + f"/slow?ms={MS}", lang="en", timeout=10)   # I/O real bloqueante
        return RunResult("bench", query, ok=True, data={"estado": "VIGENTE"})

    def make_talos():
        return types.SimpleNamespace(run_recipe=run_recipe)

    queries = [str(i) for i in range(N)]

    # Serial: una tras otra.
    def serial():
        for q in queries:
            run_recipe(None, q)

    t_serial = _median_ms(serial, n=3, warmup=0)

    # Paralelo: ParallelBatch con WORKERS hilos.
    batch = ParallelBatch(make_talos, max_workers=WORKERS)

    def paralelo():
        res = batch.run(None, queries)
        assert len(res) == N and all(r.ok for r in res)

    t_par = _median_ms(paralelo, n=3, warmup=0)

    red, fac = _pct(t_serial, t_par)
    return {"n_consultas": N, "workers": WORKERS, "latencia_c/u_ms": MS,
            "serial_ms": round(t_serial, 1), "paralelo_ms": round(t_par, 1),
            "reduccion_pct": round(red, 1), "aceleracion_x": round(fac, 1)}


def bench_throttle():
    """D) Retardo cortés que se PAGA a riesgo 1.0 (dominio no probado) vs 0.0 (dominio probado limpio). Determinista."""
    from talos.throttle import AdaptiveRateLimiter
    lim = AdaptiveRateLimiter(400, 1500, floor_ms=0)
    alto = lim.window_ms("https://x")               # riesgo inicial 1.0
    lim.reward("https://x", 1.0)                     # tras historial limpio, riesgo -> 0
    bajo = lim.window_ms("https://x")
    prom_alto = (alto[0] + alto[1]) / 2.0
    prom_bajo = (bajo[0] + bajo[1]) / 2.0
    red, _ = _pct(prom_alto, prom_bajo) if prom_bajo else (100.0, 0)
    return {"retardo_riesgo_1.0_ms": round(prom_alto, 1), "retardo_riesgo_0.0_ms": round(prom_bajo, 1),
            "reduccion_pct": round(red, 1)}


def _static_recipe(base):
    """Receta sobre /static con los selectores XPath que aprende la escalera (peldaño clave-valor)."""
    from talos.recipe import Field, Recipe
    xp = "xpath=//th[normalize-space(.)='{}']/following-sibling::td[1]"
    return Recipe(name="bench_static", start_url=base + "/static?doc={query}",
                  fields=[Field(name="documento", selector=xp.format("Documento"), optional=False),
                          Field(name="estado", selector=xp.format("Estado"), optional=False)]
                  ).goto(base + "/static?doc={query}")


def _runner(preset, tmp, **kw):
    from talos import Config, RecipeRunner, Talos
    mk = Config.fast if preset == "fast" else Config
    return RecipeRunner(Talos(config=mk(evidence_dir=tmp / "ev", storage_dir=tmp / "pf",
                                        min_delay_ms=0, max_delay_ms=0, **kw)))


def bench_fastpath_vs_browser(base):
    """E) Fast-path HTTP (sin Chromium, XPath con lxml) vs la corrida por navegador del MISMO runner, a varias
    latencias. Mide ``RecipeRunner.run`` completo (lanzamiento del navegador incluido en el lado navegador)."""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="talos_bench_"))
    receta = _static_recipe(base)
    nav = _runner("default", tmp)
    http = _runner("default", tmp, prefer_http=True)
    out = {}
    for lat in (0, 100):
        _LAT["ms"] = lat
        i = [0]

        def corre(rr):
            i[0] += 1
            r = rr.run(receta, str(i[0]))
            assert r.ok, r.error
            return r
        assert corre(http).meta.get("fast_path"), "el fast-path no aplicó"
        tn = _median_ms(lambda: corre(nav), n=3, warmup=1)
        th = _median_ms(lambda: corre(http), n=7)
        out[f"latencia_{lat}ms"] = {"navegador_ms": round(tn, 1), "fastpath_ms": round(th, 1),
                                    "aceleracion_x": round(tn / th, 1) if th else None}
    _LAT["ms"] = 0
    return out


def bench_preset_fast(base):
    """F) ``Config()`` frente a ``Config.fast()`` en el runner real (retardo cortés 100-300 ms, 8 consultas al
    mismo dominio). Reporta ms por consulta y el riesgo del throttle adaptativo."""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="talos_bench_"))
    receta = _static_recipe(base)
    out = {}
    for nombre, preset in (("Config()", "default"), ("Config.fast()", "fast")):
        rr = _runner(preset, tmp)
        rr.talos.config.min_delay_ms, rr.talos.config.max_delay_ms = 100, 300
        tiempos = []
        for k in range(8):
            t0 = time.perf_counter()
            r = rr.run(receta, str(k))
            assert r.ok, r.error
            tiempos.append((time.perf_counter() - t0) * 1000)
        lim = getattr(rr.talos, "_rate_limiter", None)
        riesgo = round(max(lim._risk.values()), 2) if lim is not None and getattr(lim, "_risk", None) else None
        out[nombre] = {"mediana_ms": round(statistics.median(tiempos), 1), "total_8_ms": round(sum(tiempos), 1),
                       "primera_ms": round(tiempos[0], 1), "riesgo_final": riesgo,
                       "via_http": bool(r.meta.get("fast_path"))}
    a, b = out["Config()"]["total_8_ms"], out["Config.fast()"]["total_8_ms"]
    out["fast_vs_default"] = {"reduccion_pct": round(_pct(a, b)[0], 1), "aceleracion_x": round(_pct(a, b)[1], 1)}
    return out


def main():
    srv, base = _serve()
    print(f"Servidor local: {base}\n")
    resultados = {}

    resultados["D. Throttle adaptativo (determinista)"] = bench_throttle()
    resultados["C. Concurrencia por hilos vs serial"] = bench_concurrency(base)
    try:
        resultados["E. Fast-path HTTP (XPath) vs navegador"] = bench_fastpath_vs_browser(base)
        resultados["F. Config() frente a Config.fast()"] = bench_preset_fast(base)
    except Exception as e:  # noqa: BLE001
        resultados["(fast-path/preset)"] = {"error": f"no se pudo medir: {e!s:.200}"}
    try:
        resultados["A. Transporte directo vs navegador"] = bench_transport_vs_browser(base)
        resultados["B. Bloqueo de recursos"] = bench_resource_block(base)
    except Exception as e:  # noqa: BLE001
        resultados["(navegador)"] = {"error": f"no se pudo medir con Chromium: {e!s:.200}"}

    srv.shutdown()

    print("=" * 74)
    print("RESULTADOS  (medianas de reloj de pared; servidor local)")
    print("=" * 74)
    for nombre, r in resultados.items():
        print(f"\n{nombre}")
        for k, v in r.items():
            print(f"    {k:24} {v}")
    print("\n" + "=" * 74)
    return resultados


if __name__ == "__main__":
    main()
