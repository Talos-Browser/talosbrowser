"""Jerarquía de errores: toda excepción propia de Talos hereda de TalosError y conserva su base de siempre."""
import importlib

import pytest

import talos
from talos.errors import TalosError

# (módulo, clase, base de siempre)
_CASOS = [
    ("talos.account", "AccountError", RuntimeError),
    ("talos.account", "LoginError", RuntimeError),
    ("talos.account", "LoginRequiredError", RuntimeError),
    ("talos.account", "LoginTimeoutError", TimeoutError),
    ("talos.account", "LeaseTimeoutError", TimeoutError),
    ("talos.durable", "SagaError", RuntimeError),
    ("talos.http", "EgressError", RuntimeError),
    ("talos.http", "IdleTimeout", TimeoutError),
    ("talos.httpflow", "RedirectLoopError", RuntimeError),
    ("talos.profilelock", "ProfileInUseError", RuntimeError),
    ("talos.provenance", "ProvenanceError", Exception),
    ("talos.tsa", "TimestampError", Exception),
    ("talos.tsa", "TimestampUnavailableError", Exception),
    ("talos.session_cookies", "SessionFileError", Exception),
    ("talos.sealedprofile", "SealedProfileError", Exception),
    ("talos.submitledger", "LedgerLockError", RuntimeError),
    ("talos.submitledger", "LedgerCorrupt", RuntimeError),
    ("talos.warc", "WarcUnavailableError", RuntimeError),
    ("talos.agent", "ReadOnlyViolation", RuntimeError),
    ("talos.captcha.objectdet", "ErrorPeso", RuntimeError),
    ("talos.locators", "AmbiguousLocator", LookupError),
    ("talos.netguard", "ProxyTunnelError", OSError),
]


@pytest.mark.parametrize("modulo,nombre,base", _CASOS)
def test_hereda_de_talos_error_y_de_su_base(modulo, nombre, base):
    cls = getattr(importlib.import_module(modulo), nombre)
    assert issubclass(cls, TalosError)
    assert issubclass(cls, base)


def test_exportado_en_la_raiz():
    assert talos.TalosError is TalosError
    assert "TalosError" in talos.__all__


def test_except_antiguo_sigue_atrapando():
    from talos.profilelock import ProfileInUseError
    with pytest.raises(RuntimeError):
        raise ProfileInUseError("x")
    with pytest.raises(TalosError):
        raise ProfileInUseError("x")


def test_no_queda_excepcion_propia_sin_heredar():
    """Recorre talos/ buscando clases de excepción públicas definidas en el paquete que no hereden de TalosError."""
    import pkgutil
    huecos = []
    for m in pkgutil.walk_packages(talos.__path__, "talos."):
        try:
            mod = importlib.import_module(m.name)
        except Exception:  # noqa: BLE001 — extras ausentes
            continue
        for n, o in vars(mod).items():
            if (isinstance(o, type) and issubclass(o, BaseException) and o.__module__ == m.name
                    and not n.startswith("_") and not issubclass(o, (TalosError, Warning))):
                huecos.append(f"{m.name}.{n}")
    assert huecos == []
