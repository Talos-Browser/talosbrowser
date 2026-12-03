"""Regenera las tablas de ``docs/configurables.md`` desde el código.

Solo reescribe lo que va entre ``<!-- generado:inicio -->`` y ``<!-- generado:fin -->``; las notas a mano de
arriba se conservan. Lee los campos de ``Config`` (con el comentario de ``talos/config.py``), las variables de
entorno ``TALOS_*`` de ``talos/``, los subcomandos del CLI y las opciones con valor por defecto de cada símbolo de
``talos.__all__``. Para cada uno dice si la guía (docs/GUIA.md) lo nombra. ``tests/test_configurables_doc.py`` falla si el
archivo no está al día.

    python docs/generar_configurables.py           # reescribe docs/configurables.md
    python docs/generar_configurables.py --check   # sale con 1 si está desactualizado
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import enum
import inspect
import re
import sys
from pathlib import Path, PurePath

RAIZ = Path(__file__).resolve().parent.parent
DOC = RAIZ / "docs" / "configurables.md"
INICIO, FIN = "<!-- generado:inicio -->", "<!-- generado:fin -->"

# Qué hace cada variable de entorno de la librería. Una variable nueva sin entrada sale como «(sin describir)».
ENTORNO = {
    "TALOS_DEBUG": "con `1` (también `true`, `yes`, `on`; `0` no lo activa), el CLI muestra el traceback completo en vez del error de una línea `talos: error:`",
    "TALOS_API_KEY": "API key del LLM del CLI (`explore`); si falta, `FIREWORKS_API_KEY`",
    "TALOS_BASE_URL": "URL OpenAI-compatible del LLM del CLI (por defecto, Fireworks)",
    "TALOS_BROWSER_CHANNEL": "Canal de Playwright (`chrome`, `msedge`…): usa ese navegador instalado en vez del "
                             "Chromium de Playwright. Vacío = el de Playwright",
    "TALOS_DRIVER": "Paquete del driver: `playwright` lo usa aunque patchright esté instalado, `patchright` lo "
                    "exige; vacío o `auto` = patchright si se puede importar, si no Playwright. Otro valor: "
                    "`ValueError`",
    "TALOS_DETECTOR_MODEL": "Modelo YOLOX del Tier-1 del grid reCAPTCHA (por defecto `yolox_s`); uno desconocido "
                            "vuelve al de por defecto",
    "TALOS_DETECTOR_WEIGHTS": "Ruta a un `.onnx` propio para el detector; si no existe, no hay detector",
    "TALOS_HTTP_CLIENT": "Fuerza el cliente HTTP: `httpx` o `curl_cffi`. Vacío = curl_cffi si está, si no httpx",
    "TALOS_REGEX_TIMEOUT_S": "Plazo en s para aplicar un `Field.pattern` o un `param_patterns` costoso en un proceso "
                             "aparte (2 por defecto); si vence, el valor no se da por verificado. `0` = en el proceso y "
                             "sin plazo, como antes",
    "TALOS_MCP_RECIPES": "Carpeta de recetas del servidor MCP (por defecto `recipes`)",
    "TALOS_MODEL": "Modelo del LLM del CLI (por defecto `accounts/fireworks/models/qwen3-235b-a22b`; con "
                   "`TALOS_PROVIDER=anthropic`, `claude-opus-5-5`). Un modelo por tarea: `TALOS_EXPLORE_MODEL` y "
                   "`TALOS_DESCRIBE_MODEL` (igual con `_BASE_URL`, `_API_KEY`, `_PROVIDER` y `_REASONING_EFFORT`); "
                   "sin el prefijo de la tarea cae en la variable general",
    "TALOS_PROVIDER": "Proveedor del LLM del CLI: `openai` (defecto; cualquier endpoint OpenAI-compatible) o "
                      "`anthropic` (`AnthropicModel`, API de Claude). Sin la variable, `anthropic` si el modelo empieza "
                      "por `claude-` y no hay `TALOS_BASE_URL`. Con anthropic la clave sale de `TALOS_API_KEY`, "
                      "`ANTHROPIC_API_KEY` o del entorno del SDK",
    "TALOS_NETGUARD_PROXY_DNS": "`1`/`true`/`on`: con la guarda SSRF y un proxy de salida, el proxy recibe el nombre "
                                "y lo resuelve él (para uno que no admite `CONNECT` a una IP); reabre el rebinding "
                                "en su DNS. Vacío = túnel a la IP revisada",
    "TALOS_REASONING_EFFORT": "Razonamiento del LLM del CLI: sin la variable va apagado (`none`); `provider` no manda el "
                              "parámetro y otro valor (`low`…) va tal cual. Con `anthropic`, `none` pasa a `low` (Opus 5.5 no deja apagar el "
                              "razonamiento)",
    "TALOS_SEAL_KEY": "Clave de sellado sin DPAPI (base64 de 32 bytes): AES-256-GCM para la sesión, la cuenta, la "
                      "caché HTTP y `TalosSession.save` (`talos.seal`). `Config.seal_key` manda sobre ella",
    "TALOS_SEAL_KEY_FILE": "Archivo con esa clave (32 bytes o su base64), p. ej. un secreto de Docker en "
                           "`/run/secrets/...`. Si falta el archivo es un error, no se cae al claro",
    "TALOS_DPAPI_REJECT_V1": "Windows: un `.talos_session`, `.talos_account` o una entrada de `http_cache` con "
                             "el DPAPI de antes de g3 (`TSC1D`, sin atar) no se abre por defecto, como uno de otra "
                             "identidad. `0`/`false`/`no`/`off` lo admite y esa lectura lo reescribe atado (migración "
                             "consciente: acepta la copia de otra cuenta que haya en la carpeta); alternativa: "
                             "`talos migrate-dpapi`",
    "TALOS_USE_DETECTOR": "`0`/`false`/`no`/`off` apaga el detector del grid sin tocar código (cae a Qwen)",
    "TALOS_WEIGHTS_DIR": "Carpeta de los pesos del detector (por defecto, junto al paquete o la caché del usuario)",
}


def _celda(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ").strip()


def _repr(v: object) -> str:
    """``repr`` estable entre corridas y sistemas: sin direcciones de memoria ni ``WindowsPath``/``PosixPath``."""
    if isinstance(v, enum.Enum):
        return f"{type(v).__name__}.{v.name}"
    if isinstance(v, PurePath):
        return repr(v.as_posix())
    return re.sub(r" at 0x[0-9A-Fa-f]+", "", repr(v))


def _readme() -> str:
    return (RAIZ / "docs" / "GUIA.md").read_text(encoding="utf-8")


def _secciones_readme(txt: str) -> dict[str, str]:
    """Campo → título de la sección de la guía en cuya tabla tiene fila propia."""
    sec, out, en_codigo = "", {}, False
    for ln in txt.splitlines():
        if ln.startswith("```"):
            en_codigo = not en_codigo
        elif en_codigo:
            continue
        elif ln.startswith("#"):
            sec = ln.lstrip("#").strip()
        elif ln.startswith("| `"):
            for nombre in re.findall(r"`([A-Za-z_][A-Za-z0-9_.]*)`", ln.split("|")[1]):
                out.setdefault(nombre, sec)
    return out


def _comentarios_config() -> dict[str, str]:
    """Comentario de cada campo de ``Config``: el de su línea y las líneas de solo comentario que siguen."""
    fuente = (RAIZ / "talos" / "config.py").read_text(encoding="utf-8")
    lineas = fuente.splitlines()
    clase = next(n for n in ast.parse(fuente).body if isinstance(n, ast.ClassDef) and n.name == "Config")
    out = {}
    for nodo in clase.body:
        if not (isinstance(nodo, ast.AnnAssign) and isinstance(nodo.target, ast.Name)):
            continue
        partes, i = [], nodo.end_lineno - 1
        if "#" in lineas[i]:
            partes.append(lineas[i].split("#", 1)[1])
        i += 1
        while i < len(lineas) and lineas[i].strip().startswith("#"):
            partes.append(lineas[i].strip()[1:])
            i += 1
        texto = " ".join(p.strip() for p in partes if p.strip())
        corte = re.search(r"(?<=\.)\s", texto[40:220])
        if corte:
            texto = texto[:40 + corte.start()]
        elif len(texto) > 220:
            texto = texto[:220].rstrip() + "…"
        out[nodo.target.id] = texto.strip()
    return out


def _default(f: dataclasses.Field) -> str:
    if f.default is not dataclasses.MISSING:
        return _repr(f.default)
    if f.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
        return _repr(f.default_factory())  # type: ignore[misc]
    return "—"


def tabla_config(readme: str) -> list[str]:
    from talos.config import Config
    secs, coms = _secciones_readme(readme), _comentarios_config()
    campos = [f for f in dataclasses.fields(Config) if not f.name.startswith("_")]
    out = [f"### `Config` ({len(campos)} campos)", "",
           "| Campo | Default | Sección de la guía | Qué hace (comentario de `talos/config.py`) |", "|---|---|---|---|"]
    for f in campos:
        out.append(f"| `{f.name}` | `{_celda(_default(f))}` | {_celda(secs.get(f.name, '**falta**'))} | "
                   f"{_celda(coms.get(f.name, ''))} |")
    return out


def tabla_entorno(readme: str) -> list[str]:
    usos: dict[str, list[str]] = {}
    for py in sorted((RAIZ / "talos").rglob("*.py")):
        for v in re.findall(r"\"(TALOS_[A-Z0-9_]+)\"", py.read_text(encoding="utf-8")):
            donde = py.relative_to(RAIZ).as_posix()          # sin número de línea: no envejece con cada edición
            if donde not in usos.setdefault(v, []):
                usos[v].append(donde)
    out = [f"### Variables de entorno ({len(usos)})", "", "| Variable | Dónde se lee | En la guía | Qué hace |",
           "|---|---|---|---|"]
    for v in sorted(usos):
        out.append(f"| `{v}` | {', '.join(f'`{u}`' for u in usos[v])} | {'sí' if v in readme else '**no**'} | "
                   f"{_celda(ENTORNO.get(v, '(sin describir)'))} |")
    return out


def tabla_cli(readme: str) -> list[str]:
    from talos.cli import _parser
    p = _parser()
    out = ["### CLI (`talos <subcomando>`)", "", "| Subcomando | Opciones (default) | En la guía |", "|---|---|---|"]
    sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
    for nombre, sp in sub.choices.items():
        ops = []
        for a in sp._actions:
            if not a.option_strings or a.dest == "help":
                continue
            d = "" if a.default in (None, False) else f"={a.default!r}"
            ops.append(f"`{a.option_strings[-1]}{d}`")
        en = "sí" if re.search(rf"talos {re.escape(nombre)}\b", readme) else "**no**"
        out.append(f"| `{nombre}` | {_celda(' '.join(ops)) or '—'} | {en} |")
    return out


def tabla_api(readme: str) -> list[str]:
    import talos
    out = ["### Opciones de la API pública (`talos.__all__`)", "",
           "Parámetros con valor por defecto de cada clase (`__init__`) o función exportada. En **negrita**, los que el "
           "la guía no nombra en ninguna parte. Es una búsqueda de la palabra: un nombre común (`model`, `proxy`) puede "
           "salir como nombrado por otra cosa.", "", "| Símbolo | Opciones |", "|---|---|"]
    for nombre in talos.__all__:
        if nombre == "Config":
            continue
        o = getattr(talos, nombre)
        f = o.__init__ if inspect.isclass(o) else o
        if not callable(f):
            continue
        try:
            sig = inspect.signature(f)
        except (TypeError, ValueError):
            continue
        ops = []
        for prm in sig.parameters.values():
            if prm.default is inspect.Parameter.empty or prm.name == "self" or prm.name.startswith("_"):
                continue
            txt = f"`{prm.name}={_celda(_repr(prm.default))[:40]}`"
            ops.append(txt if re.search(rf"\b{re.escape(prm.name)}\b", readme) else f"**{txt}**")
        if ops:
            out.append(f"| `{nombre}` | {' · '.join(ops)} |")
    return out


def generar() -> str:
    readme = _readme()
    cuerpo = []
    for t in (tabla_config, tabla_entorno, tabla_cli, tabla_api):
        cuerpo += t(readme) + [""]
    actual = DOC.read_text(encoding="utf-8")
    ini, fin = actual.index(INICIO) + len(INICIO), actual.index(FIN)
    return actual[:ini] + "\n" + "\n".join(cuerpo) + actual[fin:]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    sys.path.insert(0, str(RAIZ))
    nuevo = generar()
    if a.check:
        return 0 if nuevo == DOC.read_text(encoding="utf-8") else 1
    DOC.write_bytes(nuevo.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
