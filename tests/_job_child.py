"""Subproceso de ``test_recursos_opt``: lanza Talos con ``kill_on_close`` y se queda esperando a que lo maten.

    python tests/_job_child.py <storage_dir> <listo.json> <kill_on_close 0|1>
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from talos.browser import TalosBrowser  # noqa: E402
from talos.config import Config, Headless  # noqa: E402


def main(storage: str, listo: str, kill: str) -> None:
    cfg = Config(storage_dir=Path(storage), evidence_dir=Path(storage) / "ev", headless=Headless.NEW,
                 kill_on_close=(kill == "1"))
    with TalosBrowser(cfg) as b:
        with b.context("hijo") as ctx:
            ctx.new_page().goto("about:blank")
            Path(listo).write_text(json.dumps({"pid": __import__("os").getpid()}), encoding="utf-8")
            time.sleep(600)


if __name__ == "__main__":
    main(*sys.argv[1:4])
