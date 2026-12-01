"""Tests del ejecutor de LOTE PARALELO por hilos (:class:`talos.concurrent.ParallelBatch`).

SIN navegador ni red: se inyecta una FÁBRICA que devuelve un ``_FakeTalos`` cuyo ``run_recipe`` imita la firma
real (``recipe, query="", **kw``) y devuelve un ``RunResult`` canónico. Se verifica: orden de entrada preservado,
enrutamiento de params por consulta, aislamiento de fallos (una excepción no tumba el lote), respeto de
``max_workers`` (contador de concurrencia con lock) y que ``on_result`` se llama por cada resultado.
"""
import threading
import time

import pytest

from talos.concurrent import ParallelBatch
from talos.recipe import Recipe
from talos.runner import RunResult


# --------------------------------------------------------------------------------------------------
# Instrumentación compartida entre los Talos por-hilo (uno por hilo ⇒ el contador DEBE ser compartido)
# --------------------------------------------------------------------------------------------------
class _Meter:
    """Mide la concurrencia REAL: cuántos ``run_recipe`` corren a la vez (peak) y cuántos Talos se crearon."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.made = 0            # nº de veces que se invocó make_talos (= nº de hilos que trabajaron)

    def enter(self):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)

    def exit(self):
        with self.lock:
            self.active -= 1

    def made_one(self):
        with self.lock:
            self.made += 1


class _Recorder:
    """Registro thread-safe de lo que vio cada ``run_recipe`` (para afirmar el enrutamiento de params)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen = {}           # query -> params recibidos

    def note(self, query, params):
        with self.lock:
            self.seen[query] = params


class _FakeTalos:
    """Talos FALSO. ``run_recipe`` replica la firma pública real y devuelve un RunResult canónico.

    Palancas para los tests: ``meter`` (cuenta concurrencia), ``hold`` (query->segundos a dormir, fuerza solape /
    finalización fuera de orden), ``boom_on`` (queries para las que LANZA), ``none_on`` (queries para las que
    devuelve None), ``recorder`` (anota los params vistos)."""

    def __init__(self, *, meter=None, hold=None, boom_on=(), none_on=(), recorder=None):
        self.meter = meter
        self.hold = dict(hold or {})
        self.boom_on = set(boom_on)
        self.none_on = set(none_on)
        self.recorder = recorder

    def run_recipe(self, recipe, query="", **kw):
        params = kw.get("params")
        if self.recorder is not None:
            self.recorder.note(query, params)
        if self.meter is not None:
            self.meter.enter()
        try:
            time.sleep(self.hold.get(query, 0.0))
            if query in self.boom_on:
                raise RuntimeError(f"revienta en {query}")
            if query in self.none_on:
                return None
            return RunResult(getattr(recipe, "name", "r"), query, ok=True,
                             data={"q": query, "params": params})
        finally:
            if self.meter is not None:
                self.meter.exit()


def _factory(meter=None, **kw):
    """Devuelve un ``make_talos`` que construye un ``_FakeTalos`` nuevo por hilo (contando la creación)."""
    def make():
        if meter is not None:
            meter.made_one()
        return _FakeTalos(meter=meter, **kw)
    return make


def _recipe():
    return Recipe("lote")


# --------------------------------------------------------------------------------------------------
# Orden preservado + enrutamiento de params
# --------------------------------------------------------------------------------------------------
def test_preserva_orden_de_entrada_aunque_terminen_fuera_de_orden():
    queries = [f"q{i}" for i in range(10)]
    # Las primeras consultas duermen MÁS → terminan de últimas: si el ejecutor colocara por orden de
    # finalización, la lista saldría revuelta. Debe salir en orden de ENTRADA igualmente.
    hold = {f"q{i}": (10 - i) * 0.005 for i in range(10)}
    batch = ParallelBatch(_factory(hold=hold), max_workers=5)
    out = batch.run(_recipe(), queries)

    assert [r.query for r in out] == queries
    assert [r.data["q"] for r in out] == queries
    assert all(r.ok for r in out)


def test_params_for_se_enruta_por_consulta():
    queries = ["1234", "80777", "52111"]
    rec = _Recorder()
    batch = ParallelBatch(_factory(recorder=rec), max_workers=3)
    out = batch.run(_recipe(), queries, params_for=lambda q: {"cedula": q, "n": len(q)})

    esperado = {q: {"cedula": q, "n": len(q)} for q in queries}
    assert rec.seen == esperado
    # y el params efectivamente usado viaja en el resultado, en orden
    assert [r.data["params"] for r in out] == [esperado[q] for q in queries]


def test_sin_params_for_pasa_none():
    rec = _Recorder()
    batch = ParallelBatch(_factory(recorder=rec), max_workers=2)
    batch.run(_recipe(), ["a", "b"])
    assert rec.seen == {"a": None, "b": None}


# --------------------------------------------------------------------------------------------------
# Aislamiento de fallos: una (o varias) excepción(es) NO tumba(n) el lote
# --------------------------------------------------------------------------------------------------
def test_una_excepcion_no_tumba_el_lote():
    queries = [f"q{i}" for i in range(8)]
    batch = ParallelBatch(_factory(boom_on={"q3", "q6"}), max_workers=4)
    out = batch.run(_recipe(), queries)

    assert len(out) == 8
    assert [r.query for r in out] == queries          # orden intacto pese al fallo
    for i, r in enumerate(out):
        if i in (3, 6):
            assert r.ok is False
            assert "revienta" in (r.error or "")
            assert r.meta.get("batch_error") == "run_recipe"
        else:
            assert r.ok is True


def test_params_for_que_lanza_se_aisla():
    queries = ["ok1", "malo", "ok2"]

    def params_for(q):
        if q == "malo":
            raise ValueError("clave ausente")
        return {"q": q}

    batch = ParallelBatch(_factory(), max_workers=3)
    out = batch.run(_recipe(), queries, params_for=params_for)

    assert out[1].ok is False and out[1].meta.get("batch_error") == "params_for"
    assert "clave ausente" in (out[1].error or "")
    assert out[0].ok is True and out[2].ok is True


def test_run_recipe_none_no_se_lee_como_exito():
    batch = ParallelBatch(_factory(none_on={"x"}), max_workers=2)
    out = batch.run(_recipe(), ["x", "y"])
    assert out[0].ok is False and out[0].meta.get("batch_error") == "none_result"
    assert out[1].ok is True


def test_error_al_construir_talos_se_aisla_por_item():
    # make_talos que SIEMPRE revienta: cada item debe quedar ok=False, no una excepción que suba del lote.
    def make_boom():
        raise RuntimeError("no arrancó el navegador")

    batch = ParallelBatch(make_boom, max_workers=2)
    out = batch.run(_recipe(), ["a", "b", "c"])
    assert len(out) == 3
    assert all(r.ok is False and r.meta.get("batch_error") == "run_recipe" for r in out)
    assert all("no arrancó el navegador" in (r.error or "") for r in out)


# --------------------------------------------------------------------------------------------------
# Respeta max_workers (contador de concurrencia con lock) + un Talos POR HILO (no por consulta)
# --------------------------------------------------------------------------------------------------
def test_respeta_max_workers_y_un_talos_por_hilo():
    max_workers = 4
    queries = [f"q{i}" for i in range(20)]
    meter = _Meter()
    # cada run_recipe se sostiene un poco para forzar solape real (si no, podrían serializarse por casualidad)
    hold = {q: 0.02 for q in queries}
    batch = ParallelBatch(_factory(meter=meter, hold=hold), max_workers=max_workers)
    out = batch.run(_recipe(), queries)

    assert len(out) == 20 and all(r.ok for r in out)
    assert meter.peak <= max_workers               # INVARIANTE: nunca más de max_workers a la vez
    assert meter.peak >= 2                          # y hubo paralelismo REAL (un ejecutor serial daría peak==1)
    # un Talos por HILO reutilizado (no uno por consulta): make_talos se llama <= max_workers, no 20 veces
    assert 1 <= meter.made <= max_workers


def test_max_workers_uno_es_efectivamente_serial():
    queries = [f"q{i}" for i in range(6)]
    meter = _Meter()
    hold = {q: 0.01 for q in queries}
    batch = ParallelBatch(_factory(meter=meter, hold=hold), max_workers=1)
    out = batch.run(_recipe(), queries)
    assert [r.query for r in out] == queries
    assert meter.peak == 1                          # con un solo worker nunca hay solape
    assert meter.made == 1                          # y un único Talos


# --------------------------------------------------------------------------------------------------
# on_result se llama por cada resultado (y su fallo no tumba el lote)
# --------------------------------------------------------------------------------------------------
def test_on_result_se_llama_por_cada_resultado():
    queries = [f"q{i}" for i in range(12)]
    vistos = []                                     # on_result corre en el hilo LLAMANTE → lista simple basta
    batch = ParallelBatch(_factory(boom_on={"q5"}), max_workers=4)
    out = batch.run(_recipe(), queries, on_result=vistos.append)

    assert len(vistos) == len(queries)              # una vez por resultado (éxitos y el que falló)
    assert {r.query for r in vistos} == set(queries)
    assert {r.query for r in vistos} == {r.query for r in out}


def test_on_result_que_lanza_no_tumba_el_lote():
    queries = [f"q{i}" for i in range(6)]

    def on_result(r):
        raise RuntimeError("callback roto")

    batch = ParallelBatch(_factory(), max_workers=3)
    out = batch.run(_recipe(), queries, on_result=on_result)     # no debe propagar
    assert len(out) == 6 and all(r is not None for r in out)
    assert [r.query for r in out] == queries


# --------------------------------------------------------------------------------------------------
# run_kwargs se reenvía a run_recipe (compartido para todo el lote)
# --------------------------------------------------------------------------------------------------
def test_run_kwargs_se_reenvia_a_run_recipe():
    captura = {}

    class _T:
        def run_recipe(self, recipe, query="", **kw):
            captura[query] = kw
            return RunResult("r", query, ok=True)

    batch = ParallelBatch(lambda: _T(), max_workers=2)
    batch.run(_recipe(), ["a", "b"], prefer_http=True, dry_run=True)
    for q in ("a", "b"):
        assert captura[q].get("prefer_http") is True
        assert captura[q].get("dry_run") is True
        assert "params" in captura[q]               # params siempre viaja (None si no hay params_for)


# --------------------------------------------------------------------------------------------------
# Bordes: lista vacía y validación de argumentos
# --------------------------------------------------------------------------------------------------
def test_lista_vacia_devuelve_vacio():
    llamado = {"n": 0}

    def make():
        llamado["n"] += 1
        return _FakeTalos()

    batch = ParallelBatch(make, max_workers=4)
    assert batch.run(_recipe(), []) == []
    assert llamado["n"] == 0                         # sin consultas: ni siquiera se crea un Talos


# --------------------------------------------------------------------------------------------------
# Aislamiento del PERFIL EN DISCO: cada worker corre contra su PROPIO user-data-dir (no comparten)
# --------------------------------------------------------------------------------------------------
class _Cfg:
    def __init__(self, storage_dir):
        self.storage_dir = storage_dir


class _TalosConPerfil:
    """Talos falso CON config.storage_dir: registra la identidad (perfil) con que se llamó a run_recipe por hilo."""

    def __init__(self, cfg, sink, lock):
        self.config = cfg
        self._sink = sink
        self._lock = lock

    def run_recipe(self, recipe, query="", **kw):
        identity = kw.get("identity")                    # None ⇒ el runner usaría recipe.identity (base)
        with self._lock:
            self._sink[threading.get_ident()] = identity
        time.sleep(0.02)                                 # sostener para forzar solape real de workers
        return RunResult(getattr(recipe, "name", "r"), query, ok=True)


def test_cada_worker_usa_su_propio_perfil(tmp_path):
    # Hallazgo alta: con max_workers>=2 sobre UNA identidad, los workers NO deben compartir user-data-dir.
    # Cada hilo debe recibir una identidad de perfil DISTINTA (base para el worker 0, clones #w<n> para el resto).
    # Sembrar un perfil base con un archivo para verificar que el clon lo copia (perfil caliente).
    base_dir = tmp_path / "portal"
    base_dir.mkdir()
    (base_dir / "Cookies").write_text("sesion", encoding="utf-8")

    sink = {}
    lock = threading.Lock()
    cfg = _Cfg(tmp_path)

    def make():
        return _TalosConPerfil(cfg, sink, lock)

    recipe = Recipe("lote")
    recipe.identity = "portal"
    queries = [f"q{i}" for i in range(12)]
    out = ParallelBatch(make, max_workers=3).run(recipe, queries)

    assert len(out) == 12 and all(r.ok for r in out)
    identidades_por_hilo = dict(sink)
    # INVARIANTE central: dos hilos distintos NUNCA comparten la misma identidad de perfil.
    vals = list(identidades_por_hilo.values())
    assert len(set(vals)) == len(vals), f"perfiles compartidos entre hilos: {identidades_por_hilo}"
    # Hubo paralelismo real (>=2 hilos) y exactamente uno usó el perfil BASE (override None); el resto, clones.
    assert len(vals) >= 2
    assert vals.count(None) == 1                          # sólo el worker 0 corre sobre la identidad base
    clones = [v for v in vals if v is not None]
    assert all(v.startswith("portal#w") for v in clones)   # los demás, perfiles aislados #w<n>
    for v in clones:
        assert (tmp_path / v).is_dir()                    # el clon se creó en disco
        assert (tmp_path / v / "Cookies").exists()        # y arrancó CALIENTE (copió la sesión del base)


def test_worker_sin_config_no_pasa_identity(tmp_path):
    # Un Talos de test SIN config (o receta sin identity) NO recibe override → comportamiento previo intacto.
    assert ParallelBatch._worker_identity(_FakeTalos(), Recipe("r"), 0) is None
    assert ParallelBatch._worker_identity(_FakeTalos(), Recipe("r"), 1) is None


def test_argumentos_invalidos():
    with pytest.raises(TypeError):
        ParallelBatch("no-callable")                # make_talos debe ser callable
    with pytest.raises(ValueError):
        ParallelBatch(lambda: None, max_workers=0)  # al menos 1 worker
