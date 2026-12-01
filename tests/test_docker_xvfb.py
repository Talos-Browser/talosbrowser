"""El Xvfb que levanta ``docker/entrypoint.sh`` no acepta conexiones sin la cookie (t21).

Sin cookie, Xvfb escucha también en un socket abstracto (``@/tmp/.X11-unix/X99``), que va con la red del contenedor
y no con su ``/tmp``: otro contenedor que comparta la red (``network_mode: host``, ``service:…``, ``container:…``) se
conectaba sin autenticarse y podía ver y teclear en las ventanas de la cuenta. Aquí la sonda corre en la misma red
que el Xvfb, que es lo que ese otro contenedor ve. Necesita ``Xvfb`` (lo trae la imagen de Docker): sin él se omite.
Ver ``docs/DISENO.md``."""
from __future__ import annotations

import os
import shutil
import socket
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux" or shutil.which("Xvfb") is None,
                                reason="necesita Linux y Xvfb (corre en la imagen de Docker)")

ENTRADA = Path(__file__).resolve().parent.parent / "docker" / "entrypoint.sh"

# Corre como el "$@" del entrypoint: intenta el saludo X11 sin cookie (abstracto y por ruta) y con la cookie de
# XAUTHORITY, imprime el resultado (0 = rechazado, 1 = aceptado) y mata a su Xvfb (hijo suyo tras el exec).
_SONDA = textwrap.dedent('''
    import os, signal, socket, struct, sys
    from pathlib import Path
    def saludo(dir_, cookie=b""):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        try:
            s.connect(dir_)
            nombre = b"MIT-MAGIC-COOKIE-1" if cookie else b""
            pad = lambda b: b + b"\\0" * (-len(b) % 4)
            s.sendall(struct.pack("<cxHHHHxx", b"l", 11, 0, len(nombre), len(cookie)) + pad(nombre) + pad(cookie))
            return s.recv(1)[0]
        except OSError as e:
            return "error:" + type(e).__name__
        finally:
            s.close()
    def cookie(ruta):
        b = Path(ruta).read_bytes()
        campos, i = [], 2
        for _ in range(4):
            n = struct.unpack(">H", b[i:i + 2])[0]
            campos.append(b[i + 2:i + 2 + n])
            i += 2 + n
        return campos[3]
    num = os.environ["DISPLAY"].lstrip(":")
    xa = os.environ.get("XAUTHORITY")
    print("ABSTRACTO", saludo("\\0/tmp/.X11-unix/X" + num))
    print("RUTA", saludo("/tmp/.X11-unix/X" + num))
    if xa:
        print("MODO", oct(os.stat(xa).st_mode & 0o777))
        print("CON_COOKIE", saludo("\\0/tmp/.X11-unix/X" + num, cookie(xa)))
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                st = (p / "stat").read_text()
                if st.rsplit(")", 1)[1].split()[1] == str(os.getpid()) and "Xvfb" in st:
                    os.kill(int(p.name), signal.SIGTERM)
                    os.waitpid(int(p.name), 0)
            except (OSError, IndexError):
                pass
''')


def _display_99_en_uso() -> bool:
    """El socket por ruta no basta: en algunos entornos ``/tmp/.X11-unix`` es de solo lectura y un Xvfb en :99
    (p. ej. el de ``xvfb-run -a``, que empieza por 99) solo se ve en su candado y en el socket abstracto. Con :99
    ocupado el Xvfb del entrypoint no arranca y la sonda le hablaba al otro."""
    if Path("/tmp/.X11-unix/X99").exists() or Path("/tmp/.X99-lock").exists():
        return True
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect("\0/tmp/.X11-unix/X99")
        return True
    except OSError:
        return False
    finally:
        s.close()


def _correr(**extra) -> dict:
    if _display_99_en_uso():
        pytest.skip("el display :99 ya está en uso")
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "XAUTHORITY", "TALOS_XVFB", "TALOS_XVFB_AUTH")}
    env.update(extra)
    r = subprocess.run(["sh", str(ENTRADA), sys.executable, "-c", _SONDA], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return dict(ln.split(" ", 1) for ln in r.stdout.splitlines() if " " in ln)


def test_xvfb_del_entrypoint_rechaza_al_que_no_trae_la_cookie():
    antes = set(Path("/tmp").glob(".talos-xauth.*"))
    out = _correr()
    assert out["ABSTRACTO"] == "0", "sin cookie, otro contenedor en la misma red se conecta al X de la cuenta"
    # Sin socket por ruta (/tmp/.X11-unix de solo lectura) tampoco entra nadie por ahí.
    assert out["RUTA"] in ("0", "error:FileNotFoundError"), out["RUTA"]
    assert out["CON_COOKIE"] == "1"                    # Chromium (con XAUTHORITY) sí entra
    assert out["MODO"] == "0o600"
    for p in set(Path("/tmp").glob(".talos-xauth.*")) - antes:
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        p.unlink()


def test_talos_xvfb_auth_0_vuelve_a_lo_de_antes():
    out = _correr(TALOS_XVFB_AUTH="0")
    assert out["ABSTRACTO"] == "1" and "CON_COOKIE" not in out
