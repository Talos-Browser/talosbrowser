"""Cobertura de ``talos.sitemap``: errores de red, gzip, robots no evaluable, SSRF por indice y grafo de enlaces."""
from __future__ import annotations

import gzip
import zlib

import pytest

from talos import sitemap as SM
from talos.sitemap import map_site

_NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
RAIZ = "https://e.test"


def _urlset(*locs) -> bytes:
    body = "".join(f"<url><loc>{u}</loc></url>" if lm is None else f"<url><loc>{u}</loc><lastmod>{lm}</lastmod></url>"
                   for (u, lm) in [(x, None) if isinstance(x, str) else x for x in locs])
    return f'<?xml version="1.0"?><urlset {_NS}>{body}</urlset>'.encode()


def _index(*sms) -> bytes:
    body = "".join(f"<sitemap><loc>{u}</loc></sitemap>" for u in sms)
    return f'<?xml version="1.0"?><sitemapindex {_NS}>{body}</sitemapindex>'.encode()


class _Resp:
    def __init__(self, content=b"", status=200, content_falla=False):
        self._c, self.status_code, self.content_falla = content, status, content_falla

    @property
    def content(self):
        if self.content_falla:
            raise ValueError("cuerpo")
        return self._c


class _Robots:
    def __init__(self, sitemaps=(), deny=(), falla_can=False, falla_sitemaps=False):
        self._sm, self._deny = list(sitemaps), set(deny)
        self.falla_can, self.falla_sitemaps = falla_can, falla_sitemaps

    def sitemaps(self, url):
        if self.falla_sitemaps:
            raise OSError("robots caido")
        return list(self._sm)

    def can_fetch(self, url):
        if self.falla_can:
            raise OSError("robots no evaluable")
        return url not in self._deny


def _red(monkeypatch, mapping, pedidos=None):
    def get(u, lang, timeout):
        if pedidos is not None:
            pedidos.append(u)
        v = mapping.get(u)
        if isinstance(v, Exception):
            raise v
        return v if isinstance(v, _Resp) else _Resp(v if v is not None else b"", status=200 if v is not None else 404)

    monkeypatch.setattr(SM, "make_fetcher", lambda ua=None, proxy=None: ("fake", get))


# --- _gunzip_capped ---------------------------------------------------------------------------------
def test_gunzip_normal_corrupto_y_bomba():
    assert SM._gunzip_capped(gzip.compress(b"hola"), 100) == b"hola"
    assert SM._gunzip_capped(b"\x1f\x8b no es gzip", 100) is None
    bomba = gzip.compress(b"\0" * 10_000)
    assert SM._gunzip_capped(bomba, 100) is None                   # excede el tope de SALIDA -> se rechaza
    # justo en el tope sigue valiendo; entrada que necesita varias pasadas (unconsumed_tail)
    datos = bytes(range(256)) * 40
    assert SM._gunzip_capped(gzip.compress(datos), len(datos)) == datos
    comp = zlib.compressobj(wbits=16 + zlib.MAX_WBITS)
    z = comp.compress(b"x" * 5000) + comp.flush()
    assert SM._gunzip_capped(z, 5000) == b"x" * 5000


def test_helpers_puros():
    assert SM._local("{ns}url") == "url" and SM._local("url") == "url"
    assert SM._same_host("https://E.test/a", "https://e.test/b")
    assert not SM._same_host("https://x.test/a", "https://e.test/b")
    assert SM._passes("https://e.test/a", None, None)
    assert SM._passes("https://e.test/a", [r"/a"], [r"/b"])
    assert not SM._passes("https://e.test/a", [r"/z"], None)
    assert not SM._passes("https://e.test/a", None, [r"/a$"])


# --- arranque ---------------------------------------------------------------------------------------
def test_sin_cliente_http_registra_el_error(monkeypatch):
    monkeypatch.setattr(SM, "make_fetcher", lambda ua=None, proxy=None: None)
    r = map_site(RAIZ, robots=_Robots())
    assert r.entries == [] and r.errors == ["sin cliente HTTP (falta el extra [fast])"]


def test_robots_por_defecto_se_construye_con_el_proxy_y_strict(monkeypatch):
    visto = {}

    class _RC:
        def __init__(self, **kw):
            visto.update(kw)

        def sitemaps(self, url):
            return []

        def can_fetch(self, u):
            return True

    monkeypatch.setattr("talos.robots.RobotsChecker", _RC)
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _urlset(RAIZ + "/a")})
    r = map_site(RAIZ, strict_robots=False, proxy="http://127.0.0.1:9")
    assert [e.url for e in r.entries] == [RAIZ + "/a"]
    assert visto["strict"] is False and visto["proxy"] == "http://127.0.0.1:9"


def test_require_proxy_sin_proxy_es_fail_closed():
    from talos.http import EgressError
    with pytest.raises(EgressError):
        map_site(RAIZ, require_proxy=True)


# --- _get_bytes -------------------------------------------------------------------------------------
def test_errores_de_red_estado_y_cuerpo_ilegible_van_a_errors(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": OSError("conexion rechazada " + "x" * 200),
                       RAIZ + "/s2.xml": _Resp(b"", status=503),
                       RAIZ + "/s3.xml": _Resp(content_falla=True)})
    r = map_site(RAIZ, robots=_Robots(sitemaps=[RAIZ + "/s2.xml", RAIZ + "/s3.xml"]))
    assert r.entries == []
    assert any(e.startswith(f"fetch {RAIZ}/sitemap.xml: conexion") and len(e) < 120 for e in r.errors)
    assert f"fetch {RAIZ}/s2.xml: status 503" in r.errors
    assert not any("s3.xml" in e for e in r.errors)               # cuerpo ilegible: se omite sin error ruidoso


def test_el_limitador_de_ritmo_se_consulta_y_si_falla_se_sigue(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _urlset(RAIZ + "/a")})
    esperas = []

    class _Rate:
        def wait(self, u):
            esperas.append(u)
            raise RuntimeError("limitador roto")

    r = map_site(RAIZ, robots=_Robots(), rate=_Rate())
    assert esperas == [RAIZ + "/sitemap.xml"] and [e.url for e in r.entries] == [RAIZ + "/a"]


def test_sitemap_gz_por_extension_o_firma_y_gzip_corrupto(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _index(RAIZ + "/a.xml.gz", RAIZ + "/b.xml", RAIZ + "/c.xml.gz"),
                       RAIZ + "/a.xml.gz": gzip.compress(_urlset(RAIZ + "/p1")),
                       RAIZ + "/b.xml": gzip.compress(_urlset(RAIZ + "/p2")),     # firma gzip sin .gz
                       RAIZ + "/c.xml.gz": b"no es gzip"})
    r = map_site(RAIZ, robots=_Robots())
    assert sorted(e.url for e in r.entries) == [RAIZ + "/p1", RAIZ + "/p2"]
    assert any("gzip" in e and "c.xml.gz" in e for e in r.errors)


def test_xml_malformado_va_a_errors_sin_lanzar(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": b"<urlset><url>"})
    r = map_site(RAIZ, robots=_Robots())
    assert r.entries == [] and any(e.startswith(f"xml {RAIZ}/sitemap.xml") for e in r.errors)


def test_raiz_xml_desconocida_se_ignora(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": b"<rss><channel/></rss>"})
    r = map_site(RAIZ, robots=_Robots())
    assert r.entries == [] and r.errors == []


# --- indices: SSRF, robots, ciclos ------------------------------------------------------------------------
def test_indice_no_sigue_hosts_ajenos_ni_locs_vacios_ni_sitemaps_prohibidos(monkeypatch):
    pedidos = []
    idx = (f'<?xml version="1.0"?><sitemapindex {_NS}><sitemap><loc>http://169.254.169.254/meta.xml</loc></sitemap>'
           f"<sitemap></sitemap><sitemap><loc>{RAIZ}/prohibido.xml</loc></sitemap>"
           f"<sitemap><loc>{RAIZ}/ok.xml</loc></sitemap></sitemapindex>").encode()
    _red(monkeypatch, {RAIZ + "/sitemap.xml": idx, RAIZ + "/ok.xml": _urlset(RAIZ + "/a"),
                       RAIZ + "/prohibido.xml": _urlset(RAIZ + "/x")}, pedidos)
    r = map_site(RAIZ, robots=_Robots(deny=[RAIZ + "/prohibido.xml"]))
    assert [e.url for e in r.entries] == [RAIZ + "/a"]
    assert "http://169.254.169.254/meta.xml" not in pedidos and RAIZ + "/prohibido.xml" not in pedidos


def test_indice_con_robots_no_evaluable_en_strict_no_entra_y_sin_strict_si(monkeypatch):
    mapa = {RAIZ + "/sitemap.xml": _index(RAIZ + "/h.xml"), RAIZ + "/h.xml": _urlset(RAIZ + "/a")}
    _red(monkeypatch, mapa)
    r = map_site(RAIZ, robots=_Robots(falla_can=True))
    assert r.entries == []                                         # fail-closed
    r2 = map_site(RAIZ, robots=_Robots(falla_can=True), strict_robots=False)
    assert [(e.url, e.disallowed) for e in r2.entries] == [(RAIZ + "/a", False)]


def test_indice_ciclico_y_profundidad_acotada(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _index(RAIZ + "/sitemap.xml", RAIZ + "/n1.xml"),
                       RAIZ + "/n1.xml": _index(RAIZ + "/n2.xml"), RAIZ + "/n2.xml": _index(RAIZ + "/n3.xml"),
                       RAIZ + "/n3.xml": _index(RAIZ + "/n4.xml"), RAIZ + "/n4.xml": _urlset(RAIZ + "/profundo")})
    r = map_site(RAIZ, robots=_Robots())
    assert r.entries == []                                         # n4 esta en profundidad 4 > 3
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _index(RAIZ + "/n1.xml"), RAIZ + "/n1.xml": _urlset(RAIZ + "/ok")})
    assert [e.url for e in map_site(RAIZ, robots=_Robots()).entries] == [RAIZ + "/ok"]


def test_robots_sitemaps_que_falla_se_ignora_y_se_dedup(monkeypatch):
    pedidos = []
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _urlset(RAIZ + "/a")}, pedidos)
    r = map_site(RAIZ, robots=_Robots(falla_sitemaps=True))
    assert [e.url for e in r.entries] == [RAIZ + "/a"]
    pedidos.clear()
    map_site(RAIZ, robots=_Robots(sitemaps=[RAIZ + "/sitemap.xml"]))
    assert pedidos == [RAIZ + "/sitemap.xml"]                      # semilla de robots == convencional: 1 fetch


# --- _add: filtros, robots, limite ------------------------------------------------------------------------
def test_urlset_entradas_raras_hosts_ajenos_duplicados_y_filtros(monkeypatch):
    xml = (f'<?xml version="1.0"?><urlset {_NS}><otra/><url></url><url><loc>  </loc></url>'
           f"<url><loc>{RAIZ}/a</loc><lastmod> 2026-01-01 </lastmod></url>"
           f"<url><loc>{RAIZ}/a</loc></url><url><loc>https://otro.test/z</loc></url>"
           f"<url><loc>{RAIZ}/x/logout</loc></url><url><loc>{RAIZ}/y/b</loc></url></urlset>").encode()
    _red(monkeypatch, {RAIZ + "/sitemap.xml": xml})
    r = map_site(RAIZ, robots=_Robots(), include=[r"/(a|y)"], exclude=[r"logout"])
    assert [(e.url, e.lastmod, e.source) for e in r.entries] == [(RAIZ + "/a", "2026-01-01", "sitemap"),
                                                                 (RAIZ + "/y/b", None, "sitemap")]
    r2 = map_site(RAIZ, robots=_Robots(), same_host=False)
    assert "https://otro.test/z" in [e.url for e in r2.entries]


def test_robots_prohibe_se_lista_marcada_u_omitida_y_no_evaluable_en_strict_es_prohibida(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _urlset(RAIZ + "/a", RAIZ + "/p")})
    r = map_site(RAIZ, robots=_Robots(deny=[RAIZ + "/p"]))
    assert [(e.url, e.disallowed) for e in r.entries] == [(RAIZ + "/a", False), (RAIZ + "/p", True)]
    r2 = map_site(RAIZ, robots=_Robots(deny=[RAIZ + "/p"]), exclude_disallowed=True)
    assert [e.url for e in r2.entries] == [RAIZ + "/a"]
    r3 = map_site(RAIZ, robots=_Robots(falla_can=True))
    assert all(e.disallowed for e in r3.entries) and len(r3.entries) == 2   # RN: ante la duda, prohibida
    r4 = map_site(RAIZ, robots=_Robots(falla_can=True), strict_robots=False)
    assert not any(e.disallowed for e in r4.entries)


def test_limit_trunca_y_lo_indica(monkeypatch):
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _urlset(*[RAIZ + f"/{i}" for i in range(5)])})
    r = map_site(RAIZ, robots=_Robots(), limit=3)
    assert len(r.entries) == 3 and r.truncated is True
    r2 = map_site(RAIZ, robots=_Robots(), limit=5)
    assert len(r2.entries) == 5 and r2.truncated is False
    r3 = map_site(RAIZ, robots=_Robots(), limit=0)
    assert r3.entries == []


def test_sitemap_ya_visto_o_con_limite_lleno_no_se_vuelve_a_pedir(monkeypatch):
    pedidos = []
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _index(RAIZ + "/a.xml", RAIZ + "/b.xml"),
                       RAIZ + "/a.xml": _urlset(RAIZ + "/1", RAIZ + "/2"), RAIZ + "/b.xml": _urlset(RAIZ + "/3")},
         pedidos)
    r = map_site(RAIZ, robots=_Robots(), limit=2)
    assert len(r.entries) == 2 and RAIZ + "/b.xml" not in pedidos


# --- grafo de enlaces -------------------------------------------------------------------------------------
def _pagina(*hrefs):
    return ("<html><body>" + "".join(f'<a href="{h}">l</a>' for h in hrefs) + "</body></html>").encode()


def test_follow_links_respeta_robots_exclude_host_y_profundidad(monkeypatch):
    pedidos = []
    _red(monkeypatch, {
        RAIZ + "/": _pagina("/a", "/logout", "https://otro.test/x", "/privada"),
        RAIZ + "/a": _pagina("/a2"),
        RAIZ + "/logout": _pagina("/hijo-de-logout"),
        RAIZ + "/a2": _pagina("/a3"),
    }, pedidos)
    r = map_site(RAIZ + "/", robots=_Robots(deny=[RAIZ + "/privada"]), follow_links=True, max_depth=2,
                 exclude=[r"logout"])
    urls = [e.url for e in r.entries if e.source == "links"]
    assert RAIZ + "/a" in urls and RAIZ + "/a2" in urls
    assert RAIZ + "/a3" not in urls                                # profundidad 2: no baja mas
    assert RAIZ + "/logout" not in pedidos and RAIZ + "/hijo-de-logout" not in urls   # exclude vale tambien aqui
    assert "https://otro.test/x" not in urls
    assert any(e.url == RAIZ + "/privada" and e.disallowed for e in r.entries)
    assert RAIZ + "/privada" not in pedidos                        # prohibida: se lista pero NO se pide


def test_follow_links_robots_no_evaluable_strict_no_entra_y_no_strict_si(monkeypatch):
    pedidos = []
    _red(monkeypatch, {RAIZ + "/": _pagina("/a")}, pedidos)
    map_site(RAIZ + "/", robots=_Robots(falla_can=True), follow_links=True)
    assert RAIZ + "/" not in pedidos
    map_site(RAIZ + "/", robots=_Robots(falla_can=True), follow_links=True, strict_robots=False)
    assert RAIZ + "/" in pedidos


def test_follow_links_pagina_sin_cuerpo_y_limite_en_enlaces(monkeypatch):
    _red(monkeypatch, {RAIZ + "/": b""})                           # fetch 200 pero vacio -> se omite
    r = map_site(RAIZ + "/", robots=_Robots(), follow_links=True)
    assert r.entries == []
    _red(monkeypatch, {RAIZ + "/": _pagina("/1", "/2", "/3")})
    r2 = map_site(RAIZ + "/", robots=_Robots(), follow_links=True, limit=2)
    assert len(r2.entries) == 2 and r2.truncated is True


def test_follow_links_no_corre_si_el_sitemap_ya_lleno_el_limite(monkeypatch):
    pedidos = []
    _red(monkeypatch, {RAIZ + "/sitemap.xml": _urlset(RAIZ + "/a", RAIZ + "/b"), RAIZ + "/": _pagina("/c")}, pedidos)
    r = map_site(RAIZ + "/", robots=_Robots(), follow_links=True, limit=2)
    assert len(r.entries) == 2 and RAIZ + "/" not in pedidos


def test_follow_links_no_repite_paginas_visitadas(monkeypatch):
    pedidos = []
    _red(monkeypatch, {RAIZ + "/": _pagina("/a", "/a"), RAIZ + "/a": _pagina("/", "/a")}, pedidos)
    map_site(RAIZ + "/", robots=_Robots(), follow_links=True, max_depth=3)
    assert pedidos.count(RAIZ + "/a") == 1 and pedidos.count(RAIZ + "/") == 1


def test_follow_links_pagina_encolada_dos_veces_se_pide_una_sola_vez(monkeypatch):
    # b llega a la frontera por la raiz y otra vez desde a (antes de visitarse): la 2a vez se descarta
    pedidos = []
    _red(monkeypatch, {RAIZ + "/": _pagina("/a", "/b"), RAIZ + "/a": _pagina("/b"), RAIZ + "/b": _pagina()},
         pedidos)
    map_site(RAIZ + "/", robots=_Robots(), follow_links=True, max_depth=3)
    assert pedidos.count(RAIZ + "/b") == 1
