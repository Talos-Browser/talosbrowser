"""Cobertura de ``talos.pdf`` con un ``pypdf`` doble (no depende del extra ni de un PDF real)."""
from __future__ import annotations

import sys
import types

from talos.pdf import _ocr_text, _pypdf_text, pdf_to_text


def _instalar_pypdf(monkeypatch, paginas=None, falla_lectura=False):
    class _Pag:
        def __init__(self, t):
            self.t = t

        def extract_text(self):
            if isinstance(self.t, Exception):
                raise self.t
            return self.t

    class _Reader:
        def __init__(self, stream):
            if falla_lectura:
                raise ValueError("pdf corrupto")
            self.pages = [_Pag(t) for t in (paginas or [])]

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=_Reader))


def test_sin_pypdf_la_capa_de_texto_es_vacia(monkeypatch):
    monkeypatch.setitem(sys.modules, "pypdf", None)               # import -> ImportError
    assert _pypdf_text(b"%PDF") == ("", 0)
    assert pdf_to_text(b"%PDF-1.4 x").engine == "none"


def test_pdf_corrupto_da_capa_vacia(monkeypatch):
    _instalar_pypdf(monkeypatch, falla_lectura=True)
    assert _pypdf_text(b"%PDF") == ("", 0)


def test_texto_nativo_se_une_por_paginas_y_una_pagina_ilegible_no_tumba_las_demas(monkeypatch):
    _instalar_pypdf(monkeypatch, [" Primera pagina con bastante texto ", RuntimeError("ilegible"), None,
                                  "Cuarta pagina tambien"])
    texto, n = _pypdf_text(b"%PDF")
    assert n == 4
    assert texto == "Primera pagina con bastante texto \n\n\n\n\n\nCuarta pagina tambien"
    r = pdf_to_text(b"%PDF")
    assert (r.engine, r.pages) == ("pdf-text", 4) and "Cuarta" in r.text


def test_texto_nativo_suficiente_no_invoca_el_ocr(monkeypatch):
    _instalar_pypdf(monkeypatch, ["a" * 30])
    llamadas = []
    r = pdf_to_text(b"%PDF", ocr=lambda d: llamadas.append(1) or "OCR")
    assert r.engine == "pdf-text" and llamadas == []


def test_texto_corto_pasa_al_ocr_y_conserva_el_numero_de_paginas(monkeypatch):
    _instalar_pypdf(monkeypatch, ["poco"])
    r = pdf_to_text(b"%PDF", ocr=lambda d: "  TEXTO ESCANEADO  ")
    assert (r.engine, r.text, r.pages) == ("ocr-text", "TEXTO ESCANEADO", 1)


def test_texto_corto_sin_ocr_o_con_ocr_fallido_se_devuelve_la_capa_de_texto(monkeypatch):
    _instalar_pypdf(monkeypatch, ["poco"])
    r = pdf_to_text(b"%PDF")
    assert (r.engine, r.text) == ("pdf-text", "poco")

    def _boom(d):
        raise RuntimeError("ocr roto")

    r = pdf_to_text(b"%PDF", ocr=_boom)
    assert (r.engine, r.text) == ("pdf-text", "poco")            # degrada a lo que dio la capa de texto
    r = pdf_to_text(b"%PDF", ocr=lambda d: "")
    assert r.engine == "pdf-text"


def test_min_text_chars_configurable(monkeypatch):
    _instalar_pypdf(monkeypatch, ["poco"])
    assert pdf_to_text(b"%PDF", min_text_chars=4).engine == "pdf-text"
    assert pdf_to_text(b"%PDF", ocr=lambda d: "OCR", min_text_chars=5).engine == "ocr-text"


def test_ocr_text_acepta_objeto_o_callable_y_ignora_no_str():
    class _O:
        def to_text(self, d):
            return "obj"

    assert _ocr_text(_O(), b"") == "obj"
    assert _ocr_text(lambda d: "fn", b"") == "fn"
    assert _ocr_text(lambda d: 123, b"") == ""                   # RN-02: algo que no es texto no se usa
    assert _ocr_text(lambda d: None, b"") == ""
