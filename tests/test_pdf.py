"""Tests de pdf_to_text (F2): routing capa-de-texto (pypdf) → seam ocr (escaneado) → none. La extracción REAL
de pypdf sobre un PDF con capa de texto se verifica EN VIVO (dependencia upstream); aquí se cubre la LÓGICA."""
from talos.pdf import PdfText, pdf_to_text


class FakeOCR:
    def __init__(self, text):
        self.text = text
        self.calls = 0

    def to_text(self, data: bytes) -> str:
        self.calls += 1
        return self.text


def test_empty_data_is_none_engine():
    r = pdf_to_text(b"")
    assert r == PdfText(text="", engine="none", pages=0)


def test_scanned_pdf_uses_ocr_seam():
    # bytes que pypdf NO puede parsear (sin capa de texto) + seam ocr → engine ocr-text
    ocr = FakeOCR("ESTADO: VIGENTE\nCedula 1234567")
    r = pdf_to_text(b"%PDF-1.4 escaneado sin capa de texto", ocr=ocr)
    assert r.engine == "ocr-text" and "VIGENTE" in r.text and ocr.calls == 1


def test_ocr_can_be_plain_callable():
    r = pdf_to_text(b"%PDF- sin texto", ocr=lambda data: "TEXTO OCR")
    assert r.engine == "ocr-text" and r.text == "TEXTO OCR"


def test_no_text_layer_no_ocr_degrades_to_none():
    r = pdf_to_text(b"%PDF-1.4 sin texto ni ocr")          # sin seam ocr → honesto: none, texto vacío (RN-02)
    assert r.engine == "none" and r.text == ""


def test_ocr_failure_degrades_clean():
    def _boom(data):
        raise RuntimeError("OCR se cayó")
    r = pdf_to_text(b"%PDF- sin texto", ocr=_boom)         # el OCR revienta → degrada, no propaga
    assert r.engine == "none" and r.text == ""


def test_ocr_empty_string_is_not_ocr_text():
    r = pdf_to_text(b"%PDF- sin texto", ocr=lambda d: "   ")   # OCR devolvió basura vacía → no cuenta como texto
    assert r.engine == "none"
