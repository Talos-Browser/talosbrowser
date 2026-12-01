"""Identidad de un hilo para decidir quién es «dueño» de algo dentro del proceso, y del proceso entre procesos.

``threading.get_ident()`` no sirve para eso: Linux reutiliza el identificador en cuanto un hilo termina (medido en WSL
Ubuntu 24.04: el hilo siguiente lo hereda al instante; en Windows no pasa), y un hilo nuevo pasaba por el dueño de uno
muerto. Aquí cada hilo recibe un número propio la primera vez que pregunta, guardado en ``threading.local``.

El PID tampoco identifica a un proceso ante otro que lea el mismo archivo: dos contenedores con un volumen compartido
tienen cada uno su espacio de PIDs, y Python suele llevar el mismo número en todos (medido en el Docker de WSL: dos
contenedores de la imagen, el mismo PID). :func:`proceso_id` añade al PID un azar propio del proceso."""
from __future__ import annotations

import itertools
import os
import secrets
import threading

_LOCAL = threading.local()
_CONTADOR = itertools.count(1)
_MU = threading.Lock()                 # next() de count no está garantizado atómico sin el GIL (3.13t/3.14t)
_PROCESO: tuple = (None, "")           # (pid, «pid.azar»): se rehace si el PID cambia (un fork)


def hilo_id() -> int:
    """Número propio del hilo actual: estable mientras vive y nunca repetido dentro del proceso."""
    n = getattr(_LOCAL, "n", None)
    if n is None:
        with _MU:
            n = next(_CONTADOR)
        _LOCAL.n = n
    return n


def proceso_id() -> str:
    """``<pid>.<16 hex>``: identidad de este proceso para compararla con la que otro dejó en un archivo compartido
    (candados, turnos, dueño de una prueba). Estable mientras vive; un fork tiene la suya. Sin ``-`` ni espacios."""
    global _PROCESO
    pid = os.getpid()
    actual = _PROCESO
    if actual[0] != pid:
        with _MU:
            if _PROCESO[0] != pid:
                _PROCESO = (pid, f"{pid}.{secrets.token_hex(8)}")
            actual = _PROCESO
    return actual[1]
