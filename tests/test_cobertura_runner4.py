"""Cobertura del runner: sesión (login a demanda, HTTP, redirect), paginación, reintentos y repeat, y los pasos
``_exec_step`` (upload, wait, goto, extract, captcha). Sin Chromium ni red.

Afirman el comportamiento ante el error: una comprobación de sesión que no se puede hacer NO inicia sesión por sí
sola, un login que falla no tumba la corrida, un 'siguiente' inerte no duplica registros (RN-02)."""
from __future__ import annotations

import types

import pytest
from _fakes import FakeLocator
from test_cobertura_runner import RPage, _talos

import talos.sessioncheck as SC
from talos import runner as R
from talos.recipe import Recipe, Step
from talos.runner import RecipeRunner, _StepError


class SPage(RPage):
    """RPage que acepta los kwargs de ``wait_for_selector`` (is_logged_in) y puede simular un testigo ausente."""

    def __init__(self, *a, logged=True, **k):
        super().__init__(*a, **k)
        self.logged = logged

    def wait_for_selector(self, selector, timeout=None, state=None):
        super().wait_for_selector(selector)
        if not self.logged:
            raise TimeoutError("testigo ausente")


def _sesion(**kw) -> Recipe:
    r = Recipe("ses", start_url="https://p/inicio", logged_in_when="#avatar", **kw)
    r.goto("https://p/dato")
    r.login_steps = [Step(action="fill", selector="#u", value="{usuario}"), Step(action="click", selector="#entrar")]
    return r


def _rr(tmp_path):
    return RecipeRunner(_talos(tmp_path))


# --------------------------------------------------------------------------------------------------
# _ensure_session
# --------------------------------------------------------------------------------------------------
def test_ensure_session_sin_testigo_o_sin_start_url_no_hace_nada(tmp_path):
    page = SPage({})
    rr = _rr(tmp_path)
    assert rr._ensure_session(page, Recipe("a", start_url="https://p/"), {}) is False
    assert rr._ensure_session(page, Recipe("a", logged_in_when="#x"), {}) is False
    assert page.actions == []                                            # ni siquiera navegó


def test_ensure_session_viva_no_ejecuta_el_login(tmp_path):
    page = SPage({"#u": [{}], "#entrar": [{}]}, logged=True)
    assert _rr(tmp_path)._ensure_session(page, _sesion(), {"usuario": "x"}) is False
    assert ("goto", "https://p/inicio") in page.actions
    assert not [a for a in page.actions if a[0] in ("fill", "click")]


def test_ensure_session_caida_ejecuta_login_steps_y_un_paso_roto_no_tumba(tmp_path):
    page = SPage({"#u": [{}]}, logged=False)                              # '#entrar' no existe → ese paso falla
    assert _rr(tmp_path)._ensure_session(page, _sesion(), {"usuario": "ana"}) is False
    assert ("fill", "#u", "ana") in page.actions                          # el 1er paso sí corrió
    assert ("wait_load", "networkidle") in page.actions                   # y al final espera, aunque un paso fallara


def test_ensure_session_caida_sin_login_steps_continua_sin_relogin(tmp_path, caplog):
    r = _sesion()
    r.login_steps = []
    page = SPage({}, logged=False)
    with caplog.at_level("WARNING"):
        assert _rr(tmp_path)._ensure_session(page, r, {}) is False
    assert "sin login_steps" in caplog.text


def test_ensure_session_si_el_goto_de_comprobacion_falla_no_inicia_sesion(tmp_path):
    page = SPage({"#u": [{}], "#entrar": [{}]}, logged=False)

    def _boom(url):
        raise RuntimeError("net::ERR")

    page.goto = _boom
    assert _rr(tmp_path)._ensure_session(page, _sesion(), {"usuario": "x"}) is False
    assert not [a for a in page.actions if a[0] in ("fill", "click")]     # NO inicia sesión por un fallo de red


def test_ensure_session_http_y_redirect_sin_login_when_caen_a_la_pagina(tmp_path, caplog):
    page = SPage({}, logged=True)
    with caplog.at_level("WARNING"):
        assert _rr(tmp_path)._ensure_session(page, _sesion(session_check="http"), {}) is False
        assert _rr(tmp_path)._ensure_session(page, _sesion(session_check="redirect"), {}) is False
    assert caplog.text.count("sin login_when") == 2
    assert ("goto", "https://p/inicio") in page.actions                   # cayó al modo página


def test_ensure_session_redirect_devuelve_true_y_sin_goto_cae_a_la_pagina(tmp_path, caplog):
    r = _sesion(session_check="redirect", login_when="url:/login")
    page = SPage({}, logged=True)
    assert _rr(tmp_path)._ensure_session(page, r, {}) is True            # el bucle mirará tras el 1er goto
    assert page.actions == []
    r2 = Recipe("s", start_url="https://p/i", logged_in_when="#a", session_check="redirect", login_when="url:/login")
    with caplog.at_level("WARNING"):
        assert _rr(tmp_path)._ensure_session(page, r2, {}) is False
    assert "sin paso goto" in caplog.text


def test_ensure_session_http_solo_el_si_ahorra_la_pagina(tmp_path, monkeypatch):
    r = _sesion(session_check="http", login_when="url:/login")
    for veredicto, navega in ((True, False), (False, True), (None, True)):
        monkeypatch.setattr(SC, "check_http", lambda ctx, url, **k: veredicto)
        page = SPage({}, logged=True)
        page.context = types.SimpleNamespace(pages=[page])
        assert _rr(tmp_path)._ensure_session(page, r, {}) is False
        assert (("goto", "https://p/inicio") in page.actions) is navega


def test_session_http_ok_una_duda_o_una_excepcion_nunca_cuentan_como_si(tmp_path, monkeypatch, caplog):
    r = _sesion(session_check="http", login_when="url:/login")
    page = SPage({})
    page.context = types.SimpleNamespace(pages=[page])
    rr = _rr(tmp_path)

    def _boom(*a, **k):
        raise ValueError("login_when inválido")

    monkeypatch.setattr(SC, "check_http", _boom)
    with caplog.at_level("WARNING"):
        assert rr._session_http_ok(page, r) is False
    assert "no se pudo hacer" in caplog.text
    monkeypatch.setattr(SC, "check_http", lambda *a, detail=None, **k: (detail.update(reason="x"), None)[1])
    assert rr._session_http_ok(page, r) is False                          # None = «no se sabe» ≠ sirve
    monkeypatch.setattr(SC, "check_http", lambda *a, **k: True)
    assert rr._session_http_ok(page, r) is True


# --------------------------------------------------------------------------------------------------
# redirect al inicio de sesión
# --------------------------------------------------------------------------------------------------
def test_on_login_page_y_relogin_if_redirected(tmp_path):
    r = _sesion(session_check="redirect", login_when="url:/login")
    rr = _rr(tmp_path)
    page = SPage({"#u": [{}], "#entrar": [{}]}, url="https://p/dato")
    assert rr._on_login_page(page, r) is False
    assert rr._relogin_if_redirected(page, r, {"usuario": "a"}) is False   # no cayó: no toca nada
    assert not [a for a in page.actions if a[0] == "fill"]
    page.url = "https://p/login?next=/dato"
    assert rr._on_login_page(page, r) is True
    assert rr._relogin_if_redirected(page, r, {"usuario": "a"}) is True
    assert ("fill", "#u", "a") in page.actions
    r.login_steps = []
    assert rr._relogin_if_redirected(page, r, {}) is False                  # cayó pero no hay cómo entrar


def test_on_login_page_ilegible_es_false(tmp_path):
    r = _sesion(login_when="url:/login")
    page = SPage({})
    page.content = lambda: (_ for _ in ()).throw(RuntimeError("cerrada"))
    assert _rr(tmp_path)._on_login_page(page, r) is False                  # error al leer = no se sabe


# --------------------------------------------------------------------------------------------------
# paginación
# --------------------------------------------------------------------------------------------------
class PagPage(SPage):
    """Cada clic en 'siguiente' avanza una página del guion; el locator de filas devuelve la actual."""

    def __init__(self, paginas, url="https://p/lista"):
        super().__init__({}, url=url)
        self.paginas = paginas
        self.pos = 0
        self.clics = 0

    def locator(self, selector):
        if selector == "#sig":
            return _Sig(self, selector, [{}] if self.pos + 1 < len(self.paginas) or self.inerte else [])
        return FakeLocator(self, selector, [{"text": t} for t in self.paginas[self.pos]]
                           if selector == ".item" else [])

    inerte = False


class _Sig(FakeLocator):
    @property
    def first(self):
        return self

    def click(self):
        self.page.clics += 1
        if self.page.pos + 1 < len(self.page.paginas):
            self.page.pos += 1


def _lista(max_pages=5):
    r = Recipe("lista", start_url="https://p/lista")
    r.add_field("items", "cosas", selector=".item", many=True)
    r.paginate("#sig", max_pages=max_pages)
    return r


def test_crawl_acumula_paginas_y_para_sin_siguiente(tmp_path):
    page = PagPage([["a", "b"], ["c"], ["d", "e"]])
    accum = {"items": ["a", "b"]}
    meta: dict = {}
    _rr(tmp_path)._crawl_pages(page, _lista(), accum, meta)
    assert accum["items"] == ["a", "b", "c", "d", "e"] and meta["pages_crawled"] == 3
    assert page.clics == 2                                                  # en la última no hay 'siguiente'


def test_crawl_respeta_max_pages_y_el_modo_solo_lectura(tmp_path):
    page = PagPage([["a"], ["b"], ["c"], ["d"]])
    accum = {"items": ["a"]}
    meta: dict = {}
    _rr(tmp_path)._crawl_pages(page, _lista(max_pages=2), accum, meta)
    assert accum["items"] == ["a", "b"] and meta["pages_crawled"] == 2
    page2 = PagPage([["a"], ["b"]])
    meta2: dict = {}
    _rr(tmp_path)._crawl_pages(page2, _lista(), {"items": ["a"]}, meta2, allow_mutation=False)
    assert page2.clics == 0 and meta2 == {}                                 # clicar 'siguiente' tiene efecto: no en read-only


def test_crawl_sin_campos_de_lista_o_con_max_pages_cero_no_pagina(tmp_path):
    page = PagPage([["a"], ["b"]])
    r = _lista(max_pages=0)
    _rr(tmp_path)._crawl_pages(page, r, {}, {})
    assert page.clics == 0
    r2 = Recipe("x", start_url="https://p/")
    r2.add_field("uno", "x", selector=".item")                              # escalar: nada que acumular
    r2.paginate("#sig")
    _rr(tmp_path)._crawl_pages(page, r2, {}, {})
    assert page.clics == 0


def test_crawl_boton_inerte_no_duplica_registros(tmp_path):
    page = PagPage([["a", "b"]])
    page.inerte = True                                                      # 'siguiente' existe pero no cambia nada
    accum = {"items": ["a", "b"]}
    meta: dict = {}
    _rr(tmp_path)._crawl_pages(page, _lista(), accum, meta)
    assert page.clics == 2                                                  # 1º: huella nueva y suma; 2º: repetida → fin
    assert meta["pages_crawled"] == 2
    assert accum["items"] == ["a", "b", "a", "b"]                           # la repetida (2ª huella igual) NO se suma


def test_crawl_pagina_sin_registros_para_y_el_siguiente_sanado_se_aprende(tmp_path, monkeypatch):
    page = PagPage([["a"], []])
    accum = {"items": ["a"]}
    r = _lista()
    meta: dict = {}
    _rr(tmp_path)._crawl_pages(page, r, accum, meta)
    assert accum["items"] == ["a"] and meta["pages_crawled"] == 2          # página vacía visitada → parar, sin sumar
    assert r.pagination["next_selector"] == "#sig"
    r2 = _lista()
    r2.pagination["next_selector"] = "#viejo"                               # cacheado y roto: se re-resuelve
    monkeypatch.setattr(R, "resolve_selector", lambda *a, **k: types.SimpleNamespace(selector="#sig"))
    page2 = PagPage([["a"], ["b"]])
    _rr(tmp_path)._crawl_pages(page2, r2, {"items": ["a"]}, {})
    assert r2.pagination["next_selector"] == "#sig" and r2.revision == 1    # el selector sanado queda para la próxima


# --------------------------------------------------------------------------------------------------
# reintentos y repeat
# --------------------------------------------------------------------------------------------------
def test_exec_step_retry_reintenta_n_veces_y_relanza_el_ultimo_error(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    page = SPage({})
    intentos = []

    def _falla(*a, **k):
        intentos.append(1)
        raise _StepError(f"intento {len(intentos)}")

    monkeypatch.setattr(rr, "_exec_step", _falla)
    for pol, esperados in (("retry:3", 3), ("retry", 2), ("retry:0", 2), ("retry:x", 2), (None, 1)):
        intentos.clear()
        st = Step(action="click", selector="#a", on_fail=pol)
        with pytest.raises(_StepError):
            rr._exec_step_retry(page, Recipe("r"), 0, st, {}, True, None, None)
        assert len(intentos) == esperados
    assert ("wait_ms", 400) in page.actions                                 # espera entre intentos


def test_exec_step_retry_un_exito_tardio_corta_y_devuelve_el_resultado(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    n = []

    def _a_la_segunda(*a, **k):
        n.append(1)
        if len(n) < 2:
            raise _StepError("aún no")
        return "OK"

    monkeypatch.setattr(rr, "_exec_step", _a_la_segunda)
    st = Step(action="click", selector="#a", on_fail="retry:5")
    assert rr._exec_step_retry(SPage({}), Recipe("r"), 0, st, {}, True, None, None) == "OK" and len(n) == 2


def test_repeat_hasta_que_la_guarda_se_cumple_o_el_maximo(tmp_path, monkeypatch):
    rr = _rr(tmp_path)
    veces = []
    monkeypatch.setattr(rr, "_exec_step_retry", lambda *a, **k: veces.append(1))
    page = SPage({"#fin": [{}]})
    st = Step(action="click", selector="#mas", repeat={"until": "visible:#fin", "max": 4})
    rr._exec_with_policy(page, Recipe("r"), 0, st, {}, True)
    assert len(veces) == 1                                                  # la guarda ya se cumple tras la 1ª
    veces.clear()
    st2 = Step(action="click", selector="#mas", repeat={"until": "visible:#nunca", "max": 3})
    rr._exec_with_policy(page, Recipe("r"), 0, st2, {}, True)
    assert len(veces) == 3                                                  # acotado por max


def test_eval_guard_formas_y_error(tmp_path):
    rr = _rr(tmp_path)
    page = SPage({"#v": [{"visible": True}], "#o": [{"visible": False}]}, url="https://p/dato?x=1")
    assert rr._eval_guard(page, "visible:#v", {}) is True
    assert rr._eval_guard(page, "visible:#o", {}) is False
    assert rr._eval_guard(page, "absent:#z", {}) is True and rr._eval_guard(page, "absent:#v", {}) is False
    assert rr._eval_guard(page, "url:/dato", {}) is True and rr._eval_guard(page, "url:/otra", {}) is False
    with pytest.raises(R._StepError):                                       # desconocida → falla (f6)
        rr._eval_guard(page, "forma-rara", {})
    page.locator = lambda s: (_ for _ in ()).throw(RuntimeError("x"))
    assert rr._eval_guard(page, "visible:#v", {}) is False                  # error → False


# --------------------------------------------------------------------------------------------------
# _exec_step: captcha / extract / upload / goto / wait / solo-lectura
# --------------------------------------------------------------------------------------------------
def test_exec_step_captcha_que_revienta_queda_no_resuelto_y_relanza(tmp_path):
    t = _talos(tmp_path)

    class _Malo:
        def maybe_solve(self, page, success_check=None, **k):
            raise RuntimeError("motor caído")

    t.captcha = _Malo()
    rr = RecipeRunner(t)
    meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None}
    r = Recipe("c", start_url="https://p/")
    with pytest.raises(RuntimeError):
        rr._exec_step(SPage({}), r, 0, Step(action="captcha"), {}, True, {}, meta)
    assert meta["captcha"]["solved"] is False and meta["captcha"]["reason"] == "error:RuntimeError"


def test_exec_step_extract_intermedio_no_pisa_lo_ya_hallado(tmp_path):
    rr = _rr(tmp_path)
    r = Recipe("e", start_url="https://p/")
    r.add_field("a", "a", selector="#a")
    r.add_field("b", "b", selector="#b")
    accum = {"a": "PREVIO"}
    meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None}
    rr._exec_step(SPage({"#a": [{"text": "NUEVO"}], "#b": [{"text": "B"}]}), r, 0,
                  Step(action="extract"), {}, True, accum, meta)
    assert accum == {"a": "PREVIO", "b": "B"}                               # solo rellena lo que faltaba


def test_exec_step_modo_solo_lectura_bloquea_las_acciones_con_efecto(tmp_path):
    rr = _rr(tmp_path)
    with pytest.raises(_StepError, match="read-only"):
        rr._exec_step(SPage({}), Recipe("r"), 0, Step(action="click", selector="#a"), {}, False)


def test_exec_step_goto_sin_url_falla_y_con_url_navega(tmp_path):
    rr = _rr(tmp_path)
    page = SPage({})
    with pytest.raises(_StepError, match="goto sin URL"):
        rr._exec_step(page, Recipe("r"), 0, Step(action="goto"), {}, True)
    rr._exec_step(page, Recipe("r"), 0, Step(action="goto", url="https://p/{query}"), {"query": "a b"}, True)
    assert page.url.startswith("https://p/a") and "b" in page.url


def test_exec_step_wait_distingue_estado_milisegundos_y_selector(tmp_path):
    page = SPage({})
    rr = _rr(tmp_path)
    for wf in ("load", "250", "#listo"):
        rr._exec_step(page, Recipe("r"), 0, Step(action="wait", wait_for=wf), {}, True)
    assert ("wait_load", "load") in page.actions and ("wait_ms", 250) in page.actions
    assert ("wait_sel", "#listo") in page.actions
    p2 = SPage({})
    p2.wait_for_load_state = lambda s: (_ for _ in ()).throw(RuntimeError("colgado"))
    R.RecipeRunner._wait(p2, None)                                           # networkidle que cuelga no es fatal


def test_upload_placeholder_sin_resolver_o_archivo_que_falla_no_pasa_en_silencio(tmp_path):
    rr = _rr(tmp_path)
    st = Step(action="upload", selector="#f", value="{ruta}")
    meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None}
    with pytest.raises(_StepError, match="sin resolver"):
        rr._exec_step(SPage({"#f": [{}]}), Recipe("r"), 0, st, {}, True, {}, meta)
    page = SPage({})                                                         # el input no existe → set_input_files falla
    page.locator = lambda s: (_ for _ in ()).throw(RuntimeError("sin input"))
    with pytest.raises(_StepError, match=r"upload \(input\)"):
        rr._exec_step(page, Recipe("r"), 0, st, {"ruta": "a.pdf|b.pdf"}, True, {}, meta)


def test_upload_ok_deja_rastro_y_via_chooser_usa_el_dialogo(tmp_path):
    rr = _rr(tmp_path)
    r = Recipe("r")
    r.steps = [Step(action="upload", selector="#f", value="{ruta}", target="Adjunto")]
    meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None}
    page = SPage({"#f": [{}]})
    rr._exec_step(page, r, 0, r.steps[0], {"ruta": "a.pdf|b.pdf"}, True, {}, meta)
    assert meta["submitted"]["uploads"]["Adjunto"] == ["a.pdf", "b.pdf"]
    assert ("upload", "#f", ["a.pdf", "b.pdf"]) in page.actions
    # chooser: el clic abre el diálogo y los archivos se asignan al file chooser
    elegidos = []

    class _FC:
        def __enter__(self):
            return types.SimpleNamespace(value=types.SimpleNamespace(set_files=elegidos.append))

        def __exit__(self, *a):
            return False

    page2 = SPage({"#b": [{}]})
    page2.expect_file_chooser = lambda: _FC()
    st2 = Step(action="upload", selector="#b", value="x.pdf", via="chooser")
    rr._exec_step(page2, r, 0, st2, {}, True, {}, meta)
    assert elegidos == [["x.pdf"]] and ("click", "#b") in page2.actions
