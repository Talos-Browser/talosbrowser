"""``ProxyPool.report`` con una racha muy larga de fallos sistémicos.

El backoff es ``base * 2 ** (racha - umbral)``, sin tope. Con más de ~1027 informes sistémicos seguidos (un lote largo
que informa cada ítem fallido contra un endpoint en cooldown), ``base * 2 ** n`` pasaba de lo que cabe en un float y
``report`` lanzaba ``OverflowError``: el bucle de quien informa moría. Ahora el exponente se satura y el cooldown queda
en infinito (lo mismo que ya era en la práctica: ~10^300 s)."""
import logging
import math

from talos.proxypool import ProxyEndpoint, ProxyPool


class _Reloj:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_racha_larga_no_desborda(caplog):
    caplog.set_level(logging.CRITICAL, logger="talos.proxypool")
    reloj = _Reloj()
    ep = ProxyEndpoint("http://inst.ejemplo:3128", trusted=True)
    pool = ProxyPool([ep], clock=reloj)
    pool.acquire("_base")
    for _ in range(1200):
        pool.report(ep, systemic=True, retry_after_s=30)
        reloj.t = pool._cooldown_until[ep.url]          # cada fallo llega al acabar el cooldown anterior (los
    assert math.isinf(pool._cooldown_until[ep.url])     # que llegan durante el cooldown son el mismo freno)
    pool.report(ep, systemic=False)                     # un éxito sigue reiniciando la racha
    assert pool._consec[ep.url] == 0


def test_racha_corta_no_cambia():
    reloj = _Reloj()
    ep = ProxyEndpoint("http://inst.ejemplo:3128", trusted=True)
    pool = ProxyPool([ep], clock=reloj, breaker_threshold=3)
    esperados = [30, 30, 30, 60, 120]                  # x2 por strike desde el umbral, como antes
    for e in esperados:
        pool.report(ep, systemic=True, retry_after_s=30)
        assert pool._cooldown_until[ep.url] - reloj.t == e
        reloj.t = pool._cooldown_until[ep.url]          # el siguiente fallo llega al acabar este cooldown
