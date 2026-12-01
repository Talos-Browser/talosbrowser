"""``map_site`` y ``crawl`` con la guarda SSRF (``Config.block_private_networks``).

Antes ninguno de los dos la usaba: con la guarda encendida, ``crawl`` pedía la semilla, ``robots.txt``, los sitemaps
y los enlaces sin revisar el destino (``urllib`` y ``make_fetcher`` sin ``block_private``), y seguía una redirección
de un sitio público hacia la red interna. Ahora ``map_site(block_private=True)`` revisa cada petición y cada salto, y
``crawl`` la toma del ``Config``. Con la guarda apagada todo queda igual (el control de cada prueba).

Como en ``tests/test_netguard_residuos.py``: 127.0.0.1 hace de sitio «público» (la guarda lo trata como tal) y
127.0.0.2 es el servicio interno. Con los dos clientes HTTP."""
from types import SimpleNamespace

import pytest

from talos import netguard as ng
from talos.config import Config
from talos.crawler import crawl
from talos.recipe import Field, Recipe, Step
from talos.sitemap import map_site

from tests.test_netguard_residuos import _CLIENTES, _responder, _servidor

_SECRETO = b"SECRETO-INTERNO-42"


@pytest.fixture(params=_CLIENTES)
def cliente(request, monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    real = ng.blocked_reason
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))
    return request.param


def _interno_xml(interno: str):
    sm = (f"<?xml version='1.0'?><urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'>"
          f"<url><loc>{interno}/{_SECRETO.decode()}</loc></url></urlset>").encode()

    def manejar(h):
        if h.path == "/robots.txt":
            _responder(h, b"User-agent: *\nAllow: /\n", ctype="text/plain")
        elif h.path.endswith(".xml"):
            _responder(h, sm, ctype="application/xml")
        else:
            _responder(h, b"<html><body>" + _SECRETO + b"</body></html>", ctype="text/html")
    return manejar


def _publico(interno: str, robots_salta: bool = False):
    def manejar(h):
        if h.path == "/robots.txt":
            if robots_salta:
                return _responder(h, b"", status=302, extra=(("Location", interno + "/robots.txt"),))
            body = f"User-agent: *\nAllow: /\nSitemap: {interno}/declarado.xml\n".encode()
            return _responder(h, body, ctype="text/plain")
        if h.path == "/sitemap.xml":                         # el convencional salta a la red interna
            return _responder(h, b"", status=302, extra=(("Location", interno + "/saltado.xml"),))
        html = f"<html><body><a href='{interno}/enlace'>x</a><a href='/b'>b</a></body></html>".encode()
        return _responder(h, html, ctype="text/html")
    return manejar


def test_semilla_interna_no_se_pide(cliente):
    with _servidor("127.0.0.2", _interno_xml("http://127.0.0.2:1")) as (interno, golpes):
        r = map_site(interno + "/", follow_links=True, max_depth=2, block_private=True)
        assert golpes == [], golpes                          # ni robots.txt, ni sitemap, ni la página
        assert r.entries == [] and any("block_private_networks" in e for e in r.errors), r.errors
        control = map_site(interno + "/", follow_links=True, max_depth=2, same_host=False)   # apagada: como antes
        assert golpes and any(_SECRETO.decode() in e.url for e in control.entries)


def test_redirecciones_sitemap_de_robots_y_enlaces_no_llegan_a_la_red_interna(cliente):
    with _servidor("127.0.0.2", _interno_xml("http://127.0.0.2:1")) as (interno, golpes):
        with _servidor("127.0.0.1", _publico(interno)) as (publico, golpes_pub):
            r = map_site(publico + "/", same_host=False, follow_links=True, max_depth=3, block_private=True,
                         strict_robots=False)
            assert golpes_pub, "el sitio público no se leyó"
            assert golpes == [], golpes
            assert not any(_SECRETO.decode() in e.url for e in r.entries)
            golpes_pub.clear()
            map_site(publico + "/", same_host=False, follow_links=True, max_depth=3, strict_robots=False)
            assert {p for _h, p in golpes} >= {"/declarado.xml", "/saltado.xml", "/enlace"}, golpes   # control


def test_robots_txt_que_salta_a_la_red_interna(cliente):
    with _servidor("127.0.0.2", _interno_xml("http://127.0.0.2:1")) as (interno, golpes):
        with _servidor("127.0.0.1", _publico(interno, robots_salta=True)) as (publico, golpes_pub):
            map_site(publico + "/", block_private=True)
            assert ("/robots.txt" in {p for _h, p in golpes_pub}) and golpes == [], golpes
            map_site(publico + "/")                          # apagada: urllib sigue la redirección (como antes)
            assert "/robots.txt" in {p for _h, p in golpes}


def test_robots_con_guarda_lee_reglas_y_respeta_el_tope(cliente):
    """El caso bueno: con la guarda, robots.txt público se lee y sus reglas valen; uno enorme es ilegible."""
    from talos.robots import _MAX_ROBOTS_BYTES, RobotsChecker

    def manejar(h):
        if h.path == "/robots.txt":
            return _responder(h, b"User-agent: *\nDisallow: /privado\n", ctype="text/plain")
        _responder(h, b"", status=404)

    def grande(h):
        _responder(h, b"#" * (_MAX_ROBOTS_BYTES + 10), ctype="text/plain")

    def roto(h):
        _responder(h, b"", status=503)
    with _servidor("127.0.0.1", manejar) as (publico, _g), _servidor("127.0.0.1", grande) as (enorme, _g2), \
            _servidor("127.0.0.1", roto) as (caido, _g3):
        rc = RobotsChecker(strict=True, guard={"block_private": True})
        assert rc.can_fetch(publico + "/x") and not rc.can_fetch(publico + "/privado")
        assert rc._open_guarded(publico + "/robots.txt").read(5) == b"User-"
        assert not rc.can_fetch(enorme + "/x")              # más del tope: ilegible → fail-closed en strict
        assert not rc.can_fetch(caido + "/x")               # 503 → fail-closed en strict, como con urllib
        assert RobotsChecker(guard={"block_private": True}).can_fetch(caido + "/x")   # no strict: fail-open


def test_crawl_toma_la_guarda_del_config(cliente, tmp_path):
    receta = Recipe(name="c", start_url="{query}", steps=[Step(action="goto", url="{query}")],
                    fields=[Field(name="t", selector="body")])
    with _servidor("127.0.0.2", _interno_xml("http://127.0.0.2:1")) as (interno, golpes):
        talos = SimpleNamespace(config=Config(block_private_networks=True, storage_dir=tmp_path / "p",
                                              evidence_dir=tmp_path / "e"))
        r = crawl(talos, interno + "/", receta, follow_links=True)
        assert golpes == [] and r.results == [] and r.entries.entries == [], golpes
