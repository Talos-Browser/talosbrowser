"""Tests del CABLEADO paralelo de ``crawl`` (F5): ``config.parallel_workers>0`` enruta la extracción del lote por
:class:`talos.concurrent.ParallelBatch` (un Talos/Chromium por hilo); ``==0`` conserva el SERIAL histórico
(:class:`talos.pool.RecipeBatchRunner`). Todo con FAKES: ni navegador ni red.

Cubre: (1) con >0 se usa el paralelo (fábrica invocada, serial intacto) y el orden de ENTRADA se preserva aun con
finalización fuera de orden; (2) con ==0 el comportamiento es IDÉNTICO al serial (la fábrica NUNCA se toca);
(3) best-effort: si el paralelo no arranca, se DEGRADA al serial sin romper el run; (4) el change-tracking sigue
colectando los cambiados a través de la ruta paralela."""
import threading
import time

import talos.crawler as CR
from talos.config import Config
from talos.crawler import CrawlResult, crawl
from talos.recipe import Recipe
from talos.runner import RunResult
from talos.sitemap import MapEntry, SiteMapResult


_REC = Recipe("r", start_url="{query}")


def _patch_map(monkeypatch, urls):
    monkeypatch.setattr(CR, "map_site",
                        lambda url, **kw: SiteMapResult(entries=[MapEntry(u) for u in urls]))


class _TopTalos:
    """Talos raíz que recibe ``crawl``: sólo aporta ``config`` (de ahí sale ``parallel_workers``)."""

    def __init__(self, parallel_workers=0):
        self.config = Config(parallel_workers=parallel_workers)
        # atributos que _derive_make_talos lee al derivar la fábrica por defecto (todos opcionales/None aquí)
        self.model = None
        self.extract_model = None
        self.captcha_model = None
        self.ocr = None
        self.capture_evidence = True
        self._sources = {}


class _WorkerRecorder:
    """Registro thread-safe de las queries que vio cada ``run_recipe`` del pool (un Talos por hilo ⇒ compartido)."""

    def __init__(self, changed=(), hold=None):
        self.lock = threading.Lock()
        self.seen = []
        self.changed = set(changed)
        self.hold = dict(hold or {})

    def note(self, query):
        with self.lock:
            self.seen.append(query)


class _WorkerTalos:
    """Talos FALSO por-hilo que produce la fábrica paralela. ``run_recipe`` imita la firma real y marca
    ``meta['via']='parallel'`` para poder afirmar por qué ruta salió el resultado."""

    def __init__(self, rec: _WorkerRecorder):
        self._rec = rec
        self.config = Config()

    def run_recipe(self, recipe, query="", **kw):
        self._rec.note(query)
        time.sleep(self._rec.hold.get(query, 0.0))     # fuerza finalización fuera de orden si se configura
        status = "changed" if query in self._rec.changed else "same"
        return RunResult(getattr(recipe, "name", "r"), query, ok=True, data={"q": query},
                         meta={"via": "parallel", "change": {"status": status, "fields": ["estado"]}})


class _SerialRunner:
    """Runner SERIAL falso (seam ``_runner`` de RecipeBatchRunner). Marca ``meta['via']='serial'``."""

    def __init__(self):
        self.seen = []

    def run(self, recipe, query="", **kw):
        self.seen.append(query)
        return RunResult(getattr(recipe, "name", "r"), query, ok=True, data={"q": query},
                         meta={"via": "serial", "change": {"status": "same"}})


def _factory(rec: _WorkerRecorder):
    """``make_talos`` que construye un ``_WorkerTalos`` NUEVO por hilo (comparte el recorder, no el Talos)."""
    return lambda: _WorkerTalos(rec)


# --------------------------------------------------------------------------------------------------
# (1) parallel_workers>0 → se usa el PARALELO; orden de entrada preservado; serial NO se toca
# --------------------------------------------------------------------------------------------------
def test_parallel_used_when_workers_positive(monkeypatch):
    urls = [f"https://e.com/{i}" for i in range(6)]
    _patch_map(monkeypatch, urls)
    rec = _WorkerRecorder()
    serial = _SerialRunner()
    res = crawl(_TopTalos(parallel_workers=4), "https://e.com/", _REC,
                make_talos=_factory(rec), _runner=serial)
    assert isinstance(res, CrawlResult)
    assert [r.query for r in res.results] == urls                    # ORDEN de entrada preservado
    assert all(r.meta["via"] == "parallel" for r in res.results)     # salieron por la ruta paralela
    assert serial.seen == []                                         # el serial NUNCA se invocó
    assert sorted(rec.seen) == sorted(urls)                          # cada URL se extrajo una vez


def test_parallel_preserves_order_under_out_of_order_completion(monkeypatch):
    # La 1.ª URL "tarda" más que el resto: termina de las últimas, pero debe seguir en el índice 0.
    urls = [f"https://e.com/{i}" for i in range(5)]
    _patch_map(monkeypatch, urls)
    rec = _WorkerRecorder(hold={urls[0]: 0.15})
    res = crawl(_TopTalos(parallel_workers=5), "https://e.com/", _REC, make_talos=_factory(rec))
    assert [r.query for r in res.results] == urls                    # el índice manda, no el orden de fin


# --------------------------------------------------------------------------------------------------
# (2) parallel_workers==0 → SERIAL idéntico al actual; la fábrica paralela NUNCA se construye
# --------------------------------------------------------------------------------------------------
def test_serial_when_workers_zero_factory_never_called(monkeypatch):
    urls = ["https://e.com/a", "https://e.com/b"]
    _patch_map(monkeypatch, urls)
    serial = _SerialRunner()

    def _boom_factory():                     # si el flag OFF tocara el paralelo, esto reventaría el test
        raise AssertionError("make_talos NO debe invocarse con parallel_workers=0")

    res = crawl(_TopTalos(parallel_workers=0), "https://e.com/", _REC,
                make_talos=_boom_factory, _runner=serial)
    assert serial.seen == urls                                      # corrió el serial, en orden
    assert all(r.meta["via"] == "serial" for r in res.results)


# --------------------------------------------------------------------------------------------------
# (3) best-effort: si montar el paralelo falla, se DEGRADA al serial (no rompe el run)
# --------------------------------------------------------------------------------------------------
def test_degrades_to_serial_when_parallel_setup_fails(monkeypatch):
    urls = ["https://e.com/a", "https://e.com/b"]
    _patch_map(monkeypatch, urls)
    serial = _SerialRunner()
    # make_talos NO callable ⇒ ParallelBatch.__init__ lanza TypeError al montarse ⇒ debe caer al serial.
    res = crawl(_TopTalos(parallel_workers=3), "https://e.com/", _REC,
                make_talos=object(), _runner=serial)
    assert serial.seen == urls                                      # el serial rescató el lote
    assert all(r.meta["via"] == "serial" for r in res.results)


# --------------------------------------------------------------------------------------------------
# (4) el change-tracking colecta los CAMBIADOS también por la ruta paralela
# --------------------------------------------------------------------------------------------------
def test_parallel_collects_changed(monkeypatch):
    urls = ["https://e.com/a", "https://e.com/b", "https://e.com/c"]
    _patch_map(monkeypatch, urls)
    rec = _WorkerRecorder(changed=["https://e.com/b"])
    res = crawl(_TopTalos(parallel_workers=2), "https://e.com/", _REC,
                make_talos=_factory(rec), change_store=object())
    assert [r.query for r in res.changed] == ["https://e.com/b"]    # sólo el que cambió
