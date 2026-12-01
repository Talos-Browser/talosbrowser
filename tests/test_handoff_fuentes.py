"""Relevo humano en la ruta ``Source`` y ante ``blocked_when`` (Chromium real, portal local en 127.0.0.1:0)."""
from __future__ import annotations

import pytest

from _handoff_util import portal
from test_handoff_real import _Humano, _SolverNada, _cfg, pytestmark  # noqa: F401  (pytestmark: salta sin Chromium)
from talos import RecipeRunner, Talos
from talos import handoff as _hand
from talos.browser import TalosBrowser
from talos.recipe import Field, Recipe, Step
from talos.sources.base import Source

_ENVIA_AL_RESOLVER = ("new MutationObserver(()=>{if(!document.getElementById('aviso'))document.forms[0].submit()})"
                      ".observe(document.body,{childList:true,subtree:true})")


class _Fuente(Source):
    """Portal con captcha: navigate llena el formulario SIN enviar; submit lo envía (portal sin captcha)."""
    name = "portal"

    def __init__(self, base, persona_envia=False):
        self.start_url = base + "/form"
        self.persona_envia = persona_envia
        self.submits = 0

    def navigate(self, page, query):
        page.goto(self.start_url)
        page.fill("#doc", query)
        if self.persona_envia:                 # simula a la persona que pulsa Enter apenas resuelve
            page.evaluate(_ENVIA_AL_RESOLVER)

    def submit(self, page):
        self.submits += 1
        page.click("#enviar")

    def extract(self, page):
        return {"estado": page.locator("#estado").text_content() if page.locator("#estado").count() else None}


def _talos_fuente(tmp_path, base, persona_envia=False, **kw):
    fuente = _Fuente(base, persona_envia)
    t = Talos(config=_cfg(tmp_path, **kw), sources=[fuente], solvers=[_SolverNada()])
    t.capture_evidence = False
    return t, fuente


def test_source_relevo_la_persona_resuelve_y_talos_envia(tmp_path):
    with portal() as (base, st):
        humano = _Humano()
        t, fuente = _talos_fuente(tmp_path, base, on_handoff=humano, human_handoff_timeout_s=60)
        r = t.run("portal", "DOC-1")
        humano.esperar()
        assert r.ok, r.error
        assert r.data == {"estado": "VIGENTE"}
        assert r.meta["captcha"]["solved"] is True and r.meta["captcha"]["reason"] == "relevo_humano"
        h = r.meta["handoffs"]
        assert len(h) == 1 and h[0]["ok"] is True and h[0]["how"] == "human" and "captcha sin resolver" in h[0]["asked"]
        assert "?t=" not in str(r.meta) and "http" not in str(h)
        assert fuente.submits == 1 and st["consultas"] == [("DOC-1", True)]


def test_source_relevo_la_persona_ya_envio_no_se_envia_dos_veces(tmp_path):
    with portal() as (base, st):
        humano = _Humano()
        t, fuente = _talos_fuente(tmp_path, base, persona_envia=True, on_handoff=humano, human_handoff_timeout_s=60)
        r = t.run("portal", "DOC-2")
        humano.esperar()
        assert r.ok, r.error
        assert r.data == {"estado": "VIGENTE"}
        assert fuente.submits == 0 and st["consultas"] == [("DOC-2", True)]


def test_source_relevo_vencido_o_apagado_falla_como_hoy(tmp_path):
    with portal() as (base, st):
        # apagado: idéntico a hoy (captcha sin resolver, sin envío, sin meta['handoffs'])
        t, fuente = _talos_fuente(tmp_path, base, human_handoff=None)
        r = t.run("portal", "DOC-3")
        assert not r.ok and r.meta["captcha"]["solved"] is False and "handoffs" not in r.meta
        assert fuente.submits == 0 and st["consultas"] == []
        # encendido y nadie atiende: vence, ok False, nada enviado
        t, fuente = _talos_fuente(tmp_path, base, human_handoff_timeout_s=2.0)
        r = t.run("portal", "DOC-4")
        assert not r.ok and r.meta["captcha"]["solved"] is False
        assert r.meta["handoffs"][0]["ok"] is False and r.meta["handoffs"][0]["how"] == "timeout"
        assert fuente.submits == 0 and st["consultas"] == []


# ---- blocked_when ------------------------------------------------------------------------------------------------
def _receta_bloqueo(base):
    """Termina en el desafío (``#aviso`` = el bloqueo); el campo es opcional porque se lee con el bloqueo puesto."""
    return Recipe(name="consulta", start_url=base + "/desafio", requires_captcha=False, blocked_when="#aviso",
                  steps=[Step(action="goto", url=base + "/desafio")],
                  fields=[Field(name="estado", selector="#ok", optional=True)])


def _talos_bloqueo(tmp_path, **kw):
    t = Talos(config=_cfg(tmp_path, **kw))
    t.capture_evidence = False
    return t


def test_blocked_when_la_persona_lo_despeja_y_la_corrida_sigue(tmp_path):
    with portal() as (base, st):
        humano = _Humano()
        t = _talos_bloqueo(tmp_path, on_handoff=humano, human_handoff_on_blocked=True, human_handoff_timeout_s=60)
        r = RecipeRunner(t).run(_receta_bloqueo(base), query="DOC-5")
        humano.esperar()
        assert r.ok, r.error
        assert r.meta["contract"]["blocked"] is False
        h = r.meta["handoffs"]
        assert len(h) == 1 and h[0]["ok"] is True and "blocked_when" in h[0]["asked"]


def test_blocked_when_la_persona_no_lo_despeja_falla_como_hoy(tmp_path):
    with portal() as (base, st):
        t = _talos_bloqueo(tmp_path, human_handoff_on_blocked=True, human_handoff_timeout_s=2.0)
        r = RecipeRunner(t).run(_receta_bloqueo(base), query="DOC-6")
        assert not r.ok and r.meta["contract"]["blocked"] is True
        assert r.meta["handoffs"][0]["ok"] is False and r.meta["handoffs"][0]["how"] == "timeout"


@pytest.mark.parametrize("kw", [dict(human_handoff_on_blocked=False), dict(human_handoff=None, human_handoff_on_blocked=True)],
                         ids=["flag_apagado", "sin_human_handoff"])
def test_blocked_when_sin_los_dos_flags_es_identico_a_hoy(tmp_path, kw):
    with portal() as (base, st):
        t = _talos_bloqueo(tmp_path, **kw)
        r = RecipeRunner(t).run(_receta_bloqueo(base), query="DOC-7")
        assert not r.ok and r.meta["contract"]["blocked"] is True and "handoffs" not in r.meta


def _gate(tmp_path, base, **kw):
    """Corre el gate pre-submit (la otra comprobación de ``blocked_when``) contra el desafío real."""
    humano = _Humano()
    timeout = kw.pop("timeout", 60)
    if timeout < 10:                          # nadie atiende
        humano = _Humano(lambda p: None)
    t = _talos_bloqueo(tmp_path, on_handoff=humano, human_handoff_timeout_s=timeout, **kw)
    runner = RecipeRunner(t)
    with TalosBrowser(t.config) as b, b.context(identity="cuenta_g") as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(base + "/desafio")
        meta: dict = {}
        with _hand.en_curso(b, "cuenta_g", page):
            gate = runner._submit_gate(page, _receta_bloqueo(base), {}, meta)
    humano.esperar()
    return gate, meta


def test_blocked_when_en_el_gate_la_persona_lo_despeja_y_el_gate_pasa(tmp_path):
    with portal() as (base, st):
        gate, meta = _gate(tmp_path, base, human_handoff_on_blocked=True)
        assert not any("blocked_when" in x for x in gate["reasons"]) and not gate["checks"].get("blocked")
        assert meta["handoffs"][0]["ok"] is True


def test_blocked_when_en_el_gate_sin_despejar_o_apagado_cuarentena_como_hoy(tmp_path):
    with portal() as (base, st):
        gate, meta = _gate(tmp_path, base, human_handoff_on_blocked=True, timeout=2.0)
        assert gate["checks"]["blocked"] is True and any("blocked_when visible" in x for x in gate["reasons"])
        assert meta["handoffs"][0]["ok"] is False
        gate, meta = _gate(tmp_path, base)
        assert gate["checks"]["blocked"] is True and "handoffs" not in meta
