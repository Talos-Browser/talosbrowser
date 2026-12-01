"""Costo por corrida de heal_frame y heal_fingerprint_lists encendidos frente a apagados, SIN cambios en el sitio
(el caso de todos los días: el selector sirve). Servidor local en 127.0.0.1 con puerto libre, Chromium real.
Corridas alternadas (on, off, on, off...) para repartir el ruido de la CPU compartida.
Uso: python bench/costo_flags.py [N]   (N corridas por lado; 30 por defecto)"""
import json
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import talos
from talos import Talos
from talos.config import Config, Headless
from talos.recipe import Field, Recipe

MARCO = """<body><h2>Resultado</h2><form onsubmit="return false"><input id="doc" name="documento"></form>
<button id="go" onclick="document.getElementById('est').textContent='DOC:'+document.getElementById('doc').value">Consultar</button>
<table><tr><th>Estado</th><td class="estado" id="est">VIGENTE</td></tr></table></body>"""
EXTERIOR = """<body><h1>Consulta</h1><iframe id="marco" title="Resultados" src="/marco"></iframe></body>"""
FILAS = "".join(f"<tr><td>EXP-{i:04d}</td><td>Asunto {i}</td><td>VIGENTE res. {4100 + i}</td></tr>" for i in range(40))
TABLA = f"""<body><h1>Expedientes</h1><table class="tabla"><thead><tr><th>Código</th><th>Asunto</th><th>Estado</th></tr>
</thead><tbody>{FILAS}</tbody></table></body>"""
PAGINAS = {"/": EXTERIOR, "/marco": MARCO, "/tabla": TABLA}


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        cuerpo = PAGINAS.get(self.path.split("?")[0], "<body>no</body>").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, *a):
        pass


def receta_frame(url):
    r = Recipe("consulta", start_url=url, identity="cuenta_a").goto(url)
    r.fill("Documento", "1234", selector="#doc", frame="#marco")
    r.click("Consultar", selector="#go", frame="#marco")
    r.fields.append(Field("estado", selector=".estado", frame="#marco"))
    return r


def receta_listas(url):
    r = Recipe("expedientes", start_url=url + "tabla", identity="cuenta_a").goto(url + "tabla")
    for i, n in enumerate(("codigo", "asunto", "estado"), 1):
        r.fields.append(Field(n, selector=f"table.tabla tbody tr td:nth-child({i})", many=True))
    return r


def cfg(tmp, **kw):
    return Config(storage_dir=Path(tmp) / "perfiles", evidence_dir=Path(tmp) / "ev", headless=Headless.NEW,
                  min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=8000, **kw)


def medir(nombre, hacer, flag, n):
    tiempos = {True: [], False: []}
    with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
        ts = {True: Talos(config=cfg(a, **{flag: True})), False: Talos(config=cfg(b, **{flag: False}))}
        for v in (True, False):
            for _ in range(3):                                         # calentar y aprender huellas
                r = ts[v].run_recipe(hacer(), query="1")
                assert r.ok, (nombre, v, r.error)
        for i in range(n):
            for v in ((True, False) if i % 2 == 0 else (False, True)):
                t0 = time.perf_counter()
                r = ts[v].run_recipe(hacer(), query="1")
                tiempos[v].append((time.perf_counter() - t0) * 1000)
                assert r.ok, (nombre, v, r.error)
        datos = {v: ts[v].run_recipe(hacer(), query="1").data for v in (True, False)}
    on, off = tiempos[True], tiempos[False]
    dif = [x - y for x, y in zip(on, off)]
    return {"caso": nombre, "flag": flag, "n": n,
            "mediana_on_ms": round(statistics.median(on), 1), "mediana_off_ms": round(statistics.median(off), 1),
            "mediana_dif_ms": round(statistics.median(dif), 1),
            "p90_on_ms": round(sorted(on)[int(0.9 * n) - 1], 1), "p90_off_ms": round(sorted(off)[int(0.9 * n) - 1], 1),
            "mismos_datos": datos[True] == datos[False]}


def main():
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    print("talos:", talos.__file__)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    try:
        res = [medir("iframe (2 pasos + 1 campo en el frame)", lambda: receta_frame(url), "heal_frame", n),
               medir("tabla (3 campos many, 40 filas)", lambda: receta_listas(url), "heal_fingerprint_lists", n)]
    finally:
        srv.shutdown()
    print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
