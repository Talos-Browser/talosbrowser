"""Correcciones de la auditoria de promesas: require_proxy en Talos.run (BUG-4), credenciales de proxy en Chromium
(BUG-5), hash de la evidencia (BUG-7), provenance en la ruta Source y en read() (F5), trace en context() (J8), CLI
(BUG-12/13) y perfiles con rutas largas. Casi todo con el Playwright falso de ``_fake_pw``; el proxy con auth usa
Chromium real y se omite si no esta."""
import base64
import hashlib
import http.server
import json
import os
import threading
import types
import zipfile
from pathlib import Path

import pytest
from _fake_pw import FakeContext, FakePW

from talos import EgressError, Talos
from talos.browser import TalosBrowser, playwright_proxy, trace_path
from talos.cli import main as cli_main
from talos.config import Config
from talos.evidence import capture
from talos.provenance import EvidenceLedger, generate_keypair, verify_file
from talos.sources.base import Source


# ---- dobles --------------------------------------------------------------------------------------------------
class _Tracing:
    def __init__(self):
        self.started = False
        self.stopped_to = None

    def start(self, **kw):
        self.started = True

    def stop(self, path=None):
        self.stopped_to = path
        Path(path).write_bytes(b"PK-trace")


class _Page:
    url = "http://127.0.0.1:1/x"

    def __init__(self, html="<html>\n<body>\nhola\n</body>\n</html>\n"):
        self._html = html

    def goto(self, url, **kw):
        return None

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, ms):
        pass

    def content(self):
        return self._html

    def screenshot(self, path=None, **kw):
        Path(path).write_bytes(b"png")

    def evaluate(self, *a, **k):
        return None


class _Ctx(FakeContext):
    def __init__(self):
        super().__init__()
        self.tracing = _Tracing()

    def new_page(self):
        return _Page()


class _Fuente(Source):
    name = "f"
    start_url = "http://127.0.0.1:1/"
    requires_captcha = False

    def navigate(self, page, query):
        page.goto(self.start_url)

    def submit(self, page):
        pass

    def extract(self, page):
        return "dato"

    def success_check(self):
        return None


@pytest.fixture
def fake_pw(monkeypatch):
    """Todo ``TalosBrowser.start()`` queda con el Playwright falso; devuelve la lista de lanzamientos."""
    pw = FakePW(_Ctx)

    def start(self):
        self._pw = pw
        return self
    monkeypatch.setattr(TalosBrowser, "start", start)
    return pw


def _cfg(tmp_path, **kw):
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", min_delay_ms=0, max_delay_ms=0, **kw)


# ---- BUG-4 / I7: require_proxy fail-closed --------------------------------------------------------------------
def test_require_proxy_talos_run_no_sale_por_la_ip_directa(tmp_path):
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        fuente = _Fuente()
        fuente.start_url = f"http://127.0.0.1:{srv.server_address[1]}/"
        res = Talos(sources=[fuente], config=_cfg(tmp_path, require_proxy=True)).run("f", "q")
    finally:
        srv.shutdown()
    assert res.ok is False and "fail-closed" in (res.error or "")
    assert hits == []                                        # 0 peticiones directas
    assert not (tmp_path / "perfiles").exists()              # ni siquiera se abrio un perfil


def test_require_proxy_context_lanza_egress_error_antes_de_abrir(tmp_path):
    pw = FakePW(_Ctx)
    br = TalosBrowser(_cfg(tmp_path, require_proxy=True))
    br._pw = pw
    with pytest.raises(EgressError):
        with br.context("x"):
            pass
    assert pw.chromium.launches == []
    assert not (tmp_path / "perfiles").exists()


def test_require_proxy_con_proxy_si_lanza(tmp_path):
    pw = FakePW(_Ctx)
    br = TalosBrowser(_cfg(tmp_path, require_proxy=True, proxy="http://127.0.0.1:9"))
    br._pw = pw
    with br.context("x"):
        pass
    assert len(pw.chromium.launches) == 1


# ---- BUG-5 / I6: credenciales del proxy ---------------------------------------------------------------------------
def test_playwright_proxy_separa_credenciales_con_percent_decoding():
    assert playwright_proxy(None) is None
    assert playwright_proxy("http://h:3128") == {"server": "http://h:3128"}
    assert playwright_proxy("http://usr:cl%40ve%3A1@10.0.0.1:3128") == {
        "server": "http://10.0.0.1:3128", "username": "usr", "password": "cl@ve:1"}
    assert playwright_proxy("http://solo@h:80") == {"server": "http://h:80", "username": "solo"}
    assert playwright_proxy("http://u:p@[::1]:8080")["server"] == "http://[::1]:8080"


def test_context_pasa_username_y_password_a_playwright(tmp_path):
    pw = FakePW(_Ctx)
    br = TalosBrowser(_cfg(tmp_path, proxy="http://usr:clave@127.0.0.1:3128"))
    br._pw = pw
    with br.context("x"):
        pass
    assert pw.chromium.launches[0][1]["proxy"] == {"server": "http://127.0.0.1:3128",
                                                   "username": "usr", "password": "clave"}


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_chromium_real_autentica_contra_proxy_con_basic_auth(tmp_path):
    cred = "Basic " + base64.b64encode(b"usr:cla ve").decode()
    visto = []

    class P(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            auth = self.headers.get("Proxy-Authorization")
            visto.append(auth)
            if auth != cred:
                self.send_response(407)
                self.send_header("Proxy-Authenticate", 'Basic realm="t"')
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"<html><body><p id='d'>via-proxy</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), P)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = _cfg(tmp_path, proxy=f"http://usr:cla%20ve@127.0.0.1:{srv.server_address[1]}", nav_timeout_ms=15000)
        with TalosBrowser(cfg) as br:
            with br.context("p") as ctx:
                page = ctx.new_page()
                page.goto("http://destino.prueba:8123/")      # host que NO resuelve: solo llega por el proxy
                assert page.inner_text("#d") == "via-proxy"
    finally:
        srv.shutdown()
    assert cred in visto


# ---- BUG-7 / F2: el hash es el del archivo ------------------------------------------------------------------------
def test_evidencia_sha256_coincide_con_los_bytes_del_archivo(tmp_path):
    ev = capture(_Page(), tmp_path, "caso")
    data = Path(ev.html_path).read_bytes()
    assert b"\r\n" not in data
    assert hashlib.sha256(data).hexdigest() == ev.sha256


# ---- F5: provenance en la ruta Source y en read() ----------------------------------------------------------------
def test_talos_run_source_sella_la_evidencia_en_el_ledger(tmp_path, fake_pw):
    led = tmp_path / "prov.jsonl"
    res = Talos(sources=[_Fuente()], config=_cfg(tmp_path, provenance_ledger=led)).run("f", "q")
    assert res.ok and res.evidence is not None
    filas = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(filas) == 1 and filas[0]["sha256"] == res.evidence.sha256
    assert verify_file(led).ok


def test_talos_run_sin_ledger_no_crea_nada(tmp_path, fake_pw):
    Talos(sources=[_Fuente()], config=_cfg(tmp_path)).run("f", "q")
    assert not (tmp_path / "prov.jsonl").exists()


def test_read_evidence_navegador_sella_y_sin_evidence_no(tmp_path, fake_pw):
    led = tmp_path / "prov.jsonl"
    t = Talos(config=_cfg(tmp_path, provenance_ledger=led))
    r = t.read("http://127.0.0.1:1/", prefer_http=False)
    assert r.ok and not led.exists()                         # sin evidence=True no se sella
    r = t.read("http://127.0.0.1:1/", prefer_http=False, evidence=True)
    assert r.evidence is not None
    filas = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert [f["sha256"] for f in filas] == [r.evidence.sha256]


def test_read_evidence_http_sella(tmp_path):
    body = b"<html><body><h1>Titulo</h1><p>" + b"texto " * 200 + b"</p></body></html>"

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    led = tmp_path / "prov.jsonl"
    try:
        r = Talos(config=_cfg(tmp_path, provenance_ledger=led)).read(
            f"http://127.0.0.1:{srv.server_address[1]}/", evidence=True)
    finally:
        srv.shutdown()
    assert r.ok and r.evidence is not None and r.metadata.get("path") == "http"
    assert [json.loads(x)["sha256"] for x in led.read_text(encoding="utf-8").splitlines()] == [r.evidence.sha256]


# ---- J8: trace en context() ------------------------------------------------------------------------------------
def test_trace_en_talos_run_source(tmp_path, fake_pw):
    res = Talos(sources=[_Fuente()], config=_cfg(tmp_path, trace=True)).run("f", "q")
    z = Path(res.meta["trace"])
    assert z.exists() and z.parent == (tmp_path / "ev").resolve() and z.name == "f_trace.zip"


def test_trace_apagado_o_sin_etiqueta_no_traza(tmp_path, fake_pw):
    res = Talos(sources=[_Fuente()], config=_cfg(tmp_path)).run("f", "q")
    assert "trace" not in res.meta
    br = TalosBrowser(_cfg(tmp_path, trace=True))
    br._pw = fake_pw
    with br.context("x") as ctx:                              # sin trace_label: el runner conserva el suyo
        pass
    assert ctx.tracing.started is False and br.last_trace is None


def test_trace_label_hostil_no_escapa_de_evidence_dir(tmp_path):
    p = trace_path(_cfg(tmp_path), "../../x/..\\y")
    assert (tmp_path / "ev").resolve() in p.parents


# ---- CLI --------------------------------------------------------------------------------------------------------
def test_cli_explore_sale_con_codigo_distinto_de_cero_si_no_llega(monkeypatch, capsys):
    import talos.agent as agent
    import talos.cli as cli
    from talos.recipe import Recipe
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: object())
    vistos = {}

    def falso(objective, url, model, **kw):
        vistos.update(kw)
        return types.SimpleNamespace(ok=vistos["name"] == "bien", note="n", recipe=Recipe("r", start_url=url))
    monkeypatch.setattr(agent, "explore", falso)
    with pytest.raises(SystemExit) as e:
        cli_main(["explore", "http://127.0.0.1:1/", "obj", "--name", "mal"])
    assert e.value.code == 1
    assert cli_main(["explore", "http://127.0.0.1:1/", "obj", "--name", "bien"]) is None


def test_cli_explore_corpus_llega_a_la_config(monkeypatch, tmp_path):
    import talos.agent as agent
    import talos.cli as cli
    from talos.recipe import Recipe
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: object())
    vistos = {}

    def falso(objective, url, model, **kw):
        vistos.update(kw)
        return types.SimpleNamespace(ok=True, note="n", recipe=Recipe("r", start_url=url))
    monkeypatch.setattr(agent, "explore", falso)
    cli_main(["explore", "http://127.0.0.1:1/", "obj", "--corpus", str(tmp_path / "c")])
    assert Path(vistos["config"].corpus_dir) == tmp_path / "c"


def _ledger(path, firmado):
    priv, pub = generate_keypair() if firmado else (None, None)
    led = EvidenceLedger(path, private_pem=priv)
    for i in range(3):
        led.append(sha256=hashlib.sha256(str(i).encode()).hexdigest(), url="http://x/", captured_at="t")
    return pub


def _verify(*args):
    with pytest.raises(SystemExit) as e:
        cli_main(["verify-evidence", *map(str, args)])
    return e.value.code


def test_verify_evidence_codigos_de_salida(tmp_path):
    sin = tmp_path / "sin.jsonl"
    _ledger(sin, False)
    assert _verify(sin) == 2                                  # integro pero sin autenticar
    assert _verify(sin, "--allow-unsigned") == 0
    assert _verify(sin, "--expected-count", 3, "--allow-unsigned") == 0
    assert _verify(sin, "--expected-count", 2, "--allow-unsigned") == 1   # ancla que no coincide = falla
    con = tmp_path / "firmado.jsonl"
    pub = _ledger(con, True)
    assert _verify(con, "--pubkey", pub) == 0
    assert _verify(con) == 2                                  # firmado, sin clave: no autenticado (no "falla")
    assert _verify(con, "--allow-unsigned") == 0              # hace lo que dice
    filas = con.read_text(encoding="utf-8").splitlines()
    e0 = json.loads(filas[0])
    e0["sha256"] = "0" * 64
    mal = tmp_path / "mal.jsonl"
    mal.write_text("\n".join([json.dumps(e0)] + filas[1:]) + "\n", encoding="utf-8")
    assert _verify(mal, "--allow-unsigned") == 1              # alterar el contenido sigue fallando
    assert _verify(mal, "--pubkey", pub) == 1


def test_verify_evidence_help_documenta_el_2_y_el_ancla(capsys):
    with pytest.raises(SystemExit):
        cli_main(["verify-evidence", "--help"])
    out = capsys.readouterr().out
    assert "  2  " in out and "NO autenticada" in out and "--expected-count" in out and "TRUNCADO" in out


def _perfil(raiz: Path, identidad: str):
    d = raiz / identidad
    d.mkdir(parents=True)
    (d / "Default").mkdir()
    (d / "Default" / "Cookies").write_bytes(b"c")
    return d


def test_cli_storage_dir_y_include_session_en_export_import(tmp_path):
    from talos.session_cookies import SESSION_FILE
    a, b = tmp_path / "a", tmp_path / "b"
    d = _perfil(a, "id1")
    (d / SESSION_FILE).write_bytes(b"sesion")
    z1, z2 = tmp_path / "sinses.zip", tmp_path / "conses.zip"
    cli_main(["export-profile", "id1", str(z1), "--storage-dir", str(a)])
    cli_main(["export-profile", "id1", str(z2), "--storage-dir", str(a), "--include-session"])
    assert SESSION_FILE not in zipfile.ZipFile(z1).namelist()
    assert SESSION_FILE in zipfile.ZipFile(z2).namelist()
    cli_main(["import-profile", "id1", str(z2), "--storage-dir", str(b)])
    assert (b / "id1" / "Default" / "Cookies").read_bytes() == b"c"


# ---- import_profile: rutas largas y anti zip-slip ------------------------------------------------------------------
@pytest.mark.skipif(os.name != "nt", reason="el limite de 260 caracteres es de Windows")
def test_import_profile_con_rutas_de_mas_de_260_caracteres(tmp_path):
    from talos.session import export_profile, import_profile
    largo = "/".join(["d" * 40] * 6) + "/archivo.bin"          # ~250 caracteres relativos
    zin = tmp_path / "p.zip"
    with zipfile.ZipFile(zin, "w") as z:
        z.writestr(largo, b"datos")
    dest = import_profile(tmp_path / "perfiles", "ident", zin)
    assert len(str(dest / largo)) > 260
    zout = export_profile(tmp_path / "perfiles", "ident", tmp_path / "out.zip")
    assert largo in zipfile.ZipFile(zout).namelist()
    assert zipfile.ZipFile(zout).read(largo) == b"datos"


@pytest.mark.parametrize("nombre", ["../fuera.txt", "a/../../fuera.txt", "..\\fuera.txt", "/abs.txt", "C:/abs.txt",
                                    "../perfiles2/x"])
def test_import_profile_sigue_rechazando_zip_slip(tmp_path, nombre):
    from talos.session import import_profile
    zin = tmp_path / "mal.zip"
    with zipfile.ZipFile(zin, "w") as z:
        z.writestr("ok.txt", b"ok")
        z.writestr(nombre, b"x")
    with pytest.raises(ValueError, match="traversal"):
        import_profile(tmp_path / "perfiles", "ident", zin)
    assert not (tmp_path / "fuera.txt").exists()
    assert not (tmp_path / "perfiles" / "ident" / "ok.txt").exists()     # nada se escribio a medias
