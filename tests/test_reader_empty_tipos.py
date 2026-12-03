"""``ReadResult.empty`` significa «sin contenido útil» para cada tipo que devuelve read(): HTML, JSON, texto y PDF."""
import pytest

from talos import reader as RD
from talos.readable import to_markdown
from talos.reader import _assemble, _pdf_result
from tests.test_reader import FakeTalosR

_PRE = "<html><head><meta name=\"color-scheme\" content=\"light dark\"></head><body><pre style=\"word-wrap: break-word;\">%s</pre></body></html>"


def _armar(html, ctype):
    doc = to_markdown(html, base_url="https://e.com/")
    return _assemble("https://e.com/", "https://e.com/", html, doc, ("markdown",), False, None, "browser",
                     status=200, ctype=ctype)


@pytest.mark.parametrize("cuerpo", ['{"a":1}', '{"id":7,"ok":true}', '[0]', '{"ok":false}', '0', 'false',
                                    '{"items":[{"name":"alpha","qty":12}]}'])
def test_json_con_datos_no_esta_vacio(cuerpo):
    assert _armar(_PRE % cuerpo.replace('"', "&quot;"), "application/json; charset=utf-8").empty is False


@pytest.mark.parametrize("cuerpo", ["{}", "[]", "null", '""', "", "   ", '{"a": '])
def test_json_sin_datos_esta_vacio(cuerpo):
    if cuerpo == '{"a": ':               # truncado: no es JSON; el texto no alcanza para ser contenido
        assert _armar(_PRE % cuerpo.replace('"', "&quot;"), "application/json").empty is True
    else:
        assert _armar(_PRE % cuerpo, "application/json").empty is True


def test_json_con_tipo_vendor_se_reconoce():
    assert _armar(_PRE % "{}", "application/vnd.api+json").empty is True
    assert _armar(_PRE % '{"a":1}', "application/vnd.api+json").empty is False


def test_texto_plano_corto_con_dato_no_esta_vacio():
    assert _armar(_PRE % "OK", "text/plain").empty is False
    assert _armar(_PRE % "42", "text/plain; charset=utf-8").empty is False


@pytest.mark.parametrize("cuerpo", ["", "   ", "---", "\n\n"])
def test_texto_plano_sin_contenido_esta_vacio(cuerpo):
    assert _armar(_PRE % cuerpo, "text/plain").empty is True


def test_html_con_texto_no_esta_vacio_y_sin_texto_si():
    largo = "<html><body><p>Texto editorial con contenido suficiente para una lectura real.</p></body></html>"
    assert _armar(largo, "text/html; charset=utf-8").empty is False
    assert _armar("<html><body><div></div></body></html>", "text/html").empty is True
    assert _armar("<html><body><div></div></body></html>", None).empty is True


class _Pdf:
    def __init__(self, text):
        self.text, self.engine, self.pages = text, "pdf-text", 1


@pytest.mark.parametrize("texto,esperado", [("Contrato de arrendamiento numero 202600000926 vigente", False),
                                            ("", True), ("  \n ", True)])
def test_pdf_empty_segun_su_texto(monkeypatch, tmp_path, texto, esperado):
    monkeypatch.setattr(RD, "pdf_to_text", lambda body, ocr=None: _Pdf(texto))
    r = _pdf_result(FakeTalosR(tmp_path), "https://e.com/a.pdf", "https://e.com/a.pdf", b"%PDF-1.4 x",
                    ("markdown",), False, "http", ctype="application/pdf")
    assert r.empty is esperado
