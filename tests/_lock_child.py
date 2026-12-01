"""Procesos hijos de las pruebas del candado de perfil (``multiprocessing`` con *spawn*: deben ser importables)."""
import os


def hold(profile_dir, identity, ready, release, out):
    """Toma el candado, avisa con ``ready`` y lo suelta cuando ``release`` se activa (o al morir el proceso)."""
    from talos.profilelock import ProfileLock
    lock = ProfileLock(profile_dir, identity).acquire()
    out.put(os.getpid())
    ready.set()
    release.wait(60)
    lock.release()


def try_acquire(profile_dir, identity, wait_s, out):
    """Intenta el candado con ``wait_s`` y reporta ``("ok", None)`` o ``("busy", holder_pid)``."""
    from talos.profilelock import ProfileInUseError, ProfileLock
    try:
        lock = ProfileLock(profile_dir, identity).acquire(wait_s)
    except ProfileInUseError as exc:
        out.put(("busy", exc.holder_pid))
        return
    out.put(("ok", None))
    lock.release()
