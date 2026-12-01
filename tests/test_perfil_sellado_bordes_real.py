"""Bordes del perfil sellado (``Config.seal_profile``) con Chromium real y un sitio sintético en 127.0.0.1 (puerto
libre): el watchdog de ``item_budget_s`` mata un Chromium colgado cuyo perfil está en la RAM, los workers de
``run_concurrent`` abren la sesión de la base sin dejar claro en disco, y ``export_profile``/``import_profile`` llevan
el sellado a otra cuenta y otra carpeta (con otra clave, error claro y nada escrito).

En Linux la carpeta en RAM es la de fábrica (``/dev/shm``). En Windows ``seal_profile`` no hace nada, así que se
simula «sin DPAPI» y una carpeta temporal hace de RAM (como en ``test_perfil_sellado_real.py``)."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talos import seal
from talos.config import Config
from talos.sealedprofile import SEALED_NAME, SealedProfileError

CENT = "CENTINELA_T19_real"

PAGINA = """<!doctype html><html><head><title>cargando</title></head><body><script>
localStorage.setItem('tok', '%(c)s_LS_1');
const r = indexedDB.open('db1', 1);
r.onupgradeneeded = e => e.target.result.createObjectStore('s');
r.onsuccess = e => {
  const t = e.target.result.transaction('s', 'readwrite');
  t.objectStore('s').put('%(c)s_IDB_1', 'k');
  t.oncomplete = () => { document.title = 'ok'; };
};
</script></body></html>""" % {"c": CENT}

VER = """<!doctype html><html><head><title>cargando</title></head><body><h1 id="v"></h1><script>
document.getElementById('v').textContent = JSON.stringify({ck: document.cookie, ls: localStorage.getItem('tok')});
const r = indexedDB.open('db1', 1);
r.onupgradeneeded = e => e.target.result.createObjectStore('s');
r.onsuccess = e => {
  const q = e.target.result.transaction('s').objectStore('s').get('k');
  q.onsuccess = () => {
    document.title = JSON.stringify({ck: document.cookie, ls: localStorage.getItem('tok'), idb: q.result || null});
  };
};
</script></body></html>"""

_FIN = threading.Event()


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/colgar"):
            _FIN.wait(40)                    # no responde a tiempo: el watchdog (presupuesto 4 s) corta antes
        ver = self.path.startswith(("/ver", "/colgar"))
        cuerpo = (VER if ver else PAGINA).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if not ver:
                self.send_header("Set-Cookie", f"sid={CENT}_CK_1; Max-Age=86400; Path=/")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)
        except OSError:
            pass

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
    _FIN.clear()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    _FIN.set()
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


def _cfg(entorno, storage=None, clave="__la__", **kw):
    st, ram, k = entorno
    base = dict(storage_dir=storage or st, headless=True, seal_profile=True, seal_profile_dir=str(ram) if ram else None,
                seal_key=k if clave == "__la__" else clave, min_delay_ms=0, max_delay_ms=0, learn_transport=False,
                evidence_dir=Path(st).parent / "ev")
    base.update(kw)
    return Config(**base)


def _sesion(cfg, url, identity="cuenta_a") -> Path:
    from talos.browser import TalosBrowser
    with TalosBrowser(cfg) as br:
        with br.context(identity) as ctx:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(f"{url}/")
            pg.wait_for_function("document.title == 'ok'", timeout=15000)
        return br.profile_dir(identity)


def _ver(cfg, url, identity="cuenta_a") -> dict:
    from talos.browser import TalosBrowser
    with TalosBrowser(cfg) as br:
        with br.context(identity) as ctx:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(f"{url}/ver")
            pg.wait_for_function("document.title.startsWith('{')", timeout=15000)
            return json.loads(pg.title())


def _con_centinela(d: Path) -> list:
    agujas = (CENT.encode(), CENT.encode("utf-16-le"))
    out = []
    for p in Path(d).rglob("*"):
        try:
            if p.is_file() and not p.is_symlink() and any(a in p.read_bytes() for a in agujas):
                out.append(str(p.relative_to(d)))
        except OSError:
            pass
    return out


_TODO = {"ck": f"sid={CENT}_CK_1", "ls": f"{CENT}_LS_1", "idb": f"{CENT}_IDB_1"}


def _receta(url, ruta):
    from talos.recipe import Recipe
    r = Recipe("ver", start_url=url + ruta, identity="cuenta_a")
    r.goto(url="{start_url}")
    r.add_field("v", selector="#v", optional=False)
    return r


def test_watchdog_mata_el_chromium_colgado_cuyo_perfil_esta_en_la_ram(sitio, entorno):
    """Sin mirar la carpeta en RAM, el watchdog buscaba el ``--user-data-dir`` del disco, no hallaba el Chromium y se
    abstenía: el ítem esperaba los 40 s del servidor y salía bien (``ok=True``) muy pasado el presupuesto."""
    pytest.importorskip("psutil")
    from talos import Talos
    cfg = _cfg(entorno, nav_timeout_ms=60_000)
    prof = _sesion(cfg, sitio)
    t0 = time.monotonic()
    res = Talos(config=cfg).run_recipe(_receta(sitio, "/colgar"), "q", item_budget_s=4)
    dt = time.monotonic() - t0
    assert res.ok is False and res.meta.get("watchdog_kill") is True, (res.ok, res.error, res.meta, dt)
    assert dt < 30, dt
    assert _con_centinela(prof) == []
    assert sorted(p.name for p in prof.iterdir()) == [".talos.lock", SEALED_NAME]
    assert _ver(cfg, sitio) == _TODO                       # lo sellado sigue entero tras matar Chromium


def test_run_concurrent_los_workers_abren_la_sesion_de_la_base_sin_claro_en_disco(sitio, entorno):
    from talos import Talos
    from talos.concurrent import ParallelBatch
    cfg = _cfg(entorno)
    storage = entorno[0]
    _sesion(cfg, sitio)
    res = ParallelBatch(lambda: Talos(config=cfg), max_workers=2).run(_receta(sitio, "/ver"), ["a", "b", "c", "d"])
    assert all(r.ok for r in res), [(r.error, r.meta) for r in res]
    vistos = [json.loads(r.data["v"]) for r in res]
    assert all(v == {"ck": _TODO["ck"], "ls": _TODO["ls"]} for v in vistos), vistos
    worker = storage / "cuenta_a#w1"
    assert sorted(p.name for p in worker.iterdir()) == [".talos.lock", SEALED_NAME]
    assert _con_centinela(storage) == []
    assert _ver(cfg, sitio, "cuenta_a#w1") == _TODO          # IndexedDB también viajó


def test_export_import_a_otra_cuenta_y_carpeta_y_con_otra_clave_falla(sitio, entorno, tmp_path):
    from talos.session import export_profile, import_profile
    cfg = _cfg(entorno)
    _sesion(cfg, sitio)
    z = export_profile(entorno[0], "cuenta_a", tmp_path / "perfil.zip")
    assert CENT.encode() not in z.read_bytes()
    otro = tmp_path / "otro_storage"
    with pytest.raises(SealedProfileError, match="otra clave"):
        import_profile(otro, "cuenta_b", z, seal_key=seal.generate_key())
    assert not otro.exists()
    dest = import_profile(otro, "cuenta_b", z, seal_key=entorno[2])
    assert sorted(p.name for p in dest.iterdir()) == [".talos.gen", ".talos.lock", SEALED_NAME]
    cfg2 = _cfg(entorno, storage=otro)
    assert _ver(cfg2, sitio, "cuenta_b") == _TODO
    assert _con_centinela(otro) == [] and _con_centinela(entorno[0]) == []
    copia = otro / "cuenta_c"
    copia.mkdir()
    (copia / SEALED_NAME).write_bytes((dest / SEALED_NAME).read_bytes())    # copiado a mano, sin re-sellar
    with pytest.raises(SealedProfileError, match="otra identidad"):
        _ver(cfg2, sitio, "cuenta_c")


@pytest.mark.skipif(sys.platform != "linux", reason="la RAM de fábrica (tmpfs) es de Linux")
def test_en_linux_los_workers_corren_en_tmpfs(sitio, entorno):
    from talos import sealedprofile as SP
    cfg = _cfg(entorno)
    storage = entorno[0]
    _sesion(cfg, sitio)
    from talos.concurrent import _seed_worker_profile
    _seed_worker_profile(storage, "cuenta_a", "cuenta_a#w1", config=cfg)
    from talos.browser import TalosBrowser
    with TalosBrowser(cfg) as br:
        with br.context("cuenta_a#w1"):
            raiz = SP._raiz_por_perfil(SP._ram_base(None), br.profile_dir("cuenta_a#w1"))
            assert SP.fs_type(raiz / "datos") in ("tmpfs", "ramfs")
            assert _con_centinela(raiz / "datos") != []       # en claro, pero solo en la RAM
            assert _con_centinela(storage) == []
