"""Job Object de Windows para el árbol de procesos del navegador (opt-in: ``Config.kill_on_close`` /
``Config.memory_limit_mb``).

Medido (``docs/DISENO.md`` §7): con ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` el árbol
(driver node + Chromium) muere cuando se cierra el último handle del job, incluso si Python muere a la fuerza; con
``JOB_OBJECT_LIMIT_JOB_MEMORY`` (tope de COMMIT del job, no de RAM física) una reserva excesiva falla dentro del
renderer (``RangeError``) sin tumbar el navegador ni el servidor.

El job envuelve solo al DRIVER de Playwright (proceso ``node``) y a lo que éste lance después: debe asignarse justo
tras arrancar el driver y ANTES de abrir Chromium, porque los hijos heredan el job. Nunca toca procesos ajenos: el
driver se identifica como el hijo ``node`` NUEVO de este proceso (psutil; si no es concluyente, el pid que expone
el transporte de Playwright, con fallback).

En Linux/macOS (POSIX) no hay Job Object: se lanza un vigía (``talos/_vigia.py``, proceso aparte con un pipe cuyo
EOF dispara la matanza del árbol del driver, también si Python muere con SIGKILL) que además aplica ``memory_limit_mb``
vigilando el RSS anónimo del árbol en ``/proc`` (aplicación BLANDA, no ``memory.max``). Si algo falla, no hace nada y
lo dice UNA vez en el log.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import weakref
from typing import Any, Optional

log = logging.getLogger("talos.jobobject")

_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JobObjectExtendedLimitInformation = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001

_avisado: set[str] = set()
_avisado_mu = threading.Lock()
# Serializa «arrancar el driver + descubrir su pid»: sin esto, dos hilos que arrancan a la vez verían el node del otro.
arranque_mu = threading.RLock()


def _avisar_una_vez(clave: str, msg: str, *args: Any) -> None:
    with _avisado_mu:
        if clave in _avisado:
            return
        _avisado.add(clave)
    log.warning(msg, *args)


def _es_windows() -> bool:
    return sys.platform == "win32"


def disponible() -> bool:
    """¿Hay mecanismo en esta plataforma? Windows: Job Object. POSIX: el vigía de ``_vigia.py``."""
    return sys.platform == "win32" or os.name == "posix"


def _nodes_hijos_nativo() -> set[int]:
    """Hijos directos ``node`` sin psutil: Toolhelp32 en Windows, ``/proc`` en Linux, ``ps`` en otro POSIX."""
    yo = os.getpid()
    out: set[int] = set()
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class _PE(ctypes.Structure):
                _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                            ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
            k.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PE)]
            k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PE)]
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            h = k.CreateToolhelp32Snapshot(0x2, 0)          # TH32CS_SNAPPROCESS
            if h in (None, wintypes.HANDLE(-1).value):
                return out
            try:
                pe = _PE()
                pe.dwSize = ctypes.sizeof(_PE)
                ok = k.Process32FirstW(h, ctypes.byref(pe))
                while ok:
                    if pe.th32ParentProcessID == yo and pe.szExeFile.lower().startswith("node"):
                        out.add(int(pe.th32ProcessID))
                    ok = k.Process32NextW(h, ctypes.byref(pe))
            finally:
                k.CloseHandle(h)
        elif os.path.isdir("/proc"):
            for nombre in os.listdir("/proc"):
                if not nombre.isdigit():
                    continue
                try:
                    with open("/proc/%s/stat" % nombre, "rb") as f:
                        datos = f.read().decode("utf-8", "replace")
                    comm = datos[datos.index("(") + 1:datos.rindex(")")]
                    ppid = int(datos.rpartition(")")[2].split()[1])
                except (OSError, ValueError, IndexError):
                    continue
                if ppid != yo:
                    continue
                if not comm.lower().startswith("node"):      # el driver real renombra su ``comm``: se mira argv[0]
                    try:
                        with open("/proc/%s/cmdline" % nombre, "rb") as f:
                            argv0 = f.read().split(b"\0", 1)[0].decode("utf-8", "replace")
                    except OSError:
                        continue
                    if not os.path.basename(argv0).lower().startswith("node"):
                        continue
                out.add(int(nombre))
        else:
            txt = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True,
                                 timeout=5).stdout
            for linea in txt.splitlines():
                p = linea.split(None, 2)
                if len(p) == 3 and p[1] == str(yo) and os.path.basename(p[2]).lower().startswith("node"):
                    out.add(int(p[0]))
    except Exception:  # noqa: BLE001 — sin certeza, vacío (no concluyente)
        return set()
    return out


def _nodes_hijos() -> set[int]:
    """Pids de los hijos DIRECTOS ``node`` de este proceso. Con psutil si está; si no, la vía nativa del SO."""
    try:
        import psutil
    except ImportError:
        return _nodes_hijos_nativo()
    out: set[int] = set()
    try:
        for p in psutil.Process().children(recursive=False):
            try:
                # En Linux el driver de Playwright renombra su hilo principal (``comm``): se mira también argv[0]
                argv = p.cmdline()
                if p.name().lower().startswith("node") or (
                        argv and os.path.basename(argv[0]).lower().startswith("node")):
                    out.add(p.pid)
            except psutil.Error:
                continue
    except psutil.Error:
        pass
    return out


def instantanea_drivers() -> set[int]:
    """Foto de los ``node`` hijos ANTES de arrancar un driver (para descubrir el nuevo con :func:`pid_driver_nuevo`)."""
    return _nodes_hijos()


def _pid_privado(pw: Any) -> Optional[int]:
    """Fallback: pid del proceso del driver según el transporte de Playwright (atributos PRIVADOS, best-effort)."""
    from . import _pwint
    return _pwint.pid_driver(pw)


def pid_driver_nuevo(antes: set[int], pw: Any = None) -> Optional[int]:
    """Pid del driver recién arrancado. Primero el pid que expone el transporte de Playwright, si es un ``node`` hijo
    de este proceso: es exacto aunque otro hilo arranque a la vez un driver SIN job (``arranque_mu`` solo serializa
    los arranques con job, y la foto de ``antes`` vería también ese ``node`` ajeno). Si no, el ÚNICO ``node`` hijo
    que no estaba en ``antes``; con cero o varios candidatos, ``None`` (no concluyente: se corre sin job)."""
    hijos = _nodes_hijos()
    pid = _pid_privado(pw) if pw is not None else None
    if pid is not None and pid in hijos:
        return pid
    nuevos = hijos - antes
    if len(nuevos) == 1:
        return next(iter(nuevos))
    return None


def crear_job(kill_on_close: bool, memory_limit_mb: Optional[int]) -> Any:
    """Crea el Job Object con los límites pedidos y devuelve su handle (int). ``OSError`` si falla."""
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Io(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("r", "w", "o", "rb", "wb", "ob")]

    class _Ext(ctypes.Structure):
        _fields_ = [("Basic", _Basic), ("Io", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.CreateJobObjectW(None, None)
    if not h:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW")
    info = _Ext()
    if kill_on_close:
        info.Basic.LimitFlags |= _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if memory_limit_mb:
        info.Basic.LimitFlags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
        info.JobMemoryLimit = int(memory_limit_mb) * 1048576
    if not k.SetInformationJobObject(h, _JobObjectExtendedLimitInformation, ctypes.byref(info),
                                     ctypes.sizeof(info)):
        err = ctypes.get_last_error()
        k.CloseHandle(h)
        raise OSError(err, "SetInformationJobObject")
    return h


def _asignar(h: Any, pid: int) -> None:
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    hp = k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
    if not hp:
        raise OSError(ctypes.get_last_error(), "OpenProcess")
    try:
        if not k.AssignProcessToJobObject(h, hp):
            raise OSError(ctypes.get_last_error(), "AssignProcessToJobObject")
    finally:
        k.CloseHandle(hp)


def poner_driver_en_job(pid: Optional[int], kill_on_close: bool, memory_limit_mb: Optional[int]) -> Any:
    """Mete el proceso ``pid`` (el driver) en un job nuevo. Devuelve el handle, o ``None`` si no aplica o falla (un
    solo aviso en el log por causa). No lanza nunca: el job es una red de seguridad, no un requisito de la corrida."""
    if not (kill_on_close or memory_limit_mb):
        return None
    if not disponible():
        _avisar_una_vez("plataforma", "kill_on_close/memory_limit_mb: sin mecanismo en esta plataforma; se ignoran")
        return None
    if not pid:
        _avisar_una_vez("pid", "kill_on_close/memory_limit_mb: no se pudo identificar el driver de Playwright; "
                        "el navegador corre sin Job Object")
        return None
    if not _es_windows():
        return _lanzar_vigia(pid, memory_limit_mb)
    h = None
    try:
        h = crear_job(kill_on_close, memory_limit_mb)
        _asignar(h, pid)
        return h
    except Exception as exc:  # noqa: BLE001 — sin job se corre igual
        if h:
            cerrar_job(h)
        _avisar_una_vez("asignar", "kill_on_close/memory_limit_mb: no se pudo asignar el driver al Job Object (%s); "
                        "el navegador corre sin él", exc)
        return None


_vigias: "weakref.WeakSet[Vigia]" = weakref.WeakSet()


def _soltar_en_hijo() -> None:
    """Tras un ``fork`` (p. ej. ``multiprocessing`` con «fork»), el hijo hereda el extremo de escritura del pipe: si
    lo conservara, la muerte del padre no daría EOF mientras el hijo viva y el árbol quedaría huérfano. El hijo
    cierra SU copia (la del padre sigue intacta) y olvida el vigía."""
    for v in list(_vigias):
        p, v.proc = v.proc, None
        try:
            if p is not None and p.stdin is not None:
                p.stdin.close()
        except Exception:  # noqa: BLE001
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_soltar_en_hijo)


class Vigia:
    """Handle POSIX equivalente al del Job Object: tiene el extremo de escritura del pipe del vigía."""

    def __init__(self, proc: "subprocess.Popen[bytes]") -> None:
        self.proc = proc
        _vigias.add(self)

    def cerrar(self) -> None:
        """Cierra el pipe (EOF): el vigía mata lo que siga vivo del árbol y sale. Espera un momento a que termine."""
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            p.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass


def _lanzar_vigia(pid: int, memory_limit_mb: Optional[int]) -> Optional[Vigia]:
    """Lanza ``_vigia.py`` vigilando el árbol de ``pid``. No lanza nunca: ``None`` si falla (con un aviso)."""
    try:
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_vigia.py")
        proc = subprocess.Popen([sys.executable, "-I", "-S", script, str(int(pid)), str(int(memory_limit_mb or 0))],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True, close_fds=True)
        return Vigia(proc)
    except Exception as exc:  # noqa: BLE001 — sin vigía se corre igual
        _avisar_una_vez("vigia", "kill_on_close/memory_limit_mb: no se pudo lanzar el vigía (%s); "
                        "el navegador corre sin él", exc)
        return None


def cerrar_job(h: Any) -> None:
    """Cierra el handle del job (con KILL_ON_JOB_CLOSE mata lo que siga vivo dentro). Idempotente por el llamador.
    En POSIX cierra el pipe del vigía (misma garantía)."""
    if not h or not disponible():
        return
    if isinstance(h, Vigia):
        h.cerrar()
        return
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass
