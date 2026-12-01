"""Lista pública de sufijos (``talos/psl.py``) y sus usuarios: cookies, CHIPS, ``site_cookies`` y ``HostGate``.

Las pruebas de ``cookies``, ``CHIPS``, ``site_cookies`` y ``HostGate`` de «nuevo comportamiento» fallan con el
código de la base ``1a02a55`` (heurística sin sufijos privados). Sin red: usa el archivo que viaja con el paquete."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from talos import psl
from talos.config import Config
from talos.cookiesession import TalosSession, _PARTICION, _rest
from talos.hostgate import HostGate, heuristic_registrable_domain, registrable_domain

# ---- casos oficiales -------------------------------------------------------------------------------------------
# De https://github.com/publicsuffix/list (tests/test_psl.txt, dominio público CC0): (entrada, registrable esperado,
# "" si es un sufijo). Solo los que no dependen de reglas que cambien (ejemplos de ``com``, ``jp``, ``ck``, ``us``,
# ``mm`` y los IDN de ``cn``).
OFICIALES = [
    ("COM", ""), ("example.COM", "example.com"), ("WwW.example.COM", "example.com"), (".com", ""),
    (".example", ""), (".example.com", ""), ("example", ""),
    ("example.example", "example.example"), ("b.example.example", "example.example"),
    ("a.b.example.example", "example.example"),
    ("biz", ""), ("domain.biz", "domain.biz"), ("b.domain.biz", "domain.biz"), ("a.b.domain.biz", "domain.biz"),
    ("com", ""), ("example.com", "example.com"), ("b.example.com", "example.com"), ("a.b.example.com", "example.com"),
    ("uk.com", ""), ("example.uk.com", "example.uk.com"), ("b.example.uk.com", "example.uk.com"),
    ("a.b.example.uk.com", "example.uk.com"), ("test.ac", "test.ac"),
    ("mm", ""), ("c.mm", ""), ("b.c.mm", "b.c.mm"), ("a.b.c.mm", "b.c.mm"),
    ("jp", ""), ("test.jp", "test.jp"), ("www.test.jp", "test.jp"), ("ac.jp", ""), ("test.ac.jp", "test.ac.jp"),
    ("www.test.ac.jp", "test.ac.jp"), ("kyoto.jp", ""), ("test.kyoto.jp", "test.kyoto.jp"), ("ide.kyoto.jp", ""),
    ("b.ide.kyoto.jp", "b.ide.kyoto.jp"), ("a.b.ide.kyoto.jp", "b.ide.kyoto.jp"), ("c.kobe.jp", ""),
    ("b.c.kobe.jp", "b.c.kobe.jp"), ("a.b.c.kobe.jp", "b.c.kobe.jp"), ("city.kobe.jp", "city.kobe.jp"),
    ("www.city.kobe.jp", "city.kobe.jp"),
    ("ck", ""), ("test.ck", ""), ("b.test.ck", "b.test.ck"), ("a.b.test.ck", "b.test.ck"), ("www.ck", "www.ck"),
    ("www.www.ck", "www.ck"),
    ("us", ""), ("test.us", "test.us"), ("www.test.us", "test.us"), ("ak.us", ""), ("test.ak.us", "test.ak.us"),
    ("www.test.ak.us", "test.ak.us"), ("k12.ak.us", ""), ("test.k12.ak.us", "test.k12.ak.us"),
    ("www.test.k12.ak.us", "test.k12.ak.us"),
    # IDN en U-label y en A-label
    ("食狮.com.cn", "食狮.com.cn"), ("食狮.公司.cn", "食狮.公司.cn"), ("www.食狮.公司.cn", "食狮.公司.cn"),
    ("shishi.公司.cn", "shishi.公司.cn"), ("公司.cn", ""), ("食狮.中国", "食狮.中国"), ("www.食狮.中国", "食狮.中国"),
    ("shishi.中国", "shishi.中国"), ("中国", ""),
    ("xn--85x722f.com.cn", "xn--85x722f.com.cn"), ("xn--85x722f.xn--55qx5d.cn", "xn--85x722f.xn--55qx5d.cn"),
    ("www.xn--85x722f.xn--55qx5d.cn", "xn--85x722f.xn--55qx5d.cn"),
    ("shishi.xn--55qx5d.cn", "shishi.xn--55qx5d.cn"), ("xn--55qx5d.cn", ""),
    ("xn--85x722f.xn--fiqs8s", "xn--85x722f.xn--fiqs8s"), ("www.xn--85x722f.xn--fiqs8s", "xn--85x722f.xn--fiqs8s"),
    ("shishi.xn--fiqs8s", "shishi.xn--fiqs8s"), ("xn--fiqs8s", ""),
]


@pytest.mark.parametrize("entrada,esperado", OFICIALES)
def test_casos_oficiales_de_la_psl(entrada, esperado):
    assert psl.registrable_domain(entrada) == esperado


def test_sufijos_privados_y_comodines():
    assert psl.public_suffix("a.b.github.io") == "github.io"
    assert psl.registrable_domain("a.b.github.io") == "b.github.io"
    assert psl.registrable_domain("github.io") == ""
    assert psl.registrable_domain("x.blogspot.com") == "x.blogspot.com"
    assert psl.registrable_domain("a.x.blogspot.com") == "x.blogspot.com"
    assert psl.is_public_suffix("github.io") and psl.is_public_suffix("blogspot.com")
    assert psl.is_public_suffix("herokuapp.com") and psl.is_public_suffix("cloudfront.net")
    assert not psl.is_public_suffix("x.github.io") and not psl.is_public_suffix("example.com")
    # comodín y excepción
    assert psl.public_suffix("b.test.ck") == "test.ck"
    assert psl.public_suffix("www.ck") == "ck" and psl.registrable_domain("www.ck") == "www.ck"
    assert psl.is_public_suffix("test.ck") and not psl.is_public_suffix("www.ck")


def test_sufijos_de_colombia():
    assert psl.is_public_suffix("co.uk") and psl.is_public_suffix("org.uk") and psl.is_public_suffix("uk")
    assert psl.registrable_domain("a.portal.co.uk") == "portal.co.uk"
    assert psl.registrable_domain("co.uk") == ""
    assert psl.registrable_domain("www.empresa.org.uk") == "empresa.org.uk"


def test_idn_mayusculas_punto_final():
    assert psl.registrable_domain("公司.cn") == "" and psl.registrable_domain("xn--55qx5d.cn") == ""
    assert psl.registrable_domain("a.食狮.公司.cn") == "食狮.公司.cn"
    assert psl.public_suffix("a.食狮.公司.cn") == "公司.cn"
    assert psl.is_public_suffix("公司.cn") and psl.is_public_suffix("xn--55qx5d.cn")
    assert psl.registrable_domain("WWW.Example.COM.") == "example.com"
    assert psl.public_suffix("A.B.GitHub.IO.") == "github.io"


def test_ip_localhost_y_vacio():
    assert psl.registrable_domain("127.0.0.1") == "127.0.0.1" and psl.registrable_domain("::1") == "::1"
    assert psl.public_suffix("127.0.0.1") == "" and not psl.is_public_suffix("127.0.0.1")
    assert psl.registrable_domain("localhost") == "localhost"
    assert psl.is_public_suffix("localhost") and psl.public_suffix("localhost") == "localhost"
    for vacio in ("", None, ".", "a..com"):
        assert psl.registrable_domain(vacio) == "" and psl.public_suffix(vacio) == ""
        assert not psl.is_public_suffix(vacio)


# ---- archivo ausente -------------------------------------------------------------------------------------------
@pytest.fixture
def sin_archivo(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(psl, "_RUTA", tmp_path / "no_existe.dat")
    psl._recargar()
    caplog.set_level(logging.WARNING, logger="talos.psl")
    yield caplog
    monkeypatch.undo()
    psl._recargar()


def test_archivo_ausente_cae_a_la_heuristica_con_un_aviso(sin_archivo):
    assert psl.registrable_domain("a.b.portal.co.uk") == "portal.co.uk"
    assert psl.registrable_domain("x.ejemplo.com") == "ejemplo.com"
    assert psl.registrable_domain("co.uk") == ""
    assert psl.is_public_suffix("co.uk") and not psl.is_public_suffix("ejemplo.com")
    assert psl.public_suffix("a.ejemplo.com") == "com"
    # sin la lista, un sufijo privado no se ve (la heurística de antes)
    assert not psl.is_public_suffix("github.io")
    assert registrable_domain("a.x.gob.mx") == "x.gob.mx"
    avisos = [r for r in sin_archivo.records if r.name == "talos.psl"]
    assert len(avisos) == 1


def test_archivo_ilegible_o_vacio_tambien_cae(monkeypatch, tmp_path):
    vacio = tmp_path / "vacio.dat"
    vacio.write_bytes(b"// solo comentarios\n")
    monkeypatch.setattr(psl, "_RUTA", vacio)
    psl._recargar()
    try:
        assert psl.registrable_domain("a.ejemplo.com") == "ejemplo.com"
    finally:
        monkeypatch.undo()
        psl._recargar()


def test_carga_una_sola_vez_con_hilos():
    psl._recargar()
    vistos = []
    hilos = [threading.Thread(target=lambda: vistos.append(psl._cargadas())) for _ in range(8)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert len({id(v) for v in vistos}) == 1 and vistos[0] is not None


def test_costo_de_carga_y_de_consulta_acotado():
    """Holgura grande: la CPU del servidor es compartida (medido por separado; aquí solo se evita una regresión
    de órdenes de magnitud)."""
    psl._recargar()
    t = time.perf_counter()
    psl._cargadas()
    carga = time.perf_counter() - t
    t = time.perf_counter()
    for _ in range(1000):
        psl.registrable_domain("a.b.c.example.co.uk")
    consulta = (time.perf_counter() - t) / 1000
    assert carga < 2.0 and consulta < 0.005


# ---- cookies ---------------------------------------------------------------------------------------------------
def test_domain_sufijo_privado_no_se_guarda():
    """Antes ``Domain=github.io`` desde ``x.github.io`` se aceptaba: iba a TODOS los sitios de github.io."""
    s = TalosSession()
    assert s.extract("https://x.github.io/", ["a=1; Domain=github.io"]) is False
    assert s.extract("https://x.github.io/", ["a=1; Domain=.github.io"]) is False
    assert s.cookie_header("https://y.github.io/") is None
    assert s.extract("https://x.blogspot.com/", ["a=1; Domain=blogspot.com"]) is False


def test_domain_del_propio_sitio_bajo_un_sufijo_privado_si_se_guarda():
    s = TalosSession()
    assert s.extract("https://x.github.io/", ["a=1; Domain=x.github.io"]) is True
    assert s.cookie_header("https://www.x.github.io/") == "a=1"
    assert s.cookie_header("https://y.github.io/") is None


def test_domain_igual_al_host_que_es_sufijo_privado_vuelve_cookie_de_host():
    s = TalosSession()
    assert s.extract("https://github.io/", ["a=1; Domain=github.io"]) is True
    assert s.cookie_header("https://github.io/") == "a=1"
    assert s.cookie_header("https://x.github.io/") is None


def test_sin_reglas_del_navegador_es_lo_de_antes():
    s = TalosSession(browser_cookie_rules=False)
    assert s.extract("https://x.github.io/", ["a=1; Domain=github.io"]) is True


def test_chips_particion_de_un_host_bajo_sufijo_privado():
    s = TalosSession()
    assert s.extract("https://a.b.github.io/x", ["n=1; Secure; SameSite=None; Partitioned; Path=/; Max-Age=3600"])
    [c] = [c for c in s.jar if c.name == "n"]
    assert _rest(c)[_PARTICION] == "https://b.github.io"


# ---- site_cookies ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("dominio", [".github.io", ".blogspot.com", ".herokuapp.com"])
def test_site_cookies_con_sufijo_privado_da_valueerror(dominio):
    with pytest.raises(ValueError, match="sufijo público"):
        Config(site_cookies=[{"name": "n", "value": "v-sintetico", "domain": dominio}])


def test_site_cookies_de_un_sitio_bajo_sufijo_privado_vale():
    cfg = Config(site_cookies=[{"name": "n", "value": "v-sintetico", "domain": ".x.github.io"}])
    assert cfg.site_cookies


# ---- HostGate --------------------------------------------------------------------------------------------------
def test_hostgate_agrupa_por_sitio_bajo_sufijo_privado():
    g = HostGate()
    assert g.group_of("https://a.x.github.io/") == g.group_of("https://b.x.github.io/") == "x.github.io"
    assert g.group_of("https://x.github.io/") != g.group_of("https://y.github.io/")
    assert registrable_domain("https://github.io/") == "github.io"          # un sufijo se agrupa por sí mismo


def test_hostgate_con_la_heuristica_es_como_antes():
    g = HostGate(group_by=heuristic_registrable_domain)
    assert g.group_of("https://x.github.io/") == g.group_of("https://y.github.io/") == "github.io"
    assert g.group_of("https://a.b.portal.co.uk/") == "portal.co.uk"
    assert heuristic_registrable_domain("http://127.0.0.1:8123/a") == "127.0.0.1"
