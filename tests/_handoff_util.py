"""Utilidades de las pruebas del relevo humano: un portal local con un «desafío» falso y una PERSONA simulada por HTTP."""
from __future__ import annotations

import contextlib
import http.client
import http.server
import json
import re
import struct
import threading
import urllib.parse

_PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                     "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")

# El botón «Resolver» está en una posición fija: la persona de la prueba lo clica por su posición en el CUADRO.
BOTON = (100, 100, 160, 44)          # left, top, ancho, alto (px CSS)

_DESAFIO = ("<div id='aviso'>Verificación requerida"
            "<img id='captchaImg' alt='codigo de seguridad' src='/captcha.png?t=1' width='150' height='50'>"
            "<input id='captcha' name='captcha' maxlength='6'></div>"
            "<button type='button' id='resolver' style='position:absolute;left:{l}px;top:{t}px;width:{w}px;height:{h}px'>"
            "Resolver</button>"
            "<script>document.getElementById('resolver').addEventListener('click',()=>{{"
            "document.cookie='humano=ok; max-age=3600; path=/{extra}';"
            "document.getElementById('aviso').remove();"
            "document.body.insertAdjacentHTML('beforeend','<p id=ok>resuelto</p>');}});</script>")


@contextlib.contextmanager
def portal(*, cookie_de_sesion: bool = False):
    """Portal local: ``/desafio`` muestra el desafío salvo que llegue la cookie ``humano=ok``; ``/form`` + ``/consulta``
    para el runner. ``cookie_de_sesion``: la cookie no lleva ``max-age`` (muere al cerrar el navegador)."""
    st = {"hits": [], "consultas": [], "lock": threading.Lock()}
    l, t, w, h = BOTON
    desafio = _DESAFIO.format(l=l, t=t, w=w, h=h, extra="")
    if cookie_de_sesion:
        desafio = desafio.replace("max-age=3600; ", "")

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, ct="text/html; charset=utf-8"):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            ok = "humano=ok" in (self.headers.get("Cookie") or "")
            with st["lock"]:
                st["hits"].append((u.path, ok))
            if u.path == "/captcha.png":
                return self._send(_PNG, "image/png")
            if u.path == "/desafio":
                return self._send("<html><body style='margin:0'>" + ("<p id=ok>resuelto</p>" if ok else desafio)
                                  + "</body></html>")
            if u.path == "/panel2":          # zona privada: sin la cookie manda al desafío (inicio de sesión con 2FA)
                if ok:
                    return self._send("<html><body><p id='sesion'>dentro</p></body></html>")
                self.send_response(302)
                self.send_header("Location", "/desafio?x=1")
                self.end_headers()
                return
            if u.path == "/form":
                return self._send("<html><body style='margin:0'><form action='/consulta' method='get'>"
                                  "<label for='doc'>Documento</label><input id='doc' name='doc'>"
                                  + ("" if ok else desafio)
                                  + "<button type='submit' id='enviar'>Consultar</button></form></body></html>")
            if u.path == "/consulta":
                doc = (q.get("doc") or [""])[0]
                with st["lock"]:
                    st["consultas"].append((doc, ok))
                if ok:
                    return self._send(f"<html><body><span id='estado'>VIGENTE</span><span id='rdoc'>{doc}</span>"
                                      "</body></html>")
                return self._send("<html><body><p id='err'>verificación pendiente</p></body></html>")
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", st
    finally:
        srv.shutdown()
        srv.server_close()


def dims_jpeg(b: bytes) -> tuple[int, int]:
    """(ancho, alto) de un JPEG leyendo su marcador SOF."""
    assert b[:2] == b"\xff\xd8", "no es un JPEG"
    i = 2
    while i < len(b) - 9:
        assert b[i] == 0xFF
        m = b[i + 1]
        n = struct.unpack(">H", b[i + 2:i + 4])[0]
        if m in (0xC0, 0xC1, 0xC2):
            h, w = struct.unpack(">HH", b[i + 5:i + 9])
            return w, h
        i += 2 + n
    raise AssertionError("JPEG sin SOF")


class Persona:
    """Hace de persona: habla HTTP con la página del relevo (``http://127.0.0.1:P/?t=TOKEN``)."""

    def __init__(self, url: str):
        u = urllib.parse.urlsplit(url)
        self.host, self.port = u.hostname, u.port
        self.path = u.path + ("?" + u.query if u.query else "")
        self.token = urllib.parse.parse_qs(u.query).get("t", [""])[0]
        self.clave = None
        self.cabeceras: dict = {}

    def _h(self):
        return f"[{self.host}]" if ":" in self.host else self.host

    def _conn(self, **kw):
        return http.client.HTTPConnection(self.host, self.port, timeout=kw.get("timeout", 20))

    def get(self, path, headers=None):
        c = self._conn()
        c.request("GET", path, headers=headers or {})
        r = c.getresponse()
        cuerpo = r.read()
        c.close()
        return r.status, dict(r.getheaders()), cuerpo

    def abrir(self):
        """Abre la página con el token (gasta el token). Devuelve el estado HTTP."""
        st, hdr, cuerpo = self.get(self.path)
        self.cabeceras = hdr
        if st == 200:
            self.clave = re.search(rb'const K="([^"]+)"', cuerpo).group(1).decode()
            self.html = cuerpo.decode("utf-8")
        return st

    def cuadro(self, espera_cuadros: int = 1) -> bytes:
        """Lee el flujo MJPEG y devuelve el ``espera_cuadros``-ésimo cuadro (bytes de JPEG)."""
        c = self._conn()
        c.request("GET", f"/stream?k={self.clave}")
        r = c.getresponse()
        assert r.status == 200
        assert r.getheader("Content-Type").startswith("multipart/x-mixed-replace")
        f = r.fp
        ultimo = b""
        try:
            for _ in range(espera_cuadros):
                assert f.readline().strip() == b"--talosframe"
                largo = 0
                while True:
                    ln = f.readline().strip()
                    if not ln:
                        break
                    if ln.lower().startswith(b"content-length:"):
                        largo = int(ln.split(b":")[1])
                ultimo = f.read(largo)
                f.readline()
        finally:
            c.close()
        return ultimo

    def post(self, path, obj, *, origin="auto", clave="auto", host=None, ctype="application/json"):
        c = self._conn()
        h = {"Content-Type": ctype}
        if origin == "auto":
            h["Origin"] = f"http://{self._h()}:{self.port}"
        elif origin is not None:
            h["Origin"] = origin
        if host is not None:
            h["Host"] = host
        k = self.clave if clave == "auto" else clave
        c.request("POST", f"{path}?k={k}", body=json.dumps(obj), headers=h)
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    def clic(self, fx: float, fy: float):
        a = self.post("/input", {"t": "mouse", "type": "move", "fx": fx, "fy": fy})
        b = self.post("/input", {"t": "mouse", "type": "down", "fx": fx, "fy": fy, "button": "left", "clicks": 1})
        c = self.post("/input", {"t": "mouse", "type": "up", "fx": fx, "fy": fy, "button": "left", "clicks": 1})
        assert (a, b, c) == (204, 204, 204)

    def clic_en_boton(self):
        """Clica el centro del botón del portal, calculado con el tamaño del cuadro (lo que vería una persona)."""
        jpg = self.cuadro()
        w, h = dims_jpeg(jpg)
        l, t, bw, bh = BOTON
        self.clic((l + bw / 2) / w, (t + bh / 2) / h)

    def estado(self) -> str:
        st, _, cuerpo = self.get(f"/status?k={self.clave}")
        return json.loads(cuerpo)["state"] if st == 200 else f"http{st}"
