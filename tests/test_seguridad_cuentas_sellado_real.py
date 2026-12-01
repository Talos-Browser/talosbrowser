"""Seguridad del sellado de cuentas en Linux, con ``/proc`` y Chromium real: la clave de sellado no queda en la memoria de
Python después de ``TalosBrowser.stop()`` con ``seal_profile``, y la traza de ``Config.trace`` con el perfil sellado
no deja nada en claro en el disco (ni en ``evidence_dir`` ni en el temporal de Playwright).

Las pruebas sin Chromium están en ``test_seguridad_cuentas_sellado.py``. Ver ``docs/DISENO.md``."""
from __future__ import annotations

import base64
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talos import seal
from talos import sealedprofile as SP
from talos.config import Config

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="lee /proc/<pid>/mem y /dev/shm (Linux)")

RAIZ_REPO = Path(__file__).resolve().parent.parent
CENT = "CENTINELA_T23_real"


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        cuerpo = f"<!doctype html><html><body><p id=d>{CENT}_PAGINA</p></body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Set-Cookie", f"sesion={CENT}_COOKIE; Path=/; Max-Age=3600; HttpOnly")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def sitio():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception:  # noqa: BLE001
        pytest.skip("Chromium de Playwright no disponible")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


# ---- fila 11: la clave en la memoria de Python ------------------------------------------------------------------------
def _memoria(pid: int) -> bytes:
    """Todo lo legible del proceso (``b""`` si ptrace no deja leerlo)."""
    trozos = []
    try:
        maps = Path(f"/proc/{pid}/maps").read_text().splitlines()
        mem = open(f"/proc/{pid}/mem", "rb", 0)
    except OSError:
        return b""
    with mem:
        for ln in maps:
            partes = ln.split()
            if len(partes) < 2 or "r" not in partes[1] or (len(partes) > 5 and partes[5] in ("[vvar]", "[vsyscall]")):
                continue
            a, b = (int(x, 16) for x in partes[0].split("-"))
            if b - a > 512 << 20:
                continue
            try:
                mem.seek(a)
                trozos.append(mem.read(b - a))
            except (OSError, ValueError, OverflowError):
                continue
    return b"".join(trozos)


_HIJO = textwrap.dedent('''
    import gc, sys
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from talos.browser import TalosBrowser
    from talos.config import Config
    url, storage = sys.argv[2], sys.argv[3]
    br = TalosBrowser(Config(storage_dir=Path(storage), headless=True, seal_profile=True)).start()
    with br.context("cuenta_a") as ctx:
        pg = ctx.new_page()
        pg.goto(url + "/")
        print("vivo", flush=True)
        sys.stdin.readline()
    br.stop()
    gc.collect()
    print("suelto", flush=True)
    sys.stdin.readline()
''')


def test_tras_stop_la_clave_de_sellado_no_queda_en_la_memoria_de_python(sitio, tmp_path):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    material = os.urandom(32)
    b64 = base64.b64encode(material)
    agujas = {"la clave": material, "su base64": b64,
              "la clave de AES": HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                                      info=seal._INFO_AES).derive(material)}
    archivo = tmp_path / "clave"                     # como un secreto de Docker: TALOS_SEAL_KEY_FILE, base64 + \n
    archivo.write_bytes(b64 + b"\n")
    os.chmod(archivo, 0o600)
    guion = tmp_path / "hijo.py"
    guion.write_text(_HIJO, encoding="utf-8")
    env = dict(os.environ, TALOS_SEAL_KEY_FILE=str(archivo), NO_PROXY="127.0.0.1,localhost")
    env.pop(seal.ENV_KEY, None)
    hijo = subprocess.Popen([sys.executable, str(guion), str(RAIZ_REPO), sitio, str(tmp_path / "s")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
    cuentas = {}
    try:
        for fase in ("vivo", "suelto"):
            ln = hijo.stdout.readline().decode().strip()
            assert ln == fase, ln
            mem = _memoria(hijo.pid)
            if not mem:
                pytest.skip("no se pudo leer la memoria del hijo (ptrace restringido)")
            cuentas[fase] = {n: mem.count(a) for n, a in agujas.items()}
            hijo.stdin.write(b"\n")
            hijo.stdin.flush()
    finally:
        try:
            hijo.wait(60)
        finally:
            if hijo.poll() is None:
                hijo.kill()
    assert cuentas["vivo"]["la clave de AES"] >= 1, f"control: con el perfil abierto la sonda la ve: {cuentas}"
    assert cuentas["suelto"] == dict.fromkeys(agujas, 0), cuentas


# ---- fila 8: la traza de Config.trace -----------------------------------------------------------------------------------
def _con_centinela(raices) -> list:
    out = []
    for raiz in raices:
        if os.path.isfile(raiz):
            pares = [(os.path.dirname(raiz), [os.path.basename(raiz)])]
        else:
            pares = [(d, fs) for d, _, fs in os.walk(raiz)]
        for d, fs in pares:
            for n in fs:
                p = os.path.join(d, n)
                try:
                    if not os.path.islink(p) and CENT.encode() in Path(p).read_bytes():
                        out.append(p)
                except OSError:
                    pass
    return out


def test_traza_con_perfil_sellado_no_deja_nada_en_claro_en_el_disco(sitio, tmp_path, monkeypatch):
    from talos.browser import TalosBrowser
    monkeypatch.setenv(seal.ENV_KEY, seal.generate_key())
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    tmp = Path(tempfile.gettempdir())
    antes = set(tmp.iterdir())
    ev = tmp_path / "ev"
    cfg = Config(storage_dir=tmp_path / "s", headless=True, seal_profile=True, trace=True, evidence_dir=ev)
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a", trace_label="lectura") as ctx:
            pg = ctx.new_page()
            pg.goto(sitio + "/")
            assert CENT in pg.inner_text("#d")
        traza = br.last_trace
    assert traza == (ev / "lectura_trace.zip.sealed").resolve()
    assert sorted(p.name for p in ev.iterdir()) == ["lectura_trace.zip.sealed"]
    nuevos = [p for p in set(tmp.iterdir()) - antes]
    assert _con_centinela([ev, tmp_path / "s", *map(str, nuevos)]) == []
    abierta = SP.open_trace(traza, tmp_path / "abierta.zip")
    with zipfile.ZipFile(abierta) as z:                      # control: la traza sí grabó la página y la cookie
        todo = b"".join(z.read(n) for n in z.namelist())
    assert (CENT + "_PAGINA").encode() in todo and (CENT + "_COOKIE").encode() in todo
