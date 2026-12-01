"""Acceso AISLADO a los internos de Playwright que no tienen API pública (el transporte del driver ``node``).

Playwright 1.61 lo cuelga de la conexión (``pw._impl_obj._connection._transport``); desde 1.62 la conexión ya no lo
tiene y vive en el ``PlaywrightClient`` del gestor de contexto, al que llega ``pw.stop`` (método enlazado). Un solo
sitio que sabe las dos formas: quien lo use (pid del driver, ¿sigue vivo?, aviso de muerte) no toca privados.
Todo es best-effort: si no se puede saber, devuelve ``None``."""
from __future__ import annotations

from typing import Any, Optional


def conexion(pw: Any) -> Any:
    """La ``Connection`` interna de Playwright de ``pw`` (``None`` si no se encuentra)."""
    return getattr(getattr(pw, "_impl_obj", None), "_connection", None)


def transporte(pw: Any) -> Optional[Any]:
    """El transporte (``PipeTransport``: ``_proc``, ``on_error_future``) del driver de ``pw``, o ``None``."""
    t = getattr(conexion(pw), "_transport", None)                       # Playwright <= 1.61
    if t is not None:
        return t
    try:
        gestor = getattr(getattr(pw, "stop", None), "__self__", None)   # >= 1.62: el gestor de contexto de start()
        return getattr(getattr(gestor, "_client", None), "_transport", None)
    except Exception:  # noqa: BLE001
        return None


def pid_driver(pw: Any) -> Optional[int]:
    """Pid del proceso ``node`` del driver de ``pw`` (``None`` si no se puede saber)."""
    try:
        pid = int(transporte(pw)._proc.pid)
        return pid if pid > 0 else None
    except Exception:  # noqa: BLE001
        return None
