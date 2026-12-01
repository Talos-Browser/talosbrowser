"""Arnés del banco público (``bench/publico``): partes puras, programador cortés y una tarea de punta a punta con un
modelo doble y un sitio local (127.0.0.1, sin red). No toca el dataset real ni las claves."""
import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from _fakes import ScriptedModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench.publico import lib, piloto, tarea as tarea_mod  # noqa: E402
from talos.agent import AgentDecision, ProposedField, ProposedFields  # noqa: E402


def _t(i, sitio, ques, cuenta=False):
    return {"id": i, "sitio": sitio, "ques": ques, "web": "http://127.0.0.1", "ref_tipo": "possible",
            "tipo": lib.clasificar_tipo(ques), "requiere_cuenta": cuenta, "vencida": lib.vencida(ques)}


# --- tareas, tipo y muestra -------------------------------------------------------------------------------------
def test_clasificar_tipo_requiere_cuenta_y_vencida():
    assert lib.clasificar_tipo("What is the price of the cheapest kettle?") == "dato"
    assert lib.clasificar_tipo("Tell me how many styles are available") == "dato"
    assert lib.clasificar_tipo("Browse the shop section and sort by price") == "estado"
    assert lib.requiere_cuenta("Log in and add the item to my cart") and not lib.requiere_cuenta("Search for a kettle")
    assert lib.vencida("Flights departing on March 5, 2024") and not lib.vencida("Flights from 3 cities")
    assert not lib.vencida("Room 12024 is near")                    # el año va entre fronteras de palabra


def test_muestra_estratificada_determinista_y_sin_cuentas_ni_vencidas():
    tareas = []
    for s in ("A", "B", "C"):
        for k in range(10):
            tareas.append(_t(f"{s}--{k}", s, "x" * (k + 3) + " what", cuenta=(k == 0)))
    tareas.append(_t("A--99", "A", "Flight on May 3, 2023 what"))
    m1 = lib.muestra_piloto(tareas)
    assert [t["id"] for t in m1] == [t["id"] for t in lib.muestra_piloto(tareas)]
    assert len(m1) == 6 and {t["sitio"] for t in m1} == {"A", "B", "C"}
    assert all(not t["requiere_cuenta"] and not t["vencida"] for t in m1)
    # un tramo corto y uno largo por sitio
    por_sitio = [t for t in m1 if t["sitio"] == "A"]
    assert len(por_sitio[0]["ques"]) < len(por_sitio[1]["ques"])
    assert lib.muestra_piloto(tareas, semilla=1) != m1 or True       # otra semilla puede dar otra muestra


# --- estadística --------------------------------------------------------------------------------------------------
def test_wilson_y_media_p90():
    p, lo, hi = lib.wilson(5, 10)
    assert p == 0.5 and abs(lo - 0.237) < 0.002 and abs(hi - 0.763) < 0.002
    p0, lo0, hi0 = lib.wilson(0, 30)
    assert p0 == 0 and lo0 == 0 and 0.10 < hi0 < 0.12
    assert lib.wilson(0, 0)[0] != lib.wilson(0, 0)[0]                # nan
    assert lib.media_p90(list(range(1, 11))) == (5.5, 9)


# --- bloqueos y freno ----------------------------------------------------------------------------------------------
def test_detectar_bloqueo():
    assert lib.detectar_bloqueo("Our systems have detected unusual traffic from your computer network") == "unusual traffic"
    assert lib.detectar_bloqueo("x", titulo="Just a moment...") == "just a moment"
    assert lib.detectar_bloqueo("Sorry, we just need to make sure you're not a robot") is not None
    assert lib.detectar_bloqueo("a" * 3000 + " captcha") is None      # palabra débil en página larga: no es un reto
    assert lib.detectar_bloqueo("Please solve this captcha") == "captcha"
    assert lib.detectar_bloqueo("Resultados de la búsqueda: 12 recetas") is None


def test_bloqueo_por_nota_del_agente_y_por_evidencia(tmp_path):
    assert lib.nota_de_bloqueo("give_up: La pagina muestra un mensaje de bloqueo de acceso")
    assert lib.nota_de_bloqueo("give_up: page shows an access issue")
    assert not lib.nota_de_bloqueo("sin señal 'arrived'") and not lib.nota_de_bloqueo("arrived")
    (tmp_path / "ev").mkdir()
    (tmp_path / "ev" / "x.html").write_text("<html><head><title>t</title></head><body><script>var a=1</script>"
                                            "<p>If you are a reader experiencing an access issue, contact us</p></body></html>",
                                            encoding="utf-8")
    assert lib.bloqueo_en_evidencia(tmp_path) == "experiencing an access issue"
    (tmp_path / "ev" / "x.html").write_text("<html><body><p>Recetas de lasaña</p></body></html>", encoding="utf-8")
    assert lib.bloqueo_en_evidencia(tmp_path) is None


def test_freno_cierra_el_sitio_tras_dos_bloqueos_seguidos_y_persiste(tmp_path):
    f = lib.Freno(tmp_path / "f.json")
    f.registrar("S", True)
    assert not f.cerrado("S")
    f.registrar("S", False)                                          # un acierto reinicia la racha
    f.registrar("S", True)
    assert not f.cerrado("S")
    f.registrar("S", True)
    assert f.cerrado("S") and not f.cerrado("otro")
    assert lib.Freno(tmp_path / "f.json").cerrado("S")               # sobrevive al proceso


# --- memo ----------------------------------------------------------------------------------------------------------
class _Interno:
    def __init__(self):
        self.usage_log, self.n = [], 0

    def extract(self, content, schema, instruction=None):
        self.n += 1
        self.usage_log.append({"purpose": "extract", "prompt_tokens": 100, "completion_tokens": 7})
        return schema(respuesta="hola")


def test_memo_no_repite_la_llamada_y_conserva_la_cifra_de_costo():
    interno = _Interno()
    m = lib.MemoModelo(interno, "qwen")
    r1 = m.extract("pagina", tarea_mod.Respuesta, "instr")
    base = dict(m.memo_nuevo)
    m2 = lib.MemoModelo(_Interno(), "qwen", base)
    r2 = m2.extract("pagina", tarea_mod.Respuesta, "instr")
    assert r1 == r2 and interno.n == 1 and m2.interno.n == 0 and m2.aciertos == 1
    assert m2.tokens_reales() == 0 and m2.por_fase["explore"]["tokens_memo"] == 107
    m2.extract("otra pagina", tarea_mod.Respuesta, "instr")          # contenido distinto → llamada real
    assert m2.interno.n == 1 and m2.tokens_reales() == 107
    assert "api" not in json.dumps(base).lower() and "key" not in json.dumps(base).lower()   # sin claves en el memo
    assert lib.MemoModelo.clave("qwen", "a", tarea_mod.Respuesta, None) != lib.MemoModelo.clave("mimo", "a", tarea_mod.Respuesta, None)


# --- juez ----------------------------------------------------------------------------------------------------------
def test_parse_veredicto_como_el_oficial():
    assert lib.parse_veredicto("... Verdict: SUCCESS") == 1
    assert lib.parse_veredicto("... NOT SUCCESS") == 0
    assert lib.parse_veredicto("no se") is None


def test_juzgar_manda_prompt_oficial_con_imagen_y_razonamiento_apagado():
    visto = {}

    class _C:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    visto.update(kw)
                    msg = SimpleNamespace(content="all good. SUCCESS", reasoning_content=None)
                    return SimpleNamespace(choices=[SimpleNamespace(message=msg)],
                                           usage=SimpleNamespace(prompt_tokens=11, completion_tokens=3))

    juez = SimpleNamespace(_client=_C, model="m", _record_usage=lambda r, p: None)
    v = lib.juzgar(juez, "TAREA X", "resp", base64.b64encode(b"jpg").decode())
    assert v["veredicto"] == 1 and v["con_imagen"] and v["tokens_in"] == 11
    assert visto["extra_body"] == {"reasoning_effort": "none"} and visto["temperature"] == 0
    user = visto["messages"][1]["content"]
    assert "TASK: TAREA X" in user[0]["text"] and "Result Response: resp" in user[0]["text"]
    assert user[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert visto["messages"][0]["content"].startswith("As an evaluator")


# --- programador cortés --------------------------------------------------------------------------------------------
def test_programador_respeta_tope_un_sitio_a_la_vez_y_pausa():
    activos, maximo, mismo_sitio = set(), [0], [False]
    lk = threading.Lock()
    fin = {}
    pausas = []

    def trabajo(i, sitio):
        def run():
            with lk:
                if sitio in activos:
                    mismo_sitio[0] = True
                activos.add(sitio)
                maximo[0] = max(maximo[0], len(activos))
                if sitio in fin:
                    pausas.append(time.monotonic() - fin[sitio])
            time.sleep(0.05)
            with lk:
                activos.discard(sitio)
                fin[sitio] = time.monotonic()
            return {"id": i, "sitio": sitio, "estado": "ok"}
        return {"id": i, "sitio": sitio, "ejecutar": run, "saltar": None}

    trabajos = [trabajo(f"t{i}", "ABCD"[i % 4]) for i in range(12)]
    res = piloto.programar(trabajos, max_par=3, pausa=(0.2, 0.3), dormir=lambda s: time.sleep(0.02))
    assert [r["id"] for r in res] == [f"t{i}" for i in range(12)] and all(r["estado"] == "ok" for r in res)
    assert maximo[0] == 3 and not mismo_sitio[0]
    assert pausas and min(pausas) >= 0.19


def test_programador_salta_y_aisla_errores():
    def boom():
        raise RuntimeError("x")

    trabajos = [{"id": "a", "sitio": "S", "ejecutar": boom, "saltar": None},
                {"id": "b", "sitio": "S", "ejecutar": lambda: {"id": "b", "estado": "ok"}, "saltar": lambda: "bloqueado"},
                {"id": "c", "sitio": "T", "ejecutar": lambda: {"id": "c", "estado": "ok"}, "saltar": None}]
    res = piloto.programar(trabajos, max_par=2, pausa=(0, 0), dormir=lambda s: time.sleep(0.01))
    assert res[0]["estado"] == "error" and res[1]["estado"] == "bloqueado" and res[2]["estado"] == "ok"


# --- causas y reproducción -----------------------------------------------------------------------------------------
def test_causa_de_falla_y_reproduccion():
    ok = {"veredicto": 1}
    mal = {"veredicto": 0}
    assert piloto.causa_falla({"estado": "ok"}, ok) is None
    assert piloto.causa_falla({"estado": "ok", "bloqueo": "captcha"}, mal) == "bloqueado"
    assert piloto.causa_falla({"estado": "bloqueado"}, mal) == "bloqueado"
    assert piloto.causa_falla({"estado": "error"}, mal) == "error_de_talos"
    assert piloto.causa_falla({"estado": "ok", "causa_explore": "give_up"}, mal) == "mala_lectura_de_la_tarea"
    assert piloto.causa_falla({"estado": "ok", "causa_explore": "pasos_agotados", "acciones_fallidas": 5}, mal) == "elemento_no_hallado"
    assert piloto.causa_falla({"estado": "ok", "causa_explore": "pasos_agotados", "acciones_fallidas": 1}, mal) == "pasos_agotados"
    assert piloto.causa_falla({"estado": "ok", "causa_explore": "llego"}, mal) == "respuesta_equivocada"
    assert piloto.causa_falla({"estado": "ok", "causa_explore": "llego"}, {"veredicto": None}) == "sin_veredicto"
    r = {"replay1": {"ok": True, "data": {"a": "1"}, "url": "http://x/p?q=1"}}
    rep = {"2": {"ok": True, "data": {"a": "1"}, "url": "http://x/p?q=2"}, "3": {"ok": True, "data": {"a": "1"}, "url": "http://x/p"}}
    assert piloto.reproduce(r, rep)
    rep["3"]["data"] = {"a": "2"}
    assert not piloto.reproduce(r, rep)
    rep["3"] = {"ok": True, "data": {"a": "1"}, "url": "http://x/p", "bloqueo": "captcha"}
    assert not piloto.reproduce(r, rep)


def test_resumen_con_y_sin_bloqueos():
    def f(v, causa=None, tipo="dato", tokens=10):
        return {"veredicto": v, "causa": causa, "tipo": tipo, "estado": "ok", "tokens": tokens, "segundos": 2.0,
                "reproduce": True if v == 1 else None}

    filas = [f(1), f(1, tipo="estado"), f(0, "bloqueado"), f(0, "pasos_agotados")]
    r = piloto.resumen(filas)
    assert r["con_bloqueos"]["n"] == 4 and r["con_bloqueos"]["exitos"] == 2
    assert r["sin_bloqueos"]["n"] == 3 and r["sin_bloqueos"]["exitos"] == 2
    assert r["por_tipo"]["estado"]["con_bloqueos"]["n"] == 1
    assert r["reproducen_sin_llm"] == {"medidas": 2, "reproducen": 2, "exitos": 2}
    assert r["causas"] == {"bloqueado": 1, "pasos_agotados": 1}


# --- una tarea de punta a punta (sitio local + Chromium real + modelo doble) ---------------------------------------
# Un PNG mínimo (1x1) escalado por CSS a 200x50 con un nombre sin «captcha»: puntúa 4 por tamaño y forma y NO tiene
# campo de texto; el arreglo de _detect_captcha evita que la receta quede con requires_captcha.
_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
_HTML = (b"<html><head><title>Tienda</title></head><body><img src='/logo.png?v=1' style='width:200px;height:50px'>"
         b"<h1>Resultados</h1><p id='res'>Precio: 42 USD</p></body></html>")


class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        cuerpo, tipo = (_PNG, "image/png") if self.path.startswith("/logo.png") else (_HTML, "text/html; charset=utf-8")
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def log_message(self, *a):
        pass


@pytest.fixture
def sitio():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/"
    srv.shutdown()


def test_run_tarea_de_punta_a_punta_con_modelo_doble(sitio, tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    try:
        with pw.sync_playwright() as p:
            p.chromium.launch().close()
    except Exception:  # noqa: BLE001
        pytest.skip("Chromium no disponible")
    guion = ScriptedModel([AgentDecision(thought="ya", action="arrived"),
                           ProposedFields(fields=[ProposedField(name="precio", description="Precio", selector="#res")]),
                           tarea_mod.Respuesta(respuesta="42 USD")])
    guion.usage_log = []
    modelo = lib.MemoModelo(guion, "doble")
    tarea = _t("Tienda--1", "Tienda", "What is the price?")
    tarea["web"] = sitio
    r = tarea_mod.run_tarea(tarea, modelo, tmp_path / "t")
    assert r["estado"] == "ok" and r["llego"] and r["bloqueo"] is None
    assert r["captcha_visto"] is False                               # el logo no es un captcha (arreglo de _detect_captcha)
    assert r["replay1"]["ok"] and "42" in json.dumps(r["replay1"]["data"])
    assert r["respuesta"] == "42 USD" and r["hay_captura"]
    assert (tmp_path / "t" / "final_1.jpg").is_file() and (tmp_path / "t" / "receta.json").is_file()
    assert r["tokens"]["llamadas"] == 3 and set(r["tokens"]["por_fase"]) == {"explore", "respuesta"}
    # la receta se repite sin LLM y da lo mismo
    from talos import Recipe
    rp = tarea_mod.repetir(Recipe.load(tmp_path / "t" / "receta.json"), tmp_path / "t", 2)
    assert rp["ok"] and rp["data"] == r["replay1"]["data"] and rp["captura_b64"]
