"""Frente a los ``except Exception`` anchos: un fallo tragado no puede volverse éxito (puerta de envío abierta,
PDF vacío «leído», robots «permitido», registro de idempotencia «vacío»). Cada prueba falla sin su arreglo."""
import contextlib
import logging

import pytest
from _fakes import FakePage, FakeTalos

from talos import reader as RD
from talos import sitemap as SM
from talos.config import Config
from talos.durable import IdempotencyLedger
from talos.recipe import Recipe
from talos.robots import RobotsChecker
from talos.runner import RecipeRunner


# ---- runner: la puerta pre-submit no aprueba lo que no pudo evaluar ---------------------------------------
class _PaginaQueFalla(FakePage):
    """checkValidity responde; las señales de error o ``blocked_when`` lanzan (página/selector roto)."""

    def __init__(self, *, rompe_errores=False, rompe_locator=False, **kw):
        super().__init__(**kw)
        self._rompe_errores = rompe_errores
        self._rompe_locator = rompe_locator

    def evaluate(self, js, *a):
        if "checkValidity" in js:
            return True
        if "aria-invalid" in js:
            if self._rompe_errores:
                raise RuntimeError("contexto destruido")
            return []
        return super().evaluate(js, *a)

    def locator(self, selector):
        if self._rompe_locator:
            raise RuntimeError("selector inválido")
        return super().locator(selector)


def _gate(page, recipe):
    return RecipeRunner(FakeTalos())._submit_gate(page, recipe, {}, {})


def test_gate_no_aprueba_si_no_pudo_leer_las_senales_de_error():
    g = _gate(_PaginaQueFalla(rompe_errores=True), Recipe("w"))
    assert not g["passed"]
    assert any("señales de error" in r and "no se pudieron leer" in r for r in g["reasons"])


def test_gate_no_aprueba_si_no_pudo_evaluar_blocked_when():
    r = Recipe("w")
    r.blocked_when = "#throttle"
    g = _gate(_PaginaQueFalla(rompe_locator=True), r)
    assert not g["passed"]
    assert any("blocked_when" in x and "no se pudo evaluar" in x for x in g["reasons"])


def test_gate_sigue_aprobando_cuando_todo_se_lee_bien():
    g = _gate(_PaginaQueFalla(), Recipe("w"))
    assert g["passed"] and g["reasons"] == []


def test_error_signals_devuelve_none_si_falla_y_lista_vacia_si_no_hay():
    assert RecipeRunner._error_signals(_PaginaQueFalla(rompe_errores=True)) is None
    assert RecipeRunner._error_signals(_PaginaQueFalla()) == []


# ---- reader: un PDF que no se pudo bajar no es una lectura exitosa -----------------------------------------
class _Resp:
    def __init__(self, content=b"", ctype="application/pdf", status=200, url="https://e.com/d.pdf"):
        self.content = content
        self.text = ""
        self.status_code = status
        self.headers = {"content-type": ctype}
        self.url = url


class _Talos:
    def __init__(self, tmp):
        self.config = Config(evidence_dir=tmp)

    def _govern(self, url):
        pass


def test_read_http_pdf_sin_cuerpo_no_es_exito(monkeypatch, tmp_path):
    monkeypatch.setattr(RD, "make_fetcher", lambda proxy=None: ("fake", lambda u, lang, t: _Resp(b"")))
    monkeypatch.setattr(RD, "_read_browser", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("sin navegador")))
    res = RD.read(_Talos(tmp_path), "https://e.com/d.pdf")
    assert res.ok is False                                   # antes: ok=True con markdown vacío


def test_read_navegador_pdf_que_no_baja_no_es_exito(monkeypatch, tmp_path):
    class _Req:
        def get(self, url):
            raise OSError("conexión cortada")

    class _Ctx0:
        request = _Req()

    class _Resp0:
        def header_value(self, name):
            return "application/pdf"

    class _Page:
        url = "https://e.com/d.pdf"
        context = _Ctx0()

        def goto(self, url):
            return _Resp0()

    class _Ctx:
        def new_page(self):
            return _Page()

    class _Browser:
        def __init__(self, cfg):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        @contextlib.contextmanager
        def context(self, identity=None, trace_label=None):
            yield _Ctx()

    import talos.browser as B
    monkeypatch.setattr(B, "TalosBrowser", _Browser)
    res = RD._read_browser(_Talos(tmp_path), "https://e.com/d.pdf", ("markdown",), main_content=True,
                           include_links=False, include_images=False, include_tags=None, exclude_tags=None,
                           wait_for=None, scroll=0, evidence=False, identity=None, max_chars=None)
    assert res.ok is False and "PDF" in (res.error or "")


# ---- robots: si no se puede evaluar, el modo estricto NO permite --------------------------------------------
class _ParserRoto:
    def can_fetch(self, ua, url):
        raise ValueError("parser roto")


def test_robots_parser_que_lanza_en_modo_estricto_prohibe():
    rc = RobotsChecker("MiBot", strict=True)
    rc._cache["s.com"] = _ParserRoto()
    assert rc.can_fetch("https://s.com/x") is False


def test_robots_parser_que_lanza_en_modo_no_estricto_sigue_permitiendo():
    rc = RobotsChecker("MiBot")
    rc._cache["s.com"] = _ParserRoto()
    assert rc.can_fetch("https://s.com/x") is True           # comportamiento de siempre (flag apagado)


class _RobotsQueLanza:
    def sitemaps(self, url):
        return []

    def can_fetch(self, url):
        raise ValueError("no evaluable")


class _FakeResp:
    def __init__(self, content=b"", status=200):
        self.content = content
        self.status_code = status
        self.headers = {"content-type": "text/html"}
        self.text = content.decode("utf-8", "replace")


def test_map_site_estricto_no_sigue_enlaces_si_robots_no_es_evaluable(monkeypatch):
    pedidas = []

    def get(u, lang, timeout):
        pedidas.append(u)
        return _FakeResp(b'<a href="/a">a</a>') if u == "https://e.com/" else _FakeResp(b"", 404)

    monkeypatch.setattr(SM, "make_fetcher", lambda ua=None, proxy=None: ("fake", get))
    SM.map_site("https://e.com/", robots=_RobotsQueLanza(), follow_links=True, max_depth=1, strict_robots=True)
    assert "https://e.com/" not in pedidas                   # antes: la pedía igual (fail-open)


def test_map_site_no_estricto_sigue_pidiendo_la_pagina(monkeypatch):
    pedidas = []

    def get(u, lang, timeout):
        pedidas.append(u)
        return _FakeResp(b"", 404)

    monkeypatch.setattr(SM, "make_fetcher", lambda ua=None, proxy=None: ("fake", get))
    SM.map_site("https://e.com/", robots=_RobotsQueLanza(), follow_links=True, max_depth=1, strict_robots=False)
    assert "https://e.com/" in pedidas


# ---- durable: un registro de idempotencia ilegible no es «vacío» ----------------------------------------------
def test_ledger_con_bytes_invalidos_conserva_las_claves_buenas(tmp_path):
    p = tmp_path / "idem.jsonl"
    p.write_bytes(b'{"key": "a", "at": "x"}\n{"key": "b", "at": "x"}\n{"key": "c\xff\xfe')
    led = IdempotencyLedger(p)
    assert led.seen("a") and led.seen("b")                   # antes: UnicodeDecodeError → conjunto vacío


def test_ledger_ilegible_por_el_so_no_arranca_vacio(tmp_path):
    p = tmp_path / "idem.jsonl"
    p.mkdir()                                                # existe pero no se puede leer como archivo
    with pytest.raises(OSError):
        IdempotencyLedger(p)


def test_ledger_inexistente_arranca_vacio(tmp_path):
    led = IdempotencyLedger(tmp_path / "nuevo.jsonl")
    assert not led.seen("a")


# ---- clase B: el fallo deja rastro (tipo de la excepción, nunca contenido) -----------------------------------
def test_journal_checkpoint_corrupto_deja_rastro_y_empieza_limpio(tmp_path, caplog):
    from talos.journal import Journal
    p = tmp_path / "cp.json"
    p.write_text("{no es json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        j = Journal.load_or_new(p, "r", "q", "h")
    assert j.query == "q"
    assert any("checkpoint" in r.message.lower() and "JSONDecodeError" in r.message for r in caplog.records)
