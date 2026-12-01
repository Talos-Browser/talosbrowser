"""Modelos por API para los benches (qwen3.7-plus en Alibaba, mimo-v2.6-pro en MiMo).

Las claves NO están en el repo: las pone quien corre el bench en un ``.env`` en la raíz del repo (no
versionado; variables ``<prefijo>_API_KEY`` y ``<prefijo>_BASE_URL``). ``TALOS_LLM_ENV`` apunta a otro archivo. Talos no lee ese archivo solo: solo este módulo,
y solo cuando un bench lo pide. Nada de aquí imprime ni guarda una clave (``OpenAICompatModel`` la oculta en su repr).

    from llm_api import modelo, NOMBRES
    m = modelo("mimo")                                   # OpenAICompatModel listo
    m = modelo("qwen", extract_reasoning_effort="none")  # sin pensar: 4,1 s frente a 15 s en una extracción mínima
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# alias → (prefijo de las variables en el .env, id del modelo en ese proveedor)
NOMBRES = {
    "qwen": ("TALOS_BENCH_QWEN", "qwen3.7-plus"),
    "mimo": ("TALOS_BENCH_MIMO", "mimo-v2.6-pro"),
}

_DEFECTO = Path(__file__).resolve().parents[1]


def _archivo_env() -> Path:
    if os.environ.get("TALOS_LLM_ENV"):
        return Path(os.environ["TALOS_LLM_ENV"])
    # Solo la raíz del repo: no se sube por las carpetas padre (podría leer el .env de otro proyecto).
    if (_DEFECTO / ".env").is_file():
        return _DEFECTO / ".env"
    raise FileNotFoundError("no hay .env con las claves (fija TALOS_LLM_ENV)")


def leer_env() -> dict[str, str]:
    out: dict[str, str] = {}
    for linea in _archivo_env().read_text(encoding="utf-8").splitlines():
        linea = linea.strip()
        if linea and not linea.startswith("#") and "=" in linea:
            k, v = linea.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def modelo(alias: str, **kw: Any):
    """``OpenAICompatModel`` del alias (``qwen`` o ``mimo``); ``kw`` va tal cual al constructor."""
    from talos.models.openai_compat import OpenAICompatModel
    prefijo, id_modelo = NOMBRES[alias]
    env = leer_env()
    return OpenAICompatModel(kw.pop("model", id_modelo), env[f"{prefijo}_BASE_URL"], env[f"{prefijo}_API_KEY"], **kw)
