"""Nombres derivados para las identidades (``Config.hide_identity``, opt-in).

Sin esto, la carpeta del perfil de una identidad se llama como ella (``storage/cuenta_a``) y cada evento de log lleva
``identity=cuenta_a``: quien liste el volumen o lea los logs sabe qué cuentas hay. Con ``hide_identity`` la carpeta es
``h_`` + 32 hex de HMAC-SHA256(sal, identidad) y, en los logs de Talos de este proceso, la identidad aparece con ese
mismo alias (:func:`talos.metrics.identity_label`).

La sal (32 bytes al azar) vive en ``<storage_dir>/.talos_names``: con clave de sellado, sellada (AES-256-GCM,
propósito ``identity-names``), así quien tenga el volumen sin la clave no puede probar nombres candidatos; sin clave,
en claro con permiso 0600 (oculta los nombres al que lista la carpeta, no al que tiene la sal) y un aviso. Si aparece
la clave después, la misma sal se vuelve a escribir sellada: los nombres no cambian. Sin la clave de una sal sellada,
error claro (nunca otra sal: la cuenta se iría a otra carpeta). La sal se crea una sola vez aunque dos procesos
lleguen a la vez (``os.link`` atómico; el que pierde lee la del otro).

Cambiar el flag no mueve perfiles existentes: quedan en su carpeta vieja (para llevar uno sellado a la nueva,
``talos.session.export_profile``/``import_profile``, que lo vuelve a atar a la carpeta de destino).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from . import seal as S
from ._hilo import proceso_id
from ._rutas import resolver
from .metrics import get_logger, log_kv, register_identity_alias

SALT_NAME = ".talos_names"
_PROPOSITO = "identity-names"
_LARGO_SAL = 32
_ESPERA_VACIA_S = 2.0                  # cuánto se espera a que otro proceso termine de escribir una sal recién creada
_MU = threading.Lock()
_SALES: dict = {}                      # carpeta base (resuelta) → sal; la sal no cambia mientras exista el archivo


def _escribir(p: Path, datos: bytes, *, crear: bool) -> bool:
    """Escribe ``p`` 0600. ``crear=True``: solo si no existe (``os.link`` atómico; ``False`` si otro ganó)."""
    tmp = p.with_name(f"{p.name}.{proceso_id()}.{threading.get_ident()}.tmp")   # no el PID solo (contenedores, r12)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(datos)
            f.flush()
            os.fsync(f.fileno())
        if not crear:
            os.replace(str(tmp), str(p))
            return True
        try:
            os.link(str(tmp), str(p))
            return True
        except FileExistsError:
            return False
        except OSError:                  # sistema de archivos sin enlaces duros: creación exclusiva directa
            try:
                fd2 = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
            except FileExistsError:
                return False
            try:
                with os.fdopen(fd2, "wb") as f:
                    f.write(datos)
                    f.flush()
                    os.fsync(f.fileno())
            except BaseException:
                # Sin esto quedaba la sal vacía o a medias y cada apertura siguiente fallaba con «dañada». Nadie la
                # usó todavía (quien la lee la espera completa: _leer), así que se puede quitar.
                try:
                    os.unlink(str(p))
                except OSError:
                    pass
                raise
            return True
    finally:
        try:
            os.unlink(str(tmp))
        except FileNotFoundError:
            pass


def _leer(p: Path, key: "S.SealKey | None") -> bytes:
    raw = p.read_bytes()
    limite = time.monotonic() + _ESPERA_VACIA_S
    while not raw and time.monotonic() < limite:
        # Sin enlaces duros (_escribir) la sal se crea con O_EXCL y se escribe después: otro proceso la puede ver
        # vacía un instante. Se espera a que termine en vez de darla por dañada.
        time.sleep(0.02)
        raw = p.read_bytes()
    if S.is_sealed(raw):
        sal = S.open_aes(raw, key, purpose=_PROPOSITO)          # sin clave u otra → SessionFileError
    else:
        sal = raw
    if len(sal) != _LARGO_SAL:
        raise S.SessionFileError(f"{p.name}: la sal de los nombres de identidad está dañada")
    if key is not None and not S.is_sealed(raw):               # llegó la clave: la misma sal, ahora sellada
        _escribir(p, S.seal_aes(sal, key, purpose=_PROPOSITO), crear=False)
    return sal


def _sal(base: Path, seal_key: Any) -> bytes:
    with _MU:
        sal = _SALES.get(str(base))
        if sal is not None:
            return sal
        key = S.resolve_key(seal_key)
        p = base / SALT_NAME
        base.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            nueva = os.urandom(_LARGO_SAL)
            datos = S.seal_aes(nueva, key, purpose=_PROPOSITO) if key is not None else nueva
            if key is None:
                log_kv(get_logger("talos.identityalias"), logging.WARNING, "identity_names_salt_plaintext",
                       path=str(p), reason="sin clave de sellado la sal va en claro (0600): oculta los nombres al que "
                                           "lista la carpeta, no al que tiene el volumen")
            _escribir(p, datos, crear=True)               # si otro proceso ganó, se usa la suya (abajo)
        sal = _leer(p, key)
        _SALES[str(base)] = sal
        return sal


def alias(storage_dir: "str | Path", identity: str, seal_key: Any = None) -> str:
    """El nombre de carpeta derivado de ``identity`` bajo ``storage_dir`` (``h_`` + 32 hex) y lo anota para que
    los logs de Talos de este proceso muestren el alias en vez de la identidad."""
    base = resolver(storage_dir)
    nombre = "h_" + hmac.new(_sal(base, seal_key), str(identity).encode("utf-8", "surrogatepass"),
                             hashlib.sha256).hexdigest()[:32]
    register_identity_alias(str(identity), nombre)
    return nombre
