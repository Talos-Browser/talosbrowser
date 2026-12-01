r"""Rutas resueltas sin el prefijo ``\\?\`` de Windows (``talos._rutas``).

Antes: tres cuentas que abrían a la vez su perfil en un ``storage_dir`` que aún no existía. A veces
``Path.resolve()`` devolvía la carpeta de una de ellas como ``\\?\C:\...``, la comprobación «dentro de storage_dir»
fallaba y la cuenta iba a ``id_<hash>``. La vez siguiente volvía a su carpeta, sin sesión ni estado. Medido en
Windows: 68 de 400 corridas (3.10, 3.13 y 3.14); ``test_multicuenta`` lo vio con ``browser_model="shared"``, la
variante en que las tres llegan más juntas. Con :func:`talos._rutas.resolver`, 0 de 400 en las tres."""
from __future__ import annotations

import os
import pathlib
import threading

import pytest

from talos._rutas import resolver, sin_prefijo

_WIN = os.name == "nt"


@pytest.mark.parametrize("original,resuelta,esperada", [
    (r"C:\a\st", "\\\\?\\C:\\a\\st", r"C:\a\st"),
    (r"\\host\rec\st", "\\\\?\\UNC\\host\\rec\\st", r"\\host\rec\st"),
    ("\\\\?\\C:\\a\\st", "\\\\?\\C:\\a\\st", "\\\\?\\C:\\a\\st"),     # el original ya lo traía: se respeta
    (r"C:\a\st", r"C:\a\st", r"C:\a\st"),
    ("/srv/st", "/srv/st", "/srv/st"),
])
def test_sin_prefijo(original, resuelta, esperada):
    assert sin_prefijo(original, resuelta) == esperada


def test_resolver_es_resolve_sin_carrera(tmp_path):
    assert resolver(tmp_path / "x" / ".." / "y") == (tmp_path / "y").resolve()


def test_tres_hilos_crean_su_perfil_en_un_storage_dir_nuevo(tmp_path):
    """Tres identidades limpias, cada una en su hilo, sobre un ``storage_dir`` que no existe: ninguna se desvía."""
    from talos.browser import profile_path
    cuentas = ("ana_rt", "beto_rt", "caro_rt")
    desviadas = []
    for i in range(100):
        st = tmp_path / f"st{i}"
        barrera = threading.Barrier(len(cuentas))

        def una(n, st=st, barrera=barrera):
            barrera.wait()
            d = profile_path(st, n)
            d.mkdir(parents=True, exist_ok=True)
            if d.name != n:
                desviadas.append((i, n, d.name))

        hilos = [threading.Thread(target=una, args=(n,)) for n in cuentas]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(30)
    assert desviadas == []


@pytest.mark.skipif(not _WIN, reason="el prefijo \\\\?\\ es de Windows")
def test_profile_path_y_candados_aguantan_un_resolve_con_prefijo(tmp_path, monkeypatch):
    """Determinista: ``Path.resolve`` devuelve la ruta con ``\\?\\`` (lo que hace ``realpath`` en la carrera). La
    carpeta del perfil no cambia, la ruta del trace sigue dentro de ``evidence_dir`` y el candado por archivo de la
    evidencia es el mismo."""
    from talos import provenance
    from talos.browser import profile_path, trace_path
    from talos.config import Config
    st = tmp_path / "st"
    st.mkdir()
    esperado = profile_path(st, "ana_rt")
    ledger = tmp_path / "ledger.jsonl"
    candado = provenance._lock_for(ledger)
    original = pathlib.Path.resolve

    def con_prefijo(self, strict=False):
        r = original(self, strict=strict)
        return pathlib.Path("\\\\?\\" + str(r)) if not str(r).startswith("\\\\") else r

    monkeypatch.setattr(pathlib.Path, "resolve", con_prefijo)
    assert profile_path(st, "ana_rt") == esperado and esperado.name == "ana_rt"
    cfg = Config(storage_dir=st, evidence_dir=tmp_path / "ev")
    assert trace_path(cfg, "etiqueta").parent == tmp_path / "ev"
    assert provenance._lock_for(ledger) is candado
