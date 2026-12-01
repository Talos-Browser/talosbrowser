"""Cobertura del protocolo de submit (at-most-once) del runner: ramas de ``_do_submit`` y ``_confirm_submit``.

Se llama ``_do_submit`` directo con un ``SubmitLedger`` real en disco temporal. Cada prueba afirma el estado del
ledger, el desenlace (``submit_outcome``) y si el clic llegó a despacharse: un envío que no se pudo probar como
«no enviado» es AMBIGUO (cuarentena), nunca éxito ni reintento."""
from __future__ import annotations

import time
import types

import pytest
from _fakes import FakeLocator
from test_cobertura_runner import RPage, _talos, _write_recipe

from talos.journal import AMBIGUOUS, Journal
from talos.runner import RecipeRunner
from talos.submitledger import AMBIGUOUS as L_AMBIG
from talos.submitledger import COMMITTED as L_COMMIT
from talos.submitledger import INFLIGHT as L_INFLIGHT
from talos.submitledger import NONE as L_NONE
from talos.submitledger import LedgerLockError, SubmitLedger

_HANDLERS = {"checkValidity": True, "aria-invalid": []}


class _CL(FakeLocator):
    """Locator cuyo ``.first`` conserva el gancho de clic (el runner actúa sobre ``locator(sel).first``)."""

    @property
    def first(self):
        return _CL(self.page, self.selector, self._els[:1])

    def click(self):
        super().click()
        if self.page.on_click:
            self.page.on_click(self.selector)


class CPage(RPage):
    def locator(self, selector):
        return _CL(self, selector, self.dom.get(selector, []))


class _Sub:
    """Entorno para llamar ``_do_submit`` directo sobre una receta de escritura."""

    def __init__(self, tmp_path, recipe=None, dom=None, **gate):
        self.page = CPage(dom or {"#c": [{}], "#e": [{}]}, handlers=dict(_HANDLERS))
        self.recipe = recipe or _write_recipe()
        gate.setdefault("confirm_timeout_ms", 500)       # sin testigo/portal mudo no se espera los 20 s por defecto
        self.recipe.submit_gate = gate
        self.t = _talos(tmp_path)
        self.rr = RecipeRunner(self.t)
        self.ledger = SubmitLedger(tmp_path / "led.json")
        self.journal = Journal("w", "1")
        self.meta = {"selector_sources": {}, "field_rungs": {}, "captcha": None, "write_recipe": True}
        self.vals = {"query": "1"}
        try:
            self.key = RecipeRunner._idem_key(self.recipe, "1", self.vals)
        except ValueError:
            self.key = "x"

    def submit(self, *, dry_run=False, allow_mutation=True):
        i = next(k for k, s in enumerate(self.recipe.steps) if s.submit)
        return self.rr._do_submit(self.page, self.recipe, i, self.recipe.steps[i], self.vals, allow_mutation,
                                  self.meta, self.journal, None, self.ledger, dry_run, "1", {}, self.t)

    def clicked(self) -> bool:
        return ("click", "#e") in self.page.actions


def test_submit_captcha_pendiente_fallido_no_reclama_el_ledger_ni_despacha(tmp_path):
    e = _Sub(tmp_path)
    e.meta["captcha"] = {"solved": False, "reason": "ilegible"}
    res = e.submit()
    assert res.ok is False and "submit NO despachado" in res.error
    assert e.meta["submit_outcome"] == "failed_not_sent"
    assert e.ledger.state(e.key) == L_NONE                             # nada reclamado: seguro reintentar
    assert not e.clicked()


def test_submit_idem_key_invalida_cuarentena_sin_enviar(tmp_path):
    e = _Sub(tmp_path, idempotency_key="{cedula}:{periodo}")
    res = e.submit()
    assert res.quarantined is True and "idempotency_key inválida" in res.error
    assert not e.clicked()


def test_submit_testigo_no_evaluable_cuarentena_y_testigo_presente_salta(tmp_path):
    e = _Sub(tmp_path, expect_after="forma-rara:x")                     # forma desconocida → UNKNOWN
    res = e.submit()
    assert res.quarantined is True and "no evaluable" in res.error
    e2 = _Sub(tmp_path, dom={"#c": [{}], "#e": [{}], "#ok": [{}]}, expect_after="visible:#ok")
    assert e2.submit() is None                                          # ya hecho → no se vuelve a enviar
    assert e2.meta["submit_outcome"] == "already_done"
    assert e2.ledger.state(e2.key) == L_COMMIT
    assert not e2.clicked()


@pytest.mark.parametrize("previo", [L_INFLIGHT, L_AMBIG])
def test_submit_previo_sin_confirmar_es_ambiguo_y_no_reenvia(tmp_path, previo):
    e = _Sub(tmp_path)
    e.ledger.claim(e.key, allowed_from=(L_NONE,))
    if previo == L_AMBIG:
        e.ledger.mark_ambiguous(e.key, reason="crash")
    res = e.submit()
    assert res.ambiguous is True and "NO reenviar a ciegas" in res.error
    assert not e.clicked()
    assert e.ledger.state(e.key) == previo                              # el estado previo no se toca


def test_submit_previo_sin_confirmar_se_reconcilia_si_el_testigo_esta_ahora(tmp_path, monkeypatch):
    e = _Sub(tmp_path, expect_after="visible:#ok")
    e.ledger.claim(e.key, allowed_from=(L_NONE,))
    estados = iter([False, True])           # 1ª lectura (skip_when): aún no; 2ª (reconciliar el inflight): ya está
    monkeypatch.setattr(e.rr, "_eval_guard_ex", lambda *a, **k: next(estados))
    assert e.submit() is None
    assert e.meta["submit_outcome"] == "already_done" and e.ledger.state(e.key) == L_COMMIT
    assert not e.clicked()


def test_submit_ledger_ya_committed_salta(tmp_path):
    e = _Sub(tmp_path)
    e.ledger.claim(e.key)
    e.ledger.mark_committed(e.key, receipt="r")
    assert e.submit() is None and e.meta["submit_outcome"] == "already_done"
    assert not e.clicked()


def test_submit_force_resubmit_reclama_desde_inflight_y_envia(tmp_path):
    e = _Sub(tmp_path, expect_after="visible:#ok")
    e.ledger.claim(e.key)                                               # inflight previo sin confirmar
    e.meta["force_resubmit"] = True
    e.page.on_click = lambda sel: e.page.dom.update({"#ok": [{}]})      # el portal confirma tras el clic
    assert e.submit() is None
    assert e.clicked()
    assert e.meta["submit_outcome"] == "committed" and e.ledger.state(e.key) == L_COMMIT


def test_submit_gate_rojo_cuarentena_sin_reclamar(tmp_path):
    e = _Sub(tmp_path)
    e.page.handlers["aria-invalid"] = ["campo inválido"]
    res = e.submit()
    assert res.quarantined is True and res.error.startswith("cuarentena: gate:")
    assert e.ledger.state(e.key) == L_NONE
    assert not e.clicked()


def test_submit_sin_exclusividad_del_ledger_es_ambiguo_fail_closed(tmp_path, monkeypatch):
    e = _Sub(tmp_path)

    def _sin_lock(*a, **k):
        raise LedgerLockError("sin lock")

    monkeypatch.setattr(e.ledger, "claim", _sin_lock)
    res = e.submit()
    assert res.ambiguous is True and "lock del ledger" in res.error
    assert not e.clicked()


def test_submit_carrera_perdida_nunca_libera_el_claim_del_ganador(tmp_path, monkeypatch):
    e = _Sub(tmp_path)
    monkeypatch.setattr(e.ledger, "claim", lambda *a, **k: (L_COMMIT, False))
    assert e.submit() is None and e.meta["submit_outcome"] == "already_done"
    e2 = _Sub(tmp_path)
    liberado = []
    monkeypatch.setattr(e2.ledger, "claim", lambda *a, **k: (L_INFLIGHT, False))
    monkeypatch.setattr(e2.ledger, "mark_not_sent", lambda *a, **k: liberado.append(1))
    res = e2.submit()
    assert res.ambiguous is True and "OTRO proceso" in res.error
    assert liberado == []                           # borrar el inflight ajeno re-armaría el doble envío
    assert not e2.clicked()


def test_submit_fallo_antes_de_despachar_libera_el_ledger_y_es_seguro_reintentar(tmp_path, monkeypatch):
    e = _Sub(tmp_path)

    def _revienta_antes(*a, **k):
        raise RuntimeError("no se pudo ni resolver el elemento")       # sin marcar _submit_dispatched

    monkeypatch.setattr(e.rr, "_exec_submit_click", _revienta_antes)
    res = e.submit()
    assert res.ok is False and "NO despachado (seguro reintentar)" in res.error
    assert e.meta["submit_outcome"] == "failed_not_sent" and e.ledger.state(e.key) == L_NONE
    assert e.journal.records[-1].status == "failed"


def test_submit_con_boton_inexistente_es_ambiguo_por_doctrina_no_not_sent(tmp_path):
    # Un clic cuyo elemento no se halla queda marcado como despachado: un falso ambiguo cuesta una revisión manual,
    # un falso «no enviado» radicaría el trámite dos veces. El ledger conserva el inflight.
    e = _Sub(tmp_path, dom={"#c": [{}]})
    res = e.submit()
    assert res.ok is False and res.ambiguous is True
    assert e.meta["submit_outcome"] == "uncertain" and e.ledger.state(e.key) == L_AMBIG
    assert "_submitting" not in e.meta


def test_submit_fallo_posterior_al_despacho_es_ambiguo_y_no_se_libera(tmp_path, monkeypatch):
    e = _Sub(tmp_path)

    def _click_y_revienta(*a, **k):
        e.meta["_submit_dispatched"] = True
        raise TimeoutError("verificación post-click")

    monkeypatch.setattr(e.rr, "_exec_submit_click", _click_y_revienta)
    res = e.submit()
    assert res.ambiguous is True and "NO reintentar" in res.error
    assert e.meta["submit_outcome"] == "uncertain" and e.ledger.state(e.key) == L_AMBIG   # JAMÁS «no enviado»
    assert e.journal.records[-1].status == AMBIGUOUS


def test_submit_sin_testigo_declarado_queda_ambiguo_aunque_el_clic_salio(tmp_path):
    e = _Sub(tmp_path)
    res = e.submit()
    assert e.clicked() and res.ambiguous is True
    assert "sin confirmar" in res.error and e.ledger.state(e.key) == L_AMBIG


def test_submit_confirmado_marca_committed_y_el_captcha_pendiente_se_acepta(tmp_path):
    e = _Sub(tmp_path, expect_after="visible:#ok")
    e.page.on_click = lambda sel: e.page.dom.update({"#ok": [{}]})
    e.meta["captcha"] = {"pending": True, "solved": False, "answer": "abc"}
    assert e.submit() is None
    assert e.meta["submit_outcome"] == "committed" and e.ledger.state(e.key) == L_COMMIT
    assert e.meta["captcha"]["solved"] is True                          # el testigo confirma también el captcha


def test_submit_dry_run_y_certificacion_no_envian(tmp_path):
    e = _Sub(tmp_path)
    assert e.submit(dry_run=True) is None
    assert e.meta["submit_outcome"] == "staged" and e.meta["dry_run"] is True
    assert e.ledger.state(e.key) == L_NONE and not e.clicked()
    ec = _Sub(tmp_path)
    ec.meta["certifying"] = True
    assert ec.submit() is None and ec.meta["cert_ok"] is True and not ec.clicked()
    ec2 = _Sub(tmp_path)
    ec2.meta["certifying"] = True
    ec2.page.handlers["aria-invalid"] = ["x"]
    res = ec2.submit()
    assert res.quarantined is True and "recipe_uncertified" in res.error


def test_confirm_submit_sin_testigo_none_popup_y_navegador_muerto():
    rr = RecipeRunner(types.SimpleNamespace())
    r = _write_recipe()
    step = r.steps[-1]
    assert rr._confirm_submit(RPage(), r, step, {}) is None             # sin testigo no se afirma nada
    r.submit_gate = {"expect_after": "visible:#ok", "confirm_timeout_ms": 500}
    principal = CPage({})
    popup = CPage({"#ok": [{}]})
    principal.context = types.SimpleNamespace(pages=[principal, popup])
    assert rr._confirm_submit(principal, r, step, {}) == "popup"        # recibo en target=_blank
    muerta = CPage({})

    def _cerrado(ms):
        raise RuntimeError("Target closed")

    muerta.wait_for_timeout = _cerrado
    assert rr._confirm_submit(muerta, r, step, {}) is None              # navegador muerto → no confirmado
    t0 = time.monotonic()
    assert rr._confirm_submit(CPage({}), r, step, {}) is None           # vence el plazo (mín. 0,5 s) sin confirmar
    assert time.monotonic() - t0 >= 0.4
