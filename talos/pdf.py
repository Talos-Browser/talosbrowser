"""PDF → texto: self-hosted, PII local, **sin fitz (AGPL)**.

Dos capas en orden: (1) capa de TEXTO con **pypdf (BSD-3)** — PDFs nativos/born-digital; (2) el seam ``ocr``
(``to_text(bytes)->str`` o callable ``ocr(bytes)->str``, EL MISMO que la escalera, ``ladder.ocr_extract``) para
PDFs ESCANEADOS (imagen). ``read()`` lo usa para el formato ``markdown`` de un PDF: el markdown ES el texto
extraído (``engine`` 'pdf-text' u 'ocr-text' — HONESTO, sin estructura inventada). Nunca miente: sin texto ni
OCR → ``engine='none'`` con ``text=''`` (RN-02). CERO deps GPL/AGPL.

Por qué importa (Firecrawl): Firecrawl OCR-ea el PDF en SU nube → para antecedentes/documentos gov con PII eso
es el descalificador. Aquí el OCR corre LOCAL (LegereOCR del consumidor vía el seam) — nada sale de la máquina.
"""
from __future__ import annotations


import logging
import io
from dataclasses import dataclass

_MIN_TEXT_CHARS = 20     # menos que esto en la capa de texto → probablemente escaneado → intentar OCR


@dataclass
class PdfText:
    text: str
    engine: str          # 'pdf-text' | 'ocr-text' | 'none'
    pages: int = 0


def _pypdf_text(data: bytes):
    """(texto, nº_páginas) por la capa de texto (pypdf). ('', 0) si falta pypdf o el PDF no tiene capa de texto."""
    try:
        from pypdf import PdfReader
    except Exception:  # noqa: BLE001 — sin el extra [pdf] → deja que el OCR (si hay) resuelva
        return "", 0
    try:
        reader = PdfReader(io.BytesIO(data))
        parts = []
        for pg in reader.pages:
            try:
                parts.append(pg.extract_text() or "")
            except Exception:  # noqa: BLE001 — una página ilegible no tumba las demás
                parts.append("")
        return "\n\n".join(parts).strip(), len(reader.pages)
    except Exception:  # noqa: BLE001 — PDF corrupto/cifrado → capa de texto vacía
        return "", 0


def _ocr_text(ocr, data: bytes) -> str:
    to_text = ocr.to_text if hasattr(ocr, "to_text") else ocr      # mismo contrato que ladder.ocr_extract
    t = to_text(data)
    return t if isinstance(t, str) else ""


def pdf_to_text(data: bytes, *, ocr=None, min_text_chars: int = _MIN_TEXT_CHARS) -> PdfText:
    """Bytes de un PDF → :class:`PdfText`. Capa de texto (pypdf) primero; si trae poco/nada y hay seam ``ocr``,
    OCR (PDF escaneado). Degrada LIMPIO a ``engine='none'`` con ``text=''`` (RN-02: no inventa estructura)."""
    if not data:
        return PdfText(text="", engine="none")
    text, pages = _pypdf_text(data)
    if text and len(text) >= min_text_chars:
        return PdfText(text=text, engine="pdf-text", pages=pages)
    if ocr is not None:                                            # capa de texto pobre → PDF escaneado → OCR local
        try:
            otext = _ocr_text(ocr, data)
            if otext and otext.strip():
                return PdfText(text=otext.strip(), engine="ocr-text", pages=pages)
        except Exception as _exc:  # noqa: BLE001 — el OCR falló → degradar a lo que diera la capa de texto
            logging.getLogger("talos.pdf").debug("el OCR del PDF falló; se devuelve la capa de texto (%s)", type(_exc).__name__)
            pass
    return PdfText(text=text, engine=("pdf-text" if text else "none"), pages=pages)
