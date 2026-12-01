"""Nombre de archivo: escapes %XX del servidor y recorte sin partir caracteres."""
import re
import unicodedata

from talos.download import choose_filename, sanitize_filename

_ROTO = re.compile(r"%(?![0-9A-Fa-f]{2})")


def test_decodifica_escapes_utf8_antes_de_recortar():
    n = choose_filename('attachment; filename="' + "x" * 144 + '%C3%B1.pdf"', "http://h/a")
    assert n == "x" * 144 + "ñ.pdf"
    assert len(n) <= 150


def test_decodifica_escapes_en_minuscula():
    assert choose_filename('attachment; filename="liquidaci%c3%b3n.pdf"', "http://h/a") == "liquidación.pdf"


def test_escape_que_no_es_utf8_queda_tal_cual_sin_partirse():
    n = choose_filename('attachment; filename="' + "x" * 147 + '%FF%FE.pdf"', "http://h/a")
    assert len(n) <= 150 and n.endswith(".pdf") and not _ROTO.search(n)


def test_recorte_no_deja_escape_partido():
    for relleno in range(140, 150):
        n = sanitize_filename("x" * relleno + "%FF%FE%FD.pdf")
        assert not _ROTO.search(n), n
        assert n.endswith(".pdf")


def test_nombre_de_url_no_se_decodifica_dos_veces():
    assert choose_filename(None, "http://h/a%2520b.pdf") == "a%20b.pdf"


def test_recorte_no_separa_marca_combinante():
    # «q» + acento combinante no tiene forma compuesta: el corte (146) cae entre las dos
    n = sanitize_filename("x" * 145 + "q́.pdf")
    assert n == "x" * 145 + ".pdf"


def test_recorte_no_deja_sustituto_suelto():
    n = sanitize_filename("x" * 147 + "😀😀.pdf")   # pares sustitutos sueltos (str de Python)
    assert not (0xD800 <= ord(n[-5]) <= 0xDBFF)


def test_corte_dentro_de_varias_marcas_combinantes_quita_el_grupo_entero():
    from talos.download import _cortar_seguro
    s = "a" + "e\u0301\u0323" + "b"           # «e» con dos marcas combinantes
    assert _cortar_seguro(s, 3) == "a"           # el corte cae entre las dos marcas: se va el grupo entero
    assert _cortar_seguro(s, 2) == "a"           # entre la base y su primera marca: igual
    assert _cortar_seguro(s, 4) == s[:4]         # después del grupo: intacto
