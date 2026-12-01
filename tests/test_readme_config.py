"""La tabla de campos de `Config` del README coincide con el código.

Cada fila de la sección «Configuración: TODO lo que puedes activar» cuya primera celda sean nombres de campo
(`a` o `a` · `b`) debe: (1) nombrar campos que existen en `Config`, (2) decir el defecto real, y todo campo
público de `Config` debe aparecer en alguna fila. Si falla, se corrige el README (el código manda).
"""
from __future__ import annotations

import dataclasses
import enum
import pathlib
import re

import pytest

from talos.config import Config

README = pathlib.Path(__file__).resolve().parent.parent / "docs" / "GUIA.md"
_IDENT = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)`")


def _seccion() -> str:
    txt = README.read_text(encoding="utf-8")
    ini = txt.index("## Configuración: TODO")
    fin = txt.index("\n## ", ini + 5)
    return txt[ini:fin]


def _filas() -> list[tuple[list[str], list[str]]]:
    """(nombres, defectos) de cada fila con solo nombres de campo en la primera celda."""
    out = []
    for ln in _seccion().splitlines():
        if not ln.startswith("|"):
            continue
        celdas = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(celdas) < 2:
            continue
        partes = [p.strip() for p in celdas[0].split("·")]
        if not all(_IDENT.fullmatch(p) for p in partes):
            continue
        nombres = [_IDENT.fullmatch(p).group(1) for p in partes]
        defectos = [d.strip() for d in celdas[1].replace("**", "").replace("`", "").split("·")]
        out.append((nombres, defectos))
    return out


def _canon(v) -> str:
    if isinstance(v, enum.Enum):
        return v.name
    if isinstance(v, pathlib.Path):
        s = v.as_posix()
        return s[2:] if s.startswith("./") else s
    if isinstance(v, str):
        return v
    return repr(v)


def _igual(readme: str, real) -> bool:
    readme = readme.strip().strip('"')
    if isinstance(real, bool) or real is None or isinstance(real, (tuple, list)):
        return readme == _canon(real)
    if isinstance(real, (int, float)):
        try:
            return float(readme) == float(real)
        except ValueError:
            return False
    return readme == _canon(real)


FILAS = _filas()
CAMPOS = {f.name for f in dataclasses.fields(Config) if not f.name.startswith("_")}


def test_la_tabla_se_parsea():
    assert len(FILAS) > 40


def test_cada_fila_nombra_campos_reales_con_su_defecto():
    base = Config()
    malas = []
    for nombres, defectos in FILAS:
        if len(nombres) != len(defectos):
            malas.append(f"{nombres}: {len(defectos)} defectos para {len(nombres)} campos")
            continue
        for n, d in zip(nombres, defectos):
            if n not in CAMPOS:
                malas.append(f"{n}: no es un campo de Config")
            elif not _igual(d, getattr(base, n)):
                malas.append(f"{n}: README dice {d!r}, el código {getattr(base, n)!r}")
    assert not malas, "\n".join(malas)


def test_todo_campo_publico_aparece_en_la_tabla():
    en_tabla = {n for nombres, _ in FILAS for n in nombres}
    assert not (CAMPOS - en_tabla), f"faltan en la tabla del README: {sorted(CAMPOS - en_tabla)}"


@pytest.mark.parametrize("nombre", ["Config.fast", "Config.stealth", "Config.lean"])
def test_los_presets_citados_existen(nombre):
    assert callable(getattr(Config, nombre.split(".")[1]))
