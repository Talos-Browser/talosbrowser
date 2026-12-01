"""``talos._pwint``: el transporte del driver de Playwright en sus dos formas (<=1.61 en la conexión; >=1.62 en el
gestor de contexto al que apunta ``pw.stop``), y con dobles sin nada de eso. Sin navegador."""
from __future__ import annotations

from types import SimpleNamespace

from talos import _pwint


class _Gestor:
    def __init__(self, transporte):
        self._client = SimpleNamespace(_transport=transporte)

    def __exit__(self, *a):
        pass


def _transporte(pid=4321):
    return SimpleNamespace(_proc=SimpleNamespace(pid=pid), on_error_future=object())


def test_forma_vieja_transporte_en_la_conexion():
    t = _transporte()
    pw = SimpleNamespace(_impl_obj=SimpleNamespace(_connection=SimpleNamespace(_transport=t)))
    assert _pwint.transporte(pw) is t
    assert _pwint.pid_driver(pw) == 4321


def test_forma_nueva_transporte_en_el_gestor_de_contexto():
    t = _transporte(777)
    g = _Gestor(t)
    pw = SimpleNamespace(_impl_obj=SimpleNamespace(_connection=SimpleNamespace()), stop=g.__exit__)
    assert _pwint.transporte(pw) is t
    assert _pwint.pid_driver(pw) == 777


def test_sin_internos_devuelve_none_y_no_lanza():
    for pw in (None, object(), SimpleNamespace(stop=lambda: None), SimpleNamespace(_impl_obj=SimpleNamespace())):
        assert _pwint.transporte(pw) is None
        assert _pwint.pid_driver(pw) is None
    assert _pwint.pid_driver(SimpleNamespace(_impl_obj=SimpleNamespace(
        _connection=SimpleNamespace(_transport=SimpleNamespace(_proc=SimpleNamespace(pid=0)))))) is None
