"""WARC/1.1 del intercambio HTTP (opt-in, extra [warc]): warcio relee el archivo y valida sus digests, el sha256
del archivo es el sellado en la cadena, el payload es el cuerpo de la evidencia, los secretos van censurados por
defecto y, con el flag apagado, nada cambia. Servidor local en 127.0.0.1 (puerto libre), curl_cffi y httpx."""
import gzip
import hashlib
import http.server
import threading

import pytest

pytest.importorskip("warcio")
from warcio.archiveiterator import ArchiveIterator  # noqa: E402

from talos import provenance as P  # noqa: E402
from talos.config import Config  # noqa: E402
from talos.http import http_capture, make_fetcher  # noqa: E402
from talos.recipe import Recipe  # noqa: E402
from talos.warc import REDACTED, HttpExchange, write_exchange  # noqa: E402

HTML = "<html><body><h1 id='t'>Título sintético ñ</h1><p class='v'>42</p></body></html>".encode("utf-8")


class _H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/r"):
            self.send_response(302)
            self.send_header("Location", "/p?x=1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = gzip.compress(HTML)
        self.send_response(200, "Bien")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Set-Cookie", "sid=SERVIDOR-SECRETO; Path=/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def srv():
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()
    s.server_close()
    t.join(5)


def _registros(path):
    """(tipo, cabeceras WARC, cabeceras HTTP, payload, digest_ok) de cada registro, con warcio validando digests."""
    out = []
    with open(path, "rb") as fh:
        for rec in ArchiveIterator(fh, check_digests=True):
            payload = rec.content_stream().read()
            out.append((rec.rec_type, rec.rec_headers, rec.http_headers, payload, rec.digest_checker))
    return out


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    if make_fetcher() is None:
        pytest.skip(f"sin {request.param}")
    return request.param


def test_warcio_relee_y_el_sha256_coincide(tmp_path, srv, cliente):
    _n, get = make_fetcher(cookies={"sid": "CLIENTE-SECRETO"})
    resp = get(f"{srv}/r")                                     # redirección + respuesta gzip
    ev = http_capture(resp.content, tmp_path, "caso", url=str(resp.url), exchange=resp)
    assert ev.warc_path.name.endswith(".warc.gz") and ev.warc_path.exists()
    assert ev.warc_sha256 == hashlib.sha256(ev.warc_path.read_bytes()).hexdigest()

    recs = _registros(ev.warc_path)
    assert [r[0] for r in recs] == ["response", "request"]
    (_, wh, hh, payload, dig), (_, wq, hq, _pq, digq) = recs
    assert dig.passed is True and not dig.problems and digq.passed is True and not digq.problems
    assert wh.get_header("WARC-Payload-Digest") == "sha256:" + ev.sha256          # el MISMO hash de la evidencia
    assert payload == HTML == ev.html_path.read_bytes()        # cuerpo decodificado = el de la evidencia
    assert wh.get_header("WARC-Target-URI").endswith("/p?x=1") and wq.get_header("WARC-Target-URI") == \
        wh.get_header("WARC-Target-URI")
    assert wq.get_header("WARC-Concurrent-To") == wh.get_header("WARC-Record-ID")
    assert wh.get_header("WARC-Talos-Hops", "").endswith("/r")
    assert wq.get_header("WARC-Talos-Request-Headers") == ("complete" if cliente == "httpx" else "partial")
    assert hh.get_statuscode() == "200"
    assert hh.get_header("X-Talos-Orig-Content-Encoding") == "gzip" and hh.get_header("Content-Encoding") is None
    assert hh.get_header("Content-Length") == str(len(HTML))
    assert hq.protocol == "GET" and hq.statusline.startswith("/p?x=1")
    # Secretos censurados por defecto, en los dos sentidos, y dicho en el registro.
    assert hh.get_header("Set-Cookie") == REDACTED and hq.get_header("Cookie") == REDACTED
    assert wh.get_header("WARC-Talos-Redacted") == "cookie, set-cookie"
    crudo = gzip.decompress(ev.warc_path.read_bytes())
    assert b"SECRETO" not in crudo


def test_secretos_solo_con_la_opcion_explicita(tmp_path, srv, cliente):
    _n, get = make_fetcher(cookies={"sid": "CLIENTE-SECRETO"})
    resp = get(f"{srv}/p")
    ev = http_capture(resp.content, tmp_path, "caso", url=str(resp.url), exchange=resp, warc_secrets=True)
    (_, wh, hh, _p, _d), (_, _wq, hq, _pq, _dq) = _registros(ev.warc_path)
    assert hh.get_header("Set-Cookie") == "sid=SERVIDOR-SECRETO; Path=/"
    assert hq.get_header("Cookie") == "sid=CLIENTE-SECRETO"
    assert wh.get_header("WARC-Talos-Redacted") is None


def test_authorization_censurada_y_http2_como_http11(tmp_path):
    exch = HttpExchange(method="POST", url="https://ejemplo.invalid/api?q=1",
                        request_headers=[("Authorization", "Bearer abc"), ("Proxy-Authorization", "Basic xyz"),
                                         ("Content-Type", "application/json")],
                        request_body=b'{"q":1}', status=200, reason="", http_version="HTTP/2",
                        response_headers=[("content-type", "application/json"), ("transfer-encoding", "chunked")])
    info = write_exchange(tmp_path / "x.warc.gz", exch, b'{"ok":true}')
    (_, wh, hh, payload, d), (_, wq, hq, pq, dq) = _registros(info.path)
    assert d.passed and dq.passed and payload == b'{"ok":true}' and pq == b'{"q":1}'
    assert hq.get_header("Authorization") == REDACTED and hq.get_header("Proxy-Authorization") == REDACTED
    assert hq.get_header("Host") == "ejemplo.invalid"
    assert hh.protocol == "HTTP/1.1" and wh.get_header("WARC-Protocol") == "h2"
    assert hh.get_header("X-Talos-Orig-transfer-encoding") == "chunked"
    assert info.payload_sha256 == hashlib.sha256(b'{"ok":true}').hexdigest()
    crudo = gzip.decompress(info.path.read_bytes())
    # los valores completos, no «abc»: los UUID hexadecimales del WARC pueden contener «abc» por azar
    assert b"Bearer abc" not in crudo and b"Basic xyz" not in crudo


def test_sello_en_la_cadena_con_el_sha256_del_warc(tmp_path, srv, cliente):
    _n, get = make_fetcher()
    resp = get(f"{srv}/p")
    ev = http_capture(resp.content, tmp_path, "caso", url=str(resp.url), exchange=resp)
    led = P.EvidenceLedger(tmp_path / "l.jsonl")
    e = led.append_evidence(ev, meta={"q": 1})
    assert e["sha256"] == ev.sha256
    assert e["meta"] == {"q": 1, "warc": {"sha256": ev.warc_sha256, "file": ev.warc_path.name}}
    assert P.verify_file(tmp_path / "l.jsonl").ok
    # Un tercero: el sha256 del archivo que recibió == el sellado; si alguien toca el WARC, deja de coincidir.
    assert hashlib.sha256(ev.warc_path.read_bytes()).hexdigest() == e["meta"]["warc"]["sha256"]


# ---- extremo a extremo: fast-path del runner ---------------------------------------------------------------
def _receta(url):
    r = Recipe("warc_e2e", start_url=url)
    r.goto(url).wait("load")
    r.add_field("titulo", selector="#t")
    return r


def _correr(tmp_path, url, **cfg):
    from talos import Talos
    from talos.runner import RecipeRunner
    c = Config(evidence_dir=tmp_path / "ev", provenance_ledger=tmp_path / "l.jsonl", **cfg)
    t = Talos(config=c)
    return RecipeRunner(t)._try_fast_path(_receta(url), "q", {})


def test_fast_path_con_evidence_warc_escribe_y_sella(tmp_path, srv, cliente):
    res = _correr(tmp_path, f"{srv}/p", evidence_warc=True)
    assert res is not None and res.ok and res.data["titulo"] == "Título sintético ñ"
    ev = res.evidence
    assert ev.warc_path is not None and ev.warc_path.exists()
    ent = P.EvidenceLedger(tmp_path / "l.jsonl").entries()
    assert len(ent) == 1 and ent[0]["meta"]["warc"]["sha256"] == ev.warc_sha256
    assert P.verify_file(tmp_path / "l.jsonl").ok
    recs = _registros(ev.warc_path)
    assert recs[0][3] == HTML and recs[0][4].passed


def test_fast_path_sin_flag_identico_a_antes(tmp_path, srv, cliente):
    res = _correr(tmp_path, f"{srv}/p")
    assert res is not None and res.ok
    assert res.evidence.warc_path is None and res.evidence.warc_sha256 is None
    assert not list((tmp_path / "ev").glob("*.warc.gz"))
    ent = P.EvidenceLedger(tmp_path / "l.jsonl").entries()
    assert "warc" not in ent[0]["meta"]


def test_http_extract_solo_captura_el_intercambio_si_se_pide(srv, cliente):
    from talos.fastpath import http_extract
    rec = _receta(f"{srv}/p")
    assert http_extract(rec).exchange is None
    ex = http_extract(rec, capture_exchange=True).exchange
    assert isinstance(ex, HttpExchange) and ex.status == 200 and ex.url.endswith("/p")


def test_fallo_del_warc_no_pierde_la_evidencia(tmp_path, srv, cliente, monkeypatch, caplog):
    import talos.warc as W

    def _rompe(*a, **k):
        raise OSError("disco lleno (simulado)")
    monkeypatch.setattr(W, "write_exchange", _rompe)
    res = _correr(tmp_path, f"{srv}/p", evidence_warc=True)
    assert res.ok and res.evidence.sha256 and res.evidence.warc_path is None
    assert any("no se pudo escribir el WARC" in r.getMessage() for r in caplog.records)
    assert len(P.EvidenceLedger(tmp_path / "l.jsonl").entries()) == 1


def test_credencial_en_la_url_censurada(tmp_path):
    from talos.warc import write_browser_exchanges
    exch = HttpExchange(method="GET", url="https://usu:Cl4veUrl@ejemplo.invalid/x?q=1", status=200, reason="OK",
                        hops=["http://usu:Cl4veUrl@ejemplo.invalid/"], response_headers=[("content-type", "text/html")])
    info = write_exchange(tmp_path / "x.warc.gz", exch, b"<html>ok</html>")
    crudo = gzip.decompress(info.path.read_bytes())
    assert b"Cl4veUrl" not in crudo and b"usu@" not in crudo and "url-userinfo" in info.redacted
    (_, wh, *_r), _ = _registros(info.path)
    assert wh.get_header("WARC-Target-URI") == "https://ejemplo.invalid/x?q=1"
    assert wh.get_header("WARC-Talos-Hops") == "http://ejemplo.invalid/"
    nav = write_browser_exchanges(tmp_path / "n.warc.gz", [(exch, b"<html>ok</html>")])
    assert b"Cl4veUrl" not in gzip.decompress(nav.path.read_bytes()) and "url-userinfo" in nav.redacted
    con = write_exchange(tmp_path / "s.warc.gz", exch, b"x", include_secrets=True)       # explícito: va tal cual
    assert b"Cl4veUrl" in gzip.decompress(con.path.read_bytes())
