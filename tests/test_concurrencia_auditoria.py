"""Concurrencia del código nuevo (auditoría 2026-10-17): el hilo lector de ``total_timeout`` no queda vivo ni cuelga
el cierre cuando quien consume abandona (too_large, plazo, excepción), con curl_cffi y con httpx; una tarea no hereda
la duración de un latido colgado; y préstamos ``machine_wide`` + latido bajo estrés no pasan el tope ni dejan
candados tomados. Servidores locales en 127.0.0.1 con puerto libre."""
from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from _http_ctx import HttpContext

from talos.http import close_pool

_TROZO = b"%PDF-" + b"x" * (64 * 1024 - 5)


class _Srv(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/gotea":                       # 200 con Content-Length: un byte cada 0,25 s
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "16")
            self.end_headers()
            try:
                for _ in range(16):
                    self.wfile.write(b"a")
                    self.wfile.flush()
                    time.sleep(0.25)
            except OSError:
                pass
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            if self.path == "/grande":
                for _ in range(2000):
                    self.wfile.write(_TROZO)
                    time.sleep(0.002)
            elif self.path == "/lento":
                for _ in range(400):
                    self.wfile.write(_TROZO[:2048])
                    self.wfile.flush()
                    time.sleep(0.1)
        except OSError:
            pass


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Srv)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _hilos_del_tope():
    return [t for t in threading.enumerate() if "(_leer)" in t.name or "(close_response)" in t.name]


def _esperar_sin_hilos(tope_s: float) -> float:
    t0 = time.monotonic()
    while _hilos_del_tope() and time.monotonic() - t0 < tope_s:
        time.sleep(0.05)
    return time.monotonic() - t0


class _HashQueFalla:
    """``hashlib`` falso: el 3er ``update`` lanza (un disco que falla a mitad de la escritura)."""

    def __init__(self):
        self.n = 0

    def sha256(self):
        dueño = self

        class _H:
            def update(self, _b):
                dueño.n += 1
                if dueño.n >= 3:
                    raise OSError("disco lleno (simulado)")

            def hexdigest(self):
                return ""
        return _H()


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_total_timeout_no_deja_hilos_ni_cuelga_al_abandonar(base, cliente, tmp_path, monkeypatch):
    import talos.download as D
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    try:
        casos = [("/grande", dict(max_bytes=1 << 20, total_timeout=20), "too_large", None),
                 ("/lento", dict(total_timeout=1.0, timeout=5), "error", "total_timeout"),
                 ("/grande", dict(max_bytes=1 << 20, total_timeout=20, idle_timeout=3), "too_large", None),
                 ("/grande", dict(total_timeout=20), "error", "OSError")]
        for ruta, kw, motivo, detalle in casos:
            if detalle == "OSError":
                monkeypatch.setattr(D, "hashlib", _HashQueFalla())
            t0 = time.monotonic()
            r = D.download(None, base + ruta, tmp_path, **kw)
            vuelve = time.monotonic() - t0
            monkeypatch.setattr(D, "hashlib", __import__("hashlib"))
            assert (r.reason, detalle or r.detail) == (motivo, detalle or r.detail), (ruta, r)
            assert detalle is None or r.detail == detalle
            assert vuelve < 6.0, (ruta, vuelve)                   # nadie se cuelga al cerrar
            assert _esperar_sin_hilos(10.0) < 10.0, (ruta, [t.name for t in _hilos_del_tope()])
        assert not list(tmp_path.iterdir())                       # ningún archivo ni temporal
    finally:
        close_pool()


def _host(tmp_path, **kw):
    from talos.account import SessionHost
    return SessionHost("cuenta-c", storage_dir=tmp_path, check_url=kw.pop("check_url", "http://127.0.0.1:9/"),
                       login_when="login", confirm=lambda page: True, **kw)


def test_una_tarea_no_hereda_un_latido_colgado_httpx(base, tmp_path, monkeypatch):
    """Un latido contra una respuesta que gotea bytes dura hasta su tope (``http_timeout_s``, total también con httpx
    desde el vigía de ``http._request_con_tope``; antes era por lectura y no tenía fin). La tarea que llega entonces
    respeta SU plazo, más corto que el del latido (antes esperaba al latido entero)."""
    from talos.account import LeaseTimeoutError, LoginTimeoutError
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    host = _host(tmp_path, check_url=base + "/gotea", http_timeout_s=3.0)
    try:
        host.adopt_session([{"name": "sid", "value": "v", "domain": "127.0.0.1", "path": "/"}])
        hb = host.start_heartbeat(3600)
        dur = {}

        def _latir():
            t0 = time.monotonic()
            hb.tick()
            dur["latido"] = time.monotonic() - t0
        t = threading.Thread(target=_latir)
        t.start()
        time.sleep(0.3)                                           # el latido ya tiene el candado
        t0 = time.monotonic()
        with pytest.raises(LeaseTimeoutError):
            with host.lease(HttpContext(), timeout_s=0.5):
                pass
        espera_prestamo = time.monotonic() - t0
        t0 = time.monotonic()
        with pytest.raises(LoginTimeoutError):
            host.ensure_login(HttpContext(), timeout_s=0.5)
        espera_inicio = time.monotonic() - t0
        t.join(20)
        assert 2.5 < dur["latido"] < 4.5, dur                    # dura su tope (3 s) y el tope lo corta
        assert espera_prestamo < 1.5 and espera_inicio < 1.5
        with host.lease(HttpContext(), timeout_s=5) as ls:        # sin latido en vuelo todo sigue como siempre
            assert ls.page is not None
        assert host._active == 0 and not host._beat_lock.locked()
    finally:
        host.close()
        close_pool()


def test_machine_wide_bajo_estres_respeta_el_tope_y_suelta_todo(tmp_path):
    from talos import profilelock
    host = _host(tmp_path, max_concurrent=2, machine_wide=True, http_check=False, lease_timeout_s=30)
    dentro = [0]
    pico = [0]
    mu = threading.Lock()
    errores: list = []
    parar = threading.Event()
    try:
        host.adopt_session([{"name": "sid", "value": "v", "domain": "127.0.0.1", "path": "/"}])
        hb = host.start_heartbeat(3600)

        def _latidos():
            while not parar.is_set():
                hb.tick()
                time.sleep(0.005)

        def _tarea():
            try:
                for _ in range(15):
                    with host.lease(HttpContext()):
                        with mu:
                            dentro[0] += 1
                            pico[0] = max(pico[0], dentro[0])
                        time.sleep(0.003)
                        with mu:
                            dentro[0] -= 1
            except Exception as exc:  # noqa: BLE001
                errores.append(repr(exc))
        lat = threading.Thread(target=_latidos)
        lat.start()
        hilos = [threading.Thread(target=_tarea) for _ in range(6)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(120)
        parar.set()
        lat.join(30)
        assert not errores and pico[0] <= 2
        assert sum(hb.counts.values()) > 0
    finally:
        host.close()
    carpeta = str(host.folder).lower()
    assert not [k for k in profilelock._HELD if k.lower().startswith(carpeta)]   # ningún candado quedó tomado
    assert host._active == 0 and not host._beat_lock.locked()
