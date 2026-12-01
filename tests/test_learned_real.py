"""Lo aprendido por una receta se guarda por identidad (``Config.learned_state``), con Chromium REAL y un sitio local.

Corrida 1 en el sitio v1 (se guarda la huella en el almacén), sitio v2 con ids Y textos cambiados, corrida 2 que halla
el elemento por la huella (``source == "fingerprint"``) SIN modelo, por cada entrada: CLI ``run``,
``ServicioTalos.run_recipe`` (MCP) y ``Talos.do``. Además: la receta ``:ro`` corre y aprende, otra identidad no ve el
almacén, otro hash estructural se ignora, ``learned_state=None`` es idéntico a antes y dos procesos no se corrompen."""
import json
import multiprocessing
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talos import Talos
from talos import learned
from talos.config import Config, Headless
from talos.library import RecipeLibrary
from talos.recipe import Recipe
from talos.runner import RecipeRunner

V1 = """<!doctype html><html><body><form onsubmit="return false" class="consulta">
<label for="ced">Número de documento</label><input id="ced" name="documento" class="form-control">
<button id="go" class="btn btn-primary" type="button"
 onclick="document.getElementById('out').textContent='ok:'+document.getElementById('ced').value">Consultar</button>
</form><div id="out"></div></body></html>"""
V2 = """<!doctype html><html><body><form onsubmit="return false" class="consulta">
<label for="x7q">Identificación del titular</label><input id="x7q" name="documento" class="form-control">
<button id="b9" class="btn btn-primary" type="button"
 onclick="document.getElementById('out').textContent='ok:'+document.getElementById('x7q').value">Buscar ahora</button>
</form><div id="out"></div></body></html>"""


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@pytest.fixture
def sitio():
    estado = {"html": V1}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            cuerpo = estado["html"].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    estado["url"] = f"http://127.0.0.1:{srv.server_address[1]}/"
    yield estado
    srv.shutdown()
    srv.server_close()


def _receta(url, nombre="consulta_titular"):
    return (Recipe(nombre, start_url=url, identity="cuenta_a")
            .goto(url).fill("Número de documento", "{query}").click("Consultar")
            .add_field("salida", selector="#out"))


def _cfg(tmp_path, **kw):
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                  min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=8000, **kw)


@pytest.fixture
def corridas(monkeypatch):
    """Registra el RunResult de cada ``RecipeRunner.run`` (para leer ``meta['selector_sources']``)."""
    visto = []
    orig = RecipeRunner.run

    def run(self, *a, **k):
        r = orig(self, *a, **k)
        visto.append(r)
        return r
    monkeypatch.setattr(RecipeRunner, "run", run)
    return visto


def _fuentes(res):
    return set((res.meta.get("selector_sources") or {}).values())


def _archivos(cfg, ident="cuenta_a"):
    d = learned.store_dir(cfg, ident)
    return sorted(d.glob("*.json")) if d.is_dir() else []


def _dos_corridas(sitio, correr, archivos, corridas):
    """Corrida 1 en v1; sitio v2; corrida 2 sin modelo. Devuelve (res1, res2)."""
    r1 = correr()
    assert r1.ok and r1.data == {"salida": "ok:123"}, (r1.error, r1.data)
    assert len(archivos()) == 1
    sitio["html"] = V2
    r2 = correr()
    assert r2.ok and r2.data == {"salida": "ok:123"}, (r2.error, r2.data, _fuentes(r2))
    return r1, r2


# ---- las tres entradas ---------------------------------------------------------------------------------------------
def test_entrada_run_recipe_de_la_api(sitio, tmp_path, corridas):
    cfg = _cfg(tmp_path)
    t = Talos(config=cfg)
    receta = _receta(sitio["url"])
    _, r2 = _dos_corridas(sitio, lambda: t.run_recipe(receta, "123"), lambda: _archivos(cfg), corridas)
    assert "fingerprint" in _fuentes(r2)
    assert receta.steps[1].fingerprint is None and receta.steps[1].selector is None       # la del llamador, intacta


def test_entrada_cli_run(sitio, tmp_path, corridas, capsys, monkeypatch):
    from talos import cli
    monkeypatch.chdir(tmp_path)         # la evidencia por defecto va a ./.talos/evidence
    ruta = tmp_path / "r.json"
    _receta(sitio["url"]).save(ruta)
    cfg = _cfg(tmp_path)

    def correr():
        capsys.readouterr()
        cli.main(["run", str(ruta), "--query", "123", "--storage-dir", str(tmp_path / "perfiles")])
        return corridas[-1]
    _dos_corridas(sitio, correr, lambda: _archivos(cfg), corridas)
    assert "fingerprint" in _fuentes(corridas[-1])
    assert Recipe.load(ruta).steps[1].fingerprint is None                  # sin --save el archivo no se toca


def test_cli_save_escribe_lo_aprendido_en_el_archivo(sitio, tmp_path, corridas, capsys, monkeypatch):
    from talos import cli
    monkeypatch.chdir(tmp_path)         # la evidencia por defecto va a ./.talos/evidence
    ruta = tmp_path / "r.json"
    _receta(sitio["url"]).save(ruta)
    cli.main(["run", str(ruta), "--query", "123", "--save", "--storage-dir", str(tmp_path / "perfiles")])
    r = Recipe.load(ruta)
    assert r.steps[1].fingerprint and r.steps[2].fingerprint and r.revision > 0


def test_entrada_mcp_run_recipe(sitio, tmp_path, corridas):
    from talos.mcp.server import ServicioTalos
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    _receta(sitio["url"]).save(carpeta / "r.json")
    cfg = _cfg(tmp_path)
    s = ServicioTalos(carpeta, config=cfg, allow_private=True, allow_write=True)   # fill es mutante

    def correr():
        out = s.run_recipe("r.json", "123")
        assert out["ok"], out["error"]
        return corridas[-1]
    _dos_corridas(sitio, correr, lambda: _archivos(cfg), corridas)
    assert "fingerprint" in _fuentes(corridas[-1])


def test_entrada_talos_do_con_modelo_doble(sitio, tmp_path, corridas):
    class Modelo:
        llamadas = 0

        def extract(self, content, schema, instruction=None):
            Modelo.llamadas += 1
            return schema.model_validate({"recipe": "consulta_titular", "query": "123"})

        def reset_usage(self):
            pass

        def usage_totals(self):
            return {}
    lib = tmp_path / "lib"
    lib.mkdir()
    _receta(sitio["url"]).save(lib / "consulta_titular.json")
    cfg = _cfg(tmp_path)
    t = Talos(config=cfg)

    def correr():
        r = t.do("consulta el titular 123", library=RecipeLibrary(lib), model=Modelo(), allow_write=True)
        assert r.ok, r.error
        return corridas[-1]
    _dos_corridas(sitio, correr, lambda: _archivos(cfg), corridas)
    assert "fingerprint" in _fuentes(corridas[-1])
    assert Modelo.llamadas == 2                  # una por pedido (el enrutador); la corrida 2 no usó LLM para hallar nada


# ---- bordes ---------------------------------------------------------------------------------------------------------
def test_receta_de_solo_lectura_corre_y_aprende(sitio, tmp_path, corridas):
    ruta = tmp_path / "ro.json"
    _receta(sitio["url"]).save(ruta)
    os.chmod(ruta, stat.S_IREAD)
    try:
        cfg = _cfg(tmp_path)
        t = Talos(config=cfg)
        antes = ruta.read_bytes()
        _, r2 = _dos_corridas(sitio, lambda: t.run_recipe(Recipe.load(ruta), "123"), lambda: _archivos(cfg), corridas)
        assert "fingerprint" in _fuentes(r2) and ruta.read_bytes() == antes
    finally:
        os.chmod(ruta, stat.S_IREAD | stat.S_IWRITE)


def test_otra_identidad_no_ve_el_almacen_de_a(sitio, tmp_path, corridas):
    cfg = _cfg(tmp_path)
    t = Talos(config=cfg)
    assert t.run_recipe(_receta(sitio["url"]), "123", identity="cuenta_a").ok
    assert len(_archivos(cfg, "cuenta_a")) == 1 and _archivos(cfg, "cuenta_b") == []
    sitio["html"] = V2
    r = t.run_recipe(_receta(sitio["url"]), "123", identity="cuenta_b")
    assert "fingerprint" not in _fuentes(r)                               # B no tiene la huella de A


def test_learned_state_none_es_identico_a_hoy(sitio, tmp_path, corridas):
    cfg = _cfg(tmp_path, learned_state=None)
    t = Talos(config=cfg)
    assert t.run_recipe(_receta(sitio["url"]), "123").ok
    assert not (tmp_path / "perfiles" / "cuenta_a" / learned.DIR_NAME).exists()
    sitio["html"] = V2
    r = t.run_recipe(_receta(sitio["url"]), "123")
    assert "fingerprint" not in _fuentes(r)


def test_modo_shared_un_almacen_para_todas(sitio, tmp_path, corridas):
    cfg = _cfg(tmp_path, learned_state="shared")
    t = Talos(config=cfg)
    assert t.run_recipe(_receta(sitio["url"]), "123", identity="cuenta_a").ok
    assert not (tmp_path / "perfiles" / "cuenta_a" / learned.DIR_NAME).exists()
    assert len(list((tmp_path / "perfiles" / learned.DIR_NAME).glob("*.json"))) == 1
    sitio["html"] = V2
    r = t.run_recipe(_receta(sitio["url"]), "123", identity="cuenta_b")
    assert r.ok and "fingerprint" in _fuentes(r)


def test_otro_hash_estructural_se_ignora(sitio, tmp_path, corridas):
    cfg = _cfg(tmp_path)
    t = Talos(config=cfg)
    assert t.run_recipe(_receta(sitio["url"]), "123").ok
    sitio["html"] = V2
    otra = _receta(sitio["url"], "otro_nombre")
    r = t.run_recipe(otra, "123")
    assert "fingerprint" not in _fuentes(r)                               # el nombre es estructural: otro hash


# ---- dos procesos escribiendo el mismo almacén -----------------------------------------------------------------------
def _escritor(carpeta, n):
    cfg = Config(storage_dir=Path(carpeta))
    for k in range(40):
        learned.save(cfg, "x", "a" * 64, {"steps": [], "login_steps": [], "fields": [], "revision": n * 1000 + k,
                                          "relleno": "z" * 4000})


def test_dos_procesos_no_corrompen_el_almacen(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    ps = [ctx.Process(target=_escritor, args=(str(tmp_path), n)) for n in range(3)]
    for p in ps:
        p.start()
    for p in ps:
        p.join(120)
        assert p.exitcode == 0
    cfg = Config(storage_dir=tmp_path)
    st = learned.load(cfg, "x", "a" * 64)
    assert st is not None and st["relleno"] == "z" * 4000
    d = learned.store_dir(cfg, "x")
    assert [p.name for p in d.iterdir()] == ["a" * 64 + ".json"]          # sin temporales
    json.loads((d / ("a" * 64 + ".json")).read_text(encoding="utf-8"))
