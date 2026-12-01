""":class:`talos.concurrent.ParallelBatch` con ``identity=`` en ``run_kwargs``.

Fuga entre cuentas: ``run(recipe, queries, identity="cuentaB")`` (el override público de ``run_recipe``) corría el
worker 0 con ``cuentaB`` y los demás con un clon de ``recipe.identity`` (``cuentaA#w1``, sembrado desde el perfil de
cuentaA): las consultas de esos workers salían con la sesión de OTRA cuenta. Dobles sin navegador; carpetas en tmp."""
from __future__ import annotations

import threading
import types

from talos.concurrent import ParallelBatch
from talos.runner import RunResult


class _Talos:
    def __init__(self, storage, vistos, mu, primera):
        self.config = types.SimpleNamespace(storage_dir=str(storage))
        self._vistos, self._mu, self._primera = vistos, mu, primera

    def run_recipe(self, recipe, query, **kw):
        with self._mu:
            self._vistos.append((query, kw.get("identity")))
        if query == "q0":                                  # retiene al worker 0 para que nazca el worker 1
            self._primera.wait(5)
        else:
            self._primera.set()
        return RunResult(recipe.name, query, ok=True)


def test_identity_de_run_kwargs_manda_tambien_en_los_workers_clonados(tmp_path):
    (tmp_path / "cuentaA").mkdir()
    (tmp_path / "cuentaA" / "de_A").write_text("a")
    (tmp_path / "cuentaB").mkdir()
    (tmp_path / "cuentaB" / "de_B").write_text("b")
    vistos: list = []
    mu, primera = threading.Lock(), threading.Event()
    lote = ParallelBatch(lambda: _Talos(tmp_path, vistos, mu, primera), max_workers=2)
    receta = types.SimpleNamespace(name="r", identity="cuentaA")
    res = lote.run(receta, ["q0", "q1", "q2", "q3"], identity="cuentaB")
    assert [r.ok for r in res] == [True] * 4
    usadas = {ident for _q, ident in vistos}
    assert all(i == "cuentaB" or str(i).startswith("cuentaB#w") for i in usadas), usadas
    assert any(str(i).startswith("cuentaB#w") for i in usadas), usadas    # hubo un worker clonado
    assert not (tmp_path / "cuentaA#w1").exists()
    assert (tmp_path / "cuentaB#w1" / "de_B").exists() and not (tmp_path / "cuentaB#w1" / "de_A").exists()


def test_sin_identity_en_run_kwargs_sigue_la_de_la_receta(tmp_path):
    (tmp_path / "cuentaA").mkdir()
    vistos: list = []
    mu, primera = threading.Lock(), threading.Event()
    lote = ParallelBatch(lambda: _Talos(tmp_path, vistos, mu, primera), max_workers=2)
    receta = types.SimpleNamespace(name="r", identity="cuentaA")
    lote.run(receta, ["q0", "q1", "q2"])
    usadas = {ident for _q, ident in vistos}
    assert usadas <= {None, "cuentaA#w1"} and "cuentaA#w1" in usadas, usadas
