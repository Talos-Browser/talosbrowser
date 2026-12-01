"""``talos._hilo.hilo_id``: número propio de cada hilo, que no se hereda aunque el ident sí (Linux)."""
import threading

from _hilos import en_hilo_con_ident, ident_de_un_hilo_muerto
from talos._hilo import hilo_id


def test_estable_en_un_hilo_y_distinto_entre_hilos():
    yo = hilo_id()
    assert hilo_id() == yo
    otros = []
    hs = [threading.Thread(target=lambda: otros.append((hilo_id(), hilo_id()))) for _ in range(8)]
    for h in hs:
        h.start()
    for h in hs:
        h.join()
    assert all(a == b for a, b in otros)
    assert len({a for a, _ in otros} | {yo}) == 9


def test_un_hilo_con_el_ident_de_uno_muerto_tiene_otro_numero(monkeypatch):
    caja = {}
    muerto = threading.Thread(target=lambda: caja.setdefault("n", hilo_id()))
    muerto.start()
    muerto.join()
    n = en_hilo_con_ident(monkeypatch, muerto.ident, hilo_id)
    assert isinstance(n, int) and n != caja["n"]


def test_el_ayudante_simula_el_ident_heredado(monkeypatch):
    ident = ident_de_un_hilo_muerto()
    assert en_hilo_con_ident(monkeypatch, ident, lambda: threading.get_ident()) == ident
    assert threading.get_ident() != ident                     # el hilo que llama sigue con el suyo
