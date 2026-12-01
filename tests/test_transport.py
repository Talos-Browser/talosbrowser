"""Núcleo del transporte directo (velocidad L1): json-path, aprender y reejecutar.

Todo sin red: :func:`replay_transport` recibe un ``requester`` falso inyectado.
"""
import pytest

from talos import transport as T
from talos.fastpath import FastResult
from talos.recipe import Field, Recipe, Transport


# ---- json-path --------------------------------------------------------------------------------------------
def test_get_path_dict_y_lista():
    doc = {"resultado": {"estado": "VIGENTE", "items": [{"n": "A"}, {"n": "B"}]}}
    assert T.get_path(doc, ["resultado", "estado"]) == "VIGENTE"
    assert T.get_path(doc, ["resultado", "items", 1, "n"]) == "B"
    assert T.get_path(doc, ["no", "existe"]) is None
    assert T.get_path(doc, ["resultado", "items", 9]) is None       # índice fuera de rango → None


def test_find_path():
    doc = {"a": {"b": "VIGENTE"}, "lista": [{"x": "1"}, {"x": "objetivo"}]}
    assert T.find_path(doc, "VIGENTE") == ["a", "b"]
    assert T.find_path(doc, "objetivo") == ["lista", 1, "x"]
    assert T.find_path(doc, "no-esta") is None


def test_find_path_ignora_booleanos():
    # str(True) == 'True'; un target 'True' NO debe casar un bool (no es un escalar 'de dato').
    assert T.find_path({"activo": True}, "True") is None


# ---- parameterize -----------------------------------------------------------------------------------------
def test_parameterize_reemplaza_valores():
    assert T.parameterize("https://p/api?doc=123456", {"123456": "cedula"}) == "https://p/api?doc={cedula}"


def test_parameterize_valores_largos_primero():
    # '12' es substring de '123': el valor largo debe reemplazarse primero para no corromper el otro.
    out = T.parameterize("a=123&b=12", {"12": "corto", "123": "largo"})
    assert out == "a={largo}&b={corto}"


# ---- aprender ---------------------------------------------------------------------------------------------
def _json_call(url, body, status=200, method="GET"):
    return {"method": method, "url": url, "content_type": "application/json", "body": body, "status": status}


def test_learn_escalar_ok():
    calls = [
        _json_call("https://p/logo?x=1", '{"unrelated": 1}'),                       # ruido
        _json_call("https://p/api?doc=123456", '{"r": {"estado": "VIGENTE", "doc": "123456"}}'),
    ]
    tr = T.learn_transport(calls, {"estado": "VIGENTE", "eco": "123456"},
                           params={"cedula": "123456"}, query="123456")
    assert tr is not None
    assert tr.url == "https://p/api?doc={cedula}"          # 'cedula' gana sobre 'query' (mismo valor)
    assert tr.map == {"estado": ["r", "estado"], "eco": ["r", "doc"]}
    assert tr.kind == "json" and tr.verified is False


def test_learn_se_abstiene_si_un_campo_no_esta():
    calls = [_json_call("https://p/api", '{"r": {"estado": "VIGENTE"}}')]
    # 'eco' (123456) NO aparece en el JSON → no se puede reproducir todo → abstenerse.
    assert T.learn_transport(calls, {"estado": "VIGENTE", "eco": "123456"}, params={}, query="") is None


def test_learn_se_abstiene_con_grupo():
    calls = [_json_call("https://p/api", '{"ok": 1}')]
    # el navegador sacó una LISTA (tabla) → esta versión no la reproduce → abstenerse (no perder datos).
    assert T.learn_transport(calls, {"tabla": [{"a": "1"}]}, params={}, query="") is None


def test_learn_prefiere_url_mas_corta():
    calls = [
        _json_call("https://p/api/v2/consulta/full?doc=123456&trace=xyz", '{"estado": "VIGENTE"}'),
        _json_call("https://p/api?doc=123456", '{"estado": "VIGENTE"}'),
    ]
    tr = T.learn_transport(calls, {"estado": "VIGENTE"}, params={"cedula": "123456"}, query="123456")
    assert tr is not None and tr.url == "https://p/api?doc={cedula}"


# ---- reejecutar -------------------------------------------------------------------------------------------
class _Resp:
    def __init__(self, text, status=200):
        self.text = text
        self.status_code = status
        self.headers = {"content-type": "application/json"}


def _recipe_con_transporte(confirm=None):
    return Recipe(
        name="consulta", confirm_field=confirm,
        fields=[Field(name="estado", optional=False), Field(name="eco", optional=False)],
        transport=Transport(method="GET", url="https://p/api?doc={query}", kind="json",
                             map={"estado": ["r", "estado"], "eco": ["r", "doc"]}),
    )


def test_replay_ok():
    recipe = _recipe_con_transporte(confirm="eco")
    visto = {}

    def fake(method, url, *, lang, timeout, headers=None, body=None, content_type=None):
        visto["url"] = url
        return _Resp('{"r": {"estado": "VIGENTE", "doc": "123456"}}')

    res = T.replay_transport(recipe, query="123456", requester=fake)
    assert visto["url"] == "https://p/api?doc=123456"        # plantilla resuelta
    assert res.ok and res.data == {"estado": "VIGENTE", "eco": "123456"}


def test_replay_confirm_field_no_ecoa_degrada():
    recipe = _recipe_con_transporte(confirm="eco")
    # el JSON trae OTRA cédula (registro ajeno): confirm_field no ecoa la consulta → ok=False → caer al browser.
    res = T.replay_transport(recipe, query="123456",
                             requester=lambda *a, **k: _Resp('{"r": {"estado": "VIGENTE", "doc": "999999"}}'))
    assert res is not None and res.ok is False


def test_replay_obligatorio_faltante_degrada():
    recipe = _recipe_con_transporte()
    # falta 'doc' → 'eco' (obligatorio) queda None → ok=False.
    res = T.replay_transport(recipe, query="123456",
                             requester=lambda *a, **k: _Resp('{"r": {"estado": "VIGENTE"}}'))
    assert res is not None and res.ok is False


def test_replay_status_error_degrada():
    recipe = _recipe_con_transporte()
    res = T.replay_transport(recipe, query="123456", requester=lambda *a, **k: _Resp("", status=503))
    assert res is not None and res.ok is False and res.status == 503


def test_replay_respuesta_no_json_degrada():
    recipe = _recipe_con_transporte()
    res = T.replay_transport(recipe, query="123456",
                             requester=lambda *a, **k: _Resp("<html>bloqueado</html>"))
    assert res is not None and res.ok is False


def test_replay_sin_transporte_devuelve_none():
    recipe = Recipe(name="x", fields=[Field(name="a")])
    assert T.replay_transport(recipe, query="1", requester=lambda *a, **k: _Resp("{}")) is None


def test_replay_numero_json_se_entrega_como_texto():
    # La API da el número como int; el navegador lo daría como texto → paridad: str.
    recipe = Recipe(
        name="c", fields=[Field(name="folio", optional=False)],
        transport=Transport(url="https://p/api?q={query}", kind="json", map={"folio": ["folio"]}),
    )
    res = T.replay_transport(recipe, query="1", requester=lambda *a, **k: _Resp('{"folio": 8842}'))
    assert res.ok and res.data == {"folio": "8842"}


# ---- integración con el runner ----------------------------------------------------------------------------
def test_runner_try_transport_envuelve_replay(monkeypatch):
    """_try_transport corta antes del navegador cuando el replay va OK, y se abstiene (None) si no."""
    from talos import RecipeRunner, Talos
    runner = RecipeRunner(Talos())
    recipe = _recipe_con_transporte()

    # replay OK → RunResult con meta['transport'] y los datos, SIN navegador
    monkeypatch.setattr(T, "replay_transport",
                        lambda *a, **k: FastResult(ok=True, data={"estado": "VIGENTE", "eco": "123456"},
                                                   url="https://p/api?doc=123456", status=200))
    rr = runner._try_transport(recipe, "123456", {})
    assert rr is not None and rr.ok and rr.meta.get("transport") is True
    assert rr.data == {"estado": "VIGENTE", "eco": "123456"}

    # replay ok=False (no validó) → None → el caller cae al fast-path/navegador
    monkeypatch.setattr(T, "replay_transport", lambda *a, **k: FastResult(ok=False))
    assert runner._try_transport(recipe, "123456", {}) is None

    # receta sin transporte → None (ni siquiera intenta)
    recipe.transport = None
    assert runner._try_transport(recipe, "123456", {}) is None


def test_try_transport_descarta_el_obsoleto(monkeypatch):
    """SELF-HEAL: un transporte que ya no valida (API cambió) se DESCARTA para re-aprenderse en el navegador."""
    from talos import RecipeRunner, Talos
    runner = RecipeRunner(Talos())
    recipe = _recipe_con_transporte()
    assert recipe.transport is not None
    monkeypatch.setattr(T, "replay_transport", lambda *a, **k: FastResult(ok=False, error="obsoleto"))
    assert runner._try_transport(recipe, "123456", {}) is None
    assert recipe.transport is None                     # descartado → la vía navegador lo re-aprende


def test_try_transport_conserva_si_replay_none(monkeypatch):
    """replay None (no aplica / sin cliente HTTP) NO descarta el transporte (no es que fallara la validación)."""
    from talos import RecipeRunner, Talos
    runner = RecipeRunner(Talos())
    recipe = _recipe_con_transporte()
    monkeypatch.setattr(T, "replay_transport", lambda *a, **k: None)
    assert runner._try_transport(recipe, "123456", {}) is None
    assert recipe.transport is not None                 # se conserva


# ---- captura del XHR (XhrTap), sin navegador --------------------------------------------------------------
class _FakeReq:
    def __init__(self, method="GET", post_data=None, headers=None):
        self.method = method
        self.post_data = post_data
        self.headers = headers or {}


class _FakeResp2:
    def __init__(self, url, status, ctype, body, req=None):
        self.url = url
        self.status = status
        self.headers = {"content-type": ctype}
        self._body = body
        self.request = req or _FakeReq()

    def text(self):
        return self._body


class _FakePageOn:
    def __init__(self):
        self._handlers = {}

    def on(self, event, handler):
        self._handlers.setdefault(event, []).append(handler)

    def fire(self, event, *a):
        for h in self._handlers.get(event, []):
            h(*a)


def test_xhrtap_captura_solo_json_ok():
    tap = T.XhrTap()
    page = _FakePageOn()
    tap.install(page)
    page.fire("response", _FakeResp2("https://p/api?doc=1", 200, "application/json", '{"estado":"VIGENTE"}'))
    page.fire("response", _FakeResp2("https://p/logo.png", 200, "image/png", "BINARIO"))          # no-json → fuera
    page.fire("response", _FakeResp2("https://p/api2", 500, "application/json", "{}"))              # 5xx → fuera
    page.fire("response", _FakeResp2("https://p/x", 200, "application/json", "{}",
                                     _FakeReq(method="DELETE")))                                    # método → fuera
    calls = tap.harvest()
    assert len(calls) == 1 and calls[0]["url"] == "https://p/api?doc=1" and "VIGENTE" in calls[0]["body"]


def test_xhrtap_alimenta_learn_transport():
    tap = T.XhrTap()
    page = _FakePageOn()
    tap.install(page)
    page.fire("response", _FakeResp2("https://p/api/consulta?doc=123456", 200, "application/json",
                                     '{"r": {"estado": "VIGENTE", "doc": "123456"}}'))
    tr = T.learn_transport(tap.harvest(), {"estado": "VIGENTE", "eco": "123456"},
                           params={"cedula": "123456"}, query="123456")
    assert tr is not None and tr.url == "https://p/api/consulta?doc={cedula}"
    assert tr.map == {"estado": ["r", "estado"], "eco": ["r", "doc"]}


def test_xhrtap_respeta_tope_de_tamano():
    tap = T.XhrTap(max_bytes=10)
    page = _FakePageOn()
    tap.install(page)
    page.fire("response", _FakeResp2("https://p/api", 200, "application/json", "x" * 100))   # cuerpo > tope
    assert tap.harvest() == []


def test_xhrtap_handler_nunca_lanza():
    tap = T.XhrTap()

    class Boom:                                        # acceder a .status explota
        @property
        def status(self):
            raise RuntimeError("boom")

    tap._on(Boom())                                    # no debe propagar
    assert tap.harvest() == []


# ============================================================================================
# XhrTap: qué content-types observa. Por defecto JSON (comportamiento histórico); opcionalmente
# también HTML, para la clase ENORME de apps server-rendered cuyos XHR devuelven vistas parciales
# (ASP.NET MVC, Rails, Django…). Sin esto, esos portales eran invisibles al aprendizaje.
# ============================================================================================
class _RespFalsa:
    """Respuesta de mentira con lo justo que lee el handler (todo síncrono, como Playwright)."""

    def __init__(self, ctype, status=200, method="GET", url="https://p.example/x"):
        self.headers = {"content-type": ctype}
        self.status = status
        self.url = url
        self.request = type("R", (), {"method": method, "headers": {}})()


def test_xhrtap_por_defecto_solo_json():
    from talos.transport import XhrTap
    tap = XhrTap()
    tap._on(_RespFalsa("application/json; charset=utf-8"))
    tap._on(_RespFalsa("text/html; charset=utf-8"))
    assert len(tap._responses) == 1          # el HTML se ignora: comportamiento de siempre


def test_xhrtap_puede_observar_html():
    from talos.transport import XhrTap
    tap = XhrTap(content_types=("json", "html"))
    tap._on(_RespFalsa("application/json"))
    tap._on(_RespFalsa("text/html; charset=utf-8"))
    tap._on(_RespFalsa("image/png"))         # lo que no está en la lista sigue fuera
    assert len(tap._responses) == 2


def test_xhrtap_respeta_topes_y_errores():
    from talos.transport import XhrTap
    tap = XhrTap(max_calls=2, content_types=("html",))
    for _ in range(5):
        tap._on(_RespFalsa("text/html"))
    assert len(tap._responses) == 2          # tope de cantidad
    tap._on(_RespFalsa("text/html", status=500))
    assert len(tap._responses) == 2          # los >=400 no se aprenden


# ---- tope por content-length ANTES de leer el cuerpo ----------------------------------------------------------
def test_xhrtap_descarta_por_content_length_sin_leer_el_cuerpo():
    class Resp(_FakeResp2):
        def __init__(self, cl):
            super().__init__("https://p/api", 200, "application/json", "{}")
            if cl is not None:
                self.headers["content-length"] = cl
            self.lecturas = 0

        def text(self):
            self.lecturas += 1
            return self._body

    tap = T.XhrTap(max_bytes=100)
    grande, chica, sin_cab, rara = Resp("5000"), Resp("10"), Resp(None), Resp("no-es-numero")
    for r in (grande, chica, sin_cab, rara):
        tap._on(r)
    assert tap._responses == [chica, sin_cab, rara]          # la grande ni se guarda
    tap.harvest()
    assert grande.lecturas == 0 and chica.lecturas == 1       # nunca se baja el cuerpo declarado gigante


def test_xhrtap_json_grande_de_servidor_local_no_cruza_el_driver():
    """Servidor local real: un JSON de 3 MB con content-length no se lee (text() no se llama); uno chico sí."""
    import http.server
    import threading

    grande = b'{"d": "' + b"x" * 3_000_000 + b'"}'
    chico = b'{"d": "ok"}'

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            if self.path == "/":
                cuerpo, ct = b"<html><script>fetch('/grande');fetch('/chico')</script></html>", "text/html"
            else:
                cuerpo, ct = (grande if self.path == "/grande" else chico), "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    try:
        from playwright.sync_api import sync_playwright
        pw_ctx = sync_playwright().start()
        br = pw_ctx.chromium.launch(headless=True)
    except Exception:  # noqa: BLE001
        pytest.skip("Chromium de Playwright no disponible")
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        page = br.new_page()
        tap = T.XhrTap(max_bytes=512_000)
        tap.install(page)
        page.goto(f"http://127.0.0.1:{srv.server_address[1]}/", wait_until="networkidle")
        page.wait_for_timeout(300)
        urls = [r.url.rsplit("/", 1)[-1] for r in tap._responses]
        assert urls == ["chico"]
        assert [c["url"].rsplit("/", 1)[-1] for c in tap.harvest()] == ["chico"]
    finally:
        srv.shutdown()
        srv.server_close()
        br.close()
        pw_ctx.stop()
