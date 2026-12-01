"""Proceso hijo para las pruebas entre procesos de ``talos.hostgate`` (archivo compartido). Uso:

    python _hostgate_child.py brake <archivo> <url> <segundos>      # informa un 429 (alto de <segundos>) y sale
    python _hostgate_child.py wait_probe <archivo> <url> <dormir>   # espera; si es la prueba, duerme y informa 200
    python _hostgate_child.py lock_and_hang <archivo>               # toma el bloqueo del archivo y se cuelga
    python _hostgate_child.py probe_and_die <archivo> <url>         # toma la prueba y muere sin informar
    python _hostgate_child.py probe_report_idle <archivo> <url>     # toma la prueba; con «informa» (stdin) informa
                                                                    # 200 sin esperar el bloqueo y NO vuelve a llamar
                                                                    # a wait(); luego «cerrar» (close) o «salir»

Imprime una línea por hito (``listo``, ``prueba <t>``, ``pasa <t>``, ``tomado``) para que la prueba sincronice."""
import os
import sys
import threading
import time

from talos.hostgate import HostGate, _Archivo


def _decir(*partes) -> None:
    print(" ".join(str(p) for p in partes), flush=True)


def main(argv) -> int:
    modo, archivo = argv[1], argv[2]
    if modo == "brake":
        url, segundos = argv[3], float(argv[4])
        gate = HostGate(shared_file=archivo, base_s=segundos, jitter_s=0.0)
        gate.report(url, 429)
        _decir("hecho", gate.blocked_until(url))
        return 0
    if modo == "wait_probe":
        url, dormir = argv[3], float(argv[4])
        gate = HostGate(shared_file=archivo, jitter_s=0.0, poll_s=0.05, probe_timeout_s=30.0)
        _decir("listo")
        gate.wait(url)
        t = time.time()
        if gate.stats["probes"]:
            _decir("prueba", t)
            time.sleep(dormir)
            gate.report(url, 200)
        else:
            _decir("pasa", t)
        return 0
    if modo == "lock_and_hang":
        with _Archivo(archivo).bloqueo(True) as tomado:
            _decir("tomado" if tomado else "ocupado")
            time.sleep(600)
        return 0
    if modo == "probe_and_die":
        url = argv[3]
        gate = HostGate(shared_file=archivo, jitter_s=0.0, poll_s=0.05, probe_timeout_s=1.5)
        _decir("listo")
        gate.wait(url)
        _decir("prueba", time.time())
        os._exit(0)                       # muere con la prueba tomada: nunca informa
    if modo == "probe_report_idle":
        url = argv[3]
        gate = HostGate(shared_file=archivo, jitter_s=0.0, poll_s=0.05, probe_timeout_s=30.0)
        _decir("listo")
        gate.wait(url)
        _decir("prueba" if gate.stats["probes"] else "pasa")
        if sys.stdin.readline().strip() != "informa":
            return 3
        r = gate.report_detail(url, 200, blocking=False)     # como el manejador del navegador: no espera
        _decir("informado", int(r.brake), int(r.deferred), r.pending)
        if sys.stdin.readline().strip() == "cerrar":
            vacio = gate.close()
            vivos = sum(1 for h in threading.enumerate() if h.name == "talos-hostgate-publica" and h.is_alive())
            _decir("cerrado", int(vacio), gate.pending, vivos)
        return 0                          # «salir»: sin close(); lo pendiente lo publica atexit
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
