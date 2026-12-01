"""Techo de seguridad (t21) con Chromium real, en Linux (lee ``/proc``): la clave de sellado no llega a la memoria
de ningún proceso de Chromium, y con el perfil sellado un ``kill -9`` con ``kill_on_close`` no deja la descarga de la
cuenta en el temporal de Playwright (``/tmp/playwright-artifacts-*``, en el disco del contenedor).

Ver ``docs/DISENO.md``. Las pruebas sin Chromium están en ``test_seguridad_cuentas.py``."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talos import seal
from talos import sealedprofile as SP
from talos.config import Config

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="lee /proc/<pid>/mem y /dev/shm (Linux)")

RAIZ_REPO = Path(__file__).resolve().parent.parent
CENT = "CENTINELA_T21_real"


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/dl"):
            cuerpo = (CENT + "_DESCARGA ") .encode() * 200
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="informe.bin"')
        else:
            cuerpo = b"<!doctype html><html><body><a id=d href='/dl'>d</a></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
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


def _descendientes(pid: int) -> list:
    hijos: dict = {}
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                ppid = int((p / "stat").read_text().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            hijos.setdefault(ppid, []).append(int(p.name))
    out, cola = [], [pid]
    while cola:
        for h in hijos.get(cola.pop(), []):
            out.append(h)
            cola.append(h)
    return out


def _tipo(pid: int) -> str:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""
    m = re.search(r"--type=(\S+)", cmd)
    if m:
        return m.group(1)
    return cmd.split(" ", 1)[0].rsplit("/", 1)[-1]


def _en_memoria(pid: int, aguja: bytes) -> "bool | None":
    """¿Está ``aguja`` en la memoria escribible/anónima del proceso? ``None`` si no se pudo leer (ptrace)."""
    try:
        maps = Path(f"/proc/{pid}/maps").read_text().splitlines()
        mem = open(f"/proc/{pid}/mem", "rb", 0)
    except OSError:
        return None
    with mem:
        for ln in maps:
            partes = ln.split()
            if len(partes) < 2 or "r" not in partes[1] or "w" not in partes[1]:
                continue                                   # el entorno vive en memoria escribible (pila, montículo)
            a, b = (int(x, 16) for x in partes[0].split("-"))
            if b - a > 256 << 20:
                continue
            try:
                mem.seek(a)
                if aguja in mem.read(b - a):
                    return True
            except (OSError, ValueError, OverflowError):
                continue
    return False


@pytest.mark.parametrize("modelo", ["persistent", "driver", "shared"])
def test_ningun_proceso_de_chromium_lleva_la_clave_de_sellado_en_memoria(sitio, tmp_path, monkeypatch, modelo):
    from talos import puente
    from talos.browser import TalosBrowser
    clave = seal.generate_key()
    aguja = (seal.ENV_KEY + "=" + clave).encode()
    monkeypatch.setenv(seal.ENV_KEY, clave)                 # antes de start(): el driver hereda el entorno
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    puente_propio = modelo != "persistent"
    if puente_propio:           # el node del puente (uno por proceso) nace aquí, con la clave, como en producción
        puente.shutdown_bridge()
    # Solo los procesos que nacen aquí: un driver que dejó vivo otra prueba del mismo pytest (el del puente vive hasta
    # shutdown_bridge o la salida, docs/GUIA.md) no tiene esta clave, y tomarlo por «el driver» hacía fallar el control.
    antes = set(_descendientes(os.getpid()))
    try:
        with TalosBrowser(Config(storage_dir=tmp_path / "s", headless=True, browser_model=modelo)) as br:
            with br.context("cuenta_a") as ctx:
                pg = ctx.new_page()
                pg.goto(sitio + "/")
                vistos = {}
                for pid in _descendientes(os.getpid()):
                    if pid not in antes:
                        vistos[pid] = (_tipo(pid), _en_memoria(pid, aguja))
    finally:
        if puente_propio:       # que no quede vivo un node con esta clave para las pruebas siguientes
            puente.shutdown_bridge()
    driver = [v for v in vistos.values() if v[0] == "node"]
    chromium = {pid: v for pid, v in vistos.items() if v[0] != "node"}
    if not driver or driver[0][1] is None:
        pytest.skip("no se pudo leer la memoria del driver (ptrace restringido)")
    assert driver[0][1] is True, "control: el driver (node) hereda el entorno de Python, la sonda la encuentra"
    assert any(t == "renderer" for t, _ in chromium.values()), vistos
    con_clave = {pid: t for pid, (t, en) in chromium.items() if en}
    assert con_clave == {}, f"procesos de Chromium con la clave de sellado en memoria: {con_clave}"


_HIJO = textwrap.dedent('''
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from talos.browser import TalosBrowser
    from talos.config import Config
    url, storage = sys.argv[2], sys.argv[3]
    cfg = Config(storage_dir=Path(storage), headless=True, seal_profile=True, kill_on_close=True)
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a") as ctx:
            pg = ctx.new_page()
            pg.goto(url + "/")
            with pg.expect_download() as info:
                pg.click("#d")
            print("DESCARGA", info.value.path(), flush=True)
            time.sleep(120)
''')


def _con_centinela(raices) -> list:
    out = []
    for raiz in raices:
        for d, _, fs in os.walk(raiz):
            for n in fs:
                p = os.path.join(d, n)
                try:
                    if not os.path.islink(p) and CENT.encode() in Path(p).read_bytes():
                        out.append(p)
                except OSError:
                    pass
    return out


def test_kill_9_con_kill_on_close_no_deja_la_descarga_en_el_temporal(sitio, tmp_path):
    import tempfile
    clave = seal.generate_key()
    storage = tmp_path / "s"
    guion = tmp_path / "hijo.py"
    guion.write_text(_HIJO, encoding="utf-8")
    env = dict(os.environ, TALOS_SEAL_KEY=clave, NO_PROXY="127.0.0.1,localhost", PYTHONPATH=str(RAIZ_REPO))
    tmp = Path(tempfile.gettempdir())
    antes = {p.name for p in tmp.glob("playwright-artifacts-*")}
    hijo = subprocess.Popen([sys.executable, str(guion), str(RAIZ_REPO), sitio, str(storage)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True)
    try:
        lineas = []
        t0 = time.monotonic()
        while time.monotonic() - t0 < 90:
            ln = hijo.stdout.readline()
            if not ln:
                break
            lineas.append(ln)
            if ln.startswith("DESCARGA "):
                break
        assert lineas and lineas[-1].startswith("DESCARGA "), "".join(lineas)[-2000:]
        ruta = Path(lineas[-1].split(" ", 1)[1].strip())
        hijo.kill()                                            # SIGKILL: el vigía mata al driver y a Chromium
        hijo.wait(30)
    finally:
        if hijo.poll() is None:
            hijo.kill()
        hijo.stdout.close()
    time.sleep(2.0)                                            # que el vigía termine de matar el árbol
    nuevos = [tmp / n for n in {p.name for p in tmp.glob("playwright-artifacts-*")} - antes]
    raiz = SP._raiz_por_perfil(SP._ram_base(None), storage / "cuenta_a")
    assert _con_centinela(nuevos) == [], "la descarga de la cuenta quedó en claro en el temporal de Playwright"
    assert ruta.parent == raiz / "descargas"                   # se descargó en la RAM del perfil abierto
    assert _con_centinela([storage]) == []                     # y en el disco del perfil, nada en claro
    # Al reabrir y cerrar, la carpeta en RAM (con la descarga del muerto) se va.
    from talos.browser import TalosBrowser
    with TalosBrowser(Config(storage_dir=storage, headless=True, seal_profile=True, seal_key=clave)) as br:
        with br.context("cuenta_a"):
            pass
    assert not raiz.exists()
