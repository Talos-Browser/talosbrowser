"""``make_async_fetcher`` y el alto compartido (``talos.hostgate``).

Antes del arreglo, el greenlet que corre ``httpflow.send`` arrancaba con un contexto VACÍO: no veía el
``hostgate.use(gate)`` (ni la corrida de ``Config.host_gate``) de quien llama, así que la vía async no esperaba el alto
ni registraba el freno (3 peticiones ante un 429 con ``max_wait_s=0``, donde la sync hace 1). Copiar el contexto sin
más tampoco bastaba: la espera del alto dormía el hilo (el loop entero) y todas las tareas del loop comparten hilo, es
decir la misma identidad de «dueño de la prueba» del *half-open*, así que pasaban todas a la vez.

Servidores locales en 127.0.0.1 con puerto libre. Solo curl_cffi: con ``TALOS_HTTP_CLIENT=httpx`` no hay vía async
(``make_async_fetcher`` devuelve ``None``; lo comprueba la última prueba)."""
import asyncio
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("curl_cffi")

from talos import hostgate  # noqa: E402
from talos.aio import aclose_http, make_async_fetcher  # noqa: E402
from talos.hostgate import HostBlocked, HostGate  # noqa: E402
from talos.http import make_fetcher  # noqa: E402


@pytest.fixture(autouse=True)
def _curl(monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")


@contextmanager
def _servidor():
    st = {"llegadas": [], "mu": threading.Lock()}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            with st["mu"]:
                st["llegadas"].append((time.monotonic(), u.path))
            if u.path == "/frena":
                code, cab = 429, [("Retry-After", "30")]
            else:
                if "s" in q:
                    time.sleep(float(q["s"][0]))
                code, cab = 200, []
            cuerpo = b"ok" if code == 200 else b""
            self.send_response(code)
            for k, v in cab:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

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


def test_async_obedece_el_alto_del_contexto_como_la_sync():
    """El sondeo f4d: ante un 429 con ``max_wait_s=0``, la sync hace 1 petición y rechaza las otras 2 con
    ``HostBlocked``; la async, antes del arreglo, hacía 3 y el alto quedaba sin registrar."""
    with _servidor() as (base, st):
        url = base + "/frena"
        resultados = {}
        for via in ("sync", "async"):
            gate = HostGate(max_wait_s=0, jitter_s=0)
            st["llegadas"].clear()
            rechazos = []
            with hostgate.use(gate) as eventos:
                if via == "sync":
                    _, get = make_fetcher()
                    for _ in range(3):
                        try:
                            get(url)
                        except HostBlocked as exc:
                            rechazos.append(exc.retry_after_s)
                else:
                    async def main():
                        _, aget = make_async_fetcher()
                        for _ in range(3):
                            try:
                                await aget(url)
                            except HostBlocked as exc:
                                rechazos.append(exc.retry_after_s)
                    _correr(main())
            resultados[via] = (len(st["llegadas"]), len(rechazos), gate.blocked_until(url) is not None,
                               [e["kind"] for e in eventos])
            assert all(r > 25 for r in rechazos), rechazos
    assert resultados["sync"] == (1, 2, True, ["brake", "timeout", "timeout"])
    assert resultados["async"] == resultados["sync"]


def test_la_espera_del_alto_no_bloquea_el_loop():
    """Con un alto de 0,6 s, la petición sale al vencer, y mientras tanto el loop sigue atendiendo otras tareas."""
    with _servidor() as (base, st):
        gate = HostGate(jitter_s=0, poll_s=0.02)
        url = base + "/x"

        async def main():
            _, aget = make_async_fetcher()
            ticks = []
            fin = asyncio.Event()

            async def reloj():
                while not fin.is_set():
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0.02)
            t_reloj = asyncio.ensure_future(reloj())
            await asyncio.sleep(0.05)
            t0 = time.monotonic()
            gate.hold(url, 0.6, reason="prueba")
            r = await aget(url, timeout=10)
            t1 = time.monotonic()
            fin.set()
            await t_reloj
            return r, t0, t1, [t for t in ticks if t0 < t < t1]
        with hostgate.use(gate):
            r, t0, t1, ticks_durante = _correr(main())
    assert r.status_code == 200
    assert len(st["llegadas"]) == 1 and st["llegadas"][0][0] - t0 >= 0.55   # salió al vencer el alto
    assert t1 - t0 >= 0.55
    assert len(ticks_durante) >= 10, f"el loop quedó bloqueado: {len(ticks_durante)} ticks en {t1 - t0:.2f} s"


def test_half_open_una_sola_prueba_entre_tareas_del_mismo_loop():
    """Al vencer el alto pasa UNA petición de prueba; las demás tareas del loop esperan su resultado (con el dueño de
    la prueba por hilo, todas las tareas del loop eran «el dueño» y salían juntas)."""
    with _servidor() as (base, st):
        gate = HostGate(jitter_s=0, poll_s=0.02)
        url = base + "/x?s=0.4"                    # la prueba tarda 0,4 s en volver

        async def main():
            _, aget = make_async_fetcher()
            gate.hold(url, 0.3, reason="prueba")
            return await asyncio.gather(*(aget(url, timeout=10) for _ in range(5)))
        with hostgate.use(gate):
            rs = _correr(main())
    assert [r.status_code for r in rs] == [200] * 5
    llegadas = sorted(t for t, _ in st["llegadas"])
    assert len(llegadas) == 5
    assert llegadas[1] - llegadas[0] >= 0.3, [round(t - llegadas[0], 3) for t in llegadas]
    assert gate.stats["probes"] == 1


def test_cancelar_mientras_espera_el_alto():
    """Cancelar la tarea durante la espera la corta enseguida, sin petición al servidor; el loop sigue sano."""
    with _servidor() as (base, st):
        gate = HostGate(jitter_s=0, poll_s=0.02)
        url = base + "/x"

        async def main():
            _, aget = make_async_fetcher()
            gate.hold(url, 5.0, reason="prueba")
            inicio = time.monotonic()
            t = asyncio.ensure_future(aget(url, timeout=10))
            await asyncio.sleep(0.2)
            t.cancel()
            with pytest.raises(asyncio.CancelledError):
                await t
            total = time.monotonic() - inicio
            gate.release(url)
            r = await aget(url, timeout=10)
            return total, r
        with hostgate.use(gate):
            total, r = _correr(main())
    assert total < 1.5, f"la cancelación esperó el alto entero ({total:.2f} s)"
    assert r.status_code == 200 and len(st["llegadas"]) == 1


def test_alto_con_archivo_compartido_en_la_via_async(tmp_path):
    """Con ``shared_file`` el freno de la vía async queda publicado: otro ``HostGate`` sobre el mismo archivo (otro
    proceso, en la práctica) lo ve, y la siguiente petición async se rechaza sin salir."""
    with _servidor() as (base, st):
        ruta = tmp_path / "alto"
        gate = HostGate(shared_file=ruta, max_wait_s=0, jitter_s=0)
        url = base + "/frena"

        async def main():
            _, aget = make_async_fetcher()
            r = await aget(url)
            with pytest.raises(HostBlocked):
                await aget(url)
            return r.status_code
        with hostgate.use(gate):
            assert _correr(main()) == 429
        assert len(st["llegadas"]) == 1
    assert HostGate(shared_file=ruta).blocked_until(url) is not None


def test_sin_alto_activo_la_via_async_no_cambia():
    """Opt-in: sin ``hostgate.use`` (ni ``Config.host_gate``) la vía async pide como antes (3 de 3 ante el 429)."""
    with _servidor() as (base, st):
        async def main():
            _, aget = make_async_fetcher()
            return [(await aget(base + "/frena")).status_code for _ in range(3)]
        assert _correr(main()) == [429, 429, 429]
        assert len(st["llegadas"]) == 3


def test_otro_contextvar_del_llamador_llega_al_salto():
    """El greenlet ve el contexto de la tarea que llama (no solo el alto): el ``hostgate.use`` de OTRA tarea con
    otro alto no se mezcla con el suyo."""
    with _servidor() as (base, st):
        a, b = HostGate(jitter_s=0, max_wait_s=0), HostGate(jitter_s=0, max_wait_s=0)
        url = base + "/frena"

        async def con(gate):
            with hostgate.use(gate):
                _, aget = make_async_fetcher()
                r = await aget(url)
                return r.status_code

        async def main():
            return await asyncio.gather(con(a), con(b))
        assert _correr(main()) == [429, 429]
    assert a.blocked_until(url) is not None and b.blocked_until(url) is not None
    assert a.stats["brakes"] == 1 and b.stats["brakes"] == 1


def test_con_httpx_no_hay_via_async(monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    assert make_async_fetcher() is None
