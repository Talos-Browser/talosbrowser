"""Entrada hostil: lo que se reprodujo con una prueba que fallaba.

ReDoS: el ``Field.pattern`` y los ``param_patterns`` de una receta se aplicaban con ``re.search`` sin plazo. Un patrón
con backtracking catastrófico (anidado, como ``^(\\w+\\s?)*$``, o un ``\\d+$`` sin ancla sobre un texto largo) y un
valor hostil (una página o un parámetro de MCP) colgaban el hilo, y como ``re`` no suelta el GIL, el proceso entero.
Las pruebas que cuelgan corren en un proceso aparte con plazo, para que un fallo no deje colgado a pytest."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

try:
    from talos import _regex
except ImportError:                         # la base sin el arreglo (para la ablación)
    _regex = None
from talos.recipe import Field, Recipe, Step

RAIZ = Path(__file__).resolve().parents[1]
EXPONENCIAL = r"^(\w+\s?)*$"                # anidado: 2^n caminos cuando el valor NO casa
HOSTIL_EXP = "a" * 40 + "!"
CUADRATICO = r"\d+$"                         # sin ancla: n arranques × n
HOSTIL_POLI = "1" * 300_000 + "x"
PLAZO_PRUEBA_S = 40                          # sin el arreglo, cada caso tarda horas


def _correr(codigo: str) -> object:
    """Corre ``codigo`` (que imprime un JSON en la última línea) con el talos de ESTE árbol, con plazo."""
    env = dict(os.environ, PYTHONPATH=str(RAIZ))
    env.pop("TALOS_REGEX_TIMEOUT_S", None)
    try:
        out = subprocess.run([sys.executable, "-c", codigo], cwd=str(RAIZ), env=env, capture_output=True,
                             text=True, timeout=PLAZO_PRUEBA_S)
    except subprocess.TimeoutExpired:
        pytest.fail(f"el patrón colgó el proceso más de {PLAZO_PRUEBA_S} s")
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


_CABEZA = f"""
import json
from talos.recipe import Field, Recipe, Step
EXP, HEXP = {EXPONENCIAL!r}, {HOSTIL_EXP!r}
POLI, HPOLI = {CUADRATICO!r}, {HOSTIL_POLI[:1]!r} * {len(HOSTIL_POLI) - 1} + "x"
"""


def test_field_pattern_catastrofico_no_cuelga_el_fast_path_ni_el_transporte():
    r = _correr(_CABEZA + """
from talos.fastpath import pattern_violations
f = [Field(name="n", selector="p", pattern=EXP), Field(name="m", selector="p", pattern=POLI, many=True)]
print(json.dumps(pattern_violations(f, {"n": HEXP, "m": ["12", HPOLI]})))
""")
    assert r == ["n", "m"]                   # no se pudo verificar: no se da por bueno (RN-02)


def test_field_pattern_catastrofico_no_cuelga_el_json_embebido():
    r = _correr(_CABEZA + """
from talos.embedded import _pattern_violations
rec = Recipe(name="r", fields=[Field(name="n", selector="p", pattern=EXP)])
print(json.dumps(_pattern_violations(rec, {"n": HEXP})))
""")
    assert r == ["n"]


def test_field_pattern_catastrofico_no_cuelga_los_contratos_del_runner():
    r = _correr(_CABEZA + """
from talos.runner import RecipeRunner
rec = Recipe(name="r", fields=[Field(name="n", selector="p", pattern=EXP), Field(name="ok", selector="p",
             pattern=r"^\\d+$")])
accum, meta = {"n": HEXP, "ok": "123"}, {}
c = RecipeRunner._check_contracts(object.__new__(RecipeRunner), None, rec, accum, "", meta)
print(json.dumps([c["pattern_violations"], accum]))
""")
    assert r == [["n"], {"n": None, "ok": "123"}]


def test_param_pattern_catastrofico_no_cuelga_y_no_deja_pasar_el_parametro():
    r = _correr(_CABEZA + """
from talos.runner import RecipeRunner
rec = Recipe(name="r", params=["c", "d"], param_patterns={"c": POLI, "d": r"^\\d+$"})
print(json.dumps(RecipeRunner._bad_params(rec, "", {"c": HPOLI, "d": "42"})))
""")
    assert r == ["c"]                        # sin verificar no sale (antes: colgado)


def test_param_pattern_catastrofico_no_cuelga_la_biblioteca(tmp_path):
    d = tmp_path / "lib"
    d.mkdir()
    Recipe(name="r", params=["c"], param_patterns={"c": EXPONENCIAL}, start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/")]).save(d / "r.json")
    r = _correr(_CABEZA + f"""
from talos.library import RecipeLibrary
class M:
    _log = []
    def extract(self, content, schema, instruction=None):
        return schema.model_validate({{"recipe": "r", "params": {{"c": HEXP}}}})
    def reset_usage(self):
        pass
    def usage_totals(self):
        return {{"calls": 1, "input_tokens": 0, "output_tokens": 0}}
res = RecipeLibrary({str(d)!r}).decide("x", M())
print(json.dumps([res.ok, res.missing]))
""")
    assert r == [False, ["c"]]


# ---- el uso legítimo sigue igual ------------------------------------------------------------------------------
def test_patrones_de_siempre_corren_en_el_proceso_sin_trabajador(monkeypatch):
    monkeypatch.setattr(_regex, "_en_trabajador", lambda *a: pytest.fail("no hacía falta el trabajador"))
    casos = [(r"^\d+$", "12345", True), (r"^\d+$", "12a45", False), (r"VIGENTE|SUSPENDIDO", "estado: VIGENTE", True),
             (r"^\d{1,3}(\.\d{3})*$", "1.500.000", True), (r"\$\s?[\d.,]+", "Total $ 1.500", True),
             (r"^[\w.+-]+@[\w-]+\.[\w.-]+$", "usuario.prueba@ejemplo.test", True), (EXPONENCIAL, "Uno Dos", True),
             (r"^(?:foo|bar)+$", "foobar" * 500 + "x", False), (r"^\d+$", "1" * 200_000, True)]
    for patron, texto, casa in casos:
        assert bool(_regex.matches(patron, texto)) is casa, patron


def test_patron_arriesgado_con_un_valor_que_casa_se_entrega():
    nombre = "Uno Dos Tres Cuatro Cinco Seis Siete Ocho"         # 2^n en el peor caso: va al trabajador
    assert _regex._costo(EXPONENCIAL, len(nombre)) > _regex.PRESUPUESTO
    assert _regex.matches(EXPONENCIAL, nombre)
    from talos.fastpath import pattern_violations
    assert pattern_violations([Field(name="n", selector="p", pattern=EXPONENCIAL)], {"n": nombre}) == []


def test_patron_que_no_compila_sigue_siendo_re_error():
    import re
    with pytest.raises(re.error) as e:
        _regex.matches("(", "x")
    assert not isinstance(e.value, _regex.UnverifiableMatch)


def test_con_plazo_cero_es_como_antes(monkeypatch):
    monkeypatch.setenv("TALOS_REGEX_TIMEOUT_S", "0")
    monkeypatch.setattr(_regex, "_en_trabajador", lambda *a: pytest.fail("con plazo 0 no hay trabajador"))
    assert _regex.matches(EXPONENCIAL, "Uno Dos Tres Cuatro Cinco Seis Siete Ocho")


# ---- regresión de la sospecha 5 (ya cerrada): el proxy con credenciales no sale en repr ni en avisos -----------
@pytest.mark.parametrize("proxy", [{"server": "http://h:1", "username": "u", "password": "s3cr3t0"},
                                   type("P", (), {"__repr__": lambda s: "P(s3cr3t0)"})(),
                                   "http://u:s3cr3t0@h:1"])
def test_config_no_muestra_el_proxy_con_credenciales(proxy):
    import warnings
    from talos.config import Config
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        c = Config(proxy=proxy)
    assert "s3cr3t0" not in repr(c) and "s3cr3t0" not in str(c)
    assert not [a for a in avisos if "s3cr3t0" in str(a.message)]
    if not isinstance(proxy, str):
        with pytest.raises(ValueError) as e:
            Config(proxy=proxy, strict_config=True)
        assert "s3cr3t0" not in str(e.value)


# ---- sospecha 2 (cerrada): el egreso sin navegador tiene tope de cuerpo (Config.http_max_body_mb, 64 MiB) ----
BOMBA_MB = 80                                # por encima del tope por defecto (64 MiB); 40 MB ya caben en él


@pytest.fixture
def servidor_bomba():
    """Un servidor local que manda ~80 KB con ``Content-Encoding: gzip`` que se inflan a 80 MB."""
    import gzip
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    cuerpo = gzip.compress(b"<html><body><p>" + b"a" * (BOMBA_MB << 20) + b"</p></body></html>")

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/", len(cuerpo)
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
@pytest.mark.parametrize("modulo", ["fastpath", "embedded"])
def test_un_cuerpo_comprimido_enorme_no_se_infla_entero_en_memoria(servidor_bomba, monkeypatch, cliente, modulo):
    pytest.importorskip(cliente)
    import importlib
    from talos import http as _http
    mod = importlib.import_module(f"talos.{modulo}")
    url, en_red = servidor_bomba
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    vistos: list = []
    errores: list = []

    def espia(*a, **kw):
        nombre, get = _http.make_fetcher(*a, **kw)

        def get2(*x, **y):
            try:
                r = get(*x, **y)
            except Exception as exc:  # noqa: BLE001
                errores.append(exc)
                raise
            vistos.append(len(r.content))
            return r
        get2.session, get2.guard = get.session, get.guard
        return nombre, get2
    monkeypatch.setattr(mod, "make_fetcher", espia)
    rec = Recipe(name="r", start_url=url, fields=[Field(name="t", selector="p")],
                 steps=[Step(action="goto", url=url)],
                 embedded={"map": {"t": ["ld", "x"]}})    # sin esto embedded_extract no llega a pedir la página
    try:
        (mod.http_extract if modulo == "fastpath" else mod.embedded_extract)(rec, "")
    except Exception:  # noqa: BLE001 — lo que se mide es cuánto se infló, no el resultado
        pass
    assert en_red < (1 << 20)
    assert not vistos or max(vistos) < (16 << 20), f"{max(vistos) >> 20} MB en memoria de {en_red >> 10} KB en la red"
    assert errores and isinstance(errores[0], _http.BodyTooLargeError), errores   # un error claro, no un cuerpo cortado


# ---- regresión de la sospecha 8 (ya cerrada): curl no abre file://host/recurso (SMB/NTLM en Windows) -----------
@pytest.mark.parametrize("unc", ["file://127.0.0.1/recurso/x.txt", "file:////127.0.0.1/recurso/x.txt",
                                 "FILE://localhost/c$/x"])
def test_curl_no_abre_una_ruta_unc_ni_directa_ni_por_redireccion(unc, monkeypatch):
    pytest.importorskip("curl_cffi")
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from talos.http import SchemeNotAllowedError, make_fetcher, make_requester
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(302)
            self.send_header("Location", unc)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _n, get = make_fetcher()
        _n2, req = make_requester()
        with pytest.raises(SchemeNotAllowedError):
            get(unc, timeout=5)
        with pytest.raises(SchemeNotAllowedError):
            req("GET", unc, timeout=5)
        try:
            r = get(f"http://127.0.0.1:{srv.server_address[1]}/", timeout=5)
        except SchemeNotAllowedError:
            pass                                             # el salto a file: no se da
        else:
            assert r.status_code == 302 and not r.content    # o se queda en la redirección, sin seguirla
    finally:
        srv.shutdown()
        srv.server_close()


def test_varios_hilos_con_el_trabajador_reciben_cada_uno_su_respuesta():
    """La carrera: dos hilos que escriben a la vez en la tubería del único trabajador se llevarían la respuesta del
    otro (un «casa» que era de otro valor). El candado deja un pedido en vuelo a la vez."""
    import threading
    si = "Uno Dos Tres Cuatro Cinco Seis Siete Ocho"            # casa
    no = "!" + si                                                # no casa, y falla enseguida
    assert _regex._costo(EXPONENCIAL, len(no)) > _regex.PRESUPUESTO
    malos: list = []

    def hilo(i):
        for j in range(6):
            texto, esperado = (si, True) if (i + j) % 2 else (no, False)
            try:
                if _regex.matches(EXPONENCIAL, texto) is not esperado:
                    malos.append((i, j, "respuesta ajena"))
            except Exception as exc:  # noqa: BLE001
                malos.append((i, j, type(exc).__name__))
    hilos = [threading.Thread(target=hilo, args=(i,)) for i in range(8)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(60)
    assert not malos and not any(h.is_alive() for h in hilos)
