"""Cobertura de ``talos.reader``: ramas del camino HTTP, del navegador (doble) y del sellado."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from talos import reader as RD
from talos.config import Config
from talos.reader import ReadResult, _apply_wait, read

_PARAS = "".join(f"<p>Clausula {i}: el contrato numero 123 detalla obligaciones del contratista.</p>"
                 for i in range(6))
_HTML = f"<html><head><title>T</title></head><body><main><h1>Hola</h1>{_PARAS}</main></body></html>"


class _Resp:
    def __init__(self, text="", content=None, status=200, ctype="text/html", url="https://e.test/p",
                 text_falla=False, content_falla=False):
        self._text, self._content = text, content
        self.status_code, self.headers, self.url = status, {"content-type": ctype}, url
        self.text_falla, self.content_falla = text_falla, content_falla

    @property
    def text(self):
        if self.text_falla:
            raise ValueError("decodificacion")
        return self._text

    @property
    def content(self):
        if self.content_falla:
            raise ValueError("cuerpo")
        return self._content if self._content is not None else self._text.encode("utf-8")


class _T:
    def __init__(self, tmp, **cfg):
        self.config = Config(evidence_dir=tmp, **cfg)
        self.governed = []

    def _govern(self, url):
        self.governed.append(url)


def _fetch(monkeypatch, resp=None, exc=None):
    def _get(url, lang, timeout):
        if exc:
            raise exc
        return resp

    monkeypatch.setattr(RD, "make_fetcher", lambda proxy=None: ("fake", _get))


# --- _apply_wait ------------------------------------------------------------------------------------
class _PW:
    def __init__(self, falla=False):
        self.llamadas, self.falla = [], falla

    def _reg(self, *a):
        self.llamadas.append(a)
        if self.falla:
            raise TimeoutError("no se cumplio")

    def wait_for_timeout(self, ms):
        self._reg("t", ms)

    def wait_for_load_state(self, s):
        self._reg("l", s)

    def wait_for_selector(self, s):
        self._reg("s", s)


def test_apply_wait_todas_las_formas():
    p = _PW()
    for w in (None, 250.7, "networkidle", "commit", "#listo"):
        _apply_wait(p, w)
    assert p.llamadas == [("t", 250), ("l", "networkidle"), ("l", "commit"), ("s", "#listo")]


def test_apply_wait_que_no_se_cumple_no_tumba_la_lectura():
    p = _PW(falla=True)
    _apply_wait(p, "#nunca")
    assert p.llamadas == [("s", "#nunca")]


# --- camino HTTP: abstenciones -----------------------------------------------------------------------
def test_sin_cliente_http_se_abstiene(monkeypatch, tmp_path):
    monkeypatch.setattr(RD, "make_fetcher", lambda proxy=None: None)
    assert RD._read_http(_T(tmp_path), "https://e.test/p", None, {"markdown"}, main_content=True,
                         include_links=True, include_images=False, include_tags=None, exclude_tags=None,
                         evidence=False, max_chars=0, timeout=None) is None


def _http(monkeypatch, tmp_path, resp=None, exc=None, **kw):
    _fetch(monkeypatch, resp, exc)
    args = dict(main_content=True, include_links=True, include_images=False, include_tags=None,
                exclude_tags=None, evidence=False, max_chars=0, timeout=None)
    args.update(kw)
    t = _T(tmp_path)
    return RD._read_http(t, "https://e.test/p", None, {"markdown", "links"}, **args), t


@pytest.mark.parametrize("resp", [
    _Resp(_HTML, status=404),                                         # error HTTP
    _Resp(_HTML, status=503),
    _Resp("{}", ctype="application/json"),                           # no es HTML
    _Resp(_HTML, text_falla=True),                                   # no se pudo decodificar
    _Resp(content=b"", ctype="application/pdf"),                     # RN-02: PDF sin bytes no es lectura
])
def test_http_se_abstiene_en_estos_casos(monkeypatch, tmp_path, resp):
    r, _ = _http(monkeypatch, tmp_path, resp)
    assert r is None


def test_http_error_de_red_se_abstiene_y_el_ritmo_se_gobierna_antes(monkeypatch, tmp_path):
    r, t = _http(monkeypatch, tmp_path, exc=OSError("sin red"))
    assert r is None and t.governed == ["https://e.test/p"]


def test_http_contenido_ilegible_cuenta_como_vacio_y_no_es_pdf(monkeypatch, tmp_path):
    r, _ = _http(monkeypatch, tmp_path, _Resp(_HTML, content_falla=True))
    assert r is not None and r.ok and "Clausula 0" in r.markdown


def test_http_xml_se_acepta_y_status_ausente_tambien(monkeypatch, tmp_path):
    resp = _Resp(_HTML, ctype="application/xhtml+xml")
    resp.status_code = None
    r, _ = _http(monkeypatch, tmp_path, resp)
    assert r is not None and r.metadata["content_type"] == "application/xhtml+xml"
    assert "status" not in r.metadata                                 # None no se inventa en la metadata


def test_http_evidencia_html_y_pdf_con_hash_de_los_bytes(monkeypatch, tmp_path):
    r, _ = _http(monkeypatch, tmp_path, _Resp(_HTML), evidence=True)
    assert r.evidence is not None and r.evidence.sha256
    pdf = _Resp(content=b"%PDF-1.4 sin capa de texto", ctype="application/pdf")
    r2, _ = _http(monkeypatch, tmp_path, pdf, evidence=True)
    assert r2.meta["is_pdf"] and r2.evidence is not None and r2.evidence.sha256
    assert r2.evidence.sha256 != r.evidence.sha256
    r3, _ = _http(monkeypatch, tmp_path, pdf, evidence=False)
    assert r3.evidence is None


def test_http_detecta_pdf_por_la_firma_aunque_el_ctype_mienta(monkeypatch, tmp_path):
    r, _ = _http(monkeypatch, tmp_path, _Resp(content=b"%PDF-1.7 x", ctype="application/octet-stream"))
    assert r.meta["is_pdf"] is True and r.metadata["md_engine"] == "none"


def test_pdf_result_sin_markdown_pedido_no_lo_incluye(tmp_path):
    t = _T(tmp_path)
    r = RD._pdf_result(t, "u", "u", b"%PDF-1.4 x", {"metadata"}, False, "http")
    assert r.markdown is None and r.metadata["content_type"] == "application/pdf"
    assert "status" not in r.metadata


# --- read(): degradacion y sellado ----------------------------------------------------------------------
def test_read_si_el_fast_path_revienta_cae_al_navegador(monkeypatch, tmp_path):
    def _boom(*a, **k):
        raise RuntimeError("falla inesperada")

    monkeypatch.setattr(RD, "_read_http", _boom)
    monkeypatch.setattr(RD, "_read_browser",
                        lambda *a, **k: ReadResult(url="u", final_url="u", ok=True, markdown="NAV",
                                                   meta={"path": "browser"}))
    assert read(_T(tmp_path), "https://e.test/p").markdown == "NAV"


def test_read_prefer_http_false_va_directo_al_navegador(monkeypatch, tmp_path):
    monkeypatch.setattr(RD, "make_fetcher", lambda proxy=None: pytest.fail("no debe usar HTTP"))
    monkeypatch.setattr(RD, "_read_browser",
                        lambda *a, **k: ReadResult(url="u", final_url="u", ok=True, meta={"path": "browser"}))
    assert read(_T(tmp_path), "https://e.test/p", prefer_http=False).meta["path"] == "browser"


def test_read_si_el_navegador_falla_devuelve_error_acotado_no_exito(monkeypatch, tmp_path):
    def _boom(*a, **k):
        raise RuntimeError("x" * 500)

    monkeypatch.setattr(RD, "_read_browser", _boom)
    r = read(_T(tmp_path), "https://e.test/p", prefer_http=False)
    assert r.ok is False and len(r.error) == 200 and r.markdown is None


def test_sellar_solo_si_se_pidio_evidencia_y_hay_evidencia(monkeypatch, tmp_path):
    sellos = []
    monkeypatch.setattr("talos.provenance.seal_evidence",
                        lambda t, ev, meta=None: sellos.append((ev, meta)))
    t = _T(tmp_path)
    con_ev = ReadResult(url="u", final_url="f", ok=True, evidence=SimpleNamespace(sha256="h"))
    sin_ev = ReadResult(url="u", final_url="", ok=True)
    assert RD._sellar(t, con_ev, False) is con_ev and sellos == []   # no se pidio evidencia
    assert RD._sellar(t, sin_ev, True) is sin_ev and sellos == []    # no hay nada que sellar
    RD._sellar(t, con_ev, True)
    assert sellos[0][1] == {"read": "f", "ok": True}
    r = ReadResult(url="u0", final_url="", ok=False, evidence=SimpleNamespace(sha256="h"))
    RD._sellar(t, r, True)
    assert sellos[1][1] == {"read": "u0", "ok": False}


# --- camino navegador con dobles ------------------------------------------------------------------------
class _Page:
    def __init__(self, url="https://e.test/final", ctype="text/html", cuerpo_pdf=b"%PDF-1.4 x", falla_get=None,
                 falla_header=False, falla_scroll=False):
        self.url = url
        self.ctype, self.cuerpo_pdf, self.falla_get = ctype, cuerpo_pdf, falla_get
        self.falla_header, self.falla_scroll = falla_header, falla_scroll
        self.scrolls = 0
        self.esperas = []
        outer = self

        class _Req:
            def get(self, u):
                if outer.falla_get:
                    raise outer.falla_get
                return SimpleNamespace(body=lambda: outer.cuerpo_pdf)

        self.context = SimpleNamespace(request=_Req())

    def goto(self, url):
        outer = self

        def _hv(name):
            if outer.falla_header:
                raise RuntimeError("sin cabecera")
            return outer.ctype

        return SimpleNamespace(header_value=_hv)

    def evaluate(self, js):
        if self.falla_scroll:
            raise RuntimeError("sin js")
        self.scrolls += 1

    def wait_for_timeout(self, ms):
        self.esperas.append(ms)

    def wait_for_selector(self, s):
        self.esperas.append(s)

    def content(self):
        return _HTML


def _navegador(monkeypatch, page, registro=None):
    class _B:
        def __init__(self, cfg):
            pass

        def context(self, **kw):
            if registro is not None:
                registro.update(kw)
            return SimpleNamespace(__enter__=None, new_page=lambda: page, pages=[page])

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _CM:
        def __init__(self, ctx):
            self.ctx = ctx

        def __enter__(self):
            return self.ctx

        def __exit__(self, *a):
            return False

    orig = _B.context

    def _context(self, **kw):
        return _CM(orig(self, **kw))

    _B.context = _context
    monkeypatch.setattr("talos.browser.TalosBrowser", _B)


def _nav(tmp_path, page, monkeypatch, **kw):
    reg = {}
    _navegador(monkeypatch, page, reg)
    t = _T(tmp_path)
    args = dict(main_content=True, include_links=True, include_images=False, include_tags=None,
                exclude_tags=None, wait_for=None, scroll=0, evidence=False, identity="default", max_chars=0)
    args.update(kw)
    return RD._read_browser(t, "https://e.test/p", {"markdown", "links"}, **args), t, reg


def test_navegador_lee_html_con_scroll_y_espera(monkeypatch, tmp_path):
    page = _Page()
    r, t, reg = _nav(tmp_path, page, monkeypatch, scroll=2, wait_for="#listo", identity="cuenta1")
    assert r.ok and r.meta["path"] == "browser" and "Clausula 0" in r.markdown
    assert r.final_url == "https://e.test/final"
    assert page.scrolls == 2 and page.esperas == ["#listo", 500, 500]
    assert reg == {"identity": "cuenta1", "trace_label": "read"} and t.governed == ["https://e.test/p"]


def test_navegador_scroll_que_falla_corta_el_bucle_sin_tumbar(monkeypatch, tmp_path):
    page = _Page(falla_scroll=True)
    r, _, _ = _nav(tmp_path, page, monkeypatch, scroll=3)
    assert r.ok and page.scrolls == 0


def test_navegador_cabecera_ilegible_se_trata_como_html(monkeypatch, tmp_path):
    r, _, _ = _nav(tmp_path, _Page(falla_header=True), monkeypatch)
    assert r.ok and r.meta == {"path": "browser"}


def test_navegador_evidencia_y_screenshot_usan_capture(monkeypatch, tmp_path):
    visto = []
    ev = SimpleNamespace(screenshot_path="/s.png", sha256="h")
    monkeypatch.setattr(RD, "capture", lambda page, d, label: visto.append(label) or ev)
    page = _Page()
    r, _, _ = _nav(tmp_path, page, monkeypatch, evidence=True)
    assert visto == ["read"] and r.evidence is ev and r.screenshot_path is None   # no pidio 'screenshot'
    monkeypatch.setattr(RD, "capture", lambda page, d, label: ev)
    reg = {}
    _navegador(monkeypatch, page, reg)
    r2 = RD._read_browser(_T(tmp_path), "u", {"screenshot"}, main_content=True, include_links=False,
                          include_images=False, include_tags=None, exclude_tags=None, wait_for=None,
                          scroll=0, evidence=False, identity="d", max_chars=0)
    assert r2.screenshot_path == "/s.png"


def test_navegador_pdf_por_ctype_o_por_extension(monkeypatch, tmp_path):
    r, _, _ = _nav(tmp_path, _Page(ctype="application/pdf", url="https://e.test/x"), monkeypatch)
    assert r.ok and r.meta["is_pdf"] and r.meta["path"] == "browser"
    r2, _, _ = _nav(tmp_path, _Page(ctype="text/plain", url="https://e.test/doc.PDF?v=1"), monkeypatch)
    assert r2.meta.get("is_pdf") is True


def test_navegador_pdf_que_no_baja_no_es_exito_rn02(monkeypatch, tmp_path):
    r, _, _ = _nav(tmp_path, _Page(ctype="application/pdf", falla_get=OSError("403")), monkeypatch)
    assert r.ok is False and r.error == "no se pudo descargar el PDF: OSError" and r.markdown is None
    r2, _, _ = _nav(tmp_path, _Page(ctype="application/pdf", cuerpo_pdf=b""), monkeypatch)
    assert r2.ok is False and "respuesta vacía" in r2.error
