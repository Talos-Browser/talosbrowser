"""``Config.block_private_proxy_dns``: la DNS por el proxy (``TALOS_NETGUARD_PROXY_DNS``) como campo de ``Config``.

Reutiliza los servidores y el proxy de salida de ``test_netguard_salida``: un «público» en 127.0.0.1 y un «interno»
(SECRETO) en 127.0.0.2 en el MISMO puerto; el DNS del proxy lleva ``rebind.invalid`` al interno.

* Apagado (por defecto) = idéntico: la guarda pide el túnel a la IP revisada y entrega el público.
* Encendido: el proxy recibe el nombre (entrega el interno, el residuo documentado) en ``make_fetcher``, en
  ``make_async_fetcher``, en la sesión que hereda la guarda de un contexto y en el ``read`` HTTP-first de un ``Talos``.
* El entorno sigue valiendo si el campo está en ``False``; el campo en ``True`` gana sobre un entorno apagado.
* El navegador: la ``NetGuard`` de ``TalosBrowser._guarda_red`` lleva el valor del campo."""
import pytest
from test_netguard_residuos import _proxy_salida
from test_netguard_salida import _NOMBRE, _clientes_con_aio, _par, _pedir_con, _publicas  # noqa: F401

from talos import netguard as ng
from talos.config import Config
from talos.cookiesession import TalosSession
from talos.netguard import NetGuard


def test_el_campo_existe_y_esta_apagado():
    assert Config().block_private_proxy_dns is False


@pytest.mark.parametrize("cliente", _clientes_con_aio())
def test_proxy_dns_argumento_entrega_el_interno_y_sin_el_no(monkeypatch, _publicas, cliente):  # noqa: F811
    with _par() as (puerto, g_pub, g_int), _proxy_salida(dns={_NOMBRE: "127.0.0.2"}) as sal:
        url = f"http://{_NOMBRE}:{puerto}/x"
        r = _pedir_con(cliente, monkeypatch, url, proxy=sal.url(), block_private=True)
        assert b"publico" in r.content and g_int == []                 # apagado: la IP revisada
        r = _pedir_con(cliente, monkeypatch, url, proxy=sal.url(), block_private=True, proxy_dns=True)
        assert b"SECRETO-INTERNO-42" in r.content and len(g_int) == 1  # encendido: el proxy resuelve


def test_la_sesion_heredada_trae_el_proxy_dns(monkeypatch, _publicas):  # noqa: F811
    from talos.http import close_pool, make_requester
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    pytest.importorskip("httpx")
    for valor, esperado in ((True, True), (False, False)):
        s = TalosSession()
        s.talos_netguard = NetGuard(proxy_dns=valor)
        close_pool()
        try:
            hecho = make_requester(session=s)
            assert hecho is not None and hecho[1].guard.proxy_dns is esperado
        finally:
            close_pool()


def test_entorno_y_campo(monkeypatch, _publicas):  # noqa: F811
    from talos.http import _proxy_dns_de
    s = TalosSession()
    assert _proxy_dns_de(s, None) is None and NetGuard(proxy_dns=_proxy_dns_de(s, None)).proxy_dns is False
    monkeypatch.setenv(ng.PROXY_DNS_ENV, "1")
    assert NetGuard(proxy_dns=_proxy_dns_de(s, None)).proxy_dns is True       # sin campo, el entorno
    monkeypatch.delenv(ng.PROXY_DNS_ENV)
    assert NetGuard(proxy_dns=_proxy_dns_de(s, True)).proxy_dns is True       # el campo en True, sin entorno
    monkeypatch.setenv(ng.PROXY_DNS_ENV, "0")
    assert NetGuard(proxy_dns=_proxy_dns_de(s, True)).proxy_dns is True       # y gana sobre un entorno apagado


def test_los_egresos_de_talos_pasan_el_campo(monkeypatch):
    """``read`` (HTTP-first), el fast-path y el transporte directo de un ``Talos`` pasan ``proxy_dns`` a su egreso
    solo con la guarda Y el campo; con la guarda y sin campo, ``None`` (= el entorno); sin la guarda, nada."""
    from talos import fastpath as FP
    from talos import reader as RD
    from talos import transport as TR
    from talos.recipe import Recipe, Transport
    from talos.runner import RecipeRunner
    from tests._fakes import FakeTalos

    visto = {}
    monkeypatch.setattr(RD, "make_fetcher", lambda *a, **k: visto.update(read=k) or None)
    monkeypatch.setattr(FP, "http_extract", lambda *a, **k: visto.update(fast=k) or None)
    monkeypatch.setattr(TR, "replay_transport", lambda *a, **k: visto.update(transp=k) or None)
    rec = Recipe("r", transport=Transport(method="GET", url="https://p/a", kind="json", map={"a": ["a"]}))
    casos = ((dict(), "nada"), (dict(block_private_networks=True), None),
             (dict(block_private_networks=True, block_private_proxy_dns=True), True))
    for campos, esperado in casos:
        visto.clear()
        t = FakeTalos()
        t.config = Config(**campos)
        RD._read_http(t, "http://x.invalid/", None, {"markdown"}, main_content=True, include_links=False,
                      include_images=False, include_tags=None, exclude_tags=None, evidence=False, max_chars=None,
                      timeout=1)
        rr = RecipeRunner(t)
        rr._try_fast_path(rec, "1", {})
        rr._try_transport(rec, "1", {})
        assert set(visto) == {"read", "fast", "transp"}, visto
        if esperado == "nada":
            assert all("proxy_dns" not in k for k in visto.values()), visto
        else:
            assert {n: k.get("proxy_dns", "falta") for n, k in visto.items()} == \
                {"read": esperado, "fast": esperado, "transp": esperado}, (campos, visto)


def test_el_navegador_construye_la_guarda_con_el_campo(monkeypatch, _publicas):  # noqa: F811
    from talos.browser import TalosBrowser
    for campo, esperado in ((False, False), (True, True)):
        b = TalosBrowser(Config(block_private_networks=True, block_private_proxy_dns=campo))
        try:
            guard, _px = b._guarda_red()
            assert guard.proxy_dns is esperado
        finally:
            gp = getattr(b, "_guard_proxy", None)
            if gp is not None:
                gp.close()
