""":class:`talos.livesession.LiveSession` con corrutinas de ``make_async_fetcher``.

Carrera «base ajena»: las corrutinas de un mismo loop corren ``httpflow.send`` en greenlets del MISMO hilo. La base del
compare-and-set (generaciones al salir la petición) se guardaba por hilo, así que la de una petición la pisaba la de
otra que salió después, y una renovación del HTTP que llegó tarde pisaba en silencio un cambio del navegador.
Servidor local en 127.0.0.1 con puerto libre y un contexto falso; valores sintéticos."""
from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

pytest.importorskip("curl_cffi")

from talos.aio import aclose_http, make_async_fetcher  # noqa: E402
from talos.livesession import LiveSession  # noqa: E402


@pytest.fixture(autouse=True)
def _curl(monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")


class _Ctx:
    """Doble mínimo de ``BrowserContext`` (forma de Playwright). ``browser_set`` simula al navegador."""

    def __init__(self):
        self.mu = threading.Lock()
        self.store: dict = {}
        self.listeners: dict = {}

    def cookies(self):
        with self.mu:
            return [dict(r) for r in self.store.values()]

    def add_cookies(self, cookies):
        with self.mu:
            for c in cookies:
                r = dict(c)
                if "url" in r:
                    r["domain"] = r.pop("url").split("//", 1)[1].split("/", 1)[0].split(":")[0]
                    r["path"] = "/"
                r.setdefault("path", "/")
                r.setdefault("expires", -1)
                r.setdefault("httpOnly", False)
                r.setdefault("secure", False)
                r.setdefault("sameSite", "Lax")
                self.store[(r["name"], r["domain"], r["path"])] = r

    def clear_cookies(self, name=None, domain=None, path=None):
        with self.mu:
            for k in list(self.store):
                if (name is None or k[0] == name) and (domain is None or k[1] == domain) \
                        and (path is None or k[2] == path):
                    del self.store[k]

    def on(self, evento, fn):
        self.listeners.setdefault(evento, []).append(fn)

    def remove_listener(self, evento, fn):
        self.listeners.get(evento, []).remove(fn)

    def browser_set(self, name, value):
        with self.mu:
            self.store[(name, "127.0.0.1", "/")] = {"name": name, "value": value, "domain": "127.0.0.1",
                                                   "path": "/", "expires": -1, "httpOnly": False,
                                                   "secure": False, "sameSite": "Lax"}

    def value(self, name):
        with self.mu:
            v = [r["value"] for r in self.store.values() if r["name"] == name]
        return v[0] if v else None


@contextmanager
def _servidor(salio_a: threading.Event, soltar_a: threading.Event):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            cab = []
            if urlsplit(self.path).path == "/lento":          # la petición A: sale, espera y renueva la sesión
                salio_a.set()
                soltar_a.wait(15)
                cab = [("Set-Cookie", "sid=http; Path=/")]
            self.send_response(200)
            for k, v in cab:
                self.send_header(k, v)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    h = threading.Thread(target=srv.serve_forever, daemon=True)
    h.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        soltar_a.set()
        srv.shutdown()
        srv.server_close()
        h.join(5)


def test_dos_corrutinas_del_mismo_loop_no_se_pisan_la_base_del_compare_and_set():
    """A sale con v1 y tarda; el navegador renueva a ``nav`` y el dueño lo lee; B sale después (ya con ``nav``) desde
    el MISMO loop; luego llega la renovación de A. A salió antes del cambio del navegador: gana el navegador y la
    renovación de A queda en ``conflicts``, como con un hilo por petición
    (``test_hilo_ajeno_que_salio_antes_de_un_cambio_del_navegador_pierde_y_queda_anotado``). Antes, la base de A era
    la de B y ``sid=http`` pisaba ``nav`` sin conflicto."""
    ctx = _Ctx()
    ctx.browser_set("sid", "v1")
    live = LiveSession(ctx)                                # hilo dueño: este
    salio_a, soltar_a, leido = threading.Event(), threading.Event(), threading.Event()
    err: list = []
    with _servidor(salio_a, soltar_a) as base:
        def bucle():
            async def principal():
                _n, aget = make_async_fetcher(session=live)
                try:
                    ta = asyncio.ensure_future(aget(base + "/lento"))
                    while not (salio_a.is_set() and leido.is_set()):
                        await asyncio.sleep(0.01)
                    await aget(base + "/rapido")           # B: misma sesión, mismo hilo, otra corrutina
                    soltar_a.set()
                    await ta
                finally:
                    await aclose_http()
            try:
                asyncio.run(principal())
            except BaseException as exc:  # noqa: BLE001
                err.append(exc)
        h = threading.Thread(target=bucle)
        h.start()
        assert salio_a.wait(15)
        ctx.browser_set("sid", "nav")                      # el navegador renueva mientras A viaja
        live.sync()
        leido.set()
        h.join(30)
        assert not h.is_alive() and err == []
    live.sync()
    assert ctx.value("sid") == "nav" and live.get("sid") == "nav"
    (c,) = live.conflicts
    assert (c["name"], c["winner"], c["lost"]["value"]) == ("sid", "browser", "http")
