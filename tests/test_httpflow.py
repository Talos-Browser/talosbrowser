"""``httpflow`` ante un ``Retry-After`` absurdo.

Antes, ``parse_retry_after`` hacía ``float(int(s))`` sin más: con más de ~309 dígitos lanzaba ``OverflowError`` y con
más de 4300, ``ValueError`` (tope de conversión de Python ≥ 3.11). Esa excepción salía de ``send`` (``_cerrar``) y de
``HostGate.report``: un servidor rompía la petición con una cabecera, en vez de recibir el 429 con la espera acotada
que promete el docstring («un valor absurdo no congela a nadie»)."""
import math

import pytest

from talos import hostgate
from talos.cookiesession import TalosSession
from talos.hostgate import HostGate
from talos.httpflow import RETRY_AFTER_MAX_S, classify_failure, parse_retry_after, send

ENORMES = ("9" * 400, "9" * 5000)


class _RespFalsa:
    def __init__(self, status=200, text="", headers=None, url=""):
        self.status_code, self.text, self.url = status, text, url
        self.headers = dict(headers or {"content-type": "text/html"})


@pytest.mark.parametrize("valor", ENORMES, ids=("400-digitos", "5000-digitos"))
def test_retry_after_enorme_se_acota(valor):
    assert parse_retry_after(valor) == RETRY_AFTER_MAX_S
    assert parse_retry_after(valor, cap=30) == 30.0
    assert math.isinf(parse_retry_after(valor, cap=None))


def test_retry_after_normal_no_cambia():
    assert parse_retry_after("120") == 120.0
    assert parse_retry_after("100000") == RETRY_AFTER_MAX_S
    assert parse_retry_after("abc") is None and parse_retry_after("") is None


@pytest.mark.parametrize("valor", ENORMES, ids=("400-digitos", "5000-digitos"))
def test_send_entrega_el_429_con_retry_after_enorme(valor):
    def one(metodo, url, cab, cuerpo, timeout):
        return _RespFalsa(429, "", {"content-type": "text/plain", "retry-after": valor}, url=url)
    resp = send(one, TalosSession(), "GET", "https://a.example/x")
    assert resp.status_code == 429
    assert resp.talos.retry_after_s == RETRY_AFTER_MAX_S
    assert classify_failure(resp) == (True, RETRY_AFTER_MAX_S)


def test_con_el_alto_activo_el_freno_queda_acotado():
    gate = HostGate(jitter_s=0, max_wait_s=0, retry_after_max_s=45)

    def one(metodo, url, cab, cuerpo, timeout):
        return _RespFalsa(429, "", {"retry-after": ENORMES[1]}, url=url)
    with hostgate.use(gate):
        resp = send(one, TalosSession(), "GET", "https://a.example/x")
    assert resp.status_code == 429
    hasta = gate.blocked_until("https://a.example/y")
    assert hasta is not None and hasta - gate._clock() == pytest.approx(45, abs=1)
