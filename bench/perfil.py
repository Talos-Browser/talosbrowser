"""Perfil de TIEMPO de Talos: dónde se va el tiempo de pared y cuánto es sobrecosto de Talos (no de Chromium).

Servidor LOCAL en 127.0.0.1 (puerto libre) con latencia inyectada por petición. Para cada etapa, mediana de N
repeticiones (``--reps``, default 10) con ``time.perf_counter``, a latencia 0 y a 50 ms (``--lat``). Anota la carga
de CPU del SISTEMA durante cada etapa (psutil): el servidor es compartido, así que compare RAZONES antes/después
dentro de la misma tanda, no milisegundos sueltos.

    .venv/Scripts/python.exe bench/perfil.py                       # todas las etapas, latencias 0 y 50
    .venv/Scripts/python.exe bench/perfil.py --reps 10 --json out.json
    .venv/Scripts/python.exe bench/perfil.py --etapas start,lease --lat 0 --desglose
    .venv/Scripts/python.exe bench/perfil.py --etapas lease --cprofile    # cProfile (top por tiempo propio)

Etapas: start, ctx_off, ctx_on (abrir+cerrar context() con perfil persistente sin/con persist_session_cookies),
goto (primer goto de un contexto nuevo), lease (SessionHost.lease entrar/salir), lease_login (préstamo con la
sesión vencida: confirmar + iniciar sesión), check_http, download, receta
(RecipeRunner, 4 pasos + extracción), fastpath (prefer_http), read.

``--desglose`` reparte entrada y salida de ``lease`` en sus partes (cierre del contexto, sincronización de cookies,
almacén, candados). Para comparar ANTES/DESPUÉS: ``git stash`` no; use una copia del commit viejo (``git worktree add``) y corra el mismo
script con ``PYTHONPATH=<raíz de esa copia>`` (el script lo confirma imprimiendo ``talos.__file__``).
"""
from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))      # el código del árbol donde vive este script, no uno instalado

_LAT = {"ms": 0}
_ARCHIVO = b"%PDF-1.4\n" + b"x" * 60000

_PAGINA = """<!doctype html><html><head><meta charset=utf-8><title>perfil</title></head><body>
<h1>Consulta</h1><input id="q" name="q"><button id="go" onclick="
document.getElementById('res').textContent='VIGENTE '+document.getElementById('q').value">Consultar</button>
<div id="res">-</div></body></html>"""

_ARTICULO = ("<!doctype html><html><head><meta charset=utf-8><title>Articulo</title></head><body><main><h1>Titulo"
             "</h1>" + "<p>Parrafo de prueba con <a href='/x'>un enlace</a> y texto suficiente.</p>" * 40 +
             "</main></body></html>")


class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        return

    def _send(self, body, ctype="text/html; charset=utf-8", cookie=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:  # noqa: BLE001
            pass

    def do_GET(self):
        time.sleep(_LAT["ms"] / 1000.0)
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            self._send(_PAGINA, cookie="sid=abc123; Path=/; HttpOnly")
        elif u.path == "/check":
            self._send("<html><body>Panel de la cuenta</body></html>", cookie="sid=abc123; Path=/")
        elif u.path == "/panel":                   # área privada: sin la cookie ok=1 manda al inicio de sesión
            if "ok=1" in (self.headers.get("Cookie") or ""):
                self._send("<html><body>Panel privado</body></html>")
            else:
                self.send_response(302)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.end_headers()
        elif u.path == "/login":
            self._send("<html><body>Inicie sesion</body></html>")
        elif u.path == "/dologin":
            self._send("<html><body>listo</body></html>", cookie="ok=1; Path=/")
        elif u.path == "/file":
            self._send(_ARCHIVO, "application/pdf")
        elif u.path == "/static":
            doc = (q.get("doc") or ["0"])[0]
            self._send("<!doctype html><html><head><meta charset=utf-8></head><body><table>"
                       f"<tr><th>Documento</th><td>{doc}</td></tr><tr><th>Estado</th><td>VIGENTE</td></tr>"
                       "</table></body></html>")
        elif u.path == "/articulo":
            self._send(_ARTICULO)
        else:
            self.send_error(404)


def _servir():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# ---------------------------------------------------------------------------------------------------------------
class _Carga:
    """Muestrea la CPU del sistema mientras dura una etapa (psutil; sin psutil, ``None``)."""

    def __init__(self):
        self.muestras: list = []
        self._stop = threading.Event()
        self._t = None

    def __enter__(self):
        try:
            import psutil
        except Exception:  # noqa: BLE001
            return self
        psutil.cpu_percent(None)

        def _loop():
            while not self._stop.wait(0.25):
                self.muestras.append(psutil.cpu_percent(None))
        self._t = threading.Thread(target=_loop, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *e):
        self._stop.set()
        if self._t:
            self._t.join(1)

    def resumen(self):
        if not self.muestras:
            return {"cpu_media": None, "cpu_max": None}
        return {"cpu_media": round(statistics.mean(self.muestras), 1), "cpu_max": round(max(self.muestras), 1)}


def _med(xs):
    return round(statistics.median(xs), 1) if xs else None


def _tiempo(fn, reps, warmup=1):
    for _ in range(warmup):
        fn()
    xs = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        xs.append((time.perf_counter() - t0) * 1000)
    return xs


class _Cron:
    """Acumula tiempo inclusivo por función envuelta (para ``--desglose``)."""

    def __init__(self):
        self.t: dict = {}
        self.n: dict = {}
        self._undo: list = []

    def envolver(self, obj, attr, nombre):
        orig = getattr(obj, attr)
        cron = self

        def w(*a, **k):
            t0 = time.perf_counter()
            try:
                return orig(*a, **k)
            finally:
                cron.t.setdefault(nombre, []).append((time.perf_counter() - t0) * 1000)
        setattr(obj, attr, w)
        self._undo.append((obj, attr, orig))

    def deshacer(self):
        for obj, attr, orig in reversed(self._undo):
            setattr(obj, attr, orig)
        self._undo.clear()

    def por_corrida(self, reps):
        return {k: round(sum(v) / max(1, reps), 1) for k, v in sorted(self.t.items(), key=lambda kv: -sum(kv[1]))}


# ---------------------------------------------------------------------------------------------------------------
_EXTRA_CFG: dict = {}      # --cfg k=v,...: campos extra de Config (p. ej. reuse_driver=1) solo en la corrida "después"


def _cfg(tmp: Path, **kw):
    from talos import Config
    kw = {**{k: v for k, v in _EXTRA_CFG.items() if k != "confirm_wait"}, **kw}   # confirm_wait es de SessionHost
    return Config(evidence_dir=tmp / "ev", storage_dir=tmp / "pf", min_delay_ms=0, max_delay_ms=0, **kw)


def et_start(base, reps, tmp, **_):
    from talos.browser import TalosBrowser
    xs, ys = [], []
    for _i in range(reps + 1):
        b = TalosBrowser(_cfg(tmp))
        t0 = time.perf_counter()
        b.start()
        t1 = time.perf_counter()
        b.stop()
        t2 = time.perf_counter()
        if _i:
            xs.append((t1 - t0) * 1000)
            ys.append((t2 - t1) * 1000)
    return {"start_ms": _med(xs), "stop_ms": _med(ys)}


def _ctx_etapa(base, reps, tmp, persist, goto_tambien=False, desglose=False):
    from talos.browser import TalosBrowser
    cron = _Cron()
    if desglose:
        _parchear(cron)
    b = TalosBrowser(_cfg(tmp, persist_session_cookies=persist)).start()
    ab, pg, g1, g2, ce = [], [], [], [], []
    try:
        ident = "perfil-ctx-on" if persist else "perfil-ctx-off"
        for i in range(reps + 1):
            t0 = time.perf_counter()
            cm = b.context(ident)
            ctx = cm.__enter__()
            t1 = time.perf_counter()
            page = ctx.new_page()
            t2 = time.perf_counter()
            if goto_tambien:
                page.goto(base + "/")
                t3 = time.perf_counter()
                page.goto(base + "/")
                t4 = time.perf_counter()
            else:
                t3 = t4 = t2
            t5 = time.perf_counter()
            cm.__exit__(None, None, None)
            t6 = time.perf_counter()
            if i:
                ab.append((t1 - t0) * 1000)
                pg.append((t2 - t1) * 1000)
                g1.append((t3 - t2) * 1000)
                g2.append((t4 - t3) * 1000)
                ce.append((t6 - t5) * 1000)
    finally:
        cron.deshacer()
        b.stop()
    out = {"abrir_ms": _med(ab), "new_page_ms": _med(pg), "cerrar_ms": _med(ce)}
    if desglose:
        out["desglose_ms_por_corrida"] = cron.por_corrida(reps + 1)
    out["abrir_cerrar_ms"] = round(out["abrir_ms"] + out["cerrar_ms"], 1)
    if goto_tambien:
        out["goto1_ms"], out["goto2_ms"] = _med(g1), _med(g2)
    return out


def et_ctx_off(base, reps, tmp, desglose=False, **_):
    return _ctx_etapa(base, reps, tmp, False, desglose=desglose)


def et_ctx_on(base, reps, tmp, desglose=False, **_):
    return _ctx_etapa(base, reps, tmp, True, desglose=desglose)


def et_goto(base, reps, tmp, **_):
    return _ctx_etapa(base, reps, tmp, False, goto_tambien=True)


def _parchear(cron):
    """Envuelve con cronómetro las piezas de Talos y Playwright que interesan al desglose."""
    import talos.account as A
    import talos.browser as B
    from playwright.sync_api import BrowserContext
    cron.envolver(A.SessionHost, "_sync", "sync_cookies(total)")
    cron.envolver(A.SessionHost, "_ensure", "ensure(http+adopt)")
    cron.envolver(A.SessionHost, "_open_slot", "abrir_puesto(contexto)")
    cron.envolver(A._AccountStore, "transact", "almacen.transact")
    cron.envolver(A._AccountStore, "read", "almacen.read")
    cron.envolver(A, "_leer_contexto", "leer_cookies_contexto")
    cron.envolver(A, "_close_quiet", "cerrar_pagina")
    cron.envolver(B.ProfileLock, "acquire", "candado.acquire")
    cron.envolver(B.ProfileLock, "release", "candado.release")
    cron.envolver(BrowserContext, "close", "ctx.close(Chromium)")
    cron.envolver(B.SessionCookieKeeper, "save", "keeper.save")
    cron.envolver(B.SessionCookieKeeper, "restore", "keeper.restore")


def et_lease(base, reps, tmp, desglose=False, **_):
    from talos.browser import TalosBrowser
    from talos.account import SessionHost
    b = TalosBrowser(_cfg(tmp)).start()
    host = SessionHost("perfil", storage_dir=tmp / "pf", check_url=base + "/check", login_when="url:/login",
                       max_concurrent=1)
    # Cuenta con sesión guardada: el almacén ya tiene cookies y la comprobación HTTP responde que sirve.
    host.adopt_session([{"name": "sid", "value": "abc123", "domain": "127.0.0.1", "path": "/", "expires": -1,
                         "httpOnly": False, "secure": False, "sameSite": "Lax"}])
    cron = _Cron()
    if desglose:
        _parchear(cron)
    ent, sal = [], []
    try:
        for i in range(reps + 1):
            cm = host.lease(b)
            t0 = time.perf_counter()
            ls = cm.__enter__()
            t1 = time.perf_counter()
            ls.page.goto(base + "/")
            t2 = time.perf_counter()
            cm.__exit__(None, None, None)
            t3 = time.perf_counter()
            if i == 0 and desglose:
                cron.t.clear()
            if i:
                ent.append((t1 - t0) * 1000)
                sal.append((t3 - t2) * 1000)
    finally:
        cron.deshacer()
        host.close()
        b.stop()
    out = {"entrar_ms": _med(ent), "salir_ms": _med(sal)}
    if desglose:
        out["desglose_ms_por_corrida"] = cron.por_corrida(reps)
    return out


def et_lease_login(base, reps, tmp, **_):
    """Préstamo con la sesión VENCIDA: la comprobación HTTP dice «no», el navegador lo confirma, se inicia sesión
    y se vuelve a confirmar (dos esperas ``networkidle``). Mide cuánto cuesta renovar la sesión."""
    from talos.browser import TalosBrowser
    from talos.account import SessionHost
    b = TalosBrowser(_cfg(tmp)).start()
    host = SessionHost("perfil-login", storage_dir=tmp / "pf", check_url=base + "/panel", login_when="url:/login",
                       login=lambda page: page.goto(base + "/dologin"), max_concurrent=1,
                       **({"confirm_wait": _EXTRA_CFG["confirm_wait"]} if "confirm_wait" in _EXTRA_CFG else {}))
    vieja = [{"name": "ok", "value": "0", "domain": "127.0.0.1", "path": "/", "expires": -1,
              "httpOnly": False, "secure": False, "sameSite": "Lax"}]
    xs = []
    try:
        for i in range(reps + 1):
            host.adopt_session(vieja)
            t0 = time.perf_counter()
            with host.lease(b):
                pass
            if i:
                xs.append((time.perf_counter() - t0) * 1000)
        assert host.logins >= reps, host.logins
    finally:
        host.close()
        b.stop()
    return {"lease_con_login_ms": _med(xs)}


def et_check_http(base, reps, tmp, **_):
    from talos.cookiesession import TalosSession
    from talos.sessioncheck import check_http
    regs = [{"name": "sid", "value": "abc123", "domain": "127.0.0.1", "path": "/", "expires": -1,
             "httpOnly": False, "secure": False, "sameSite": "Lax"}]

    def una():
        r = check_http(TalosSession(list(regs)), base + "/check", login_when="url:/login")
        assert r is True, r
    return {"check_http_ms": _med(_tiempo(una, reps))}


def et_download(base, reps, tmp, **_):
    from talos.cookiesession import TalosSession
    from talos.download import download
    d = tmp / "descargas"
    d.mkdir(exist_ok=True)

    def una():
        r = download(TalosSession([]), base + "/file", d, overwrite=True)
        assert r.ok, r
    return {"download_60KB_ms": _med(_tiempo(una, reps))}


def _receta(base):
    from talos.recipe import Recipe
    r = Recipe("perfil", start_url=base + "/")
    r.goto(base + "/").fill("Consulta", "{query}", selector="#q").click("Consultar", selector="#go")
    r.wait("#res").add_field("estado", selector="#res", optional=False)
    return r


def et_receta(base, reps, tmp, **_):
    from talos import RecipeRunner, Talos
    rr = RecipeRunner(Talos(config=_cfg(tmp)))
    receta = _receta(base)
    i = [0]

    def una():
        i[0] += 1
        r = rr.run(receta, str(i[0]))
        assert r.ok, r.error
    return {"receta_4pasos_ms": _med(_tiempo(una, reps))}


def et_fastpath(base, reps, tmp, **_):
    from talos import RecipeRunner, Talos
    from talos.recipe import Field, Recipe
    xp = "xpath=//th[normalize-space(.)='{}']/following-sibling::td[1]"
    rec = Recipe(name="perfil_static", start_url=base + "/static?doc={query}",
                 fields=[Field(name="documento", selector=xp.format("Documento"), optional=False),
                         Field(name="estado", selector=xp.format("Estado"), optional=False)]
                 ).goto(base + "/static?doc={query}")
    rr = RecipeRunner(Talos(config=_cfg(tmp, prefer_http=True)))
    i = [0]

    def una():
        i[0] += 1
        r = rr.run(rec, str(i[0]))
        assert r.ok and r.meta.get("fast_path"), r.error
    return {"fastpath_ms": _med(_tiempo(una, reps))}


def et_read(base, reps, tmp, **_):
    from talos import Talos
    t = Talos(config=_cfg(tmp))

    def una():
        r = t.read(base + "/articulo")
        assert r.markdown, r
    return {"read_http_ms": _med(_tiempo(una, reps))}


ETAPAS = {"start": et_start, "ctx_off": et_ctx_off, "ctx_on": et_ctx_on, "goto": et_goto, "lease": et_lease,
          "lease_login": et_lease_login, "check_http": et_check_http, "download": et_download, "receta": et_receta, "fastpath": et_fastpath,
          "read": et_read}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reps", type=int, default=10)
    ap.add_argument("--lat", default="0,50", help="latencias del servidor en ms, separadas por coma")
    ap.add_argument("--etapas", default=",".join(ETAPAS))
    ap.add_argument("--desglose", action="store_true")
    ap.add_argument("--cprofile", action="store_true", help="cProfile por etapa: top 14 por tiempo propio")
    ap.add_argument("--json", default=None)
    ap.add_argument("--cfg", default="", help="campos extra de Config, p. ej. reuse_driver=1,fast_resolve=1")
    a = ap.parse_args()
    for par in filter(None, a.cfg.split(",")):
        k, v = par.split("=", 1)
        _EXTRA_CFG[k.strip()] = {"1": True, "0": False, "true": True, "false": False}.get(v.strip().lower(),
                                                                                         v.strip())

    import talos
    print(f"talos: {talos.__file__}")
    print(f"reps={a.reps}  etapas={a.etapas}  lat={a.lat}  cfg={_EXTRA_CFG or '-'}")
    srv, base = _servir()
    res: dict = {"talos": talos.__file__, "reps": a.reps, "resultados": {}}
    try:
        for lat in [int(x) for x in a.lat.split(",")]:
            _LAT["ms"] = lat
            for nombre in a.etapas.split(","):
                tmp = Path(tempfile.mkdtemp(prefix="talos_perfil_"))
                pr = cProfile.Profile() if a.cprofile else None
                t0 = time.perf_counter()
                try:
                    with _Carga() as carga:
                        if pr:
                            pr.enable()
                        out = ETAPAS[nombre](base, a.reps, tmp, desglose=a.desglose)
                        if pr:
                            pr.disable()
                except Exception as exc:  # noqa: BLE001
                    out = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
                    carga = _Carga()
                out.update(carga.resumen())
                out["etapa_total_s"] = round(time.perf_counter() - t0, 1)
                res["resultados"][f"{nombre}@{lat}ms"] = out
                print(f"[{nombre} @ {lat} ms] {json.dumps(out, ensure_ascii=False)}", flush=True)
                if pr:
                    s = io.StringIO()
                    pstats.Stats(pr, stream=s).sort_stats("tottime").print_stats(14)
                    print(s.getvalue())
    finally:
        srv.shutdown()
    if a.json:
        Path(a.json).write_text(json.dumps(res, indent=1, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
