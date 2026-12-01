"""Sitio LOCAL multicuenta (solo 127.0.0.1, puerto libre, usuarios sintéticos).

``/login?u=<usuario>`` fija la sesión (``sid`` de sesión, HttpOnly) y una cookie duradera ``pref`` y redirige al panel;
``/panel`` sin sesión redirige a ``/login``. El panel deja el usuario en ``localStorage`` y carga ``/me.js`` (privado y
cacheable: ``Cache-Control: private, max-age=600``, armado con la cookie de quien lo pide) y ``/pub.js`` (público).
``/api/yo`` devuelve el usuario en JSON con ``ETag`` (para la caché HTTP). Cuenta las peticiones por usuario."""
from __future__ import annotations

import contextlib
import http.server
import json
import secrets
import threading
from collections import Counter
from urllib.parse import parse_qs, urlsplit


class Sitio:
    def __init__(self):
        self.mu = threading.Lock()
        self.sesiones: dict[str, str] = {}       # sid → usuario
        self.hits: Counter = Counter()           # (ruta, usuario o "-") → n

    def usuario(self, cabecera: str):
        for parte in (cabecera or "").split(";"):
            k, _, v = parte.strip().partition("=")
            if k == "sid":
                with self.mu:
                    return self.sesiones.get(v)
        return None


def _handler(sitio: Sitio):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, status, body="", headers=(), ctype="text/html; charset=utf-8"):
            data = body.encode("utf-8")
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            quien = sitio.usuario(self.headers.get("Cookie", ""))
            with sitio.mu:
                sitio.hits[(u.path, quien or "-")] += 1
            if u.path == "/login":
                nombre = (parse_qs(u.query).get("u") or [""])[0]
                if not nombre:
                    return self._send(200, "<html><body><h1>Iniciar sesion</h1></body></html>")
                sid = secrets.token_hex(8)
                with sitio.mu:
                    sitio.sesiones[sid] = nombre
                return self._send(302, "", [("Location", "/panel"), ("Set-Cookie", f"sid={sid}; Path=/; HttpOnly"),
                                            ("Set-Cookie", f"pref=de-{nombre}; Path=/; Max-Age=3600")])
            if u.path == "/panel":
                if quien is None:
                    return self._send(302, "", [("Location", "/login")])
                return self._send(200, f'<html><body><div id="u">{quien}</div><script src="/pub.js"></script>'
                                       f'<script src="/me.js"></script><script>'
                                       f'localStorage.setItem("quien", "{quien}");</script></body></html>')
            if u.path == "/me.js":
                return self._send(200, f'window.ME = "{quien or "-"}";',
                                  [("Cache-Control", "private, max-age=600")], "application/javascript")
            if u.path == "/pub.js":
                return self._send(200, 'window.PUB = 1;', [("Cache-Control", "public, max-age=600")],
                                  "application/javascript")
            if u.path == "/api/yo":
                cuerpo = json.dumps({"user": quien})
                return self._send(200, cuerpo, [("ETag", '"v1"'), ("Cache-Control", "private, max-age=0")],
                                  "application/json")
            return self._send(404, "no existe")

    return H


@contextlib.contextmanager
def sitio_local():
    sitio = Sitio()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _handler(sitio))
    srv.daemon_threads = True
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield sitio, f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        hilo.join(5)


def mirar(page) -> dict:
    """Lo que la pestaña ve de la cuenta: usuario del panel, ``/me.js``, ``localStorage`` y la cookie ``pref``."""
    return page.evaluate("""() => ({
        panel: (document.getElementById('u') || {}).textContent || null,
        me: window.ME || null,
        ls: localStorage.getItem('quien'),
        cookie: document.cookie,
        url: location.pathname,
    })""")
