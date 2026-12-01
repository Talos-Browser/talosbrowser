"""WARC RECONSTRUIDO de la vía del navegador (``Config.evidence_warc`` + ``read(prefer_http=False)``): Chromium real y
un servidor local (127.0.0.1, puerto libre) con una redirección 302 que pone una cookie. Se lee con
``warcio.ArchiveIterator``. Sin ``warcio`` se omite. Datos sintéticos."""
from __future__ import annotations

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("warcio")

from warcio.archiveiterator import ArchiveIterator  # noqa: E402

from talos import provenance as P  # noqa: E402
from talos.config import Config, Headless  # noqa: E402
from talos.talos import Talos  # noqa: E402

PAGINA = b"<!doctype html><html><head><title>destino</title></head><body><p>hola mundo sintetico</p></body></html>"
COOKIE = "sesion=valor-secreto-sintetico"


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/inicio"):
            self.send_response(302)
            self.send_header("Location", "/destino")
            self.send_header("Set-Cookie", COOKIE + "; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(PAGINA)))
        self.end_headers()
        self.wfile.write(PAGINA)


@pytest.fixture
def servidor():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _leer(tmp_path, url, **cfg):
    c = Config(headless=Headless.NEW, evidence_dir=tmp_path / "ev", provenance_ledger=tmp_path / "l.jsonl",
               storage_dir=tmp_path / "perfiles", **cfg)   # perfil propio: dos corridas a la vez no se pisan el candado
    r = Talos(config=c).read(url, prefer_http=False, evidence=True)
    return r


def _registros(path):
    with open(path, "rb") as fh:
        return [(r.rec_type, r.rec_headers, r.content_stream().read() if r.rec_type != "warcinfo" else b"",
                 r.http_headers) for r in ArchiveIterator(fh)]


def test_warc_navegador_cadena_marca_cookie_y_ledger(servidor, tmp_path):
    r = _leer(tmp_path, servidor + "/inicio", evidence_warc=True)
    assert r.ok and r.evidence is not None and r.evidence.warc_path is not None
    regs = _registros(r.evidence.warc_path)
    tipos = [t for t, *_ in regs]
    assert tipos[0] == "warcinfo" and tipos.count("response") == 2 and tipos.count("request") == 2
    for _t, h, _b, _hh in regs:                       # cada registro dice que es reconstrucción
        assert h.get_header("Talos-Capture") == "browser"
    resps = [x for x in regs if x[0] == "response"]
    assert resps[0][3].get_statuscode() == "302" and resps[1][3].get_statuscode() == "200"
    assert resps[0][1].get_header("WARC-Target-URI").endswith("/inicio")
    assert resps[1][1].get_header("WARC-Target-URI").endswith("/destino")
    assert resps[1][2] == PAGINA
    # la cookie del servidor (Set-Cookie del 302) va censurada, no su valor
    crudo = b"".join(x[1].to_ascii_bytes() + (x[3].to_ascii_bytes() if x[3] else b"") + x[2] for x in regs)
    assert b"valor-secreto-sintetico" not in crudo
    assert b"Set-Cookie" in crudo or b"set-cookie" in crudo
    # el ledger sella el sha256 del archivo
    ent = P.EvidenceLedger(tmp_path / "l.jsonl").entries()
    assert len(ent) == 1
    assert ent[0]["meta"]["warc"]["sha256"] == r.evidence.warc_sha256
    assert hashlib.sha256(r.evidence.warc_path.read_bytes()).hexdigest() == r.evidence.warc_sha256
    assert P.verify_file(tmp_path / "l.jsonl").ok


def test_warc_navegador_cookie_enviada_censurada_y_con_secretos(servidor, tmp_path):
    # una segunda carga con cookie ya puesta: la petición lleva Cookie
    for secretos in (False, True):
        r = _leer(tmp_path / str(secretos), servidor + "/inicio", evidence_warc=True, evidence_warc_secrets=secretos)
        crudo = r.evidence.warc_path
        regs = _registros(crudo)
        txt = b"".join(x[3].to_ascii_bytes() + x[2] for x in regs if x[3] is not None)
        assert (b"valor-secreto-sintetico" in txt) is secretos


def test_warc_navegador_apagado_no_escribe(servidor, tmp_path):
    r = _leer(tmp_path, servidor + "/inicio")
    assert r.ok and r.evidence is not None
    assert r.evidence.warc_path is None and r.evidence.warc_sha256 is None
    assert not list((tmp_path / "ev").glob("*.warc.gz"))


# ---- XHR/fetch de la página (Config.evidence_warc_xhr) ------------------------------------------------------------
SECRETO = "tok-sintetico-98765"
COOKIE_JS = "cli=cookie-js-sintetica"
DATO = b'{"dato": "valor-del-xhr-sintetico"}'
GRANDE = b"x" * 5000

SPA = ("""<!doctype html><html><body><div id="r"></div><script>
document.cookie = "%s; path=/";
const q = async () => {
  const a = await fetch("/api/f?tok=%s", {headers: {"X-Prueba": "1"}}).then(r => r.text());
  const b = await new Promise(ok => { const x = new XMLHttpRequest(); x.open("POST", "/api/x"); x.onload = () => ok(x.responseText);
    x.send("pw=%s&otro=1"); });
  const g = await fetch("/api/grande").then(r => r.text());
  document.getElementById("r").innerHTML = '<p id="listo">' + a + b + g.length + '</p>';
};
q();
</script></body></html>""" % (COOKIE_JS, SECRETO, SECRETO)).encode()


class _Spa(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _resp(self, cuerpo, tipo="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        if self.path.startswith("/api/f"):
            self._resp(DATO)
        elif self.path.startswith("/api/grande"):
            self._resp(GRANDE, "text/plain")
        else:
            self._resp(SPA, "text/html; charset=utf-8")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._resp(b'{"ok": 1}')


@pytest.fixture
def spa():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Spa)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _leer_spa(tmp_path, url, **cfg):
    c = Config(headless=Headless.NEW, evidence_dir=tmp_path / "ev", provenance_ledger=tmp_path / "l.jsonl",
               storage_dir=tmp_path / "perfiles", **cfg)   # perfil propio: dos corridas a la vez no se pisan el candado
    return Talos(config=c).read(url, prefer_http=False, evidence=True, wait_for="#listo")


def _uri(h):
    return h.get_header("WARC-Target-URI") or ""


def test_warc_xhr_registros_cookie_censurada_y_ledger(spa, tmp_path):
    r = _leer_spa(tmp_path, spa + "/", evidence_warc=True, evidence_warc_xhr=True)
    assert r.ok and r.evidence.warc_path is not None
    regs = _registros(r.evidence.warc_path)
    for _t, h, _b, _hh in regs:
        assert h.get_header("Talos-Capture") == "browser"
    resps = {_uri(h).split("/api/")[-1].split("?")[0]: (h, b)
             for t, h, b, hh in regs if t == "response" and "/api/" in _uri(h)}
    assert set(resps) == {"f", "x", "grande"}
    assert {resps[k][0].get_header("Talos-Resource-Type") for k in resps} == {"fetch", "xhr"}
    assert resps["f"][1] == DATO and resps["grande"][1] == GRANDE
    reqs = [b for t, h, b, hh in regs if t == "request" and "/api/x" in _uri(h)]
    assert reqs and reqs[0].startswith(b"pw=")            # sin secret_params el cuerpo de la petición va completo
    crudo = b"".join(x[3].to_ascii_bytes() for x in regs if x[3] is not None and x[0] == "request")
    assert b"cookie-js-sintetica" not in crudo and b"[censurado por Talos]" in crudo
    ent = P.EvidenceLedger(tmp_path / "l.jsonl").entries()
    assert ent[0]["meta"]["warc"]["sha256"] == r.evidence.warc_sha256
    assert hashlib.sha256(r.evidence.warc_path.read_bytes()).hexdigest() == r.evidence.warc_sha256
    assert P.verify_file(tmp_path / "l.jsonl").ok


def test_warc_xhr_apagado_no_incluye_xhr(spa, tmp_path):
    r = _leer_spa(tmp_path, spa + "/", evidence_warc=True)
    regs = _registros(r.evidence.warc_path)
    assert [t for t, *_ in regs] == ["warcinfo", "response", "request"]
    assert not any("/api/" in _uri(h) for _t, h, _b, _hh in regs)


def _grabar_con_navrecorder(spa, tmp_path, **kw):
    from playwright.sync_api import sync_playwright
    from talos.warc import NavRecorder, write_browser_exchanges
    with sync_playwright() as pw:
        nav = pw.chromium.launch()
        try:
            page = nav.new_page()
            rec = NavRecorder(**kw).install(page)
            page.goto(spa + "/")
            page.wait_for_selector("#listo")
            ex = rec.exchanges()
        finally:
            nav.close()
    info = write_browser_exchanges(tmp_path / "x.warc.gz", ex)
    return ex, _registros(info.path)


def test_warc_xhr_secret_params_tapa_peticion_no_respuesta(spa, tmp_path):
    ex, regs = _grabar_con_navrecorder(spa, tmp_path, xhr=True, secrets=[SECRETO])
    peticiones = b"".join(h.to_ascii_bytes() + (hh.to_ascii_bytes() if hh else b"") + b
                          for t, h, b, hh in regs if t == "request")
    assert SECRETO.encode() not in peticiones and b"/api/f?tok=" in peticiones and b"pw=" in peticiones
    assert any(b == DATO for t, _h, b, _hh in regs if t == "response")    # el dato de la respuesta no se toca


def test_warc_xhr_topes_aviso_sin_cuerpo_y_omitidos(spa, tmp_path):
    ex, regs = _grabar_con_navrecorder(spa, tmp_path, xhr=True, xhr_body_max=1000)
    g = [(h, b) for t, h, b, _hh in regs if t == "response" and "/api/grande" in _uri(h)]
    assert g and g[0][1] == b"" and "tope por cuerpo" in g[0][0].get_header("WARC-Talos-Warning")
    ex2, regs2 = _grabar_con_navrecorder(spa, tmp_path, xhr=True, xhr_max=1)
    assert sum(1 for t, *_ in regs2 if t == "response") == 2          # documento + 1 XHR
    assert ex2.xhr_omitidos == 2
