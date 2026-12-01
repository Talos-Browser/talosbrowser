"""Sitio LOCAL con inicio de sesión para las pruebas de los casos 08 y 09 (solo 127.0.0.1, puerto libre, cookies y
credenciales sintéticas). Cuenta los inicios de sesión, invalida la sesión anterior en cada uno, vence por
inactividad (``inactividad_s``) y renueva en cada petición (``renov`` cambia en cada respuesta con sesión)."""
from __future__ import annotations

import contextlib
import http.server
import secrets
import threading
import time
from collections import Counter

LOGIN_HTML = ('<html><body><h1>Iniciar sesion</h1><form method="post" action="/login">'
              '<input id="u" name="u"><input id="p" name="p" type="password">'
              '<button id="entrar" type="submit">Entrar</button></form></body></html>')
SSO_HTML = ('<html><body onload="document.forms[0].submit()"><form method="post" action="/firmar">'
            '<input type="hidden" name="wa" value="wsignin1.0"><input type="hidden" name="wresult" value="r">'
            '</form></body></html>')


class Sitio:
    def __init__(self, inactividad_s: float | None = None, login_delay_s: float = 0.0):
        self.mu = threading.Lock()
        self.inicios = 0
        self.vivas: dict[str, float] = {}
        self.inactividad_s = inactividad_s
        self.login_delay_s = login_delay_s
        self.hits: Counter = Counter()
        self.renov = 0

    def valida(self, cookies: dict) -> bool:
        tok = cookies.get("sid")
        ahora = time.monotonic()
        with self.mu:
            t = self.vivas.get(tok)
            if t is None:
                return False
            if self.inactividad_s is not None and ahora - t > self.inactividad_s:
                del self.vivas[tok]              # vencida por inactividad
                return False
            self.vivas[tok] = ahora             # cada petición con sesión la renueva
            return True

    def vencer(self) -> None:
        with self.mu:
            self.vivas.clear()

    def iniciar(self) -> str:
        if self.login_delay_s:
            time.sleep(self.login_delay_s)
        with self.mu:
            self.inicios += 1
            tok = f"t{self.inicios}-{secrets.token_hex(4)}"
            self.vivas = {tok: time.monotonic()}  # una sesión por usuario: la anterior muere
            return tok


def _cookies(cabecera: str) -> dict:
    out = {}
    for parte in (cabecera or "").split(";"):
        k, _, v = parte.strip().partition("=")
        if k:
            out[k] = v
    return out


def _handler(sitio: Sitio):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body="", headers=()):
            data = body.encode("utf-8")
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _con_sesion(self, cuerpo):
            if sitio.valida(_cookies(self.headers.get("Cookie", ""))):
                with sitio.mu:
                    sitio.renov += 1
                    n = sitio.renov
                return self._send(200, cuerpo, [("Set-Cookie", f"renov={n}; Path=/")])
            return self._send(302, "", [("Location", "/login")])

        def do_GET(self):  # noqa: N802
            ruta = self.path.split("?", 1)[0]
            sitio.hits[("GET", ruta)] += 1
            if ruta == "/login":
                return self._send(200, LOGIN_HTML)
            if ruta == "/panel":
                return self._con_sesion('<html><body><div id="panel">PANEL</div></body></html>')
            if ruta == "/dato":
                return self._con_sesion('<html><body><p id="dato">DATO-42</p></body></html>')
            if ruta == "/panel-borra":           # sin sesión: borra la cookie y manda al inicio de sesión
                if sitio.valida(_cookies(self.headers.get("Cookie", ""))):
                    return self._send(200, '<div id="panel">PANEL</div>')
                return self._send(302, "", [("Location", "/login"), ("Set-Cookie", "sid=; Max-Age=0; Path=/")])
            if ruta == "/freno":
                return self._send(429, "despacio", [("Retry-After", "5")])
            if ruta == "/caido":
                return self._send(503, "mantenimiento")
            if ruta == "/waf":
                return self._send(200, "<html>Attention Required! | Cloudflare</html>")
            if ruta == "/sso":
                return self._send(200, SSO_HTML)
            return self._send(404, "no existe")

        def do_POST(self):  # noqa: N802
            ruta = self.path.split("?", 1)[0]
            sitio.hits[("POST", ruta)] += 1
            largo = int(self.headers.get("Content-Length") or 0)
            cuerpo = self.rfile.read(largo).decode("utf-8", "replace") if largo else ""
            if ruta == "/login" and "u=demo" in cuerpo:
                tok = sitio.iniciar()
                return self._send(302, "", [("Location", "/panel"), ("Set-Cookie", f"sid={tok}; Path=/; HttpOnly")])
            return self._send(400, "credenciales sinteticas invalidas")
    return H


@contextlib.contextmanager
def servir(sitio: Sitio):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(sitio))
    srv.daemon_threads = True
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
