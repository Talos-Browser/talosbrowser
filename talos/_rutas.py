r"""``Path.resolve()`` sin el prefijo ``\\?\`` que Windows deja a veces, para comparar rutas y usarlas de clave.

``os.path.realpath`` en Windows pide la ruta final al SO (que la da como ``\\?\C:\...``) y quita el prefijo solo si
comprueba que la ruta sin él lleva al mismo sitio: si la primera consulta falló con un error y la comprobación con
otro, el prefijo se queda. Pasa cuando otro hilo o proceso crea una carpeta de la ruta a mitad de la llamada (la
primera da «ruta no encontrada» porque falta la carpeta base y la comprobación, ya creada la base, «archivo no
encontrado»). Entonces la ruta resuelta deja de colgar de su base resuelta, una comprobación «¿está dentro de base?»
falla sin motivo y dos claves de la misma ruta salen distintas. Medido con tres hilos que abren su perfil en un
``storage_dir`` que aún no existe: 68 de 400 corridas mandaban una identidad a ``id_<hash>`` en vez de a su carpeta
(Python 3.10, 3.13 y 3.14; ``tests/test_rutas.py``). En POSIX no hay prefijo: :func:`resolver` es ``Path.resolve()``.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Union

_PREFIJO = "\\\\?\\"
_PREFIJO_UNC = "\\\\?\\UNC\\"


def sin_prefijo(original: str, resuelta: str) -> str:
    r"""``resuelta`` sin el prefijo de ruta extendida si ``original`` no lo traía (``\\?\UNC\h\r`` → ``\\h\r``)."""
    if original.startswith(_PREFIJO) or not resuelta.startswith(_PREFIJO):
        return resuelta
    if resuelta.startswith(_PREFIJO_UNC):
        return "\\\\" + resuelta[len(_PREFIJO_UNC):]
    return resuelta[len(_PREFIJO):]


def resolver(p: "Union[str, os.PathLike]") -> Path:
    r"""``Path(p).resolve()``; en Windows, sin el prefijo ``\\?\`` que ``p`` no traía."""
    r = Path(p).resolve()
    if os.name != "nt":
        return r
    return Path(sin_prefijo(os.fspath(p), str(r)))
