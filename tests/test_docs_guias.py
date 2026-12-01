"""Las guías de `docs/` y el índice de docs/GUIA.md no se pudren (t22).

- Todo enlace interno (`#ancla` o ruta relativa) de docs/GUIA.md y de `docs/*.md` apunta a algo que existe.
- La guía «Varias cuentas en Docker» dice lo mismo que `examples/docker/`: sus variables de entorno existen en el
  código, su bloque de `Config` corre, `cuenta.py` (el ejemplo real) arranca Chromium con ese perfil y el compose
  trae lo que la guía afirma.
"""
from __future__ import annotations

import ast
import base64
import contextlib
import io
import os
import re
import unicodedata
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parent.parent
README = RAIZ / "README.md"
GUIA = RAIZ / "docs" / "docker-multicuenta.md"
DOCKER = RAIZ / "examples" / "docker"


def _slug(titulo: str) -> str:
    """El ancla que GitHub le da a un encabezado: minúsculas, sin signos, espacios -> guiones."""
    t = re.sub(r"`", "", titulo.strip()).lower()
    t = unicodedata.normalize("NFC", t)
    t = "".join(c for c in t if c.isalnum() or c in " -_")
    return t.replace(" ", "-")


def _anclas(path: Path) -> set[str]:
    dentro_de_codigo = False
    anclas: dict[str, int] = {}
    salida = set()
    for ln in path.read_text(encoding="utf-8").splitlines():
        if ln.startswith("```"):
            dentro_de_codigo = not dentro_de_codigo
            continue
        m = None if dentro_de_codigo else re.match(r"^#{1,6}\s+(.*)$", ln)
        if m:
            s = _slug(m.group(1))
            n = anclas.get(s, 0)
            anclas[s] = n + 1
            salida.add(s if n == 0 else f"{s}-{n}")
    return salida


def _sin_codigo(txt: str) -> str:
    return re.sub(r"```.*?```", "", txt, flags=re.S)


DOCUMENTOS = [README, RAIZ / "README.es.md", *sorted((RAIZ / "docs").glob("*.md"))]


@pytest.mark.parametrize("doc", DOCUMENTOS, ids=lambda p: p.name)
def test_enlaces_internos_resuelven(doc):
    txt = _sin_codigo(doc.read_text(encoding="utf-8"))
    txt = re.sub(r"`[^`\n]*`", "", txt)
    rotos = []
    for destino in re.findall(r"\]\(([^)\s]+)\)", txt):
        if re.match(r"^[a-z][a-z0-9+.-]*:", destino, re.I):
            continue                                             # http(s), mailto...
        ruta, _, ancla = destino.partition("#")
        objetivo = doc if not ruta else (doc.parent / ruta).resolve()
        if not objetivo.exists():
            rotos.append(destino)
        elif ancla and objetivo.suffix == ".md" and ancla not in _anclas(objetivo):
            rotos.append(destino)
    assert not rotos, f"{doc.name}: enlaces rotos {rotos}"


def test_el_readme_enlaza_las_guias():
    for doc in (README, RAIZ / "README.es.md"):
        txt = doc.read_text(encoding="utf-8")
        for ruta in ("docs/docker-multicuenta.md", "docs/GUIA.md", "docs/opciones.md"):
            assert ruta in txt, f"{doc.name} no enlaza {ruta}"
    assert "docs/docker-multicuenta.md" in (RAIZ / "docs" / "GUIA.md").read_text(encoding="utf-8")


# --- la guía de Docker ------------------------------------------------------------------------------------------

def _bloques(path: Path, lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", path.read_text(encoding="utf-8"), re.S)


def test_variables_de_entorno_de_la_guia_existen_en_el_codigo():
    guia = GUIA.read_text(encoding="utf-8")
    fuentes = "\n".join(p.read_text(encoding="utf-8", errors="replace")
                        for p in [*(RAIZ / "talos").rglob("*.py"), RAIZ / "docker" / "entrypoint.sh", RAIZ / "Dockerfile",
                                  DOCKER / "cuenta.py"])
    nombradas = set(re.findall(r"\bTALOS_[A-Z_]+\b", guia))
    assert {"TALOS_SEAL_KEY_FILE", "TALOS_DRIVER", "TALOS_XVFB"} <= nombradas
    faltan = {v for v in nombradas if v not in fuentes}
    assert not faltan, f"la guía nombra variables que el código no lee: {faltan}"


def test_los_campos_de_config_de_la_guia_existen():
    from dataclasses import fields

    from talos import Config
    guia = GUIA.read_text(encoding="utf-8")
    campos = {f.name for f in fields(Config)}
    nombrados = set(re.findall(r"`(seal_profile|chromium_sandbox|hide_identity|persist_session_cookies|timezone|"
                               r"locale|storage_dir)\b", guia))
    assert {"seal_profile", "chromium_sandbox", "hide_identity"} <= nombrados
    assert nombrados <= campos


def test_el_bloque_de_config_de_la_guia_corre_y_cubre_lo_de_cuenta_py(tmp_path):
    bloque = next(b for b in _bloques(GUIA, "python") if "Config(" in b)
    ns: dict = {}
    exec(bloque.replace("/data/.talos/profiles", tmp_path.as_posix()), ns)
    cfg = ns["cfg"]
    assert cfg.seal_profile and cfg.chromium_sandbox and cfg.hide_identity and cfg.persist_session_cookies
    # lo que cuenta.py pasa a Config debe estar en el bloque de la guía (más hide_identity)
    arbol = ast.parse((DOCKER / "cuenta.py").read_text(encoding="utf-8"))
    de_cuenta = {kw.arg for n in ast.walk(arbol) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "Config" for kw in n.keywords}
    de_guia = {kw.arg for n in ast.walk(ast.parse(bloque)) if isinstance(n, ast.Call)
               and getattr(n.func, "id", "") == "Config" for kw in n.keywords}
    assert de_cuenta <= de_guia, de_cuenta - de_guia


def test_el_compose_trae_lo_que_la_guia_afirma():
    compose = (DOCKER / "docker-compose.yml").read_text(encoding="utf-8")
    guia = GUIA.read_text(encoding="utf-8")
    for pieza in ("seccomp=./seccomp-chromium.json", "cap_drop: [ALL]", "no-new-privileges:true", "shm_size: 512m",
                  "/tmp:size=256m", "TALOS_SEAL_KEY_FILE: /run/secrets/talos_seal_key_a",
                  "TALOS_SEAL_KEY_FILE: /run/secrets/talos_seal_key_b", "cuenta_a:/data", "cuenta_b:/data"):
        assert pieza in compose, pieza
    for pieza in ("seccomp-chromium.json", "cap_drop", "no-new-privileges", "shm_size: 512m", "tmpfs: /tmp"):
        assert pieza in guia, pieza
    assert (DOCKER / "seccomp-chromium.json").exists() and (RAIZ / "Dockerfile").exists()
    # cada cuenta, su volumen y su clave
    assert compose.count("talos_seal_key_a") >= 3 and compose.count("talos_seal_key_b") >= 3


def _chromium_disponible() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
        return bool(exe) and Path(exe).exists()
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_disponible(), reason="Chromium de Playwright no disponible")
def test_cuenta_py_de_la_guia_arranca_y_guarda_el_perfil_en_su_volumen(tmp_path, monkeypatch):
    """Corre el ejemplo real (`examples/docker/cuenta.py`) con el volumen apuntando a una carpeta temporal."""
    original = (DOCKER / "cuenta.py").read_text(encoding="utf-8")
    monkeypatch.setenv("TALOS_CUENTA", "cuenta-prueba")
    monkeypatch.setenv("TALOS_URL", "data:text/html,<title>Hola</title><h1>x</h1>")
    monkeypatch.setenv("TALOS_SEAL_KEY", base64.b64encode(b"k" * 32).decode())   # fuera de Windows seal_profile la exige
    monkeypatch.delenv("TALOS_SEAL_KEY_FILE", raising=False)

    def correr(codigo, volumen):
        salida = io.StringIO()
        codigo = codigo.replace("/data/.talos/profiles", volumen.as_posix())
        with contextlib.redirect_stdout(salida), pytest.raises(SystemExit) as e:
            exec(compile(codigo, "cuenta.py", "exec"), {"__name__": "__main__"})
        assert e.value.code == 0
        assert "cuenta=cuenta-prueba titulo='Hola'" in salida.getvalue()
        assert os.path.isdir(volumen)

    try:
        correr(original, tmp_path / "volumen")
    except Exception as err:  # noqa: BLE001
        if "sandboxing failed" not in str(err).lower():
            raise
        # Este host no deja arrancar el sandbox de Chromium (Ubuntu 24.04 niega los espacios de nombres sin privilegio
        # vía AppArmor); en el contenedor de la guía lo habilita su perfil seccomp. El resto del ejemplo se prueba igual.
        assert "chromium_sandbox=True" in original
        correr(original.replace("chromium_sandbox=True", "chromium_sandbox=False"), tmp_path / "volumen_sin_sandbox")


@pytest.mark.parametrize("doc", [README, RAIZ / "README.es.md"], ids=lambda p: p.name)
def test_los_bloques_python_de_los_readme_compilan_y_sus_imports_existen(doc):
    import importlib
    for bloque in _bloques(doc, "python"):
        arbol = compile(bloque, doc.name, "exec", flags=__import__("ast").PyCF_ONLY_AST)
        for nodo in __import__("ast").walk(arbol):
            if nodo.__class__.__name__ == "ImportFrom" and nodo.module and nodo.module.split(".")[0] == "talos":
                mod = importlib.import_module(nodo.module)
                for n in nodo.names:
                    assert hasattr(mod, n.name), f"{doc.name}: {nodo.module} no tiene {n.name}"
