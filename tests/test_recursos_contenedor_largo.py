"""Escenario «Talos días seguidos en un contenedor»: lo que queda vivo o crece tras errores, cancelaciones y
cierres. Dobles sin navegador; carpetas en tmp; nada de red salvo 127.0.0.1."""
from __future__ import annotations

import threading
import time
import types

import pytest

from talos.concurrent import ParallelBatch
from talos.runner import RunResult


# ---- ParallelBatch: cancelar el lote (Ctrl-C / SIGINT del contenedor) no debe seguir corriendo las consultas -------
class _TalosContador:
    """Cada consulta salvo la primera tarda 50 ms sin el GIL, como una de verdad esperando a su Chromium. Con todas
    instantáneas, el worker las despachaba mientras el hilo principal todavía encolaba, antes de que hubiera un
    resultado que cancelar, y la prueba medía el reparto del GIL: tras otros 20 archivos corrieron 22 de 40 en Linux
    3.12 (una recolección de basura del principal, a mitad de encolar, le cedió el GIL al worker) y 38 en Windows 3.14."""

    def __init__(self, vistas, mu):
        self.config = None
        self._vistas, self._mu = vistas, mu

    def run_recipe(self, recipe, query, **kw):
        with self._mu:
            self._vistas.append(query)
        if query != "q0":
            time.sleep(0.05)
        return RunResult(recipe.name, query, ok=True)


def test_lote_cancelado_no_corre_las_consultas_pendientes():
    vistas: list = []
    mu = threading.Lock()
    lote = ParallelBatch(lambda: _TalosContador(vistas, mu), max_workers=1)
    receta = types.SimpleNamespace(name="r", identity="cuenta")

    def cancelar(_res):
        raise KeyboardInterrupt            # el operador corta el lote tras el primer resultado

    consultas = [f"q{i}" for i in range(40)]
    with pytest.raises(KeyboardInterrupt):
        lote.run(receta, consultas, on_result=cancelar)
    # Una consulta ya en vuelo puede terminar, pero las 40 no: cada una lanzaría un Chromium en un lote ya cancelado.
    assert len(vistas) < len(consultas) // 2, len(vistas)


def test_clon_de_perfil_interrumpido_no_deja_el_temporal(tmp_path, monkeypatch):
    import shutil

    from talos import concurrent as C

    (tmp_path / "cuenta").mkdir()
    (tmp_path / "cuenta" / "dato").write_text("x")
    real = shutil.copytree

    def copiar_y_morir(src, dst, *a, **k):
        real(src, dst, *a, **k)                     # el temporal ya existe y tiene el perfil...
        raise KeyboardInterrupt                     # ...y llega el Ctrl-C antes de publicarlo

    monkeypatch.setattr(C.shutil, "copytree", copiar_y_morir)
    with pytest.raises(KeyboardInterrupt):
        C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    assert not (tmp_path / "cuenta#w1").exists()
    assert [p.name for p in tmp_path.iterdir()] == ["cuenta"]          # ni rastro del .tmp-<pid>


def test_clon_de_perfil_completo_se_publica(tmp_path):
    from talos import concurrent as C

    (tmp_path / "cuenta").mkdir()
    (tmp_path / "cuenta" / "dato").write_text("x")
    C._seed_worker_profile(tmp_path, "cuenta", "cuenta#w1")
    assert (tmp_path / "cuenta#w1" / "dato").read_text() == "x"
    # Y el candado hermano del clon, que la siembra toma para publicarlo y no se borra nunca (como .talos.lock)
    assert sorted(p.name for p in tmp_path.iterdir()) == [".cuenta#w1.cambio", "cuenta", "cuenta#w1"]


def test_lote_sin_cancelar_corre_todas_y_en_orden():
    vistas: list = []
    mu = threading.Lock()
    lote = ParallelBatch(lambda: _TalosContador(vistas, mu), max_workers=2)
    receta = types.SimpleNamespace(name="r", identity="cuenta")
    consultas = [f"q{i}" for i in range(12)]
    res = lote.run(receta, consultas)
    assert [r.query for r in res] == consultas and all(r.ok for r in res)
    assert sorted(vistas) == sorted(consultas)


# ---- item_budget_s sin psutil (imagen de Docker de referencia: solo el extra fast) -----------------------------------
def test_presupuesto_sin_psutil_avisa_al_arrancar_una_vez(monkeypatch, caplog):
    import logging
    import sys

    from talos import runner as R

    monkeypatch.setitem(sys.modules, "psutil", None)          # import psutil -> ImportError
    monkeypatch.setattr(R, "_AVISO_SIN_PSUTIL", [False])
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(2):
            w = R._Watchdog(3600)
            w.start()
            w.cancel()
    avisos = [r for r in caplog.records if "psutil" in r.getMessage()]
    assert len(avisos) == 1, [r.getMessage() for r in avisos]


def test_presupuesto_con_psutil_no_avisa(monkeypatch, caplog):
    import logging

    pytest.importorskip("psutil")
    from talos import runner as R

    monkeypatch.setattr(R, "_AVISO_SIN_PSUTIL", [False])
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        w = R._Watchdog(3600)
        w.start()
        w.cancel()
    assert not [r for r in caplog.records if "psutil" in r.getMessage()]
