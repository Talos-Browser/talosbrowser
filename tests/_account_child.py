"""Procesos hijos de las pruebas de :mod:`talos.account` (``multiprocessing`` con *spawn*: deben ser importables)."""
import os
import time


def _host(storage_dir, base, **kw):
    from _http_ctx import login_http
    from talos.account import SessionHost
    return SessionHost("cuenta", storage_dir=storage_dir, check_url=base + "/panel", login_when="url:/login",
                       login=kw.pop("login", None) or login_http(base), **kw)


def ensure(storage_dir, base, ready, out, login_delay_s=0.0):
    """Asegura la sesión de la cuenta en ESTE proceso (inicio de sesión lento si ``login_delay_s``) y reporta
    ``(pid, inicios_de_este_proceso, valor_dato)``."""
    from _http_ctx import HttpContext, login_http
    base_login = login_http(base)

    def lento(page):
        ready.set()                              # el padre arranca su ensure_login MIENTRAS este inicia sesión
        time.sleep(login_delay_s)
        base_login(page)

    host = _host(storage_dir, base, login=lento)
    ctx = HttpContext()
    try:
        host.ensure_login(ctx, timeout_s=60)
        p = ctx.new_page()
        p.goto(base + "/dato")
        out.put((os.getpid(), host.logins, "DATO-42" in p.content()))
    except Exception as exc:  # noqa: BLE001
        out.put((os.getpid(), host.logins, type(exc).__name__))
    finally:
        ready.set()


def lease_tasks(storage_dir, base, machine_wide, hold_s, ready, go, out, n=3):
    """``n`` hilos piden un préstamo (contexto propio) a la vez, lo retienen ``hold_s`` y reportan sus intervalos
    ``(inicio, fin)`` en reloj de pared (o el tipo de la excepción). Avisa con ``ready`` y arranca con ``go``."""
    import threading
    from _http_ctx import HttpContext
    host = _host(storage_dir, base, max_concurrent=2, machine_wide=machine_wide)
    res, mu = [], threading.Lock()

    def tarea():
        try:
            with host.lease(HttpContext(), timeout_s=30):
                a = time.time()
                time.sleep(hold_s)
                b = time.time()
            with mu:
                res.append((a, b))
        except Exception as exc:  # noqa: BLE001
            with mu:
                res.append(type(exc).__name__)
    ready.set()
    go.wait(60)
    hs = [threading.Thread(target=tarea) for _ in range(n)]
    for h in hs:
        h.start()
    for h in hs:
        h.join(60)
    out.put(res)


def hold(storage_dir, base, what, ready, stop):
    """Con ``machine_wide``: ``what="lease"`` retiene un préstamo; ``what="beat"`` es el proceso que late (toma el
    relevo del latido). Avisa con ``ready`` y espera ``stop`` (o que el padre lo mate)."""
    from _http_ctx import HttpContext
    host = _host(storage_dir, base, machine_wide=True)
    try:
        if what == "lease":
            with host.lease(HttpContext(), timeout_s=30):
                ready.set()
                stop.wait(60)
        else:
            host.start_heartbeat(0.05)
            t0 = time.monotonic()
            while not (host._beat_owner is not None and host._beat_owner.held) and time.monotonic() - t0 < 30:
                time.sleep(0.02)
            ready.set()
            stop.wait(60)
    finally:
        host.close()


def ensure_timed(storage_dir, base, ready, go, out):
    """Avisa con ``ready``, espera ``go`` y pide la sesión con un plazo PROPIO largo (30 s); reporta
    ``(segundos, resultado)``: mide si un líder colgado de otro proceso lo arrastra."""
    from _http_ctx import HttpContext
    host = _host(storage_dir, base, login_timeout_s=30)
    ready.set()
    go.wait(60)
    t0 = time.monotonic()
    try:
        host.ensure_login(HttpContext())
        r = "ok"
    except Exception as exc:  # noqa: BLE001
        r = type(exc).__name__
    out.put((time.monotonic() - t0, r))


def hold_login_lock(storage_dir, ready):
    """Toma el candado de inicio de sesión de la cuenta y se queda colgado (el padre lo mata)."""
    from talos.account import SessionHost
    from talos.profilelock import ProfileLock
    folder = SessionHost.account_folder("cuenta", storage_dir)
    ProfileLock(folder / "login", "cuenta:cuenta:inicio").acquire()
    ready.set()
    time.sleep(120)
