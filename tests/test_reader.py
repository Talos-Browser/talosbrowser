"""Tests de read() (F1): composición HTTP-first + assemble por formato + shell-JS→navegador + fail-closed +
PDF detectado. El camino navegador se verifica EN VIVO (necesita Chromium)."""
from talos import reader as RD
from talos.config import Config
from talos.reader import ReadResult, read

_PARAS = "".join(f"<p>Clausula {i}: el contrato numero 123 detalla obligaciones del contratista.</p>"
                 for i in range(6))
_HTML = (f"<html><head><title>T</title></head><body><main><h1>Hola Mundo</h1>{_PARAS}</main>"
         "<nav><a href='/x'>x</a></nav></body></html>")


class FakeResp:
    def __init__(self, text="", content=None, status=200, ctype="text/html", url="https://e.com/p"):
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")
        self.status_code = status
        self.headers = {"content-type": ctype}
        self.url = url


class FakeTalosR:
    def __init__(self, tmp, proxy=None, require_proxy=False):
        self.config = Config(proxy=proxy, require_proxy=require_proxy, evidence_dir=tmp)
        self._governed = []

    def _govern(self, url):
        self._governed.append(url)


def _patch_fetch(monkeypatch, resp):
    monkeypatch.setattr(RD, "make_fetcher", lambda proxy=None: ("fake", lambda url, lang, timeout: resp))


def test_read_http_markdown_main_content(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HTML))
    t = FakeTalosR(tmp_path)
    res = read(t, "https://e.com/p", formats=("markdown", "metadata"))
    assert res.ok and res.meta["path"] == "http"
    assert "Hola Mundo" in res.markdown and "Clausula 0" in res.markdown
    assert res.metadata.get("md_engine")                    # motor + versión en la metadata (determinismo)
    assert t._governed == ["https://e.com/p"]               # gobernó el ritmo ANTES del GET (anti-ráfaga)


def test_read_only_requested_formats(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HTML))
    res = read(FakeTalosR(tmp_path), "https://e.com/p", formats=("markdown",))
    assert res.markdown is not None and res.links is None and res.raw_html is None


def test_read_links_absolutized(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HTML, url="https://e.com/dir/p"))
    res = read(FakeTalosR(tmp_path), "https://e.com/dir/p", formats=("links",))
    assert res.links == ["https://e.com/x"]                 # /x absolutizado contra la final_url


def test_read_raw_html(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(_HTML))
    res = read(FakeTalosR(tmp_path), "https://e.com/p", formats=("raw_html",))
    assert res.raw_html == _HTML                            # crudo, sin tocar


def test_read_pdf_no_ocr_is_honest(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(content=b"%PDF-1.4 escaneado sin texto", ctype="application/pdf"))
    res = read(FakeTalosR(tmp_path), "https://e.com/doc.pdf")
    assert res.ok and res.meta.get("is_pdf")
    assert res.metadata.get("md_engine") == "none" and (res.markdown or "") == ""   # sin ocr → honesto (RN-02)


def test_read_pdf_uses_ocr_seam(monkeypatch, tmp_path):
    _patch_fetch(monkeypatch, FakeResp(content=b"%PDF-1.4 escaneado", ctype="application/pdf"))
    t = FakeTalosR(tmp_path)
    t.ocr = lambda data: "ESTADO: VIGENTE (OCR local)"     # seam ocr (el consumidor -> LegereOCR)
    res = read(t, "https://e.com/doc.pdf", formats=("markdown",))
    assert res.ok and res.meta.get("pdf_engine") == "ocr-text"
    assert "VIGENTE" in res.markdown                        # PDF escaneado -> texto por OCR LOCAL (nada sale)


def test_read_js_shell_falls_to_browser(monkeypatch, tmp_path):
    shell = "<html><body><div id='root'></div><script>" + "x" * 30000 + "</script></body></html>"
    _patch_fetch(monkeypatch, FakeResp(shell))
    sentinel = ReadResult(url="u", final_url="u", ok=True, markdown="FROM_BROWSER", meta={"path": "browser"})
    monkeypatch.setattr(RD, "_read_browser", lambda *a, **k: sentinel)
    res = read(FakeTalosR(tmp_path), "https://e.com/app", formats=("markdown",))
    assert res.markdown == "FROM_BROWSER" and res.meta["path"] == "browser"   # poco texto + mucho HTML → navegador


def test_read_require_proxy_fail_closed(tmp_path):
    res = read(FakeTalosR(tmp_path, require_proxy=True), "https://e.com/p")
    assert not res.ok and ("requerido" in (res.error or "") or "fail-closed" in (res.error or ""))


def test_read_screenshot_forces_browser(monkeypatch, tmp_path):
    def _no_http(proxy=None):
        raise AssertionError("con screenshot NO debe intentar HTTP")
    monkeypatch.setattr(RD, "make_fetcher", _no_http)
    monkeypatch.setattr(RD, "_read_browser",
                        lambda *a, **k: ReadResult(url="u", final_url="u", ok=True, screenshot_path="/s.png",
                                                   meta={"path": "browser"}))
    res = read(FakeTalosR(tmp_path), "https://e.com/p", formats=("screenshot",))
    assert res.screenshot_path == "/s.png"                  # screenshot exige navegador (no HTTP)
