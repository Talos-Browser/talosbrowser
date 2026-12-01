"""Pruebas de :class:`talos.aio.AsyncTalos` con dobles (sin navegador ni red).

Se comprueba: orden de entrada, aislamiento de fallos, un Talos por hilo usado solo en SU hilo, tope de hilos,
perfiles aislados por hilo (``<identidad>#w<n>``), cancelación (lo que no empezó no corre; lo que corre termina y se
descarta), ``aclose`` idempotente, hilos que terminan (también sin ``aclose`` y al salir el proceso), recursos por
hilo cerrados en su hilo (``close_pool``/``shutdown_shared_driver``) y el estado compartido (limitador de ritmo,
registro de evidencia) igual que con ``ParallelBatch``.
"""
import asyncio
import contextlib
import gc
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from talos.aio import AsyncTalos
from talos.recipe import Recipe
from talos.runner import RunResult

REC = Recipe("r", start_url="http://a.test/{query}", identity="base")


class _Reg:
    """Registro compartido entre los Talos de cada hilo."""

    def __init__(self):
        self.mu = threading.Lock()
        self.hechos = []          # (query, identity, hilo)
        self.hechos_lectura = []
        self.activos = 0
        self.pico = 0
        self.talos = []

    def entra(self):
        with self.mu:
            self.activos += 1
            self.pico = max(self.pico, self.activos)

    def sale(self):
        with self.mu:
            self.activos -= 1


class _Cfg:
    def __init__(self, storage_dir=None, **kw):
        self.storage_dir = storage_dir
        self.min_delay_ms = kw.get("min_delay_ms", 0)
        self.max_delay_ms = kw.get("max_delay_ms", 0)
        self.provenance_ledger = kw.get("provenance_ledger")
        self.provenance_key = None


class _FakeTalos:
    def __init__(self, reg, cfg, demora=None, evento=None):
        self.reg = reg
        self.config = cfg
        self.dueño = threading.get_ident()       # hilo que lo construyó
        self.demora = demora or {}
        self.evento = evento or {}
        with reg.mu:
            reg.talos.append(self)

    def _en_su_hilo(self):
        assert threading.get_ident() == self.dueño, "un Talos se usó desde otro hilo"

    def run_recipe(self, recipe, query="", **kw):
        self._en_su_hilo()
        self.reg.entra()
        try:
            ev = self.evento.get(query)
            if ev is not None:
                assert ev.wait(10)
            time.sleep(self.demora.get(query, 0.0))
            if query == "boom":
                raise ValueError("falla sintética")
            if query == "none":
                return None
            with self.reg.mu:
                self.reg.hechos.append((query, kw.get("identity"), threading.get_ident()))
            return RunResult(recipe.name, query, ok=True, data={"q": query, "params": kw.get("params")},
                             meta={"kw": sorted(kw)})
        finally:
            self.reg.sale()

    def read(self, url, **kw):
        self._en_su_hilo()
        from talos.reader import ReadResult
        if "boom" in url:
            raise RuntimeError("lectura rota")
        with self.reg.mu:
            self.reg.hechos_lectura.append((url, kw.get("identity"), threading.get_ident()))
        return ReadResult(url=url, final_url=url, ok=True, markdown=url)


def _fabrica(reg, cfg=None, **kw):
    return lambda: _FakeTalos(reg, cfg or _Cfg(), **kw)


def _hilos_aio():
    return [t for t in threading.enumerate() if t.name.startswith("talos-aio")]


@pytest.fixture(autouse=True)
def _sin_hilos_sueltos():
    yield
    fin = time.monotonic() + 10
    while _hilos_aio() and time.monotonic() < fin:
        time.sleep(0.02)
    assert not _hilos_aio(), f"quedaron hilos vivos: {_hilos_aio()}"


# ---- orden, aislamiento y un Talos por hilo -------------------------------------------------------------------
def test_run_many_preserva_el_orden_aunque_terminen_desordenados():
    reg = _Reg()
    qs = [f"q{i}" for i in range(8)]
    demora = {q: 0.15 if i % 3 == 0 else 0.0 for i, q in enumerate(qs)}

    async def main():
        async with AsyncTalos(_fabrica(reg, demora=demora), max_workers=3) as at:
            return [r async for r in at.run_many(REC, qs, params_for=lambda q: {"p": q})]
    out = asyncio.run(main())
    assert [r.query for r in out] == qs
    assert all(r.ok for r in out)
    assert [r.data["params"] for r in out] == [{"p": q} for q in qs]


def test_gather_y_aislamiento_de_fallos():
    reg = _Reg()

    def params_for(q):
        if q == "pmal":
            raise KeyError("falta")
        return None

    async def main():
        async with AsyncTalos(_fabrica(reg), max_workers=2) as at:
            uno = await asyncio.gather(*(at.run_recipe(REC, q) for q in ["a", "boom", "b", "none"]))
            muchos = [r async for r in at.run_many(REC, ["x", "pmal", "y"], params_for=params_for)]
            return uno, muchos
    uno, muchos = asyncio.run(main())
    assert [r.query for r in uno] == ["a", "boom", "b", "none"]
    assert [r.ok for r in uno] == [True, False, True, False]
    assert uno[1].meta["batch_error"] == "run_recipe" and "ValueError" in uno[1].error
    assert uno[3].meta["batch_error"] == "none_result"
    assert [r.ok for r in muchos] == [True, False, True]
    assert muchos[1].meta["batch_error"] == "params_for"


def test_fallo_al_construir_el_talos_es_un_resultado_fallido():
    def fabrica():
        raise RuntimeError("no arranca")

    async def main():
        async with AsyncTalos(fabrica, max_workers=2) as at:
            r = await at.run_recipe(REC, "a")
            rr = await at.read("http://a.test/")
            return r, rr
    r, rr = asyncio.run(main())
    assert not r.ok and "no arranca" in r.error and r.meta["batch_error"] == "run_recipe"
    assert not rr.ok and rr.meta["batch_error"] == "read"


def test_un_talos_por_hilo_y_tope_de_hilos():
    reg = _Reg()
    qs = [f"q{i}" for i in range(12)]

    async def main():
        async with AsyncTalos(_fabrica(reg, demora={q: 0.05 for q in qs}), max_workers=3) as at:
            out = [r async for r in at.run_many(REC, qs)]
            return out, len(at.threads)
    out, nhilos = asyncio.run(main())
    assert all(r.ok for r in out)
    assert nhilos == 3 and reg.pico <= 3
    assert len(reg.talos) == 3                                        # uno por hilo, no uno por consulta
    assert len({t.dueño for t in reg.talos}) == 3
    hilos_usados = {h for _, _, h in reg.hechos}
    assert hilos_usados <= {t.dueño for t in reg.talos}               # cada consulta corrió en el hilo de su Talos


def test_no_lanza_mas_hilos_que_trabajos():
    reg = _Reg()

    async def main():
        async with AsyncTalos(_fabrica(reg), max_workers=8) as at:
            for q in ["a", "b", "c"]:                                 # en serie: un solo hilo basta
                assert (await at.run_recipe(REC, q)).ok
            return len(at.threads)
    assert asyncio.run(main()) == 1


# ---- perfiles aislados por hilo --------------------------------------------------------------------------------
def test_cada_hilo_tiene_su_perfil_para_recetas_y_lecturas(tmp_path):
    reg = _Reg()
    ev = threading.Event()
    qs = ["a", "b", "c"]

    async def main():
        # los tres primeros esperan al evento: así cada uno cae en un hilo distinto
        async with AsyncTalos(_fabrica(reg, _Cfg(storage_dir=tmp_path), evento={q: ev for q in qs}),
                              max_workers=3) as at:
            tareas = [asyncio.ensure_future(at.run_recipe(REC, q)) for q in qs]
            await asyncio.sleep(0.3)
            ev.set()
            out = await asyncio.gather(*tareas)
            lect = await asyncio.gather(*(at.read(f"http://a.test/{i}") for i in range(6)))
            con_id = await at.run_recipe(REC, "z", identity="otra")
            return out, lect, con_id
    out, lect, con_id = asyncio.run(main())
    assert all(r.ok for r in out) and all(r.ok for r in lect) and con_id.ok
    ids = sorted((i or "") for q, i, _ in reg.hechos if q in qs)
    assert ids == ["", "base#w1", "base#w2"]                          # hilo 0: base (sin cambio); 1 y 2: clones
    por_hilo = {}
    for _, i, h in reg.hechos_lectura:
        por_hilo.setdefault(h, set()).add(i or "default")         # sin identity= el lector usa "default"
    assert all(len(v) == 1 for v in por_hilo.values())                # un hilo siempre lee con el mismo perfil
    assert len({next(iter(v)) for v in por_hilo.values()}) == len(por_hilo)   # y dos hilos nunca con el mismo
    assert {next(iter(v)) for v in por_hilo.values()} <= {"default", "default#w1", "default#w2"}
    z = [i for q, i, _ in reg.hechos if q == "z"][0]
    assert z in ("otra", "otra#w1", "otra#w2")                         # identity= del llamador es la base


# ---- cancelación -----------------------------------------------------------------------------------------------
def test_cancelar_lo_que_no_empezo_no_lo_corre_y_lo_en_vuelo_termina_y_se_descarta():
    reg = _Reg()
    ev = threading.Event()

    async def main():
        at = AsyncTalos(_fabrica(reg, evento={"lento": ev}), max_workers=1)
        en_vuelo = asyncio.ensure_future(at.run_recipe(REC, "lento"))
        await asyncio.sleep(0.2)                                       # 'lento' ya corre en el único hilo
        en_cola = asyncio.ensure_future(at.run_recipe(REC, "encolado"))
        await asyncio.sleep(0.05)
        en_cola.cancel()
        en_vuelo.cancel()
        for t in (en_cola, en_vuelo):
            with pytest.raises(asyncio.CancelledError):
                await t
        ev.set()                                                       # el ítem en vuelo termina en su hilo
        siguiente = await at.run_recipe(REC, "despues")                # el hilo sigue sano
        await at.aclose()
        return siguiente
    siguiente = asyncio.run(main())
    hechos = [q for q, _, _ in reg.hechos]
    assert hechos == ["lento", "despues"]                              # 'encolado' nunca corrió
    assert siguiente.ok


def test_romper_run_many_retira_lo_que_no_empezo():
    reg = _Reg()
    qs = [f"q{i}" for i in range(6)]

    async def main():
        async with AsyncTalos(_fabrica(reg, demora={q: 0.1 for q in qs}), max_workers=1) as at:
            async with contextlib.aclosing(at.run_many(REC, qs)) as it:
                async for r in it:
                    assert r.query == "q0"
                    break
    asyncio.run(main())
    assert len(reg.hechos) <= 2                                        # q0 y, a lo sumo, el que ya estaba en vuelo


def test_aclose_idempotente_retira_pendientes_y_no_admite_mas():
    reg = _Reg()
    ev = threading.Event()

    async def main():
        at = AsyncTalos(_fabrica(reg, evento={"lento": ev}), max_workers=1)
        vuelo = asyncio.ensure_future(at.run_recipe(REC, "lento"))
        await asyncio.sleep(0.2)
        cola = asyncio.ensure_future(at.run_recipe(REC, "nunca"))
        await asyncio.sleep(0.05)
        cierre = asyncio.ensure_future(at.aclose())
        await asyncio.sleep(0.1)
        assert not cierre.done()                                      # espera al ítem en vuelo
        with pytest.raises(asyncio.CancelledError):
            await cola                                                 # lo pendiente se retiró
        ev.set()
        r = await vuelo                                                # lo en vuelo terminó y se entregó
        await cierre
        await at.aclose()                                              # segunda vez: no-op
        at.close()                                                     # y la versión sync también
        with pytest.raises(RuntimeError):
            await at.run_recipe(REC, "tarde")
        return at, r
    at, r = asyncio.run(main())
    assert r.ok and at.closed
    assert all(not h.is_alive() for h in at.threads)
    assert [q for q, _, _ in reg.hechos] == ["lento"]


def test_cancelar_aclose_no_deja_hilos():
    reg = _Reg()
    ev = threading.Event()

    async def main():
        at = AsyncTalos(_fabrica(reg, evento={"lento": ev}), max_workers=2)
        vuelo = asyncio.ensure_future(at.run_recipe(REC, "lento"))
        await asyncio.sleep(0.2)
        cierre = asyncio.ensure_future(at.aclose())
        await asyncio.sleep(0.05)
        cierre.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cierre
        ev.set()
        await vuelo
        return at
    at = asyncio.run(main())
    for h in at.threads:
        h.join(5)
    assert all(not h.is_alive() for h in at.threads)


# ---- recursos por hilo ---------------------------------------------------------------------------------------
def test_cada_hilo_cierra_sus_recursos_en_su_hilo(monkeypatch):
    from talos import browser as B
    from talos import http as H
    cerrados = {"pool": [], "driver": []}
    monkeypatch.setattr(H, "close_pool", lambda: cerrados["pool"].append(threading.get_ident()))
    monkeypatch.setattr(B, "shutdown_shared_driver", lambda: cerrados["driver"].append(threading.get_ident()))
    reg = _Reg()
    qs = [f"q{i}" for i in range(6)]

    async def main():
        async with AsyncTalos(_fabrica(reg, demora={q: 0.05 for q in qs}), max_workers=3) as at:
            [r async for r in at.run_many(REC, qs)]
            return {h.ident for h in at.threads}
    idents = asyncio.run(main())
    assert sorted(cerrados["pool"]) == sorted(idents)                 # una vez por hilo, en ESE hilo
    assert sorted(cerrados["driver"]) == sorted(idents)


# ---- call: lo bloqueante que no es receta ----------------------------------------------------------------------
def test_call_corre_en_un_hilo_del_grupo_y_la_excepcion_sube_sin_traceback_del_hilo():
    reg = _Reg()

    def info(w, x):
        return (w.index, threading.current_thread().name, x, w.talos.dueño == threading.get_ident())

    def revienta_en_el_hilo(w):
        raise LookupError("del hilo")

    async def main():
        async with AsyncTalos(_fabrica(reg), max_workers=1) as at:
            r = await at.call(info, 7)
            try:
                await at.call(revienta_en_el_hilo)
            except LookupError as exc:
                return r, exc
    r, exc = asyncio.run(main())
    assert r[0] == 0 and r[1].startswith("talos-aio") and r[2] == 7 and r[3] is True
    nombres = []
    tb = exc.__traceback__
    while tb is not None:
        nombres.append(tb.tb_frame.f_code.co_name)
        tb = tb.tb_next
    assert "revienta_en_el_hilo" not in nombres                       # los frames del hilo no viajan


# ---- sin aclose: loop cerrado, instancia olvidada, proceso que sale ------------------------------------------
def test_instancia_olvidada_tras_cerrar_el_loop_despide_a_sus_hilos():
    reg = _Reg()

    async def main():
        at = AsyncTalos(_fabrica(reg), max_workers=2)
        await asyncio.gather(at.run_recipe(REC, "a"), at.run_recipe(REC, "b"))
        return [h for h in at.threads]                                 # sin aclose; el loop se cierra al volver
    hilos = asyncio.run(main())
    gc.collect()
    for h in hilos:
        h.join(5)
    assert all(not h.is_alive() for h in hilos)


def test_el_resultado_tras_cerrar_el_loop_se_descarta_sin_romper_el_hilo():
    reg = _Reg()
    ev = threading.Event()
    guardado = {}

    async def main():
        at = guardado["at"] = AsyncTalos(_fabrica(reg, evento={"lento": ev}), max_workers=1)
        asyncio.ensure_future(at.run_recipe(REC, "lento"))
        await asyncio.sleep(0.2)                                       # el loop se cierra con el ítem en vuelo
    asyncio.run(main())
    ev.set()
    at = guardado.pop("at")
    assert at.close(timeout=10) is True
    assert [q for q, _, _ in reg.hechos] == ["lento"]


@pytest.mark.parametrize("en_vuelo", [False, True])
def test_el_proceso_sale_sin_aclose_y_sin_colgarse(tmp_path, en_vuelo):
    raiz = Path(__file__).resolve().parents[1]
    script = textwrap.dedent(f"""
        import asyncio, sys, threading, time
        sys.path.insert(0, {str(raiz)!r})
        from talos.aio import AsyncTalos
        from talos.runner import RunResult

        class T:
            config = None
            def run_recipe(self, recipe, query="", **kw):
                time.sleep(1.0 if query == "lento" else 0.0)
                print("HECHO", query, flush=True)
                return RunResult("r", query, ok=True)

        GUARDA = []
        async def main():
            at = AsyncTalos(T, max_workers=2)
            GUARDA.append(at)                         # viva hasta el final del intérprete: solo el gancho la cierra
            print((await at.run_recipe(None, "a")).ok, flush=True)
            if {en_vuelo!r}:
                asyncio.ensure_future(at.run_recipe(None, "lento"))
                await asyncio.sleep(0.1)
        asyncio.run(main())
        print("FIN", flush=True)
    """)
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    dt = time.monotonic() - t0
    assert p.returncode == 0, p.stderr
    assert "True" in p.stdout and "FIN" in p.stdout
    if en_vuelo:
        assert "HECHO lento" in p.stdout                               # lo en vuelo terminó antes de salir
    assert dt < 30


# ---- estado compartido igual que con ParallelBatch ---------------------------------------------------------------
def test_limitador_de_ritmo_compartido_entre_hilos():
    reg = _Reg()
    cfg = _Cfg(min_delay_ms=250, max_delay_ms=250)
    marcas = []
    mu = threading.Lock()

    class _T(_FakeTalos):
        def run_recipe(self, recipe, query="", **kw):
            self._en_su_hilo()
            self._rate_limiter.wait("http://mismo.test/x")
            with mu:
                marcas.append(time.monotonic())
            return RunResult(recipe.name, query, ok=True)

    async def main():
        async with AsyncTalos(lambda: _T(reg, cfg), max_workers=4) as at:
            out = [r async for r in at.run_many(REC, [f"q{i}" for i in range(6)])]
            return out
    out = asyncio.run(main())
    assert all(r.ok for r in out)
    assert len({id(t._rate_limiter) for t in reg.talos}) == 1          # UN limitador para todos los hilos
    marcas.sort()
    huecos = [b - a for a, b in zip(marcas, marcas[1:])]
    assert min(huecos) >= 0.2, huecos                                  # el mismo dominio se espacia GLOBALMENTE


def test_registro_de_evidencia_desde_varios_hilos_queda_encadenado(tmp_path):
    from talos.provenance import seal_evidence, verify_file
    from talos.result import Evidence
    import hashlib
    reg = _Reg()
    ledger = tmp_path / "ledger.jsonl"
    cfg = _Cfg(provenance_ledger=ledger)

    class _T(_FakeTalos):
        def run_recipe(self, recipe, query="", **kw):
            self._en_su_hilo()
            html = tmp_path / f"{query}.html"
            datos = f"<p>{query}</p>".encode()
            html.write_bytes(datos)
            ev = Evidence(screenshot_path=None, html_path=html, sha256=hashlib.sha256(datos).hexdigest(),
                          captured_at="2026-10-20T00:00:00Z")
            assert seal_evidence(self, ev, meta={"q": query})
            return RunResult(recipe.name, query, ok=True)

    qs = [f"q{i}" for i in range(16)]

    async def main():
        async with AsyncTalos(lambda: _T(reg, cfg), max_workers=4) as at:
            return [r async for r in at.run_many(REC, qs)]
    out = asyncio.run(main())
    assert all(r.ok for r in out)
    assert len({id(t._prov_ledger) for t in reg.talos}) == len(reg.talos) >= 2   # un registro por Talos
    rep = verify_file(ledger, expected_count=16)
    assert rep.ok, rep


def test_session_host_un_solo_inicio_desde_los_hilos_del_grupo(tmp_path):
    from _http_ctx import HttpContext, login_http
    from _login_site import Sitio, servir
    from talos.account import SessionHost
    import test_account as TA
    reg = _Reg()
    sitio = Sitio(login_delay_s=0.4)
    with servir(sitio) as base:
        host = SessionHost("cuenta-aio", storage_dir=tmp_path, check_url=base + "/panel", login_when=TA.LW,
                           login=login_http(base))
        host.adopt_session(TA.VIEJA)

        def tarea(w):
            ctx = HttpContext()
            host.ensure_login(ctx, timeout_s=30)
            return TA._dato(ctx, base), w.index

        async def main():
            async with AsyncTalos(_fabrica(reg), max_workers=4) as at:
                return await asyncio.gather(*(at.call(tarea) for _ in range(4)))
        out = asyncio.run(main())
    assert [ok for ok, _ in out] == [True] * 4
    assert len({i for _, i in out}) >= 2                               # de verdad desde hilos distintos
    assert sitio.inicios == 1 and host.logins == 1


def test_finalizador_con_el_candado_tomado_en_el_mismo_hilo_no_se_bloquea():
    """El GC puede disparar el finalizador (``apagar``) en cualquier asignación, también dentro de ``enviar`` con el
    candado del grupo tomado por ese hilo: no debe colgarse (RLock)."""
    at = AsyncTalos(_fabrica(_Reg()), max_workers=1)
    g = at._grupo

    def con_candado():
        with g.mu:
            g.apagar(True)
    h = threading.Thread(target=con_candado)
    h.start()
    h.join(5)
    assert not h.is_alive(), "deadlock: apagar con mu tomado por el mismo hilo"
    assert at.closed and at.close(timeout=5)


def test_validacion_de_argumentos():
    with pytest.raises(TypeError):
        AsyncTalos(None)
    with pytest.raises(ValueError):
        AsyncTalos(lambda: None, max_workers=0)
