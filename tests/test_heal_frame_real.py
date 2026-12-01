"""``Config.heal_frame``: curar el ``frame`` de un paso o campo cuando el propio ``<iframe>`` cambia de id (Chromium real,
servidores locales en 127.0.0.1 con puerto libre, datos sintéticos).

El sitio v1 tiene un ``<iframe id="marco">``; en v2 el id cambia (o aparecen otros iframes). Se mide que: el paso y el
campo se curan y actúan DENTRO del iframe correcto; con iframes parecidos se abstiene o elige por la huella (nunca el
equivocado); un iframe de otro origen nunca es candidato; anidado funciona por nivel; con el flag apagado todo es igual
que antes; y la huella no guarda la query de ``src``.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos import Talos, learned
from talos.config import Config, Headless
from talos.recipe import Field, Recipe

MARCO = """<body><h2>Resultado</h2><form onsubmit="return false"><input id="doc" name="documento"></form>
<button id="go" onclick="document.getElementById('est').textContent='DOC:'+document.getElementById('doc').value">Consultar</button>
<table><tr><th>Estado</th><td class="estado" id="est">VIGENTE</td></tr></table></body>"""
ANUNCIO = """<body><h2>Publicidad</h2><table><tr><th>Estado</th><td class="estado">OTRO</td></tr></table></body>"""
NIVEL2 = """<body><h3>Interior</h3><iframe id="interior" title="Resultados" src="/marco?token=SECRETO123"></iframe></body>"""


def outer(*frames: str) -> str:
    return "<body><h1>Consulta</h1>" + "".join(frames) + "</body>"


def iframe(id_: str, title: str = "Resultados", src: str = "/marco?token=SECRETO123") -> str:
    return f'<iframe id="{id_}" title="{title}" src="{src}"></iframe>'


def _servidor(paginas: dict):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            ruta = self.path.split("?")[0]
            cuerpo = paginas.get(ruta, "<body>no</body>").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def sitio():
    """``sitio['paginas']`` (mutable) lo sirve el origen A; ``sitio['ajeno']`` es otro origen (otro puerto)."""
    paginas = {"/": outer(iframe("marco")), "/marco": MARCO, "/anuncio": ANUNCIO, "/nivel2": NIVEL2}
    ajeno = {"/marco": MARCO}
    a, b = _servidor(paginas), _servidor(ajeno)
    yield {"paginas": paginas, "url": f"http://127.0.0.1:{a.server_address[1]}/",
           "ajeno_url": f"http://127.0.0.1:{b.server_address[1]}/marco"}
    for s in (a, b):
        s.shutdown()
        s.server_close()


def _cfg(tmp_path, **kw):
    return Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", headless=Headless.NEW,
                  min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=8000, **kw)


def _receta(url, frame="#marco", campo=True, pasos=True):
    r = Recipe("consulta", start_url=url, identity="cuenta_a").goto(url)
    if pasos:
        r.fill("Documento", "1234", selector="#doc", frame=frame)
        r.click("Consultar", selector="#go", frame=frame)
    if campo:
        r.fields.append(Field("estado", selector=".estado", frame=frame))
    return r


def _curaciones(res):
    return [h for h in res.meta.get("healings", []) if h.get("source") == "frame"]


# ---------------------------------------------------------------- huella
def test_la_huella_del_iframe_no_guarda_la_query_ni_valores(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r1 = t.run_recipe(_receta(sitio["url"]), query="1")
    assert r1.ok and r1.data["estado"] == "DOC:1234", (r1.error, r1.data)
    fp = r1.updated_recipe.steps[1].frame_fp
    assert fp and fp[0]["src"] == "/marco" and fp[0]["title"] == "Resultados" and fp[0]["head"] == "Consulta"
    blob = json.dumps(r1.updated_recipe.to_dict())
    assert "SECRETO123" not in blob and "token" not in blob and "1234" not in json.dumps(fp)
    assert r1.updated_recipe.fields[0].frame_fp == fp
    # la receta original del llamador sigue intacta
    assert "frame_fp" not in json.dumps(_receta(sitio["url"]).to_dict())


# ---------------------------------------------------------------- curar: paso y campo
def test_el_iframe_cambia_de_id_y_paso_y_campo_se_curan(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    receta = _receta(sitio["url"])
    r1 = t.run_recipe(receta, query="1")
    assert r1.ok and not _curaciones(r1)                         # el declarado sirve: ninguna curación
    hash0 = receta.structural_hash()
    sitio["paginas"]["/"] = outer(iframe("renombrado"))
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.ok and r2.data["estado"] == "DOC:1234", (r2.error, r2.data)        # el clic actuó DENTRO del iframe curado
    cur = _curaciones(r2)
    assert {h["step"] for h in cur if "step" in h} == {1, 2}
    assert all(h["old"] == "#marco" and h["new"] == "#renombrado" and h["via"] == "fingerprint" for h in cur)
    assert any("field" in h for h in cur) and any("step" in h for h in cur)
    u = r2.updated_recipe
    assert u.steps[1].frame == "#marco" and u.steps[1].frame_healed == "#renombrado" and u.steps[1].frame_origin == "healed"
    assert u.fields[0].frame == "#marco" and u.fields[0].frame_healed == "#renombrado"
    assert u.structural_hash() == hash0 == receta.structural_hash()               # lo curado no entra al hash
    # tercera corrida: lo curado sirve desde la caché, sin curar de nuevo
    r3 = t.run_recipe(u, query="1")
    assert r3.ok and r3.data["estado"] == "DOC:1234" and not _curaciones(r3)


def test_si_el_iframe_curado_deja_de_servir_se_vuelve_a_curar(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r1 = t.run_recipe(_receta(sitio["url"]), query="1")
    sitio["paginas"]["/"] = outer(iframe("renombrado"))
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.ok and r2.updated_recipe.fields[0].frame_healed == "#renombrado"
    sitio["paginas"]["/"] = outer(iframe("otro-nombre"))
    r3 = t.run_recipe(r2.updated_recipe, query="1")
    assert r3.ok and r3.data["estado"] == "DOC:1234", (r3.error, r3.data)
    assert r3.updated_recipe.fields[0].frame_healed == "#otro-nombre"
    assert {h["old"] for h in _curaciones(r3)} == {"#marco"}
    sitio["paginas"]["/"] = outer(iframe("marco"))               # el sitio vuelve atrás: sirve el declarado y se limpia
    r4 = t.run_recipe(r3.updated_recipe, query="1")
    assert r4.ok and r4.updated_recipe.fields[0].frame_healed is None and r4.updated_recipe.steps[1].frame_origin is None


def test_flag_apagado_es_identico_a_antes(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=False))            # apagado a mano (el defecto es True)
    r1 = t.run_recipe(_receta(sitio["url"]), query="1")
    assert r1.ok
    d = json.dumps(r1.updated_recipe.to_dict())
    assert "frame_fp" not in d and "frame_healed" not in d and '"frame_origin"' not in d
    sitio["paginas"]["/"] = outer(iframe("renombrado"))
    r2 = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")          # solo el campo: no se cura
    assert r2.data.get("estado") is None and r2.meta["field_rungs"]["estado"] == "marco_no_hallado"
    r3 = t.run_recipe(_receta(sitio["url"]), query="1")                       # con pasos: el paso falla como siempre
    assert not r3.ok and not _curaciones(r3)


# ---------------------------------------------------------------- abstenerse y elegir bien
def test_iframes_parecidos_sin_huella_se_abstiene_y_nunca_toma_el_equivocado(sitio, tmp_path):
    """Receta sin huella (nunca corrió en v1) y dos iframes del mismo origen donde el campo resuelve en ambos."""
    sitio["paginas"]["/"] = outer(iframe("a"), iframe("b"))
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")
    assert r.data.get("estado") is None and not _curaciones(r)
    # con un anuncio y el real: el campo resuelve en AMBOS (.estado) -> ambiguo, se abstiene (jamás «OTRO»)
    sitio["paginas"]["/"] = outer(iframe("p", "Publicidad", "/anuncio"), iframe("m2"))
    r = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")
    assert r.data.get("estado") is None and not _curaciones(r)
    # el paso sí tiene dónde apoyarse: #doc solo existe en el real -> lo elige la prueba de resolución
    r = t.run_recipe(_receta(sitio["url"], campo=False), query="1")
    assert r.ok, r.error
    assert [h["via"] for h in _curaciones(r)] == ["probe", "probe"] and {h["new"] for h in _curaciones(r)} == {"#m2"}


def test_dos_iframes_gemelos_con_huella_se_abstiene(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r1 = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")
    assert r1.data["estado"] == "VIGENTE"
    sitio["paginas"]["/"] = outer(iframe("g1"), iframe("g2"))     # idénticos salvo el id: solo se distinguen por posición
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.data.get("estado") is None and not _curaciones(r2)


def test_con_huella_elige_el_iframe_correcto_entre_varios(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r1 = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")
    sitio["paginas"]["/"] = outer(iframe("p", "Publicidad", "/anuncio"), iframe("m2"))      # el real queda segundo
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.data["estado"] == "VIGENTE", (r2.error, r2.data)                              # no «OTRO»
    assert [h["via"] for h in _curaciones(r2)] == ["fingerprint"]
    sitio["paginas"]["/"] = outer(iframe("m3"), iframe("p", "Publicidad", "/anuncio"))      # y primero
    r3 = t.run_recipe(r1.updated_recipe, query="1")
    assert r3.data["estado"] == "VIGENTE"


def test_el_unico_iframe_se_toma_aunque_no_haya_huella(sitio, tmp_path):
    sitio["paginas"]["/"] = outer(iframe("lo-que-sea", "Otro titulo", "/marco"))
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r = t.run_recipe(_receta(sitio["url"]), query="1")
    assert r.ok and r.data["estado"] == "DOC:1234", (r.error, r.data)
    assert {h["via"] for h in _curaciones(r)} == {"probe"}        # el selector del paso resuelve ahí: (b) gana a (c)


def test_un_iframe_de_otro_origen_nunca_se_toma(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r1 = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")
    # el único iframe ahora es de otro origen, con el mismo contenido y título
    sitio["paginas"]["/"] = outer(iframe("ajeno", "Resultados", sitio["ajeno_url"]))
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.data.get("estado") is None and not _curaciones(r2)
    r3 = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")                      # tampoco sin huella
    assert r3.data.get("estado") is None and not _curaciones(r3)
    # junto a uno del mismo origen: solo cuenta el del mismo origen
    sitio["paginas"]["/"] = outer(iframe("ajeno", "Resultados", sitio["ajeno_url"]), iframe("propio", "Otro", "/marco"))
    r4 = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")
    assert r4.data["estado"] == "VIGENTE" and {h["new"] for h in _curaciones(r4)} == {"#propio"}


# ---------------------------------------------------------------- anidado
def test_iframes_anidados_se_curan_por_nivel(sitio, tmp_path):
    sitio["paginas"]["/"] = outer(iframe("exterior", "Contenedor", "/nivel2"))
    frame = ["#exterior", "#interior"]
    t = Talos(config=_cfg(tmp_path, heal_frame=True))
    r1 = t.run_recipe(_receta(sitio["url"], frame=frame), query="1")
    assert r1.ok and r1.data["estado"] == "DOC:1234", (r1.error, r1.data)
    assert len(r1.updated_recipe.fields[0].frame_fp) == 2
    sitio["paginas"]["/nivel2"] = NIVEL2.replace('id="interior"', 'id="interno"')            # cambia SOLO el de dentro
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.ok and r2.data["estado"] == "DOC:1234", (r2.error, r2.data)
    assert r2.updated_recipe.fields[0].frame_healed == ["#exterior", "#interno"]
    assert {h["level"] for h in _curaciones(r2)} == {1}
    sitio["paginas"]["/"] = outer(iframe("externo", "Contenedor", "/nivel2"))                 # y ahora también el de fuera
    r3 = t.run_recipe(r2.updated_recipe, query="1")
    assert r3.ok and r3.data["estado"] == "DOC:1234", (r3.error, r3.data)
    assert r3.updated_recipe.fields[0].frame_healed == ["#externo", "#interno"]


# ---------------------------------------------------------------- estado aprendido
def test_lo_curado_se_guarda_en_el_almacen_y_se_superpone(sitio, tmp_path):
    cfg = _cfg(tmp_path, heal_frame=True, learned_state="identity")
    r1 = Talos(config=cfg).run_recipe(_receta(sitio["url"]), query="1")
    assert r1.ok
    sitio["paginas"]["/"] = outer(iframe("renombrado"))
    r2 = Talos(config=cfg).run_recipe(_receta(sitio["url"]), query="1")                      # receta nueva del archivo
    assert r2.ok and r2.data["estado"] == "DOC:1234" and _curaciones(r2), (r2.error, r2.data)
    texto = next(learned.store_dir(cfg, "cuenta_a").glob("*.json")).read_text(encoding="utf-8")
    assert "frame_healed" in texto and "#renombrado" in texto and "SECRETO123" not in texto
    r3 = Talos(config=cfg).run_recipe(_receta(sitio["url"]), query="1")                      # otra receta nueva: ya viene curada
    assert r3.ok and r3.data["estado"] == "DOC:1234" and not _curaciones(r3)


def test_heal_frame_respeta_heal_fingerprint_text_none(sitio, tmp_path):
    t = Talos(config=_cfg(tmp_path, heal_frame=True, heal_fingerprint_text="none"))
    r1 = t.run_recipe(_receta(sitio["url"], pasos=False), query="1")
    fp = r1.updated_recipe.fields[0].frame_fp[0]
    assert "title" not in fp and "head" not in fp and fp["src"] == "/marco" and fp["notitle"] and fp["nohead"]
    sitio["paginas"]["/"] = outer(iframe("p", "Publicidad", "/anuncio"), iframe("m2"))
    r2 = t.run_recipe(r1.updated_recipe, query="1")
    assert r2.data["estado"] == "VIGENTE"                          # la ruta de src basta para distinguirlos
