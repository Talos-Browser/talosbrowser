"""`docs/generar_api.py` genera la referencia de API con pdoc.

Se omite si `pdoc` no está (extra `[docs]`). La salida va a una carpeta temporal: `docs/api/` está ignorada por git.
"""
from __future__ import annotations

import importlib.util
import pathlib
import subprocess
import sys

import pytest

RAIZ = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = RAIZ / "docs" / "generar_api.py"


def test_la_salida_no_se_versiona_y_el_extra_existe():
    assert "docs/api/" in (RAIZ / ".gitignore").read_text(encoding="utf-8").splitlines()
    pyproject = (RAIZ / "pyproject.toml").read_text(encoding="utf-8")
    assert 'docs = ["pdoc' in pyproject
    assert "pdoc" in (RAIZ / "NOTICE").read_text(encoding="utf-8")


def test_sin_pdoc_sale_con_2_y_lo_dice(monkeypatch):
    spec = importlib.util.spec_from_file_location("generar_api", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "pdoc_disponible", lambda: False)
    assert mod.main([]) == 2
    with pytest.raises(RuntimeError, match="docs"):
        mod.generar()


@pytest.mark.skipif(importlib.util.find_spec("pdoc") is None, reason="pdoc no está instalado (extra [docs])")
def test_genera_el_html_de_la_api(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT), "--salida", str(tmp_path / "api")], cwd=RAIZ,
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    assert r.returncode == 0, r.stderr[-800:]
    assert (tmp_path / "api" / "index.html").is_file()
    html = (tmp_path / "api" / "talos.html").read_text(encoding="utf-8")     # la API pública (talos.__all__)
    assert 'id="Config"' in html and "strict_config" in html
