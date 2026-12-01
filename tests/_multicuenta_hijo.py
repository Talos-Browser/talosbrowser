"""Proceso hijo de la prueba multicuenta (``multiprocessing`` con *spawn*): otro «contenedor» con el mismo volumen de perfiles."""
import time


def abrir_y_retener(storage_dir, identidad, base, listo, soltar, out, cfg_kw=None):
    """Abre ``identidad`` en ESTE proceso, inicia sesión, reporta lo que ve y retiene el perfil hasta ``soltar``."""
    import warnings

    from _multicuenta_sitio import mirar
    from talos.browser import TalosBrowser
    from talos.config import Config
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cfg = Config(storage_dir=storage_dir, **(cfg_kw or {}))
    try:
        with TalosBrowser(cfg) as nav, nav.context(identidad, identity_wait_s=0) as ctx:
            page = ctx.new_page()
            page.goto(base + f"/login?u={identidad}")
            page.wait_for_load_state("load")
            out.put(("visto", mirar(page)))
            listo.set()
            soltar.wait(60)
        out.put(("cerrado", None))
    except Exception as exc:  # noqa: BLE001
        out.put(("error", type(exc).__name__))
        listo.set()


def intentar(storage_dir, identidad, out, cfg_kw=None):
    """Intenta abrir ``identidad`` sin esperar y reporta qué pasó (``ProfileInUseError`` si la tiene otro proceso)."""
    import warnings

    from talos.browser import TalosBrowser
    from talos.config import Config
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cfg = Config(storage_dir=storage_dir, **(cfg_kw or {}))
    t0 = time.monotonic()
    try:
        with TalosBrowser(cfg) as nav, nav.context(identidad, identity_wait_s=0):
            out.put(("abierto", time.monotonic() - t0))
    except Exception as exc:  # noqa: BLE001
        out.put((type(exc).__name__, getattr(exc, "reason", None)))
