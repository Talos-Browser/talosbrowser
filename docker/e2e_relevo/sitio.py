"""Sitio de prueba del e2e del relevo humano (corre DENTRO del contenedor, solo con la biblioteca estándar).

``/form``: un formulario con un campo «Documento» y un captcha de texto cuya imagen no dice nada (ningún solver lo
resuelve). La respuesta (variable ``SITIO_RESPUESTA``) la sabe solo la «persona» del e2e. Se escribe en el campo del
captcha y Enter lo verifica en ``/verificar``: si es correcta, el sitio pone la cookie ``humano=ok`` y el desafío
desaparece. ``/consulta`` solo da el dato con esa cookie. Escucha en 127.0.0.1 del contenedor (no se publica).

Uso: ``python sitio.py <puerto>``."""
import http.server
import os
import sys
import urllib.parse

# PNG de 1x1: la imagen del captcha no lleva texto que leer.
_PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                     "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
RESPUESTA = os.environ.get("SITIO_RESPUESTA", "K7Q2X")
# Posición fija del campo del captcha: la persona lo clica por su posición en el cuadro.
CAMPO = (100, 250, 200, 40)          # left, top, ancho, alto (px CSS)

_DESAFIO = ("<div id='aviso'>Verificación requerida"
            "<img id='captchaImg' alt='codigo de seguridad' src='/captcha.png' width='150' height='50'>"
            "<input id='captcha' name='captcha' maxlength='6' autocomplete='off' "
            "style='position:absolute;left:%dpx;top:%dpx;width:%dpx;height:%dpx'></div>"
            "<script>document.getElementById('captcha').addEventListener('keydown',e=>{"
            "if(e.key!=='Enter')return;e.preventDefault();"
            "fetch('/verificar?c='+encodeURIComponent(e.target.value)).then(r=>{if(r.ok){"
            "document.getElementById('aviso').remove();"
            "document.body.insertAdjacentHTML('beforeend','<p id=ok>resuelto</p>');}});});</script>") % CAMPO


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ct="text/html; charset=utf-8", extra=()):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        ok = "humano=ok" in (self.headers.get("Cookie") or "")
        if u.path == "/captcha.png":
            return self._send(_PNG, "image/png")
        if u.path == "/verificar":
            if (q.get("c") or [""])[0] == RESPUESTA:
                return self._send("ok", "text/plain",
                                  [("Set-Cookie", "humano=ok; Max-Age=3600; Path=/; HttpOnly")])
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if u.path == "/form":
            return self._send("<html><body style='margin:0'><form action='/consulta' method='get'>"
                              "<label for='doc'>Documento</label><input id='doc' name='doc'>"
                              + ("" if ok else _DESAFIO)
                              + "<button type='submit' id='enviar'>Consultar</button></form></body></html>")
        if u.path == "/consulta":
            doc = (q.get("doc") or [""])[0]
            if ok:
                return self._send(f"<html><body><span id='estado'>VIGENTE</span><span id='rdoc'>{doc}</span>"
                                  "</body></html>")
            return self._send("<html><body><p id='err'>verificación pendiente</p></body></html>")
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
