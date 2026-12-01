"""``Config(browser_model="shared")``: un Chromium para N identidades, un contexto por identidad con su
``storage_state`` SELLADO en el perfil (``talos/shared_state.py``) y el reparto de ``talos/puente.py``.

Sin Chromium: el sellado (DPAPI en Windows; AES-256-GCM, en claro 0600 y sin bajar de sellado a claro en los demás
SO, simulados con ``talos.seal.has_dpapi``), la política ante un estado ilegible y el filtro de cookies. Con Chromium
real (headless) contra un servidor local 127.0.0.1 con puerto libre: aislamiento entre dos identidades del mismo
origen (cookies, localStorage, sessionStorage, IndexedDB, Cache Storage, caché HTTP y conexiones), ida y vuelta del
estado sellado, candado por identidad, reparto por ``shared_contexts_per_browser``, cierre por ocio, caída del
Chromium compartido y ``ParallelBatch``. Sin datos reales.
"""
from __future__ import annotations

import http.server
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from talos import browser as B
from talos import puente as P
from talos import seal as S
from talos import shared_state as SS
from talos.browser import ProfileInUseError, TalosBrowser
from talos.config import Config, Headless
from talos.session_cookies import SessionFileError


def _estado(valor: str = "v1", *, sesion: bool = True) -> dict:
    cookies = [{"name": "dur", "value": valor, "domain": "127.0.0.1", "path": "/", "expires": time.time() + 3600,
                "httpOnly": False, "secure": False, "sameSite": "Lax"}]
    if sesion:
        cookies.append({"name": "ses", "value": "s-" + valor, "domain": "127.0.0.1", "path": "/", "expires": -1,
                        "httpOnly": False, "secure": False, "sameSite": "Lax"})
    return {"cookies": cookies, "origins": [{"origin": "http://127.0.0.1:1", "localStorage": [
        {"name": "k", "value": "L-" + valor}]}]}


class _CtxFalso:
    def __init__(self, st: dict, *, sin_idb: bool = False):
        self.st, self.sin_idb, self.kw = st, sin_idb, []

    def storage_state(self, **kw):
        self.kw.append(kw)
        if kw and self.sin_idb:
            raise TypeError("storage_state() got an unexpected keyword argument 'indexed_db'")
        return self.st


@pytest.fixture()
def posix(monkeypatch):
    """Otro SO (sin DPAPI); sin clave del entorno."""
    monkeypatch.setattr(S, "has_dpapi", lambda: False)
    monkeypatch.delenv(S.ENV_KEY, raising=False)
    monkeypatch.delenv(S.ENV_KEY_FILE, raising=False)
    monkeypatch.setattr(S, "_AVISADOS", set())


# ---- Config ------------------------------------------------------------------------------------------------------------
def test_config_acepta_shared_y_valida_contextos_por_navegador():
    assert Config(browser_model="shared").browser_model == "shared"
    assert Config().browser_model == "persistent"                      # el defecto no cambia
    for malo in (0, -1, True, "2", 1.5):
        with pytest.raises(ValueError, match="shared_contexts_per_browser"):
            Config(shared_contexts_per_browser=malo)


# ---- sellado sin Chromium ----------------------------------------------------------------------------------------------
@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo en Windows")
def test_windows_sella_con_dpapi_atado_a_la_identidad(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    SS.write_state(a, _estado("SECRETO-A"))
    raw = SS.state_path(a).read_bytes()
    assert raw.startswith(SS._MAGIC_DPAPI) and b"SECRETO-A" not in raw
    assert SS.read_state(a)["cookies"][0]["value"] == "SECRETO-A"
    shutil.copy(SS.state_path(a), SS.state_path(b))                    # el archivo de A copiado en B
    with pytest.raises(SessionFileError):
        SS.read_state(b)


def test_otro_so_con_clave_sella_con_aes_atado_a_la_identidad(tmp_path, posix):
    clave = S.generate_key()
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    SS.write_state(a, _estado("SECRETO-A"), key=clave)
    raw = SS.state_path(a).read_bytes()
    assert S.is_sealed(raw) and b"SECRETO-A" not in raw
    assert SS.read_state(a, key=clave)["cookies"][0]["value"] == "SECRETO-A"
    shutil.copy(SS.state_path(a), SS.state_path(b))
    with pytest.raises(SessionFileError, match="otra identidad"):
        SS.read_state(b, key=clave)
    with pytest.raises(SessionFileError, match="otra clave"):
        SS.read_state(a, key=S.generate_key())
    alterado = bytearray(raw)
    alterado[-1] ^= 1
    SS.state_path(a).write_bytes(bytes(alterado))
    with pytest.raises(SessionFileError, match="alterado"):
        SS.read_state(a, key=clave)


def test_otro_so_sin_clave_en_claro_0600_con_aviso_y_nunca_baja_de_sellado(tmp_path, posix, monkeypatch):
    avisos = []
    monkeypatch.setattr(S, "log_kv", lambda _l, _n, ev, **kw: avisos.append((ev, kw.get("what"))))
    SS.write_state(tmp_path, _estado())
    raw = SS.state_path(tmp_path).read_bytes()
    assert raw.startswith(SS._MAGIC_PLAIN)
    assert avisos == [("seal_plaintext", SS.STATE_FILE)]
    if os.name != "nt":
        assert SS.state_path(tmp_path).stat().st_mode & 0o777 == 0o600
    clave = S.generate_key()
    SS.write_state(tmp_path, _estado("v2"), key=clave)                 # con clave: se sella
    sellado = SS.state_path(tmp_path).read_bytes()
    with pytest.raises(SessionFileError, match="no se reescribe en claro"):
        SS.write_state(tmp_path, _estado("v3"))                       # sin clave otra vez: se niega
    assert SS.state_path(tmp_path).read_bytes() == sellado            # el sellado queda intacto
    assert not list(tmp_path.glob(SS._TMP_PREFIX + "*"))              # sin temporales


def test_estado_ilegible_abre_en_frio_y_no_se_escribe_encima(tmp_path, monkeypatch):
    eventos = []
    monkeypatch.setattr(SS, "log_kv", lambda _l, _n, ev, **kw: eventos.append(ev))
    SS.state_path(tmp_path).write_bytes(b"TSS1D basura que no abre")
    antes = SS.state_path(tmp_path).read_bytes()
    k = SS.SharedStateKeeper(tmp_path, "x")
    assert k.load() is None and k.blocked
    assert k.save(_CtxFalso(_estado("nuevo"))) == -1
    assert SS.state_path(tmp_path).read_bytes() == antes
    assert eventos == ["shared_state_unreadable", "shared_state_not_saved"]


def test_guardar_descarta_las_cookies_de_sesion_salvo_que_se_pida(tmp_path):
    k = SS.SharedStateKeeper(tmp_path, "x")
    ctx = _CtxFalso(_estado("v1"))
    assert k.save(ctx) == 1 and ctx.kw == [{"indexed_db": True}]
    assert [c["name"] for c in SS.read_state(tmp_path)["cookies"]] == ["dur"]
    k2 = SS.SharedStateKeeper(tmp_path, "x", keep_session_cookies=True)
    assert k2.save(_CtxFalso(_estado("v2"))) == 2


def test_playwright_sin_indexed_db_guarda_sin_el(tmp_path):
    ctx = _CtxFalso(_estado(), sin_idb=True)
    assert SS.SharedStateKeeper(tmp_path, "x").save(ctx) == 1
    assert ctx.kw == [{"indexed_db": True}, {}]


def test_reponer_descarta_vencidas_e_invalidas(tmp_path):
    st = _estado("v1", sesion=False)
    st["cookies"] += [
        {"name": "vieja", "value": "x", "domain": "127.0.0.1", "path": "/", "expires": time.time() - 10},
        {"name": "__Host-mala", "value": "x", "domain": "127.0.0.1", "path": "/", "expires": -1, "secure": False},
        {"name": "sin_dominio", "value": "x", "path": "/"},
    ]
    st["origins"].append({"sin": "origin"})
    SS.write_state(tmp_path, st)
    k = SS.SharedStateKeeper(tmp_path, "x")
    cargado = k.load()
    assert [c["name"] for c in cargado["cookies"]] == ["dur"] and len(cargado["origins"]) == 1
    assert not k.blocked


@pytest.mark.parametrize("so", ["este", "posix"])
def test_el_clon_del_worker_se_resella_para_su_carpeta(tmp_path, monkeypatch, so):
    """``ParallelBatch`` clona el perfil del base para cada worker (``<base>#w<n>``). Sin resellar, el estado copiado
    está atado a la carpeta del base: el clon lo vería ilegible y quedaría en frío y sin guardarse nunca."""
    from talos.concurrent import _seed_worker_profile
    if so == "posix":
        monkeypatch.setattr(S, "has_dpapi", lambda: False)
    clave = S.generate_key()
    (tmp_path / "base").mkdir()
    SS.write_state(tmp_path / "base", _estado("B1", sesion=False), key=clave)
    antes = SS.state_path(tmp_path / "base").read_bytes()
    _seed_worker_profile(tmp_path, "base", "base#w1", config=SimpleNamespace(seal_key=clave))
    clon = SS.read_state(tmp_path / "base#w1", key=clave)
    assert clon["cookies"][0]["value"] == "B1"
    assert SS.state_path(tmp_path / "base").read_bytes() == antes
    with pytest.raises(SessionFileError):                              # y sigue atado: no se abre como el base
        SS.read_state(tmp_path / "base#w1", key=clave, context="base")
    # el estado del base ilegible (otra clave): el clon no se lleva la copia y arranca en frío, sin bloquearse
    _seed_worker_profile(tmp_path, "base", "base#w2",
                         config=SimpleNamespace(seal_key=S.generate_key() if so == "posix" else clave))
    if so == "posix":
        assert not SS.state_path(tmp_path / "base#w2").exists()
        k = SS.SharedStateKeeper(tmp_path / "base#w2", "base#w2", seal_key=clave)
        assert k.load() is None and not k.blocked


def test_temporal_huerfano_se_borra_al_abrir(tmp_path):
    (tmp_path / (SS._TMP_PREFIX + "abc" + SS._TMP_SUFFIX)).write_bytes(b"cortado")
    assert SS.SharedStateKeeper(tmp_path, "x").load() is None
    assert not list(tmp_path.glob(SS._TMP_PREFIX + "*"))


# ---- Chromium real -----------------------------------------------------------------------------------------------------
_HTML = b"<!doctype html><title>t</title><h1 id=h>hola</h1>"
_LOG: list = []
_HITS = {"cache": 0}
_MU = threading.Lock()


class _H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"                     # conexiones persistentes: se puede ver si se comparten

    def log_message(self, *a):
        pass

    def do_GET(self):  # noqa: N802
        if not self.path.startswith("/favicon"):         # la del favicon puede llegar tarde: no cuenta
            with _MU:
                _LOG.append((self.client_address[1], self.path, self.headers.get("Cookie") or ""))
        body, extra = _HTML, []
        if self.path.startswith("/set"):
            v = self.path.split("v=", 1)[1]
            extra = [("Set-Cookie", f"dur={v}; Max-Age=3600; Path=/"), ("Set-Cookie", f"ses=s{v}; Path=/")]
        elif self.path.startswith("/cache"):
            with _MU:
                _HITS["cache"] += 1
                body = str(_HITS["cache"]).encode()
            extra = [("Cache-Control", "max-age=600")]
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def base():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


real = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@pytest.fixture()
def cfg(tmp_path):
    P.shutdown_bridge()
    yield Config(headless=Headless.OLD, storage_dir=tmp_path, evidence_dir=tmp_path / "_evidencia",
                 browser_model="shared", seal_key=S.generate_key(), min_delay_ms=0, max_delay_ms=0)
    P.shutdown_bridge()


def _navegadores_chromium() -> list:
    """Procesos de NAVEGADOR de Chromium de este proceso: los hijos directos del driver ``node`` (renderer, gpu,
    zygote y crashpad cuelgan del navegador, no del driver)."""
    def es_node(q) -> bool:                  # en Linux el driver se llama 'MainThread' (/proc/<pid>/comm): mirar el exe
        cl = q.cmdline()
        exe = os.path.basename((cl[0] if cl else "").replace("\\", "/")).lower()
        return (q.name() or "").lower().startswith("node") or exe.startswith("node")
    out = []
    for p in psutil.Process().children(recursive=True):
        try:
            nm = (p.name() or "").lower()
            padre = p.parent()
            if ("chrom" in nm or "headless" in nm) and padre is not None and es_node(padre):
                out.append(p)
        except psutil.Error:
            continue
    return out


_ESCRIBIR = """async (v) => {
  localStorage.setItem('k', v); sessionStorage.setItem('s', v);
  await new Promise((ok, mal) => { const q = indexedDB.open('db', 1);
    q.onupgradeneeded = () => q.result.createObjectStore('o');
    q.onsuccess = () => { const t = q.result.transaction('o', 'readwrite'); t.objectStore('o').put({v}, 'k');
                          t.oncomplete = () => { q.result.close(); ok(); }; t.onerror = mal; };
    q.onerror = mal; });
  const c = await caches.open('c'); await c.put('/cs', new Response(v));
  return true;
}"""

_LEER = """async () => {
  const dbs = (await indexedDB.databases()).map(d => d.name);
  let idb = null;
  if (dbs.includes('db')) idb = await new Promise((ok) => { const q = indexedDB.open('db');
    q.onsuccess = () => { const r = q.result.transaction('o').objectStore('o').get('k');
                          r.onsuccess = () => { q.result.close(); ok(r.result ? r.result.v : null); }; }; });
  return {cookie: document.cookie, ls: localStorage.getItem('k'), ss: sessionStorage.getItem('s'), dbs, idb,
          caches: await caches.keys()};
}"""


@real
def test_dos_identidades_del_mismo_origen_no_comparten_nada(cfg, base):
    # Mide la caché HTTP NATIVA de Chromium: con la caché inyectada puesta (por defecto) hay una ruta en el contexto y
    # Chromium la deja de usar, así que aquí se apaga.
    import dataclasses
    cfg = dataclasses.replace(cfg, resource_cache=None)
    with TalosBrowser(cfg) as b, b.context("ida") as ca, b.context("idb") as cb:
        assert P.get_bridge().navegadores_compartidos() == 1 and len(_navegadores_chromium()) == 1
        pa = ca.new_page()
        _LOG.clear()
        pa.goto(base + "/set?v=A1")
        assert pa.evaluate(_ESCRIBIR, "A")
        n0 = _HITS["cache"]
        # con patchright los init scripts van por una ruta y Chromium no usa su caché HTTP: cada fetch va al servidor
        k = 1 if B._STEALTH_DRIVER == "patchright" else 0
        assert pa.evaluate("fetch('/cache').then(r => r.text())") == str(n0 + 1)
        assert pa.evaluate("fetch('/cache').then(r => r.text())") == str(n0 + 1 + k)   # A: de su caché HTTP
        puertos_a = {p for p, _, _ in _LOG}
        _LOG.clear()
        pb = cb.new_page()
        pb.goto(base + "/")
        assert pb.evaluate(_LEER) == {"cookie": "", "ls": None, "ss": None, "dbs": [], "idb": None, "caches": []}
        assert pb.evaluate("fetch('/cache').then(r => r.text())") == str(n0 + 2 + k)   # B no usa la caché de A
        assert cb.cookies() == []
        assert all(ck == "" for _, _, ck in _LOG)                    # ninguna petición de B llevó la cookie de A
        assert puertos_a and not ({p for p, _, _ in _LOG} & puertos_a)   # ni una conexión de A
        assert pa.evaluate(_LEER) == {"cookie": "dur=A1; ses=sA1", "ls": "A", "ss": "A", "dbs": ["db"],
                                      "idb": "A", "caches": ["c"]}


@real
def test_estado_sellado_ida_y_vuelta(cfg, base):
    prof = Path(cfg.storage_dir) / "ida"
    with TalosBrowser(cfg) as b:
        with b.context("ida") as ca:
            pa = ca.new_page()
            pa.goto(base + "/set?v=SECRETO42")
            assert pa.evaluate(_ESCRIBIR, "A")
        raw = SS.state_path(prof).read_bytes()
        assert b"SECRETO42" not in raw and (raw.startswith(SS._MAGIC_DPAPI) or S.is_sealed(raw))
        with b.context("ida") as ca:
            pa = ca.new_page()
            pa.goto(base + "/")
            leido = pa.evaluate(_LEER)
            assert {c["name"]: c["value"] for c in ca.cookies()} == {"dur": "SECRETO42"}   # la de sesión no vuelve
            assert (leido["ls"], leido["idb"], leido["ss"]) == ("A", "A", None)
            assert leido["caches"] == []                               # Cache Storage no está en storage_state
        # el estado de otra identidad copiado aquí no se abre ni se pisa
        otra = Path(cfg.storage_dir) / "idb"
        otra.mkdir(exist_ok=True)
        shutil.copy(SS.state_path(prof), SS.state_path(otra))
        copia = SS.state_path(otra).read_bytes()
        with b.context("idb") as cb:
            assert cb.cookies() == []
        assert SS.state_path(otra).read_bytes() == copia


@real
def test_persist_session_cookies_repone_la_de_sesion_en_shared(cfg, base):
    cfg.persist_session_cookies = True
    with TalosBrowser(cfg) as b:
        with b.context("ida") as ca:
            ca.new_page().goto(base + "/set?v=Z9")
        with b.context("ida") as ca:
            assert {c["name"]: c["value"] for c in ca.cookies()} == {"dur": "Z9", "ses": "sZ9"}


@real
def test_save_session_guarda_el_estado_antes_de_cerrar(cfg, base):
    prof = Path(cfg.storage_dir) / "ida"
    with TalosBrowser(cfg) as b, b.context("ida") as ca:
        ca.new_page().goto(base + "/set?v=Q1")
        assert not SS.state_path(prof).exists()
        assert b.save_session(ca) == 0                                  # sin persist_session_cookies: 0 de sesión
        assert [c["name"] for c in SS.read_state(prof, key=cfg.seal_key)["cookies"]] == ["dur"]


@real
def test_la_misma_identidad_en_dos_hilos_da_profile_in_use(cfg):
    cfg.identity_wait_s = 0
    dentro, soltar, err = threading.Event(), threading.Event(), []

    def dueño():
        try:
            with TalosBrowser(cfg) as b, b.context("ida"):
                dentro.set()
                soltar.wait(30)
        except Exception as exc:  # noqa: BLE001
            err.append(exc)
            dentro.set()
    h = threading.Thread(target=dueño)
    h.start()
    try:
        assert dentro.wait(60) and not err
        with pytest.raises(ProfileInUseError):
            with TalosBrowser(cfg) as b2, b2.context("ida"):
                pass
    finally:
        soltar.set()
        h.join(60)
    assert not err


@real
def test_reparto_por_contextos_y_cierre_por_ocio(cfg, monkeypatch):
    monkeypatch.setattr(P, "SHARED_IDLE_S", 0.3)
    cfg.shared_contexts_per_browser = 2
    with TalosBrowser(cfg) as b:
        br = P.get_bridge()
        with b.context("a"), b.context("b"):
            assert br.navegadores_compartidos() == 1
            with b.context("c"):
                assert br.navegadores_compartidos() == 2 and len(_navegadores_chromium()) == 2
        fin = time.monotonic() + 20
        while time.monotonic() < fin and (br.navegadores_compartidos() or _navegadores_chromium()):
            time.sleep(0.2)
        assert br.navegadores_compartidos() == 0 and _navegadores_chromium() == []
        with b.context("a") as ca:                                     # y se vuelve a lanzar al pedirlo
            assert ca.new_page().evaluate("1 + 1") == 2
        assert br.stats["navegadores_compartidos"] == 3


@real
def test_chromium_compartido_caido_no_pisa_el_estado_y_se_relanza(cfg, base):
    prof = Path(cfg.storage_dir) / "ida"
    with TalosBrowser(cfg) as b:
        with b.context("ida") as ca:
            ca.new_page().goto(base + "/set?v=ANTES")
        antes = SS.state_path(prof).read_bytes()
        with b.context("ida") as ca:
            ca.new_page().goto(base + "/set?v=DESPUES")
            navs = _navegadores_chromium()
            assert len(navs) == 1
            navs[0].kill()
            navs[0].wait(10)
        assert SS.state_path(prof).read_bytes() == antes               # no se escribió nada por un muerto
        with b.context("ida") as ca:                                    # el siguiente contexto lanza otro Chromium
            assert {c["name"]: c["value"] for c in ca.cookies()} == {"dur": "ANTES"}
        assert P.get_bridge().stats["navegadores_caidos"] == 1


@real
def test_capturas_de_pagina_completa_van_de_a_dos_por_chromium(cfg, base, monkeypatch):
    """Chromium hace el trabajo de cada captura en UN hilo de su proceso de navegador: las de sus contextos van en fila
    y cada una retiene su imagen mientras espera. La puerta deja ``SHARED_FULLPAGE_CAPTURES`` (2) a la vez por
    Chromium compartido; las capturas de la ventana visible no esperan."""
    import asyncio
    import importlib

    PaginaAsync = importlib.import_module(f"{B._STEALTH_DRIVER}.async_api").Page    # la del driver en uso
    original = PaginaAsync.screenshot
    vuelo = {"ahora": 0, "max": 0}

    async def contada(self, **kw):                     # corre en el loop del puente: sin carreras entre hilos
        vuelo["ahora"] += 1
        vuelo["max"] = max(vuelo["max"], vuelo["ahora"])
        try:
            await asyncio.sleep(0.4)
            return await original(self, **kw)
        finally:
            vuelo["ahora"] -= 1
    monkeypatch.setattr(PaginaAsync, "screenshot", contada)
    for completa, esperado in ((True, 2), (False, 4)):
        vuelo["max"] = 0
        listos, err = threading.Barrier(4, timeout=60), []

        def uno(i):
            try:
                with TalosBrowser(cfg) as b, b.context(f"id{i}") as c:
                    pg = c.new_page()
                    pg.goto(base + "/")
                    listos.wait()
                    assert pg.screenshot(full_page=completa)[:4] == b"\x89PNG"
                    listos.wait()                       # nadie cierra su contexto antes de que todos capturen
            except Exception as exc:  # noqa: BLE001
                err.append(exc)
        hs = [threading.Thread(target=uno, args=(i,)) for i in range(4)]
        for h in hs:
            h.start()
        for h in hs:
            h.join(120)
        assert not err and P.get_bridge().navegadores_compartidos() == 1
        assert vuelo["max"] == esperado, (completa, vuelo)


@real
def test_la_guarda_ssrf_sale_por_el_proxy_del_contexto_compartido(cfg, monkeypatch):
    """El proxy local de ``block_private_networks`` va en el CONTEXTO (``new_context(proxy=...)``), no en el Chromium
    compartido. La ruta sola no ve el salto de una redirección (``tests/test_netguard.py``): si el proxy del contexto
    no se aplicara, la redirección a 127.0.0.2 entregaría el contenido interno."""
    from talos import Talos
    from talos import netguard as ng
    real_br = ng.blocked_reason
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real_br(ip))
    golpes = []

    class _Interno(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            golpes.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "15")
            self.end_headers()
            self.wfile.write(b"SECRETO-INTERNO")
    interno = http.server.ThreadingHTTPServer(("127.0.0.2", 0), _Interno)
    threading.Thread(target=interno.serve_forever, daemon=True).start()
    dest = f"http://127.0.0.2:{interno.server_address[1]}/x"

    class _Salta(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", dest)
            self.send_header("Content-Length", "0")
            self.end_headers()
    pub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Salta)
    threading.Thread(target=pub.serve_forever, daemon=True).start()
    try:
        cfg.block_private_networks = True
        r = Talos(config=cfg).read(f"http://127.0.0.1:{pub.server_address[1]}/salta", prefer_http=False)
        assert r.ok is False and "127.0.0.2" in (r.error or "") and golpes == []
    finally:
        for s in (pub, interno):
            s.shutdown()
            s.server_close()


@real
def test_parallelbatch_con_shared(cfg, base):
    from talos import Talos
    from talos.concurrent import ParallelBatch
    from talos.recipe import Recipe
    r = Recipe("lectura", start_url=base + "/")
    r.goto(url="{start_url}")
    r.add_step("extract")
    r.add_field("titulo", selector="#h")
    out = ParallelBatch(lambda: Talos(config=cfg), max_workers=3).run(r, [f"q{i}" for i in range(6)])
    assert [x.ok and (x.data or {}).get("titulo") for x in out] == ["hola"] * 6
    assert P.get_bridge().stats["navegadores_compartidos"] == 1         # 3 contextos a la vez caben en uno (tope 4)


@real
def test_shared_con_seal_profile_y_sin_clave_falla_antes_de_lanzar(tmp_path, monkeypatch):
    """``seal_profile`` promete que nada de la cuenta queda en claro en disco: con ``shared`` (que guarda
    ``.talos_state``) y sin clave, error claro antes de abrir el contexto, no un estado en claro con aviso."""
    from talos import sealedprofile as SP
    monkeypatch.setattr(SP, "applies", lambda config: bool(getattr(config, "seal_profile", False)))
    P.shutdown_bridge()
    c = Config(headless=Headless.OLD, storage_dir=tmp_path, browser_model="shared", seal_profile=True,
               min_delay_ms=0, max_delay_ms=0)
    try:
        with TalosBrowser(c) as b:
            with pytest.raises(S.SealKeyError, match="shared"):
                with b.context("a"):
                    pass
        assert not SS.state_path(tmp_path / "a").exists()
    finally:
        P.shutdown_bridge()
