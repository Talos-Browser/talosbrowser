"""``jar_from_context``: una cookie particionada (CHIPS) de un sitio ``http`` viaja con el esquema de su partición."""
import pytest

httpx = pytest.importorskip("httpx")

from talos.http import jar_from_context  # noqa: E402


class _Ctx:
    def __init__(self, *registros):
        self._r = registros

    def cookies(self, *a, **k):
        return [dict(r) for r in self._r]


def _reg(particion, ancestro=False, dominio="127.0.0.1"):
    # _crHasCrossSiteAncestor explícito: Playwright (add_cookies) lo pone en True si no se indica
    return {"name": "chips", "value": "v", "domain": dominio, "path": "/", "expires": -1, "httpOnly": False,
            "secure": False, "sameSite": "Lax", "partitionKey": particion, "_crHasCrossSiteAncestor": ancestro}


def _nombres(jar):
    return [c.name for c in jar.jar]


def test_particion_http_entra_al_jar():
    assert _nombres(jar_from_context(_Ctx(_reg("http://127.0.0.1")))) == ["chips"]


def test_particion_https_sigue_entrando():
    assert _nombres(jar_from_context(_Ctx(_reg("https://127.0.0.1")))) == ["chips"]


def test_con_url_manda_el_esquema_de_la_url():
    assert _nombres(jar_from_context(_Ctx(_reg("http://127.0.0.1")), url="http://127.0.0.1/x")) == ["chips"]
    # la partición es de otro esquema que la URL pedida: no viaja
    assert _nombres(jar_from_context(_Ctx(_reg("https://127.0.0.1")), url="http://127.0.0.1/x")) == []


def test_ancestro_de_otro_sitio_no_viaja_aunque_el_esquema_case():
    assert _nombres(jar_from_context(_Ctx(_reg("http://127.0.0.1", ancestro=True)))) == []


def test_particion_de_otro_sitio_no_entra():
    assert _nombres(jar_from_context(_Ctx(_reg("http://otro.test")))) == []


def test_particion_sin_esquema_usa_https():
    assert _nombres(jar_from_context(_Ctx(_reg("127.0.0.1")))) == []
