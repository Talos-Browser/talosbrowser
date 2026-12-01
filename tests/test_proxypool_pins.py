"""Con el archivo de pins sin poder escribirse (disco de solo lectura, volumen lleno), los pins de ESTA
corrida siguen en memoria. La fusión al guardar (disco + el pin de la operación) reemplazaba la memoria con lo que
hubiera en disco: la cuenta A perdía su pin, la siguiente cuenta podía caer en el endpoint de A y A cambiaba de IP."""
from __future__ import annotations

import pytest

import talos.proxypool as PP
from talos.proxypool import ProxyEndpoint, ProxyPool


def _eps(n):
    return [ProxyEndpoint(f"http://127.0.0.1:{9200 + i}") for i in range(n)]


@pytest.mark.parametrize("existe", [False, True])
def test_sin_poder_escribir_los_pins_de_la_corrida_siguen(tmp_path, monkeypatch, existe):
    pins = tmp_path / "pins.json"
    if existe:
        pins.write_text("{}", encoding="utf-8")

    def _falla(*a, **k):
        raise OSError("disco de solo lectura")

    monkeypatch.setattr(PP.os, "replace", _falla)
    pool = ProxyPool(_eps(3), pins_path=pins)
    ua, ub, uc = (pool.acquire(c).url for c in ("cuenta-a", "cuenta-b", "cuenta-c"))
    assert len({ua, ub, uc}) == 3                          # tres cuentas, tres IP
    assert pool.acquire("cuenta-a").url == ua              # sticky: A no cambia de IP
    assert pool.acquire("cuenta-b").url == ub


def test_con_disco_sano_los_pins_ajenos_siguen_ganando(tmp_path):
    """El arreglo (la rotación de otro proceso no se deshace) sigue igual."""
    pins = tmp_path / "pins.json"
    a, b = ProxyPool(_eps(3), pins_path=pins), ProxyPool(_eps(3), pins_path=pins)
    ua = a.acquire("cuenta-a").url
    ep = b.acquire("cuenta-a")
    assert ep.url == ua
    b.report(ep, systemic=True)                            # quemado: b lo rota a otro
    b.rotate("cuenta-a")
    nueva = b.acquire("cuenta-a").url
    assert nueva != ua
    a.acquire("cuenta-x")                                  # a guarda con su vista vieja de cuenta-a
    assert ProxyPool(_eps(3), pins_path=pins).current("cuenta-a").url == nueva
