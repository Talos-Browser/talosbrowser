"""Tests del seam de egreso HTTP (F0): proxy-aware (fix fuga B1), fail-closed sin egreso, evidencia headless
(BUG-G), robots strict (B2) y el guard global de require_proxy en el runner."""
import hashlib

import pytest

from talos.config import Config
from talos.http import EgressError, http_capture, make_fetcher, proxies_for, resolve_egress
from talos.recipe import Recipe
from talos.result import Evidence


# --- proxies_for ------------------------------------------------------------------------------------
def test_proxies_for_none():
    assert proxies_for(None) is None
    assert proxies_for("") is None


def test_proxies_for_builds_both_schemes():
    px = proxies_for("http://user:pass@host:8080")           # el proxy se alcanza por http aun para https (CONNECT)
    assert px == {"http": "http://user:pass@host:8080", "https": "http://user:pass@host:8080"}


# --- resolve_egress (polaridad fail-closed) --------------------------------------------------------
def test_resolve_egress_require_without_proxy_raises():
    with pytest.raises(EgressError):
        resolve_egress(None, require_proxy=True)             # egreso requerido sin proxy → NO IP directa


def test_resolve_egress_require_with_proxy_ok():
    assert resolve_egress("http://p:1", require_proxy=True) == "http://p:1"


def test_resolve_egress_default_allows_direct():
    assert resolve_egress(None) is None                      # sin require → egreso directo (retrocompatible)
    assert resolve_egress("http://p:1") == "http://p:1"


# --- make_fetcher -----------------------------------------------------------------------------------
def test_make_fetcher_returns_callable():
    pytest.importorskip("curl_cffi")                         # el .venv trae el extra [fast]
    fetch = make_fetcher("UA", proxy="http://p:1")
    assert fetch is not None
    name, get = fetch
    assert name in ("curl_cffi", "httpx") and callable(get)


# --- http_capture (evidencia headless, BUG-G) ------------------------------------------------------
def test_http_capture_hashes_bytes_and_writes(tmp_path):
    data = b"<html>ANTECEDENTES: NINGUNO</html>"
    ev = http_capture(data, tmp_path, "policia", url="https://x.example/consulta")
    assert isinstance(ev, Evidence)
    assert ev.sha256 == hashlib.sha256(data).hexdigest()     # ancla verificable del estado headless
    assert ev.screenshot_path is None                        # no hay navegador que fotografiar
    assert ev.url == "https://x.example/consulta"
    assert ev.html_path.exists() and ev.html_path.read_bytes() == data


def test_http_capture_pdf_suffix(tmp_path):
    ev = http_capture(b"%PDF-1.4 ...", tmp_path, "cedula", suffix=".pdf")
    assert ev.html_path.suffix == ".pdf" and ev.sha256


# --- http_extract fail-closed (integración fastpath, SIN red) --------------------------------------
def _recipe_estatica() -> Recipe:
    r = Recipe("r", start_url="https://e.com/buscar?q={query}", params=["query"])
    r.goto("https://e.com/buscar?q={query}").wait("load")
    r.add_field("titulo", selector="h1")
    return r


def test_http_extract_fail_closed_require_proxy_no_network():
    pytest.importorskip("selectolax")
    from talos.fastpath import http_extract
    res = http_extract(_recipe_estatica(), query="x", require_proxy=True, proxy=None)
    assert res is not None and not res.ok                    # fail-closed: NO fetchea por la IP directa
    assert "fail-closed" in (res.error or "") or "requerido" in (res.error or "")


# --- runner: guard global require_proxy (toda vía, también navegador) -------------------------------
def test_runner_require_proxy_without_proxy_fails_closed():
    from _fakes import FakeTalos

    from talos.runner import RecipeRunner
    ft = FakeTalos()
    ft.config = Config(require_proxy=True, proxy=None)
    r = Recipe("read", start_url="https://e.com")
    r.add_field("t", selector="h1")
    res = RecipeRunner(ft).run(r, query="1")
    assert not res.ok and "require_proxy" in res.error       # ni siquiera abre el navegador


# --- robots.py strict: 5xx/red = fail-CLOSED, 4xx = fail-open (B2) ----------------------------------
def test_robots_strict_5xx_fail_closed(monkeypatch):
    import urllib.error

    from talos.robots import RobotsChecker

    def _boom_5xx(*a, **k):
        raise urllib.error.HTTPError("http://x/robots.txt", 503, "Service Unavailable", {}, None)
    rc = RobotsChecker(strict=True)
    monkeypatch.setattr("urllib.request.urlopen", _boom_5xx)
    assert rc.can_fetch("http://x.example/p") is False        # 503 en strict → DISALLOW (RFC 9309)


def test_robots_strict_4xx_fail_open(monkeypatch):
    import urllib.error

    from talos.robots import RobotsChecker

    def _boom_404(*a, **k):
        raise urllib.error.HTTPError("http://x/robots.txt", 404, "Not Found", {}, None)
    rc = RobotsChecker(strict=True)
    monkeypatch.setattr("urllib.request.urlopen", _boom_404)
    assert rc.can_fetch("http://x.example/p") is True         # 404 = sin robots → permitir (aun en strict)


def test_robots_nonstrict_5xx_fail_open(monkeypatch):
    import urllib.error

    from talos.robots import RobotsChecker

    def _boom_5xx(*a, **k):
        raise urllib.error.HTTPError("http://x/robots.txt", 500, "err", {}, None)
    rc = RobotsChecker()                                      # default no-strict → retrocompatible
    monkeypatch.setattr("urllib.request.urlopen", _boom_5xx)
    assert rc.can_fetch("http://x.example/p") is True         # sin strict, 5xx sigue fail-open


def test_robots_sitemaps_parsed(monkeypatch):
    from talos.robots import RobotsChecker

    class _Resp:
        def read(self, n=-1):                                 # firma como HTTPResponse.read(amt): el fetch capa a N bytes
            return b"User-agent: *\nAllow: /\nSitemap: https://e.com/sitemap.xml\n"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
    assert RobotsChecker().sitemaps("https://e.com/x") == ["https://e.com/sitemap.xml"]   # Sitemap: extraído


def test_curl_session_pooling_por_hilo_y_proxy():
    """Pooling de conexiones: misma sesión reusada por (hilo, proxy); distinta por proxy. Reusar la conexión
    amortiza el handshake TLS entre consultas (medido ~3x; sin esto el navegador caliente ganaba)."""
    import pytest

    from talos import http
    try:
        http._curl_session(None)
    except Exception:  # noqa: BLE001 — sin el extra [fast] (curl_cffi) no aplica
        pytest.skip("curl_cffi no instalado")
    s1 = http._curl_session(None)
    s2 = http._curl_session(None)
    assert s1 is s2                                          # misma sesión en el mismo hilo/proxy → reusa conexión
    assert http._curl_session("http://p:1") is not s1        # proxy distinto → sesión distinta (aísla el egreso)


# ============================================================================================
# Traspaso de sesión navegador → HTTP (cookies_from_context) — habilita el atajo en sitios
# AUTENTICADOS: el navegador hace login/captcha/federación y el cliente HTTP hereda la sesión.
# ============================================================================================
class _CtxFalso:
    """Contexto de navegador de mentira: solo expone `cookies()` como lo hace Playwright."""

    def __init__(self, cookies):
        self._c = cookies

    def cookies(self):
        return self._c


def test_cookies_from_context_devuelve_registros_con_ambito():
    """El `domain` se CONSERVA: en un login federado la sesión se reparte entre hosts y aplanarla a
    {nombre: valor} manda todas las cookies a todos lados (medido: el servidor responde 500)."""
    from talos.http import cookies_from_context
    ctx = _CtxFalso([
        {"name": "FedAuth", "value": "abc", "domain": "www.portal.example", "path": "/"},
        {"name": "STS", "value": "z9", "domain": "sso.portal.example", "path": "/"},
    ])
    regs = cookies_from_context(ctx)
    assert [(r["name"], r["domain"]) for r in regs] == [
        ("FedAuth", "www.portal.example"), ("STS", "sso.portal.example")]


def test_cookies_from_context_no_filtra_por_defecto():
    """Sin `url` no se descarta nada: filtrar dejaría fuera al proveedor de identidad y rompería la
    renovación silenciosa del token federado."""
    from talos.http import cookies_from_context
    ctx = _CtxFalso([
        {"name": "A", "value": "1", "domain": "app.example", "path": "/"},
        {"name": "B", "value": "2", "domain": "sso.example", "path": "/"},
    ])
    assert len(cookies_from_context(ctx)) == 2


def test_cookies_planas_aplana_registros():
    from talos.http import cookies_from_context, cookies_planas
    ctx = _CtxFalso([{"name": "S", "value": "v", "domain": "a.com", "path": "/"}])
    assert cookies_planas(cookies_from_context(ctx)) == {"S": "v"}
    assert cookies_planas([]) == {}


def test_jar_from_context_preserva_dominio():
    import pytest as _pt
    _pt.importorskip("httpx")
    from talos.http import jar_from_context
    ctx = _CtxFalso([
        {"name": "FedAuth", "value": "abc", "domain": "www.portal.example", "path": "/"},
        {"name": "STS", "value": "z9", "domain": "sso.portal.example", "path": "/"},
    ])
    jar = jar_from_context(ctx)
    # Cada cookie viaja SOLO a su host (como en el navegador).
    assert jar.get("FedAuth", domain="www.portal.example") == "abc"
    assert jar.get("STS", domain="sso.portal.example") == "z9"


def test_cookies_from_context_extrae_nombre_valor():
    from talos.http import cookies_from_context
    ctx = _CtxFalso([
        {"name": "SESSION", "value": "abc", "domain": "www.portal.example", "path": "/"},
        {"name": "XSRF", "value": "z9", "domain": ".portal.example", "path": "/"},
    ])
    regs = cookies_from_context(ctx)
    assert {r["name"]: r["value"] for r in regs} == {"SESSION": "abc", "XSRF": "z9"}


def test_cookies_from_context_filtra_por_dominio():
    """Con `url` solo viajan las cookies del host (y sus dominios padre): no se filtran a terceros."""
    from talos.http import cookies_from_context
    ctx = _CtxFalso([
        {"name": "PROPIA", "value": "1", "domain": "www.portal.example", "path": "/"},
        {"name": "PADRE", "value": "2", "domain": ".portal.example", "path": "/"},
        {"name": "AJENA", "value": "3", "domain": "analytics.tercero.com", "path": "/"},
    ])
    out = cookies_from_context(ctx, url="https://www.portal.example/app/Index")
    assert {r["name"] for r in out} == {"PROPIA", "PADRE"}


def test_cookies_from_context_degrada_sin_lanzar():
    """Contexto muerto/incompatible → {} (el caller cae al navegador), nunca excepción."""
    from talos.http import cookies_from_context

    class _Roto:
        def cookies(self):
            raise RuntimeError("contexto cerrado")

    assert cookies_from_context(_Roto()) == []
    assert cookies_from_context(object()) == []


def test_cookies_from_context_ignora_cookies_malformadas():
    from talos.http import cookies_from_context
    ctx = _CtxFalso([
        {"value": "sin-nombre"},
        {"name": "VACIA", "value": None},
        {"name": "BUENA", "value": "ok"},
    ])
    assert [r["name"] for r in cookies_from_context(ctx)] == ["BUENA"]


def test_make_requester_acepta_cookies_sin_romper_el_aislamiento():
    """Las cookies van POR PETICIÓN. El jar de la sesión compartida se sigue limpiando (invariante de
    aislamiento entre consultas/identidades), así que la sesión usada es siempre la EXPLÍCITA."""
    from talos.http import make_requester
    hecho = make_requester("UA", cookies={"SESSION": "abc"})
    assert hecho is not None
    nombre, request = hecho
    assert nombre in ("curl_cffi", "httpx") and callable(request)
