"""Tests de map_site (F3): urlset, índice recursivo, seed de robots, gzip, limit/truncated, same-host,
include/exclude, follow_links, XML malformado→errors, fail-closed. Fetcher + robots FALSOS (sin red)."""
import gzip as _gz

import pytest

from talos import sitemap as SM
from talos.http import EgressError
from talos.sitemap import map_site

_NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def _urlset(*locs) -> bytes:
    body = "".join(f"<url><loc>{u}</loc>{('<lastmod>' + lm + '</lastmod>') if lm else ''}</url>"
                   for (u, lm) in locs)
    return f'<?xml version="1.0"?><urlset {_NS}>{body}</urlset>'.encode()


def _index(*sms) -> bytes:
    body = "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in sms)
    return f'<?xml version="1.0"?><sitemapindex {_NS}>{body}</sitemapindex>'.encode()


class FakeResp:
    def __init__(self, content=b"", status=200, ctype="application/xml"):
        self.content = content
        self.status_code = status
        self.headers = {"content-type": ctype}
        self.text = content.decode("utf-8", "replace")


class FakeRobots:
    def __init__(self, sitemaps=(), deny=()):
        self._sm = list(sitemaps)
        self._deny = set(deny)

    def sitemaps(self, url):
        return list(self._sm)

    def can_fetch(self, url):
        return url not in self._deny


def _patch(monkeypatch, mapping):
    def get(u, lang, timeout):
        return FakeResp(mapping[u]) if u in mapping else FakeResp(b"", status=404)
    monkeypatch.setattr(SM, "make_fetcher", lambda ua=None, proxy=None: ("fake", get))


def test_urlset_loc_and_lastmod(monkeypatch):
    _patch(monkeypatch, {"https://e.com/sitemap.xml":
                         _urlset(("https://e.com/a", "2026-01-01"), ("https://e.com/b", None))})
    r = map_site("https://e.com/", robots=FakeRobots())
    assert {e.url for e in r.entries} == {"https://e.com/a", "https://e.com/b"}
    a = next(e for e in r.entries if e.url.endswith("/a"))
    assert a.lastmod == "2026-01-01" and a.source == "sitemap"


def test_sitemapindex_recursive(monkeypatch):
    _patch(monkeypatch, {
        "https://e.com/sitemap.xml": _index("https://e.com/sm1.xml", "https://e.com/sm2.xml"),
        "https://e.com/sm1.xml": _urlset(("https://e.com/a", None)),
        "https://e.com/sm2.xml": _urlset(("https://e.com/b", None)),
    })
    r = map_site("https://e.com/", robots=FakeRobots())
    assert {e.url for e in r.entries} == {"https://e.com/a", "https://e.com/b"}


def test_robots_sitemap_seed(monkeypatch):
    _patch(monkeypatch, {"https://e.com/custom.xml": _urlset(("https://e.com/x", None))})
    r = map_site("https://e.com/", robots=FakeRobots(sitemaps=["https://e.com/custom.xml"]))
    assert any(e.url.endswith("/x") for e in r.entries)


def test_gzip_sitemap(monkeypatch):
    _patch(monkeypatch, {"https://e.com/sitemap.xml": _gz.compress(_urlset(("https://e.com/g", None)))})
    r = map_site("https://e.com/", robots=FakeRobots())               # detecta gzip por magic bytes
    assert any(e.url.endswith("/g") for e in r.entries)


def test_limit_truncates(monkeypatch):
    _patch(monkeypatch, {"https://e.com/sitemap.xml":
                         _urlset(*[(f"https://e.com/p{i}", None) for i in range(10)])})
    r = map_site("https://e.com/", robots=FakeRobots(), limit=3)
    assert len(r.entries) == 3 and r.truncated is True               # avisa que hay más (no es "todo")


def test_same_host_filter(monkeypatch):
    _patch(monkeypatch, {"https://e.com/sitemap.xml":
                         _urlset(("https://e.com/a", None), ("https://otro.com/b", None))})
    r = map_site("https://e.com/", robots=FakeRobots())
    assert {e.url for e in r.entries} == {"https://e.com/a"}          # otro host descartado (scope sitemaps.org)


def test_include_exclude(monkeypatch):
    _patch(monkeypatch, {"https://e.com/sitemap.xml":
                         _urlset(("https://e.com/contrato/1", None), ("https://e.com/noticia/2", None))})
    r = map_site("https://e.com/", robots=FakeRobots(), include=[r"/contrato/"])
    assert {e.url for e in r.entries} == {"https://e.com/contrato/1"}


def test_follow_links(monkeypatch):
    html = b'<html><body><a href="/a">a</a><a href="/b">b</a></body></html>'
    _patch(monkeypatch, {"https://e.com/": html})                    # sin sitemap.xml (404) → grafo de enlaces
    r = map_site("https://e.com/", robots=FakeRobots(), follow_links=True, max_depth=1)
    assert {"https://e.com/a", "https://e.com/b"} <= {e.url for e in r.entries}
    assert all(e.source == "links" for e in r.entries)


def test_malformed_xml_goes_to_errors(monkeypatch):
    _patch(monkeypatch, {"https://e.com/sitemap.xml": b"<urlset><broken"})
    r = map_site("https://e.com/", robots=FakeRobots())
    assert r.entries == [] and any("xml" in e for e in r.errors)     # no revienta; el error queda registrado


def test_require_proxy_fail_closed():
    with pytest.raises(EgressError):
        map_site("https://e.com/", require_proxy=True, proxy=None, robots=FakeRobots())
