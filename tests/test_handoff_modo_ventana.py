"""Auditoría del relevo humano (``talos.handoff``), sin navegador (dobles de ``test_handoff.py``).

* Modo ``"window"`` sin ``until``: docs/GUIA.md promete que basta con que el detector vea un desafío al empezar; la
  persona lo resuelve en la ventana (no hay botón «Listo») y el relevo debe terminar cuando el detector deja de verlo.
* ``timeout_s`` NaN: ``ahora >= deadline`` nunca es cierto; el relevo debe vencer, no esperar para siempre con el
  servidor y el token abiertos."""
import threading
import time

from talos.handoff import run_handoff

from tests.test_handoff import _Pagina


def _en_hilo(**kw):
    res: dict = {}
    pg = kw.pop("page")
    t = threading.Thread(target=lambda: res.setdefault("r", run_handoff(pg, **kw)), daemon=True)
    t.start()
    return t, res


def test_window_sin_until_termina_cuando_el_desafio_visto_desaparece():
    pg = _Pagina()                              # tipo "texto": el detector ve un desafío al empezar
    t, res = _en_hilo(page=pg, mode="window", timeout_s=12)
    time.sleep(1.2)
    assert t.is_alive()                         # mientras el desafío siga, espera
    pg.tipo = "ninguno"                         # la persona lo resolvió en la ventana
    t.join(10)
    assert not t.is_alive()
    r = res["r"]
    assert r.ok and r.how == "human" and r.mode == "window" and r.reason == "resuelto", r
    assert r.waited_s < 11                      # antes: esperaba hasta vencer (ok=False)


def test_window_sin_until_con_el_desafio_ahi_vence_sin_exito():
    pg = _Pagina()
    t, res = _en_hilo(page=pg, mode="window", timeout_s=2)
    t.join(10)
    assert not t.is_alive()
    r = res["r"]
    assert not r.ok and r.how == "timeout"      # RN-02: el desafío siguió ahí


def test_timeout_nan_vence_en_vez_de_esperar_para_siempre():
    for modo in ("remote", "window"):
        pg = _Pagina()
        t, res = _en_hilo(page=pg, mode=modo, timeout_s=float("nan"))
        t.join(10)
        assert not t.is_alive(), f"{modo}: con timeout_s=NaN el relevo no vence nunca"
        r = res["r"]
        assert not r.ok and r.how == "timeout", r
