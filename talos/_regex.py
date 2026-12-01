"""El regex de una receta (``Field.pattern``, ``param_patterns``) aplicado con plazo.

``re`` no tiene plazo y no suelta el GIL mientras busca: un patrón con backtracking catastrófico (``^(\\w+\\s?)*$``,
``(a|a)*``) o uno polinómico (``\\d+$`` sin ancla) sobre un valor hostil largo (una página, un parámetro de MCP)
colgaba el hilo y con él el proceso entero. :func:`matches` estima el peor caso con el árbol del patrón y el largo
del texto (los caminos que puede probar el backtracking). Si cabe en :data:`PRESUPUESTO`, busca en el proceso, como
siempre. Si no, busca en un proceso trabajador aparte con plazo (``TALOS_REGEX_TIMEOUT_S``, :data:`PLAZO_S` por
defecto; ``0`` = sin plazo, como antes): al vencer lo mata y lanza :class:`UnverifiableMatch`, un ``re.error`` que
quien llama trata como «no se pudo verificar» (RN-02: el valor no se da por bueno). Un patrón que no compila sigue
dando el ``re.error`` de siempre."""
from __future__ import annotations

import atexit
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
from functools import lru_cache
from typing import Optional

import _sre

from .errors import TalosError

try:
    from re import _parser as _p                     # 3.11+
except ImportError:                                  # 3.10
    import sre_parse as _p  # type: ignore[no-redef]

PRESUPUESTO = 2e7       # caminos de backtracking que se buscan en el proceso (~0,1 s medido en el peor caso)
PLAZO_S = 2.0           # plazo del trabajador por búsqueda (incluye su arranque la primera vez)
_ABIERTO = 1000         # {m,n} con más de esto entre m y n cuenta como sin tope
_MAXREPEAT = _sre.MAXREPEAT


class UnverifiableMatch(TalosError, re.error):
    """El patrón no se pudo aplicar dentro del plazo (o no hubo trabajador): no hay respuesta, ni sí ni no."""


def _nombre(x) -> str:
    return getattr(x, "name", str(x))


def _pot(base: float, exp: float) -> float:
    try:
        return float(base) ** exp
    except OverflowError:
        return math.inf


def _deterministas(ramas) -> bool:
    """Ramas de puro texto literal y ninguna prefijo de otra: en cada posición casa a lo sumo una."""
    textos = []
    for r in ramas:
        if not len(r) or any(_nombre(op) != "LITERAL" for op, _ in r):
            return False
        textos.append(tuple(av for _, av in r))
    return len(set(textos)) == len(textos) and not any(
        a != b and b[:len(a)] == a for a in textos for b in textos)


def _caminos(seq) -> tuple:
    """``(c, k, exp)``: el backtracking de ``seq`` prueba a lo sumo ``c·(n+1)^k`` caminos en un texto de largo ``n``;
    ``exp``: una repetición sin tope de un cuerpo con elecciones (``(a+)+``, ``(a|a)*``), exponencial en ``n``."""
    c, k, exp = 1.0, 0, False
    for op, av in seq:
        n = _nombre(op)
        if n in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            lo, hi, cuerpo = av
            cc, kc, ec = _caminos(cuerpo)
            exp = exp or ec
            abierto = hi == _MAXREPEAT or hi - lo > _ABIERTO
            if cc == 1 and kc == 0:                  # cuerpo sin elecciones: solo se elige cuántas vueltas
                if abierto:
                    k += 1
                else:
                    c *= hi - lo + 1
            elif abierto:
                exp = True
            else:
                c *= _pot(cc, hi) * (hi - lo + 1)
                k += kc * hi
            continue
        if n in ("BRANCH", "GROUPREF_EXISTS"):
            alternativas = [r for r in (av[1] if n == "BRANCH" else av[1:]) if r is not None]
            ramas = [_caminos(r) for r in alternativas]
            exp = exp or any(r[2] for r in ramas)
            if n == "GROUPREF_EXISTS" or not (all(r[0] == 1 and r[1] == 0 for r in ramas)
                                              and _deterministas(alternativas)):
                c *= sum(r[0] for r in ramas) + 1
                k += max((r[1] for r in ramas), default=0)
            continue
        sub = (av[-1] if n == "SUBPATTERN" else av if n == "ATOMIC_GROUP"
               else av[1] if n in ("ASSERT", "ASSERT_NOT") else None)
        if sub is not None:
            cs, ks, es = _caminos(sub)
            c, k, exp = c * cs, k + ks, exp or es
    return c, k, exp


@lru_cache(maxsize=512)
def _analisis(patron: str) -> tuple:
    """``(c, k, exp, anclado)`` de ``patron``; ``re.error`` si no compila. ``anclado``: empieza con ``\\A`` o ``^``
    sin ``MULTILINE``, así que solo se prueba desde el inicio del texto."""
    arbol = _p.parse(patron)
    c, k, exp = _caminos(arbol)
    anclado = False
    if len(arbol):
        op, av = arbol[0]
        anclado = _nombre(op) == "AT" and (_nombre(av) == "AT_BEGINNING_STRING" or (
            _nombre(av) == "AT_BEGINNING" and not arbol.state.flags & re.MULTILINE))
    return c, k, exp, anclado


def _costo(patron: str, n: int) -> float:
    """Caminos de backtracking que ``re.search(patron, texto)`` puede probar en el peor caso con ``len(texto) == n``
    (cota alta, no medida: sirve para decidir dónde buscar)."""
    try:
        c, k, exp, anclado = _analisis(patron)
    except RecursionError:
        return math.inf
    caminos = c * _pot(n + 1, k) * (1 if anclado else n + 1)
    if exp:
        caminos *= 16 * _pot(2, min(n, 1100))       # cada camino exponencial cuesta más (medido: ~16 veces)
    return caminos


def _plazo() -> Optional[float]:
    v = (os.environ.get("TALOS_REGEX_TIMEOUT_S") or "").strip()
    if not v:
        return PLAZO_S
    try:
        s = float(v)
    except ValueError:
        return PLAZO_S
    return s if s > 0 else None


def matches(patron: str, texto: str) -> bool:
    """``bool(re.search(patron, texto))`` con plazo para el peor caso (ver el módulo). ``re.error`` si el patrón no
    compila; :class:`UnverifiableMatch` (también ``re.error``) si no se pudo decidir a tiempo."""
    plazo = _plazo()
    if plazo is None or _costo(patron, len(texto)) <= PRESUPUESTO:
        return re.search(patron, texto) is not None
    return _en_trabajador(patron, texto, plazo)


# ---- el trabajador: un intérprete aislado (-I) que busca y responde una línea por pedido ------------------------
_CODIGO = ("import json, re, sys\n"
           "for linea in sys.stdin:\n"
           "    try:\n"
           "        p, t = json.loads(linea)\n"
           "        r = '1' if re.search(p, t) else '0'\n"
           "    except Exception:\n"
           "        r = 'E'\n"
           "    sys.stdout.write(r + '\\n')\n"
           "    sys.stdout.flush()\n")
_MU = threading.Lock()
_trabajador: Optional["_Trabajador"] = None


class _Trabajador:
    def __init__(self) -> None:
        kw: dict = {}
        if os.name == "nt":
            kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if k in os.environ}   # sin secretos
        self.proc = subprocess.Popen([sys.executable, "-I", "-c", _CODIGO], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True,
                                     encoding="ascii", errors="replace", **kw)
        self.respuestas: "queue.Queue[Optional[str]]" = queue.Queue()
        threading.Thread(target=self._leer, name="talos-regex", daemon=True).start()

    def _leer(self) -> None:
        try:
            for linea in self.proc.stdout:           # type: ignore[union-attr]
                self.respuestas.put(linea.strip())
        except (OSError, ValueError):
            pass
        self.respuestas.put(None)                    # se cerró: sin respuesta

    def pedir(self, linea: str) -> None:
        try:
            self.proc.stdin.write(linea)             # type: ignore[union-attr]
            self.proc.stdin.flush()                  # type: ignore[union-attr]
        except (OSError, ValueError):
            self.respuestas.put(None)

    def cerrar(self) -> None:
        try:
            self.proc.kill()
        except OSError:
            pass
        for f in (self.proc.stdin, self.proc.stdout):
            try:
                f.close()                            # type: ignore[union-attr]
            except (OSError, ValueError):
                pass
        try:
            self.proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _en_trabajador(patron: str, texto: str, plazo: float) -> bool:
    """Busca en el trabajador; si no responde en ``plazo`` s (o no hay trabajador) lo mata y lanza
    :class:`UnverifiableMatch`. La escritura va en otro hilo: un texto grande no bloquea más allá del plazo."""
    global _trabajador
    if getattr(sys, "frozen", False) or not sys.executable:     # un ejecutable congelado no es un intérprete
        raise UnverifiableMatch("el patrón es costoso para este texto y no hay intérprete aparte para aplicarlo")
    with _MU:
        r: Optional[str] = None
        try:
            if _trabajador is None or _trabajador.proc.poll() is not None:
                _trabajador = _Trabajador()
            t = _trabajador
            threading.Thread(target=t.pedir, args=(json.dumps([patron, texto]) + "\n",), daemon=True).start()
            r = t.respuestas.get(timeout=plazo)
        except queue.Empty:
            r = None
        except OSError:
            r = None
        if r in ("0", "1"):
            return r == "1"
        if _trabajador is not None:
            _trabajador.cerrar()
            _trabajador = None
    raise UnverifiableMatch(f"el patrón no se pudo aplicar en {plazo:g} s (TALOS_REGEX_TIMEOUT_S)")


def _cerrar_trabajador() -> None:
    global _trabajador
    t, _trabajador = _trabajador, None
    if t is not None:
        t.cerrar()


def _tras_fork() -> None:                            # el hijo no comparte las tuberías del trabajador del padre
    global _trabajador, _MU
    _trabajador, _MU = None, threading.Lock()


atexit.register(_cerrar_trabajador)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_tras_fork)
