"""Permisos de archivos sensibles (claves privadas): solo el usuario actual."""
from __future__ import annotations

import os
from pathlib import Path


def _restringir_a_usuario(ruta: Path) -> None:
    """Restringe ``ruta`` al usuario actual, BEST-EFFORT (nunca lanza: el archivo ya se escribió y proteger es
    deseable, no bloqueante). En POSIX basta ``chmod 0o600``. En Windows ``chmod`` es en la práctica un no-op
    (solo alterna el flag read-only; las ACLs HEREDADAS quedan intactas), así que la promesa '(0600)' no protegía
    nada: en un servidor multiusuario una clave privada escrita en una carpeta compartida quedaba legible por
    otros usuarios. Aquí se reescriben las ACLs de verdad con ``icacls`` (sin herencia, solo el usuario actual
    con control total); si icacls falla o no está, se ADVIERTE explícitamente en vez de callar."""
    try:
        ruta.chmod(0o600)
    except OSError:
        pass
    if os.name != "nt":
        return
    try:
        import subprocess
        usuario = os.environ.get("USERNAME") or os.getlogin()
        res = subprocess.run(["icacls", str(ruta), "/inheritance:r", "/grant:r", f"{usuario}:F"],
                             capture_output=True, timeout=15)
        ok = res.returncode == 0
    except Exception:  # noqa: BLE001 — sin icacls / sin usuario resoluble → solo advertir
        ok = False
    if not ok:
        import warnings
        warnings.warn(
            f"TalosBrowser: no se pudieron restringir las ACLs de {ruta} (en Windows chmod 0600 NO protege el "
            "archivo); muevalo a una carpeta accesible SOLO por este usuario.",
            RuntimeWarning, stacklevel=2)
