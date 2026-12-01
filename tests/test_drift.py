"""Tests del comparador de DRIFT (determinista, sin LLM): detecta 'selector vivo, dato equivocado'."""
from talos.drift import compare


def test_compare_detecta_dato_equivocado():
    # el selector cacheado trae la FECHA en el campo estado; el extractor independiente trae VIGENTE → drift
    d = compare({"estado": "09/01/1996", "nombre": "Ana"}, {"estado": "VIGENTE", "nombre": "Ana"})
    assert len(d) == 1 and d[0]["field"] == "estado"
    assert d[0]["primary"] == "09/01/1996" and d[0]["shadow"] == "VIGENTE"


def test_compare_ignora_campos_que_varian_por_consulta():
    d = compare({"numero_certificado": "A1", "estado": "VIGENTE"},
                {"numero_certificado": "B2", "estado": "VIGENTE"}, ignore=["numero_certificado"])
    assert d == []                                        # el nº de certificado varía legítimamente


def test_compare_sombra_none_no_es_drift():
    assert compare({"x": "A"}, {"x": None}) == []         # la sombra no llegó a ese peldaño → no es evidencia


def test_compare_primario_none_sombra_valor_si_es_drift():
    d = compare({"x": None}, {"x": "VIGENTE"})            # el selector debió hallarlo y no lo hizo
    assert len(d) == 1 and d[0]["field"] == "x"


def test_compare_normaliza_espacios_y_mayusculas():
    assert compare({"x": " VIGENTE "}, {"x": "vigente"}) == []   # mismo dato, distinto formato → no es drift
    assert compare({"l": ["A", "B"]}, {"l": ["a", " b "]}) == []  # listas normalizadas elemento a elemento
