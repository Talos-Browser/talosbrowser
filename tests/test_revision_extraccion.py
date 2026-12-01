"""Revisión (extracción, recetas, agente, captcha): lo que quedó abierto o se pasó de estricto."""
import pytest

from talos.library import _consta_tal_cual
from talos.runner import goto_bloqueado


class _Cfg:
    goto_any_scheme = False


@pytest.mark.parametrize("url", [
    "file:///C:/Windows/win.ini",
    "FILE:///etc/passwd",
    "fi\nle:///etc/passwd",           # Chromium quita tabuladores y saltos de línea de toda la URL
    "fi\tle:///etc/passwd",
    "f\rile:///etc/passwd",
    "\x01file:///etc/passwd",         # y los caracteres de control de los extremos
    "\x00 file:///etc/passwd",
    "view-source:https://example.com",
    "java\tscript:alert(1)",
    "chrome://settings",
])
def test_goto_bloqueado_no_se_esquiva_con_control_en_el_esquema(url):
    assert goto_bloqueado(url, _Cfg()) is not None


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/x", "https://example.com/a?b=1", "  https://example.com/", "HTTPS://EXAMPLE.COM",
    "data:text/html,<p>hola</p>", "about:blank", " about:blank ", "/ruta/relativa", "", None,
    "https://example.com/a\nb",
])
def test_goto_bloqueado_deja_pasar_lo_legitimo(url):
    assert goto_bloqueado(url, _Cfg()) is None


def test_goto_bloqueado_con_goto_any_scheme_deja_todo():
    class C:
        goto_any_scheme = True
    assert goto_bloqueado("fi\nle:///etc/passwd", C()) is None


@pytest.mark.parametrize("pedido,valor", [
    ("busca el pedido '12345' ya", "12345"),         # comillas simples
    ("busca el pedido ‘12345’", "12345"),
    ("busca el pedido\u00a012345", "12345"),         # espacio duro
    ("busca el pedido <12345>", "12345"),
    ("cédula 12345.", "12345"),
])
def test_valor_entre_comillas_o_espacio_duro_consta_tal_cual(pedido, valor):
    assert _consta_tal_cual(pedido, valor)


@pytest.mark.parametrize("pedido,valor", [
    ("tel +573001234567", "573001234567"),           # el signo pegado puede ser parte del valor: sigue siendo falso
    ("sube 15%", "15"),
    ("SKU-ABC", "SKU-abc"),
])
def test_valor_distinto_sigue_sin_constar(pedido, valor):
    assert not _consta_tal_cual(pedido, valor)
