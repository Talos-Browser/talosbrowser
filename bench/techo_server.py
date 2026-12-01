"""Servidor local HTTP/1.1 con keep-alive para las mediciones de techo (sesión/HTTP/descargas).

Solo 127.0.0.1, puerto libre. Imprime ``PORT <n>`` y atiende hasta que se cierre su entrada estándar.
Rutas: ``/small`` (≈2 KB), ``/big?mb=N`` (N MiB en trozos de 64 KiB, con Content-Length),
``/bignolen?mb=N`` (sin Content-Length, chunked), ``/cookie`` (fija una cookie), ``/whoami`` (devuelve la
cabecera Cookie recibida).
"""
import asyncio
import sys
from urllib.parse import parse_qs, urlsplit

_CUERPO = (b"<html><head><title>t</title></head><body>" + b"<p>fila de prueba</p>" * 90 + b"</body></html>")
_TROZO = b"x" * 65536


async def _atender(r, w):
    try:
        while True:
            linea = await r.readline()
            if not linea:
                break
            metodo, destino, _ = linea.decode().split(" ", 2)
            cab = {}
            while True:
                h = await r.readline()
                if h in (b"\r\n", b"\n", b""):
                    break
                k, _, v = h.decode().partition(":")
                cab[k.strip().lower()] = v.strip()
            n = int(cab.get("content-length", "0") or 0)
            if n:
                await r.readexactly(n)
            u = urlsplit(destino)
            q = parse_qs(u.query)
            if u.path.startswith("/lat/"):            # /lat/<ms>/<ruta>: la misma ruta con <ms> de latencia simulada
                _, _, ms, resto = u.path.split("/", 3)
                await asyncio.sleep(int(ms) / 1000.0)
                u = u._replace(path="/" + resto)
            if u.path == "/big" or u.path == "/bignolen":
                mb = int(q.get("mb", ["1"])[0])
                if u.path == "/big":
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: %d\r\n\r\n"
                            % (mb * 1048576))
                    for _ in range(mb * 16):
                        w.write(_TROZO)
                        await w.drain()
                else:
                    w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\n"
                            b"Transfer-Encoding: chunked\r\n\r\n")
                    for _ in range(mb * 16):
                        w.write(b"10000\r\n" + _TROZO + b"\r\n")
                        await w.drain()
                    w.write(b"0\r\n\r\n")
                continue
            extra = b""
            cuerpo = _CUERPO
            if u.path == "/cookie":
                extra = b"Set-Cookie: sid=abc123; Path=/\r\n"
            elif u.path == "/whoami":
                cuerpo = cab.get("cookie", "").encode()
            w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n" + extra
                    + b"Content-Length: %d\r\n\r\n" % len(cuerpo) + cuerpo)
            await w.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        w.close()


async def main():
    srv = await asyncio.start_server(_atender, "127.0.0.1", 0, backlog=512)
    print("PORT", srv.sockets[0].getsockname()[1], flush=True)
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, sys.stdin.read)


if __name__ == "__main__":
    asyncio.run(main())
