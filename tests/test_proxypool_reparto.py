"""Una identidad nueva va al endpoint con menos identidades fijadas. Antes, entre endpoints sanos del
mismo tipo, todas las cuentas nuevas quedaban fijadas al primero de la lista: varias cuentas propias salían por la
misma IP aunque hubiera proxys de sobra. ``spread_identities=False`` vuelve a lo de antes."""
from __future__ import annotations

from talos.proxypool import ProxyEndpoint, ProxyPool


def _eps(n, trusted=()):
    return [ProxyEndpoint(f"http://127.0.0.1:{9100 + i}", trusted=i in trusted) for i in range(n)]


def test_cada_cuenta_nueva_va_a_un_endpoint_distinto():
    pool = ProxyPool(_eps(3))
    urls = [pool.acquire(f"cuenta{i}").url for i in range(3)]
    assert len(set(urls)) == 3
    cuarta = pool.acquire("cuenta3").url                            # con todos ocupados, al de menos carga
    assert cuarta in urls and [pool.acquire(f"cuenta{i}").url for i in range(3)] == urls   # sticky intacto


def test_spread_identities_false_es_lo_de_antes():
    pool = ProxyPool(_eps(3), spread_identities=False)
    assert {pool.acquire(f"cuenta{i}").url for i in range(3)} == {"http://127.0.0.1:9100"}


def test_el_trusted_sigue_primero():
    pool = ProxyPool(_eps(3, trusted=(2,)))
    assert {pool.acquire(f"cuenta{i}").url for i in range(2)} == {"http://127.0.0.1:9102"}


def test_cuenta_los_pins_de_otro_proceso(tmp_path):
    pins = tmp_path / "pins.json"
    a, b = ProxyPool(_eps(2), pins_path=pins), ProxyPool(_eps(2), pins_path=pins)   # b se construye antes del pin de a
    ua = a.acquire("cuenta-a").url
    ub = b.acquire("cuenta-b").url
    assert ua != ub
    assert ProxyPool(_eps(2), pins_path=pins).current("cuenta-a").url == ua
