"""Genera la referencia de API (HTML) de ``talos`` con ``pdoc`` desde el código y sus docstrings.

La salida NO se versiona: por defecto va a ``docs/api/`` (ignorada por git) y se regenera cuando se quiera.
Necesita el extra ``[docs]`` (``pip install "talosbrowser[docs] @ git+https://github.com/talos-browser/talosbrowser"``); sin ``pdoc`` sale con 2 y lo dice.

    python docs/generar_api.py                  # docs/api/index.html, talos.html, talos/...
    python docs/generar_api.py --salida /ruta   # otra carpeta

Medido en Windows, Python 3.12: ~8 s y ~5 MB de HTML con pdoc 16.
"""
from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
SALIDA_POR_DEFECTO = RAIZ / "docs" / "api"


def pdoc_disponible() -> bool:
    return importlib.util.find_spec("pdoc") is not None


def generar(salida: Path = SALIDA_POR_DEFECTO) -> Path:
    """Escribe el HTML en ``salida`` y devuelve su ``index.html``. ``RuntimeError`` si no hay ``pdoc`` o falla."""
    if not pdoc_disponible():
        raise RuntimeError('falta pdoc: pip install "talosbrowser[docs] @ git+https://github.com/talos-browser/talosbrowser"')
    salida = Path(salida)
    salida.mkdir(parents=True, exist_ok=True)
    # Se importa el ``talos`` de ESTE árbol (no uno instalado en otro sitio) y se corre en un proceso aparte para
    # que los módulos que pdoc importa no se queden cargados en quien llama.
    r = subprocess.run([sys.executable, "-m", "pdoc", "talos", "-o", str(salida)], cwd=RAIZ,
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise RuntimeError(f"pdoc falló ({r.returncode}): {(r.stderr or r.stdout).strip()[-800:]}")
    return salida / "index.html"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--salida", type=Path, default=SALIDA_POR_DEFECTO,
                    help="carpeta de salida (por defecto docs/api, ignorada por git)")
    args = ap.parse_args(argv)
    if not pdoc_disponible():
        print('falta pdoc: pip install "talosbrowser[docs] @ git+https://github.com/talos-browser/talosbrowser"', file=sys.stderr)
        return 2
    try:
        indice = generar(args.salida)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(f"referencia de API en {indice}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
