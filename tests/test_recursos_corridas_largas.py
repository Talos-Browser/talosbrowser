"""Recursos en corridas largas: el EvidenceLedger no guarda las entradas en memoria; el hostgate con
``shared_file`` no bloquea el loop de ``aio``; ``WriteGuard.uninstall``; el WARC de una página recibe el tráfico de
todo su contexto (documentado)."""
import gc
import tracemalloc

import pytest

from talos import provenance as P


def _sha(i: int) -> str:
    return format(i, "064x")


def test_ledger_no_retiene_las_entradas_en_memoria(tmp_path):
    """La RAM retenida no crece con la cantidad de entradas (antes: una lista con todas)."""
    led = P.EvidenceLedger(tmp_path / "l.jsonl")
    n = 1200
    gc.collect()
    tracemalloc.start()
    try:
        base = tracemalloc.get_traced_memory()[0]
        for i in range(n):
            led.append(sha256=_sha(i), captured_at="t", meta={"i": i, "relleno": "y" * 200})
        gc.collect()
        retenido = tracemalloc.get_traced_memory()[0] - base
    finally:
        tracemalloc.stop()
    assert len(led) == n
    # Cada entrada pesa ~1 KiB en memoria: guardarlas serían >1 MiB. Solo debe quedar un puñado de objetos.
    assert retenido < 150_000, retenido


def test_ledger_entries_lee_del_disco_y_la_cadena_verifica(tmp_path):
    p = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(p)
    hechas = [led.append(sha256=_sha(i), captured_at=f"t{i}", meta={"i": i}) for i in range(25)]
    assert led.entries() == hechas
    assert len(led) == 25 and led.head == hechas[-1]["entry_hash"]
    assert [e["seq"] for e in led.entries()] == list(range(25))
    otro = P.EvidenceLedger(p)                      # un objeto nuevo sobre el mismo archivo ve lo mismo
    assert otro.entries() == hechas and otro.head == led.head and len(otro) == 25
    nueva = otro.append(sha256=_sha(99), captured_at="t")
    assert nueva["prev"] == hechas[-1]["entry_hash"] and nueva["seq"] == 25
    assert led.entries()[-1] == nueva               # lee el disco: ve lo que escribió el otro objeto
    assert P.verify_file(p).ok


def test_ledger_vacio_y_sin_archivo(tmp_path):
    led = P.EvidenceLedger(tmp_path / "no_existe.jsonl")
    assert led.entries() == [] and len(led) == 0 and led.head == P.GENESIS


# ---- P4.2 · hostgate con shared_file desde aio ---------------------------------------------------------------
def _retraso_maximo_del_loop(tmp_path, retener_s: float) -> float:
    """Otro hilo tiene el bloqueo del archivo compartido ``retener_s``; una petición async pasa por el alto mientras
    una corrutina vecina late cada 10 ms. Devuelve el mayor hueco entre latidos."""
    import asyncio
    import threading
    import time
    from types import SimpleNamespace

    pytest.importorskip("greenlet")
    from talos import aio, hostgate

    gate = hostgate.HostGate(shared_file=tmp_path / "alto.json")
    gate.hold("http://127.0.0.1/", 0.001)          # crea el archivo
    tomado, soltar = threading.Event(), threading.Event()

    def retener():
        with gate._archivo.bloqueo(True):
            tomado.set()
            soltar.wait(retener_s)

    def peticion():
        t = hostgate.antes("http://127.0.0.1/x")
        hostgate.despues("http://127.0.0.1/x", SimpleNamespace(status_code=200, headers={}), t)

    async def main():
        huecos = []
        parar = False

        async def latido():
            ult = time.monotonic()
            while not parar:
                await asyncio.sleep(0.01)
                ahora = time.monotonic()
                huecos.append(ahora - ult)
                ult = ahora

        h = threading.Thread(target=retener, daemon=True)
        h.start()
        tomado.wait(5)
        tarea = asyncio.ensure_future(latido())
        await asyncio.sleep(0.05)
        with hostgate.use(gate):
            await aio._en_greenlet(peticion)
        parar = True
        await tarea
        soltar.set()
        h.join(5)
        return max(huecos)

    return asyncio.run(main())


def test_hostgate_shared_file_no_congela_el_loop_async(tmp_path):
    # El bloqueo del archivo lo tiene otro hilo 0,8 s: la petición espera, pero el loop sigue latiendo.
    hueco = _retraso_maximo_del_loop(tmp_path, 0.8)
    assert hueco < 0.4, hueco


# ---- P4.3 · WriteGuard.uninstall -----------------------------------------------------------------------------
class _Ctx:
    def __init__(self):
        self.rutas = []

    def route(self, patron, fn):
        self.rutas.append((patron, fn))

    def unroute(self, patron, fn=None):
        self.rutas.remove((patron, fn))


class _Pagina(_Ctx):
    def __init__(self, ctx):
        super().__init__()
        self.context = ctx


def test_writeguard_uninstall_quita_las_rutas_de_la_page_y_del_contexto():
    from talos.testing import WriteGuard
    ctx = _Ctx()
    p1, p2 = _Pagina(ctx), _Pagina(ctx)
    g = WriteGuard()
    g.install(p1)
    g.install(p2)
    assert len(p1.rutas) == 1 and len(p2.rutas) == 1 and len(ctx.rutas) == 1     # install, como antes
    g.uninstall()
    assert p1.rutas == [] and p2.rutas == [] and ctx.rutas == []
    g.uninstall()                                   # idempotente
    g.install(p1)                                   # y se puede volver a instalar
    assert len(p1.rutas) == 1 and len(ctx.rutas) == 1


def test_writeguard_como_gestor_de_contexto_y_con_page_cerrada():
    from talos.testing import WriteGuard
    ctx = _Ctx()
    pag = _Pagina(ctx)
    with WriteGuard() as g:
        g.install(pag)
        assert len(ctx.rutas) == 1
        pag.unroute = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("page cerrada"))
    assert ctx.rutas == []                          # la page cerrada no impide quitar la del contexto


# ---- P4.4 · el WARC crudo de una página recibe el tráfico de todo su contexto --------------------------------
def test_warc_crudo_cada_pagina_recibe_el_trafico_de_todo_el_contexto():
    """Documentado en docs/GUIA.md («WARC crudo»): el proxy MITM es del CONTEXTO y no sabe de qué pestaña viene cada
    intercambio, así que el registrador de cada página con ``NavRecorder`` guarda el tráfico de todas."""
    from talos.mitm import MitmProxy
    from talos.warc import NavRecorder, RawExchange

    class _Ctx:
        pass

    class _Pag:
        def __init__(self, ctx):
            self.context = ctx

        def on(self, ev, fn):
            pass

    ctx = _Ctx()
    m = ctx.talos_mitm = MitmProxy()
    try:
        r1 = NavRecorder().install(_Pag(ctx))
        r2 = NavRecorder().install(_Pag(ctx))          # otra pestaña del mismo contexto
        ex = RawExchange(url="https://a.example/x", method="GET", request_head=b"GET /x HTTP/1.1\r\n\r\n",
                         response_head=b"HTTP/1.1 204 No Content\r\n\r\n", status=204)
        sinks, _ = m._registradores()
        m._entregar(sinks, ex)                         # el proxy no distingue la pestaña de origen
        assert len(r1.exchanges()) == 1 and len(r2.exchanges()) == 1
    finally:
        m.close()
