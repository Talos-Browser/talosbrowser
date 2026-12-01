"""Tests del adaptador LegereOCR (seam ocr). Se inyecta un `legereocr` FALSO en sys.modules → verifica la LÓGICA
del adaptador (temporal, llamada a analizar, unión de páginas, limpieza, degradación). El motor REAL (modelos
ONNX) se verifica en el consumidor, que los tiene."""
import os
import sys
import types

import pytest

from talos.ocr_legere import LegereOcr, default_ocr, _suffix_for


def _install_fake_legere(monkeypatch, page_text="ANTECEDENTES: NINGUNO", pages=2):
    seen = {}

    class _Pagina:
        pass

    class _Doc:
        def __init__(self):
            self.paginas = [_Pagina() for _ in range(pages)]

    class _Legere:
        def __init__(self, **kw):
            seen["init_kw"] = kw

        def analizar(self, ruta, paginas=None, tablas=False):
            seen["ruta"] = ruta
            seen["existe_al_analizar"] = os.path.exists(ruta)   # el temporal existe DURANTE analizar
            seen["tablas"] = tablas
            return _Doc()

    leg = types.ModuleType("legereocr")
    leg.Legere = _Legere
    api = types.ModuleType("legereocr.api")
    api._texto_pagina = lambda p: page_text
    salidas = types.ModuleType("legereocr.salidas")
    md = types.ModuleType("legereocr.salidas.markdown")
    md.markdown = lambda doc: "# TABLA\n" + page_text
    for name, mod in [("legereocr", leg), ("legereocr.api", api),
                      ("legereocr.salidas", salidas), ("legereocr.salidas.markdown", md)]:
        monkeypatch.setitem(sys.modules, name, mod)
    return seen


def test_to_text_joins_pages_and_cleans_tmp(monkeypatch):
    seen = _install_fake_legere(monkeypatch, page_text="VIGENTE", pages=2)
    ocr = LegereOcr()
    txt = ocr.to_text(b"%PDF-1.4 escaneado")
    assert txt == "VIGENTE\n\nVIGENTE"                      # 2 páginas unidas
    assert seen["existe_al_analizar"] is True and seen["tablas"] is False
    assert not os.path.exists(seen["ruta"])                 # temporal BORRADO al salir (no deja basura)
    assert seen["ruta"].endswith(".pdf")


def test_markdown_mode(monkeypatch):
    _install_fake_legere(monkeypatch, page_text="X")
    assert LegereOcr(markdown=True).to_text(b"%PDF- x").startswith("# TABLA")


def test_callable_seam(monkeypatch):
    _install_fake_legere(monkeypatch, page_text="Y", pages=1)
    ocr = LegereOcr()
    assert ocr(b"%PDF- x") == "Y"                           # usable como callable (seam acepta .to_text O callable)


def test_perfil_and_modelos_passed(monkeypatch):
    seen = _install_fake_legere(monkeypatch)
    LegereOcr(perfil="maximo", modelos_dir="/m").to_text(b"%PDF- x")
    assert seen["init_kw"] == {"perfil": "maximo", "modelos_dir": "/m"}


def test_empty_bytes_returns_empty(monkeypatch):
    _install_fake_legere(monkeypatch)
    assert LegereOcr().to_text(b"") == ""


def test_no_pages_returns_empty(monkeypatch):
    _install_fake_legere(monkeypatch, pages=0)
    assert LegereOcr().to_text(b"%PDF- x") == ""            # motor sin páginas → vacío honesto (RN-02)


def test_default_ocr_none_when_legereocr_absent(monkeypatch):
    # asegurar que legereocr NO esté importable → default_ocr None (degradación limpia)
    monkeypatch.setitem(sys.modules, "legereocr", None)     # fuerza ImportError en find_spec
    import importlib
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None if name == "legereocr" else True)
    assert default_ocr() is None


def test_default_ocr_instance_when_present(monkeypatch):
    _install_fake_legere(monkeypatch)
    import importlib
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    assert isinstance(default_ocr(perfil="auto"), LegereOcr)


def test_suffix_detection():
    assert _suffix_for(b"%PDF-1.4") == ".pdf"
    assert _suffix_for(b"\x89PNG\r\n\x1a\n") == ".png"
    assert _suffix_for(b"\xff\xd8\xff\xe0") == ".jpg"
