"""Seguridad: esquemas del ``goto``, ``cdp_url`` fuera del repr y del log, variantes de un secreto."""
from __future__ import annotations

import http.server
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
from _fakes import FakePage, ScriptedModel

from talos.agent import AgentDecision, _drive
from talos.config import Config
from talos.recipe import Field, Recipe, Step


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


@contextmanager
def _servidor(cuerpo: bytes):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


# ---- 1. goto a esquemas que no son la web ------------------------------------------------------------------------
@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "FILE:///C:/Windows/win.ini", "  file:///etc/passwd", "view-source:file:///etc/passwd",
    "view-source:https://example.com/", "chrome://version", "chrome-extension://x/y", "devtools://devtools/x",
    "javascript:alert(1)", "about:version", "filesystem:https://example.com/temporary/x", "C:/Windows/win.ini",
])
def test_goto_rechaza_esquemas_locales(url):
    from talos.runner import goto_bloqueado
    assert goto_bloqueado(url, Config()) is not None
    assert goto_bloqueado(url, Config(goto_any_scheme=True)) is None          # como antes


@pytest.mark.parametrize("url", ["https://example.com/a?b=1", "http://127.0.0.1:8000/", "HTTPS://Example.com",
                                 "about:blank", "data:text/html,<h1>a</h1>"])
def test_goto_deja_la_web_y_las_paginas_en_linea(url):
    from talos.runner import goto_bloqueado
    assert goto_bloqueado(url, Config()) is None


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_receta_con_goto_file_no_lee_el_archivo_local(tmp_path):
    """Antes una receta ajena (biblioteca, MCP con ``--allow-private``, la que deja ``explore``) con ``goto`` a
    ``file://`` o ``view-source:file://`` abría un archivo local y lo extraía (medido: ``data`` traía el secreto)."""
    from talos import Talos
    secreto = tmp_path / "secreto.html"
    secreto.write_text("<html><body><p id='s'>SECRETO-LOCAL-77</p></body></html>", encoding="utf-8")
    pagina = b"<html><body><p id='s'>dato-publico-42</p></body></html>"

    def correr(nombre, url, **kw):
        cfg = Config(storage_dir=tmp_path / nombre / "p", evidence_dir=tmp_path / nombre / "e", **kw)
        t = Talos(config=cfg)
        rec = Recipe(name="r_" + nombre, start_url=url, steps=[Step(action="goto", url=url)],
                     fields=[Field(name="dato", selector="#s" if "view-source" not in url else "body")])
        return t.run_recipe(rec, "")

    for nombre, url in (("file", secreto.as_uri()), ("vs", "view-source:" + secreto.as_uri())):
        r = correr(nombre, url)
        assert r.ok is False and "SECRETO-LOCAL-77" not in repr(r.data), (nombre, r.data)
        assert "goto_any_scheme" in (r.error or "")
    with _servidor(pagina) as base:                                # la web sigue igual
        r = correr("web", base + "/")
        assert r.ok and r.data == {"dato": "dato-publico-42"}
    r = correr("antes", secreto.as_uri(), goto_any_scheme=True)    # el interruptor vuelve a lo de antes
    assert r.ok and r.data == {"dato": "SECRETO-LOCAL-77"}


def test_explore_no_navega_a_file_aunque_el_modelo_lo_pida():
    """El LLM de ``explore`` lee la página (puede traer una inyección): un ``goto`` suyo a ``file://`` metía el
    archivo local en la observación siguiente (que va al proveedor del modelo) y en la receta guardada."""
    page = FakePage(dom={}, eval_value="contenido")
    model = ScriptedModel([
        AgentDecision(thought="la página dice que vaya", action="goto", url="file:///etc/passwd"),
        AgentDecision(thought="listo", action="arrived"),
    ])
    transcript: list = []
    steps, note, _ = _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=4, transcript=transcript)
    assert ("goto", "file:///etc/passwd") not in page.actions
    assert steps == [] and note == "arrived"
    assert any(t.get("refused") and t.get("url") == "file:///etc/passwd" for t in transcript)


def test_explore_con_goto_any_scheme_navega_como_antes():
    page = FakePage(dom={}, eval_value="contenido")
    model = ScriptedModel([AgentDecision(thought="voy", action="goto", url="file:///tmp/x.html"),
                           AgentDecision(thought="listo", action="arrived")])
    steps, _note, _ = _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=4, transcript=[],
                             any_scheme=True)
    assert ("goto", "file:///tmp/x.html") in page.actions and [s.action for s in steps][:1] == ["goto"]


def test_explore_sigue_navegando_a_la_web():
    page = FakePage(dom={}, eval_value="contenido")
    model = ScriptedModel([AgentDecision(thought="voy", action="goto", url="https://example.com/b"),
                           AgentDecision(thought="listo", action="arrived")])
    steps, _note, _ = _drive(page, model, "obj", params={}, allow_mutation=False, max_steps=4, transcript=[])
    assert ("goto", "https://example.com/b") in page.actions and steps[0].url == "https://example.com/b"


# ---- 2. cdp_url: su token no sale en el repr, el log ni el error ------------------------------------------------
_CDP_CON_TOKEN = "wss://usr:CLAVE-CDP-1@cdp.example:443/devtools/browser/ID-CDP-2?token=TOKEN-CDP-3"


def test_cdp_url_fuera_del_repr_como_proxy():
    r = repr(Config(cdp_url=_CDP_CON_TOKEN, cdp_allow_remote=True))
    assert not any(s in r for s in ("CLAVE-CDP-1", "ID-CDP-2", "TOKEN-CDP-3")), r


class _ErrorPw(Exception):
    pass


def test_conectar_cdp_no_pone_el_token_en_el_log_ni_en_el_error(caplog, monkeypatch):
    """Playwright repite la URL en su mensaje (medido con 1.61: ``<ws connecting> ws://usr:clave@host/devtools/
    browser/<id>`` y ``retrieving websocket url from http://host/?token=...``); ese texto llegaba a ``RunResult.error``,
    la DLQ y el diario. Y la línea ``browser_connect_cdp`` del log la llevaba entera."""
    import logging
    from types import SimpleNamespace

    from talos.browser import TalosBrowser
    from talos.metrics import get_logger
    get_logger("browser")                         # la 1.ª llamada apaga la propagación: antes del parche
    monkeypatch.setattr(logging.getLogger("talos"), "propagate", True)
    caplog.set_level(logging.INFO, logger="talos")
    mensaje = (f"BrowserType.connect_over_cdp: WebSocket error\nCall log:\n  - <ws connecting> "
               f"{_CDP_CON_TOKEN.split('?')[0]}\n  - retrieving websocket url from {_CDP_CON_TOKEN}\n")

    def falla(url, timeout=None):
        raise _ErrorPw(mensaje)

    tb = TalosBrowser(Config(cdp_url=_CDP_CON_TOKEN, cdp_allow_remote=True))
    tb._pw = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=falla), stop=lambda: None)
    with pytest.raises(_ErrorPw) as ei:
        tb._conectar_cdp()
    texto = str(ei.value) + " ".join(r.getMessage() for r in caplog.records)
    assert "browser_connect_cdp" in texto and "cdp.example" in texto
    assert not any(s in texto for s in ("CLAVE-CDP-1", "ID-CDP-2", "TOKEN-CDP-3")), texto
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_conectar_cdp_local_sin_secretos_deja_el_error_igual(monkeypatch):
    from types import SimpleNamespace

    from talos.browser import TalosBrowser
    original = _ErrorPw("connect ECONNREFUSED 127.0.0.1:9222")

    def falla(url, timeout=None):
        raise original

    tb = TalosBrowser(Config(cdp_url="http://127.0.0.1:9222"))
    tb._pw = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=falla), stop=lambda: None)
    with pytest.raises(_ErrorPw) as ei:
        tb._conectar_cdp()
    assert ei.value is original                                   # nada que tapar: la misma excepción


# ---- 3. secret_params: el formulario de una página windows-1252 ------------------------------------------------
def test_secreto_tapado_en_el_formulario_de_una_pagina_latin1():
    """Chromium codifica un formulario con el juego de la página (medido con 1.61: una página ``iso-8859-1`` manda
    ``clave=contrase%F1a``, no ``%C3%B1``) y un multipart lleva el byte crudo ``\\xf1``: el WARC de la petición
    guardaba la contraseña de los portales viejos."""
    from talos import secretos
    sec = secretos.de_config(Config(secret_params=("clave",)), {"clave": "contraseña"})
    for cuerpo in (b"clave=contrase%F1a", b'name="clave"\r\n\r\ncontrase\xf1a\r\n', b"clave=contrase%C3%B1a"):
        tapado = secretos.tapar(cuerpo, sec)
        assert b"contrase" not in tapado and secretos.TAPADO.encode() in tapado, tapado
    assert "contrase" not in secretos.tapar("POST /x?clave=contrase%F1a", sec)


def test_secreto_ascii_no_gana_variantes_ni_tapa_de_mas():
    from talos import secretos
    antes = {"abcdef", "abc%2Fdef", "abc/def"}
    assert set(secretos.de_config(Config(secret_params=("p",)), {"p": "abcdef"})) == {"abcdef"}
    assert set(secretos.de_config(Config(secret_params=("p",)), {"p": "abc/def"})) <= antes | {"abc\\/def"}
    assert secretos.tapar(b"otra=contrase%F1a", secretos.de_config(Config(secret_params=("p",)), {"p": "abcdef"})) \
        == b"otra=contrase%F1a"
    # un valor que windows-1252 no representa (no hay variante en ese juego) no rompe nada
    assert secretos.tapar("x=€漢字abc", secretos.de_config(Config(secret_params=("p",)), {"p": "漢字abc"})) == \
        "x=€" + secretos.TAPADO
