"""Hypothesis: RN-02 en la huella estructural y lectura HTML → Markdown."""
from collections import Counter

import os

import pytest

pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st  # noqa: E402


def _N(n):
    """Con el perfil «hondo» manda el perfil (3000 ejemplos); con el de la suite, ``n`` para que el archivo tarde poco."""
    return {} if os.environ.get("TALOS_HYPOTHESIS") == "hondo" else {"max_examples": n}

from talos import readable, structfp  # noqa: E402


class _Raiz:
    """Doble de Page: ``evaluate`` devuelve las candidatas dadas."""

    def __init__(self, cands):
        self.cands = cands

    def evaluate(self, js, attr=None):
        return self.cands


_COMUNES = ["fecha", "de", "hora", "tipo", "monto", "cuenta"]
_DISTINTAS = [("inicio", "fin"), ("salida", "llegada"), ("apertura", "cierre"), ("nacimiento", "defuncion"),
              ("vencimiento", "emision"), ("origen", "destino")]


def _fp_y_cand(etiqueta_fp, etiqueta_cand, modo):
    fp = structfp._text_mode({"tag": "td", "txt": etiqueta_fp, "cls": ["v"], "path": ["tr", "table"], "pos": 0.5},
                             modo)
    cand = {"tag": "td", "txt": etiqueta_cand, "cls": ["v"], "path": ["tr", "table"], "pos": 0.5, "vis": True,
            "val": "VALOR-AJENO"}
    return fp, cand


@given(st.lists(st.sampled_from(_COMUNES), min_size=1, max_size=2), st.sampled_from(_DISTINTAS),
       st.booleans(), st.sampled_from(["plain", "hashed"]))
def test_field_pick_no_confunde_etiquetas_que_difieren_en_una_palabra(comunes, par, invertir, modo):
    """RN-02 (``Config.heal_label_strict``, docstring de ``field_pick``): la huella de «<X> de inicio» no toma el valor
    de «<X> de fin» (ni al revés), aunque todo lo demás (clases, ruta, posición) sea idéntico."""
    a, b = (par[1], par[0]) if invertir else par
    fp, cand = _fp_y_cand(" ".join(comunes + [a]), " ".join(comunes + [b]), modo)
    assert structfp.field_pick(_Raiz([cand]), fp, label_strict=True) is None


@given(st.lists(st.sampled_from(_COMUNES), min_size=1, max_size=2), st.sampled_from(_DISTINTAS),
       st.sampled_from(["plain", "hashed"]), st.booleans())
def test_field_pick_toma_la_etiqueta_propia_aunque_haya_una_parecida(comunes, par, modo, primero):
    """Control: con las dos etiquetas presentes, la huella de la primera lee SU valor (no se abstiene siempre)."""
    a, b = par
    fp, propia = _fp_y_cand(" ".join(comunes + [a]), " ".join(comunes + [a]), modo)
    _, ajena = _fp_y_cand(" ".join(comunes + [a]), " ".join(comunes + [b]), modo)
    propia["val"] = "PROPIO"
    got = structfp.field_pick(_Raiz([propia, ajena] if primero else [ajena, propia]), fp, label_strict=True)
    assert got is not None and got["value"] == "PROPIO"


# ---- readable.to_markdown ------------------------------------------------------------------------------------
_TAGS = ["p", "div", "span", "h1", "h2", "ul", "li", "a", "b", "i", "table", "tr", "td", "th", "pre", "code", "br",
         "script", "style", "nav", "main", "article", "section", "img", "blockquote", "form", "title", "head", "body",
         "html", "svg", "template", "iframe", "textarea", "select", "option", "dl", "dt", "dd"]
_PALABRAS = st.text(alphabet="abcdefghijklmnopqrstuvwxyzáéíóúñ0123456789 .,;:-!?\n\t", max_size=40)


def _html():
    hoja = st.one_of(_PALABRAS.map(lambda s: f" {s} "), st.just(""), st.sampled_from(["<", ">", "</", "<!--", "-->", "<![CDATA["]))

    def nodo(hijos):
        tag = st.sampled_from(_TAGS)
        attrs = st.sampled_from(["", ' href="/x/y"', ' href="http://e.com/a b"', ' class="comment"', ' id="main"',
                                 ' src="a.png" alt="zeta"', ' href="javascript:0"', " hidden", ' style="display:none"'])
        return st.builds(lambda t, a, h, cierra: f"<{t}{a}>{''.join(h)}" + (f"</{t}>" if cierra else ""),
                         tag, attrs, st.lists(hijos, max_size=4), st.booleans())

    return st.recursive(hoja, nodo, max_leaves=25)


def _letras(s):
    """Multiconjunto de letras y dígitos (sin mayúsculas): el pegado de palabras que hace markdownify dentro de un
    encabezado anidado («b c» -> «bc») no es inventar, pero un carácter que no estaba en la entrada sí."""
    return Counter(c for c in s.lower() if c.isalnum())


@settings(**_N(60))
@given(_html(), st.booleans(), st.booleans(), st.booleans())
def test_to_markdown_no_lanza_y_no_inventa(html, main_content, links, denoise):
    """``to_markdown`` «degrada LIMPIO, nunca revienta» (docstring) y no inventa: toda palabra de la salida sale del
    HTML de entrada (RN-02 aplicada a la lectura)."""
    doc = readable.to_markdown(html, main_content=main_content, include_links=links, denoise=denoise)
    assert isinstance(doc.markdown, str)
    nuevas = _letras(doc.markdown) - _letras(html)
    assert not nuevas, nuevas


def _encabezados_anidados():
    palabra = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=6)
    interno = st.builds(lambda t, w: f"<h{t}>{w}</h{t}>", st.integers(2, 6), palabra)
    return st.builds(lambda t, a, hijos, z: f"<h{t}>{a} {''.join(hijos)} {z}</h{t}>", st.integers(1, 2), palabra,
                     st.lists(interno, min_size=1, max_size=4), palabra)


@settings(**_N(60))
@given(_encabezados_anidados())
def test_to_markdown_encabezados_anidados_conserva_cada_palabra(html):
    """Dos palabras de hijos distintos de un encabezado no se pegan en una (antes: «## bc»): cada palabra del HTML
    sale como palabra suelta en el Markdown, no solo sus letras."""
    import re
    pytest.importorskip("markdownify")
    sale = set(readable.to_markdown(html, main_content=False).markdown.replace("#", " ").split())
    internas = set(re.findall(r">([a-z]+)</h", html))
    assert internas and internas <= sale, (html, sale)


@settings(**_N(40))
@given(st.text(max_size=300))
def test_to_markdown_texto_cualquiera_no_lanza(texto):
    """Cualquier cadena (no solo HTML bien formado) se convierte sin excepción."""
    readable.to_markdown(texto, main_content=False)
    readable.to_markdown(texto)
    readable.harvest_links(texto, "http://127.0.0.1/")
    readable.page_metadata(texto)
