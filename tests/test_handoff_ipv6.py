"""Auditoría del relevo humano: con ``host="::"`` (todas las interfaces IPv6) la URL del aviso debe abrir
la página del relevo. Antes anunciaba ``http://127.0.0.1:<puerto>/``: en Linux llega (el socket ``::`` es de doble
pila por defecto), pero en Windows un socket IPv6 es solo IPv6 por defecto y esa URL daba «conexión rechazada»: la
persona recibía un enlace muerto. Sin navegador (dobles de ``test_handoff.py``)."""
import socket
import urllib.request

import pytest

from tests.test_handoff import _Pagina
from tests.test_handoff_modo_ventana import _en_hilo


def _hay_ipv6() -> bool:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


@pytest.mark.skipif(not _hay_ipv6(), reason="sin IPv6 en este equipo")
@pytest.mark.parametrize("host", ["::", "[::]", "::1", "127.0.0.1"])
def test_la_url_del_aviso_abre_la_pagina_del_relevo(host):
    vistos: dict = {}

    def aviso(n):
        vistos["url"] = n.url
        try:
            with urllib.request.urlopen(n.url, timeout=5) as r:
                vistos["status"] = r.status
        except Exception as exc:  # noqa: BLE001
            vistos["error"] = repr(exc)
    t, res = _en_hilo(page=_Pagina(), mode="remote", host=host, timeout_s=3, on_handoff=aviso)
    t.join(20)
    assert not t.is_alive()
    assert vistos.get("status") == 200, vistos
    assert not res["r"].ok                                    # nadie lo resolvió: vence (RN-02)
