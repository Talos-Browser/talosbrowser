"""DSL de recetas ampliado: ``foreach``, ``popup``/``close_popup``, ``download`` y el reporte de curaciones
(``meta['healings']``). Chromium real contra un servidor local 127.0.0.1 (puerto libre); el parser y el hash, sin
navegador. Todo es aditivo: una receta sin estas acciones tiene el mismo hash y el mismo JSON que antes."""
import hashlib
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talos import Config, RecipeRunner, Talos
from talos.recipe import Field, Recipe, Step

# Hash de una receta SIN acciones nuevas, calculado con el recipe.py ANTERIOR a estos cambios (HEAD 5bc1b59).
HASH_RECETA_VIEJA = "40088d5d08ddc20a4f14131b1a0e59e582f0f42da3b0b34f99c21aeae38b3d75"

INDEX = """<html><body><h1 id="home">Inicio</h1>
<a id="pop" target="_blank" href="/popup">Abrir</a> <a id="same" href="/popup">Mismo</a>
<a id="dl" href="/file.csv">Bajar</a> <a id="big" href="/big.bin">Grande</a> <a id="nodl" href="/popup">SinDescarga</a>
<a class="lnk" href="/item/1">1</a> <a class="lnk" href="/item/2">2</a> <a class="lnk" href="/item/3">3</a>
<button id="guardar_nuevo" type="button">Guardar</button></body></html>"""


class _H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body: bytes, ctype="text/html; charset=utf-8", extra=None):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path
        if p.startswith("/item/"):
            n = p.rsplit("/", 1)[1]
            go = "" if n == "2" else '<button id="go" type="button">Continuar</button>'
            self._send(f'<html><body><h1 id="t">Item {n}</h1>{go}</body></html>'.encode())
        elif p.startswith("/popup"):
            self._send(b'<html><body><h1 id="ph">Popup</h1></body></html>')
        elif p == "/file.csv":
            self._send(b"a,b\n1,2\n", "text/csv", {"Content-Disposition": 'attachment; filename="reporte.csv"'})
        elif p == "/big.bin":
            self._send(b"x" * 5000, "application/octet-stream",
                       {"Content-Disposition": 'attachment; filename="grande.bin"'})
        else:
            self._send(INDEX.encode())


@pytest.fixture(scope="module")
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()
    srv.server_close()
    th.join(timeout=5)


def _run(tmp_path, recipe, params=None, **kw):
    cfg = Config(evidence_dir=tmp_path / "ev", storage_dir=tmp_path / "pf", min_delay_ms=0, max_delay_ms=0)
    return RecipeRunner(Talos(config=cfg)).run(recipe, "q", params=params or {}, **kw)


def _loop_recipe(base, items="param:ids", on_fail=None, **spec):
    r = Recipe("lista", start_url=base, params=["ids"])
    r.foreach(items, 3, collect="filas", on_fail=on_fail, **spec)
    r.goto(url="{start_url}item/{item}")
    r.click("Continuar", selector="#go")
    r.add_step("extract")
    r.add_field("titulo", selector="#t")
    return r


# ---------------------------------------------------------------- parser (sin navegador)
def test_parser_errores_claros():
    def boom(match, **kw):
        with pytest.raises(ValueError, match=match):
            Step(**kw)
    boom("falta spec\\['items'\\]", action="foreach", spec={"body": 1})
    boom("falta spec\\['body'\\]", action="foreach", spec={"items": "param:x"})
    boom("claves de 'spec' desconocidas", action="foreach", spec={"items": "x", "body": 1, "maximo": 3})
    boom("spec\\['max'\\]", action="foreach", spec={"items": "x", "body": 1, "max": 5000})
    boom("spec\\['max'\\]", action="foreach", spec={"items": "x", "body": 1, "max": 0})
    boom("sin nombre tras", action="foreach", spec={"items": "field:", "body": 1})
    boom("identificador", action="foreach", spec={"items": "x", "body": 1, "var": "a b"})
    boom("on_fail", action="foreach", spec={"items": "x", "body": 1}, on_fail="retry")
    boom("no admite 'submit'", action="foreach", spec={"items": "x", "body": 1}, submit=True)
    boom("necesita 'target'", action="popup")
    boom("timeout_ms", action="popup", target="a", spec={"timeout_ms": -5})
    boom("max_bytes", action="download", target="a", spec={"max_bytes": "mucho"})
    boom("accept", action="download", target="a", spec={"accept": "pdf"})
    boom("solo aplica a", action="click", target="a", spec={"x": 1})
    with pytest.raises(ValueError, match="acción de paso inválida"):
        Step(action="bucle")


def test_receta_valida_el_bloque_entre_pasos():
    r = Recipe("x").foreach("param:a", 5).goto(url="http://x/")
    with pytest.raises(ValueError, match="solo quedan 1 pasos"):
        r.validate()
    with pytest.raises(ValueError, match="solo quedan"):
        Recipe.from_dict(r.to_dict())                    # también al cargar el JSON
    anidada = Recipe("x").foreach("param:a", 3).foreach("param:b", 1).click("A").click("B")
    with pytest.raises(ValueError, match="anidado"):
        anidada.validate()
    con_submit = Recipe("x").foreach("param:a", 1).click("Enviar", submit=True)
    with pytest.raises(ValueError, match="submit no puede estar dentro de un foreach"):
        con_submit.validate()
    with pytest.raises(ValueError, match="login_steps"):
        Recipe("x", login_steps=[Step(action="close_popup")])


def test_runner_rechaza_una_receta_invalida_sin_abrir_navegador(tmp_path):
    r = Recipe("x").foreach("param:a", 5)
    res = _run(tmp_path, r, {})
    assert not res.ok and "receta inválida" in res.error


def test_receta_vieja_mismo_hash_y_mismo_json():
    r = Recipe("vieja", start_url="http://x/", params=["a"])
    r.goto().fill("Nombre", "{query}").click("Buscar", when="visible:#a", repeat={"until": "absent:#b", "max": 3})
    r.wait("load")
    r.add_field("estado", selector="#e")
    assert r.structural_hash() == HASH_RECETA_VIEJA
    assert all("spec" not in s for s in r.to_dict()["steps"])


def test_hash_cambia_con_las_acciones_nuevas_y_sus_parametros():
    def mk(**spec):
        return Recipe("h").foreach("param:ids", 1, **spec).click("A")
    a, b = mk(max=5), mk(max=6)
    assert a.structural_hash() != b.structural_hash()                          # cambiar el spec decertifica
    base_r = Recipe("h").click("A")
    assert base_r.structural_hash() != Recipe("h").popup("A").structural_hash()  # otra acción
    d1, d2 = Recipe("h").download("A"), Recipe("h").download("A", max_bytes=10)
    assert d1.structural_hash() != d2.structural_hash()
    assert Recipe.from_json(a.to_json()).structural_hash() == a.structural_hash()   # el JSON conserva el spec


# ---------------------------------------------------------------- foreach (Chromium real)
def test_foreach_tres_elementos_con_falla_en_el_segundo_y_on_fail_skip(base, tmp_path):
    r = _loop_recipe(base, on_fail="skip")
    res = _run(tmp_path, r, {"ids": ["1", "2", "3"]})
    assert res.ok, res.error
    filas = res.data["filas"]
    assert [f["index"] for f in filas] == [0, 1, 2] and [f["item"] for f in filas] == ["1", "2", "3"]
    assert filas[0]["data"] == {"titulo": "Item 1"} and filas[2]["data"] == {"titulo": "Item 3"}
    assert filas[1]["data"] == {} and "no se pudo resolver" in filas[1]["error"] and "error" not in filas[0]
    assert res.meta["foreach"][0] == {"total": 3, "ran": 3, "failed": 1, "truncated": False, "max": 50}


def test_foreach_sin_on_fail_aborta_y_conserva_lo_acumulado(base, tmp_path):
    r = _loop_recipe(base)
    res = _run(tmp_path, r, {"ids": ["1", "2", "3"]})
    assert not res.ok and "no se pudo resolver" in res.error
    filas = res.data["filas"]                                   # la vuelta 3 nunca corrió; la 2 queda con su error
    assert [f["index"] for f in filas] == [0, 1] and filas[0]["data"] == {"titulo": "Item 1"} and "error" in filas[1]


def test_foreach_tope_de_iteraciones(base, tmp_path):
    r = _loop_recipe(base, max=2)
    res = _run(tmp_path, r, {"ids": ["1", "3", "1", "3"]})
    assert res.ok, res.error
    assert len(res.data["filas"]) == 2
    assert res.meta["foreach"][0]["truncated"] is True and res.meta["foreach"][0]["total"] == 4


def test_foreach_lista_de_un_campo_ya_extraido_y_dict(base, tmp_path):
    r = Recipe("campo", start_url=base)
    r.goto()
    r.add_step("extract")
    r.foreach("field:ids", 2, var="n", collect="vistos")
    r.goto(url="{start_url}item/{n}")
    r.add_step("extract")
    r.fields = [Field("ids", selector=".lnk", many=True), Field("titulo", selector="#t")]
    res = _run(tmp_path, r)
    assert res.ok, res.error
    assert [v["item"] for v in res.data["vistos"]] == ["1", "2", "3"]
    assert [v["data"]["titulo"] for v in res.data["vistos"]] == ["Item 1", "Item 2", "Item 3"]
    # elementos dict: {item.id}; y las plantillas del bucle no se filtran a lo de después (vals restaurado)
    r2 = Recipe("dicts", start_url=base, params=["filas"])
    r2.foreach("param:filas", 2, collect="v")
    r2.goto(url="{start_url}item/{item.id}")
    r2.add_step("extract")
    r2.add_field("titulo", selector="#t")
    res2 = _run(tmp_path, r2, {"filas": [{"id": 1, "x": "a"}, {"id": 3, "x": "b"}]})
    assert res2.ok, res2.error
    assert [v["data"]["titulo"] for v in res2.data["v"]] == ["Item 1", "Item 3"]


def test_foreach_lista_ausente_o_vacia(base, tmp_path):
    r = _loop_recipe(base)
    r.params = []
    res = _run(tmp_path, r, {})
    assert not res.ok and "no existe o es None" in res.error
    res = _run(tmp_path, _loop_recipe(base), {"ids": []})              # lista vacía: 0 vueltas, resultado explícito
    assert res.ok and res.data["filas"] == [] and res.meta["foreach"][0]["ran"] == 0


def test_foreach_when_falso_salta_el_cuerpo_entero(base, tmp_path):
    r = _loop_recipe(base)
    r.steps[0].when = "visible:#no-existe"
    res = _run(tmp_path, r, {"ids": ["1"]})
    assert res.ok and "filas" not in (res.data or {})


# ---------------------------------------------------------------- popup (Chromium real)
def _popup_recipe(base, selector="#pop", **spec):
    r = Recipe("popup", start_url=base)
    r.goto()
    r.popup("Abrir", selector=selector, **spec)
    r.add_step("extract")
    r.close_popup()
    r.fields = [Field("ph", selector="#ph"), Field("home", selector="#home")]
    return r


def test_popup_los_pasos_corren_en_la_ventana_nueva_y_close_popup_vuelve(base, tmp_path):
    res = _run(tmp_path, _popup_recipe(base))
    assert res.ok, res.error
    assert res.data["ph"] == "Popup"           # el EXTRACT corrió en el popup
    assert res.data["home"] == "Inicio"        # la extracción final, de nuevo en la página original
    assert res.meta["popups"][0]["step"] == 1 and res.meta["popups"][0]["url"].endswith("/popup")


def test_popup_que_no_abre_falla_con_error_claro(base, tmp_path):
    res = _run(tmp_path, _popup_recipe(base, selector="#same", timeout_ms=1500))
    assert not res.ok
    assert "no se abrió ninguna pestaña o ventana nueva en 1500 ms" in res.error and "popup" in res.error


def test_popup_sin_cerrar_se_cierra_al_acabar_la_vuelta_del_bloque(base, tmp_path):
    r = Recipe("p", start_url=base, params=["ids"])
    r.goto()
    r.foreach("param:ids", 2, collect="v")
    r.popup("Abrir", selector="#pop")
    r.add_step("extract")
    r.fields = [Field("ph", selector="#ph")]
    res = _run(tmp_path, r, {"ids": ["a", "b"]})
    # si el popup de la vuelta 1 siguiera activo, el clic de la vuelta 2 buscaría «#pop» dentro del popup y fallaría
    assert res.ok, res.error
    assert [v["data"]["ph"] for v in res.data["v"]] == ["Popup", "Popup"]


def test_close_popup_sin_popup_falla(base, tmp_path):
    r = Recipe("c", start_url=base).goto().close_popup()
    res = _run(tmp_path, r)
    assert not res.ok and "no hay ningún popup abierto" in res.error


def test_popup_y_download_bloqueados_en_solo_lectura(base, tmp_path):
    res = _run(tmp_path, _popup_recipe(base), allow_mutation=False)
    assert not res.ok and "read-only" in res.error


# ---------------------------------------------------------------- download (Chromium real)
def _dl_recipe(base, selector="#dl", **spec):
    return Recipe("dl", start_url=base).goto().download("Bajar", selector=selector, **spec)


def test_download_guarda_el_archivo_con_sha256_y_lo_reporta(base, tmp_path):
    res = _run(tmp_path, _dl_recipe(base))
    assert res.ok, res.error
    assert len(res.downloads) == 1
    d = res.downloads[0]
    p = Path(d["path"])
    assert p.exists() and p.parent == tmp_path / "ev" / "downloads"
    assert d["size"] == 8 and d["suggested_filename"] == "reporte.csv"
    assert d["sha256"] == hashlib.sha256(p.read_bytes()).hexdigest() == hashlib.sha256(b"a,b\n1,2\n").hexdigest()


def test_download_en_carpeta_indicada_relativa_o_por_parametro(base, tmp_path):
    res = _run(tmp_path, _dl_recipe(base, dir="mis/archivos"))
    assert res.ok and Path(res.downloads[0]["path"]).parent == tmp_path / "ev" / "mis" / "archivos"
    r = _dl_recipe(base, dir="{destino}")
    r.params = ["destino"]
    res = _run(tmp_path, r, {"destino": str(tmp_path / "afuera")})
    assert res.ok and Path(res.downloads[0]["path"]).parent == tmp_path / "afuera"
    # una ruta absoluta o con '..' ESCRITA en la receta no se acepta
    for malo in (str(tmp_path / "x"), "../fuera"):
        res = _run(tmp_path, _dl_recipe(base, dir=malo))
        assert not res.ok and "RELATIVO" in res.error and res.downloads == []


def test_download_que_supera_el_tope_falla_y_no_deja_archivo(base, tmp_path):
    res = _run(tmp_path, _dl_recipe(base, selector="#big", max_bytes=1000))
    assert not res.ok and "supera el tope de 1000 bytes" in res.error
    assert res.downloads == []
    assert not list((tmp_path / "ev" / "downloads").glob("*"))      # ni el archivo ni el temporal


def test_download_que_no_llega_nunca_es_exito(base, tmp_path):
    res = _run(tmp_path, _dl_recipe(base, selector="#nodl", timeout_ms=1500))
    assert not res.ok and "no hay archivo" in res.error and res.downloads == []


def test_download_optional_fallido_no_inventa_resultado(base, tmp_path):
    r = Recipe("dl", start_url=base).goto().download("Bajar", selector="#nodl", timeout_ms=1500, optional=True)
    res = _run(tmp_path, r)
    assert res.downloads == [] and "downloads" not in res.meta       # abstención: nada que reportar


# ---------------------------------------------------------------- reporte de curaciones (Chromium real)
def test_healings_siempre_presente_y_vacio_si_nada_se_curo(base, tmp_path):
    res = _run(tmp_path, Recipe("s", start_url=base).goto().click("Guardar", selector="#guardar_nuevo"))
    assert res.ok and res.meta["healings"] == [] and res.downloads == []


def test_healings_registra_viejo_nuevo_y_fuente(base, tmp_path):
    r = Recipe("s", start_url=base).goto().click("Guardar", selector="#guardar_viejo")
    res = _run(tmp_path, r)
    assert res.ok, res.error
    (h,) = res.meta["healings"]
    assert h["step"] == 1 and h["old"] == "#guardar_viejo" and h["new"] == "#guardar_nuevo"
    assert h["source"] == "semantic" and h["target"] == "Guardar" and "score" in h and "margin" in h
    # el selector curado queda cacheado: la corrida siguiente ya no cura nada
    res2 = _run(tmp_path, res.updated_recipe)
    assert res2.ok and res2.meta["healings"] == []


# ---------------------------------------------------------------- huella: puntaje y margen en el reporte
def test_healings_huella_trae_puntaje_y_margen():
    from playwright.sync_api import sync_playwright
    from tests.test_structfp import BASE, MUTADA
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        rr = RecipeRunner(types.SimpleNamespace(model=None, config=Config(heal_fingerprint=True)))
        r = Recipe("t").fill("Número de documento", "{v}")
        for html in (BASE, MUTADA):
            pg.set_content(html)
            meta = {"selector_sources": {}}
            rr._act(pg, r, 0, r.steps[0], {"v": "x"}, meta)
        br.close()
    (h,) = meta["healings"]
    assert h["source"] == "fingerprint" and h["old"] == "#ced" and h["new"] == "#x1"
    assert 0.5 < h["score"] <= 1.0 and h["margin"] > 0


def test_download_dir_con_elementos_de_la_pagina_no_elige_ruta_absoluta(tmp_path):
    """Un foreach sobre un CAMPO extraído deja ``{item}`` escrito por la PÁGINA: como 'dir' sigue la regla de ruta
    relativa de la receta (ni absoluta ni con '..'). Un ``{destino}`` del llamador, o un ``{item}`` de una lista que pasó
    el llamador, sí puede ser absoluto."""
    rr = RecipeRunner(types.SimpleNamespace(config=types.SimpleNamespace(evidence_dir=str(tmp_path / "ev"))))
    afuera = str(tmp_path / "afuera")
    assert rr._download_dir("{item}", {"item": afuera}) == Path(afuera)            # foreach sobre un param
    for valor in (afuera, "../fuera"):
        with pytest.raises(Exception, match="RELATIVO"):
            rr._download_dir("{item}", {"item": valor}, page_var="item")
        with pytest.raises(Exception, match="RELATIVO"):
            rr._download_dir("{item.carpeta}", {"item.carpeta": valor}, page_var="item")
    assert rr._download_dir("{item}", {"item": "sub"}, page_var="item") == tmp_path / "ev" / "sub"
    assert rr._download_dir("{destino}", {"destino": afuera}, page_var="item") == Path(afuera)
