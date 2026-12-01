"""Revisión sin sesgo de los arreglos de seguridad y egreso.

1. ``secret_params`` en el formulario de una página windows-1252 cuando el secreto tiene un carácter que ese juego no
   representa. Antes se tapaba ``%F1`` (la ``ñ`` en cp1252) pero, si el valor traía además un carácter fuera de cp1252,
   no generaba ninguna variante legada. Chromium no lo omite: lo manda como referencia numérica de HTML
   (WHATWG, modo de error «html»). Medido con Playwright 1.61 y una página ``iso-8859-1`` con el valor
   ``contraseñaő€``: urlencoded ``clave=contrase%F1a%26%23337%3B%80`` y multipart ``contrase\\xf1a&#337;\\x80``. El
   secreto llegaba en claro al WARC de la petición y al diagnóstico.

2. Descarga con un nombre que el servidor eligió con la forma de los temporales. Se le pone ``_`` delante a
   ``.talos-dl-*.part`` para que el barrido de huérfanos no lo borre, pero comparaba en minúsculas exactas y el
   barrido (``Path.glob``) no distingue mayúsculas en Windows: ``.TALOS-DL-x.PART`` se publicaba tal cual y una hora
   después el barrido lo borraba como si fuera un temporal.
"""
from __future__ import annotations

import os
import time

import pytest

from talos import download as D
from talos import secretos
from talos.config import Config

_VALOR = "contraseñaő€"          # ñ y € están en cp1252; ő no
_URLENC = b"clave=contrase%F1a%26%23337%3B%80"  # lo que mandó Chromium (medido)
_MULTI = b'name="clave"\r\n\r\ncontrase\xf1a&#337;\x80\r\n'


def _sec(valor: str):
    return secretos.de_config(Config(secret_params=("clave",)), {"clave": valor})


def test_secreto_con_caracter_fuera_de_cp1252_tapado_en_formulario_urlencoded():
    sec = _sec(_VALOR)
    assert b"contrase" not in secretos.tapar(_URLENC, sec)
    assert "contrase" not in secretos.tapar(_URLENC.decode("ascii"), sec)
    assert "contrase" not in secretos.tapar("POST /x?" + _URLENC.decode("ascii"), sec)


def test_secreto_con_caracter_fuera_de_cp1252_tapado_en_multipart():
    assert b"contrase" not in secretos.tapar(_MULTI, _sec(_VALOR))


def test_secreto_sin_caracteres_fuera_de_cp1252_sigue_igual():
    # El caso que ya se cubría (todo representable en cp1252) sigue tapado.
    sec = _sec("contraseña")
    assert b"contrase" not in secretos.tapar(b"clave=contrase%F1a", sec)
    assert b"contrase" not in secretos.tapar(b'name="clave"\r\n\r\ncontrase\xf1a\r\n', sec)
    assert b"contrase" not in secretos.tapar(b"clave=contrase%C3%B1a", sec)


def test_secreto_ascii_no_gana_variantes_legadas():
    # Un valor ASCII se codifica igual en cp1252 y en UTF-8: ninguna variante nueva, nada tapado de más.
    sec = _sec("abcdef")
    assert all(s.isascii() for s in sec)
    assert secretos.tapar(b"otra=contrase%26%23337%3B", sec) == b"otra=contrase%26%23337%3B"


def test_secreto_sin_ningun_caracter_de_cp1252_tambien_se_tapa():
    # Todo fuera de cp1252 (cirílico): Chromium manda solo referencias numéricas.
    valor = "пароль"
    sec = _sec(valor)
    enviado = "clave=" + "".join(f"%26%23{ord(c)}%3B" for c in valor)
    assert "%26%23" not in secretos.tapar(enviado, sec)
    assert b"&#" not in secretos.tapar(("".join(f"&#{ord(c)};" for c in valor)).encode("ascii"), sec)


# ---- 2. nombre de descarga con la forma de los temporales --------------------------------------------------------
def _publicado_tras_barrido(tmp_path, cd: str):
    nombre = D.choose_filename(cd, "http://127.0.0.1/x", "application/pdf")
    origen = tmp_path / "origen.bin"
    origen.write_bytes(b"%PDF-1.4 dato\n%%EOF\n")
    p = D._publicar(origen, tmp_path, nombre, False)
    viejo = time.time() - 3 * 3600                  # más que _PARTE_HUERFANA_S
    os.utime(p, (viejo, viejo))
    D._BARRIDOS.pop(os.path.abspath(str(tmp_path)), None)
    D._barrer_partes(tmp_path)
    return p


@pytest.mark.parametrize("cd", ['attachment; filename=".TALOS-DL-abc.PART"',
                                'attachment; filename=".Talos-Dl-informe.Part"',
                                'attachment; filename=".talos-dl-abc.part"'])
def test_descarga_con_nombre_de_temporal_no_la_borra_el_barrido(tmp_path, cd):
    p = _publicado_tras_barrido(tmp_path, cd)
    assert p.exists(), f"{p.name} lo borró el barrido de temporales"
    assert p.read_bytes().startswith(b"%PDF")


def test_barrido_sigue_borrando_los_temporales_huerfanos(tmp_path):
    huerfano = tmp_path / ".talos-dl-k3j2.part"
    huerfano.write_bytes(b"a medias")
    viejo = time.time() - 3 * 3600
    os.utime(huerfano, (viejo, viejo))
    normal = _publicado_tras_barrido(tmp_path, 'attachment; filename="informe.pdf"')
    assert not huerfano.exists()
    assert normal.name == "informe.pdf" and normal.exists()
