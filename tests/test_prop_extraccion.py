"""Hypothesis: propiedades de la extracción, RN-02, regex con plazo y recetas.

Cada propiedad dice en su docstring la garantía y de dónde sale. El perfil «talos» (conftest) es el de la suite;
``TALOS_HYPOTHESIS=hondo`` busca con 3000 ejemplos al azar."""
import os
import re

import pytest

pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st  # noqa: E402


def _N(n):
    """Con el perfil «hondo» manda el perfil (3000 ejemplos); con el de la suite, ``n`` para que el archivo tarde poco."""
    return {} if os.environ.get("TALOS_HYPOTHESIS") == "hondo" else {"max_examples": n}

from talos import _regex  # noqa: E402
from talos.errors import TalosError  # noqa: E402
from talos.ladder import _match_pairs, _norm_label  # noqa: E402
from talos.recipe import Field  # noqa: E402

# ------------------------------------------------------------------------------------------------------------
# 1) _regex.matches: la ruta segura da lo mismo que ``re``
# ------------------------------------------------------------------------------------------------------------
_ATOMOS = st.sampled_from(["a", "b", "1", " ", ".", r"\d", r"\w", r"\s", "[ab]", "[^a]", "^", "$", r"\b", "(?:ab)",
                           "(a|b)", "(a|ab)", "(a|a)", "(a*)", "(?=a)", "(?!b)", r"(a)\1", "(?i:A)"])
_CUANT = st.sampled_from(["", "", "", "*", "+", "?", "{2}", "{1,3}", "*?", "+?", "{0,}"])
_PATRON = st.lists(st.tuples(_ATOMOS, _CUANT), min_size=1, max_size=6).map(lambda xs: "".join(a + q for a, q in xs))
_TEXTO = st.text(alphabet="ab1 \n", max_size=10)


def _con_re(patron, texto):
    try:
        return bool(re.search(patron, texto))
    except re.error:
        return "error"
    except (OverflowError, RecursionError) as e:       # lo que ``re`` mismo lanza
        return type(e).__name__


def _con_matches(patron, texto):
    try:
        return _regex.matches(patron, texto)
    except _regex.UnverifiableMatch:
        return "unverifiable"
    except re.error:
        return "error"
    except (OverflowError, RecursionError) as e:
        return type(e).__name__


@given(_PATRON, _TEXTO)
def test_matches_en_proceso_igual_que_re(patron, texto):
    """``matches`` == ``bool(re.search)`` cuando el costo cabe en el presupuesto (docstring de ``matches``); un
    patrón que no compila da el ``re.error`` de siempre."""
    assert _con_matches(patron, texto) == _con_re(patron, texto)


@given(st.text(alphabet="ab.*+?|()[]^$\\{},0123456789-", max_size=12), _TEXTO)
def test_matches_patrones_crudos_igual_que_re(patron, texto):
    """Lo mismo con patrones arbitrarios (casi todos inválidos): mismo resultado o mismo ``re.error``, sin otra
    excepción del analizador de costo (``_caminos``/``_analisis``)."""
    assert _con_matches(patron, texto) == _con_re(patron, texto)


@given(_PATRON, _TEXTO)
def test_costo_nunca_es_negativo_ni_nan(patron, texto):
    """``_costo`` es una cota: número >= 0, nunca NaN (un NaN haría ``<= PRESUPUESTO`` falso y mandaría todo al
    trabajador, o peor, comparar mal)."""
    try:
        c = _regex._costo(patron, len(texto))
    except re.error:
        return
    assert c == c and c >= 0


@settings(**_N(12))
@given(_PATRON, _TEXTO)
def test_matches_en_trabajador_igual_que_re_o_no_verificable(patron, texto):
    """Por la ruta del trabajador (presupuesto 0) la respuesta es la de ``re`` o ``UnverifiableMatch``; jamás un
    bool distinto (RN-02: ante la duda no hay dato)."""
    previo = _regex.PRESUPUESTO
    _regex.PRESUPUESTO = -1
    try:
        got = _con_matches(patron, texto)
    finally:
        _regex.PRESUPUESTO = previo
    esperado = _con_re(patron, texto)
    assert got in (esperado, "unverifiable") or (esperado == "error" and got == "error")


def test_unverifiable_es_re_error_y_taloserror():
    """``UnverifiableMatch`` es a la vez ``TalosError`` y ``re.error``: quien atrapa ``re.error`` lo trata como «no
    se pudo verificar» (docstring del módulo)."""
    assert issubclass(_regex.UnverifiableMatch, TalosError) and issubclass(_regex.UnverifiableMatch, re.error)


# ------------------------------------------------------------------------------------------------------------
# 3) RN-02 en la extracción por pares clave-valor
# ------------------------------------------------------------------------------------------------------------
_PAL = ["fecha", "de", "estado", "civil", "inicio", "fin", "nombre", "pago", "tipo", "cuenta", "saldo", "total"]
_ETIQ = st.lists(st.sampled_from(_PAL), min_size=1, max_size=4).map(" ".join)
_VAL = st.text(alphabet="XYZ0123456789", min_size=1, max_size=6)


def _campo(etiqueta):
    return Field(name="campo", description=etiqueta)


def _tokens(s):
    return _norm_label(s).split()


def _contiene(sub, full):
    n = len(sub)
    return n > 0 and any(full[i:i + n] == sub for i in range(len(full) - n + 1))


@given(_ETIQ, st.lists(st.tuples(_ETIQ, _VAL), max_size=6))
def test_match_pairs_etiqueta_ausente_es_none(pedida, pares):
    """RN-02: si ninguna clave del documento es la etiqueta pedida (ni la contiene ni está contenida como secuencia de
    tokens), el campo es ``None`` (docstring de ``_match_pairs``: «una etiqueta de 1 sola palabra NUNCA agarra...»)."""
    pt = _tokens(pedida)
    hay = any(_tokens(k) == pt or _contiene(pt, _tokens(k)) or _contiene(_tokens(k), pt) for k, _ in pares)
    got = _match_pairs(pares, _campo(pedida))
    if not hay:
        assert got is None


@given(st.sampled_from(["fecha de", "pago", "cuenta", "saldo", "total", "tipo de"]),
       st.sampled_from(["inicio", "fin"]), _VAL, _VAL)
def test_match_pairs_inicio_no_es_fin(base, a, va, vb):
    """RN-02: «<X> de inicio» nunca se toma por «<X> de fin» ni al revés."""
    b = "fin" if a == "inicio" else "inicio"
    pedida = f"{base} {a}"
    assert _match_pairs([(f"{base} {b}", vb)], _campo(pedida)) is None
    # y con las dos presentes, cada una da la suya
    assert _match_pairs([(f"{base} {a}", va), (f"{base} {b}", vb)], _campo(pedida)) == va


@given(_ETIQ, _VAL, _VAL)
def test_match_pairs_etiqueta_repetida_con_valores_distintos_es_none(etiqueta, v1, v2):
    """RN-02 + ``kv_ambiguous_none``: la misma etiqueta con dos valores distintos no se resuelve a ninguno."""
    if v1 == v2:
        return
    pares = [(etiqueta, v1), (etiqueta, v2)]
    assert _match_pairs(pares, _campo(etiqueta)) is None
    assert _match_pairs(pares, _campo(etiqueta), ambiguous_none=False) == v1


@given(_ETIQ, _VAL)
def test_match_pairs_etiqueta_exacta_se_halla(etiqueta, v):
    """Control: la etiqueta exacta da su valor (la propiedad de «None» no se cumple por no hallar nunca nada)."""
    assert _match_pairs([(etiqueta, v)], _campo(etiqueta)) == v


_COSTOSOS = ["(a|a)*$", r"^(\w+\s?)*$", "(a+)+$", "(a*)*b", "(.*a){6}", r"\d+$", "(a|aa)+c"]


@settings(**_N(10))
@given(st.sampled_from(_COSTOSOS), st.integers(0, 17), st.sampled_from(["a", "a1", "ab "]))
def test_matches_patron_costoso_da_lo_mismo_que_re_o_no_verificable(patron, n, unidad):
    """Patrones de backtracking caro con textos que ``re`` aún resuelve rápido (<= 17 vueltas): la ruta con plazo
    contesta lo mismo que ``re`` o ``UnverifiableMatch``, jamás un bool distinto."""
    texto = (unidad * n)[:n * 2]
    assert _con_matches(patron, texto) in (_con_re(patron, texto), "unverifiable")
