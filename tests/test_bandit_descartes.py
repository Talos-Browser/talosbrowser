"""Respaldo de los hallazgos de bandit que se DESCARTAN (auditoría 2026-10-17): si el entorno cambia y el descarte deja
de valer, esta prueba falla.

B314 (``talos/sitemap.py``: ``xml.etree.ElementTree.fromstring`` sobre el sitemap del sitio, no confiable): ElementTree
no resuelve entidades externas y el expat que trae Python (>= 2.4.1) corta la expansión exponencial («billion laughs»)
por su tope de amplificación. El sitemap además llega con tope de 50 MB (y el gzip con tope de salida)."""
from __future__ import annotations

import time
import xml.etree.ElementTree as ET

import pytest


def test_b314_billion_laughs_se_corta_rapido():
    ents = '<!ENTITY a0 "lollollollollollollollollollol">' + "".join(
        f'<!ENTITY a{i} "{("&a%d;" % (i - 1)) * 10}">' for i in range(1, 10))
    bomba = f'<?xml version="1.0"?><!DOCTYPE u [{ents}]><urlset><url><loc>&a9;</loc></url></urlset>'.encode()
    t0 = time.monotonic()
    with pytest.raises(ET.ParseError):
        ET.fromstring(bomba)
    assert time.monotonic() - t0 < 2.0


def test_b314_entidad_externa_no_se_resuelve(tmp_path):
    secreto = tmp_path / "secreto.txt"
    secreto.write_text("NO-DEBE-LEERSE", encoding="utf-8")
    xml = (f'<?xml version="1.0"?><!DOCTYPE u [<!ENTITY x SYSTEM "{secreto.as_uri()}">]>'
           f'<urlset><url><loc>&x;</loc></url></urlset>').encode()
    try:
        raiz = ET.fromstring(xml)
    except ET.ParseError:
        return                                            # entidad no definida: lo esperado
    assert "NO-DEBE-LEERSE" not in ET.tostring(raiz, encoding="unicode")
