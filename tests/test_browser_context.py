"""``TalosBrowser.context()`` sin Chromium: candado de perfil (caso 02) y ``block_resources`` en todo contexto (caso
10), con el Playwright falso de ``_fake_pw``. Los mismos flujos con Chromium real están en ``test_browser_real.py``."""
import os
import threading
import types

import pytest
from _fake_pw import FakeContext, browser_with

from talos.browser import ProfileInUseError
from talos.config import Config
from talos.resource_block import ResourceBlocker


def _cfg(tmp_path, **kw):
    kw.setdefault("resource_cache", None)       # estas pruebas miden las rutas del bloqueador, no la caché inyectada
    return Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, **kw)


def _in_thread(fn):
    out = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as exc:  # noqa: BLE001
            out["error"] = exc
    t = threading.Thread(target=run)
    t.start()
    t.join(30)
    return out


# ---- candado de perfil -------------------------------------------------------------------------------------------
def test_segunda_apertura_concurrente_recibe_error_propio_y_no_borra_candados(tmp_path):
    br = browser_with(_cfg(tmp_path))
    with br.context("caso") as ctx:
        prof = br.profile_dir("caso")
        (prof / "SingletonLock").write_text("vivo")              # candado del Chromium VIVO del primero
        (prof / "lockfile").write_text("vivo")
        out = _in_thread(lambda: br.context("caso").__enter__())
        assert isinstance(out["error"], ProfileInUseError)
        assert out["error"].identity == "caso"
        assert (prof / "SingletonLock").exists() and (prof / "lockfile").exists()   # el segundo NO los tocó
        assert len(br._pw.chromium.launches) == 1                 # ni lanzó un segundo Chromium
        assert not ctx.closed
    # Al cerrar, otro hilo ya puede abrir; como dueño del candado borra los candados rancios de Chromium.
    out = _in_thread(lambda: _open_and_close(br, "caso"))
    assert "error" not in out
    assert not (prof / "SingletonLock").exists() and not (prof / "lockfile").exists()


def _open_and_close(br, identity):
    with br.context(identity):
        pass


def test_con_espera_la_segunda_apertura_entra_al_cerrar_la_primera(tmp_path):
    br = browser_with(_cfg(tmp_path, identity_wait_s=10))
    abierto, cerrar = threading.Event(), threading.Event()
    marcas = {}

    def primero():
        with br.context("caso"):
            abierto.set()
            cerrar.wait(10)
        marcas["cerro"] = threading.get_ident(), __import__("time").monotonic()

    h = threading.Thread(target=primero)
    h.start()
    abierto.wait(10)
    threading.Timer(0.3, cerrar.set).start()
    import time

    def segundo():
        with br.context("caso"):
            return time.monotonic()
    out = _in_thread(segundo)
    h.join(10)
    assert out["value"] > marcas["cerro"][1]


def test_parametro_identity_wait_s_por_contexto(tmp_path):
    br = browser_with(_cfg(tmp_path, identity_wait_s=30))
    with br.context("caso"):
        import time
        t0 = time.monotonic()
        out = _in_thread(lambda: br.context("caso", identity_wait_s=0).__enter__())
        assert isinstance(out["error"], ProfileInUseError) and time.monotonic() - t0 < 5


def test_reentrada_en_el_mismo_hilo_falla_ya(tmp_path):
    br = browser_with(_cfg(tmp_path, identity_wait_s=30))
    with br.context("caso"):
        with pytest.raises(ProfileInUseError) as ei:
            with br.context("caso"):
                pass
        assert ei.value.reason == "reentrant"


def test_candado_se_suelta_si_el_lanzamiento_revienta(tmp_path):
    br = browser_with(_cfg(tmp_path), factory=lambda: RuntimeError("chromium no arrancó"))
    with pytest.raises(RuntimeError):
        with br.context("caso"):
            pass
    br._pw.chromium.factory = FakeContext
    with br.context("caso"):                                       # libre: no quedó tomado
        pass


def test_si_falla_tras_lanzar_se_cierra_chromium_y_se_suelta(tmp_path):
    holder = {}

    def factory():
        holder["ctx"] = FakeContext(init_raises=True)
        return holder["ctx"]
    br = browser_with(_cfg(tmp_path), factory=factory)
    with pytest.raises(RuntimeError):
        with br.context("caso"):
            pass
    assert holder["ctx"].closed                                    # no queda un Chromium vivo con el perfil
    br._pw.chromium.factory = FakeContext
    with br.context("caso"):
        pass


def test_candado_se_suelta_aunque_el_navegador_haya_muerto(tmp_path):
    br = browser_with(_cfg(tmp_path), factory=lambda: FakeContext(close_raises=True))
    with br.context("caso") as ctx:
        ctx.dead = True
    br._pw.chromium.factory = FakeContext
    out = _in_thread(lambda: _open_and_close(br, "caso"))
    assert "error" not in out


@pytest.mark.skipif(os.name != "nt", reason="lockfile de Chromium solo en Windows")
def test_lockfile_no_borrable_es_chromium_huerfano_vivo(tmp_path, monkeypatch):
    # Un Chromium vivo tiene 'lockfile' abierto sin compartir borrado: unlink → PermissionError. Lanzar otro
    # reventaría con TargetClosedError; se falla antes con un error propio (y se suelta el candado de Talos).
    import talos.browser as B
    monkeypatch.setattr(B, "_CHROMIUM_EXIT_GRACE_S", 0.3)
    br = browser_with(_cfg(tmp_path))
    prof = br.profile_dir("caso")
    (prof / "lockfile").write_text("x")
    real_unlink = type(prof).unlink
    negar = [10 ** 6]                                              # cuántas veces más se niega el borrado

    def unlink(self, *a, **k):
        if self.name == "lockfile" and negar[0] > 0:
            negar[0] -= 1
            raise PermissionError(13, "sharing violation")
        return real_unlink(self, *a, **k)
    monkeypatch.setattr(type(prof), "unlink", unlink)
    with pytest.raises(ProfileInUseError) as ei:
        with br.context("caso"):
            pass
    assert ei.value.reason == "chromium_alive"
    assert not br._pw.chromium.launches
    # Un Chromium que termina de morir DENTRO del margen (lo mató el watchdog) no es huérfano: se espera y se lanza.
    negar[0] = 2
    with br.context("caso"):
        pass
    assert len(br._pw.chromium.launches) == 1 and not (prof / "lockfile").exists()


# ---- block_resources en todo contexto ----------------------------------------------------------------------------
class _Route:
    def __init__(self, rtype):
        self.request = types.SimpleNamespace(resource_type=rtype)
        self.calls = []

    def abort(self):
        self.calls.append("abort")

    def fallback(self):
        self.calls.append("fallback")


def test_block_resources_de_config_se_instala_en_el_contexto(tmp_path):
    br = browser_with(_cfg(tmp_path, block_resources=("Image", "font")))
    with br.context("caso") as ctx:
        assert [p for p, _ in ctx.routes] == ["**/*"]
        blk = ctx.routes[0][1]
        assert isinstance(blk, ResourceBlocker) and ctx.talos_resource_blocker is blk
        for t in ("image", "image", "font", "script", "document"):
            blk(_Route(t))
        assert br.blocked_resources(ctx) == {"image": 2, "font": 1}
        assert blk.total == 3


def test_block_resources_por_contexto_sobrescribe_config(tmp_path):
    br = browser_with(_cfg(tmp_path, block_resources=("image",)))
    with br.context("a", block_resources=()) as ctx:              # () = sin bloqueo para ESTE contexto
        assert not ctx.routes and not hasattr(ctx, "talos_resource_blocker")
        assert br.blocked_resources(ctx) == {}
    br2 = browser_with(_cfg(tmp_path))
    with br2.context("b", block_resources="media") as ctx:          # str suelto = un tipo
        assert ctx.talos_resource_blocker.types == {"media"}


def test_sin_block_resources_no_hay_ruta(tmp_path):
    br = browser_with(_cfg(tmp_path))
    with br.context("caso") as ctx:
        assert not ctx.routes


# ---- el runner hereda el bloqueo del contexto y no lo instala dos veces ------------------------------------------
class _Page:
    def __init__(self):
        self.routes = []
        self.url = "about:blank"

    def route(self, pattern, handler):
        self.routes.append((pattern, handler))


class _Ctx:
    def __init__(self, blocker=None):
        self.page = _Page()
        self.pages = [self.page]
        if blocker is not None:
            self.talos_resource_blocker = blocker


def _run_runner(monkeypatch, tmp_path, ctx, page_hook=None, **cfg_kw):
    """Corre el runner hasta el punto de instalación de rutas con un navegador falso; el primer paso revienta a
    propósito (no hace falta ejecutar la receta) y el runner devuelve un RunResult ok=False con su meta."""
    from contextlib import contextmanager

    from talos import RecipeRunner, Talos
    from talos import runner as R
    from talos.recipe import Field, Recipe

    class _FakeBrowser:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        @contextmanager
        def context(self, **kw):
            yield ctx

    monkeypatch.setattr(R, "TalosBrowser", _FakeBrowser)

    def _boom(*a, **k):
        raise RuntimeError("fin de la prueba")
    monkeypatch.setattr(R.RecipeRunner, "_ensure_session", _boom)
    talos = Talos(config=_cfg(tmp_path, learn_transport=False, **cfg_kw))
    talos.capture_evidence = False
    rr = RecipeRunner(talos)
    rec = Recipe(name="r", start_url="https://p.test/x", fields=[Field(name="ok", optional=False)]).goto(
        "https://p.test/x")
    return rr._run_impl(rec, "1", page_hook=page_hook)


def test_runner_no_reinstala_el_bloqueo_del_contexto(monkeypatch, tmp_path):
    blk = ResourceBlocker(("image",))
    ctx = _Ctx(blk)
    res = _run_runner(monkeypatch, tmp_path, ctx, block_resources=("image",))
    assert ctx.page.routes == []                                   # ya está en el contexto: nada por página
    assert res.meta["blocked_resources"] == {}
    blk(_Route("image"))                                           # la cuenta es la del contexto (viva)
    assert blk.snapshot() == {"image": 1}


def test_runner_con_page_hook_conserva_la_precedencia(monkeypatch, tmp_path):
    # WriteGuard deja pasar las lecturas con continue_(), que esconde la petición a las rutas de CONTEXTO. El
    # runner registra el MISMO handler en la página después del hook (corre primero, como antes del cambio).
    blk = ResourceBlocker(("image",))
    ctx = _Ctx(blk)
    orden = []
    res = _run_runner(monkeypatch, tmp_path, ctx, page_hook=lambda page: orden.append("hook"),
                      block_resources=("image",))
    assert orden == ["hook"]
    assert [h for _, h in ctx.page.routes] == [blk]                # una sola ruta extra: el mismo bloqueador
    assert "blocked_resources" in res.meta


def test_runner_con_contexto_ajeno_instala_por_pagina_como_antes(monkeypatch, tmp_path):
    ctx = _Ctx(blocker=None)                                       # contexto que no creó TalosBrowser
    res = _run_runner(monkeypatch, tmp_path, ctx, block_resources=("image",))
    assert len(ctx.page.routes) == 1 and isinstance(ctx.page.routes[0][1], ResourceBlocker)
    assert res.meta["blocked_resources"] == {}


def test_runner_sin_block_resources_no_toca_rutas_ni_meta(monkeypatch, tmp_path):
    ctx = _Ctx(blocker=None)
    res = _run_runner(monkeypatch, tmp_path, ctx)
    assert ctx.page.routes == [] and "blocked_resources" not in res.meta
