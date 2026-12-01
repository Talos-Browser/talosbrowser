"""Baja WebVoyager (Apache-2.0) a ``~/talos-bench-publico/datos/`` (o bajo ``TALOS_BENCH_PUBLICO``) y verifica el hash.

El dataset NO se versiona: este script es lo único que queda en el repo. Uso:
    python bench/publico/bajar_datos.py [carpeta_destino]

Origen: repositorio MinorJerry/WebVoyager (Apache-2.0), rama main, fijada al commit COMMIT.
Online-Mind2Web (osunlp) está en Hugging Face con acceso restringido («gated: auto», exige aceptar términos con una
cuenta): NO se acepta aquí; por eso el banco del piloto es WebVoyager.
"""
from __future__ import annotations

import hashlib
import os
import sys
import urllib.request
from pathlib import Path

COMMIT = "main"  # el coordinador puede fijar el SHA; los hashes de abajo detectan cualquier cambio
BASE = "https://raw.githubusercontent.com/MinorJerry/WebVoyager/" + COMMIT
ARCHIVOS = {
    "WebVoyager_data.jsonl": "data/WebVoyager_data.jsonl",
    "reference_answer.json": "data/reference_answer.json",
    "auto_eval.py": "evaluation/auto_eval.py",
    "LICENSE": "LICENSE",
}
# SHA-256 medidos el 2026-10-22; None = aún sin fijar (el script los imprime).
HASHES: dict[str, str | None] = {
    "WebVoyager_data.jsonl": "69b19fd86c23f1a500244a3724e039aa7ca6a1223d03e11eb10e308d4f11c488",
    "reference_answer.json": "5473818408d8a19960c4f820c1e5721d218b87b547499d7281c2a0fc4267b0c4",
    "auto_eval.py": "eb86b5a06e4fca1c483ce9a93812d505b69502d8ed3a6620affe14a188503f98",
    "LICENSE": "43070e2d4e532684de521b885f385d0841030efa2b1a20bafb76133a5e1379c1",
}

DESTINO = Path(os.environ.get("TALOS_BENCH_PUBLICO") or (Path.home() / "talos-bench-publico")) / "datos"


def main() -> int:
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else DESTINO
    dest.mkdir(parents=True, exist_ok=True)
    rc = 0
    for nombre, ruta in ARCHIVOS.items():
        with urllib.request.urlopen(f"{BASE}/{ruta}", timeout=60) as r:  # noqa: S310 — URL fija https
            datos = r.read()
        h = hashlib.sha256(datos).hexdigest()
        esperado = HASHES.get(nombre)
        if esperado and esperado != h:
            print(f"HASH DISTINTO {nombre}: {h}")
            rc = 1
            continue
        (dest / nombre).write_bytes(datos)
        print(f"{nombre} {h}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
