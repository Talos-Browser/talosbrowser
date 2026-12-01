"""RN-02 de ``captcha/service.py`` y ``captcha/solvers.py``.

Solo se prueba que ante una respuesta invalida, un error, un plazo vencido o una clave ausente el resultado es
"no resuelto" (``None``), nunca un exito inventado, y que la clave de API no se filtra en registros ni en ``repr``.
El servicio externo es un servidor FALSO en 127.0.0.1 con puerto libre; no se mejora ni se ejecuta ninguna
resolucion real.
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("httpx")

from talos.captcha import service as svc  # noqa: E402
from talos.captcha.service import ServiceConfig, ServiceSolver  # noqa: E402
from talos.captcha.solvers import HumanSolver, OcrSolver, VisionSolver  # noqa: E402

CLAVE = "CLAVE-SINTETICA-9f3a"


class _Falso:
    """Servidor falso. ``guion[ruta]`` es una lista de (status, cuerpo) que se consume en orden; la ultima se repite."""

    def __init__(self):
        self.guion: dict[str, list] = {}
        self.vistos: list[tuple[str, str, dict]] = []
        outer = self

        class _H(BaseHTTPRequestHandler):
            def _atender(self, metodo):
                u = urlparse(self.path)
                n = int(self.headers.get("Content-Length") or 0)
                crudo = self.rfile.read(n).decode() if n else ""
                ctype = self.headers.get("Content-Type", "")
                if "json" in ctype:
                    datos = json.loads(crudo or "{}")
                else:
                    datos = {k: v[0] for k, v in parse_qs(crudo or u.query, keep_blank_values=True).items()}
                    datos.update({k: v[0] for k, v in parse_qs(u.query).items()})
                outer.vistos.append((metodo, u.path, datos))
                cola = outer.guion.get(u.path) or [(404, "no hay guion")]
                i = sum(1 for v in outer.vistos if v[1] == u.path) - 1
                status, cuerpo = cola[min(i, len(cola) - 1)]
                raw = (cuerpo if isinstance(cuerpo, str) else json.dumps(cuerpo)).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):  # noqa: N802
                self._atender("POST")

            def do_GET(self):  # noqa: N802
                self._atender("GET")

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.hilo = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.hilo.start()

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.hilo.join(timeout=5)


@pytest.fixture
def falso():
    f = _Falso()
    yield f
    f.cerrar()


def _solver(falso, provider="2captcha", *, key=CLAVE, timeout=2.0, **kw):
    cfg = ServiceConfig(provider=provider, api_key=key, base_url=falso.url + "/",
                        poll_interval_s=0.0, poll_timeout_s=timeout)
    s = ServiceSolver(cfg, **kw)
    return s


@pytest.fixture(autouse=True)
def _sin_esperas(monkeypatch):
    monkeypatch.setattr(svc.time, "sleep", lambda s: None)


# --- configuracion y protocolo ----------------------------------------------------------------------
def test_urls_base_por_proveedor_y_explicita_sin_barra_final():
    assert ServiceConfig().resolved_base_url() == "https://2captcha.com"
    assert ServiceConfig(provider="capsolver").resolved_base_url() == "https://api.capsolver.com"
    assert ServiceConfig(base_url="http://127.0.0.1:1/x/").resolved_base_url() == "http://127.0.0.1:1/x"


def test_la_clave_no_aparece_en_repr_de_config_ni_de_solver():
    cfg = ServiceConfig(api_key=CLAVE)
    s = ServiceSolver(cfg)
    assert CLAVE not in repr(cfg) and CLAVE not in str(cfg)
    assert CLAVE not in repr(s) and CLAVE not in repr(vars(s).get("default_sitekey"))


def test_handles_solo_los_tipos_conocidos():
    s = ServiceSolver(ServiceConfig())
    assert all(s.handles(k) for k in ("recaptcha", "hcaptcha", "turnstile", "texto"))
    assert not s.handles("audio")


def test_close_sin_cliente_es_noop_y_con_cliente_lo_cierra(falso):
    s = _solver(falso)
    s.close()
    cli = s._http()
    assert s._http() is cli                                        # cliente perezoso reutilizado
    s.close()
    assert s._client is None and cli.is_closed


# --- 2Captcha ---------------------------------------------------------------------------------------
def test_2captcha_texto_resuelve_tras_esperar(falso):
    falso.guion["/in.php"] = [(200, {"status": 1, "request": "77"})]
    falso.guion["/res.php"] = [(200, {"status": 0, "request": "CAPCHA_NOT_READY"}),
                               (200, {"status": 1, "request": "ab12"})]
    s = _solver(falso)
    cfg_soft = s.config
    cfg_soft.soft_id = 5
    assert s.solve(b"img", "texto") == "ab12"
    metodo, ruta, datos = falso.vistos[0]
    assert ruta == "/in.php" and datos["method"] == "base64" and datos["soft_id"] == "5"
    assert datos["key"] == CLAVE
    assert [v[1] for v in falso.vistos] == ["/in.php", "/res.php", "/res.php"]
    assert falso.vistos[1][2]["id"] == "77"
    s.close()


def test_2captcha_error_de_creacion_es_no_resuelto_y_no_filtra_la_clave(falso, caplog):
    falso.guion["/in.php"] = [(200, {"status": 0, "request": "ERROR_WRONG_USER_KEY"})]
    s = _solver(falso)
    with caplog.at_level(logging.DEBUG, logger="talos.captcha.service"):
        assert s.solve(b"img", "texto") is None
    assert [v[1] for v in falso.vistos] == ["/in.php"]            # no sondea una tarea que no existe
    assert CLAVE not in caplog.text and "RuntimeError" in caplog.text
    s.close()


def test_2captcha_error_terminal_en_res_php_es_no_resuelto(falso):
    falso.guion["/in.php"] = [(200, {"status": 1, "request": "1"})]
    falso.guion["/res.php"] = [(200, {"status": 0, "request": "ERROR_CAPTCHA_UNSOLVABLE"})]
    s = _solver(falso)
    assert s.solve(b"img", "texto") is None
    assert [v[1] for v in falso.vistos].count("/res.php") == 1    # un error terminal no se reintenta
    s.close()


def test_2captcha_plazo_vencido_es_no_resuelto(falso):
    falso.guion["/in.php"] = [(200, {"status": 1, "request": "1"})]
    falso.guion["/res.php"] = [(200, {"status": 0, "request": "CAPCHA_NOT_READY"})]
    s = _solver(falso, timeout=0.2)
    assert s.solve(b"img", "texto") is None
    s.close()
    s2 = _solver(falso, timeout=0.0)                              # plazo ya vencido: ni siquiera pregunta
    falso.vistos.clear()
    assert s2._twocaptcha_poll("1") is None and falso.vistos == []
    s2.close()


def test_2captcha_http_500_y_json_invalido_son_no_resuelto_sin_filtrar_la_clave(falso, caplog):
    s = _solver(falso)
    falso.guion["/in.php"] = [(500, "caido")]
    with caplog.at_level(logging.DEBUG, logger="talos.captcha.service"):
        assert s.solve(b"img", "texto") is None
    falso.guion["/in.php"] = [(200, "esto no es json")]
    falso.vistos.clear()
    with caplog.at_level(logging.DEBUG, logger="talos.captcha.service"):
        assert s.solve(b"img", "texto") is None
    assert CLAVE not in caplog.text
    s.close()


def test_2captcha_res_php_con_http_error_es_no_resuelto(falso, caplog):
    falso.guion["/in.php"] = [(200, {"status": 1, "request": "1"})]
    falso.guion["/res.php"] = [(502, "mal")]
    s = _solver(falso)
    with caplog.at_level(logging.DEBUG, logger="talos.captcha.service"):
        assert s.solve(b"img", "texto") is None
    assert CLAVE not in caplog.text                                # la URL de res.php lleva la clave en el query
    s.close()


def test_clave_ausente_el_servicio_rechaza_y_queda_no_resuelto(falso):
    falso.guion["/in.php"] = [(200, {"status": 0, "request": "ERROR_KEY_DOES_NOT_EXIST"})]
    s = _solver(falso, key="")
    assert s.solve(b"img", "texto") is None
    assert falso.vistos[0][2]["key"] == ""
    s.close()


def test_2captcha_interactivo_sin_sitekey_o_url_no_inventa_nada(falso):
    s = _solver(falso)
    for kw in ({}, {"default_sitekey": "SK"}, {"default_page_url": "http://127.0.0.1/p"}):
        s2 = _solver(falso, **kw)
        assert s2.solve(b"", "recaptcha") is None
        s2.close()
    assert falso.vistos == []                                      # ni una peticion al servicio
    assert s.solve(b"", "desconocido") is None
    s.close()


@pytest.mark.parametrize("kind,metodo", [("recaptcha", "userrecaptcha"), ("hcaptcha", "hcaptcha"),
                                          ("turnstile", "turnstile")])
def test_2captcha_interactivo_envia_el_metodo_correcto_y_devuelve_el_token(falso, kind, metodo):
    falso.guion["/in.php"] = [(200, {"status": 1, "request": "9"})]
    falso.guion["/res.php"] = [(200, {"status": 1, "request": "TOKEN-" + kind})]
    s = _solver(falso, default_sitekey="SK", default_page_url="http://127.0.0.1/p")
    assert s.solve(b"", kind) == "TOKEN-" + kind
    datos = falso.vistos[0][2]
    assert datos["method"] == metodo and datos["sitekey"] == "SK" and datos["pageurl"] == "http://127.0.0.1/p"
    s.close()


def test_2captcha_recaptcha_v3_invisible_y_score(falso):
    falso.guion["/in.php"] = [(200, {"status": 1, "request": "9"})]
    falso.guion["/res.php"] = [(200, {"status": 1, "request": "T"})]
    s = _solver(falso)
    assert s.solve_recaptcha("SK", "http://127.0.0.1/p", invisible=True, action="login", min_score=0.7) == "T"
    d = falso.vistos[0][2]
    assert d["googlekey"] == "SK" and d["invisible"] == "1" and d["action"] == "login"
    assert d["version"] == "v3" and d["min_score"] == "0.7"
    s.close()


# --- CapSolver --------------------------------------------------------------------------------------
def test_capsolver_texto_directo_y_por_polling(falso):
    falso.guion["/createTask"] = [(200, {"errorId": 0, "status": "ready", "solution": {"text": "dir3ct"}})]
    s = _solver(falso, "capsolver")
    assert s.solve(b"img", "texto") == "dir3ct"
    assert falso.vistos[0][2]["task"]["type"] == "ImageToTextTask"
    assert falso.vistos[0][2]["clientKey"] == CLAVE
    falso.vistos.clear()
    falso.guion["/createTask"] = [(200, {"errorId": 0, "taskId": "t1", "status": "processing"})]
    falso.guion["/getTaskResult"] = [(200, {"status": "processing"}),
                                     (200, {"status": "ready", "solution": {"text": "poll1"}})]
    assert s.solve(b"img", "texto") == "poll1"
    assert falso.vistos[-1][2]["taskId"] == "t1"
    s.close()


def test_capsolver_ready_sin_la_clave_pedida_es_none_no_exito(falso):
    falso.guion["/createTask"] = [(200, {"errorId": 0, "taskId": "t1"})]
    falso.guion["/getTaskResult"] = [(200, {"status": "ready", "solution": {"otra": "x"}})]
    s = _solver(falso, "capsolver")
    assert s.solve(b"img", "texto") is None
    falso.guion["/getTaskResult"] = [(200, {"status": "ready"})]    # sin solution
    assert s.solve(b"img", "texto") is None
    s.close()


def test_capsolver_errores_son_no_resuelto(falso, caplog):
    s = _solver(falso, "capsolver")
    falso.guion["/createTask"] = [(200, {"errorId": 1, "errorDescription": "clave invalida"})]
    with caplog.at_level(logging.DEBUG, logger="talos.captcha.service"):
        assert s.solve(b"img", "texto") is None
    falso.guion["/createTask"] = [(200, {"errorId": 0, "taskId": "t"})]
    falso.guion["/getTaskResult"] = [(200, {"errorId": 3, "errorDescription": "fallo"})]
    assert s.solve(b"img", "texto") is None
    falso.guion["/getTaskResult"] = [(500, "caido")]
    assert s.solve(b"img", "texto") is None
    assert CLAVE not in caplog.text
    s.close()


def test_capsolver_plazo_vencido_y_sin_task_id(falso):
    falso.guion["/getTaskResult"] = [(200, {"status": "processing"})]
    s = _solver(falso, "capsolver", timeout=0.2)
    assert s._capsolver_poll("t", want="text") is None
    assert s._capsolver_poll(None, want="text") is None
    s.close()


@pytest.mark.parametrize("kind,tipo,clave", [("recaptcha", "ReCaptchaV2TaskProxyLess", "gRecaptchaResponse"),
                                              ("hcaptcha", "HCaptchaTaskProxyLess", "gRecaptchaResponse"),
                                              ("turnstile", "AntiTurnstileTaskProxyLess", "token")])
def test_capsolver_interactivo_elige_tipo_de_tarea_y_clave_del_token(falso, kind, tipo, clave):
    falso.guion["/createTask"] = [(200, {"errorId": 0, "taskId": "t9"})]
    falso.guion["/getTaskResult"] = [(200, {"status": "ready", "solution": {clave: "TOK"}})]
    s = _solver(falso, "capsolver", default_sitekey="SK", default_page_url="http://127.0.0.1/p")
    assert s.solve(b"", kind) == "TOK"
    t = falso.vistos[0][2]["task"]
    assert t["type"] == tipo and t["websiteKey"] == "SK" and t["websiteURL"] == "http://127.0.0.1/p"
    s.close()


def test_capsolver_turnstile_con_la_clave_equivocada_no_cuenta_como_exito(falso):
    falso.guion["/createTask"] = [(200, {"errorId": 0, "taskId": "t9"})]
    falso.guion["/getTaskResult"] = [(200, {"status": "ready", "solution": {"gRecaptchaResponse": "X"}})]
    s = _solver(falso, "capsolver", default_sitekey="SK", default_page_url="http://127.0.0.1/p")
    assert s.solve(b"", "turnstile") is None
    s.close()


def test_capsolver_v3_e_invisible(falso):
    falso.guion["/createTask"] = [(200, {"errorId": 0, "taskId": "t"})]
    falso.guion["/getTaskResult"] = [(200, {"status": "ready", "solution": {"gRecaptchaResponse": "T"}})]
    s = _solver(falso, "capsolver")
    assert s.solve_recaptcha("SK", "http://127.0.0.1/p", invisible=True) == "T"
    assert falso.vistos[0][2]["task"]["isInvisible"] is True
    assert s.solve_recaptcha("SK", "http://127.0.0.1/p", action="a", min_score=0.9) == "T"
    t = [v for v in falso.vistos if v[1] == "/createTask"][-1][2]["task"]
    assert t["type"] == "ReCaptchaV3TaskProxyLess" and t["pageAction"] == "a" and t["minScore"] == 0.9
    s.close()


def test_capsolver_create_interactive_con_error_lanza(falso):
    falso.guion["/createTask"] = [(200, {"errorId": 1, "errorDescription": "x"})]
    s = _solver(falso, "capsolver")
    with pytest.raises(RuntimeError):
        s.solve_recaptcha("SK", "http://127.0.0.1/p")
    s.close()


def test_servicio_inalcanzable_es_no_resuelto(monkeypatch):
    cfg = ServiceConfig(api_key=CLAVE, base_url="http://127.0.0.1:1", poll_interval_s=0.0, poll_timeout_s=0.1)
    s = ServiceSolver(cfg)
    assert s.solve(b"img", "texto") is None
    s.close()


# --- solvers.py (RN-02) -----------------------------------------------------------------------------
def _modulos_ocr(monkeypatch, texto=None, falla=False):
    cv2 = types.SimpleNamespace(
        IMREAD_GRAYSCALE=0, THRESH_BINARY=1, THRESH_OTSU=8,
        imdecode=lambda arr, flag: "img", threshold=lambda img, a, b, c: (0, img), medianBlur=lambda img, k: img)
    np = types.SimpleNamespace(uint8="u8", frombuffer=lambda b, t: b)
    llamadas = {}

    def img2str(img, lang, config):
        llamadas.update(lang=lang, config=config)
        if falla:
            raise RuntimeError("tesseract roto")
        return texto

    pyt = types.SimpleNamespace(image_to_string=img2str)
    monkeypatch.setitem(sys.modules, "cv2", cv2)
    monkeypatch.setitem(sys.modules, "numpy", np)
    monkeypatch.setitem(sys.modules, "pytesseract", pyt)
    return llamadas


def test_ocr_sin_extra_instalado_se_salta_el_peldano(monkeypatch):
    monkeypatch.setitem(sys.modules, "pytesseract", None)         # import -> ImportError
    s = OcrSolver()
    assert s.handles("texto") and not s.handles("recaptcha")
    assert s.solve(b"x", "texto") is None


def test_ocr_limpia_espacios_y_vacio_es_none(monkeypatch):
    ll = _modulos_ocr(monkeypatch, texto=" aB \n3x ")
    assert OcrSolver(lang="spa").solve(b"x", "texto") == "aB3x"
    assert ll["lang"] == "spa" and "--psm 8" in ll["config"]
    _modulos_ocr(monkeypatch, texto=" \n ")
    assert OcrSolver().solve(b"x", "texto") is None                # nada leido no se convierte en texto


def test_ocr_si_falla_el_motor_es_none_y_el_registro_no_trae_el_texto(monkeypatch, caplog):
    _modulos_ocr(monkeypatch, falla=True)
    with caplog.at_level(logging.DEBUG, logger="talos.captcha.solvers"):
        assert OcrSolver().solve(b"x", "texto") is None
    assert "RuntimeError" in caplog.text and "tesseract roto" not in caplog.text


class _Vision:
    def __init__(self, r=None, exc=None):
        self.r, self.exc = r, exc

    def read_captcha(self, image):
        if self.exc:
            raise self.exc
        return self.r


def test_vision_solver_respuesta_vacia_o_error_es_none(caplog):
    assert VisionSolver(_Vision("Ab1")).solve(b"x", "texto") == "Ab1"
    assert VisionSolver(_Vision("")).solve(b"x", "texto") is None
    with caplog.at_level(logging.DEBUG, logger="talos.captcha.solvers"):
        assert VisionSolver(_Vision(exc=ValueError("api-key-secreta"))).solve(b"x", "texto") is None
    assert "ValueError" in caplog.text and "api-key-secreta" not in caplog.text
    assert VisionSolver(_Vision()).handles("texto") and not VisionSolver(_Vision()).handles("hcaptcha")


def test_human_solver_vacio_o_error_es_none(caplog):
    assert HumanSolver(lambda img, kind: "xyz").solve(b"x", "texto") == "xyz"
    assert HumanSolver(lambda img, kind: "").solve(b"x", "texto") is None

    def _boom(img, kind):
        raise KeyboardInterrupt if False else OSError("sin consola")

    with caplog.at_level(logging.DEBUG, logger="talos.captcha.solvers"):
        assert HumanSolver(_boom).solve(b"x", "texto") is None
    assert "OSError" in caplog.text
    assert HumanSolver(lambda i, k: "").handles("lo-que-sea")
