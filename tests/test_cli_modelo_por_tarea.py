"""CLI: proveedor (openai | anthropic) y un modelo distinto por tarea (explore, describe). Sin red ni SDK: los
constructores se reemplazan por registradores."""
from __future__ import annotations

import pytest

from talos import cli

_VARS = ("MODEL", "BASE_URL", "API_KEY", "PROVIDER", "REASONING_EFFORT")


class _Reg:
    def __init__(self, *a, **kw):
        self.a, self.kw = a, kw


class _OpenAI(_Reg):
    pass


class _Claude(_Reg):
    pass


@pytest.fixture(autouse=True)
def entorno(monkeypatch):
    for rol in ("", "EXPLORE_", "DESCRIBE_"):
        for v in _VARS:
            monkeypatch.delenv(f"TALOS_{rol}{v}", raising=False)
    for v in ("FIREWORKS_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr("talos.models.openai_compat.OpenAICompatModel", _OpenAI)
    monkeypatch.setattr("talos.models.anthropic_model.AnthropicModel", _Claude)
    return monkeypatch


def test_sin_variables_nuevas_el_comportamiento_es_el_de_siempre(entorno):
    entorno.setenv("TALOS_API_KEY", "k-sintetica")
    for rol in (None, "EXPLORE", "DESCRIBE"):
        m = cli._model_from_env(rol)
        assert isinstance(m, _OpenAI)
        assert m.a == ("accounts/fireworks/models/qwen3-235b-a22b", "https://api.fireworks.ai/inference/v1")
        assert m.kw == {"api_key": "k-sintetica", "extract_reasoning_effort": "none"}


def test_sin_clave_openai_aborta_y_anthropic_no(entorno):
    with pytest.raises(SystemExit, match="API key"):
        cli._model_from_env("EXPLORE")
    entorno.setenv("TALOS_EXPLORE_PROVIDER", "anthropic")
    m = cli._model_from_env("EXPLORE")                      # la clave la resuelve el SDK del entorno
    assert isinstance(m, _Claude) and m.kw["api_key"] is None


def test_claude_por_prefijo_del_modelo_sin_base_url(entorno):
    entorno.setenv("TALOS_MODEL", "claude-opus-5-5")
    m = cli._model_from_env()
    assert isinstance(m, _Claude)
    assert m.kw == {"model": "claude-opus-5-5", "api_key": None, "base_url": None, "effort": "low",
                    "fallbacks": "default"}


def test_claude_con_base_url_sigue_siendo_openai_compatible(entorno):
    entorno.setenv("TALOS_MODEL", "claude-opus-5-5")
    entorno.setenv("TALOS_BASE_URL", "http://127.0.0.1:9/v1")
    entorno.setenv("TALOS_API_KEY", "k")
    assert isinstance(cli._model_from_env(), _OpenAI)
    entorno.setenv("TALOS_PROVIDER", "anthropic")           # explícito: manda sobre el prefijo
    m = cli._model_from_env()
    assert isinstance(m, _Claude) and m.kw["base_url"] == "http://127.0.0.1:9/v1" and m.kw["fallbacks"] is None


def test_clave_de_anthropic_desde_su_variable_o_la_general(entorno):
    entorno.setenv("TALOS_PROVIDER", "anthropic")
    entorno.setenv("ANTHROPIC_API_KEY", "ka")
    assert cli._model_from_env().kw["api_key"] == "ka"
    entorno.setenv("TALOS_API_KEY", "kt")
    assert cli._model_from_env().kw["api_key"] == "kt"      # TALOS_API_KEY gana


def test_proveedor_invalido_aborta(entorno):
    entorno.setenv("TALOS_PROVIDER", "gemini")
    with pytest.raises(SystemExit, match="PROVIDER"):
        cli._model_from_env()


def test_esfuerzo_con_anthropic(entorno):
    entorno.setenv("TALOS_PROVIDER", "anthropic")
    esperado = {None: "low", "none": "low", "provider": None, "high": "high", "xhigh": "xhigh"}
    for valor, efecto in esperado.items():
        if valor is None:
            entorno.delenv("TALOS_REASONING_EFFORT", raising=False)
        else:
            entorno.setenv("TALOS_REASONING_EFFORT", valor)
        assert cli._model_from_env().kw["effort"] == efecto, valor


def test_un_modelo_por_tarea_cae_en_las_variables_generales(entorno):
    entorno.setenv("TALOS_MODEL", "qwen3.7-plus")
    entorno.setenv("TALOS_BASE_URL", "http://127.0.0.1:9/v1")
    entorno.setenv("TALOS_API_KEY", "k-general")
    entorno.setenv("TALOS_EXPLORE_PROVIDER", "anthropic")
    entorno.setenv("TALOS_EXPLORE_MODEL", "claude-opus-5-5")
    entorno.setenv("TALOS_EXPLORE_API_KEY", "k-claude")
    entorno.setenv("TALOS_EXPLORE_REASONING_EFFORT", "medium")
    ex = cli._model_from_env("EXPLORE")
    assert isinstance(ex, _Claude)
    # la URL y la clave del proveedor general NO viajan a Claude; la de la tarea sí
    assert ex.kw == {"model": "claude-opus-5-5", "api_key": "k-claude", "base_url": None, "effort": "medium",
                     "fallbacks": "default"}
    de = cli._model_from_env("DESCRIBE")
    assert isinstance(de, _OpenAI)
    assert de.a == ("qwen3.7-plus", "http://127.0.0.1:9/v1")
    assert de.kw == {"api_key": "k-general", "extract_reasoning_effort": "none"}


def test_la_tarea_openai_sobre_un_general_anthropic_no_hereda_su_url(entorno):
    entorno.setenv("TALOS_PROVIDER", "anthropic")
    entorno.setenv("TALOS_BASE_URL", "http://127.0.0.1:9")
    entorno.setenv("TALOS_API_KEY", "k-claude")
    entorno.setenv("TALOS_DESCRIBE_PROVIDER", "openai")
    entorno.setenv("TALOS_DESCRIBE_API_KEY", "k-barato")
    de = cli._model_from_env("DESCRIBE")
    assert isinstance(de, _OpenAI) and de.a[1] == "https://api.fireworks.ai/inference/v1"
    assert de.kw["api_key"] == "k-barato"


def test_la_tarea_de_otro_proveedor_no_hereda_el_modelo_general(entorno):
    # general qwen; explore dice anthropic sin modelo propio: Claude por defecto, no el id de qwen
    entorno.setenv("TALOS_MODEL", "qwen3.7-plus")
    entorno.setenv("TALOS_BASE_URL", "http://127.0.0.1:9/v1")
    entorno.setenv("TALOS_API_KEY", "k-general")
    entorno.setenv("TALOS_EXPLORE_PROVIDER", "anthropic")
    ex = cli._model_from_env("EXPLORE")
    assert isinstance(ex, _Claude) and "model" not in ex.kw and ex.kw["base_url"] is None


def test_la_tarea_con_modelo_claude_propio_no_mira_la_url_general(entorno):
    # general qwen con su URL; explore solo pone un modelo claude-*: se elige anthropic sin heredar la URL de qwen
    entorno.setenv("TALOS_MODEL", "qwen3.7-plus")
    entorno.setenv("TALOS_BASE_URL", "http://127.0.0.1:9/v1")
    entorno.setenv("TALOS_API_KEY", "k-general")
    entorno.setenv("TALOS_EXPLORE_MODEL", "claude-opus-5-5")
    ex = cli._model_from_env("EXPLORE")
    assert isinstance(ex, _Claude)
    assert ex.kw["model"] == "claude-opus-5-5" and ex.kw["base_url"] is None and ex.kw["api_key"] is None
    entorno.setenv("TALOS_EXPLORE_BASE_URL", "http://127.0.0.1:8/v1")   # con URL propia: OpenAI-compatible
    assert isinstance(cli._model_from_env("EXPLORE"), _OpenAI)


def test_los_comandos_piden_su_rol(entorno):
    vistos = []
    entorno.setattr(cli, "_model_from_env", lambda rol=None: vistos.append(rol) or "M")
    entorno.setattr("talos.agent.explore", lambda *a, **k: (_ for _ in ()).throw(SystemExit(0)))
    with pytest.raises(SystemExit):
        cli.main(["explore", "https://e.test/", "obj"])
    assert vistos == ["EXPLORE"]
