"""Cobertura del bucle principal de ``RecipeRunner._run_impl`` (guardas, fallos de paso, cuarentena previa a navegar,
watchdog, tracing, extracción final y telemetría) con un navegador falso de un solo uso.

Cada prueba afirma el RESULTADO observable (RN-02: un fallo nunca es éxito; un dato no hallado es ``None``), no solo
que la línea corra. Sin Chromium, sin red."""
from __future__ import annotations

import types
from pathlib import Path

import pytest
from _fakes import FakeCaptcha
from test_cobertura_runner import CPage, _Ctx, _install_browser, _talos, _write_recipe

from talos import runner as R
from talos.journal import FAILED, QUARANTINED, SKIPPED
from talos.recipe import Recipe
from talos.runner import RecipeRunner


def _lectura(**kw) -> Recipe:
    r = Recipe("lec", start_url="https://p/x", **kw)
    r.goto("https://p/x")
    r.add_field("dato", "el dato", selector="#d", optional=False)
    return r


def _dom(**extra):
    d = {"#d": [{"text": "VALOR"}]}
    d.update(extra)
    return d


def _estados(res):
    return [(s.index, s.status) for s in res.journal.records]


# --------------------------------------------------------------------------------------------------
# guardas when / skip_when y pasos que fallan
# --------------------------------------------------------------------------------------------------
def test_when_falso_y_skip_when_verdadero_saltan_el_paso_sin_ejecutarlo(monkeypatch, tmp_path):
    page = CPage(_dom(**{"#ya": [{"text": "hecho"}], "#a": [{}], "#b": [{}]}))
    _install_browser(monkeypatch, page)
    r = _lectura()
    r.click("A", selector="#a", when="visible:#no-existe")          # guarda falsa → SKIP
    r.click("B", selector="#b", skip_when="visible:#ya")            # ya hecho → SKIP
    res = RecipeRunner(_talos(tmp_path)).run(r, "q")
    assert res.ok is True and res.data == {"dato": "VALOR"}
    assert [a for a in page.actions if a[0] == "click"] == []        # ningún clic se despachó
    est = dict(_estados(res))
    assert est[1] == SKIPPED and est[2] == SKIPPED
    errs = [s.error for s in res.journal.records]
    assert "when=false" in errs and any("skip_when" in (e or "") for e in errs)


def test_paso_que_falla_aborta_con_error_y_evidencia_y_no_es_exito(monkeypatch, tmp_path):
    page = CPage(_dom())                                             # '#falta' no existe → el clic revienta
    _install_browser(monkeypatch, page)
    r = _lectura()
    r.click("Falta", selector="#falta")
    r.add_field("otro", "otro", selector="#o")
    t = _talos(tmp_path)
    t.capture_evidence = True
    res = RecipeRunner(t).run(r, "q")
    assert res.ok is False and res.error                              # un fallo NUNCA es éxito
    assert res.evidence is not None and res.evidence.sha256           # evidencia del error
    assert dict(_estados(res))[1] == FAILED
    assert res.meta.get("watchdog_kill") is None


def test_paso_opcional_o_on_fail_skip_se_registra_skipped_y_sigue(monkeypatch, tmp_path):
    page = CPage(_dom())
    _install_browser(monkeypatch, page)
    r = _lectura()
    r.click("Falta", selector="#falta", optional=True)
    r.click("Falta2", selector="#falta2", on_fail="skip")
    res = RecipeRunner(_talos(tmp_path)).run(r, "q")
    assert res.ok is True and res.data == {"dato": "VALOR"}           # siguió y extrajo
    est = dict(_estados(res))
    assert est[1] == SKIPPED and est[2] == SKIPPED


def test_campo_obligatorio_no_hallado_es_none_y_no_ok(monkeypatch, tmp_path):
    _install_browser(monkeypatch, CPage({}))
    res = RecipeRunner(_talos(tmp_path)).run(_lectura(), "q")
    assert res.ok is False and res.data["dato"] is None               # RN-02: None, nunca inventado
    assert "obligatorios" in res.error


def test_require_data_sin_ningun_campo_hallado_no_es_exito(monkeypatch, tmp_path):
    _install_browser(monkeypatch, CPage({}))
    r = Recipe("lec", start_url="https://p/x", require_data=True)
    r.goto("https://p/x")
    r.add_field("dato", "x", selector="#d")                           # opcional y no hallado
    res = RecipeRunner(_talos(tmp_path)).run(r, "q")
    assert res.ok is False and "require_data" in res.error


# --------------------------------------------------------------------------------------------------
# reconciliación del write-set antes de navegar (cuarentena SIN enviar)
# --------------------------------------------------------------------------------------------------
def test_page_reconcile_con_diferencias_cuarentena_antes_de_navegar(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#e": [{}]})
    _install_browser(monkeypatch, page)
    r = Recipe("w", start_url="https://p/x")
    r.goto("https://p/x").fill("c", "{query}", selector="#c")
    r.goto("https://p/otra", nav=True)
    r.click("Enviar", selector="#e", submit=True)
    rr = RecipeRunner(_talos(tmp_path))
    llamadas = []
    # el 1er GOTO no tiene nada que reconciliar; el 2º (nav) encuentra el campo blanqueado
    monkeypatch.setattr(rr, "_reconcile_writeset", lambda *a, **k: (
        llamadas.append(1), [] if len(llamadas) == 1 else [{"target": "Cédula", "sel": "#c"}])[1])
    t = rr.talos
    t.capture_evidence = True
    res = rr.run(r, "1", submit_ledger=tmp_path / "led")
    assert res.ok is False and res.quarantined is True
    assert "page-reconcile" in res.journal.records[-1].error and "Cédula" in res.error
    assert res.meta["page_reconcile_mismatch"][0]["sel"] == "#c"
    assert res.evidence is not None
    assert ("click", "#e") not in page.actions                         # el envío NO se despachó
    assert page.url == "https://p/x" and len(llamadas) == 2            # y no navegó a la página siguiente
    assert dict(_estados(res))[2] == QUARANTINED


def test_ledger_corrupto_o_ausente_en_escritura_falla_cerrado(monkeypatch, tmp_path):
    _install_browser(monkeypatch, CPage({}))
    rr = RecipeRunner(_talos(tmp_path))
    sin = rr.run(_write_recipe(), "1")
    assert sin.ok is False and "submit_ledger" in sin.error
    malo = tmp_path / "malo.jsonl"
    malo.write_text("esto no es json\n{", encoding="utf-8")
    res = rr.run(_write_recipe(), "1", submit_ledger=malo)
    assert res.ok is False and "corrupto" in res.error and "NO se envía" in res.error


def test_require_proxy_sin_proxy_falla_cerrado_antes_de_abrir_el_navegador(monkeypatch, tmp_path):
    _install_browser(monkeypatch, CPage({}), enter_exc=AssertionError("no debe abrirse el navegador"))
    res = RecipeRunner(_talos(tmp_path, require_proxy=True)).run(_lectura(), "q")
    assert res.ok is False and "require_proxy" in res.error


def test_parametros_declarados_faltantes_no_navegan(monkeypatch, tmp_path):
    _install_browser(monkeypatch, CPage({}), enter_exc=AssertionError("no debe abrirse el navegador"))
    r = _lectura()
    r.params = ["cedula"]
    res = RecipeRunner(_talos(tmp_path)).run(r, "q")
    assert res.ok is False and "cedula" in res.error


def test_robots_que_prohibe_corta_antes_del_navegador(monkeypatch, tmp_path):
    _install_browser(monkeypatch, CPage({}), enter_exc=AssertionError("no debe abrirse el navegador"))
    rr = RecipeRunner(_talos(tmp_path))
    rr._robots_checker = types.SimpleNamespace(proxy=None, can_fetch=lambda u: False)
    res = rr.run(_lectura(), "q", respect_robots=True)
    assert res.ok is False and "robots.txt prohíbe" in res.error and res.meta["robots"] == "disallow"


# --------------------------------------------------------------------------------------------------
# watchdog, tracing y telemetría
# --------------------------------------------------------------------------------------------------
class _WD:
    """Doble de _Watchdog: registra el ciclo de vida y simula que ya disparó."""
    instancias: list = []

    def __init__(self, budget_s):
        self.budget_s, self.fired, self.profile_marker = budget_s, True, ""
        self.started = self.cancelled = 0
        _WD.instancias.append(self)

    def start(self):
        self.started += 1

    def cancel(self):
        self.cancelled += 1


def test_watchdog_disparado_reporta_el_corte_y_siempre_se_cancela(monkeypatch, tmp_path):
    _WD.instancias.clear()
    monkeypatch.setattr(R, "_Watchdog", _WD)
    page = CPage(_dom())
    _install_browser(monkeypatch, page)
    r = _lectura()
    r.click("Falta", selector="#falta")                               # revienta → rama del watchdog
    res = RecipeRunner(_talos(tmp_path)).run(r, "q", item_budget_s=5)
    wd = _WD.instancias[0]
    assert res.ok is False and res.meta["watchdog_kill"] is True
    assert "watchdog: presupuesto 5s excedido" in res.error
    assert wd.started == 1 and wd.cancelled >= 1                       # timer cancelado pase lo que pase
    assert wd.profile_marker                                           # el marcador se fijó ANTES de arrancar


def test_watchdog_se_cancela_aunque_el_navegador_reviente_al_abrir(monkeypatch, tmp_path):
    _WD.instancias.clear()
    monkeypatch.setattr(R, "_Watchdog", _WD)
    _install_browser(monkeypatch, CPage({}), enter_exc=RuntimeError("no abre"))
    with pytest.raises(RuntimeError):
        RecipeRunner(_talos(tmp_path)).run(_lectura(), "q", item_budget_s=5)
    assert _WD.instancias[0].cancelled >= 1                            # sin esto el timer mataría al ítem siguiente


def test_watchdog_sin_marcador_de_perfil_sigue_y_no_lanza(monkeypatch, tmp_path):
    _WD.instancias.clear()
    monkeypatch.setattr(R, "_Watchdog", _WD)
    import talos.browser as B

    def _boom(*a, **k):
        raise OSError("sin perfil")

    monkeypatch.setattr(B, "profile_path", _boom)
    _install_browser(monkeypatch, CPage(_dom()))
    res = RecipeRunner(_talos(tmp_path)).run(_lectura(), "q", item_budget_s=5)
    assert res.ok is True and _WD.instancias[0].profile_marker == ""   # marcador vacío = el kill se abstiene


class _Tracing:
    def __init__(self, start_exc=None, stop_exc=None):
        self.start_exc, self.stop_exc, self.stops = start_exc, stop_exc, []

    def start(self, **k):
        if self.start_exc:
            raise self.start_exc

    def stop(self, **k):
        self.stops.append(k.get("path"))
        if self.stop_exc:
            raise self.stop_exc


def _ctx_con_tracing(page, tracing):
    ctx = _Ctx(page)
    ctx.tracing = tracing
    return ctx


def test_trace_guarda_el_zip_dentro_de_evidence_dir_con_nombre_saneado(monkeypatch, tmp_path):
    page = CPage(_dom())
    tr = _Tracing()
    _install_browser(monkeypatch, page, _ctx_con_tracing(page, tr))
    r = _lectura()
    r.name = "../../malo/nombre"                                       # dato no confiable
    t = _talos(tmp_path, trace=True)
    res = RecipeRunner(t).run(r, "q")
    assert res.ok is True and len(tr.stops) == 1
    zip_path = Path(res.meta["trace"])
    assert zip_path == Path(tr.stops[0])
    assert (tmp_path / "ev").resolve() in zip_path.parents             # nunca escapa de evidence_dir
    assert ".." not in zip_path.name and "/" not in zip_path.name.replace("\\", "/")


def test_trace_no_disponible_o_que_falla_al_cerrar_no_tumba_la_corrida(monkeypatch, tmp_path):
    page = CPage(_dom())
    _install_browser(monkeypatch, page, _ctx_con_tracing(page, _Tracing(start_exc=RuntimeError("sin trace"))))
    res = RecipeRunner(_talos(tmp_path, trace=True)).run(_lectura(), "q")
    assert res.ok is True and "trace" not in res.meta                  # start falló → no se intenta parar
    page2 = CPage(_dom())
    _install_browser(monkeypatch, page2, _ctx_con_tracing(page2, _Tracing(stop_exc=RuntimeError("stop"))))
    res2 = RecipeRunner(_talos(tmp_path, trace=True)).run(_lectura(), "q")
    assert res2.ok is True and "trace" not in res2.meta                # stop falló → tampoco se anuncia un zip


def test_telemetria_de_la_corrida_elapsed_llm_y_recursos_bloqueados(monkeypatch, tmp_path):
    from talos.resource_block import ResourceBlocker

    class _Modelo:
        def __init__(self):
            self.reset = 0

        def reset_usage(self):
            self.reset += 1

        def usage(self):
            return {}

    page = CPage(_dom())
    page.route = lambda pat, h: page.actions.append(("route", pat))
    ctx = _Ctx(page)
    ctx.talos_resource_blocker = ResourceBlocker({"image"})
    _install_browser(monkeypatch, page, ctx)
    rr = RecipeRunner(_talos(tmp_path))
    modelo = _Modelo()
    monkeypatch.setattr(rr, "_instrumented_models", lambda: [modelo])
    monkeypatch.setattr(rr, "_merge_usage", staticmethod(lambda ms: {"calls": 7}))
    res = rr.run(_lectura(), "q", page_hook=lambda p: p.actions.append(("hook",)))
    assert res.meta["llm"] == {"calls": 7} and modelo.reset == 1
    assert isinstance(res.meta["elapsed_ms"], int) and "blocked_resources" in res.meta
    # con page_hook, el MISMO bloqueador se registra en la página DESPUÉS del hook (precedencia de rutas)
    assert [a[0] for a in page.actions][:3] == ["hook", "route", "goto"]


def test_reset_usage_que_falla_no_impide_la_corrida(monkeypatch, tmp_path):
    class _Malo:
        def reset_usage(self):
            raise RuntimeError("x")

    _install_browser(monkeypatch, CPage(_dom()))
    rr = RecipeRunner(_talos(tmp_path))
    monkeypatch.setattr(rr, "_instrumented_models", lambda: [_Malo()])
    monkeypatch.setattr(rr, "_merge_usage", staticmethod(lambda ms: {}))
    assert rr.run(_lectura(), "q").ok is True


def test_block_resources_con_contexto_ajeno_registra_el_bloqueador_por_pagina(monkeypatch, tmp_path):
    page = CPage(_dom())
    rutas = []
    page.route = lambda pat, h: rutas.append((pat, h))
    _install_browser(monkeypatch, page)                                 # _Ctx sin talos_resource_blocker
    res = RecipeRunner(_talos(tmp_path, block_resources=("image", "font"))).run(_lectura(), "q")
    assert res.ok is True and len(rutas) == 1 and rutas[0][0] == "**/*"
    assert "blocked_resources" in res.meta


# --------------------------------------------------------------------------------------------------
# extracción final: PDF, paginación, sombra, aprendizaje del transporte, throttle
# --------------------------------------------------------------------------------------------------
def test_extraccion_final_encadena_pdf_paginacion_sombra_y_throttle(monkeypatch, tmp_path):
    _install_browser(monkeypatch, CPage(_dom()))
    llamadas = []
    rr = RecipeRunner(_talos(tmp_path))
    rr.talos.ocr = object()
    rr.talos.model = object()
    monkeypatch.setattr(rr, "_extract_pdf", lambda *a, **k: llamadas.append("pdf"))
    monkeypatch.setattr(rr, "_crawl_pages", lambda *a, **k: llamadas.append("crawl"))
    monkeypatch.setattr(rr, "_shadow_check", lambda *a, **k: llamadas.append("sombra"))
    monkeypatch.setattr(rr, "_govern_rate", lambda *a, **k: llamadas.append("ritmo"))
    r = _lectura()
    r.result_is_pdf = True
    r.pagination = {"next_selector": "#sig", "max_pages": 2}
    res = rr.run(r, "q", shadow_rate=1.0, throttle=True)
    assert res.ok is True
    assert llamadas == ["ritmo", "pdf", "crawl", "sombra"]


def test_aprende_el_transporte_solo_en_lectura_ok(monkeypatch, tmp_path):
    import talos.transport as T

    class _Tap:
        def install(self, page):
            page.actions.append(("tap",))

    monkeypatch.setattr(T, "XhrTap", _Tap)
    visto = []
    rr = RecipeRunner(_talos(tmp_path, learn_transport=True))
    monkeypatch.setattr(rr, "_maybe_learn_transport", lambda *a, **k: visto.append(a[0].name))
    p1 = CPage(_dom())
    _install_browser(monkeypatch, p1)
    assert rr.run(_lectura(), "q").ok is True
    assert ("tap",) in p1.actions and visto == ["lec"]                 # lectura ok → aprende
    visto.clear()
    p2 = CPage({})
    _install_browser(monkeypatch, p2)
    assert rr.run(_lectura(), "q").ok is False
    assert visto == []                                                 # una corrida NO ok jamás aprende


def test_escritura_no_instala_el_tap_de_transporte(monkeypatch, tmp_path):
    import talos.transport as T

    class _Tap:
        def install(self, page):
            raise AssertionError("no debe aprenderse el POST de radicación")

    monkeypatch.setattr(T, "XhrTap", _Tap)
    page = CPage({"#c": [{}], "#e": [{}]})
    _install_browser(monkeypatch, page)
    res = RecipeRunner(_talos(tmp_path, learn_transport=True)).run(
        _write_recipe(), "1", submit_ledger=tmp_path / "l", dry_run=True)
    assert res.meta.get("submit_outcome") != "committed"


def test_maybe_learn_transport_aprende_y_degrada_si_falla(monkeypatch, caplog):
    import talos.transport as T
    rr = RecipeRunner(types.SimpleNamespace())
    rec = Recipe("t")
    tap = types.SimpleNamespace(harvest=lambda: ["x"])
    marcador = types.SimpleNamespace(url="https://api/x")
    monkeypatch.setattr(T, "learn_transport", lambda *a, **k: marcador)
    rr._maybe_learn_transport(rec, tap, {"a": 1}, None, "q")
    assert rec.transport is marcador                                    # viaja en updated_recipe

    def _boom(*a, **k):
        raise RuntimeError("no aprende")

    rec2 = Recipe("t2")
    monkeypatch.setattr(T, "learn_transport", _boom)
    rr._maybe_learn_transport(rec2, tap, {}, {}, "q")                    # nunca rompe el run
    assert rec2.transport is None


def test_seal_evidence_delega_en_provenance(monkeypatch):
    import talos.provenance as P
    visto = {}
    monkeypatch.setattr(P, "seal_evidence", lambda t, ev, meta=None: visto.update(ev=ev, meta=meta))
    rr = RecipeRunner(types.SimpleNamespace())
    rr._seal_evidence(Recipe("r"), "q", "EV", True)
    assert visto["ev"] == "EV" and visto["meta"] == {"recipe": "r", "query": "q", "ok": True}


# --------------------------------------------------------------------------------------------------
# captcha explícito que falla: nada más se pulsa y no es éxito
# --------------------------------------------------------------------------------------------------
def test_captcha_no_resuelto_corta_la_corrida_y_en_escritura_no_despacha(monkeypatch, tmp_path):
    page = CPage({"#c": [{}], "#e": [{}]})
    _install_browser(monkeypatch, page)
    t = _talos(tmp_path)
    t.captcha = FakeCaptcha({"solved": False, "reason": "ilegible", "attempts": 3})
    r = _write_recipe()
    r.steps.insert(2, R.Step(action="captcha"))
    res = RecipeRunner(t).run(r, "1", submit_ledger=tmp_path / "l")
    assert res.ok is False and "captcha no resuelto (ilegible)" in res.error
    assert "submit NO despachado" in res.error and res.captcha_attempts == 3
    assert res.meta["submit_outcome"] == "failed_not_sent"
    assert ("click", "#e") not in page.actions
