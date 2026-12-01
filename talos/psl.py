"""Lista pública de sufijos (Public Suffix List de Mozilla, MPL-2.0): sufijo público y dominio registrable de un host.

Es la misma lista que Chromium usa para las cookies y para su «sitio». Trae los sufijos ICANN y los PRIVADOS
(``github.io``, ``blogspot.com``, ``herokuapp.com``), las reglas con comodín (``*.ck``) y sus excepciones
(``!www.ck``), que la heurística de :func:`talos.hostgate.heuristic_registrable_domain` no ve.

El archivo ``talos/data/public_suffix_list.dat`` va SIN modificar (ver ``NOTICE``). Se carga una vez por proceso, la
primera vez que se consulta, y queda como tres conjuntos de cadenas (reglas normales, comodines y excepciones).
Algoritmo de https://github.com/publicsuffix/list/wiki/Format : gana la regla más larga, una excepción gana a todas, y
si ninguna casa rige la regla implícita ``*`` (el sufijo es la última etiqueta). Se compara en A-label (punycode); un
host en U-label se acepta y se devuelve en U-label.

Si el archivo falta o no se puede leer, se usa la heurística de antes (con un aviso en el log, una sola vez); ninguna
función lanza por eso.
"""
from __future__ import annotations

import ipaddress
import logging
import threading
from pathlib import Path
from typing import FrozenSet, Optional, Tuple

_log = logging.getLogger("talos.psl")

_RUTA = Path(__file__).resolve().parent / "data" / "public_suffix_list.dat"
_candado = threading.Lock()
_reglas: Optional[Tuple[FrozenSet[str], FrozenSet[str], FrozenSet[str]]] = None
_fallo = False
_avisado = False


def _a_label(s: str) -> str:
    """Una cadena en A-label (punycode, por etiqueta); lo que no se puede convertir se deja como está."""
    if s.isascii():
        return s
    out = []
    for et in s.split("."):
        try:
            out.append(et.encode("idna").decode("ascii") if et else et)
        except UnicodeError:
            out.append(et)
    return ".".join(out)


def _a_u_label(s: str) -> str:
    if "xn--" not in s:
        return s
    out = []
    for et in s.split("."):
        try:
            out.append(et.encode("ascii").decode("idna") if et.startswith("xn--") else et)
        except UnicodeError:
            out.append(et)
    return ".".join(out)


def _leer(ruta: Path) -> Tuple[FrozenSet[str], FrozenSet[str], FrozenSet[str]]:
    normales, comodines, excepciones = set(), set(), set()
    with open(ruta, "r", encoding="utf-8") as f:
        for linea in f:
            linea = linea.strip()
            if not linea or linea.startswith("//"):
                continue
            regla = linea.split()[0].lower()
            if regla.startswith("!"):
                excepciones.add(_a_label(regla[1:]))
            elif regla.startswith("*."):
                comodines.add(_a_label(regla[2:]))
            else:
                normales.add(_a_label(regla))
    if not normales:
        raise ValueError("la lista de sufijos está vacía")
    return frozenset(normales), frozenset(comodines), frozenset(excepciones)


def _cargadas() -> Optional[Tuple[FrozenSet[str], FrozenSet[str], FrozenSet[str]]]:
    """Las reglas, cargadas perezosamente (una vez por proceso); ``None`` si no se pudo leer el archivo."""
    global _reglas, _fallo, _avisado
    if _reglas is not None or _fallo:
        return _reglas
    with _candado:
        if _reglas is not None or _fallo:
            return _reglas
        try:
            _reglas = _leer(_RUTA)
        except (OSError, ValueError, UnicodeError) as e:
            _fallo = True
            if not _avisado:
                _avisado = True
                _log.warning("no se pudo leer la lista pública de sufijos (%s: %s); se usa la heurística",
                             type(e).__name__, e)
    return _reglas


def _recargar() -> None:
    """Olvida lo cargado (para las pruebas)."""
    global _reglas, _fallo, _avisado
    with _candado:
        _reglas, _fallo, _avisado = None, False, False


def _normalizar(host: str) -> Tuple[str, bool]:
    """(host en minúsculas y A-label sin el punto final, ¿venía en U-label?). ``""`` si no es un nombre válido."""
    h = str(host or "").strip().lower()
    if h.endswith("."):
        h = h[:-1]
    if not h or h.startswith(".") or ".." in h:
        return "", False
    u = not h.isascii()
    return (_a_label(h) if u else h), u


def _es_ip(h: str) -> bool:
    try:
        ipaddress.ip_address(h.strip("[]"))
        return True
    except ValueError:
        return False


def _n_etiquetas_sufijo(etiquetas: list, reglas: Tuple[FrozenSet[str], FrozenSet[str], FrozenSet[str]]) -> int:
    """Cuántas etiquetas finales forman el sufijo público de ``etiquetas`` (al menos 1: regla implícita ``*``)."""
    normales, comodines, excepciones = reglas
    n = len(etiquetas)
    mejor = 1
    for k in range(1, n + 1):
        cola = ".".join(etiquetas[n - k:])
        if cola in excepciones:
            return k - 1  # la excepción quita su etiqueta de más a la izquierda
        if cola in normales:
            mejor = max(mejor, k)
        # «*.x» casa con k etiquetas si las k-1 finales son «x»
        if k >= 2 and ".".join(etiquetas[n - k + 1:]) in comodines:
            mejor = max(mejor, k)
    return mejor


def _heuristica(host: str) -> str:
    from .hostgate import heuristic_registrable_domain
    return heuristic_registrable_domain(host)


def public_suffix(host: str) -> str:
    """Sufijo público de ``host`` (``a.b.github.io`` → ``github.io``; ``www.ck`` → ``ck``). ``""`` si el host es una
    IP o no es un nombre válido. Un host de una sola etiqueta (``localhost``, ``intranet``) es su propio sufijo."""
    h, u = _normalizar(host)
    if not h or _es_ip(h):
        return ""
    reglas = _cargadas()
    if reglas is None:
        if is_public_suffix(h):
            r = h
        else:
            r = ".".join(_heuristica(h).split(".")[1:]) or h
    else:
        et = h.split(".")
        r = ".".join(et[len(et) - _n_etiquetas_sufijo(et, reglas):])
    return _a_u_label(r) if u else r


def registrable_domain(host: str) -> str:
    """Dominio registrable de ``host``: el sufijo público más una etiqueta (``a.b.github.io`` → ``b.github.io``;
    ``x.example.com`` → ``example.com``). ``""`` si ``host`` ES un sufijo público (``github.io``, ``com``) o no es un
    nombre válido. Una IP o ``localhost`` se devuelven tal cual."""
    h, u = _normalizar(host)
    if not h:
        return ""
    if _es_ip(h) or h == "localhost":
        return h
    reglas = _cargadas()
    if reglas is None:
        if is_public_suffix(h):
            return ""
        r = _heuristica(h)
        return _a_u_label(r) if u else r
    et = h.split(".")
    n = _n_etiquetas_sufijo(et, reglas)
    if n >= len(et):
        return ""
    r = ".".join(et[len(et) - n - 1:])
    return _a_u_label(r) if u else r


def is_public_suffix(domain: str) -> bool:
    """¿``domain`` es exactamente un sufijo público (``com``, ``co.uk``, ``github.io``)? Una IP no lo es."""
    h, _ = _normalizar(domain)
    if not h or _es_ip(h):
        return False
    reglas = _cargadas()
    if reglas is None:
        return _heuristica("x." + h) == "x." + h
    et = h.split(".")
    return _n_etiquetas_sufijo(et, reglas) >= len(et)
