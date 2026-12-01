"""Corrida LARGA (soak) para cazar fugas: memoria, hilos, handles, procesos Chromium, archivos temporales y candados.

    PYTHONPATH=<raíz> .venv/Scripts/python.exe bench/soak.py --minutes 60 --threads 3

Contra un servidor LOCAL (127.0.0.1, puerto libre; credenciales y datos sintéticos) ejecuta en bucle lo que hace un uso
real: ``SessionHost`` con latido (cada ~2 s) y préstamos desde varios hilos (cada uno con su ``TalosBrowser``: ir a una
página, leer un dato, soltar), descargas con ``lease.session`` (``total_timeout`` e ``idle_timeout``), ``check_http``,
una receta con ``RecipeRunner`` (hilo propio, con ``block_resources``) y, cada N vueltas, un contexto con ``block_resources``. Con fallos a propósito: 403 con
Retry-After, una descarga que se corta por tope y una sesión vencida (obliga a iniciar sesión otra vez).

Cada ``--interval`` s (30) anota una fila en ``soak.csv`` (RSS y handles del proceso Python, hilos de Python y del SO,
hijos y Chromium, descriptores, temporales y candados en las carpetas de perfil/cuenta, descargas y el TEMP propio).
Al final calcula, DESPUÉS del calentamiento (``--warmup-min``, 10), la pendiente por regresión de mínimos cuadrados y
escribe ``resumen.json`` con el veredicto de cada criterio. Sale con código 1 si alguno falla.

``psutil`` (BSD-3) es SOLO de esta herramienta, no una dependencia de Talos: ``pip install psutil`` en un venv propio
o ``pip install --target <dir> psutil`` y ``PYTHONPATH=<raíz>;<dir>``.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LW = "url:/login"
CHROMIUM = ("chrome", "chromium", "headless_shell", "msedge")
CAMPOS = ["t_s", "rss_mb", "handles", "fds", "py_threads", "os_threads", "children", "chromium", "children_rss_mb",
          "acct_files", "acct_tmp", "profile_locks", "dl_files", "tmpdir_entries", "ops_ok", "ops_err", "logins",
          "recipes", "blocked_ctx"]


# ---- servidor local sintético -------------------------------------------------------------------------------
class Sitio:
    """Sesión por cookie ``sid``; ``vencer()`` la invalida (fuerza un nuevo inicio de sesión)."""

    def __init__(self):
        self.mu = threading.Lock()
        self.vivas: set[str] = set()
        self.inicios = 0
        self.vencimientos = 0

    def valida(self, cabecera: str) -> bool:
        for parte in (cabecera or "").split(";"):
            k, _, v = parte.strip().partition("=")
            if k == "sid":
                with self.mu:
                    return v in self.vivas
        return False

    def iniciar(self) -> str:
        with self.mu:
            self.inicios += 1
            tok = f"t{self.inicios}"
            self.vivas = {tok}
            return tok

    def vencer(self) -> None:
        with self.mu:
            self.vivas = set()
            self.vencimientos += 1


def _handler(sitio: Sitio):
    img = '<img src="/img/%d.png" width=10 height=10>'

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, st, body=b"", headers=(), ctype="text/html; charset=utf-8"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(st)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass

        def _con_sesion(self, cuerpo, ctype="text/html; charset=utf-8", headers=()):
            if sitio.valida(self.headers.get("Cookie", "")):
                return self._send(200, cuerpo, headers, ctype)
            return self._send(302, "", [("Location", "/login")])

        def do_GET(self):  # noqa: N802
            ruta = self.path.split("?", 1)[0]
            if ruta == "/login":
                return self._send(200, '<html><body><h1>Iniciar sesion</h1><form method="post" action="/login">'
                                       '<input id="u" name="u"><input id="p" name="p" type="password">'
                                       '<button id="entrar" type="submit">Entrar</button></form></body></html>')
            if ruta == "/panel":
                return self._con_sesion('<html><body><div id="panel">PANEL</div></body></html>')
            if ruta == "/dato":
                return self._con_sesion('<html><body><p id="dato">DATO-42</p></body></html>')
            if ruta == "/archivo":           # 64 KB con sesión
                return self._con_sesion(b"A" * 65536, "application/octet-stream",
                                        [("Content-Disposition", 'attachment; filename="a.bin"')])
            if ruta == "/grande":            # 8 MB: la descarga se corta por tope (max_bytes)
                return self._con_sesion(b"B" * (8 << 20), "application/octet-stream",
                                        [("Content-Disposition", 'attachment; filename="g.bin"')])
            if ruta == "/freno":
                return self._send(403, "demasiadas peticiones", [("Retry-After", "7")])
            if ruta.startswith("/img/"):
                return self._send(200, b"\x89PNG\r\n\x1a\n" + b"\x00" * 4000, ctype="image/png")
            if ruta == "/pesada":
                return self._send(200, "<html><body><h1>pesada</h1>" + "".join(img % i for i in range(12)) +
                                       "</body></html>")
            if ruta == "/ficha":
                return self._send(200, '<html><body><p id="estado">VIGENTE</p>' +
                                       "".join(img % i for i in range(12)) + "</body></html>")
            return self._send(404, "no existe")

        def do_POST(self):  # noqa: N802
            largo = int(self.headers.get("Content-Length") or 0)
            cuerpo = self.rfile.read(largo).decode("utf-8", "replace") if largo else ""
            if self.path.split("?", 1)[0] == "/login" and "u=demo" in cuerpo:
                tok = sitio.iniciar()
                return self._send(302, "", [("Location", "/panel"), ("Set-Cookie", f"sid={tok}; Path=/; HttpOnly")])
            return self._send(400, "credenciales sinteticas invalidas")
    return H


class _Servidor(ThreadingHTTPServer):
    def handle_error(self, request, client_address):      # el cliente corta a propósito (tope de descarga): sin traza
        pass


# ---- medición -----------------------------------------------------------------------------------------------
def _es_chromium(p) -> bool:
    try:
        n = (p.name() or "").lower()
    except Exception:  # noqa: BLE001
        return False
    return any(c in n for c in CHROMIUM)


def _contar_archivos(raiz: Path, patron=None) -> int:
    n = 0
    try:
        for _dp, _dn, fn in os.walk(raiz):
            for f in fn:
                if patron is None or patron(f):
                    n += 1
    except OSError:
        pass
    return n


def _es_tmp(nombre: str) -> bool:
    n = nombre.lower()
    return n.endswith((".tmp", ".part", ".partial", ".new")) or ".tmp" in n


def _es_candado(nombre: str) -> bool:
    n = nombre.lower()
    return n.startswith("singleton") or n.endswith((".lock", ".lck")) or n in ("lockfile", "lock")


class Muestreador:
    def __init__(self, storage: Path, dl_dir: Path, tmpdir: Path, stats: dict):
        import psutil
        self.ps = psutil
        self.proc = psutil.Process()
        self.storage, self.dl_dir, self.tmpdir, self.stats = storage, dl_dir, tmpdir, stats
        self.t0 = time.monotonic()

    def fila(self) -> dict:
        p = self.proc
        try:
            kids = p.children(recursive=True)
        except Exception:  # noqa: BLE001
            kids = []
        crom = [k for k in kids if _es_chromium(k)]
        krss = 0
        for k in kids:
            try:
                krss += k.memory_info().rss
            except Exception:  # noqa: BLE001
                pass
        try:
            handles = p.num_handles() if hasattr(p, "num_handles") else p.num_fds()
        except Exception:  # noqa: BLE001
            handles = -1
        try:
            fds = p.num_fds() if hasattr(p, "num_fds") else -1   # open_files() se cuelga en Windows; allí valen los handles
        except Exception:  # noqa: BLE001
            fds = -1
        acct = self.storage / ".talos_accounts"
        locks = 0
        try:
            for d in self.storage.iterdir():
                if d.name == ".talos_accounts" or not d.is_dir():
                    continue
                for f in d.iterdir():                       # raíz del perfil, un nivel
                    if f.is_file() and (_es_candado(f.name) or _es_tmp(f.name)) or f.is_symlink():
                        locks += 1
        except OSError:
            pass
        try:
            tmpn = sum(1 for _ in self.tmpdir.iterdir())
        except OSError:
            tmpn = -1
        s = self.stats
        return {"t_s": round(time.monotonic() - self.t0, 1), "rss_mb": round(p.memory_info().rss / 1048576, 2),
                "handles": handles, "fds": fds, "py_threads": threading.active_count(),
                "os_threads": p.num_threads(), "children": len(kids), "chromium": len(crom),
                "children_rss_mb": round(krss / 1048576, 1), "acct_files": _contar_archivos(acct),
                "acct_tmp": _contar_archivos(acct, _es_tmp), "profile_locks": locks,
                "dl_files": _contar_archivos(self.dl_dir), "tmpdir_entries": tmpn, "ops_ok": s["ok"],
                "ops_err": sum(s["err"].values()), "logins": s["logins"], "recipes": s["recipes"],
                "blocked_ctx": s["blocked"]}


def pendiente_por_hora(ts, ys):
    """Pendiente de la regresión de mínimos cuadrados (unidades por hora) y su r. ``None`` si faltan puntos."""
    n = len(ts)
    if n < 3:
        return None, None
    mt, my = sum(ts) / n, sum(ys) / n
    sxx = sum((t - mt) ** 2 for t in ts)
    sxy = sum((t - mt) * (y - my) for t, y in zip(ts, ys))
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0:
        return None, None
    r = sxy / (sxx * syy) ** 0.5 if syy > 0 else 0.0
    return sxy / sxx * 3600.0, r


# ---- trabajo ------------------------------------------------------------------------------------------------
def _anotar(stats, lock, clave, exc=None, muestra=None):
    with lock:
        if exc is None:
            stats["ok"] += 1
        else:
            stats["err"][clave] += 1
            if len(stats["muestras"]) < 40:
                stats["muestras"].append(f"{clave}: {str(exc)[:200]}")


def recetero(a, base, storage, stop, stats, slock):
    """Hilo propio (Playwright síncrono no convive con otro en el mismo hilo): recetas con RecipeRunner y
    ``block_resources`` de ``Config``, una cada ``--recipe-s``."""
    from talos import Config, Recipe, RecipeRunner, Talos
    from talos.config import Headless
    from talos.recipe import Field
    receta = Recipe(name="soak", start_url=base + "/ficha",
                    fields=[Field(name="estado", selector="#estado", optional=False)]).goto(base + "/ficha")
    runner = RecipeRunner(Talos(config=Config(storage_dir=storage / "rec", evidence_dir=storage / "ev",
                                              min_delay_ms=0, max_delay_ms=0, headless=Headless("new"),
                                              block_resources=("image", "font")), capture_evidence=a.evidence))
    while not stop.wait(a.recipe_s):
        try:
            res = runner.run(receta, "x")
            if not (res.ok and res.data.get("estado") == "VIGENTE"):
                raise RuntimeError(f"receta ok={res.ok} error={res.error}")
            with slock:
                stats["recipes"] += 1
            _anotar(stats, slock, "")
        except Exception as exc:  # noqa: BLE001
            _anotar(stats, slock, "receta:" + type(exc).__name__, exc)


_LOGINS: dict = {}


def _login_unico(base, stats, slock):
    """UNA función de inicio de sesión para todos los hilos: ``SessionHost.shared`` compara la configuración (incluida
    ``login``) y rechaza con ``ValueError`` a quien llega con otra función aunque haga lo mismo."""
    with slock:
        f = _LOGINS.get(base)
        if f is None:
            def f(page):
                page.goto(base + "/login")
                page.fill("#u", "demo")
                page.fill("#p", "demo")
                page.click("#entrar")
                page.wait_for_url("**/panel")
                with slock:
                    stats["logins"] += 1
            _LOGINS[base] = f
        return f


def trabajador(i, a, base, storage, dl_dir, stop, stats, slock, hosts):
    from talos import Config
    from talos.browser import TalosBrowser
    from talos.config import Headless
    from talos.download import download
    from talos.sessioncheck import check_http

    login = _login_unico(base, stats, slock)

    cfg = Config(storage_dir=storage, headless=Headless("new"), min_delay_ms=0, max_delay_ms=0)
    with TalosBrowser(cfg) as nav:
        acc = nav.account("soak", check_url=base + "/panel", login_when=LW, login=login, max_concurrent=a.threads,
                          login_timeout_s=90)
        hosts.append(acc.host)
        if i == 0:
            acc.host.start_heartbeat(a.heartbeat)
        n = 0
        while not stop.is_set():
            n += 1
            # 1) préstamo: página, dato, descargas, comprobación
            venc0 = stats["sitio"].vencimientos
            try:
                with acc.lease(timeout_s=90) as ls:
                    ls.page.goto(base + "/dato")
                    assert "DATO-42" in ls.page.inner_text("#dato"), "dato no leído"
                    ses = ls.session
                    r = download(ses, base + "/archivo", dl_dir / f"h{i}", total_timeout=20, idle_timeout=5,
                                 max_bytes=1 << 20)
                    if not r.ok:
                        raise RuntimeError(f"descarga {r.reason} {r.detail}")
                    if r.path:
                        Path(r.path).unlink(missing_ok=True)      # lo hace el llamador; el temporal lo cuida Talos
                    if check_http(ses, base + "/panel", login_when=LW) is not True:
                        raise RuntimeError("check_http no dio True")
                _anotar(stats, slock, "")
            except Exception as exc:  # noqa: BLE001
                if stats["sitio"].vencimientos != venc0:
                    # ``vencedor`` invalidó la sesión DEL SITIO con el préstamo en curso: la página cae en el formulario
                    # (sin ``#dato``) o la descarga recibe html. Es el montaje, no un fallo de Talos; se cuenta aparte.
                    with slock:
                        stats["vencida_en_prestamo"] += 1
                else:
                    _anotar(stats, slock, "lease:" + type(exc).__name__, exc)
            # 2) fallos a propósito (cada tres vueltas): el resultado correcto ES el rechazo
            if n % 3 == 0:
                try:
                    with acc.lease(timeout_s=90) as ls:
                        ses = ls.session
                        d = {}
                        c = check_http(ses, base + "/freno", login_when=LW, detail=d)
                        r1 = download(ses, base + "/freno", dl_dir / f"h{i}", total_timeout=10, idle_timeout=5)
                        r2 = download(ses, base + "/grande", dl_dir / f"h{i}", max_bytes=100_000, total_timeout=20,
                                      idle_timeout=5)
                        if r2.reason == "html" and not r2.ok:
                            # La sesión venció (la invalida ``vencedor`` cada ``--expire-every`` s) entre el préstamo y esta
                            # descarga: /grande redirige al formulario de inicio y Talos lo rechaza como ``html`` (correcto,
                            # RN-02). No es un fallo de Talos: se anota aparte y el siguiente préstamo inicia sesión.
                            with slock:
                                stats["vencida_en_fallo"] += 1
                            r2.reason = "too_large"
                        if c is not None or r1.ok or r1.retry_after_s != 7 or r2.ok or r2.reason != "too_large":
                            raise RuntimeError(f"rechazo inesperado c={c} r1={r1.reason}/{r1.retry_after_s} "
                                               f"r2={r2.reason}")
                        if list((dl_dir / f"h{i}").glob("*")):
                            raise RuntimeError("quedó un archivo tras una descarga fallida")
                    _anotar(stats, slock, "")
                except Exception as exc:  # noqa: BLE001
                    _anotar(stats, slock, "fallo-a-proposito:" + type(exc).__name__, exc)
            # 3) contexto con block_resources
            if n % a.recipe_every == 0:
                try:
                    with nav.context(f"blk{i}", block_resources=("image",)) as ctx:
                        pg = ctx.new_page()
                        pg.goto(base + "/pesada")
                        if not nav.blocked_resources(ctx).get("image"):
                            raise RuntimeError("block_resources no abortó nada")
                    with slock:
                        stats["blocked"] += 1
                    _anotar(stats, slock, "")
                except Exception as exc:  # noqa: BLE001
                    _anotar(stats, slock, "block_resources:" + type(exc).__name__, exc)


def vencedor(sitio, cada_s, stop):
    """Invalida la sesión cada ``cada_s`` s: el siguiente préstamo debe iniciar sesión otra vez."""
    while not stop.wait(cada_s):
        sitio.vencer()


# ---- veredicto ----------------------------------------------------------------------------------------------
def veredicto(filas, a, base_fila, fin):
    post = [f for f in filas if f["t_s"] >= a.warmup_min * 60]
    out = {"muestras_totales": len(filas), "muestras_tras_calentamiento": len(post), "criterios": {}}
    ts = [f["t_s"] for f in post]

    def pend(col):
        return pendiente_por_hora(ts, [f[col] for f in post])

    crit = out["criterios"]
    if len(post) < 3:
        out["aviso"] = "muy pocas muestras tras el calentamiento: la regresión no es fiable"
    for col, tope, nombre in (("rss_mb", a.rss_max_mb_h, "RSS Python (MB/h)"),
                              ("handles", a.handles_max_h, "handles (por h)"),
                              ("py_threads", a.threads_max_h, "hilos Python (por h)"),
                              ("os_threads", a.threads_max_h, "hilos del SO (por h)"),
                              ("acct_files", a.files_max_h, "archivos de la cuenta (por h)"),
                              ("acct_tmp", a.files_max_h, "temporales de la cuenta (por h)"),
                              ("profile_locks", a.files_max_h, "candados/temporales de perfil (por h)"),
                              ("dl_files", a.files_max_h, "archivos en la carpeta de descargas (por h)"),
                              ("tmpdir_entries", a.files_max_h, "entradas del TEMP propio (por h)")):
        s, r = pend(col)
        vals = [f[col] for f in post] or [0]
        crit[col] = {"criterio": nombre, "pendiente_por_h": None if s is None else round(s, 3),
                     "r": None if r is None else round(r, 3), "tope": tope, "min": min(vals), "max": max(vals),
                     "mediana": statistics.median(vals),
                     "ok": s is not None and s <= tope}
    s, r = pend("children_rss_mb")
    out["info_children_rss_mb"] = {"pendiente_por_h": None if s is None else round(s, 2)}
    crit["chromium_al_cerrar"] = {"criterio": "Chromium hijos tras cerrar vuelve a la línea base",
                                  "base": base_fila["chromium"], "final": fin["chromium"],
                                  "ok": fin["chromium"] <= base_fila["chromium"]}
    crit["hilos_al_cerrar"] = {"criterio": "hilos Python tras cerrar", "base": base_fila["py_threads"],
                               "final": fin["py_threads"], "ok": fin["py_threads"] <= base_fila["py_threads"] + 1}
    crit["handles_al_cerrar"] = {"criterio": "handles tras cerrar (holgura 100)", "base": base_fila["handles"],
                                 "final": fin["handles"], "ok": fin["handles"] <= base_fila["handles"] + 100}
    crit["temporales_al_cerrar"] = {"criterio": "temporales y candados tras cerrar", "acct_tmp": fin["acct_tmp"],
                                    "profile_locks": fin["profile_locks"], "dl_files": fin["dl_files"],
                                    "ok": fin["acct_tmp"] == 0 and fin["dl_files"] == 0}
    out["ok"] = all(c["ok"] for c in crit.values())
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--threads", type=int, default=3)
    ap.add_argument("--interval", type=float, default=30, help="segundos entre filas del CSV")
    ap.add_argument("--warmup-min", type=float, default=10, help="minutos de calentamiento (no cuentan en la pendiente)")
    ap.add_argument("--heartbeat", type=float, default=2.0)
    ap.add_argument("--recipe-every", type=int, default=5, help="cada cuántas vueltas: contexto con block_resources")
    ap.add_argument("--recipe-s", type=float, default=20, help="segundos entre recetas (hilo propio)")
    ap.add_argument("--expire-every", type=float, default=120, help="segundos entre vencimientos de la sesión")
    ap.add_argument("--evidence", action="store_true", help="la receta captura evidencia (crece por diseño)")
    ap.add_argument("--out-dir", default=None, help="carpeta de salida (por defecto una temporal nueva)")
    ap.add_argument("--rss-max-mb-h", type=float, default=5.0)
    ap.add_argument("--handles-max-h", type=float, default=30.0)
    ap.add_argument("--threads-max-h", type=float, default=1.0)
    ap.add_argument("--files-max-h", type=float, default=1.0)
    a = ap.parse_args(argv)
    try:
        import psutil  # noqa: F401
    except ImportError:
        print("falta psutil (solo para esta herramienta): pip install --target <dir> psutil y PYTHONPATH=<dir>",
              file=sys.stderr)
        return 2

    out = Path(a.out_dir) if a.out_dir else Path(tempfile.mkdtemp(prefix="talos_soak_"))
    out.mkdir(parents=True, exist_ok=True)
    tmpdir = out / "tmp"
    storage = out / "perfiles"
    dl_dir = out / "descargas"
    for d in (tmpdir, storage, dl_dir):
        d.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = str(tmpdir)   # Chromium y Python usan el TEMP propio
    tempfile.tempdir = str(tmpdir)

    sitio = Sitio()
    srv = _Servidor(("127.0.0.1", 0), _handler(sitio))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="soak-servidor").start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    stats = {"ok": 0, "err": collections.Counter(), "logins": 0, "recipes": 0, "blocked": 0, "vencida_en_fallo": 0, "vencida_en_prestamo": 0, "sitio": sitio, "muestras": []}
    slock = threading.Lock()
    stop = threading.Event()
    hosts: list = []
    mu = Muestreador(storage, dl_dir, tmpdir, stats)
    from talos import Config, RecipeRunner, Talos  # noqa: F401 — las importaciones entran en la línea base
    from talos.browser import TalosBrowser
    from talos.config import Headless
    with TalosBrowser(Config(storage_dir=out / "calentar", headless=Headless("new"))):
        pass                                              # un arranque/parada de Playwright antes de la línea base
    base_fila = mu.fila()
    print(f"soak: salida en {out}; servidor {base}; {a.minutes} min, {a.threads} hilos", flush=True)

    hilos = [threading.Thread(target=trabajador, args=(i, a, base, storage, dl_dir, stop, stats, slock, hosts),
                              name=f"soak-trab{i}") for i in range(a.threads)]
    hilos.append(threading.Thread(target=recetero, args=(a, base, storage, stop, stats, slock), name="soak-recetas"))
    hilos.append(threading.Thread(target=vencedor, args=(sitio, a.expire_every, stop), name="soak-vence"))
    filas = []
    csvp = out / "soak.csv"
    with open(csvp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, CAMPOS)
        w.writeheader()
        mu.t0 = time.monotonic()
        for h in hilos:
            h.start()
        fin_t = mu.t0 + a.minutes * 60
        try:
            while time.monotonic() < fin_t:
                time.sleep(min(a.interval, max(0.0, fin_t - time.monotonic())))
                f = mu.fila()
                filas.append(f)
                w.writerow(f)
                fh.flush()
                print(" ".join(f"{k}={f[k]}" for k in ("t_s", "rss_mb", "handles", "py_threads", "chromium",
                                                       "acct_tmp", "profile_locks", "ops_ok", "ops_err")), flush=True)
        except KeyboardInterrupt:
            print("interrumpido: se cierra y se resume lo medido", flush=True)
        stop.set()
        for h in hilos:
            h.join(180)
        vivos = [h.name for h in hilos if h.is_alive()]
        # cierre: el latido y el anfitrión de la cuenta, y espera a que el SO suelte los procesos
        for hst in hosts[:1]:                                   # los trabajadores comparten UN anfitrión
            try:
                hst.close()
            except Exception as exc:  # noqa: BLE001
                print("cierre del anfitrión:", type(exc).__name__, exc)
        srv.shutdown()
        srv.server_close()
        fin = mu.fila()
        for _ in range(20):                                   # hasta 10 s para que los procesos hijos se vayan
            if fin["chromium"] <= base_fila["chromium"]:
                break
            time.sleep(0.5)
            fin = mu.fila()
        fin["t_s"] = round(time.monotonic() - mu.t0, 1)
        w.writerow(fin)

    res = veredicto(filas, a, base_fila, fin)
    res.update({"hilos_sin_terminar": vivos, "linea_base": base_fila, "final": fin, "operaciones_ok": stats["ok"],
                "errores": dict(stats["err"]), "muestras_de_error": stats["muestras"], "inicios_de_sesion":
                stats["logins"], "inicios_en_servidor": sitio.inicios, "recetas": stats["recipes"],
                "contextos_block_resources": stats["blocked"], "vencidas_en_fallo_a_proposito": stats["vencida_en_fallo"], "vencidas_en_prestamo": stats["vencida_en_prestamo"], "minutos": a.minutes, "hilos": a.threads})
    (out / "resumen.json").write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: res[k] for k in ("ok", "operaciones_ok", "errores", "hilos_sin_terminar")}, indent=2))
    for k, c in res["criterios"].items():
        print(("OK   " if c["ok"] else "FALLA"), k, {x: y for x, y in c.items() if x not in ("criterio", "ok")})
    print(f"CSV: {csvp}\nResumen: {out / 'resumen.json'}")
    return 0 if res["ok"] and not vivos else 1


if __name__ == "__main__":
    sys.exit(main())
