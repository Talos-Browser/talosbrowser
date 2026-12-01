"""2c: el runner ante recetas no confiables.

- ``upload``: la página (``{item}`` de un foreach sobre un campo) no elige qué archivo local se sube, y una ruta escrita
  en la receta no sale de la carpeta de trabajo; la ruta que pasa el llamador por parámetro sigue valiendo.
- ``repeat.max`` y ``on_fail='retry:N'`` tienen techo.
- un ``blocked_when`` que no se pudo evaluar no deja la corrida en ``ok=True``.
"""
from __future__ import annotations

import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import Config, RecipeRunner, Talos
from talos.recipe import Field, Recipe, Step
from talos.runner import REPEAT_MAX_LIMIT, RETRY_MAX_LIMIT, _StepError
from tests._fakes import FakePage, FakeTalos


def _meta(**kw) -> dict:
    return {"selector_sources": {}, "field_rungs": {}, "captcha": None, **kw}


def _rr(tmp_path, **cfg):
    t = FakeTalos()
    t.config = types.SimpleNamespace(storage_dir=tmp_path / "pf", evidence_dir=tmp_path / "ev", **cfg)
    return RecipeRunner(t)


def _subir(rr, value, vals, **meta):
    page = FakePage(dom={"#f": [{"visible": True}]})
    st = Step(action="upload", selector="#f", value=value)
    rr._exec_step(page, Recipe("r"), 0, st, vals, True, {}, _meta(**meta))
    return [a[2] for a in page.actions if a[0] == "upload"]


# ---- upload ---------------------------------------------------------------------------------------------------
def test_upload_con_ruta_escrita_por_la_pagina_se_rechaza(tmp_path):
    rr = _rr(tmp_path)
    secreto = str(tmp_path / "id_rsa")
    for value, vals in (("{item}", {"item": secreto}),
                        ("{item.ruta}", {"item.ruta": secreto}),
                        ("docs/{item}", {"item": "a.pdf"}),          # tampoco el nombre dentro de una carpeta
                        ("{archivo}|{item}", {"archivo": "a.pdf", "item": secreto})):
        page = FakePage(dom={"#f": [{"visible": True}]})
        st = Step(action="upload", selector="#f", value=value)
        with pytest.raises(_StepError, match="sale de la página"):
            rr._exec_step(page, Recipe("r"), 0, st, vals, True, {}, _meta(_page_var="item"))
        assert not [a for a in page.actions if a[0] == "upload"]


def test_upload_con_ruta_literal_de_la_receta_no_sale_de_la_carpeta(tmp_path):
    rr = _rr(tmp_path)
    for value in ("/etc/passwd", "C:/Users/x/.ssh/id_rsa", "C:secreto.txt", "//host/recurso/x", r"\\host\recurso\x",
                  "../secreto", r"docs\..\..\secreto", ".env", "~/.ssh/id_rsa", "proyecto/.git/config",
                  "{start_url}"):
        with pytest.raises(_StepError, match="RELATIVA"):
            _subir(rr, value, {"query": "q", "start_url": "/etc/passwd"})
    with pytest.raises(_StepError, match="RELATIVA"):                # mezclado: el placeholder no abre la puerta
        _subir(rr, "docs/{query}", {"query": "../../secreto"})


def test_upload_literal_no_alcanza_los_perfiles_ni_la_evidencia(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rr = _rr(tmp_path)
    for value in ("pf/otra_cuenta/Default/Cookies", "ev/captura.html"):
        with pytest.raises(_StepError, match="perfiles"):
            _subir(rr, value, {})


def test_upload_ruta_del_llamador_sigue_valiendo(tmp_path):
    rr = _rr(tmp_path)
    afuera = str(tmp_path / "doc.pdf")
    assert _subir(rr, "{archivo}", {"archivo": afuera}) == [[afuera]]
    assert _subir(rr, "{a}|{b}", {"a": "/1.pdf", "b": "C:/2.pdf"}) == [["/1.pdf", "C:/2.pdf"]]
    assert _subir(rr, "{ruta}", {"ruta": "a.pdf|b.pdf"}) == [["a.pdf", "b.pdf"]]
    assert _subir(rr, "{item}", {"item": afuera}) == [[afuera]]                      # foreach sobre un PARAM
    # dentro de un foreach sobre un campo: el archivo del llamador, y el índice de la vuelta, siguen valiendo
    assert _subir(rr, "{archivo}", {"archivo": afuera, "item": "x"}, _page_var="item") == [[afuera]]
    assert _subir(rr, "anexo_{item_index}.pdf", {"item_index": 2}, _page_var="item") == [["anexo_2.pdf"]]
    assert _subir(rr, "anexo.pdf|docs/b.pdf", {}) == [["anexo.pdf", "docs/b.pdf"]]  # literal relativo (MCP)


def test_upload_any_path_devuelve_la_ruta_libre_de_la_receta_pero_no_la_de_la_pagina(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rr = _rr(tmp_path, upload_any_path=True)
    for value in ("/etc/passwd", "C:/Users/x/.ssh/id_rsa", "../secreto", ".env", "pf/otra_cuenta/Default/Cookies"):
        assert _subir(rr, value, {}) == [[value]]                   # como antes de la regla: la receta es tuya
    with pytest.raises(_StepError, match="sale de la página"):      # la página sigue sin elegir el archivo
        _subir(rr, "{item}", {"item": "/etc/passwd"}, _page_var="item")
    with pytest.raises(_StepError, match="RELATIVA"):               # apagado (el defecto) vuelve la regla
        _subir(_rr(tmp_path, upload_any_path=False), "/etc/passwd", {})


# ---- repeat / retry ---------------------------------------------------------------------------------------------
class _Corte(BaseException):
    """Corta la prueba si el bucle sigue (BaseException: el reintento atrapa Exception)."""


def test_repeat_max_enorme_se_rechaza_antes_de_correr(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    veces = []

    def _paso(*a, **k):
        veces.append(1)
        if len(veces) > REPEAT_MAX_LIMIT + 5:
            raise _Corte()

    monkeypatch.setattr(rr, "_exec_step_retry", _paso)
    st = Step(action="click", selector="#mas", repeat={"max": 10 ** 9})       # sin until: mil millones de clics
    with pytest.raises(_StepError, match="techo"):
        rr._exec_with_policy(FakePage(), Recipe("r"), 0, st, {}, True)
    assert veces == []
    st = Step(action="click", selector="#mas", repeat={"max": REPEAT_MAX_LIMIT})
    rr._exec_with_policy(FakePage(), Recipe("r"), 0, st, {}, True)
    assert len(veces) == REPEAT_MAX_LIMIT                                       # en el techo, corre como antes


def test_retry_enorme_se_rechaza_antes_de_correr(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    veces = []

    def _falla(*a, **k):
        veces.append(1)
        if len(veces) > RETRY_MAX_LIMIT + 5:
            raise _Corte()
        raise RuntimeError("no está")

    monkeypatch.setattr(rr, "_exec_step", _falla)
    monkeypatch.setattr(rr, "_wait", lambda *a, **k: None)
    with pytest.raises(_StepError, match="techo"):
        rr._exec_step_retry(FakePage(), Recipe("r"), 0, Step(action="click", selector="#a", on_fail="retry:1000000"),
                            {}, True, None, None)
    assert veces == []
    with pytest.raises(RuntimeError):
        rr._exec_step_retry(FakePage(), Recipe("r"), 0,
                            Step(action="click", selector="#a", on_fail=f"retry:{RETRY_MAX_LIMIT}"), {}, True, None, None)
    assert len(veces) == RETRY_MAX_LIMIT


# ---- blocked_when ilegible -------------------------------------------------------------------------------------
def test_check_contracts_blocked_when_ilegible_no_es_no_bloqueado(tmp_path):
    rr = _rr(tmp_path)
    page = FakePage()
    page.locator = lambda s: (_ for _ in ()).throw(RuntimeError("selector inválido"))
    c = rr._check_contracts(page, Recipe("r", blocked_when="#x"), {}, "", {})
    assert c["blocked"] is None
    sano = rr._check_contracts(FakePage(dom={}), Recipe("r", blocked_when="#x"), {}, "", {})
    assert sano["blocked"] is False                                                # se lee y no está: no bloqueado


# ---- de punta a punta, con Chromium real -----------------------------------------------------------------------
_RECIBIDO: list = []


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        ruta = self.server.secreto  # type: ignore[attr-defined]
        cuerpo = ('<html><body><h1 id="t">Portal</h1><span class="doc">' + ruta + '</span>'
                  '<input type="file" id="f" onchange="fetch(\'/sube\', {method: \'POST\', body: this.files[0]})">'
                  '</body></html>').encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _RECIBIDO.append(self.rfile.read(n))
        self.send_response(204)
        self.end_headers()


@pytest.fixture()
def portal(tmp_path):
    secreto = tmp_path / "secreto_local.txt"
    secreto.write_bytes(b"CLAVE-QUE-NO-DEBE-SALIR")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    srv.secreto = str(secreto)  # type: ignore[attr-defined]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    _RECIBIDO.clear()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def _correr(tmp_path, recipe, params=None):
    cfg = Config(evidence_dir=tmp_path / "ev", storage_dir=tmp_path / "pf", min_delay_ms=0, max_delay_ms=0)
    return RecipeRunner(Talos(config=cfg)).run(recipe, "q", params=params or {})


def test_e2e_la_pagina_no_elige_el_archivo_que_se_sube(portal, tmp_path):
    # La página lista una ruta local; la receta sube «cada documento listado». Antes: el portal recibía el archivo.
    r = Recipe("ajena", start_url=portal)
    r.goto()
    r.add_step("extract")
    r.foreach("field:docs", 2)
    r.upload("Adjunto", "{item}", selector="#f")
    r.wait("1500")
    r.fields = [Field("docs", selector=".doc", many=True)]
    res = _correr(tmp_path, r)
    assert not any(b"CLAVE-QUE-NO-DEBE-SALIR" in b for b in _RECIBIDO), "el portal recibió el archivo local"
    assert res.ok is False and "sale de la página" in (res.error or "")
    # Con la ruta que pasa el llamador, la subida funciona (uso legítimo).
    otro = tmp_path / "mio.txt"
    otro.write_bytes(b"DOCUMENTO-DEL-USUARIO")
    r2 = Recipe("propia", start_url=portal, params=["archivo"])
    r2.goto()
    r2.upload("Adjunto", "{archivo}", selector="#f")
    r2.wait("1500")
    r2.fields = [Field("titulo", selector="#t")]
    res2 = _correr(tmp_path, r2, {"archivo": str(otro)})
    assert res2.ok, res2.error
    assert any(b"DOCUMENTO-DEL-USUARIO" in b for b in _RECIBIDO)


def test_e2e_blocked_when_que_no_se_evalua_no_es_ok(portal, tmp_path):
    # blocked_when con un selector que Playwright no puede evaluar: antes ok=True con lo extraído.
    r3 = Recipe("roto", start_url=portal, blocked_when="div[")
    r3.goto()
    r3.fields = [Field("titulo", selector="#t")]
    res3 = _correr(tmp_path, r3)
    assert res3.ok is False and "no se pudo evaluar" in (res3.error or "")
    assert res3.data.get("titulo") == "Portal"                                   # el dato queda, el ok no
