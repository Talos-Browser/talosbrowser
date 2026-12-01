"""Cobertura de los caminos de error, cuarentena, reintento, verificación y cierre de recursos de ``runner``.

Cada prueba afirma un COMPORTAMIENTO observable (RN-02: dato no hallado = None; un fallo, una duda o un captcha no
resuelto NUNCA es éxito; un submit que no se pudo probar como «no enviado» es ambiguo), no solo que la línea corra.
Sin Chromium: dobles de ``_fakes`` + un navegador falso de un solo uso.
"""
from __future__ import annotations

import logging
import sys
import time
import types
from contextlib import contextmanager

import pytest
from _fakes import FakeLocator, FakeModel, FakePage, FakeTalos

from talos import runner as R
from talos.config import Config
from talos.journal import DONE, Journal
from talos.recipe import Field, Recipe, Step
from talos.runner import RecipeRunner, RunResult
from talos.talos import Talos


class Boom(Exception):
    pass


# --------------------------------------------------------------------------------------------------
# Dobles
# --------------------------------------------------------------------------------------------------
class RPage(FakePage):
    """FakePage con ``evaluate`` despachable por subcadena del JS, ``context`` y ``frame_locator``."""

    def __init__(self, dom=None, handlers: dict | None = None, **kw):
        super().__init__(dom=dom, **kw)
        self.handlers = handlers or {}
        self.context = types.SimpleNamespace(pages=[self], request=None)
        self.on_goto = None
        self.on_click = None
        self.html = "<html></html>"

    def evaluate(self, js, *args):
        for key, h in self.handlers.items():
            if key in js:
                if isinstance(h, BaseException):
                    raise h
                return h(*args) if callable(h) else h
        return self.eval_value

    def goto(self, url):
        super().goto(url)
        if self.on_goto:
            self.on_goto(url)

    def content(self):
        return self.html


class ClickLoc(FakeLocator):
    def click(self):
        super().click()
        if self.page.on_click:
            self.page.on_click(self.selector)


class CPage(RPage):
    def locator(self, selector):
        return ClickLoc(self, selector, self.dom.get(selector, []))


class _Ctx:
    def __init__(self, page):
        self.pages = [page]
        self.tracing = types.SimpleNamespace(
            start=lambda **k: None, stop=lambda **k: None)

    def new_page(self):
        return self.pages[0]


def _install_browser(monkeypatch, page, ctx=None, enter_exc=None):
    ctx = ctx or _Ctx(page)

    class _FakeBrowser:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            if enter_exc:
                raise enter_exc
            return self

        def __exit__(self, *a):
            return False

        @contextmanager
        def context(self, **kw):
            yield ctx

    monkeypatch.setattr(R, "TalosBrowser", _FakeBrowser)
    return ctx


def _talos(tmp_path, **cfg):
    base = dict(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, learn_transport=False,
                evidence_dir=tmp_path / "ev")
    base.update(cfg)
    t = Talos(config=Config(**base))
    t.capture_evidence = False
    return t


def _write_recipe(**kw):
    """Receta de ESCRITURA: goto → fill → click(submit)."""
    r = Recipe("w", start_url="https://p/x", **kw)
    r.goto("https://p/x").fill("c", "{query}", selector="#c")
    r.click("Enviar", selector="#e", submit=True)
    return r


# --------------------------------------------------------------------------------------------------
# helpers puros
# --------------------------------------------------------------------------------------------------
def test_user_data_dir_arg_ambas_formas_y_ausente():
    assert R._user_data_dir_arg(["x", "--user-data-dir=C:/a b"]) == "C:/a b"
    assert R._user_data_dir_arg(["--user-data-dir", "/p"]) == "/p"
    assert R._user_data_dir_arg(["--user-data-dir"]) is None          # sin valor
    assert R._user_data_dir_arg(["--otro=1"]) is None


def test_date_triple_y_format_iso_no_inventan_fechas():
    assert R._date_triple("17/07/26", "dd/mm/yy") == (17, 7, 2026)
    assert R._date_triple("17/07", "dd/mm/yyyy") is None                # faltan números
    assert R._date_triple("1/2/2026", "d/m") is None                    # faltan tokens
    assert R._date_triple("0/2/2026", "d/m/yyyy") is None               # día 0 → no es fecha
    assert R._format_iso("2026", "dd/mm/yyyy") == "2026"      # no parsea → devuelve tal cual
    assert R._format_iso("2026-07-05", "d/m/yy") == "5/7/26"


def test_count_found_y_has_value():
    assert R._count_found(None) == 0 and R._count_found({}) == 0
    assert R._has_value(0) is True and R._has_value({}) is False and R._has_value((1,)) is True
    assert R._count_found({"a": "x", "b": None}, [Field(name="a"), Field(name="b")]) == 1


# --------------------------------------------------------------------------------------------------
# _Watchdog: solo mata el Chromium de ESTE ítem; sin psutil o sin marcador se abstiene
# --------------------------------------------------------------------------------------------------
class _Proc:
    def __init__(self, name, cmdline, kill_raises=False, cmd_raises=False):
        self._name, self._cmd, self.killed = name, cmdline, False
        self._kr, self._cr = kill_raises, cmd_raises

    def name(self):
        return self._name

    def cmdline(self):
        if self._cr:
            raise Boom("denegado")
        return self._cmd

    def kill(self):
        if self._kr:
            raise Boom("ya murió")
        self.killed = True


def _fake_psutil(children, children_raises=False):
    def process(pid):
        def kids(recursive=True):
            if children_raises:
                raise Boom("sin permiso")
            return children
        return types.SimpleNamespace(children=kids)

    return types.SimpleNamespace(Process=process)


def test_watchdog_cancel_sin_timer_es_inocuo_y_start_arma_el_timer():
    w = R._Watchdog(60)
    w.cancel()                                     # sin timer: no lanza
    w.start()
    assert w._timer is not None and w._timer.daemon
    w.cancel()
    assert w.fired is False


def test_watchdog_sin_psutil_no_mata_nada(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "psutil", None)          # import psutil → ImportError
    w = R._Watchdog(1)
    with caplog.at_level(logging.WARNING, logger="talos.runner"):
        w._kill()
    assert w.fired is True and any("psutil" in r.message for r in caplog.records)


def test_watchdog_sin_marcador_se_abstiene(monkeypatch, caplog):
    hijo = _Proc("chrome.exe", ["--user-data-dir=/p"])
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil([hijo]))
    w = R._Watchdog(1)
    with caplog.at_level(logging.WARNING, logger="talos.runner"):
        w._kill()
    assert hijo.killed is False                              # no se puede atribuir → no derriba a otros workers
    assert any("sin marcador" in r.message for r in caplog.records)


def test_watchdog_mata_solo_el_chromium_de_su_perfil(monkeypatch):
    import os
    mio = _Proc("chrome.exe", ["x", f"--user-data-dir={os.path.normpath('/perfiles/base')}"])
    hermano = _Proc("chrome.exe", ["--user-data-dir=" + os.path.normpath("/perfiles/base#w1")])
    node = _Proc("node.exe", ["--user-data-dir=" + os.path.normpath("/perfiles/base")])    # driver: nunca
    sin_flag = _Proc("chromium", ["x"])
    sin_permiso = _Proc("headless_shell", [], cmd_raises=True)
    kill_falla = _Proc("chrome", ["--user-data-dir=" + os.path.normpath("/perfiles/base")], kill_raises=True)
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil([mio, hermano, node, sin_flag, sin_permiso, kill_falla]))
    w = R._Watchdog(1)
    w.profile_marker = os.path.normpath("/perfiles/base")
    w._kill()
    assert mio.killed and not hermano.killed and not node.killed and not sin_flag.killed
    assert not sin_permiso.killed                             # sin cmdline no se puede atribuir → conservador


def test_watchdog_no_puede_recorrer_hijos_no_lanza(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", _fake_psutil([], children_raises=True))
    w = R._Watchdog(1)
    w.profile_marker = "/p"
    w._kill()                                                 # solo se registra
    assert w.fired is True


# --------------------------------------------------------------------------------------------------
# _emit_ops / _emit_change (operativa: jamás tumba la corrida)
# --------------------------------------------------------------------------------------------------
def test_emit_ops_dlq_o_notify_que_fallan_no_tumban(tmp_path, caplog):
    res = RunResult("r", "q", ok=False, quarantined=True, error="x")

    class Dlq:
        def record(self, *a, **k):
            raise Boom("disco lleno")

    from talos.dlq import Quarantine
    dlq = Quarantine(tmp_path / "q")
    dlq.record = Dlq().record
    seen = []

    def notify(outcome, r):
        seen.append(outcome)
        raise Boom("webhook caído")

    with caplog.at_level(logging.WARNING, logger="talos.runner"):
        RecipeRunner._emit_ops(res, dlq, notify, False)
    assert seen == ["fail"]                                   # notify se intentó pese al fallo del DLQ
    assert sum("no se pudo registrar" in r.message or "notify" in r.message for r in caplog.records) == 2
    RecipeRunner._emit_ops(None, dlq, notify, False)          # result None → no-op


class _Store:
    def __init__(self, prev="PREV", get_raises=False, put_raises=False):
        self.prev, self.get_raises, self.put_raises, self.puts = prev, get_raises, put_raises, []

    def get(self, key):
        if self.get_raises:
            raise Boom("lectura")
        return self.prev

    def put(self, key, snap):
        if self.put_raises:
            raise Boom("escritura")
        self.puts.append((key, snap))


def _changed_cs(monkeypatch, status="changed"):
    from talos import changes as C
    cs = C.ChangeSet(key="k", recipe="r", query="q", status=status, changes=[{"field": "estado"}])
    monkeypatch.setattr(C, "track", lambda result, store, ignore=(): cs)
    return cs


def test_emit_change_sin_veredicto_no_afirma_nada(monkeypatch):
    from talos import changes as C
    monkeypatch.setattr(C, "track", lambda result, store, ignore=(): None)     # run no sano / sin datos
    res = RunResult("r", "q", ok=True, data={"a": "1"})
    RecipeRunner._emit_change(res, _Store(get_raises=True), (), None, lambda *a: pytest.fail("no notifica"))
    assert "change" not in res.meta                            # y la lectura previa que falla no tumba nada


def test_emit_change_same_registra_en_meta_y_no_notifica(monkeypatch):
    _changed_cs(monkeypatch, status="same")
    res = RunResult("r", "q", ok=True, data={"a": "1"})
    res.meta = None                                            # meta no-dict: no se escribe, no lanza
    RecipeRunner._emit_change(res, _Store(), (), None, lambda *a: pytest.fail("no notifica"))
    res2 = RunResult("r", "q", ok=True, data={"a": "1"})
    RecipeRunner._emit_change(res2, _Store(), (), None, None)
    assert res2.meta["change"]["status"] == "same"


def test_emit_change_changed_revierte_la_base_si_el_log_durable_falla(monkeypatch):
    _changed_cs(monkeypatch)
    store = _Store()
    notificados = []

    class Log:
        def record(self, cs):
            raise Boom("disco")

    res = RunResult("r", "q", ok=True, data={"a": "1"})
    RecipeRunner._emit_change(res, store, (), Log(), lambda o, r: notificados.append(o))
    assert notificados == ["changed"]                          # notify igual se entregó
    assert store.puts == [("k", "PREV")]                       # pero el log durable falló → base revertida (re-detectar)


def test_emit_change_revert_que_falla_o_notify_unico_caido(monkeypatch, caplog):
    _changed_cs(monkeypatch)
    res = RunResult("r", "q", ok=True, data={"a": "1"})

    def notify(o, r):
        raise Boom("webhook")

    store = _Store(put_raises=True)
    with caplog.at_level(logging.WARNING, logger="talos.runner"):
        RecipeRunner._emit_change(res, store, (), None, notify)
    assert any("no se pudo revertir" in r.message for r in caplog.records)     # el revert falló y se dijo
    # sin base previa (primera detección) no hay a qué volver: no se intenta revertir
    store2 = _Store(prev=None)
    RecipeRunner._emit_change(RunResult("r", "q", ok=True, data={"a": "1"}), store2, (), None, notify)
    assert store2.puts == []


def test_emit_change_fallo_inesperado_se_omite(monkeypatch, caplog):
    from talos import changes as C
    monkeypatch.setattr(C, "track", lambda *a, **k: (_ for _ in ()).throw(Boom("x")))
    with caplog.at_level(logging.WARNING, logger="talos.runner"):
        RecipeRunner._emit_change(RunResult("r", "q", ok=True, data={"a": "1"}), _Store(), (), None, None)
    assert any("seguimiento de cambios falló" in r.message for r in caplog.records)


# --------------------------------------------------------------------------------------------------
# run(): coherencia de alertado/PII antes de tocar nada
# --------------------------------------------------------------------------------------------------
def test_run_redact_pii_sin_hash_key_en_escritura_falla_ruidoso(tmp_path):
    rr = RecipeRunner(FakeTalos())
    res = rr.run(_write_recipe(), "1", redact_pii=True, dlq=tmp_path / "q", submit_ledger=tmp_path / "l")
    assert res.ok is False and "hash_key" in res.error          # no se ejecuta nada
    res2 = rr.run(_write_recipe(), "1", require_alerting=True)
    assert res2.ok is False and "require_alerting" in res2.error


# --------------------------------------------------------------------------------------------------
# captcha / reanudación
# --------------------------------------------------------------------------------------------------
def test_inject_captcha_ubicaciones():
    r = Recipe("d").goto("https://e.com").fill("A", "x")
    r.requires_captcha = True
    RecipeRunner._inject_captcha(r)
    assert [s.action for s in r.steps] == ["goto", "fill", "captcha"]          # fill no envía: captcha DESPUÉS
    r2 = Recipe("d").goto("https://e.com")
    r2.requires_captcha = True
    RecipeRunner._inject_captcha(r2)
    assert [s.action for s in r2.steps] == ["goto", "captcha"]                 # sin mutantes: al final
    r3 = _write_recipe()
    r3.requires_captcha = True
    RecipeRunner._inject_captcha(r3)
    assert [s.action for s in r3.steps][-2:] == ["captcha", "click"]           # antes del submit


def test_resume_start_rebobina_al_ultimo_goto_antes_del_primer_paso_no_hecho():
    r = Recipe("d").goto("https://a").fill("A", "x").goto("https://b").fill("B", "y")
    j = Journal("d", "q")
    assert RecipeRunner._resume_start(r, j) == 0                # nada hecho
    for i in range(3):
        j.record(i, "x", DONE)
    assert RecipeRunner._resume_start(r, j) == 2                # el goto de la página en curso


# --------------------------------------------------------------------------------------------------
# egreso HTTP: transporte directo y fast-path degradan, no rompen
# --------------------------------------------------------------------------------------------------
def test_try_transport_excepcion_o_none_cae_al_siguiente_peldano(monkeypatch):
    from talos import transport as TR
    from talos.recipe import Transport
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r", transport=Transport(method="GET", url="https://p/a", kind="json", map={"a": ["a"]}))
    monkeypatch.setattr(TR, "replay_transport", lambda *a, **k: (_ for _ in ()).throw(Boom("red")))
    assert rr._try_transport(rec, "1", {}) is None and rec.transport is not None       # error: se conserva
    monkeypatch.setattr(TR, "replay_transport", lambda *a, **k: None)
    assert rr._try_transport(rec, "1", {}) is None and rec.transport is not None


def test_try_transport_transitorio_conserva_y_permanente_descarta(monkeypatch):
    from talos import transport as TR
    from talos.recipe import Transport
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r", transport=Transport(method="GET", url="https://p/a", kind="json", map={"a": ["a"]}))
    res = types.SimpleNamespace(ok=False, transient=True, error="timeout", url="https://p/a", data=None,
                                status=0, body=b"", blocked=False)
    monkeypatch.setattr(TR, "replay_transport", lambda *a, **k: res)
    assert rr._try_transport(rec, "1", {}) is None and rec.transport is not None      # transitorio: se conserva
    res.transient = False
    assert rr._try_transport(rec, "1", {}) is None and rec.transport is None          # permanente: se re-aprende


def test_try_fast_path_excepcion_y_fallo_degradan_al_navegador(monkeypatch):
    from talos import fastpath as FP
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r")
    monkeypatch.setattr(FP, "http_extract", lambda *a, **k: (_ for _ in ()).throw(Boom("x")))
    assert rr._try_fast_path(rec, "1", {}) is None
    res = types.SimpleNamespace(ok=False, url="u", data=None, status=500, body=b"", blocked=True)
    monkeypatch.setattr(FP, "http_extract", lambda *a, **k: res)
    assert rr._try_fast_path(rec, "1", {}) is None


def test_http_entry_feedback_y_evidencia_best_effort(tmp_path, monkeypatch):
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r", start_url="https://p/x")
    monkeypatch.setattr(RecipeRunner, "_entry_url", lambda self, *a: (_ for _ in ()).throw(Boom("x")))
    assert rr._http_entry(rec, "1", {}, types.SimpleNamespace(url="https://p/y")) == "https://p/y"
    assert rr._http_entry(rec, "1", {}, object()) == ""
    rr._http_feedback("u", None)                                # sin respuesta: no-op
    # evidencia: sin cuerpo / sin captura / sin config → None; con captura que falla → None (no rompe el run)
    t = FakeTalos()
    rr2 = RecipeRunner(t)
    res = types.SimpleNamespace(body=b"x", url="https://p/y")
    assert rr2._http_evidence(rec, "1", types.SimpleNamespace(body=b"", url=""), "l", ".html") is None
    assert rr2._http_evidence(rec, "1", res, "l", ".html") is None                  # capture_evidence ausente
    t.capture_evidence = True
    assert rr2._http_evidence(rec, "1", res, "l", ".html") is None                  # sin config
    t.config = Config(storage_dir=tmp_path, evidence_dir=tmp_path / "ev")
    import talos.http as H
    monkeypatch.setattr(H, "http_capture", lambda *a, **k: (_ for _ in ()).throw(Boom("disco")))
    assert rr2._http_evidence(rec, "1", res, "l", ".html") is None


def test_throttle_signal_penaliza_recompensa_y_traga_errores():
    calls = []

    class Lim:
        def penalize(self, url):
            calls.append(("p", url))

        def reward(self, url):
            calls.append(("r", url))

    t = FakeTalos()
    rr = RecipeRunner(t)
    rr._throttle_signal("u", ok=True, blocked=False, captcha_hit=False)            # sin limitador: no-op
    t._rate_limiter = Lim()
    rr._throttle_signal("u", ok=False, blocked=True, captcha_hit=False)
    rr._throttle_signal("u", ok=True, blocked=False, captcha_hit=False)
    rr._throttle_signal("u", ok=False, blocked=False, captcha_hit=False)           # ni ok ni bloqueado: nada
    assert calls == [("p", "u"), ("r", "u")]

    class Malo:
        def penalize(self, url):
            raise Boom("x")

    t._rate_limiter = Malo()
    rr._throttle_signal("u", ok=False, blocked=True, captcha_hit=False)            # no propaga


def test_govern_rate_crawl_delay_y_robots_ilegible(monkeypatch):
    slept = []
    monkeypatch.setattr(time, "sleep", lambda s: slept.append(s))
    t = FakeTalos()
    t.config = Config(min_delay_ms=0, max_delay_ms=0)
    rr = RecipeRunner(t)
    t._rate_limiter = types.SimpleNamespace(wait=lambda url: 0.0)

    class Rob:
        def crawl_delay(self, url):
            return 2.0

    monkeypatch.setattr(RecipeRunner, "_robots", lambda self: Rob())
    rr._govern_rate("https://p/x", True)
    assert slept == [2.0]                                      # honra el crawl-delay declarado

    class Rob2:
        def crawl_delay(self, url):
            raise Boom("robots ilegible")

    monkeypatch.setattr(RecipeRunner, "_robots", lambda self: Rob2())
    slept.clear()
    rr._govern_rate("https://p/x", True)
    assert slept == []                                         # ilegible: no se inventa una espera


# --------------------------------------------------------------------------------------------------
# peldaño PDF y sombra de drift
# --------------------------------------------------------------------------------------------------
def test_extract_pdf_sin_pendientes_o_descarga_fallida_no_rellena_nada():
    t = FakeTalos(model=FakeModel({"a": "x"}))
    t.ocr = lambda b: "texto"
    rr = RecipeRunner(t)
    rec = Recipe("r", fields=[Field(name="a")])
    accum = {"a": "ya"}
    rr._extract_pdf(RPage(), rec, accum, {"field_rungs": {}})
    assert accum == {"a": "ya"}                                # nada pendiente
    page = RPage()
    page.context.request = types.SimpleNamespace(get=lambda url: (_ for _ in ()).throw(Boom("404")))
    accum2: dict = {}
    rr._extract_pdf(page, rec, accum2, {"field_rungs": {}})
    assert accum2 == {}                                        # sin PDF no se inventa el dato (RN-02)


def test_extract_pdf_rellena_solo_lo_que_falta_y_marca_el_peldano():
    t = FakeTalos(model=FakeModel({"a": "nuevo", "b": "pisaria"}))
    t.ocr = lambda b: "texto ocr"
    rr = RecipeRunner(t)
    rec = Recipe("r", fields=[Field(name="a"), Field(name="b")])
    page = RPage()
    page.context.request = types.SimpleNamespace(get=lambda url: types.SimpleNamespace(body=lambda: b"%PDF"))
    accum = {"a": None, "b": "ya-estaba"}
    meta = {"field_rungs": {}}
    rr._extract_pdf(page, rec, accum, meta)
    assert accum == {"a": "nuevo", "b": "ya-estaba"} and meta["field_rungs"] == {"a": "ocr"}


def test_shadow_check_sin_campos_o_con_fallo_no_tumba(monkeypatch):
    rr = RecipeRunner(FakeTalos())
    meta: dict = {}
    assert rr._shadow_check(RPage(), Recipe("r", fields=[Field(name="g", row_selector="tr")]), {}, meta) == []
    monkeypatch.setattr(R, "extract_fields", lambda *a, **k: (_ for _ in ()).throw(Boom("x")))
    assert rr._shadow_check(RPage(), Recipe("r", fields=[Field(name="a")]), {"a": "1"}, meta) == []
    assert "drift" not in meta


# --------------------------------------------------------------------------------------------------
# contratos de salida
# --------------------------------------------------------------------------------------------------
def test_check_contracts_listas_patron_invalido_y_blocked_when_roto():
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r", fields=[Field(name="l", pattern=r"^\d+$", many=True), Field(name="i", pattern="(", many=False),
                              Field(name="todo", pattern=r"^\d+$", many=True), Field(name="num", pattern="x")],
                 blocked_when="#bloqueo")
    accum = {"l": ["1", "x", "2"], "i": "abc", "todo": ["a", "b"], "num": 5}
    page = RPage()
    page.locator = lambda s: (_ for _ in ()).throw(Boom("selector"))
    meta: dict = {}
    c = rr._check_contracts(page, rec, accum, "", meta)
    assert accum["l"] == ["1", "2"]                            # los que violan se quitan
    assert accum["todo"] is None                               # todos violan → sin dato, no lista vacía
    assert accum["i"] is None                                  # patrón que no compila: no se verifica → sin dato (RN-02)
    assert accum["num"] == 5                                   # no-texto: no se evalúa
    assert set(c["pattern_violations"]) == {"l", "todo", "i"}
    assert c["blocked"] is None                                # blocked_when ilegible → «no se sabe»: la corrida no es ok


# --------------------------------------------------------------------------------------------------
# gate pre-submit y reconciliación
# --------------------------------------------------------------------------------------------------
def _trace(meta, **e):
    meta.setdefault("submitted", {}).setdefault("trace", []).append(e)


def test_submit_gate_razones_no_leer_no_aprueba():
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r", blocked_when="#b", submit_gate={"expect_before": "visible:#listo"})
    page = RPage(dom={"#b": [{"visible": True}]},
                 handlers={"checkValidity": False, "aria-invalid": Boom("pagina muerta")})
    g = rr._submit_gate(page, rec, {}, {})
    assert g["passed"] is False
    txt = " | ".join(g["reasons"])
    assert "checkValidity" in txt and "no se pudieron leer" in txt and "blocked_when visible" in txt
    assert "expect_before falso" in txt
    assert g["checks"]["blocked"] is True and g["checks"]["error_signals"] is None


def test_submit_gate_blocked_when_que_no_se_evalua_no_aprueba_y_errores_visibles():
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r", blocked_when="#b", submit_gate={"check_constraints": False})
    page = RPage(handlers={"aria-invalid": ["Cédula inválida", "otro", "tres", "cuatro"]})
    page.locator = lambda s: (_ for _ in ()).throw(Boom("x"))
    g = rr._submit_gate(page, rec, {}, {})
    assert not g["passed"] and g["checks"]["blocked"] is None
    assert any("no se pudo evaluar" in r for r in g["reasons"])
    assert any("señales de error visibles" in r and "tres" in r and "cuatro" not in r for r in g["reasons"])
    assert "constraints_ok" not in g["checks"]                 # check_constraints=False se respeta


def test_submit_gate_blocked_when_oculto_y_todo_limpio_pasa():
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r", blocked_when="#b")
    page = RPage(dom={"#b": [{"visible": False}]}, handlers={"checkValidity": True, "aria-invalid": []})
    g = rr._submit_gate(page, rec, {}, {})
    assert g["passed"] is True and "blocked" not in g["checks"]


def test_submit_gate_selector_sanado_por_llm_no_se_certifica():
    rr = RecipeRunner(FakeTalos())
    rec = Recipe("r").fill("c", "x", selector="#c")
    meta = {"selector_sources": {0: "healed"}}
    _trace(meta, idx=0, action="fill", target="c", selector="#c", value="x")
    page = RPage(dom={"#c": [{"visible": True, "value": "x"}]},
                 handlers={"checkValidity": None, "aria-invalid": []})
    g = rr._submit_gate(page, rec, {}, meta)
    assert g["passed"] is False and g["checks"]["healed"] == [0]
    assert RecipeRunner._healed_writes(rec, {"submitted": {"trace": [{"idx": 7}]}}) == []   # índice fuera de rango
    rec.steps[0].selector_origin = "healed"
    meta2 = {"submitted": {"trace": [{"idx": 0}]}}
    assert RecipeRunner._healed_writes(rec, meta2) == [0]       # cacheado como sanado y sin expect
    rec.steps[0].expect = {"kind": "value", "sel": "#c", "eq": "x"}
    assert RecipeRunner._healed_writes(rec, meta2) == []        # un expect positivo lo confía


def _loc_page(el: dict, sel="#c"):
    return RPage(dom={sel: [el]})


def test_reconcile_writeset_detecta_cascade_reset_y_perdona_lo_ilegible():
    rr = RecipeRunner(FakeTalos())
    meta: dict = {}
    _trace(meta, idx=0, action="fill", target="doc", selector="#c", value="123")
    _trace(meta, idx=1, action="press", target="k", selector="#c", value="Enter")      # PRESS: no se reconcilia
    _trace(meta, idx=2, action="upload", target="f", selector="#c", files=["a"])       # sin value ni echo
    _trace(meta, idx=3, action="fill", target="x", selector=None, value="9")           # sin selector
    _trace(meta, idx=4, action="fill", target="gone", selector="#nada", value="1")      # ya no existe
    page = _loc_page({"visible": True, "value": ""})                                    # blanqueado
    out = rr._reconcile_writeset(page, meta, {})
    assert [m["idx"] for m in out] == [0] and out[0]["want"] == "123" and out[0]["got"] == ""


def test_reconcile_writeset_widgets_fecha_y_frames():
    rr = RecipeRunner(FakeTalos())
    meta: dict = {}
    # checkbox: lo escrito "si" debe seguir marcado
    _trace(meta, idx=0, action="check", target="ok", selector="#k", value="si")
    # select: acepta value o etiqueta
    _trace(meta, idx=1, action="select", target="pais", selector="#s", value="Colombia")
    # contenteditable: se relee por inner_text
    _trace(meta, idx=2, action="fill", target="nota", selector="#n", value="hola")
    # date: tripleta
    _trace(meta, idx=3, action="date", target="f", selector="#d", value="2026-07-05", echo="2026-07-05",
           fmt="dd/mm/yyyy")
    # misma (selector, frame) dos veces: gana la ÚLTIMA escritura (relleno-corrección no falsa-cuarentena)
    _trace(meta, idx=4, action="fill", target="a", selector="#a", value="mal")
    _trace(meta, idx=5, action="fill", target="a", selector="#a", value="bien")
    page = RPage(dom={
        "#k": [{"visible": True, "checked": False, "eval": {"tag": "input", "type": "checkbox"}}],
        "#s": [{"visible": True, "value": "CO", "selected_label": "Colombia",
                "eval": {"tag": "select"}}],
        "#n": [{"visible": True, "text": "otra cosa", "eval": {"tag": "div", "editable": True}}],
        "#d": [{"visible": True, "value": "5/7/2026"}],
        "#a": [{"visible": True, "value": "bien"}],
    })
    out = rr._reconcile_writeset(page, meta, {})
    assert sorted(m["idx"] for m in out) == [0, 2]            # checkbox desmarcado y editable distinto; el resto ok


def test_reconcile_writeset_entrada_en_iframe_anidado_y_frame_root():
    rr = RecipeRunner(FakeTalos())
    meta: dict = {}
    _trace(meta, idx=0, action="fill", target="doc", selector="#c", value="1", frame=["#f1", "#f2"])
    page = RPage()
    chain = []

    class FL:
        def locator(self, sel):
            return FakeLocator(page, sel, [{"visible": True, "value": "1"}])

        def frame_locator(self, fsel):
            chain.append(fsel)
            return self

    page.frame_locator = lambda fsel: (chain.append(fsel), FL())[1]
    assert rr._reconcile_writeset(page, meta, {}) == []        # lista de frames → clave hashable, lee DENTRO
    assert chain == ["#f1", "#f2"]
    assert RecipeRunner._frame_root(page, None) is page


def test_step_root_espera_el_body_del_iframe_y_tolera_que_no_aparezca():
    rr = RecipeRunner(FakeTalos())

    class Body:
        def wait_for(self, **k):
            raise Boom("timeout")

    class FL:
        def locator(self, s):
            return types.SimpleNamespace(first=Body())

    page = RPage()
    page.frame_locator = lambda s: FL()
    root = rr._step_root(page, Step(action="fill", frame="#f"))
    assert isinstance(root, FL)                                # igual devuelve la raíz; el fallo real saldrá al actuar


def test_select_echo_ok_tolera_lecturas_que_fallan():
    class L1:
        def input_value(self):
            raise Boom("x")

        def evaluate(self, js):
            raise Boom("y")

    assert RecipeRunner._select_echo_ok(L1(), "A") == ("", False)          # ilegible no es éxito
    assert RecipeRunner._select_echo_ok(L1(), "") == ("", True)

    class L2(L1):
        def input_value(self):
            return "co"

        def evaluate(self, js):
            return "Colombia"

    assert RecipeRunner._select_echo_ok(L2(), "Colombia") == ("co", True)  # por etiqueta
    assert RecipeRunner._select_echo_ok(L2(), "CO") == ("co", True)        # por valor
    assert RecipeRunner._select_echo_ok(L2(), "Peru")[1] is False


def test_check_validity_y_error_signals_ilegibles_son_none():
    page = RPage(handlers={"checkValidity": Boom("x"), "aria-invalid": Boom("y")})
    assert RecipeRunner._check_validity(page, ["#a"]) is None
    assert RecipeRunner._error_signals(page) is None            # None ≠ [] : «no pude leer» no es «no hay errores»
    page2 = RPage(handlers={"checkValidity": None, "aria-invalid": None})
    assert RecipeRunner._check_validity(page2) is None and RecipeRunner._error_signals(page2) == []


def test_bad_params_patron_invalido_cuenta_como_malformado_y_param_ausente_se_ignora():
    rec = Recipe("r", param_patterns={"query": r"^\d{6,10}$", "otro": "(", "ausente": r"\d"})
    assert RecipeRunner._bad_params(rec, "12", {"otro": "x"}) == ["query", "otro"]   # f6: el inválido no se verifica
    assert RecipeRunner._bad_params(rec, "1234567", {}) == []
    assert RecipeRunner._bad_params(Recipe("r"), "x", {}) == []


def test_idem_key_con_placeholder_sin_resolver_falla_cerrado():
    rec = Recipe("r", submit_gate={"idempotency_key": "{cedula}:{periodo}"})
    with pytest.raises(ValueError):
        RecipeRunner._idem_key(rec, "1", {"cedula": "1"})       # nunca colapsa la clave
    k = RecipeRunner._idem_key(rec, "1", {"cedula": "1", "periodo": "2026"})
    assert "1:2026" in k


def test_eval_guard_ex_tres_estados(monkeypatch):
    rr = RecipeRunner(FakeTalos())
    page = RPage(dom={"#a": [{"visible": True}]}, url="https://p/ok")
    assert rr._eval_guard_ex(page, "visible:#a", {}) is True
    assert rr._eval_guard_ex(page, "absent:#zz", {}) is True
    assert rr._eval_guard_ex(page, "url:/ok", {}) is True
    assert rr._eval_guard_ex(page, "rara:forma", {}) is None            # desconocida → UNKNOWN (no fail-open en submit)
    page.locator = lambda s: (_ for _ in ()).throw(Boom("x"))
    assert rr._eval_guard_ex(page, "visible:#a", {}) is None            # error → UNKNOWN
    import talos.captcha.detector as D
    monkeypatch.setattr(D, "detect", lambda p: types.SimpleNamespace(present=True))
    assert rr._eval_guard_ex(page, "captcha", {}) is True
    assert rr._eval_guard(page, "captcha", {}) is True
    assert rr._eval_guard(page, "visible:#a", {}) is False              # error → False
    with pytest.raises(R._StepError):                                   # desconocida → falla (f6; strict_guards=False = True)
        rr._eval_guard(page, "rara", {})
    monkeypatch.setattr(D, "detect", lambda p: (_ for _ in ()).throw(Boom("x")))
    assert rr._eval_guard(page, "captcha", {}) is False


def test_eval_guard_url_visible_absent():
    rr = RecipeRunner(FakeTalos())
    page = RPage(dom={"#a": [{"visible": True}]}, url="https://p/resultado")
    assert rr._eval_guard(page, "url:/resultado", {}) is True
    assert rr._eval_guard(page, "url:/otra", {}) is False
    assert rr._eval_guard(page, "absent:#zz", {}) is True
    assert rr._eval_guard(page, "visible:#a", {}) is True
