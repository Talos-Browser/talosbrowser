"""Los bloques de código Python del README corren (contra un servidor local en 127.0.0.1, puerto libre).

Cada bloque se localiza en el README por su primera línea distintiva y se ejecuta TAL CUAL, salvo que los hosts de
ejemplo (`portal.example`, `portal`) se cambian por el servidor local. Los nombres que el README deja sin definir
(`recipe`, `ctx`, `clave`, ...) los pone la prueba en el espacio de nombres, como los pondría el lector.
Si renombras una API o cambias un ejemplo del README y esta prueba falla, arregla el README (o el código).
"""
from __future__ import annotations

import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

README = Path(__file__).resolve().parent.parent / "docs" / "GUIA.md"


def _bloques() -> list[str]:
    txt = README.read_text(encoding="utf-8")
    return [m.group(1) for m in re.finditer(r"```python\n(.*?)```", txt, re.S)]


def _bloque(marca: str) -> str:
    hallados = [b for b in _bloques() if marca in b]
    assert len(hallados) == 1, f"{marca!r}: {len(hallados)} bloques del README la contienen"
    return hallados[0]


_PAGINA = ("<html><head><title>Hola</title></head><body><h1 id='t'>Titulo {n}</h1>"
           "<label for='d'>Número de documento</label><input id='d' name='d'>{boton}</body></html>")


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _enviar(self, code, cuerpo, ct="text/html; charset=utf-8", extra=()):
        b = cuerpo if isinstance(cuerpo, bytes) else cuerpo.encode()
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(b)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/":
            self._enviar(200, _PAGINA.format(n=0, boton="<button>Consultar</button>"),
                         extra=[("Set-Cookie", "sid=abc; Path=/")])
        elif p.startswith("/item/"):
            n = p.rsplit("/", 1)[-1]
            self._enviar(200, _PAGINA.format(n=n, boton="" if n == "2" else "<button>Continuar</button>"))
        elif p == "/panel":
            if "sid=abc" in (self.headers.get("Cookie") or ""):
                self._enviar(200, "<html><body>panel ok</body></html>")
            else:
                self._enviar(302, "", extra=[("Location", "/login")])
        elif p == "/login":
            self._enviar(200, "<html><body>login</body></html>")
        elif p == "/doc.pdf":
            self._enviar(200, b"%PDF-1.4\n" + b"x" * 200, ct="application/pdf",
                         extra=[("Content-Disposition", "attachment; filename=doc.pdf")])
        else:
            self._enviar(404, "no")


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


def _local(codigo: str, base: str) -> str:
    return (codigo.replace("https://portal.example/", base)
                  .replace("https://portal/", base))


def _chromium_disponible() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
        return bool(exe) and Path(exe).exists()
    except Exception:  # noqa: BLE001
        return False


necesita_chromium = pytest.mark.skipif(not _chromium_disponible(), reason="Chromium de Playwright no disponible")


# --- sin navegador -----------------------------------------------------------------------------------------------

def test_bloque_config_headless_y_demas():
    ns: dict = {}
    exec(_bloque("headless=Headless.INVISIBLE"), ns)


def test_bloque_modelo_openai_compat(monkeypatch):
    pytest.importorskip("openai")
    monkeypatch.setenv("FIREWORKS_API_KEY", "clave-falsa-de-prueba")
    ns: dict = {}
    exec(_bloque("OpenAICompatModel("), ns)
    assert type(ns["model"]).__name__ == "OpenAICompatModel"


def test_bloque_presets():
    ns: dict = {}
    exec(_bloque("Config.fast()"), ns)


def test_bloque_durable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    hechos: list = []
    log: list = []

    def subir():
        raise RuntimeError("falla a propósito")

    ns = {"clave": "k1", "hacer_algo": lambda: hechos.append(1), "get": lambda u: "v", "url": "u",
          "crear": lambda: log.append("crear"), "borrar": lambda: log.append("borrar"),
          "subir": subir, "bajar": lambda: log.append("bajar")}
    codigo = _bloque("IdempotencyLedger(")
    with pytest.raises(RuntimeError):       # la saga relanza el fallo del paso 2 tras compensar el 1
        exec(codigo, ns)
    assert hechos == [1] and ns["valor"] == "v" and log == ["crear", "borrar"]


def test_bloque_http_extract(base):
    from talos import Recipe
    recipe = Recipe("est", start_url=base + "item/1")
    recipe.goto(url="{start_url}")
    recipe.add_field("titulo", selector="#t")
    ns = {"recipe": recipe}
    exec(_bloque("http_extract(recipe"), ns)
    pytest.importorskip("selectolax")
    assert ns["res"] is not None and ns["res"].ok and ns["res"].data["titulo"] == "Titulo 1"


# --- con Chromium real contra el servidor local ------------------------------------------------------------------

@necesita_chromium
def test_bloque_recipe_runner_con_checkpoint(base, tmp_path, monkeypatch):
    from talos import Recipe
    monkeypatch.chdir(tmp_path)
    r = Recipe("uno", start_url=base)
    r.goto(url="{start_url}")
    r.add_step("extract")
    r.add_field("titulo", selector="#t")
    r.save("receta.json")
    ns = {"model": None}
    exec(_bloque('Recipe.load("receta.json")'), ns)
    res = ns["res"]
    assert res.ok and res.data == {"titulo": "Titulo 0"} and res.found == 1


@necesita_chromium
def test_bloque_foreach(base, tmp_path, monkeypatch):
    from talos import Talos
    monkeypatch.chdir(tmp_path)
    ns = {"Recipe": __import__("talos").Recipe, "RecipeRunner": __import__("talos").RecipeRunner, "talos": Talos()}
    exec(_local(_bloque("r.foreach("), base), ns)
    filas = ns["res"].data["filas"]
    assert [f["item"] for f in filas] == ["1", "2", "3"]
    assert filas[0]["data"] == {"titulo": "Titulo 1"} and "error" in filas[1] and filas[2]["data"] == {"titulo": "Titulo 3"}
    assert ns["res"].meta["foreach"][0]["failed"] == 1


@pytest.fixture
def contexto(base, tmp_path):
    from talos import Config
    from talos.browser import TalosBrowser
    cfg = Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "evidencia")
    with TalosBrowser(cfg) as tb:
        with tb.context("readme") as ctx:
            pg = ctx.new_page()
            pg.goto(base)                                    # el servidor da la cookie `sid`
            pg.evaluate("localStorage.setItem('auth', JSON.stringify({access_token:'tok123'}))")
            yield tb, ctx, pg


@necesita_chromium
def test_bloques_de_sesion_http_y_descargas(base, contexto, tmp_path):
    tb, ctx, pg = contexto
    ns: dict = {"ctx": ctx}
    exec(_local(_bloque("cookies_to_context(ctx, sess)"), base), ns)          # traspaso navegador -> HTTP
    assert ns["r"].status_code == 200 and "panel ok" in ns["r"].text
    sess_http = ns["sess"]

    # el bloque del token en localStorage continúa el anterior (usa `make_fetcher` y `TalosSession` ya importados)
    exec(_bloque("from_context(ctx, web_storage=True)   #").replace("https://app.ejemplo", base.rstrip("/")), ns)
    assert [c["key"] for c in ns["sess"].storage_candidates()] == ["auth"]

    (tmp_path / "descargas").mkdir()
    cod = _local(_bloque("from talos.download import download, fetch_file"), base)
    cod = cod.replace('"./descargas"', repr(str(tmp_path / "descargas")))
    ns2 = {"sess": sess_http, "ctx": ctx, "url": base + "doc.pdf"}
    exec(cod, ns2)
    assert ns2["r"].ok and Path(ns2["r"].path).read_bytes().startswith(b"%PDF")


@necesita_chromium
def test_bloque_cuenta_y_prestamo(base, contexto):
    tb, ctx, pg = contexto

    def hacer_login(page):
        page.goto(base)

    ns = {"tb": tb, "cfg": None, "hacer_login": hacer_login}
    codigo = _local(_bloque("tb.account("), base)
    # el bloque abre su propio `with TalosBrowser(cfg)`: se ejecuta con la cuenta sobre el `tb` ya abierto
    cuerpo = codigo.split("\n", 2)[2]
    cuerpo = "\n".join(ln[4:] if ln.startswith("    ") else ln for ln in cuerpo.splitlines())
    exec(cuerpo, ns)


@necesita_chromium
def test_bloque_localizadores_semanticos(base, contexto):
    tb, ctx, pg = contexto
    p = ctx.new_page()
    p.goto(base)
    ns = {"page": p, "query": "123"}
    exec(_bloque("L.smart_fill("), ns)
    assert p.input_value("#d") == "123"


@necesita_chromium
def test_bloque_asyncio(base, tmp_path):
    import asyncio

    from talos import Config, Recipe
    rec = Recipe("doc", start_url=base, params=["cedula"])
    rec.goto(url=base + "item/{cedula}")
    rec.add_step("extract")
    rec.add_field("titulo", selector="#t")
    codigo = _bloque("AsyncTalos(lambda").replace("r = await at.run_recipe(", "r0 = r = await at.run_recipe(")
    codigo = codigo.replace("max_workers=4", "max_workers=2")          # menos Chromium a la vez; el resto, tal cual
    cuerpo = "async def _main():\n" + "\n".join("    " + ln for ln in codigo.splitlines()) + "\n    return locals()\n"
    ns = {"cfg": Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "evidencia"),
          "recipe": rec, "consultas": ["1", "3"], "url": base + "item/7"}
    exec(cuerpo, ns)
    loc = asyncio.run(ns["_main"]())
    assert loc["r0"].ok and loc["r0"].data == {"titulo": "Titulo 123456"}
    assert loc["r"].ok and loc["r"].data == {"titulo": "Titulo 3"}               # el último de run_many, en orden
    assert loc["rr"].ok and "Titulo 7" in loc["rr"].markdown


# --- bloques que faltaban (t22): «Empezar», «Uso mínimo», LiveSession y la caché de recursos --------------------------

def test_bloque_empezar_read_por_http(base):
    pytest.importorskip("selectolax")
    codigo = _bloque("Talos().read(").replace("https://quotes.toscrape.com/", base)
    ns: dict = {}
    exec(codigo, ns)
    r = ns["r"]
    assert r.ok and r.meta["path"] == "http" and not r.empty
    assert "Titulo 0" in r.markdown


@necesita_chromium
def test_bloque_uso_minimo(base, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    codigo = _bloque("class MiFuente(Source)").replace("https://example.com", base)
    ns: dict = {}
    exec(codigo, ns)
    assert ns["res"].ok and ns["res"].data == "Hola"


def test_bloque_cache_de_recursos_construye():
    from talos import Config
    ns: dict = {"Config": Config}                       # el bloque del README da por hecho el import de arriba
    exec(_bloque("Config(resource_cache=None)"), ns)


@necesita_chromium
def test_bloque_livesession(base, contexto):
    from talos.http import make_fetcher
    tb, ctx, pg = contexto
    ns = {"ctx": ctx, "page": pg, "make_fetcher": make_fetcher, "url_portal": base, "url_api": base + "panel"}
    codigo = _bloque("from talos.livesession import LiveSession") + "\n    resp = get(url_api, 'es-CO', 15)\n"
    exec(codigo, ns)
    assert ns["resp"].status_code == 200 and "panel ok" in ns["resp"].text
