"""``make_async_fetcher``: mismo contrato que ``make_fetcher`` con E/S async (curl_cffi ``AsyncSession``).

Servidores locales en 127.0.0.1 con puerto libre. Se compara con la versión sync (misma traza de redirecciones, mismas
cookies con ámbito), y se prueban el tope total, el reintento de GET ante una conexión cerrada, la sesión compartida
entre muchas tareas del mismo loop y entre el loop y un hilo, la cancelación y el egreso fail-closed.
"""
import asyncio
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("curl_cffi")

import talos.http as th  # noqa: E402
from talos.aio import aclose_http, make_async_fetcher  # noqa: E402
from talos.cookiesession import TalosSession  # noqa: E402
from talos.http import EgressError, make_fetcher  # noqa: E402


@pytest.fixture(autouse=True)
def _curl(monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")


@contextmanager
def _servidor():
    st = {"cookies": []}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _resp(self, code, cuerpo=b"", cab=()):
            self.send_response(code)
            for k, v in cab:
                self.send_header(k, v)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            ck = self.headers.get("Cookie") or ""
            st["cookies"].append((self.headers.get("Host"), u.path, ck))
            puerto = self.server.server_address[1]
            if u.path == "/a":
                self._resp(302, cab=[("Location", "/b"), ("Set-Cookie", "s1=v1; Path=/")])
            elif u.path == "/b":
                self._resp(200, f"B cookie=[{ck}]".encode())
            elif u.path == "/otro":                       # redirige a OTRO host: la cookie host-only no viaja
                self._resp(302, cab=[("Location", f"http://localhost:{puerto}/eco")])
            elif u.path == "/eco":
                self._resp(200, f"ECO cookie=[{ck}]".encode())
            elif u.path == "/renueva":
                self._resp(200, b"ok", cab=[("Set-Cookie", f"tok={q['i'][0]}; Path=/")])
            elif u.path == "/lento":
                time.sleep(float(q.get("s", ["3"])[0]))
                self._resp(200, b"tarde")
            else:
                self._resp(200, b"x" * 2048)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    h = threading.Thread(target=srv.serve_forever, daemon=True)
    h.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", st
    finally:
        srv.shutdown()
        srv.server_close()
        h.join(5)


def _correr(coro):
    async def envuelto():
        try:
            return await coro
        finally:
            await aclose_http()
    return asyncio.run(envuelto())


def test_paridad_con_la_sync_en_redirecciones_y_cookies_con_ambito():
    with _servidor() as (base, st):
        _, get = make_fetcher()
        sync = [get(base + "/a", timeout=5), get(base + "/otro", timeout=5)]
        cookies_sync = list(st["cookies"])
        st["cookies"].clear()

        async def main():
            _, aget = make_async_fetcher()
            return [await aget(base + "/a", timeout=5), await aget(base + "/otro", timeout=5)], aget.session
        asinc, sess = _correr(main())
        cookies_async = list(st["cookies"])
    for s, a in zip(sync, asinc):
        assert a.status_code == s.status_code == 200
        assert a.content == s.content
        assert [u.replace(base, "") for u in a.talos.urls] == [u.replace(base, "") for u in s.talos.urls]
    assert asinc[0].content == b"B cookie=[s1=v1]"                   # la cookie de la redirección viajó
    assert asinc[1].content == b"ECO cookie=[]"                      # host-only: no viajó a localhost
    assert cookies_async == cookies_sync
    assert isinstance(sess, TalosSession) and "s1=v1" in (sess.cookie_header(base + "/") or "")


def test_tope_total_corta_y_la_tarea_sigue_sana():
    with _servidor() as (base, _):
        async def main():
            _, aget = make_async_fetcher()
            t0 = time.monotonic()
            with pytest.raises(Exception) as ei:  # noqa: B017 — error de curl_cffi por plazo
                await aget(base + "/lento?s=3", timeout=0.5)
            dt = time.monotonic() - t0
            r = await aget(base + "/x", timeout=5)
            return dt, ei.value, r
        dt, err, r = _correr(main())
    assert dt < 2.5, dt
    assert "timed out" in str(err).lower() or "timeout" in type(err).__name__.lower() or "28" in str(err)
    assert r.status_code == 200


def test_reintenta_un_get_ante_una_conexion_cerrada():
    from test_conexion_cerrada import _Srv
    s = _Srv(lambda n, k, m: n == 1)                                  # la 1.ª conexión muere sin responder
    try:
        async def main():
            _, aget = make_async_fetcher()
            return await aget(s.base + "/x", timeout=5)
        r = _correr(main())
        assert r.status_code == 200 and r.content == b"hola!"
        assert s.conexiones == 2 and [m for _, m in s.peticiones] == ["GET", "GET"]
    finally:
        s.cerrar()


def test_sin_el_reintento_el_mismo_caso_falla(monkeypatch):
    from test_conexion_cerrada import _Srv
    monkeypatch.setattr(th, "_REINTENTO_CONEXION", False)
    s = _Srv(lambda n, k, m: n == 1)
    try:
        async def main():
            _, aget = make_async_fetcher()
            with pytest.raises(Exception):  # noqa: B017
                await aget(s.base + "/x", timeout=5)
        _correr(main())
        assert s.conexiones == 1
    finally:
        s.cerrar()


def test_muchas_tareas_comparten_la_sesion_sin_romperla():
    with _servidor() as (base, _):
        async def main():
            sess = TalosSession()
            _, aget = make_async_fetcher(session=sess, max_clients=16)
            rs = await asyncio.gather(*(aget(f"{base}/renueva?i={i}", timeout=10) for i in range(64)))
            return rs, sess
        rs, sess = _correr(main())
    assert all(r.status_code == 200 for r in rs)
    assert sum(1 for r in rs if r.talos.renewed) == 64
    hdr = sess.cookie_header(base + "/") or ""
    assert hdr.count("tok=") == 1                                     # una sola cookie, la última que llegó
    assert int(hdr.split("tok=")[1].split(";")[0]) in range(64)


def test_sesion_compartida_entre_el_loop_y_un_hilo():
    with _servidor() as (base, st):
        sess = TalosSession()

        async def main():
            _, aget = make_async_fetcher(session=sess)
            await aget(base + "/a", timeout=5)                         # fija s1 por la vía async

            def en_hilo():
                _, get = make_fetcher(session=sess)
                try:
                    return get(base + "/b", timeout=5).content
                finally:
                    th.close_pool()
            return await asyncio.to_thread(en_hilo)
        assert _correr(main()) == b"B cookie=[s1=v1]"


def test_cancelar_una_peticion_en_vuelo():
    with _servidor() as (base, _):
        async def main():
            _, aget = make_async_fetcher()
            t = asyncio.ensure_future(aget(base + "/lento?s=2", timeout=10))
            await asyncio.sleep(0.3)
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
            return await aget(base + "/x", timeout=5)
        r = _correr(main())
    assert r.status_code == 200


def test_dos_sesiones_en_el_mismo_loop_no_se_mezclan_cookies():
    """La AsyncSession del loop es compartida: la cookie que recibe una tarea nunca viaja en la petición de otra."""
    with _servidor() as (base, st):
        async def main():
            _, a = make_async_fetcher()
            _, b = make_async_fetcher()
            tareas = []
            for i in range(32):
                tareas.append(a(f"{base}/renueva?i={i}", timeout=10))
                tareas.append(b(f"{base}/eco", timeout=10))
            rs = await asyncio.gather(*tareas)
            return rs, a.session, b.session
        rs, sa, sb = _correr(main())
    ecos = [r.content for r in rs[1::2]]
    assert ecos == [b"ECO cookie=[]"] * 32                            # b nunca vio el tok de a
    assert "tok=" in (sa.cookie_header(base + "/") or "") and not sb.cookie_header(base + "/")


def test_sin_discard_cookies_no_hay_via_async(monkeypatch):
    monkeypatch.setattr(th, "_curl_admite_discard", lambda: False)
    assert make_async_fetcher() is None


def test_egreso_fail_closed_y_cliente_forzado(monkeypatch):
    with pytest.raises(EgressError):
        make_async_fetcher(require_proxy=True)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    assert make_async_fetcher() is None


def test_cierre_idempotente_sin_sesiones():
    async def main():
        await aclose_http()
        await aclose_http()
    asyncio.run(main())


def test_asyncio_run_sin_aclose_http_no_deja_loops_sockets_ni_hilos():
    # La AsyncSession retiene a su loop, así que la entrada de _APOOL (WeakKeyDictionary) nunca se iba: cada
    # asyncio.run sin aclose_http dejaba su loop, un socket keep-alive ESTABLISHED y, con el Proactor, un hilo
    # selector de curl_cffi. Ahora el loop las cierra en shutdown_asyncgens (lo llama asyncio.run).
    import gc
    import os

    import psutil

    import talos.aio as A
    with _servidor() as (base, _st):
        puerto = int(base.rsplit(":", 1)[1])
        _, aget = make_async_fetcher()
        loops0, hilos0 = len(A._APOOL), threading.active_count()

        async def una():
            return (await aget(base + "/b", timeout=5)).status_code
        for _ in range(3):
            assert asyncio.run(una()) == 200
        gc.collect()

        def abiertas():
            return [c for c in psutil.Process(os.getpid()).net_connections("tcp")
                    if c.raddr and c.raddr.port == puerto and c.status == "ESTABLISHED"]
        fin = time.monotonic() + 5
        while (abiertas() or threading.active_count() > hilos0) and time.monotonic() < fin:
            time.sleep(0.1)
        assert len(A._APOOL) == loops0
        assert abiertas() == []
        assert threading.active_count() <= hilos0
