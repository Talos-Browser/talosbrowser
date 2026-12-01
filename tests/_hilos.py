"""Simula en cualquier SO lo que hace Linux: un hilo nuevo recibe de ``threading.get_ident()`` el identificador de un
hilo que ya terminó (medido en Linux: el hilo siguiente hereda el ident al instante; en Windows no)."""
import _thread
import threading


def ident_de_un_hilo_muerto() -> int:
    h = threading.Thread(target=lambda: None)
    h.start()
    h.join()
    return h.ident


def en_hilo_con_ident(monkeypatch, ident: int, fn):
    """Corre ``fn()`` en un hilo nuevo cuyo ``threading.get_ident()`` devuelve ``ident`` (solo mientras corre ``fn``:
    el arranque y el cierre del hilo ven el suyo). Devuelve el resultado o la excepción de ``fn``."""
    real = _thread.get_ident
    marcado: dict = {}
    monkeypatch.setattr(threading, "get_ident", lambda: ident if real() == marcado.get("r") else real())
    caja: dict = {}

    def cuerpo():
        marcado["r"] = real()
        try:
            caja["r"] = fn()
        except BaseException as exc:  # noqa: BLE001
            caja["e"] = exc
        finally:
            marcado.clear()

    h = threading.Thread(target=cuerpo)
    h.start()
    h.join(10)
    viejo = threading._active.get(ident)
    if isinstance(viejo, threading._DummyThread):     # current_thread() dentro de fn lo pudo registrar con ese ident
        threading._active.pop(ident, None)
    monkeypatch.setattr(threading, "get_ident", real)
    return caja.get("e", caja.get("r"))
