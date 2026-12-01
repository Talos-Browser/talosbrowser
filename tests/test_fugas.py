"""Fugas medidas en la corrida larga (``bench/soak.py``): lo que Talos retiene por operación debe quedar acotado.

Sin navegador. Cada prueba repite la operación N veces y exige que la memoria de Python retenida (``tracemalloc``)
crezca MENOS de lo que crecía con el defecto, con holgura grande para no depender de la máquina."""
import gc
import os
import threading
import tracemalloc

import pytest

from talos import session_cookies as S


def _retenido(op, vueltas: int, calentar: int = 20) -> int:
    for _ in range(calentar):
        op()
    gc.collect()
    tracemalloc.start()
    try:
        antes = tracemalloc.get_traced_memory()[0]
        for _ in range(vueltas):
            op()
        gc.collect()
        return tracemalloc.get_traced_memory()[0] - antes
    finally:
        tracemalloc.stop()


@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")
def test_dpapi_no_retiene_memoria_por_llamada():
    """Antes cada ``_dpapi`` definía una ``ctypes.Structure`` y cargaba las DLL otra vez: unos 11 KB retenidos para
    siempre por llamada (300 vueltas = más de 3 MB). Ahora la clase y las firmas se crean una vez."""
    datos = b"x" * 512

    def op():
        assert S._unseal(S._seal(datos)) == datos

    crecio = _retenido(op, 300)
    assert crecio < 400_000, f"retenidos {crecio} bytes tras 300 vueltas de cifrar y descifrar"


@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")
def test_dpapi_crea_una_sola_clase_de_blob():
    S._dpapi(b"a", protect=True)
    primera = S._dpapi_api()["Blob"]
    for _ in range(5):
        S._dpapi(b"a", protect=True)
    assert S._dpapi_api()["Blob"] is primera


# ---- ciclos de Playwright (handles) ----------------------------------------------------------------------------
def test_recolectar_ciclos_limita_la_frecuencia(monkeypatch):
    from talos import browser as B
    llamadas = []
    monkeypatch.setattr(B.gc, "collect", lambda *a: llamadas.append(1) or 0)
    reloj = [100.0]
    monkeypatch.setattr(B.time, "monotonic", lambda: reloj[0])
    monkeypatch.setattr(B, "_gc_ultima", 0.0)
    assert B._recolectar_ciclos() is True            # la primera corre
    assert B._recolectar_ciclos() is False           # dentro del intervalo no
    reloj[0] += B._GC_CADA_S + 0.1
    assert B._recolectar_ciclos() is True
    assert B._recolectar_ciclos(forzar=True) is True  # forzada siempre corre
    assert len(llamadas) == 3


def test_cerrar_un_contexto_y_el_navegador_recolectan(tmp_path, monkeypatch):
    from _fake_pw import browser_with
    from talos import browser as B
    from talos.config import Config
    llamadas = []
    monkeypatch.setattr(B, "_recolectar_ciclos", lambda forzar=False: llamadas.append(forzar))
    br = browser_with(Config(storage_dir=tmp_path))
    with br.context("x"):
        assert llamadas == []
    assert llamadas == [False]                       # al salir del contexto
    br.stop()
    assert llamadas == [False, True]                 # y al parar el navegador


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(os.name != "nt", reason="el censo de handles es de Windows")
@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_contextos_con_chromium_real_no_acumulan_handles(tmp_path, monkeypatch):
    """Cada contexto cerrado dejaba ~25 semáforos del SO (un Lock de Python en Windows) en ciclos de objetos de
    Playwright hasta una recolección completa. Con el recolector apagado, 25 vueltas sin el arreglo dejaban más de
    600; con él, quedan los de la última vuelta."""
    import ctypes
    import http.server
    from talos import browser as B
    from talos.config import Config, Headless

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            cuerpo = b"<html><body>" + b"".join(b'<img src="/i%d.png">' % i for i in range(10)) + b"</body></html>"
            self.send_response(200)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}/"
    k32 = ctypes.WinDLL("kernel32")
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.GetProcessHandleCount.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]

    def handles() -> int:
        n = ctypes.c_ulong()
        k32.GetProcessHandleCount(k32.GetCurrentProcess(), ctypes.byref(n))
        return n.value

    monkeypatch.setattr(B, "_GC_CADA_S", 0.0)
    gc.collect()
    gc.disable()
    try:
        with TalosBrowserCtx(Config(storage_dir=tmp_path, headless=Headless("new"), min_delay_ms=0,
                                    max_delay_ms=0)) as nav:
            def vuelta():
                with nav.context("c") as ctx:
                    ctx.new_page().goto(base)
            for _ in range(3):
                vuelta()
            antes = handles()
            for _ in range(25):
                vuelta()
            crecio = handles() - antes
    finally:
        gc.enable()
        srv.shutdown()
        srv.server_close()
    assert crecio < 150, f"{crecio} handles más tras 25 contextos"


def TalosBrowserCtx(cfg):
    from talos.browser import TalosBrowser
    return TalosBrowser(cfg)


def test_cerrar_el_anfitrion_recolecta_una_sola_vez(tmp_path, monkeypatch):
    from talos import account as A
    llamadas = []
    monkeypatch.setattr(A.gc, "collect", lambda *a: llamadas.append(1) or 0)
    h = A.SessionHost("fugas", storage_dir=tmp_path, check_url="http://127.0.0.1:9/p", login_when="url:/login")
    h.close()
    h.close()                                        # idempotente
    assert len(llamadas) == 1
