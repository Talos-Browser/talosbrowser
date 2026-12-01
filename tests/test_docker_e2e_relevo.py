"""E2E del relevo humano dentro de Docker: solo con ``TALOS_DOCKER_E2E=1`` y desde Linux con ``docker``.

Corre ``docker/e2e_relevo.py`` (construye la imagen, tarda minutos). Sin la variable se omite: la suite normal no
necesita Docker."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("TALOS_DOCKER_E2E") != "1" or shutil.which("docker") is None,
    reason="define TALOS_DOCKER_E2E=1 y ten `docker` (un daemon local) para correr el e2e del relevo en un contenedor")


def test_relevo_humano_de_punta_a_punta_en_un_contenedor():
    script = Path(__file__).resolve().parent.parent / "docker" / "e2e_relevo.py"
    r = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=3000)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-1000:]
