"""Publicación atómica de un archivo (``os.replace``) que aguanta a otros escritores del mismo destino en Windows.

En Windows, ``os.replace(tmp, destino)`` lanza ``PermissionError`` (WinError 5) mientras otro hilo o proceso reemplaza
o tiene abierto ese mismo destino (el ``open`` de Python no lleva ``FILE_SHARE_DELETE``). Aquí se reintenta por
plazo, con pausas al azar para que los escritores no se turnen en fila. En POSIX no cambia nada: una sola llamada."""
from __future__ import annotations

import os
import random
import time
from typing import Union

PLAZO_S = 2.0          # cuánto se insiste en Windows antes de dejar subir el PermissionError (las pruebas lo ponen en 0)


def reemplazar(tmp: "Union[str, os.PathLike]", destino: "Union[str, os.PathLike]", plazo_s: "float | None" = None) -> None:
    """``os.replace(tmp, destino)``; en Windows reintenta el ``PermissionError`` hasta ``plazo_s`` (por defecto
    :data:`PLAZO_S`) y después lo deja subir. Cualquier otro error, y todo en POSIX, sale a la primera."""
    fin = time.monotonic() + (PLAZO_S if plazo_s is None else plazo_s)
    while True:
        try:
            os.replace(tmp, destino)
            return
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= fin or not os.path.exists(destino):   # sin destino: permiso de verdad
                raise
            time.sleep(0.005 + random.random() * 0.02)
