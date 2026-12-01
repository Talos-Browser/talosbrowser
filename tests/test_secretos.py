"""Centinela de secretos: un sitio local (127.0.0.1, puerto libre) pone una cookie de sesión, recibe un formulario con
una contraseña y devuelve un token en una cabecera y en la query de una redirección. Cada secreto es un centinela
único (``CENTINELA-<uuid>-…``). Se corren los flujos que escriben a disco o a logs y se busca el centinela en todo lo
que emiten los loggers ``talos.*`` (DEBUG), en los archivos de ``evidence_dir``, ledgers, DLQ y trazas, en los spans
de OpenTelemetry y en los textos de error de las APIs públicas.

Lugares PROHIBIDOS (la prueba falla si el centinela aparece): logs, mensajes de error/excepción, ``repr``, DLQ,
libro de envíos, cadena de procedencia, spans, ``meta`` del resultado, WARC (con ``evidence_warc_secrets=False``).
Lugares POR DISEÑO (se clasifican aparte, no son fuga): el perfil de Chromium y el almacén de la cuenta, la
evidencia que guarda la página (HTML, captura), la URL pedida (la dio quien llama o la eligió el sitio) y el zip de
``Config.trace`` (Playwright guarda cookies, cabeceras y lo tecleado: ver docs/GUIA.md)."""
from __future__ import annotations

import gzip
import json
import logging
import socket
import threading
import time
import uuid
import warnings
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import pytest
from _http_ctx import HttpContext

from talos import Config, RecipeRunner, Talos
from talos.config import Headless
from talos.cookiesession import TalosSession
from talos.http import close_pool, make_requester
from talos.recipe import Recipe

CENT = f"CENTINELA-{uuid.uuid4().hex}"
PWD = CENT + "-pwd"          # contraseña tecleada en el formulario
CK = CENT + "-ck"            # valor de la cookie de sesión
REN = CENT + "-ren"          # cookie renovada en otra respuesta
HDR = CENT + "-hdr"          # token devuelto en una cabecera
QRY = CENT + "-qry"          # token en la query de la redirección
PII = CENT + "-pii"          # la business-key (cédula) con redact_pii
CENT_B = CENT.encode()

LOGIN = (b'<html><body><form method="post" action="/login">'
         b'<input id="u" name="u"><input id="p" name="p" type="password">'
         b'<input id="corta" name="c" type="password" maxlength="4">'
         b'<button id="entrar" type="submit">Entrar</button></form></body></html>')
FIN = b'<html><body><h1 id="estado">VIGENTE</h1></body></html>'


class _Sitio(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, status, body=b"", ctype="text/html; charset=utf-8", extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Auth-Token", HDR)
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _con_sesion(self) -> bool:
        return f"sid={CK}" in (self.headers.get("Cookie") or "")

    def do_GET(self):
        p = self.path
        if p.startswith("/login"):
            self._send(200, LOGIN)
        elif p.startswith("/fin"):
            self._send(200, FIN, extra=(("Set-Cookie", f"ren={REN}; Path=/"),))
        elif p.startswith("/panel") or p.startswith("/archivo"):
            if not self._con_sesion():
                self._send(302, extra=(("Location", f"/login?next=/panel&token={QRY}"),))
            elif p.startswith("/archivo"):
                self._send(200, b"a,b\n1,2\n", "text/csv",
                           (("Content-Disposition", 'attachment; filename="r.csv"'),
                            ("Set-Cookie", f"ren={REN}; Path=/")))
            else:
                self._send(200, FIN, extra=(("Set-Cookie", f"ren={REN}; Path=/"),))
        elif p.startswith("/caido"):
            self._send(500, b"<html><body>error interno</body></html>")
        else:
            self._send(404, b"no")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(n).decode())
        if self.path.startswith("/login") and form.get("p") == [PWD]:
            self._send(302, extra=(("Location", f"/fin?token={QRY}"),
                                   ("Set-Cookie", f"sid={CK}; Path=/; HttpOnly")))
        else:
            self._send(200, LOGIN)


@pytest.fixture(scope="module")
def hay_chromium():
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
    except Exception:  # noqa: BLE001
        pytest.skip("Chromium de Playwright no disponible")


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Sitio)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)
    close_pool()


class _Captura(logging.Handler):
    """Todo lo que emiten los loggers ``talos.*`` tal como lo escribiría un handler (mensaje + traza)."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.textos: list = []

    def emit(self, record):
        try:
            self.textos.append(f"{record.name}: {self.format(record)}")
        except Exception:  # noqa: BLE001 — un mensaje mal formado igual se mira crudo
            self.textos.append(f"{record.name}: {record.msg!r} {record.args!r}")


@pytest.fixture
def logs(monkeypatch):
    raiz = logging.getLogger("talos")
    cap = _Captura()
    previo = raiz.level
    raiz.setLevel(logging.DEBUG)
    raiz.addHandler(cap)
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        yield cap
        cap.textos += [f"warning: {w.message}" for w in avisos]
    raiz.removeHandler(cap)
    raiz.setLevel(previo)


def _expandir(nombre: str, data: bytes, prof: int = 0):
    """El archivo y, si es zip o gzip, su contenido descomprimido (el centinela no se ve comprimido)."""
    yield nombre, data
    if prof > 2:
        return
    if data[:2] == b"\x1f\x8b":
        try:
            yield from _expandir(nombre + "!gz", gzip.decompress(data), prof + 1)
        except Exception:  # noqa: BLE001
            pass
    if data[:4] == b"PK\x03\x04":
        try:
            import io
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for m in z.namelist():
                    yield from _expandir(f"{nombre}!{m}", z.read(m), prof + 1)
        except Exception:  # noqa: BLE001
            pass


def _tipo(tras: str) -> str:
    """'pwd'/'ck'/'ren'/'hdr'/'qry'/'pii'/… según el sufijo que sigue al centinela."""
    return tras[1:4].rstrip("'\"&;,} \\\r\n")


def _archivos_con_centinela(*raices: Path) -> list:
    """[(archivo, tipo, fragmento)] de cada aparición del centinela (también dentro de zip/gzip)."""
    hits = []
    for raiz in raices:
        if not raiz.exists():
            continue
        for p in sorted([raiz] if raiz.is_file() else raiz.rglob("*")):
            if p.is_file():
                for nombre, data in _expandir(str(p), p.read_bytes()):
                    i = data.find(CENT_B)
                    while i >= 0:
                        tras = data[i + len(CENT_B):i + len(CENT_B) + 4].decode("latin-1")
                        hits.append((nombre, _tipo(tras), repr(data[max(0, i - 60):i + len(CENT_B) + 4])))
                        i = data.find(CENT_B, i + 1)
    return hits


def _textos_con_centinela(etiqueta: str, *cosas) -> list:
    """[(lugar, tipo, fragmento)] de cada aparición del centinela en textos (o su ``repr``)."""
    hits = []
    for c in cosas:
        t = c if isinstance(c, str) else repr(c)
        i = t.find(CENT)
        while i >= 0:
            hits.append((etiqueta, _tipo(t[i + len(CENT):i + len(CENT) + 4]), t[max(0, i - 80):i + len(CENT) + 4]))
            i = t.find(CENT, i + 1)
    return hits


def _fuera_de_lugar(hits: list, permitidos: dict) -> list:
    """Los hallazgos cuyo tipo NO está permitido en su lugar. ``permitidos``: {sufijo del lugar: {tipos}}."""
    malos = []
    for lugar, tipo, frag in hits:
        ok = set().union(*[v for k, v in permitidos.items() if lugar.lower().endswith(k)] or [set()])
        if tipo not in ok:
            malos.append(f"{lugar} [{tipo}]: …{frag}…")
    return malos


def _afirmar_sin_fugas(hits: list, permitidos: dict) -> None:
    malos = _fuera_de_lugar(hits, permitidos)
    assert malos == [], "centinela fuera de lugar:\n" + "\n".join(malos)


def _exc_texto(exc: BaseException) -> str:
    partes = []
    while exc is not None:
        partes += [type(exc).__name__, str(exc), repr(exc), repr(exc.args)]
        exc = exc.__cause__ or exc.__context__
    return " | ".join(partes)


def _receta(base: str, *, escribe: bool, sel_pwd: str = "#p") -> Recipe:
    r = Recipe("acceso", start_url=base + "/login", params=["u", "p"])
    if escribe:
        r.submit_gate = {"hash_key": True}
    r.goto()
    r.fill("Usuario", "{u}", selector="#u")
    r.fill("Contraseña", "{p}", selector=sel_pwd)
    r.click("Entrar", selector="#entrar", nav=True, submit=escribe)
    r.add_step("extract")
    r.add_field("estado", selector="#estado")
    return r


def _cfg(tmp_path: Path, **kw) -> Config:
    return Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                  min_delay_ms=0, max_delay_ms=0, **kw)


def _exportador_otel(monkeypatch):
    """Exportador en memoria SIN fijar el proveedor global (se fija una sola vez por proceso y test_otel lo usa):
    durante la prueba ``trace.get_tracer`` resuelve a este proveedor."""
    try:
        import opentelemetry.sdk.trace  # noqa: F401
    except ImportError:                                # sin el extra [otel]: el resto del barrido sigue
        return None
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    exp = InMemorySpanExporter()
    prov = TracerProvider()
    prov.add_span_processor(SimpleSpanProcessor(exp))
    monkeypatch.setattr(trace, "get_tracer", lambda *a, **k: prov.get_tracer(*a, **k))
    return exp


def _spans_texto(exp) -> list:
    return [f"{s.name} {dict(s.attributes or {})} {[(e.name, dict(e.attributes or {})) for e in s.events]} "
            f"{s.status.description}" for s in exp.get_finished_spans()]


TODOS = {"pwd", "pwm", "ck", "ren", "hdr", "qry", "pii"}
POR_DISENO = {
    # evidencia de la página: es el dato
    ".html": TODOS, ".png": TODOS, ".jpg": TODOS, ".pdf": TODOS, ".mhtml": TODOS,
    # WARC: la URL pedida (target, línea de petición, Location) y una cabecera PROPIA del sitio (Talos censura
    # Cookie/Set-Cookie/Authorization/Proxy-Authorization; un X-Auth-Token es del sitio y se conserva: docs/GUIA.md)
    ".warc.gz!gz": {"qry", "hdr"},
    # cadena de procedencia: la URL y la consulta (business-key) son la identidad de la evidencia
    "procedencia.jsonl": {"qry", "pii"},
    # RunResult: query y URL son lo que pidió quien llama
    ".repr": {"pii", "qry"},
}


# ---- run_recipe: contraseña tecleada, redact_pii, libro de envíos, DLQ, procedencia, WARC, otel ----------------
def test_receta_de_acceso_no_filtra_secretos(hay_chromium, base, tmp_path, logs, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    exp = _exportador_otel(monkeypatch)
    try:
        import warcio  # noqa: F401
        hay_warc = True
    except ImportError:                                # sin el extra [warc]: el resto del barrido sigue
        hay_warc = False
    cfg = _cfg(tmp_path, provenance_ledger=tmp_path / "procedencia.jsonl", evidence_warc=hay_warc,
               otel=exp is not None, secret_params=("p",))
    rr = RecipeRunner(Talos(config=cfg))
    vals = {"u": "demo", "p": PWD}
    ok = rr.run(_receta(base, escribe=False), PII, params=vals, dlq=tmp_path / "dlq.jsonl", redact_pii=True)
    # escritura sin confirmación → AMBIGUA: pasa por el libro de envíos y por la DLQ
    amb = rr.run(_receta(base, escribe=True), PII, params=vals, submit_ledger=tmp_path / "envios.jsonl",
                 dlq=tmp_path / "dlq.jsonl", redact_pii=True)
    # el paso de la contraseña no encuentra su campo
    malo = rr.run(_receta(base, escribe=False, sel_pwd="#no-existe"), PII, params=vals,
                  dlq=tmp_path / "dlq.jsonl", redact_pii=True)
    # L0: la query no cumple su patrón → cuarentena → DLQ con redact_pii
    r0 = _receta(base, escribe=False)
    r0.param_patterns = {"query": "^[0-9]+$"}
    cuar = rr.run(r0, PII, params=vals, dlq=tmp_path / "dlq.jsonl", redact_pii=True)
    assert ok.ok and ok.data.get("estado") == "VIGENTE", ok.error
    assert amb.ambiguous and not malo.ok and cuar.quarantined

    # SIN secret_params (como antes): meta sigue llevando lo tecleado (opt-in), pero el ECO de un campo password
    # que no pegó (maxlength) ya no pone el valor en el error: es un mensaje, no un dato
    sin = RecipeRunner(Talos(config=_cfg(tmp_path / "sin")))
    previo = sin.run(_receta(base, escribe=False), "q", params=vals)
    eco = sin.run(_receta(base, escribe=True, sel_pwd="#corta"), "q", params=vals,
                  submit_ledger=tmp_path / "sin" / "envios.jsonl", dlq=tmp_path / "sin" / "dlq.jsonl")
    assert PWD in json.dumps(previo.meta, default=str)
    assert not eco.ok and "campo password" in (eco.error or ""), eco.error

    hits = []
    for etiqueta, res in (("ok", ok), ("ambigua", amb), ("malo", malo), ("cuarentena", cuar), ("eco", eco)):
        if res is not eco:
            hits += _textos_con_centinela(f"{etiqueta}.meta", json.dumps(res.meta, default=str, ensure_ascii=False))
        hits += _textos_con_centinela(f"{etiqueta}.error", res.error or "")
        if res is not eco:                            # sin el flag, repr(meta) lleva lo tecleado (opt-in)
            hits += _textos_con_centinela(f"{etiqueta}.data", json.dumps(res.data, default=str))
            hits += _textos_con_centinela(f"{etiqueta}.repr", repr(res))
    hits += _textos_con_centinela("log", *logs.textos)
    hits += _textos_con_centinela("otel", *(_spans_texto(exp) if exp is not None else []))
    for f in ("envios.jsonl", "dlq.jsonl", "procedencia.jsonl", "sin/envios.jsonl", "sin/dlq.jsonl"):
        hits += _archivos_con_centinela(tmp_path / f)
    hits += _archivos_con_centinela(cfg.evidence_dir, tmp_path / "sin" / "ev")
    _afirmar_sin_fugas(hits, POR_DISENO)
    assert exp is None or exp.get_finished_spans(), "sin spans: la prueba de otel no miró nada"
    assert not hay_warc or list(cfg.evidence_dir.glob("*.warc.gz")), "sin WARC: la prueba del WARC no miró nada"
    assert (tmp_path / "envios.jsonl").exists() and (tmp_path / "dlq.jsonl").exists()


# ---- vía HTTP: read, TalosSession/traspaso, FetchTrace, check_http/latido, download, SessionHost, excepciones ----
def test_flujos_http_no_filtran_secretos(base, tmp_path, logs, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    from talos.account import SessionHost
    from talos.download import download
    from talos.sessioncheck import check_http, keepalive
    hits, cosas = [], []

    def login(page):
        page.goto(base + "/login")
        page.post(base + "/login", f"u=demo&p={PWD}")

    host = SessionHost("cuenta", storage_dir=tmp_path / "perfiles", check_url=base + "/panel", login_when="/login",
                       login=login)
    try:
        with host.lease(HttpContext(), timeout_s=30) as ls:
            sess = ls.session
            _n, req = make_requester(session=sess)
            panel = req("GET", base + "/panel", timeout=10)
            assert "VIGENTE" in panel.text and sess.get("sid") == CK
            # el POST del formulario sigue la redirección con el token en la query: la URL es dato (FetchTrace.urls)
            post = req("POST", base + "/login", body=f"u=demo&p={PWD}",
                       content_type="application/x-www-form-urlencoded", timeout=10)
            assert any(QRY in u for u in post.talos.urls)
            detalle: dict = {}
            assert check_http(sess, base + "/panel", login_when="/login", detail=detalle) is True
            fuera: dict = {}
            assert check_http(TalosSession(), base + "/panel", login_when="/login", detail=fuera) is False
            hb = keepalive(sess, base + "/panel", login_when="/login", every_s=0.2)
            time.sleep(0.7)
            hb.stop(timeout=5)
            bien = download(sess, base + "/archivo.csv", tmp_path / "dl")
            mal = download(TalosSession(), base + "/archivo.csv", tmp_path / "dl2", login_when="/login")
            assert bien.ok and not mal.ok
            cosas += [("sesion.repr", repr(sess)), ("sesion.str", str(sess)), ("lease.repr", repr(ls)),
                      ("fetchtrace.repr", repr(panel.talos)), ("check.detail", repr(detalle)),
                      ("check.fuera", repr(fuera)), ("latido.repr", repr(hb)), ("latido.vars", repr(vars(hb))),
                      ("download.repr", repr(bien)), ("download.mal.repr", repr(mal)), ("host.repr", repr(host)),
                      ("host.last_check", repr(host.last_check)),
                      ("post.autopost", repr(post.talos.autopost)), ("post.secret_headers",
                                                                     repr(post.talos.secret_headers))]
            try:
                guardada = sess.save(tmp_path / "sesion.bin")
                hits += _archivos_con_centinela(Path(guardada))
            except Exception as e:  # noqa: BLE001 — sin cifrado disponible: el mensaje tampoco lleva la cookie
                cosas.append(("save.exc", _exc_texto(e)))
    finally:
        host.close()

    # un inicio de sesión que no entra: la excepción no lleva la contraseña ni la cookie
    def login_malo(page):
        page.goto(base + "/login")
        page.post(base + "/login", f"u=demo&p={CENT}-pwm")

    malo = SessionHost("mala", storage_dir=tmp_path / "perfiles", check_url=base + "/panel", login_when="/login",
                       login=login_malo, login_timeout_s=10)
    try:
        with pytest.raises(Exception) as ei:
            with malo.lease(HttpContext(), timeout_s=15):
                pass
        cosas.append(("login.exc", _exc_texto(ei.value)))
    finally:
        malo.close()

    # read por HTTP (con evidencia y WARC) y sus errores: el texto de error no lleva el token de la URL
    try:
        import warcio  # noqa: F401
        hay_warc = True
    except ImportError:
        hay_warc = False
    t = Talos(config=_cfg(tmp_path, provenance_ledger=tmp_path / "procedencia.jsonl", evidence_warc=hay_warc))
    leido = t.read(base + f"/fin?token={QRY}", evidence=True, prefer_http=True)
    caido = t.read(base + f"/caido?token={QRY}", evidence=True, prefer_http=True)
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    cerrado = s.getsockname()[1]
    s.close()
    sin_red = t.read(f"http://127.0.0.1:{cerrado}/x?token={QRY}", prefer_http=True)
    assert leido.ok and not sin_red.ok
    cosas += [("read.error", caido.error or ""), ("read.error", sin_red.error or ""),
              ("read.meta", json.dumps(leido.meta, default=str)), ("read.meta", json.dumps(caido.meta, default=str))]

    for lugar, texto in cosas:
        hits += _textos_con_centinela(lugar, texto)
    hits += _textos_con_centinela("log", *logs.textos)
    hits += _archivos_con_centinela(tmp_path / "procedencia.jsonl", tmp_path / "ev", tmp_path / "dl")
    _afirmar_sin_fugas(hits, POR_DISENO)


# ---- servidor MCP (ServicioTalos directo): lo que devuelve a un agente ------------------------------------------
def test_servidor_mcp_no_devuelve_secretos(hay_chromium, base, tmp_path, logs, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    from talos.mcp.server import ServicioTalos
    (tmp_path / "recetas").mkdir()
    _receta(base, escribe=False).save(tmp_path / "recetas" / "acceso.json")
    malo = _receta(base, escribe=False, sel_pwd="#no-existe")
    malo.name = "acceso_malo"
    malo.save(tmp_path / "recetas" / "acceso_malo.json")
    svc = ServicioTalos(tmp_path / "recetas", config=_cfg(tmp_path, secret_params=("p",)), allow_private=True,
                        allow_write=True)                # FILL es una acción con efecto: el modo read-only la bloquea
    ok = svc.run_recipe("acceso.json", "", {"u": "demo", "p": PWD})
    falla = svc.run_recipe("acceso_malo.json", "", {"u": "demo", "p": PWD})
    leido = svc.read(base + f"/caido?token={QRY}")
    assert ok["ok"] and ok["data"].get("estado") == "VIGENTE", ok["error"]
    assert not falla["ok"]
    hits = _textos_con_centinela("mcp.run_recipe", json.dumps(ok, default=str))
    hits += _textos_con_centinela("mcp.run_recipe", json.dumps(falla, default=str))
    hits += _textos_con_centinela("mcp.read.error", leido.get("error") or "")
    hits += _textos_con_centinela("log", *logs.textos)
    hits += _archivos_con_centinela(tmp_path / "ev")
    _afirmar_sin_fugas(hits, {**POR_DISENO, "mcp.run_recipe": {"qry"}})


# ---- Config.trace: el zip de Playwright SÍ guarda cookies, cabeceras y lo tecleado (documentado en docs/GUIA.md) -----
def test_config_trace_guarda_secretos_documentado(hay_chromium, base, tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    cfg = _cfg(tmp_path, trace=True, secret_params=("p",))
    res = RecipeRunner(Talos(config=cfg)).run(_receta(base, escribe=False), "q", params={"u": "demo", "p": PWD})
    assert res.ok, res.error
    zips = list(cfg.evidence_dir.rglob("*.zip"))
    assert zips, "Config.trace no dejó zip"
    tipos = {t for _l, t, _f in _archivos_con_centinela(*zips)}
    # secret_params no alcanza al zip: Playwright lo escribe por su cuenta. Por eso docs/GUIA.md lo advierte.
    assert {"pwd", "ck"} <= tipos, tipos


def test_secretos_de_config_y_tapar():
    from talos.secretos import TAPADO, de_config, sin_query, tapar
    assert de_config(Config(), {"p": PWD}) == []                       # apagado = nada que tapar
    assert de_config(Config(secret_params=("p",)), {"p": "abc"}) == []  # demasiado corto: no se tapa
    sec = de_config(Config(secret_params=("p",)), {"p": "a b&c=d"})
    assert {"a b&c=d", "a%20b%26c%3Dd", "a+b%26c%3Dd"} <= set(sec)
    dato = {"x": ["u=1&p=a+b%26c%3Dd", ("a b&c=d",)], "n": 3, "b": b"a b&c=d"}
    assert tapar(dato, sec) == {"x": [f"u=1&p={TAPADO}", (TAPADO,)], "n": 3, "b": TAPADO.encode()}
    assert tapar("sin nada", []) == "sin nada"
    assert sin_query("falló at http://h:1/x?token=abc&b=2 y https://h/y#f") ==         "falló at http://h:1/x?[query censurada] y https://h/y#f"


def test_warc_de_la_via_http_tapa_los_secretos_declarados(tmp_path):
    """La vía HTTP del runner (fast-path, transporte aprendido, JSON embebido) escribe su WARC con ``attach_warc``:
    con ``secret_params`` los valores declarados no quedan en la URL, los saltos, las cabeceras ni el cuerpo de la
    petición; sin él, todo como antes (van completos). El cuerpo de la respuesta (el dato) no se toca."""
    pytest.importorskip("warcio")
    from types import SimpleNamespace
    from urllib.parse import quote_plus

    from talos.secretos import TAPADO
    from talos.warc import HttpExchange

    url = f"http://127.0.0.1:9/api?u=demo&p={quote_plus(PWD)}"
    resp = b'{"estado": "VIGENTE"}'

    def warc(sub: str, **kw) -> bytes:
        cfg = _cfg(tmp_path / sub, evidence_warc=True, **kw)
        ex = HttpExchange(method="POST", url=url, request_headers=[("X-Clave", PWD)],
                          request_body=f"p={quote_plus(PWD)}".encode(), status=200,
                          response_headers=[("Content-Type", "application/json")], client="prueba", hops=[url])
        res = SimpleNamespace(body=resp, url=url, exchange=ex)
        ev = RecipeRunner(Talos(config=cfg))._http_evidence(Recipe(name="r", start_url=url), "q", res, "transport",
                                                            ".json", {"u": "demo", "p": PWD})
        assert ev is not None and ev.warc_path is not None
        return gzip.decompress(Path(ev.warc_path).read_bytes())

    tapado = warc("tapado", secret_params=("p",))             # («con» es un nombre reservado en Windows)
    assert CENT_B not in tapado and TAPADO.encode() in tapado and resp in tapado
    abierto = warc("abierto")
    assert PWD.encode() in abierto and quote_plus(PWD).encode() in abierto      # apagado: idéntico a antes


# Contraseña con '~', '*', '!' y '"': cada codificador la escribe distinto. Chromium (formulario y URLSearchParams,
# WHATWG x-www-form-urlencoded) deja '*' y codifica '~' → %7E; encodeURIComponent deja !'()*~; JSON escapa '"'.
_PWD_RARA = 'Cl4ve~Secreta*1!"x'


def test_secretos_tapa_las_codificaciones_del_navegador_y_de_json():
    from talos.secretos import TAPADO, de_config, tapar
    sec = de_config(Config(secret_params=("p",)), {"p": _PWD_RARA})
    cuerpos = {
        "form_chromium": "p=Cl4ve%7ESecreta*1%21%22x",          # medido: <form method=post> de Chromium (1.61)
        "encodeURIComponent": "/api?p=Cl4ve~Secreta*1!%22x",    # fetch('/api?p=' + encodeURIComponent(v))
        "json": '{"p":"Cl4ve~Secreta*1!\\"x"}',                 # JSON.stringify / json.dumps
    }
    for nombre, cuerpo in cuerpos.items():
        assert TAPADO in tapar(cuerpo, sec) and "Secreta" not in tapar(cuerpo, sec), nombre
        assert b"Secreta" not in tapar(cuerpo.encode(), sec), nombre


def test_form_del_navegador_no_deja_la_clave_en_el_warc(hay_chromium, base):
    """El WARC del navegador guarda el cuerpo del POST tal como lo codifica Chromium, no como lo haría Python."""
    from playwright.sync_api import sync_playwright

    from talos.secretos import de_config
    from talos.warc import NavRecorder
    rec = NavRecorder(secrets=de_config(Config(secret_params=("p",)), {"p": _PWD_RARA}))
    with sync_playwright() as pw:
        br = pw.chromium.launch(headless=True)
        try:
            pg = br.new_page()
            rec.install(pg)
            pg.goto(base + "/login")
            pg.fill("#p", _PWD_RARA)
            with pg.expect_navigation():
                pg.click("#entrar")
            ex = rec.exchanges()
        finally:
            br.close()
    posts = [e for e, _ in ex if e.method == "POST"]
    assert posts and posts[0].request_body, "sin POST capturado: la prueba no miró nada"
    assert b"Secreta" not in posts[0].request_body, posts[0].request_body
