"""Vigía del árbol del navegador en POSIX (Linux/macOS). Se ejecuta como SCRIPT independiente (``python -I -S
_vigia.py <pid_raiz> <tope_mb|0>``), solo con la librería estándar: no importa ``talos`` para arrancar rápido.

Contrato: su ``stdin`` es el extremo de lectura de un pipe cuyo extremo de escritura tiene Python. Cuando Python
muere (incluso con SIGKILL) o cierra el pipe, el SO entrega EOF y el vigía mata con SIGKILL el árbol del ``pid_raiz``
(el driver de Playwright) y todo lo que haya visto colgar de él, aunque ya esté huérfano (Chromium se reasigna a otro
padre si el driver muere antes). Equivale a ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` de Windows.

Con ``tope_mb`` también vigila la memoria del árbol (RSS anónimo: residente menos compartido, en ``/proc``): al pasar
el tope mata el proceso más grande que no sea la raíz. Es una aplicación BLANDA (se mide cada ``_PERIODO_S``; entre
dos lecturas el árbol puede pasarse), a diferencia de ``memory.max`` de un cgroup.
"""
import os
import select
import signal
import sys
import time

_PERIODO_S = 0.2
_PAGINA = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def _foto_proc():
    """{pid: (ppid, inicio, rss_anonimo_bytes, zombi)} leyendo ``/proc``."""
    out = {}
    for nombre in os.listdir("/proc"):
        if not nombre.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % nombre, "rb") as f:
                datos = f.read().decode("utf-8", "replace")
            resto = datos.rpartition(")")[2].split()
            estado, ppid, inicio = resto[0], int(resto[1]), resto[19]
            rss = 0
            try:
                with open("/proc/%s/statm" % nombre, "rb") as f:
                    m = f.read().split()
                rss = max(0, int(m[1]) - int(m[2])) * _PAGINA
            except (OSError, ValueError, IndexError):
                pass
            out[int(nombre)] = (ppid, inicio, rss, estado == "Z")
        except (OSError, ValueError, IndexError):
            continue
    return out


def _foto_ps():
    """Respaldo sin ``/proc`` (macOS): ``ps``. El inicio no se conoce, se usa el pid como marca."""
    import subprocess
    out = {}
    try:
        txt = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss=,stat="], capture_output=True, text=True,
                             timeout=5).stdout
    except Exception:  # noqa: BLE001
        return out
    for linea in txt.splitlines():
        p = linea.split()
        if len(p) >= 4 and p[0].isdigit() and p[1].isdigit():
            out[int(p[0])] = (int(p[1]), "0", int(p[2] or 0) * 1024 if p[2].isdigit() else 0, p[3].startswith("Z"))
    return out


_foto = _foto_proc if os.path.isdir("/proc") else _foto_ps


def _descendientes(foto, raiz):
    """Descendientes de ``raiz`` (un pid o varios)."""
    hijos = {}
    for pid, (ppid, _i, _r, _z) in foto.items():
        hijos.setdefault(ppid, []).append(pid)
    visto, pila = set(), list(raiz) if isinstance(raiz, (set, list, tuple)) else [raiz]
    while pila:
        for h in hijos.get(pila.pop(), ()):
            if h not in visto:
                visto.add(h)
                pila.append(h)
    return visto


def _tipo(pid):
    """Etiqueta corta del proceso (``--type=`` de Chromium o el ejecutable) para el mensaje de la matanza."""
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            args = f.read().decode("utf-8", "replace").split("\0")
        for a in args:
            if a.startswith("--type="):
                return a[7:]
        return os.path.basename(args[0]) or "?"
    except (OSError, IndexError):
        return "?"


def _matar(pids):
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def main(argv):
    raiz = int(argv[1])
    tope = int(argv[2]) * 1048576 if len(argv) > 2 and int(argv[2]) > 0 else 0
    yo = os.getpid()
    ini_raiz = None         # inicio de la raíz: si el pid se reutiliza, no se toca
    conocidos = {}          # pid -> inicio: lo visto colgando de la raíz (sobrevive a que el padre muera)
    while True:
        try:
            foto = _foto()
        except Exception:  # noqa: BLE001 — un fallo de lectura no tumba al vigía
            foto = {}
        if ini_raiz is None and raiz in foto:
            ini_raiz = foto[raiz][1]
        # Desde la raíz viva y desde lo recordado que sigue vivo (mismo inicio): los hijos que lanza un proceso ya
        # huérfano (Chromium tras morir el driver) no cuelgan de la raíz y antes no se veían (pasada f6).
        raices = [p for p, ini in conocidos.items() if p in foto and foto[p][1] == ini]
        if raiz in foto and foto[raiz][1] == ini_raiz:
            raices.append(raiz)
        arbol = _descendientes(foto, raices)
        arbol.discard(yo)
        for pid in arbol:
            conocidos[pid] = foto[pid][1]
        # un pid recordado solo cuenta si sigue vivo con el MISMO inicio (el SO reutiliza pids)
        vivos = {p for p, ini in conocidos.items() if p in foto and foto[p][1] == ini and not foto[p][3]}
        for p in [p for p in conocidos if p not in vivos]:
            del conocidos[p]
        if tope and vivos:
            total = sum(foto[p][2] for p in vivos) + (foto[raiz][2] if raiz in foto else 0)
            if total > tope:
                candidatos = [p for p in vivos if p != raiz]
                if candidatos:
                    victima = max(candidatos, key=lambda p: foto[p][2])
                    sys.stderr.write("vigia: tope de memoria superado (%d MB), se mata el pid %d (%s, %d MB)\n"
                                     % (total // 1048576, victima, _tipo(victima), foto[victima][2] // 1048576))
                    _matar([victima])
        try:
            listos, _, _ = select.select([0], [], [], _PERIODO_S)
            if listos and not os.read(0, 4096):
                break                     # EOF: Python murió o cerró el pipe
        except (OSError, ValueError):
            break
    for _ in range(3):                    # varias pasadas: lo que nazca durante la matanza también cae
        try:
            foto = _foto()
        except Exception:  # noqa: BLE001
            foto = {}
        raiz_viva = raiz in foto and foto[raiz][1] == ini_raiz
        # lo recordado, solo si sigue siendo el MISMO proceso (mismo inicio): un pid reutilizado no se toca
        recordados = {p for p, ini in conocidos.items() if p in foto and foto[p][1] == ini}
        pids = _descendientes(foto, recordados | ({raiz} if raiz_viva else set())) | recordados
        pids.discard(yo)
        if raiz_viva:
            pids.add(raiz)
        _matar(pids)
        time.sleep(0.05)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
