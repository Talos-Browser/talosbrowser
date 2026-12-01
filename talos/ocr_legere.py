"""Adaptador OPCIONAL de LegereOCR (paquete ``legereocr``) al seam ``ocr`` de Talos.

Talos es OCR-AGNÓSTICO: el seam ``ocr=`` acepta cualquier ``to_text(bytes)->str`` (o callable). Este adaptador
es la opción "baterías incluidas" con **LegereOCR** — motor OCR ONNX (PP-OCRv5), de propósito GENERAL/domain-free
(mismo autor) — exactamente como ``[vision]=openai`` o ``[detector]=onnxruntime``: un extra OPCIONAL que NO
contamina el núcleo domain-free. Se instala aparte, desde su repositorio (``pip install "git+https://github.com/legere-ocr-full/legereocr"``): no es un extra
de Talos. Degrada LIMPIO si ``legereocr`` no está (ImportError → el caller cae a lo que diera la capa de texto).

Los PESOS ONNX los gestiona ``legereocr`` (no Talos). El perfil por defecto es el del propio motor; el consumidor
puede fijar ``perfil=``/``modelos_dir=``.

Uso::

    from talos import Talos
    from talos.ocr_legere import LegereOcr
    talos = Talos(ocr=LegereOcr())            # el seam: read()/pdf usan Legere para PDFs escaneados
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Optional, Union


def _suffix_for(data: bytes) -> str:
    """Extensión del temporal según el magic (Legere ``analizar`` recibe una RUTA)."""
    if data[:5] == b"%PDF-":
        return ".pdf"
    if data[:8].startswith(b"\x89PNG"):
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    return ".pdf"                                          # por defecto PDF (el caso de pdf_to_text)


class LegereOcr:
    """Seam ``ocr`` respaldado por LegereOCR. ``to_text(bytes)->str`` OCR-ea un PDF (o imagen) a texto.

    Carga PEREZOSA + cache de la instancia ``Legere`` (el import + los modelos ONNX son pesados). El motor es
    thread-safe (sesiones ORT read-only tras init). ``markdown=True`` devuelve el markdown de Legere (tablas/
    estructura) en vez de texto plano — por defecto texto plano (honesto: sin estructura inventada, A1)."""

    def __init__(self, *, perfil: Optional[str] = None, modelos_dir: Optional[Union[str, Path]] = None,
                 markdown: bool = False) -> None:
        self._perfil = perfil
        self._modelos_dir = modelos_dir
        self._markdown = markdown
        self._legere = None

    def _engine(self):
        if self._legere is None:
            from legereocr import Legere                   # ImportError si falta el extra → el caller degrada
            kw = {}
            if self._perfil is not None:
                kw["perfil"] = self._perfil
            if self._modelos_dir is not None:
                kw["modelos_dir"] = self._modelos_dir
            self._legere = Legere(**kw)
        return self._legere

    def to_text(self, data: bytes) -> str:
        """Bytes (PDF/imagen) → texto por OCR LOCAL. '' si no hay datos o el motor no devolvió páginas (RN-02:
        vacío honesto, nunca inventa). El PDF se escribe a un temporal (Legere ``analizar`` toma una ruta)."""
        if not data:
            return ""
        legere = self._engine()
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(suffix=_suffix_for(data))
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            doc = legere.analizar(tmp, tablas=self._markdown)
            paginas = getattr(doc, "paginas", None) or []
            if not paginas:
                return ""
            if self._markdown:
                from legereocr.salidas.markdown import markdown as _md
                return (_md(doc) or "").strip()
            from legereocr.api import _texto_pagina
            return "\n\n".join((_texto_pagina(p) or "").strip() for p in paginas).strip()
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    __call__ = to_text                                     # el seam acepta objeto.to_text O callable → ambos sirven


def default_ocr(**kw) -> Optional["LegereOcr"]:
    """``LegereOcr(**kw)`` si ``legereocr`` está instalado, si no ``None`` (el consumidor decide). No construye el
    motor todavía (perezoso): solo comprueba que el paquete se puede importar."""
    try:
        import importlib.util
        if importlib.util.find_spec("legereocr") is None:
            return None
    except Exception:  # noqa: BLE001
        return None
    return LegereOcr(**kw)
