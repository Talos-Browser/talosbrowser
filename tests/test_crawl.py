"""Tests de crawl (F5): composición map_site → RecipeBatchRunner → change-tracking. map_site y el runner
se falsean (el runner vía el seam `_runner` del RecipeBatchRunner)."""
import talos.crawler as CR                    # el módulo (renombrado para no colisionar con la función talos.crawl)
from talos.config import Config
from talos.crawler import CrawlResult, crawl
from talos.recipe import Recipe
from talos.runner import RunResult
from talos.sitemap import MapEntry, SiteMapResult


class FakeTalosC:
    def __init__(self):
        self.config = Config()


class FakeRunner:
    def __init__(self, changed_urls=()):
        self.changed = set(changed_urls)
        self.seen = []

    def run(self, recipe, query="", **kw):
        self.seen.append(query)
        status = "changed" if query in self.changed else "same"
        return RunResult("r", query, ok=True, data={"estado": "x"},
                         meta={"change": {"status": status, "fields": ["estado"]}})


def _patch_map(monkeypatch, urls):
    monkeypatch.setattr(CR, "map_site",
                        lambda url, **kw: SiteMapResult(entries=[MapEntry(u) for u in urls]))


_REC = Recipe("r", start_url="{query}")


def test_crawl_discovers_and_applies_recipe_to_each(monkeypatch):
    _patch_map(monkeypatch, ["https://e.com/a", "https://e.com/b"])
    fr = FakeRunner()
    res = crawl(FakeTalosC(), "https://e.com/", _REC, change_store=object(), _runner=fr)
    assert isinstance(res, CrawlResult)
    assert fr.seen == ["https://e.com/a", "https://e.com/b"]      # receta aplicada a cada URL descubierta
    assert len(res.results) == 2


def test_crawl_collects_changed(monkeypatch):
    _patch_map(monkeypatch, ["https://e.com/a", "https://e.com/b", "https://e.com/c"])
    fr = FakeRunner(changed_urls=["https://e.com/b"])
    res = crawl(FakeTalosC(), "https://e.com/", _REC, change_store=object(), _runner=fr)
    assert [r.query for r in res.changed] == ["https://e.com/b"]  # solo los que cambiaron


def test_crawl_empty_discovery_skips_batch(monkeypatch):
    _patch_map(monkeypatch, [])
    fr = FakeRunner()
    res = crawl(FakeTalosC(), "https://e.com/", _REC, _runner=fr)
    assert res.results == [] and fr.seen == []                    # nada que descubrir → no corre el lote


def test_crawl_no_change_store_no_changed(monkeypatch):
    _patch_map(monkeypatch, ["https://e.com/a"])
    fr = FakeRunner(changed_urls=["https://e.com/a"])
    res = crawl(FakeTalosC(), "https://e.com/", _REC, _runner=fr)   # sin change_store
    assert res.changed == []                                      # sin tracking no se reportan cambios
