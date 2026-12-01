"""Un ``Sitemap:`` de robots.txt a otro host no se pide (SSRF) salvo ``same_host=False``."""
from talos import sitemap as SM
from talos.sitemap import map_site

_NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def _urlset(*locs) -> bytes:
    body = "".join(f"<url><loc>{u}</loc></url>" for u in locs)
    return f'<?xml version="1.0"?><urlset {_NS}>{body}</urlset>'.encode()


class _Resp:
    def __init__(self, content=b"", status=200):
        self.content, self.status_code, self.headers = content, status, {"content-type": "application/xml"}


class _Robots:
    def __init__(self, sitemaps):
        self._sm = list(sitemaps)

    def sitemaps(self, url):
        return list(self._sm)

    def can_fetch(self, url):
        return True


def _parchar(monkeypatch, mapa, pedidos):
    def get(u, lang, timeout):
        pedidos.append(u)
        return _Resp(mapa[u]) if u in mapa else _Resp(b"", status=404)
    monkeypatch.setattr(SM, "make_fetcher", lambda ua=None, proxy=None: ("fake", get))


def test_sitemap_de_robots_en_otro_host_no_se_pide(monkeypatch):
    pedidos: list = []
    _parchar(monkeypatch, {"https://e.com/sitemap.xml": _urlset("https://e.com/a")}, pedidos)
    r = map_site("https://e.com/", robots=_Robots(["http://169.254.169.254/latest/meta-data/",
                                                   "http://otro.test/s.xml"]))
    assert [e.url for e in r.entries] == ["https://e.com/a"]
    assert pedidos == ["https://e.com/sitemap.xml"]            # antes también pedía los dos de afuera


def test_sitemap_de_robots_del_mismo_host_sigue_igual(monkeypatch):
    pedidos: list = []
    _parchar(monkeypatch, {"https://e.com/custom.xml": _urlset("https://e.com/b")}, pedidos)
    r = map_site("https://e.com/", robots=_Robots(["https://e.com/custom.xml"]))
    assert [e.url for e in r.entries] == ["https://e.com/b"]


def test_same_host_false_conserva_el_comportamiento(monkeypatch):
    pedidos: list = []
    _parchar(monkeypatch, {"https://cdn.e.net/s.xml": _urlset("https://e.com/c")}, pedidos)
    r = map_site("https://e.com/", robots=_Robots(["https://cdn.e.net/s.xml"]), same_host=False)
    assert "https://cdn.e.net/s.xml" in pedidos and [e.url for e in r.entries] == ["https://e.com/c"]
