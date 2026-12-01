"""BUG-1, BUG-2, BUG-3 y BUG-10a con Chromium REAL y un portal local en 127.0.0.1 (puerto libre).

El portal sintético tiene un captcha de texto (código nuevo por cada imagen servida), un formulario de RADICACIÓN
(escritura: cuenta los radicados y los envíos recibidos) y uno de CONSULTA (lectura: registra el documento que
llegó en cada envío). Los solvers son dobles: el oráculo lee el código vigente del servidor. Se omite sin Chromium.

Garantías que se miden:
- BUG-1: el motor de captcha NO pulsa el submit de una receta; el envío sale una sola vez, por el SubmitLedger, en
  todos los caminos (reintento, dry-run, captcha rechazado, resume tras un envío ambiguo, excepción a mitad).
- BUG-3: una receta de LECTURA con ``requires_captcha`` envía con su propio click y trae el dato.
- BUG-2: en la ruta Source, una recarga del captcha no hace que se envíe (ni se dé por buena) otra consulta.
- BUG-10a: un paso captcha explícito fallido con ``requires_captcha=False`` da ok False.
"""
import contextlib
import http.server
import random
import string
import threading
import urllib.parse

import pytest

from talos import RecipeRunner, Talos
from talos.config import Config, Headless
from talos.recipe import Field, Recipe, Step
from talos.sources.base import Source
from talos.submitledger import AMBIGUOUS, COMMITTED, NONE, SubmitLedger


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")

# PNG 1x1 válido; el <img> lo escala con width/height (el detector puntúa nombre/tamaño/forma, no el contenido).
_PNG = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                     "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")

_CAPTCHA = ("<img id='captchaImg' alt='codigo de seguridad' src='/captcha.png?t={t}' width='150' height='50'>"
            "<label for='captcha'>Codigo</label><input id='captcha' name='captcha' type='text' maxlength='6'>")


def _form_radicar(msg: str = "") -> str:
    return ("<html><body><form action='/radicar' method='get'>"
            "<label for='nombre'>Nombre</label><input id='nombre' name='nombre'>"
            + _CAPTCHA.format(t=random.random()) +
            "<button type='submit'>Radicar</button></form>" + msg + "</body></html>")


def _form_consulta(msg: str = "") -> str:
    return ("<html><body><form action='/captcha_check' method='get'>"
            "<label for='doc'>Numero de documento</label><input id='doc' name='doc' type='text' value=''>"
            + _CAPTCHA.format(t=random.random()) +
            "<button type='submit' id='enviar'>Consultar</button></form>" + msg + "</body></html>")


@contextlib.contextmanager
def _portal():
    # ``codes``: códigos emitidos y aún no usados (dos navegadores a la vez tienen cada uno el suyo); uno se consume
    # al enviarse. ``envios_radicar`` cuenta DESPACHOS (la medida de at-most-once), ``radicados`` los aceptados.
    st = {"code": "", "codes": set(), "radicados": 0, "envios_radicar": 0, "docs": [], "lock": threading.Lock()}

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body, ct="text/html; charset=utf-8"):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            code = (q.get("captcha") or [""])[0]
            with st["lock"]:
                if u.path == "/captcha.png":
                    st["code"] = "".join(random.choice(string.ascii_uppercase) for _ in range(5))
                    st["codes"].add(st["code"])
                    return self._send(_PNG, "image/png")
                if u.path == "/write_form":
                    return self._send(_form_radicar())
                if u.path == "/radicar":
                    st["envios_radicar"] += 1
                    if code and code in st["codes"]:
                        st["codes"].discard(code)
                        st["radicados"] += 1
                        return self._send(f"<html><body><div id='radicado'>Radicado No. {st['radicados']}</div>"
                                          "</body></html>")
                    return self._send(_form_radicar("<p id='err'>Codigo incorrecto</p>"))
                if u.path == "/captcha_form":
                    return self._send(_form_consulta())
                if u.path == "/captcha_check":
                    doc = (q.get("doc") or [""])[0]
                    st["docs"].append(doc)
                    if code and code in st["codes"]:
                        st["codes"].discard(code)
                        return self._send(f"<html><body><span id='estado'>VIGENTE</span><span id='rdoc'>{doc}</span>"
                                          "</body></html>")
                    return self._send(_form_consulta("<p id='err'>Codigo incorrecto</p>"))
            self.send_response(404)
            self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", st
    finally:
        srv.shutdown()
        srv.server_close()


class _Solver:
    """Doble de solver de texto. ``modo``: 'oraculo' (código vigente), 'malo', 'nada' (None) o 'revienta'."""

    def __init__(self, st, modo="oraculo"):
        self.st, self.modo, self.name, self.calls = st, modo, f"doble-{modo}", 0

    def handles(self, kind):
        return kind == "texto"

    def solve(self, image, kind):
        self.calls += 1
        if self.modo == "revienta":
            raise RuntimeError("solver caído (sintético)")
        return {"oraculo": self.st["code"], "malo": "ZZZZZ", "nada": None}[self.modo]


def _talos(tmp_path, solvers):
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                 min_delay_ms=0, max_delay_ms=0, learn_transport=False, nav_timeout_ms=8000)
    t = Talos(config=cfg, solvers=solvers)
    t.capture_evidence = False
    return t


def _receta_radicar(base, *, witness="visible:#radicado", timeout_ms=4000):
    return Recipe(name="radicacion", start_url=base + "/write_form", requires_captcha=True,
                  submit_gate={"expect_after": witness, "confirm_timeout_ms": timeout_ms},
                  steps=[Step(action="goto", url=base + "/write_form"),
                         Step(action="fill", target="Nombre", value="{query}"),
                         Step(action="click", target="Radicar", submit=True)],
                  fields=[Field(name="radicado", selector="#radicado", optional=True)])


def _estado(ledger_path, recipe, query):
    rr = RecipeRunner(Talos())
    return SubmitLedger(ledger_path).state(
        rr._idem_key(recipe, query, {"query": query, "start_url": recipe.start_url}))


# ---- BUG-1: at-most-once con captcha ------------------------------------------------------------------------------
def test_bug1_escritura_con_captcha_radica_una_sola_vez(tmp_path):
    with _portal() as (base, st):
        t = _talos(tmp_path, [_Solver(st)])
        rec = _receta_radicar(base)
        led = str(tmp_path / "ledger.jsonl")
        r1 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led)
        assert r1.ok, r1.error
        assert r1.meta["submit_outcome"] == "committed"
        assert r1.meta["captcha"]["solved"] is True
        assert (st["radicados"], st["envios_radicar"]) == (1, 1)
        # Reintento con el mismo ledger: ya enviado → el motor NO pulsa nada (antes radicaba 1 → 2).
        r2 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led)
        assert r2.meta["submit_outcome"] == "already_done"
        assert r2.meta["captcha"]["unused"] is True
        assert (st["radicados"], st["envios_radicar"]) == (1, 1)
        assert _estado(led, r1.updated_recipe, "Persona Sintetica") == COMMITTED


def test_bug1_sin_testigo_ambiguo_y_el_reintento_no_reenvia(tmp_path):
    # La reproducción de la auditoría: sin testigo de confirmación el envío queda AMBIGUO; el reintento NO reenvía.
    with _portal() as (base, st):
        t = _talos(tmp_path, [_Solver(st)])
        rec = _receta_radicar(base)
        rec.submit_gate = None
        led = str(tmp_path / "ledger.jsonl")
        r1 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led)
        assert r1.ambiguous and not r1.ok
        assert (st["radicados"], st["envios_radicar"]) == (1, 1)
        r2 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led)
        assert r2.ambiguous and not r2.ok
        assert (st["radicados"], st["envios_radicar"]) == (1, 1)     # antes: radicados 2


def test_bug1_dry_run_con_captcha_no_envia(tmp_path):
    with _portal() as (base, st):
        t = _talos(tmp_path, [_Solver(st)])
        r = RecipeRunner(t).run(_receta_radicar(base), query="Persona Sintetica", dry_run=True)
        assert r.meta["submit_outcome"] == "staged"
        assert st["envios_radicar"] == 0                              # antes: el motor enviaba en el dry-run


def test_bug1_captcha_rechazado_un_solo_envio_y_sin_reintento(tmp_path):
    with _portal() as (base, st):
        t = _talos(tmp_path, [_Solver(st, "malo")])
        rec = _receta_radicar(base, timeout_ms=1500)
        led = str(tmp_path / "ledger.jsonl")
        r1 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led)
        assert r1.ambiguous and not r1.ok                             # despachado sin confirmar: honesto
        assert r1.meta["captcha"]["solved"] is False
        assert r1.meta["captcha"]["reason"] == "rechazado"
        r2 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led)
        assert not r2.ok
        assert (st["radicados"], st["envios_radicar"]) == (0, 1)     # un solo envío en total


def test_bug1_resume_tras_envio_ambiguo_no_reenvia(tmp_path):
    with _portal() as (base, st):
        t = _talos(tmp_path, [_Solver(st)])
        rec = _receta_radicar(base, witness="visible:#nunca-aparece", timeout_ms=800)
        led, ck = str(tmp_path / "ledger.jsonl"), str(tmp_path / "ck.json")
        r1 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led, checkpoint_path=ck)
        assert r1.ambiguous
        assert st["envios_radicar"] == 1
        r2 = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led, checkpoint_path=ck, resume=True)
        assert not r2.ok
        assert (st["radicados"], st["envios_radicar"]) == (1, 1)     # el resume re-llena y re-resuelve, no envía
        assert _estado(led, r1.updated_recipe, "Persona Sintetica") == AMBIGUOUS


def test_bug1_excepcion_en_el_captcha_no_despacha_y_el_reintento_envia_una_vez(tmp_path):
    with _portal() as (base, st):
        rec = _receta_radicar(base)
        led = str(tmp_path / "ledger.jsonl")
        r1 = RecipeRunner(_talos(tmp_path, [_Solver(st, "revienta")])).run(rec, query="Persona Sintetica",
                                                                          submit_ledger=led)
        assert not r1.ok and not r1.ambiguous
        assert st["envios_radicar"] == 0
        assert _estado(led, r1.updated_recipe, "Persona Sintetica") == NONE    # el ledger no quedó reclamado
        r2 = RecipeRunner(_talos(tmp_path, [_Solver(st)])).run(rec, query="Persona Sintetica", submit_ledger=led)
        assert r2.ok, r2.error
        assert (st["radicados"], st["envios_radicar"]) == (1, 1)


def test_bug1_dos_escritores_a_la_vez_un_solo_despacho(tmp_path):
    # Carrera: dos procesos (aquí hilos, cada uno con su Chromium y su perfil) radican la MISMA business-key con el
    # mismo ledger. La barrera en el solver los alinea justo antes de enviar. Solo el que gana el claim del ledger
    # pulsa; antes, el motor de cada uno pulsaba por su cuenta (2 despachos).
    with _portal() as (base, st):
        barrera = threading.Barrier(2, timeout=60)

        class _Alineado(_Solver):
            def solve(self, image, kind):
                barrera.wait()
                return super().solve(image, kind)

        rec = _receta_radicar(base)
        led = str(tmp_path / "ledger.jsonl")
        res = {}

        def correr(n):
            t = _talos(tmp_path, [_Alineado(st)])
            res[n] = RecipeRunner(t).run(rec, query="Persona Sintetica", submit_ledger=led, identity=f"w{n}")

        hilos = [threading.Thread(target=correr, args=(n,)) for n in (1, 2)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(120)
        assert set(res) == {1, 2}
        assert (st["radicados"], st["envios_radicar"]) == (1, 1)
        # El perdedor queda 'already_done' (vio el commit) o AMBIGUO (vio el claim en vuelo): nunca reenvía.
        outcomes = sorted(r.meta.get("submit_outcome") for r in res.values())
        assert outcomes in (["already_done", "committed"], ["committed", "uncertain"]), outcomes


# ---- BUG-3: lectura con requires_captcha ---------------------------------------------------------------------------
def _receta_consulta(base):
    return Recipe(name="consulta", start_url=base + "/captcha_form", requires_captcha=True,
                  steps=[Step(action="goto", url=base + "/captcha_form"),
                         Step(action="fill", target="Numero de documento", value="{query}"),
                         Step(action="click", target="Consultar")],
                  fields=[Field(name="estado", selector="#estado", optional=False),
                          Field(name="rdoc", selector="#rdoc", optional=True)])


def test_bug3_lectura_con_captcha_envia_con_su_click_y_trae_el_dato(tmp_path):
    with _portal() as (base, st):
        r = RecipeRunner(_talos(tmp_path, [_Solver(st)])).run(_receta_consulta(base), query="555")
        assert r.ok, r.error                                          # antes: «no se pudo resolver 'Consultar'»
        assert r.data["estado"] == "VIGENTE" and r.data["rdoc"] == "555"
        assert r.meta["captcha"]["reason"] == "aceptado"
        assert st["docs"] == ["555"]                                  # un solo envío, con la consulta pedida


def test_bug3_lectura_con_captcha_rechazado_da_ok_false(tmp_path):
    with _portal() as (base, st):
        r = RecipeRunner(_talos(tmp_path, [_Solver(st, "malo")])).run(_receta_consulta(base), query="555")
        assert not r.ok
        assert r.meta["captcha"]["solved"] is False
        assert st["docs"] == ["555"]


# ---- BUG-2: ruta Source, la recarga no cambia la consulta ----------------------------------------------------------
def test_bug2_source_recarga_vuelve_a_llenar_la_consulta(tmp_path):
    with _portal() as (base, st):
        class _Fuente(Source):
            name = "cap"
            start_url = base + "/captcha_form"

            def navigate(self, page, query):
                page.goto(self.start_url)
                page.fill("#doc", query)

            def extract(self, page):
                el = page.query_selector("#rdoc")
                return {"rdoc": el.inner_text() if el else None}

        t = _talos(tmp_path, [_Solver(st, "nada"), _Solver(st)])     # el 1.º peldaño (OCR sin deps) da None
        t.register(_Fuente())
        r = t.run("cap", "123456")
        assert r.ok, r.error
        assert r.data["rdoc"] == "123456"                             # antes: ok True con rdoc "" (otra consulta)
        assert st["docs"] == ["123456"]                               # todo envío llevó la consulta pedida


# ---- BUG-10a: paso captcha explícito fallido ------------------------------------------------------------------------
def test_bug10a_captcha_explicito_fallido_sin_requires_captcha_da_ok_false(tmp_path):
    with _portal() as (base, st):
        rec = Recipe(name="cap_explicito", start_url=base + "/captcha_form",
                     steps=[Step(action="goto", url=base + "/captcha_form"),
                            Step(action="fill", target="Numero de documento", value="{query}"),
                            Step(action="captcha")],
                     fields=[Field(name="estado", selector="#estado")])
        r = RecipeRunner(_talos(tmp_path, [_Solver(st, "malo")])).run(rec, query="9")
        assert r.ok is False                                          # antes: ok True (RN-02)
        assert "captcha" in (r.error or "")
        assert all(d == "9" for d in st["docs"])


# ---- RN-02: un resultado de captcha sin «solved» no es éxito -------------------------------------------------------
def test_source_captcha_sin_clave_solved_da_ok_false(tmp_path, monkeypatch):
    import talos.talos as T
    with _portal() as (base, st):
        class _Fuente(Source):
            name = "cap"
            start_url = base + "/captcha_form"

            def navigate(self, page, query):
                page.goto(self.start_url)
                page.fill("#doc", query)

            def extract(self, page):
                el = page.query_selector("#rdoc")
                return {"rdoc": el.inner_text() if el else None}

        # Un motor que no dice si resolvió (antes: ``cap.get("solved", True)`` lo daba por bueno).
        monkeypatch.setattr(T, "_solve_source_captcha", lambda engine, page, src, query: {"reason": "resuelto"})
        t = _talos(tmp_path, [_Solver(st)])
        t.register(_Fuente())
        r = t.run("cap", "123456")
        assert r.ok is False
