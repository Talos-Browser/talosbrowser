"""Medición de rendimiento HTTP contra bench/techo_server.py (127.0.0.1). Una biblioteca por proceso.

  python bench/techo_http.py --lib talos_fetch --mode seq --port P --n 2000
  python bench/techo_http.py --lib httpx_async --mode conc --port P --n 4000 --conc 32
  python bench/techo_http.py --lib talos_download --mode big --port P --mb 200

Imprime una línea JSON. Los referentes (httpx, niquests, aiohttp, curl_cffi) deben estar en el entorno;
Talos solo se importa para las bibliotecas ``talos_*``.
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
import time


def _rss_mb():
    try:
        import psutil
        mi = psutil.Process().memory_info()
        return (getattr(mi, "peak_wset", None) or mi.rss) / 1048576
    except Exception:  # noqa: BLE001
        return None


def sync_factory(lib, base):
    """Devuelve (get, cerrar): get(path)->bytes."""
    if lib in ("talos_fetch", "talos_req"):
        from talos.http import make_fetcher, make_requester
        if lib == "talos_fetch":
            _, g = make_fetcher()
            return (lambda p: g(base + p).content), (lambda: None)
        _, r = make_requester()
        return (lambda p: r("GET", base + p).content), (lambda: None)
    if lib == "httpx":
        import httpx
        c = httpx.Client()
        return (lambda p: c.get(base + p).content), c.close
    if lib == "curl":
        from curl_cffi import requests as cr
        s = cr.Session()
        return (lambda p: s.get(base + p).content), s.close
    if lib == "curl_imp":
        from curl_cffi import requests as cr
        s = cr.Session(impersonate="chrome")
        return (lambda p: s.get(base + p).content), s.close
    if lib == "niquests":
        import niquests
        s = niquests.Session()
        return (lambda p: s.get(base + p).content), s.close
    if lib == "requests":
        import requests
        s = requests.Session()
        return (lambda p: s.get(base + p).content), s.close
    raise SystemExit("lib sync desconocida " + lib)


def run_seq(lib, base, n):
    get, cerrar = sync_factory(lib, base)
    for _ in range(50):
        get("/small")
    lat = []
    t0 = time.perf_counter()
    for _ in range(n):
        a = time.perf_counter()
        b = get("/small")
        lat.append(time.perf_counter() - a)
        assert len(b) > 1000
    dt = time.perf_counter() - t0
    cerrar()
    lat.sort()
    return {"rps": n / dt, "p50_ms": lat[n // 2] * 1e3, "p99_ms": lat[int(n * .99)] * 1e3}


def run_threads(lib, base, n, conc):
    """Un cliente por hilo (así se usa Talos: cliente persistente por hilo)."""
    por = n // conc
    barrera = threading.Barrier(conc + 1)
    errs = []

    def w():
        get, cerrar = sync_factory(lib, base)
        get("/small")
        barrera.wait()
        try:
            for _ in range(por):
                get("/small")
        except Exception as e:  # noqa: BLE001
            errs.append(repr(e))
        cerrar()

    ts = [threading.Thread(target=w) for _ in range(conc)]
    for t in ts:
        t.start()
    barrera.wait()
    t0 = time.perf_counter()
    for t in ts:
        t.join()
    dt = time.perf_counter() - t0
    return {"rps": por * conc / dt, "errores": len(errs)}


async def _async_runner(lib, base, n, conc):
    sem = asyncio.Semaphore(conc)
    if lib == "httpx_async":
        import httpx
        c = httpx.AsyncClient(limits=httpx.Limits(max_connections=conc, max_keepalive_connections=conc))

        async def g():
            return (await c.get(base + "/small")).content
        close = c.aclose
    elif lib == "curl_async":
        from curl_cffi.requests import AsyncSession
        c = AsyncSession(max_clients=conc)

        async def g():
            return (await c.get(base + "/small")).content
        close = c.close
    elif lib == "niquests_async":
        import niquests
        c = niquests.AsyncSession(pool_maxsize=conc)

        async def g():
            return (await c.get(base + "/small")).content
        close = c.close
    elif lib == "curl_async_imp":                    # el referente justo de talos_async: misma impersonación
        from curl_cffi.requests import AsyncSession
        c = AsyncSession(impersonate="chrome", max_clients=conc)

        async def g():
            return (await c.get(base + "/small")).content
        close = c.close
    elif lib == "talos_async":                       # talos.aio.make_async_fetcher (curl_cffi AsyncSession)
        from talos.aio import aclose_http, make_async_fetcher
        _, ag = make_async_fetcher(max_clients=conc)

        async def g():
            return (await ag(base + "/small")).content
        close = aclose_http
    elif lib == "aiohttp":
        import aiohttp
        c = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=conc))

        async def g():
            async with c.get(base + "/small") as r:
                return await r.read()
        close = c.close
    else:
        raise SystemExit("lib async desconocida " + lib)

    async def one():
        async with sem:
            await g()
    await asyncio.gather(*[one() for _ in range(conc)])
    t0 = time.perf_counter()
    await asyncio.gather(*[one() for _ in range(n)])
    dt = time.perf_counter() - t0
    await close()
    return {"rps": n / dt}


def run_big(lib, base, mb, ruta="/big"):
    url = f"{base}{ruta}?mb={mb}"
    d = tempfile.mkdtemp(prefix="techo_big_")
    t0 = time.perf_counter()
    tam = 0
    extra = {}
    if lib in ("talos_download", "talos_download_default", "talos_download_sintope"):
        from talos.download import download
        kw = dict(max_bytes=mb * 1048576 + 1024) if lib != "talos_download_default" else {}
        # sintope: sin total_timeout (no usa el hilo lector + cola); aísla su costo
        kw["total_timeout"] = None if lib == "talos_download_sintope" else 600
        r = download({}, url, d, accept_types=("*/*",), timeout=60, **kw)
        tam = r.size
        extra = {"ok": r.ok, "reason": r.reason}
    elif lib == "httpx":
        import httpx
        with httpx.Client(timeout=60) as c, c.stream("GET", url) as r, open(os.path.join(d, "f"), "wb") as f:
            for ch in r.iter_bytes(65536):
                tam += len(ch)
                f.write(ch)
    elif lib == "curl":
        from curl_cffi import requests as cr
        s = cr.Session()
        r = s.get(url, stream=True, timeout=60)
        with open(os.path.join(d, "f"), "wb") as f:
            for ch in r.iter_content(65536):
                tam += len(ch)
                f.write(ch)
    elif lib == "niquests":
        import niquests
        with niquests.Session() as s, open(os.path.join(d, "f"), "wb") as f:
            r = s.get(url, stream=True, timeout=60)
            for ch in r.iter_content(65536):
                tam += len(ch)
                f.write(ch)
    else:
        raise SystemExit("lib big desconocida")
    dt = time.perf_counter() - t0
    for nm in os.listdir(d):
        os.remove(os.path.join(d, nm))
    os.rmdir(d)
    return {"MBps": tam / 1048576 / dt, "bytes": tam, "rss_pico_mb": _rss_mb(), **extra}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", required=True)
    ap.add_argument("--mode", choices=("seq", "threads", "conc", "big"), required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--conc", type=int, default=32)
    ap.add_argument("--mb", type=int, default=200)
    ap.add_argument("--ruta", default="/big")
    ap.add_argument("--lat-ms", type=int, default=0, help="latencia simulada por respuesta (ruta /lat/<ms>/...)")
    a = ap.parse_args()
    base = f"http://127.0.0.1:{a.port}" + (f"/lat/{a.lat_ms}" if a.lat_ms else "")
    if a.mode == "seq":
        res = run_seq(a.lib, base, a.n)
    elif a.mode == "threads":
        res = run_threads(a.lib, base, a.n, a.conc)
    elif a.mode == "conc":
        if os.environ.get("TECHO_SELECTOR") and sys.platform == "win32":   # sin el hilo selector extra de curl_cffi
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        res = asyncio.run(_async_runner(a.lib, base, a.n, a.conc))
    else:
        res = run_big(a.lib, base, a.mb, a.ruta)
    res.update(lib=a.lib, mode=a.mode)
    print(json.dumps({k: (round(v, 2) if isinstance(v, float) else v) for k, v in res.items()}))


if __name__ == "__main__":
    main()
