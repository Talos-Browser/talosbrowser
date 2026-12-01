"""Tests del checker de robots.txt (sin red: se siembra el parser en la caché)."""
from urllib.robotparser import RobotFileParser

from talos.robots import RobotsChecker


def _seed(rc: RobotsChecker, host: str, robots_text: str) -> None:
    p = RobotFileParser()
    p.parse(robots_text.splitlines())
    rc._cache[host] = p


def test_disallow_and_allow():
    rc = RobotsChecker("MiBot")
    _seed(rc, "sitio.com", "User-agent: *\nDisallow: /private\nAllow: /")
    assert rc.can_fetch("https://sitio.com/public") is True
    assert rc.can_fetch("https://sitio.com/private/x") is False


def test_fail_open_sin_robots():
    rc = RobotsChecker()
    rc._cache["sinrobots.com"] = None            # robots inalcanzable/404 → permitir (fail-open)
    assert rc.can_fetch("https://sinrobots.com/lo-que-sea") is True


def test_crawl_delay():
    rc = RobotsChecker("MiBot")
    _seed(rc, "lento.com", "User-agent: *\nCrawl-delay: 3")
    assert rc.crawl_delay("https://lento.com/x") == 3.0
    assert rc.crawl_delay("https://sinrobots.com/x") is None  # sin parser → None (via fail-open)


def test_cache_con_tope_lru(monkeypatch):
    from talos import robots as R
    monkeypatch.setattr(R, "_MAX_HOSTS", 3)
    rc = RobotsChecker("MiBot")
    lecturas = []

    def abrir(req):
        lecturas.append(req.full_url)
        import io
        return io.BytesIO(b"User-agent: *\nDisallow: /x")
    rc._open = lambda req: __import__("contextlib").closing(abrir(req))
    for h in ("a.com", "b.com", "c.com"):
        rc.can_fetch(f"https://{h}/p")
    rc.can_fetch("https://a.com/p")                   # a vuelve a ser el más reciente (b es el más viejo)
    rc.can_fetch("https://d.com/p")                   # d desaloja a b
    assert list(rc._cache) == ["c.com", "a.com", "d.com"]
    assert len(lecturas) == 4
    rc.can_fetch("https://a.com/p")                   # sigue en caché: no relee
    assert len(lecturas) == 4
    rc.can_fetch("https://b.com/p")                   # desalojado: se relee
    assert len(lecturas) == 5 and len(rc._cache) == 3


def test_cache_tope_por_defecto():
    from talos import robots as R
    assert R._MAX_HOSTS == 256
