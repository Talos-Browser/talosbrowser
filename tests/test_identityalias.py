"""Auditoría de ``talos/identityalias.py`` (``Config.hide_identity``): la sal de los nombres cuando el sistema de
archivos no tiene enlaces duros (``os.link`` falla: FAT/exFAT, algunos montajes de red o de Docker)."""
from __future__ import annotations

import errno
import hashlib
import hmac
import os
import threading

import pytest

import talos.identityalias as IA
from talos.seal import SessionFileError

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


def _sin_enlaces(monkeypatch):
    def link(a, b):
        raise OSError(errno.EPERM, "sin enlaces duros")
    monkeypatch.setattr(IA.os, "link", link)


def test_sin_enlaces_duros_un_fallo_a_mitad_no_deja_la_sal_vacia(tmp_path, monkeypatch):
    """Sin enlaces duros la sal se crea con O_EXCL y se escribe después. Si la escritura fallaba (disco lleno), quedaba
    un ``.talos_names`` vacío y cada apertura siguiente lanzaba «la sal está dañada» para siempre."""
    _sin_enlaces(monkeypatch)
    real = os.fdopen
    llamadas = []

    class Lleno:
        def __init__(self, fd):
            self.fd = fd

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            os.close(self.fd)

        def write(self, datos):
            raise OSError(errno.ENOSPC, "disco lleno")

    def fdopen(fd, *a, **k):
        llamadas.append(fd)
        return real(fd, *a, **k) if len(llamadas) == 1 else Lleno(fd)   # el 1.º es el temporal; el 2.º, la sal
    monkeypatch.setattr(IA.os, "fdopen", fdopen)
    with pytest.raises(OSError):
        IA.alias(tmp_path, "cuenta_a")
    monkeypatch.setattr(IA.os, "fdopen", real)
    assert not (tmp_path / IA.SALT_NAME).exists()
    assert IA.alias(tmp_path, "cuenta_a").startswith("h_")            # la siguiente apertura funciona
    assert len((tmp_path / IA.SALT_NAME).read_bytes()) == 32
    assert [p.name for p in tmp_path.iterdir()] == [IA.SALT_NAME]      # sin temporales


def test_sal_recien_creada_y_aun_vacia_se_espera(tmp_path):
    """Otro proceso la acaba de crear (O_EXCL) y todavía no escribió: antes se daba por dañada al instante."""
    p = tmp_path / IA.SALT_NAME
    p.write_bytes(b"")
    sal = os.urandom(32)
    t = threading.Timer(0.3, lambda: p.write_bytes(sal))
    t.start()
    try:
        nombre = IA.alias(tmp_path, "cuenta_a")
    finally:
        t.join()
    assert nombre == "h_" + hmac.new(sal, b"cuenta_a", hashlib.sha256).hexdigest()[:32]


def test_caso_bueno_sal_danada_sigue_siendo_error(tmp_path):
    (tmp_path / IA.SALT_NAME).write_bytes(b"corta")
    with pytest.raises(SessionFileError):
        IA.alias(tmp_path, "cuenta_a")


def test_caso_bueno_sin_enlaces_duros_la_sal_se_crea_y_se_reusa(tmp_path, monkeypatch):
    _sin_enlaces(monkeypatch)
    a = IA.alias(tmp_path, "cuenta_a")
    IA._SALES.clear()                                                  # como otro proceso: la lee del disco
    assert IA.alias(tmp_path, "cuenta_a") == a
    assert IA.alias(tmp_path, "cuenta_b") != a
