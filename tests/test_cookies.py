"""Cookies, HTTP y sesión entre cuentas: sospechas reproducidas y cerradas.

Cada prueba de «hallazgo» falla con el código de la base ``106f880``; las de «caso bueno» muestran que el uso
legítimo sigue igual; las de ``browser_cookie_rules=False`` muestran que se puede volver a lo de antes."""
from __future__ import annotations

import pytest

from talos.cookiesession import TalosSession


def _jar(s: TalosSession) -> list:
    return sorted((c.name, c.value, c.domain, bool(c.secure)) for c in s.jar)


# ---- 1 · Secure, __Secure- y __Host- solo desde un origen seguro (RFC 6265bis §5.7) --------------------------------
@pytest.mark.parametrize("set_cookie", ["s=1; Secure", "__Secure-s=1; Secure", "__Host-s=1; Secure; Path=/"])
def test_secure_por_http_fuera_de_loopback_no_se_guarda(set_cookie):
    """Cualquiera en el camino de un ``http://`` podía plantar una cookie ``Secure`` que después viaja por https
    (fijación de sesión). El navegador la descarta."""
    s = TalosSession()
    assert s.extract("http://a.example.com/", [set_cookie]) is False
    assert _jar(s) == []
    assert s.cookie_header("https://a.example.com/") is None


def test_http_no_pisa_ni_borra_una_cookie_secure():
    """«Leave Secure cookies alone»: una respuesta por http no reemplaza ni borra la ``Secure`` del mismo nombre (antes
    ``s=evil`` sin Secure ocupaba su lugar y era la que viajaba por https)."""
    s = TalosSession()
    s.extract("https://a.example.com/", ["s=bueno; Secure"])
    assert s.extract("http://a.example.com/", ["s=evil"]) is False
    assert s.extract("http://a.example.com/", ["s=evil; Domain=example.com"]) is False
    assert s.extract("http://a.example.com/", ["s=; Max-Age=0"]) is False
    assert s.cookie_header("https://a.example.com/") == "s=bueno"
    assert _jar(s) == [("s", "bueno", "a.example.com", True)]


def test_http_no_pisa_la_secure_de_una_ruta_padre():
    s = TalosSession()
    s.extract("https://a.example.com/", ["s=bueno; Secure; Path=/"])
    s.extract("http://a.example.com/app/x", ["s=evil; Path=/app"])
    assert _jar(s) == [("s", "bueno", "a.example.com", True)]


@pytest.mark.parametrize("url", ["https://a.example.com/", "http://127.0.0.1:9000/", "http://localhost:9000/",
                                 "http://app.localhost:9000/", "http://[::1]:9000/"])
def test_caso_bueno_secure_desde_origen_seguro_o_loopback(url):
    """https y loopback (Chromium trata ``localhost`` como origen seguro) guardan la ``Secure`` como siempre."""
    s = TalosSession()
    assert s.extract(url, ["__Secure-s=1; Secure"]) is True
    assert [c.name for c in s.jar] == ["__Secure-s"]


def test_caso_bueno_http_sigue_fijando_y_renovando_lo_no_secure():
    s = TalosSession()
    s.extract("https://a.example.com/", ["seg=1; Secure"])
    assert s.extract("http://a.example.com/", ["otra=1"]) is True
    assert s.extract("http://a.example.com/", ["otra=2"]) is True
    assert s.extract("http://b.example.com/", ["seg=de-otro-host"]) is True     # otro host: no la pisa
    assert s.cookie_header("http://a.example.com/") == "otra=2"
    assert s.cookie_header("https://a.example.com/") in ("seg=1; otra=2", "otra=2; seg=1")
    # Por https sí se renueva y se borra la Secure, como siempre.
    assert s.extract("https://a.example.com/", ["seg=2; Secure"]) is True
    assert s.extract("https://a.example.com/", ["seg=; Max-Age=0; Secure"]) is True
    assert s.cookie_header("https://a.example.com/") == "otra=2"


def test_browser_cookie_rules_false_vuelve_a_lo_de_antes():
    s = TalosSession(browser_cookie_rules=False)
    assert s.extract("http://a.example.com/", ["__Secure-s=1; Secure"]) is True
    s.extract("https://a.example.com/", ["t=bueno; Secure"])
    s.extract("http://a.example.com/", ["t=evil"])
    assert ("t", "evil", "a.example.com", False) in _jar(s)


# ---- 2 · Domain= que es un sufijo público (lista pública de sufijos, talos.psl) ---------
@pytest.mark.parametrize("host,sufijo", [("x.gob.mx", "gob.mx"), ("a.x.gub.uy", "gub.uy"), ("x.go.cr", "go.cr"),
                                         ("x.nom.co", "nom.co"), ("x.gob.pe", "gob.pe")])
def test_domain_sufijo_publico_no_se_guarda(host, sufijo):
    """``Domain=gob.mx`` desde ``x.gob.mx`` iba a TODOS los sitios de ``gob.mx`` (la heurística de la stdlib solo
    conoce ``co``, ``com``, ``gov``… delante de un dominio de país de dos letras)."""
    s = TalosSession()
    assert s.extract(f"https://{host}/", [f"s=1; Domain={sufijo}"]) is False
    assert s.cookie_header(f"https://otro.{sufijo}/") is None


def test_caso_bueno_domain_registrable_bajo_un_sufijo():
    s = TalosSession()
    assert s.extract("https://a.ejemplo.gob.mx/", ["s=1; Domain=ejemplo.gob.mx"]) is True
    assert s.cookie_header("https://b.ejemplo.gob.mx/") == "s=1"
    assert s.cookie_header("https://otro.gob.mx/") is None
    assert s.extract("https://a.example.com/", ["t=1; Domain=example.com"]) is True
    assert s.cookie_header("https://b.example.com/") == "t=1"


@pytest.mark.parametrize("host,dominio", [("login.accounts.example.com", "accounts.example.com"),
                                          ("a.app.empresa.com.co", "app.empresa.com.co"),
                                          ("x.y.ejemplo.gob.mx", "y.ejemplo.gob.mx")])
def test_caso_bueno_domain_mas_hondo_que_lo_registrable(host, dominio):
    """Un ``Domain=`` que es un subdominio del sitio (no su dominio registrable) sigue valiendo: la primera versión de
    la regla lo tomaba por sufijo público y descartaba la cookie de sesión de ``login.accounts.example.com``."""
    s = TalosSession()
    assert s.extract(f"https://{host}/", [f"s=1; Domain={dominio}"]) is True
    assert s.cookie_header(f"https://otro.{dominio}/") == "s=1"


def test_domain_tld_solo_no_se_guarda():
    s = TalosSession()
    assert s.extract("https://a.com/", ["s=1; Domain=com"]) is False
    assert s.extract("https://a.example.co.uk/", ["s=1; Domain=co.uk"]) is False


def test_caso_bueno_el_propio_host_sufijo_y_las_ip():
    s = TalosSession()
    assert s.extract("https://gob.mx/", ["s=1; Domain=gob.mx"]) is True        # el host mismo: como siempre
    assert s.extract("http://127.0.0.1:9000/", ["t=1; Domain=127.0.0.1"]) is True


def test_browser_cookie_rules_false_acepta_el_sufijo_como_antes():
    s = TalosSession(browser_cookie_rules=False)
    assert s.extract("https://x.gob.mx/", ["s=1; Domain=gob.mx"]) is True
    assert s.cookie_header("https://otro.gob.mx/") == "s=1"
