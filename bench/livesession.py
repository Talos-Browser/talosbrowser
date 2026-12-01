# -*- coding: utf-8 -*-
"""Banco de :class:`talos.livesession.LiveSession` (fila 11 de techo-sesion-api): servidor local 127.0.0.1 con puerto
libre, Chromium headless, cookies sintéticas.

1. Coste por petición HTTP: ``TalosSession`` sin navegador (base) frente a ``LiveSession`` leyendo el navegador en
   cada GET (``pull_every_s=0``) y por eventos (``pull_every_s=1``), sin y con renovación (``Set-Cookie`` en cada
   respuesta). Rondas intercaladas; se informan medianas y la RAZÓN frente a la base de la misma ronda (la CPU del
   servidor es compartida: los ms absolutos varían, las razones menos).
2. Sobrecoste del oyente ``response`` (modo por eventos) en una navegación con 30 subrecursos, sin y con una
   escritura vigilada en el mismo sitio (la vigía mira cada respuesta).
3. Líneas de plomería del patrón del caso 09 (comprobar por HTTP dentro de una tarea con navegador y que lo renovado
   vuelva) en un sitio que ROTA la sesión: copia manual frente a sesión viva, y si cada una entra.
4. La carrera del compare-and-set provocada ``--carrera`` veces: cuántas veces el cambio del navegador pisado vuelve,
   queda contado o se pierde en silencio.

Uso: ``python bench/livesession.py [--n 150] [--rondas 3] [--carrera 30] [--secciones coste,oyente,caso09,carrera]``
(``TALOS_HTTP_CLIENT`` elige el cliente)."""
from __future__ import annotations

import argparse
import http.server
import inspect
import json
import socketserver
import statistics
import threading
import time

from talos import http as H
from talos.cookiesession import TalosSession, records_from_context
from talos.livesession import LiveSession

GIF = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")


class _HTTPD(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def servidor():
    estado = {"seq": 0, "vigente": None, "rechazos": 0}
    mu = threading.Lock()

    class Mh(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _fin(self, st, cuerpo, tipo="text/html", sc=()):
            self.send_response(st)
            for v in sc:
                self.send_header("Set-Cookie", v)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def do_GET(self):  # noqa: N802
            ruta = self.path.split("?", 1)[0]
            ck = dict(p.strip().partition("=")[::2] for p in (self.headers.get("Cookie") or "").split(";") if p)
            with mu:
                estado["seq"] += 1
                n = estado["seq"]
                if ruta == "/fija":
                    return self._fin(200, b"ok")
                if ruta == "/renueva":
                    return self._fin(200, b"ok", sc=[f"r={n}; Path=/"])
                if ruta == "/rico":
                    imgs = "".join(f'<img src="/img?i={i}&n={n}">' for i in range(30))
                    return self._fin(200, f"<html><body>{imgs}</body></html>".encode())
                if ruta == "/img":
                    return self._fin(200, GIF, "image/gif")
                if ruta in ("/h", "/b"):                  # renovación de ``k`` para el HTTP (h) o el navegador (b)
                    return self._fin(200, b"ok", sc=[f"k={ruta[1]}{n}; Path=/; HttpOnly"])
                if ruta == "/entrar":
                    estado["vigente"] = f"s{n}"
                    return self._fin(200, b"ENTRO", sc=[f"sid=s{n}; Path=/; HttpOnly"])
                if ruta in ("/pagina", "/panel"):
                    if ck.get("sid") != estado["vigente"]:
                        estado["rechazos"] += 1
                        return self._login()
                    estado["vigente"] = f"s{n}"
                    return self._fin(200, b"<div id='panel'>PANEL</div>", sc=[f"sid=s{n}; Path=/; HttpOnly"])
            return self._fin(404, b"no")

        def _login(self):
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = _HTTPD(("127.0.0.1", 0), Mh)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", estado


def _med(fn, n):
    ts = []
    for _ in range(n):
        t0 = time.perf_counter()
        fn()
        ts.append((time.perf_counter() - t0) * 1000)
    return statistics.median(ts)


def coste(ctx, base, n, rondas):
    for i in range(12):
        ctx.add_cookies([{"name": f"c{i}", "value": "x" * 32, "url": base + "/"}])
    filas: dict = {}
    for _ in range(rondas):
        for ruta in ("/fija", "/renueva"):
            plano = TalosSession.from_context(ctx)
            cli, g0 = H.make_fetcher(session=plano)
            m = {"base": _med(lambda: g0(base + ruta, "es", 10), n)}
            for modo, every in (("cada_get", 0.0), ("eventos", 1.0)):
                with LiveSession(ctx, pull_every_s=every) as live:
                    _c, g = H.make_fetcher(session=live)
                    m[modo] = _med(lambda: g(base + ruta, "es", 10), n)
                    m[modo + "_stats"] = {k: v for k, v in live.stats.items() if v}
            for k, v in m.items():
                filas.setdefault(ruta, {}).setdefault(k, []).append(v)
    out = {"cliente": cli, "n_por_modo_y_ronda": n, "rondas": rondas}
    for ruta, d in filas.items():
        fila = {}
        for k in ("base", "cada_get", "eventos"):
            fila[k + "_ms"] = round(statistics.median(d[k]), 3)
        for k in ("cada_get", "eventos"):
            razones = [round(x / y, 2) for x, y in zip(d[k], d["base"])]
            fila[k + "_razon"] = round(statistics.median(razones), 2)
            fila[k + "_razones_por_ronda"] = razones
            fila[k + "_stats_ultima_ronda"] = d[k + "_stats"][-1]
        out["con_renovacion" if ruta == "/renueva" else "sin_renovacion"] = fila
    return out


def oyente(nav, base, n):
    ctx = nav.new_context()
    page = ctx.new_page()
    page.goto(base + "/rico")
    res = {"sin": [], "con": [], "vigia": []}
    for _ in range(3):
        res["sin"].append(_med(lambda: page.goto(base + "/rico", wait_until="load"), n))
        live = LiveSession(ctx, pull_every_s=1.0)
        res["con"].append(_med(lambda: page.goto(base + "/rico", wait_until="load"), n))
        live.close()
        # con una escritura vigilada en el mismo sitio: cada respuesta se mira (URL y timing, sin ida y vuelta)
        live = LiveSession(ctx, pull_every_s=1.0)
        H.make_fetcher(session=live)[1](base + "/renueva", "es", 10)
        res["vigia"].append(_med(lambda: page.goto(base + "/rico", wait_until="load"), n))
        live.close()
    ctx.close()
    sin, con = statistics.median(res["sin"]), statistics.median(res["con"])
    return {"subrecursos": 31, "goto_sin_oyente_ms": round(sin, 2), "goto_con_oyente_ms": round(con, 2),
            "razon": round(statistics.median(c / s for c, s in zip(res["con"], res["sin"])), 3),
            "goto_con_vigia_ms": round(statistics.median(res["vigia"]), 2),
            "razon_vigia": round(statistics.median(v / s for v, s in zip(res["vigia"], res["sin"])), 3)}


def carrera(nav, base, n):
    """4. La ventana del compare-and-set, ``n`` veces: entre la lectura y la escritura de una renovación del HTTP
    (``k=h…``) la página pide ``/b`` y el navegador guarda ``k=b…``; la escritura lo pisa. Cada intento termina con
    el valor del navegador de vuelta (reparado), perdido pero contado (``overwritten``/``unverified``) o perdido en
    SILENCIO. Gancho de prueba sobre ``_empujar`` (la escritura). Se informa también lo que tardó la sincronización
    que reparó."""
    ctx = nav.new_context()
    page = ctx.new_page()
    page.goto(base + "/fija")
    out = {"intentos": n, "reparadas": 0, "contadas_sin_reparar": 0, "silenciosas": 0, "sin_carrera": 0}
    t_sync = []
    with LiveSession(ctx) as live:
        _c, get = H.make_fetcher(session=live)
        get(base + "/h", "es", 10)
        time.sleep(0.1)
        original = live._empujar
        for _ in range(n):
            visto: dict = {}

            def empujar(plan, navd, _o=original, visto=visto):
                if not visto:
                    page.evaluate("u => fetch(u).then(r => r.text())", base + "/b")
                    visto["b"] = next((c["value"] for c in ctx.cookies() if c["name"] == "k"), None)
                return _o(plan, navd)
            live._empujar = empujar
            antes = dict(live.stats)
            get(base + "/h", "es", 10)
            del live._empujar
            t0 = time.perf_counter()
            live.sync()
            t_sync.append((time.perf_counter() - t0) * 1000)
            final = next((c["value"] for c in ctx.cookies() if c["name"] == "k"), None)
            contadas = sum(live.stats.get(k, 0) - antes.get(k, 0) for k in ("overwritten", "unverified"))
            if not visto or not str(visto.get("b")).startswith("b"):
                out["sin_carrera"] += 1
            elif final == visto["b"]:
                out["reparadas"] += 1
            elif contadas:
                out["contadas_sin_reparar"] += 1
            else:
                out["silenciosas"] += 1
            time.sleep(0.1)                                    # intentos independientes (ventanas sin solape)
        out["stats"] = {k: v for k, v in live.stats.items() if v}
    ctx.close()
    out["sync_tras_la_carrera_ms_mediana"] = round(statistics.median(t_sync), 2)
    return out


# ---- patrón del caso 09: la tarea navega, comprueba por HTTP y sigue navegando ---------------------------------
def tarea_copia_unica(ctx, page, base):
    sess = TalosSession.from_context(ctx)
    _n, get = H.make_fetcher(session=sess)
    for _ in range(3):
        page.goto(base + "/pagina")
        get(base + "/panel", "es", 10)


def tarea_manual(ctx, page, base):
    # [manual]
    sess = TalosSession.from_context(ctx)
    _n, get = H.make_fetcher(session=sess)
    for _ in range(3):
        page.goto(base + "/pagina")
        sess.update(records_from_context(ctx))
        get(base + "/panel", "es", 10)
        sess.to_context(ctx)
    # [/manual]


def tarea_viva(ctx, page, base):
    # [viva]
    live = LiveSession(ctx)
    _n, get = H.make_fetcher(session=live)
    for _ in range(3):
        page.goto(base + "/pagina")
        get(base + "/panel", "es", 10)
    # [/viva]
    live.close()


def _lineas(fn, marca):
    """(líneas de sesión, de ellas dentro del bucle): las que no comparten las dos versiones."""
    src = inspect.getsource(fn).splitlines()
    a = next(i for i, ln in enumerate(src) if f"# [{marca}]" in ln)
    b = next(i for i, ln in enumerate(src) if f"# [/{marca}]" in ln)
    cuerpo = [ln for ln in src[a + 1:b] if ln.strip()]
    comunes = {"for _ in range(3):", 'page.goto(base + "/pagina")', 'get(base + "/panel", "es", 10)'}
    propias = [ln for ln in cuerpo if ln.strip() not in comunes]
    return len(propias), len([ln for ln in propias if ln.startswith(" " * 8)])


def lineas(nav, base, estado):
    out = {}
    for nombre, fn in (("copia_unica", tarea_copia_unica), ("copia_con_plomeria", tarea_manual),
                       ("viva", tarea_viva)):
        ctx = nav.new_context()
        page = ctx.new_page()
        page.goto(base + "/entrar")
        estado["rechazos"] = 0
        fn(ctx, page, base)
        out.setdefault(nombre, {})
        out[nombre]["rechazos_del_sitio"] = estado["rechazos"]
        ctx.close()
    (m, mb), (v, vb) = _lineas(tarea_manual, "manual"), _lineas(tarea_viva, "viva")
    out["lineas_de_sesion"] = {"copia_con_plomeria": m, "de_ellas_por_peticion": mb, "viva": v,
                               "viva_por_peticion": vb}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=150)
    ap.add_argument("--rondas", type=int, default=3)
    ap.add_argument("--carrera", type=int, default=30, help="intentos de la carrera del compare-and-set")
    ap.add_argument("--secciones", default="coste,oyente,caso09,carrera")
    a = ap.parse_args()
    secciones = set(a.secciones.split(","))
    from playwright.sync_api import sync_playwright
    srv, base, estado = servidor()
    res: dict = {}
    try:
        with sync_playwright() as pw:
            nav = pw.chromium.launch(headless=True)
            if "coste" in secciones:
                ctx = nav.new_context()
                ctx.new_page().goto(base + "/fija")
                res["coste_por_peticion"] = coste(ctx, base, a.n, a.rondas)
                ctx.close()
            if "oyente" in secciones:
                res["oyente_response"] = oyente(nav, base, max(10, a.n // 10))
            if "caso09" in secciones:
                res["caso09"] = lineas(nav, base, estado)
            if "carrera" in secciones:
                res["carrera_compare_and_set"] = carrera(nav, base, a.carrera)
            nav.close()
    finally:
        srv.shutdown()
        srv.server_close()
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
