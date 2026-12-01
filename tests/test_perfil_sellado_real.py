"""Perfil sellado (``Config.seal_profile``) con Chromium real y un sitio sintético en 127.0.0.1 (puerto libre).

El sitio pone una cookie persistente, un valor en ``localStorage`` y otro en IndexedDB, todos con un centinela. Se
comprueba: con el navegador cerrado el centinela no aparece en ningún archivo de la carpeta del perfil (ni en UTF-8
ni en UTF-16); al reabrir con la clave vuelven los tres; sin clave o con otra, error claro y el sellado intacto; y un
``kill -9`` del proceso a mitad de la sesión o a mitad del sellado no deja nada en claro en el disco ni corrompe lo
sellado, y lo de la sesión muerta vuelve desde la RAM.

En Linux la carpeta en RAM es la de fábrica (``/dev/shm``). En Windows ``seal_profile`` no hace nada, así que se
simula «sin DPAPI» y una carpeta temporal hace de RAM: prueba el mecanismo con el Chromium de Windows."""
from __future__ import annotations

import os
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
from talos.seal import SealKeyError
from talos.sealedprofile import SEALED_NAME, SealedProfileError

RAIZ_REPO = Path(__file__).resolve().parent.parent
CENT = "CENTINELA_T16_real"

PAGINA = """<!doctype html><html><head><title>cargando</title></head><body><script>
const v = new URLSearchParams(location.search).get('v') || '1';
localStorage.setItem('tok', '%(c)s_LS_' + v);
const r = indexedDB.open('db1', 1);
r.onupgradeneeded = e => e.target.result.createObjectStore('s');
r.onsuccess = e => {
  const t = e.target.result.transaction('s', 'readwrite');
  t.objectStore('s').put('%(c)s_IDB_' + v, 'k');
  t.oncomplete = () => { document.title = 'ok'; };
};
</script></body></html>""" % {"c": CENT}

VER = """<!doctype html><html><head><title>cargando</title></head><body><script>
const r = indexedDB.open('db1', 1);
r.onupgradeneeded = e => e.target.result.createObjectStore('s');
r.onsuccess = e => {
  const q = e.target.result.transaction('s').objectStore('s').get('k');
  q.onsuccess = () => {
    document.title = JSON.stringify({ck: document.cookie, ls: localStorage.getItem('tok'), idb: q.result || null});
  };
};
</script></body></html>"""


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        ver = self.path.startswith("/ver")
        cuerpo = (VER if ver else PAGINA).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if not ver:
            v = self.path.partition("v=")[2] or "1"
            self.send_header("Set-Cookie", f"sid={CENT}_CK_{v}; Max-Age=86400; Path=/")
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


@pytest.fixture
def entorno(tmp_path, monkeypatch):
    """(storage, ram o None, clave). En Windows: sin DPAPI simulado y una carpeta temporal como RAM."""
    monkeypatch.delenv(seal.ENV_KEY, raising=False)
    monkeypatch.delenv(seal.ENV_KEY_FILE, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    ram = None
    if os.name == "nt":
        monkeypatch.setattr(seal, "has_dpapi", lambda: False)
        ram = tmp_path / "ram"
        ram.mkdir()
    return tmp_path / "storage", ram, seal.generate_key()


def _cfg(entorno, clave="__la__", **kw):
    storage, ram, k = entorno
    return Config(storage_dir=storage, headless=True, seal_profile=True,
                  seal_profile_dir=str(ram) if ram else None, seal_key=k if clave == "__la__" else clave, **kw)


def _sesion(cfg, url, v="1"):
    from talos.browser import TalosBrowser
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a") as ctx:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(f"{url}/?v={v}")
            pg.wait_for_function("document.title == 'ok'", timeout=15000)
        return br.profile_dir("cuenta_a")


def _ver(cfg, url) -> dict:
    import json
    from talos.browser import TalosBrowser
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a") as ctx:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(f"{url}/ver")
            pg.wait_for_function("document.title.startsWith('{')", timeout=15000)
            return json.loads(pg.title())


def _con_centinela(d: Path) -> list:
    agujas = (CENT.encode(), CENT.encode("utf-16-le"))
    out = []
    for p in d.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                b = p.read_bytes()
                if any(a in b for a in agujas):
                    out.append(str(p.relative_to(d)))
        except OSError:
            pass
    return out


def test_cerrado_no_queda_nada_en_claro_y_al_reabrir_vuelve_la_sesion(sitio, entorno):
    cfg = _cfg(entorno)
    prof = _sesion(cfg, sitio)
    assert _con_centinela(prof) == []
    assert sorted(p.name for p in prof.iterdir()) == [".talos.lock", SEALED_NAME]
    raiz = SP._raiz_por_perfil(SP._ram_base(cfg.seal_profile_dir), prof)
    assert not raiz.exists()                                  # tampoco queda el claro en la RAM
    vio = _ver(cfg, sitio)
    assert vio == {"ck": f"sid={CENT}_CK_1", "ls": f"{CENT}_LS_1", "idb": f"{CENT}_IDB_1"}
    assert _con_centinela(prof) == []


@pytest.mark.skipif(sys.platform != "linux", reason="la RAM de fábrica (tmpfs) es de Linux")
def test_en_linux_el_perfil_abierto_esta_en_tmpfs(sitio, entorno):
    from talos.browser import TalosBrowser
    cfg = _cfg(entorno)
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a") as ctx:
            pg = ctx.new_page()
            pg.goto(f"{sitio}/?v=1")
            pg.wait_for_function("document.title == 'ok'", timeout=15000)
            raiz = SP._raiz_por_perfil(SP._ram_base(None), br.profile_dir("cuenta_a"))
            assert SP.fs_type(raiz / "datos") in ("tmpfs", "ramfs")
            assert _con_centinela(raiz / "datos") != []          # en claro, pero solo en la RAM
            assert _con_centinela(br.profile_dir("cuenta_a")) == []


def test_sin_clave_u_otra_clave_error_claro_y_el_sellado_intacto(sitio, entorno):
    cfg = _cfg(entorno)
    prof = _sesion(cfg, sitio)
    antes = (prof / SEALED_NAME).read_bytes()
    with pytest.raises(SealKeyError, match="TALOS_SEAL_KEY"):
        _ver(_cfg(entorno, clave=None), sitio)
    with pytest.raises(SealedProfileError, match="otra clave"):
        _ver(_cfg(entorno, clave=seal.generate_key()), sitio)
    with pytest.raises(SealedProfileError, match="está sellado"):
        from talos.browser import TalosBrowser
        with TalosBrowser(Config(storage_dir=entorno[0], headless=True)) as br:
            with br.context("cuenta_a"):
                pass
    assert (prof / SEALED_NAME).read_bytes() == antes
    assert _ver(cfg, sitio)["ls"] == f"{CENT}_LS_1"


_HIJO = textwrap.dedent('''
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    from pathlib import Path
    from talos import seal
    from talos import sealedprofile as SP
    from talos.browser import TalosBrowser
    from talos.config import Config
    url, storage, ram, modo = sys.argv[2], sys.argv[3], sys.argv[4] or None, sys.argv[5]
    if os.name == "nt":
        seal.has_dpapi = lambda: False
    if modo == "sellado":
        original_sellar, original_emitir = SP.seal_dir, SP._Escritor._emitir
        SP.seal_dir = lambda *a, **k: original_sellar(*a, **dict(k, trozo=4096))
        n = [0]
        def emitir(self, datos, ultimo):
            original_emitir(self, datos, ultimo)
            n[0] += 1
            if n[0] == 3:
                self._f.flush()
                print("SELLANDO", flush=True)
                time.sleep(120)
        SP._Escritor._emitir = emitir
    cfg = Config(storage_dir=Path(storage), headless=True, seal_profile=True, seal_profile_dir=ram)
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a") as ctx:
            pg = ctx.new_page()
            pg.goto(url + "/?v=2")
            pg.wait_for_function("document.title == 'ok'", timeout=15000)
            datos = SP._raiz_por_perfil(SP._ram_base(ram), br.profile_dir("cuenta_a")) / "datos"
            (datos / "relleno.bin").write_bytes(os.urandom(60000))
            # localStorage se escribe a disco con retraso (lotes de Chromium): esperar a verlo en la RAM antes del kill
            agujas = [(c + s).encode() for c in [sys.argv[6]] for s in ("_LS_2", "_IDB_2")]
            t0 = time.monotonic()
            while time.monotonic() - t0 < 30:
                todo = b""
                for p in [*(datos / "Default" / "Local Storage").rglob("*"), *(datos / "Default" / "IndexedDB").rglob("*")]:
                    try:
                        todo += p.read_bytes() if p.is_file() else b""
                    except OSError:
                        pass
                if all(a in todo for a in agujas):
                    break
                time.sleep(0.2)
            if modo == "sesion":
                print("LISTO", flush=True)
                time.sleep(120)
''')


def _chromium_vivos(marca: str) -> list:
    try:
        import psutil
    except ImportError:
        return []
    vivos = []
    for p in psutil.process_iter(["cmdline"]):
        try:
            if any(marca in (a or "") for a in (p.info["cmdline"] or [])):
                vivos.append(p.pid)
        except Exception:  # noqa: BLE001
            pass
    return vivos


@pytest.mark.parametrize("modo", ["sesion", "sellado"])
def test_kill_9_a_mitad_no_deja_claro_en_disco_ni_rompe_lo_sellado(sitio, entorno, tmp_path, modo):
    storage, ram, k = entorno
    cfg = _cfg(entorno)
    prof = _sesion(cfg, sitio, v="1")                      # sellado v1, de un cierre limpio
    sellado_v1 = (prof / SEALED_NAME).read_bytes()
    guion = tmp_path / "hijo.py"
    guion.write_text(_HIJO, encoding="utf-8")
    env = dict(os.environ, TALOS_SEAL_KEY=k, NO_PROXY="127.0.0.1,localhost", PYTHONPATH=str(RAIZ_REPO))
    hijo = subprocess.Popen([sys.executable, str(guion), str(RAIZ_REPO), sitio, str(storage), str(ram or ""), modo, CENT],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True)
    try:
        espero = "LISTO" if modo == "sesion" else "SELLANDO"
        lineas = []
        t0 = time.monotonic()
        while time.monotonic() - t0 < 90:
            ln = hijo.stdout.readline()
            if not ln:
                break
            lineas.append(ln)
            if ln.strip() == espero:
                break
        assert lineas and lineas[-1].strip() == espero, "".join(lineas)[-2000:]
        hijo.kill()                                           # SIGKILL en POSIX, TerminateProcess en Windows
        hijo.wait(30)
    finally:
        if hijo.poll() is None:
            hijo.kill()
        hijo.stdout.close()
    raiz = SP._raiz_por_perfil(SP._ram_base(cfg.seal_profile_dir), prof)
    t0 = time.monotonic()
    while _chromium_vivos(str(raiz)) and time.monotonic() - t0 < 20:   # el Chromium del muerto termina de salir
        time.sleep(0.2)
    assert _chromium_vivos(str(raiz)) == []
    # En el disco: nada en claro, y el sellado del último cierre, entero y legible.
    assert _con_centinela(prof) == []
    assert (prof / SEALED_NAME).read_bytes() == sellado_v1
    if modo == "sellado":
        assert (prof / ".talos_profile.tmp").exists()        # el sellado a medias: solo trozos cifrados
    destino = tmp_path / "comprobar"
    destino.mkdir()
    SP.open_dir(prof / SEALED_NAME, destino, seal.coerce_key(k), prof.name)
    assert (destino / "Default").is_dir()
    # Al reabrir: el temporal se borra y lo de la sesión muerta vuelve desde la RAM (con su marca).
    assert (raiz / ".completo").exists()
    vio = _ver(cfg, sitio)
    assert vio["ls"] == f"{CENT}_LS_2" and vio["idb"] == f"{CENT}_IDB_2"
    assert not (prof / ".talos_profile.tmp").exists() and _con_centinela(prof) == []


# ---- caché de recursos inyectada con el perfil sellado -----------------------------------------------------------
CUERPO_CACHE = "window.U=1; /* CENTINELA_T2B_cache_unico */"


@pytest.fixture
def sitio_cache():
    golpes: list = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            golpes.append(self.path)
            if self.path == "/u.js":
                cuerpo, tipo = CUERPO_CACHE.encode(), "application/javascript"
            else:
                cuerpo, tipo = b"<html><body><script src='/u.js'></script></body></html>", "text/html"
            self.send_response(200)
            self.send_header("Content-Type", tipo)
            self.send_header("Cache-Control", "max-age=3600" if self.path == "/u.js" else "no-store")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", golpes
    srv.shutdown()
    srv.server_close()


def test_cache_inyectada_con_perfil_sellado_sirve_en_la_sesion_y_no_deja_nada_en_disco(sitio, sitio_cache, entorno):
    """Antes la caché por identidad se apagaba con el perfil sellado. Ahora vive en la RAM de la identidad: la segunda
    visita sale de la caché y, tras ``stop()``, el cuerpo no está en ningún archivo bajo ``storage_dir``."""
    from talos.browser import TalosBrowser
    url, golpes = sitio_cache
    cfg = _cfg(entorno, resource_cache=True, resource_cache_scope="identity", block_resources=("image",))
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a") as ctx:
            assert ctx.talos_resource_cache is not None
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(url + "/")
            pg.wait_for_timeout(500)                       # que el oyente guarde antes de la segunda visita
            pg.goto(url + "/?otra=1")
            pg.wait_for_timeout(300)
    assert golpes.count("/u.js") == 1                      # la segunda visita salió de la caché inyectada
    storage = entorno[0]
    agujas = (CUERPO_CACHE.encode(), "CENTINELA_T2B_cache_unico".encode(),
              "CENTINELA_T2B_cache_unico".encode("utf-16-le"))
    hallados = []
    for p in storage.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink() and any(a in p.read_bytes() for a in agujas):
                hallados.append(str(p.relative_to(storage)))
        except OSError:
            pass
    assert hallados == []
