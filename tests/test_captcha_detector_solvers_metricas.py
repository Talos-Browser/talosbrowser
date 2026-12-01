"""Captcha (detector, motor, solvers, reCAPTCHA) y metrics.

Cada prueba de arreglo falla con el código anterior al arreglo y pasa con el arreglo; las de «uso legítimo»
muestran que lo bueno sigue igual. Dobles locales, sin red; el detector sobre HTML sintético usa Chromium real y se
omite sin él."""
import json
import logging
import math

import pytest

from talos.captcha import detector as detector_mod
from talos.captcha import engine as engine_mod
from talos.captcha.detector import CaptchaInfo
from talos.captcha.engine import CaptchaEngine
from talos.captcha.recaptcha import RecaptchaV2Solver
from talos.captcha.solvers import MAX_RESPUESTA, HumanSolver, VisionSolver, respuesta_valida
from talos.metrics import Metrics, log_kv

_TEXTO = CaptchaInfo(kind="texto", has_input=True, has_submit=True)
_NINGUNO = CaptchaInfo(kind="ninguno")


class _Shot:
    def screenshot(self) -> bytes:
        return b"img"


class _Page:
    def __init__(self):
        self.fills, self.clicks, self.reloads = [], [], 0
        self.form = [["input", "text", "doc", "doc", "123"]]

    def locator(self, sel):
        return _Shot()

    def fill(self, sel, value):
        self.fills.append(value)

    def click(self, sel):
        self.clicks.append(sel)

    def wait_for_load_state(self, state="load"):
        pass

    def reload(self):
        self.reloads += 1

    def evaluate(self, js, *a):
        if "querySelectorAll('input, select, textarea')" in js:
            return [list(r) for r in self.form]
        return True


class _Solver:
    name = "falso"

    def __init__(self, answers):
        self.answers = list(answers)

    def handles(self, kind):
        return kind == "texto"

    def solve(self, image, kind):
        return self.answers.pop(0) if self.answers else None


# ---- solvers.respuesta_valida --------------------------------------------------------------------------------------
@pytest.mark.parametrize("malo", [None, "", "   ", "\n", "a\tb", "a" + chr(0xA0) + "b", "AB\nCD", "ab\x00", "ab" + chr(0x200B) + "cd", "x" * (MAX_RESPUESTA + 1),
                                  "No puedo leer la imagen: está muy borrosa", 1234, b"abc", ["a"]])
def test_respuesta_valida_rechaza_lo_que_no_es_un_captcha_leido(malo):
    assert respuesta_valida(malo) is None


@pytest.mark.parametrize("bueno,limpio", [("ABC12", "ABC12"), ("  k7Zp \n", "k7Zp"), ("ñandú9", "ñandú9"),
                                          ("7+3", "7+3"), ("x" * MAX_RESPUESTA, "x" * MAX_RESPUESTA),
                                          ("casa azul", "casa azul")])   # captcha de dos palabras
def test_respuesta_valida_deja_pasar_el_uso_legitimo(bueno, limpio):
    assert respuesta_valida(bueno) == limpio


# ---- motor: una respuesta basura nunca llega al formulario ni cuenta como éxito -------------------------------------
@pytest.mark.parametrize("basura", ["   ", "x" * 500, "no se lee nada aqui, la imagen está borrosa", "a\nb", 42])
def test_motor_submit_no_envia_respuesta_basura(monkeypatch, basura):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _Page()
    cap = CaptchaEngine([_Solver([basura] * 4)], max_attempts=4).maybe_solve(page, refill=lambda p: None)
    assert cap["solved"] is False and cap["reason"] == "agotados_intentos"
    assert page.fills == [] and page.clicks == []                       # antes: la basura se llenaba y se enviaba


@pytest.mark.parametrize("basura", ["   ", "x" * 500, "dos\npalabras"])
def test_motor_solo_llena_no_llena_respuesta_basura_y_pasa_al_siguiente(monkeypatch, basura):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _Page()
    cap = CaptchaEngine([_Solver([basura]), _Solver(["OK12"])]).maybe_solve(page, submit=False)
    assert cap["pending"] is True and cap["answer"] == "OK12" and page.fills == ["OK12"]


def test_motor_usa_la_respuesta_ya_limpia(monkeypatch):
    monkeypatch.setattr(engine_mod, "detect", lambda page: _TEXTO)
    page = _Page()
    cap = CaptchaEngine([_Solver(["  AB12\n"])]).maybe_solve(page, success=lambda p: True)
    assert cap["solved"] is True and cap["answer"] == "AB12" and page.fills == ["AB12"]


# ---- motor: un reCAPTCHA que aparece tras enviar no es «resuelto» ----------------------------------------------------
def test_motor_sin_prueba_de_exito_un_recaptcha_posterior_no_es_exito(monkeypatch):
    lecturas = iter([_TEXTO, _TEXTO, CaptchaInfo(kind="recaptcha"), CaptchaInfo(kind="recaptcha")])
    monkeypatch.setattr(engine_mod, "detect", lambda page: next(lecturas))
    page = _Page()
    cap = CaptchaEngine([_Solver(["AB12"])], max_attempts=3).maybe_solve(page)
    assert cap["solved"] is False                                       # antes: not is_text -> solved True "ok"
    assert cap["reason"] == "requiere_servicio:recaptcha"


def test_motor_sin_prueba_de_exito_sin_captcha_despues_es_exito(monkeypatch):
    lecturas = iter([_TEXTO, _TEXTO, _NINGUNO])
    monkeypatch.setattr(engine_mod, "detect", lambda page: next(lecturas))
    cap = CaptchaEngine([_Solver(["AB12"])]).maybe_solve(_Page())
    assert cap["solved"] is True and cap["reason"] == "ok" and cap["solver"] == "falso"


# ---- motor: «ya no hay captcha» tras una recarga fallida no salta la prueba de éxito del llamador --------------------
def test_motor_recarga_sin_captcha_respeta_la_prueba_de_exito(monkeypatch):
    lecturas = iter([_TEXTO, _TEXTO, _NINGUNO])
    monkeypatch.setattr(engine_mod, "detect", lambda page: next(lecturas))
    page = _Page()
    cap = CaptchaEngine([_Solver(["MAL1"])]).maybe_solve(page, success=lambda p: False, refill=lambda p: None)
    assert cap["solved"] is False and cap["reason"] == "sin_captcha_sin_exito"   # antes: solved True "resuelto"


def test_motor_recarga_sin_captcha_con_exito_confirmado_sigue_resuelto(monkeypatch):
    lecturas = iter([_TEXTO, _TEXTO, _NINGUNO])
    monkeypatch.setattr(engine_mod, "detect", lambda page: next(lecturas))
    estados = iter([False, True])
    cap = CaptchaEngine([_Solver(["MAL1"])]).maybe_solve(_Page(), success=lambda p: next(estados),
                                                         refill=lambda p: None)
    assert cap["solved"] is True and cap["reason"] == "resuelto"


# ---- detector: lectura ilegible o contenedor sin cargar no es «no hay captcha» ---------------------------------------
class _Eval:
    def __init__(self, ret):
        self.ret = ret

    def evaluate(self, js):
        return self.ret


@pytest.mark.parametrize("ret", [None, {}, {"tipo": ""}, {"tipo": None}, "ninguno", ["texto"]])
def test_detect_lectura_ilegible_no_es_ninguno(ret):
    info = detector_mod.detect(_Eval(ret))
    assert info.kind == "desconocido" and info.present is True and info.is_text is False


def test_detect_lectura_normal_sigue_igual():
    assert detector_mod.detect(_Eval({"tipo": "ninguno"})).present is False
    info = detector_mod.detect(_Eval({"tipo": "texto", "tieneInput": True, "tieneSubmit": False, "nombrado": False}))
    assert (info.kind, info.has_input, info.has_submit, info.named) == ("texto", True, False, False)


def test_motor_con_pagina_ilegible_no_da_sin_captcha(monkeypatch):
    cap = CaptchaEngine([_Solver(["AB12"])]).maybe_solve(_Eval(None))
    assert cap["solved"] is False and cap["reason"] == "requiere_servicio:desconocido"


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
@pytest.mark.parametrize("html,tipo", [
    ("<div class='g-recaptcha' data-sitekey='x'></div>", "recaptcha"),
    ("<div class='h-captcha' data-sitekey='x'></div>", "hcaptcha"),
    ("<div class='cf-turnstile' data-sitekey='x'></div>", "turnstile"),
    ("<p>hola</p><form><input name='q'></form>", "ninguno"),
])
def test_detect_real_contenedor_de_widget_sin_iframe_todavia(html, tipo):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        try:
            page = b.new_page()
            page.set_content(f"<html><body>{html}</body></html>")
            assert detector_mod.detect(page).kind == tipo               # antes: 'ninguno' para los tres widgets
        finally:
            b.close()


# ---- solvers: no devuelven basura de otro tipo ------------------------------------------------------------------------
class _Modelo:
    def __init__(self, ret):
        self.ret = ret

    def read_captcha(self, image):
        return self.ret


def test_solvers_de_visión_y_humano_siguen_devolviendo_su_lectura():
    assert VisionSolver(_Modelo("AB12")).solve(b"x", "texto") == "AB12"
    assert HumanSolver(lambda img, kind: "k7Zp").solve(b"x", "texto") == "k7Zp"
    assert VisionSolver(_Modelo("")).solve(b"x", "texto") is None


# ---- reCAPTCHA: «si» como prefijo de otra palabra no es un sí -----------------------------------------------------------
class _ModeloSiNo:
    def __init__(self, ans):
        self.ans = ans

    def ask_image(self, image, prompt):
        return self.ans


@pytest.mark.parametrize("ans,esperado", [("si", True), ("Sí", True), ("sí.", True), ("Yes, it does", True),
                                          ("no", False), ("No.", False), ("", False),
                                          ("similar pero no", False), ("siempre", False), ("sin duda alguna", False),
                                          ("silla", False), ("yesterday", False)])
def test_recaptcha_matches_exige_la_palabra_si_completa(ans, esperado):
    assert RecaptchaV2Solver(_ModeloSiNo(ans))._matches(b"img", "semáforos") is esperado


# ---- metrics: nada sensible ni falsificable en el log -----------------------------------------------------------------
def _linea(caplog, **campos):
    lg = logging.getLogger("talos.test_captcha_metricas")
    lg.propagate = True                  # el raíz «talos» no propaga; aquí caplog necesita ver el registro
    try:
        with caplog.at_level(logging.INFO, logger="talos.test_captcha_metricas"):
            log_kv(lg, logging.INFO, "ev", **campos)
    finally:
        lg.propagate = False
    return caplog.records[-1].getMessage()


def test_log_kv_no_deja_pasar_saltos_de_linea(caplog):
    msg = _linea(caplog, source="a\nlevel=ERROR event=falso")
    assert "\n" not in msg and "\\n" in msg                              # antes: dos líneas, la 2ª inventada


def test_log_kv_quita_credenciales_y_query_de_las_url(caplog):
    msg = _linea(caplog, cdp_url="wss://usuario:clave-secreta@chrome.ejemplo.test:9222/devtools?token=ABC123#frag")
    assert "clave-secreta" not in msg and "ABC123" not in msg and "frag" not in msg
    assert "chrome.ejemplo.test:9222/devtools" in msg                    # host y ruta se conservan para depurar


def test_log_kv_url_dentro_de_un_texto(caplog):
    msg = _linea(caplog, reason="fallo al abrir https://sitio.test/a/b?sid=SECRETO&x=1 y siguió")
    assert "SECRETO" not in msg and "https://sitio.test/a/b?***" in msg


def test_log_kv_valores_normales_no_cambian(caplog):
    assert _linea(caplog, a="x", n=3, ok=True, ruta="/tmp/a/b", u="http://127.0.0.1:8000/p") == \
        "event=ev a=x n=3 ok=True ruta=/tmp/a/b u=http://127.0.0.1:8000/p"
    assert _linea(caplog, a="x y", b="p=q") == "event=ev a='x y' b='p=q'"


def test_log_kv_la_identidad_oculta_no_se_cuela_por_la_url(caplog):
    from talos import metrics
    metrics.register_identity_alias("cuenta-real-01", "id-ab12")
    try:
        assert "cuenta-real-01" not in _linea(caplog, identity="cuenta-real-01")
    finally:
        metrics._ALIAS_IDENTIDAD.pop("cuenta-real-01", None)


@pytest.mark.parametrize("malo", [math.nan, math.inf, -math.inf, -5.0])
def test_metrics_latencia_no_finita_no_envenena_el_resumen(malo):
    m = Metrics()
    m.record("s", ok=True, latency_ms=malo)
    m.record("s", ok=True, latency_ms=100.0)
    s = m.summary()["sources"]["s"]
    assert s["avg_latency_ms"] == 50.0                                   # antes: nan / inf para siempre
    json.loads(m.to_json(), parse_constant=lambda c: pytest.fail(f"JSON no estándar: {c}"))
