"""Enmascarado de secretos DECLARADOS (``Config.secret_params``, opt-in).

Quien llama nombra los parámetros de la receta que son secretos (p. ej. ``("password",)``); sus valores se reemplazan
por :data:`TAPADO` en lo que Talos devuelve o guarda como diagnóstico: ``RunResult.meta`` (el rastro de lo tecleado,
``meta['submitted']``), ``RunResult.error`` y los WARC de la vía del navegador y de la vía HTTP (URL, cabeceras y
cuerpo de la petición). ``RunResult.data`` y la evidencia de la página (HTML, captura) no se tocan: son el dato.

Se tapa el valor tal cual, sus formas codificadas en URL (``quote``/``quote_plus``, el formulario de Chromium y
``encodeURIComponent``) y su forma escapada dentro de un JSON; si no es ASCII, también el formulario de una página
windows-1252/latin-1 (``%F1``) y, en bytes, su forma cruda en ese juego (un multipart); lo que ese juego no tiene, como
lo manda Chromium: referencia numérica de HTML (``&#337;``). Otros juegos (Shift_JIS…) no se cubren. Un valor de menos de
:data:`MIN_LARGO` caracteres no se tapa: reemplazarlo en todo el texto destruiría el diagnóstico sin proteger nada.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, List, Optional
from urllib.parse import quote, quote_plus

TAPADO = "[censurado por Talos]"
MIN_LARGO = 4


def de_config(config: Any, params: Optional[dict]) -> List[str]:
    """Variantes de los valores de ``config.secret_params`` presentes en ``params``, de la más larga a la más corta
    (así una variante no deja a medias a otra). ``[]`` si no se declaró ninguno."""
    nombres = tuple(getattr(config, "secret_params", ()) or ())
    if not nombres or not params:
        return []
    out = set()
    for n in nombres:
        v = params.get(n)
        if v is None or len(str(v)) < MIN_LARGO:
            continue
        v = str(v)
        out.update({v, quote(v, safe=""), quote_plus(v),
                    # Chromium (<form>, URLSearchParams: WHATWG x-www-form-urlencoded) deja '*' y codifica '~'
                    quote_plus(v, safe="*").replace("~", "%7E"),
                    quote(v, safe="!'()*"),                    # encodeURIComponent de JS: deja !'()*~
                    json.dumps(v)[1:-1], json.dumps(v, ensure_ascii=False)[1:-1]})   # dentro de un JSON
        if not v.isascii():      # página windows-1252/latin-1: Chromium codifica el formulario en ese juego (%F1), y
            # lo que el juego no tiene va como referencia numérica de HTML (ő → &#337; → %26%23337%3B; medido con 1.61)
            out.update({quote(v, safe="", encoding=_LEGADO, errors=_NCR), quote_plus(v, encoding=_LEGADO, errors=_NCR),
                        quote_plus(v, safe="*", encoding=_LEGADO, errors=_NCR).replace("~", "%7E")})
    return sorted(out, key=len, reverse=True)


_LEGADO = "cp1252"           # lo que WHATWG usa para la etiqueta «iso-8859-1»/«latin1» (medido: Chromium manda %F1)
_NCR = "xmlcharrefreplace"   # el modo de error «html» de WHATWG: un carácter fuera del juego sale como &#N;


_URL_CON_QUERY = re.compile(r"""(https?://[^\s?#'"<>]+)\?[^\s#'"<>]*""")


def sin_query(texto: str) -> str:
    """``texto`` con la query de cada URL http(s) reemplazada por ``[query censurada]``: un token en la query
    (``?token=…``) no viaja en un MENSAJE de error (la URL completa sigue en el resultado, que es el dato)."""
    return _URL_CON_QUERY.sub(r"\1?[query censurada]", texto) if isinstance(texto, str) else texto


def tapar(obj: Any, secretos: Iterable[str]) -> Any:
    """Copia de ``obj`` (str/bytes y dict/list/tuple anidados) con cada secreto reemplazado por :data:`TAPADO`."""
    secretos = list(secretos)
    if not secretos:
        return obj
    if isinstance(obj, str):
        for s in secretos:
            obj = obj.replace(s, TAPADO)
        return obj
    if isinstance(obj, (bytes, bytearray)):
        b = bytes(obj)
        for s in secretos:
            b = b.replace(s.encode("utf-8"), TAPADO.encode("ascii"))
            if not s.isascii():          # el byte crudo de un multipart desde una página windows-1252 (&#N; si no está)
                b = b.replace(s.encode(_LEGADO, errors=_NCR), TAPADO.encode("ascii"))
        return b
    if isinstance(obj, dict):
        return {k: tapar(v, secretos) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(tapar(v, secretos) for v in obj)
    return obj
