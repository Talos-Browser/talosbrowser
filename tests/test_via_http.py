"""Vía HTTP del runner: XPath en el fast-path (BUG-9/D11), Config.prefer_http y preset fast() (D10/H1/H7),
throttle adaptativo en la ruta HTTP (BUG-17/H2) y evidencia/provenance del cuerpo HTTP (F1). Servidor local 127.0.0.1."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("selectolax")
pytest.importorskip("lxml")

from talos import Config, RecipeRunner, Talos  # noqa: E402
from talos import runner as R  # noqa: E402
from talos.fastpath import can_fast_path, http_extract  # noqa: E402
from talos.recipe import Field, Recipe, Transport  # noqa: E402

PAGE = ("<html><body><table><tr><th>Documento</th><td>123</td></tr><tr><th>Estado</th><td>VIGENTE</td></tr></table>"
        "<ul id='l'><li class='r'><b>a</b><i>1</i></li><li class='r'><b>b</b><i>2</i></li></ul></body></html>")


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/brake"):
            self.send_response(429)
            self.send_header("Retry-After", "7")
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html>demasiadas</html>")
            return
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


XP_ESTADO = "xpath=//th[normalize-space(.)='Estado']/following-sibling::td[1]"


def _receta(base, path="/ok", fields=None):
    return Recipe(name="x", start_url=base + path + "?q={query}",
                  fields=fields or [Field(name="estado", selector=XP_ESTADO, optional=False)]
                  ).goto(base + path + "?q={query}")


# ---- BUG-9 / D11: XPath en el fast-path ---------------------------------------------------------
def test_fastpath_entiende_xpath_escalar_lista_y_grupo(base):
    campos = [
        Field(name="estado", selector=XP_ESTADO, optional=False),
        Field(name="doc", selector="//th[.='Documento']/following-sibling::td[1]"),
        Field(name="bs", selector="xpath=//li/b", many=True),
        Field(name="filas", row_selector="xpath=//li[@class='r']",
              item_fields=[Field(name="b", selector="xpath=//b"), Field(name="i", selector="xpath=.//i")]),
    ]
    r = _receta(base, fields=campos)
    assert can_fast_path(r)
    res = http_extract(r, "1")
    assert res.ok, res.error
    assert res.data["estado"] == "VIGENTE" and res.data["doc"] == "123" and res.data["bs"] == ["a", "b"]
    assert res.data["filas"] == [{"b": "a", "i": "1"}, {"b": "b", "i": "2"}]
    assert res.body and b"VIGENTE" in res.body


def test_can_fast_path_rechaza_lo_que_no_entiende(base):
    for sel in ("text=Estado", "role=button", "tr >> td", "td:has-text('x')"):
        r = _receta(base, fields=[Field(name="e", selector=sel, optional=False)])
        assert not can_fast_path(r), sel
        assert http_extract(r, "1") is None            # no aplica → None (docs/GUIA.md), no ok False
    # grupo con filas CSS y celdas XPath: motores mezclados → no aplica
    g = _receta(base, fields=[Field(name="f", row_selector="li.r", item_fields=[Field(name="b", selector="xpath=//b")])])
    assert not can_fast_path(g)
    # blocked_when que no sabe leer → no aplica
    r = _receta(base)
    r.blocked_when = "text=Mantenimiento"
    assert not can_fast_path(r)


def test_sin_lxml_xpath_no_aplica_y_css_si(base, monkeypatch):
    from talos import fastpath
    monkeypatch.setattr(fastpath, "_lxml_html", lambda: None)
    assert not can_fast_path(_receta(base))
    assert http_extract(_receta(base), "1") is None
    css = _receta(base, fields=[Field(name="estado", selector="td:nth-of-type(1)")])
    assert can_fast_path(css)


# ---- D10 / H1 / H7: Config.prefer_http y fast() ---------------------------------------------------
def test_config_prefer_http_defecto_off_y_fast_lo_activa():
    assert Config().prefer_http is False
    f = Config.fast()
    assert f.prefer_http is True and f.adaptive_throttle is True
    assert Config.fast(prefer_http=False).prefer_http is False        # el override manda


class _Boom(Exception):
    pass


class _NoBrowser:
    lanzado = 0

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        _NoBrowser.lanzado += 1
        raise _Boom()

    def __exit__(self, *a):
        return False


def _runner(tmp_path, **kw):
    kw.setdefault("min_delay_ms", 0)
    kw.setdefault("max_delay_ms", 0)
    cfg = Config(evidence_dir=tmp_path / "ev", storage_dir=tmp_path / "pf", **kw)
    return RecipeRunner(Talos(config=cfg))


def test_run_usa_http_segun_config_y_el_kwarg_manda(base, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "TalosBrowser", _NoBrowser)
    receta = _receta(base)
    # Config por defecto: sin prefer_http → intenta el navegador (falso, revienta) = comportamiento de siempre
    _NoBrowser.lanzado = 0
    with pytest.raises(_Boom):
        _runner(tmp_path).run(receta, "1")
    assert _NoBrowser.lanzado == 1
    # Config(prefer_http=True) → vía HTTP, 0 navegadores
    _NoBrowser.lanzado = 0
    res = _runner(tmp_path, prefer_http=True).run(receta, "1")
    assert res.ok and res.meta.get("fast_path") and res.data["estado"] == "VIGENTE" and _NoBrowser.lanzado == 0
    # el kwarg explícito pisa la Config
    with pytest.raises(_Boom):
        _runner(tmp_path, prefer_http=True).run(receta, "1", prefer_http=False)
    # Config.fast() hace lo mismo
    res = RecipeRunner(Talos(config=Config.fast(evidence_dir=tmp_path / "e2", storage_dir=tmp_path / "p2",
                                                min_delay_ms=0, max_delay_ms=0))).run(receta, "1")
    assert res.ok and res.meta.get("fast_path")


# ---- BUG-17 / H2: el throttle adaptativo se relaja (y se frena) por la ruta HTTP --------------------
def test_throttle_http_recompensa_y_castiga(base, tmp_path, monkeypatch):
    monkeypatch.setattr(R, "TalosBrowser", _NoBrowser)
    rr = _runner(tmp_path, prefer_http=True, adaptive_throttle=True)
    receta = _receta(base)
    for i in range(4):
        assert rr.run(receta, str(i)).ok
    lim = rr.talos._rate_limiter
    limpio = max(lim._risk.values())
    assert limpio == pytest.approx(0.8)                               # 1.0 - 4 * 0.05: baja igual que por navegador
    # un 429 con Retry-After castiga (y cae al navegador, que aquí revienta)
    with pytest.raises(_Boom):
        rr.run(_receta(base, path="/brake"), "9")
    assert max(lim._risk.values()) > limpio


def test_throttle_sin_adaptativo_no_cambia_nada(base, tmp_path):
    rr = _runner(tmp_path, prefer_http=True)
    assert rr.run(_receta(base), "1").ok
    assert not hasattr(rr.talos, "_rate_limiter") or rr.talos._rate_limiter is None


# ---- F1: evidencia y provenance en la ruta HTTP --------------------------------------------------
def test_fastpath_deja_evidencia_y_la_sella(base, tmp_path):
    ledger = tmp_path / "prov.jsonl"
    rr = _runner(tmp_path, prefer_http=True, provenance_ledger=ledger)
    res = rr.run(_receta(base), "1")
    ev = res.evidence
    assert res.ok and ev is not None and ev.sha256 and ev.html_path.exists() and ev.screenshot_path is None
    assert b"VIGENTE" in ev.html_path.read_bytes()
    assert len(ledger.read_text(encoding="utf-8").strip().splitlines()) == 1


def test_sin_captura_de_evidencia_no_hay_evidencia_http(base, tmp_path):
    rr = _runner(tmp_path, prefer_http=True)
    rr.talos.capture_evidence = False
    assert rr.run(_receta(base), "1").evidence is None


def test_transporte_reejecutado_deja_evidencia(tmp_path, monkeypatch):
    from talos import transport
    from talos.fastpath import FastResult
    monkeypatch.setattr(R, "TalosBrowser", _NoBrowser)
    cuerpo = json.dumps({"e": "VIGENTE"}).encode()
    monkeypatch.setattr(transport, "replay_transport", lambda *a, **k: FastResult(
        ok=True, data={"estado": "VIGENTE"}, url="http://127.0.0.1:9/api", status=200, body=cuerpo))
    rec = Recipe(name="t", start_url="http://127.0.0.1:9/x", fields=[Field(name="estado", optional=False)]).goto(
        "http://127.0.0.1:9/x")
    rec.transport = Transport(method="GET", url="http://127.0.0.1:9/api", map={"estado": "e"})
    res = _runner(tmp_path, prefer_http=True).run(rec, "1")
    assert res.ok and res.meta.get("transport") and res.evidence.html_path.suffix == ".json"
    assert res.evidence.html_path.read_bytes() == cuerpo
