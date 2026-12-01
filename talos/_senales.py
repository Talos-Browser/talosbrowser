"""Ctrl+C y SIGTERM con la API síncrona de Playwright (``Config.graceful_signals``, encendido por defecto).

La API sync de Playwright espera dentro de un greenlet «despachador» que corre el loop de asyncio. Una señal que llega
mientras se espera (casi siempre: ``page.wait_for_timeout``, un ``goto``, un relevo) ejecuta su manejador DENTRO de ese
greenlet: la excepción (``KeyboardInterrupt``, o ``SystemExit`` de un manejador de SIGTERM) lo mata y sube al greenlet
principal. Desde ahí cualquier llamada síncrona, como las de los ``finally`` de Talos (cerrar el contexto, guardar las
cookies, sellar el perfil), gira para siempre: ``_sync`` hace ``switch()`` a un greenlet muerto, que vuelve al instante.
Medido en Linux (2026-10-23): tras Ctrl+C el proceso quedó con la CPU al 100 % hasta matarlo. Sin manejador, SIGTERM
(``docker stop``) mata en seco: se pierden las cookies de sesión y lo cambiado en el perfil sellado desde que se abrió,
y el perfil en claro queda en ``/dev/shm`` (fuera de Docker, hasta reiniciar).

Aquí, mientras haya un :class:`~talos.browser.TalosBrowser` arrancado en el hilo principal, SIGINT con el manejador por
defecto de Python y SIGTERM sin manejar (``SIG_DFL``) pasan a uno que, si la señal cae en el despachador, lanza la
excepción en el greenlet que lo arrancó (``greenlet.throw``) y deja vivo el despachador: los ``finally`` cierran en
orden y el proceso sale (``KeyboardInterrupt``; SIGTERM → ``SystemExit(143)``, el código de antes). Una segunda SIGTERM
mata en seco. Un manejador propio del programa no se toca, y al parar el último navegador vuelve el anterior. Límite: una
señal que cae justo mientras corre un manejador de ``route`` (su propio greenlet) se lanza como siempre.
"""
from __future__ import annotations

import signal
import threading
from typing import Any

_mu = threading.Lock()
_usuarios = 0
_previos: dict = {}


def _lanzar(exc: BaseException) -> None:
    try:
        import greenlet
        g = greenlet.getcurrent()
    except Exception:  # noqa: BLE001 — sin greenlet no hay despachador
        g = None
    padre = getattr(g, "parent", None)
    if padre is not None and type(g).__name__ == "MainGreenlet":
        while padre.parent is not None:
            padre = padre.parent
        try:
            import asyncio
            loop = asyncio.get_running_loop()
        except Exception:  # noqa: BLE001
            loop = None
        padre.throw(exc)          # sube en quien esperaba; el despachador sigue vivo y retoma aquí en su próximo switch
        # De vuelta aquí, el principal ya pidió algo al driver (cerrar, guardar las cookies). El loop sigue dentro del
        # select que interrumpió la señal, con el plazo de antes (sin temporizadores, infinito), y no vería esa tarea
        # hasta la próxima E/S: medido en Linux, el cierre esperaba a que terminara la espera de la página. Se despierta.
        if loop is not None:
            try:
                loop.call_soon_threadsafe(lambda: None)
            except Exception:  # noqa: BLE001 — loop cerrado: nada que despertar
                pass
        return
    raise exc


def _al_sigint(signum: int, frame: Any) -> None:
    _lanzar(KeyboardInterrupt())


def _al_sigterm(signum: int, frame: Any) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)            # una segunda SIGTERM mata en seco
    _lanzar(SystemExit(128 + int(signum)))


def instalar(config: Any) -> bool:
    """Pone los manejadores (una vez por proceso, con cuenta de usuarios). ``False`` si no aplica: apagado, fuera del
    hilo principal o sin permiso para tocar las señales. Con un manejador propio del programa cuenta igual y no lo toca."""
    global _usuarios
    if getattr(config, "graceful_signals", True) is False or threading.current_thread() is not threading.main_thread():
        return False
    with _mu:
        if _usuarios == 0:
            _previos.clear()
            try:
                if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
                    _previos[signal.SIGINT] = signal.signal(signal.SIGINT, _al_sigint)
                if hasattr(signal, "SIGTERM") and signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, None):
                    _previos[signal.SIGTERM] = signal.signal(signal.SIGTERM, _al_sigterm)
            except (ValueError, OSError):  # sin permiso para tocar señales (incrustado): como antes
                return False
        _usuarios += 1
        return True


def soltar(puesto: bool) -> None:
    """Deshace :func:`instalar` cuando para el último navegador: vuelve el manejador anterior si sigue el nuestro."""
    global _usuarios
    if not puesto or threading.current_thread() is not threading.main_thread():
        return
    with _mu:
        _usuarios = max(0, _usuarios - 1)
        if _usuarios:
            return
        nuestros = {signal.SIGINT: _al_sigint, getattr(signal, "SIGTERM", None): _al_sigterm}
        for sig, previo in list(_previos.items()):
            try:
                if signal.getsignal(sig) is nuestros.get(sig):     # si el programa puso otro después, se respeta
                    signal.signal(sig, previo if previo is not None else signal.SIG_DFL)
            except (ValueError, OSError):
                pass
        _previos.clear()
