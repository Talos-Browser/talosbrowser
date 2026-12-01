"""Higiene del perfil: ``Config.clean_profile_cache`` borra la caché de Chromium sin tocar la sesión."""
import contextlib
import http.server
import threading

import pytest

from talos.browser import TalosBrowser, _acotar_cache_perfil, _limpiar_cache_perfil
from talos.config import Config, Headless


def test_default_apagado():
    assert Config().clean_profile_cache is False


def test_tope_por_defecto():
    # Por defecto desde 2026-10-21: la caché se conserva hasta 64 MiB y, pasado eso, se borra al cerrar.
    assert Config().profile_cache_max_mb == 64


@pytest.mark.parametrize("malo", [-1, 1.5, "64", True])
def test_tope_invalido(malo):
    with pytest.raises(ValueError):
        Config(profile_cache_max_mb=malo)


def _cache_falsa(prof, perfil="Default", sub="Cache", n=1000):
    d = prof / perfil / sub / "Cache_Data"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"f_{len(list(d.iterdir()))}").write_bytes(b"x" * n)


def test_acotar_por_debajo_no_toca_y_por_encima_borra_todo(tmp_path):
    _cache_falsa(tmp_path, n=600)
    _cache_falsa(tmp_path, "Profile 1", "DawnGraphiteCache", n=300)
    (tmp_path / "Default" / "Cookies").write_bytes(b"c")
    assert _acotar_cache_perfil(tmp_path, 900) == 0                  # 900 justo: no pasa del tope
    assert (tmp_path / "Default" / "Cache").is_dir() and (tmp_path / "Profile 1" / "DawnGraphiteCache").is_dir()
    assert _acotar_cache_perfil(tmp_path, 899) == 900                 # se cuentan todas las carpetas de todos los perfiles
    assert not (tmp_path / "Default" / "Cache").exists()
    assert not (tmp_path / "Profile 1" / "DawnGraphiteCache").exists()
    assert (tmp_path / "Default" / "Cookies").exists()


@pytest.mark.parametrize("kw, queda", [
    (dict(), True),                                                   # 2 MiB < 64 MiB por defecto: se conserva
    (dict(profile_cache_max_mb=1), False),                            # pasa del tope: se borra
    (dict(profile_cache_max_mb=None), True),                          # sin tope: lo de antes
    (dict(profile_cache_max_mb=0), True),
    (dict(profile_cache_max_mb=None, clean_profile_cache=True), False),   # clean_profile_cache manda
])
def test_cableado_del_tope_al_cerrar(tmp_path, kw, queda, caplog):
    import logging

    from _fake_pw import FakeContext, browser_with
    caplog.set_level(logging.INFO, logger="talos.browser")
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", **kw), FakeContext)
    _cache_falsa(br.profile_dir("a"), n=2 * 2**20)
    with br.context("a"):
        pass
    assert (br.profile_dir("a") / "Default" / "Cache").exists() is queda
    assert ("profile_cache_capped" in caplog.text) is (kw == dict(profile_cache_max_mb=1))


def test_borra_cache_y_conserva_sesion(tmp_path):
    for perfil in ("Default", "Profile 1"):
        for sub in ("Cache", "Code Cache", "GPUCache"):
            (tmp_path / perfil / sub / "data").mkdir(parents=True)
            (tmp_path / perfil / sub / "data" / "f").write_bytes(b"x" * 100)
        (tmp_path / perfil / "Cookies").write_bytes(b"c")
        (tmp_path / perfil / "Local Storage").mkdir()
        (tmp_path / perfil / "Service Worker" / "CacheStorage").mkdir(parents=True)
    (tmp_path / "Local State").write_text("{}")
    assert _limpiar_cache_perfil(tmp_path) == 600
    for perfil in ("Default", "Profile 1"):
        assert not (tmp_path / perfil / "Cache").exists()
        assert not (tmp_path / perfil / "Code Cache").exists()
        assert not (tmp_path / perfil / "GPUCache").exists()
        assert (tmp_path / perfil / "Cookies").exists()
        assert (tmp_path / perfil / "Local Storage").is_dir()
        assert (tmp_path / perfil / "Service Worker" / "CacheStorage").is_dir()
    assert (tmp_path / "Local State").exists()


def test_perfil_inexistente(tmp_path):
    assert _limpiar_cache_perfil(tmp_path / "no_existe") == 0


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@contextlib.contextmanager
def _servidor(golpes=None):
    """Página con un script cacheable de 256 KiB y una cookie persistente; ``golpes`` anota cada ruta pedida."""
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            if golpes is not None:
                golpes.append(self.path)
            if self.path == "/grande.js":
                cuerpo = b"/*" + b"x" * (256 * 1024) + b"*/"
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript")
                self.send_header("Cache-Control", "max-age=3600")
            else:
                cuerpo = b"<html><body>ok<script src='/grande.js'></script></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Set-Cookie", "k=v; Max-Age=3600; Path=/")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
@pytest.mark.parametrize("limpiar", [False, True])
def test_real_cierre_del_contexto_borra_o_no_la_cache(tmp_path, limpiar):
    """Cableado real: al cerrar el contexto, con la bandera no queda ``Default/Cache``; la cookie persistente sí."""
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, clean_profile_cache=limpiar, resource_cache=None)   # mide la caché NATIVA
    with _servidor() as url:
        with TalosBrowser(cfg) as br, br.context("cp") as ctx:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(url, wait_until="load")
    default = tmp_path / "cp" / "Default"
    assert (default / "Cache").exists() is (not limpiar)
    if limpiar:
        assert not (default / "Code Cache").exists()
    assert any(default.rglob("Cookies")), "la cookie persistente debe sobrevivir a la limpieza"


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
@pytest.mark.parametrize("kw, pedidos", [(dict(), 1), (dict(clean_profile_cache=True), 2)])
def test_real_bajo_el_tope_la_segunda_visita_sale_de_la_cache(tmp_path, kw, pedidos):
    """Chromium real, dos aperturas del mismo perfil: por debajo del tope (64 MiB por defecto) el script de 256 KiB
    se pide una sola vez; borrando la caché en cada cierre se pide dos veces."""
    from talos import browser as _B
    if _B._STEALTH_DRIVER == "patchright":
        pytest.skip("patchright inyecta los add_init_script con una ruta en el contexto: con ruta Chromium apaga la "
                    "caché HTTP (medido: el script se pide en cada visita)")
    golpes: list = []
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=None, **kw)   # caché NATIVA
    with _servidor(golpes) as url:
        for _ in range(2):
            with TalosBrowser(cfg) as br, br.context("cp") as ctx:
                pg = ctx.pages[0] if ctx.pages else ctx.new_page()
                pg.goto(url, wait_until="load")
    assert golpes.count("/grande.js") == pedidos


def test_si_la_limpieza_lanza_el_candado_se_suelta_y_no_tapa_el_resultado(tmp_path, monkeypatch):
    # En Python 3.10/3.11, Path.rglob lanza FileNotFoundError si una subcarpeta desaparece a mitad del recorrido (p. ej.
    # el Chromium anterior del perfil, de otro proceso, todavía saliendo). Antes ese error saltaba plock.release():
    # la identidad quedaba ocupada en el proceso para siempre (ProfileInUseError «reentrant»/«locked») y el error de
    # higiene reemplazaba el resultado del contexto.
    from pathlib import Path

    from _fake_pw import FakeContext, browser_with
    cfg = Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", clean_profile_cache=True,
                 clean_browser_metrics=True)
    br = browser_with(cfg, FakeContext)
    (br.profile_dir("a") / "Default" / "Cache" / "d").mkdir(parents=True)
    rglob = Path.rglob

    def revienta(self, patron):
        if self.name == "Cache":
            raise FileNotFoundError(2, "desapareció a mitad del recorrido", str(self))
        return rglob(self, patron)
    monkeypatch.setattr(Path, "rglob", revienta)
    with br.context("a") as ctx:
        assert isinstance(ctx, FakeContext)
    with br.context("a") as ctx:                       # el candado quedó libre: la misma identidad reabre
        assert isinstance(ctx, FakeContext)


@pytest.mark.parametrize("limpiar", [False, True])
def test_limpiar_o_acotar_no_tocan_la_cache_inyectada_del_perfil(tmp_path, limpiar):
    """``TalosResourceCache`` (resource_cache, alcance identity) vive en la raíz del perfil: ni el tope ni la
    limpieza de la caché de Chromium la cuentan ni la borran (tiene su propio tope)."""
    (tmp_path / "Default" / "Cache").mkdir(parents=True)
    (tmp_path / "Default" / "Cache" / "f").write_bytes(b"x" * 4096)
    (tmp_path / "TalosResourceCache").mkdir()
    (tmp_path / "TalosResourceCache" / "indice.sqlite").write_bytes(b"y" * 4096)
    liberados = _limpiar_cache_perfil(tmp_path) if limpiar else _acotar_cache_perfil(tmp_path, 1024)
    assert liberados >= 4096 and not (tmp_path / "Default" / "Cache").exists()
    assert (tmp_path / "TalosResourceCache" / "indice.sqlite").stat().st_size == 4096
    if not limpiar:   # la inyectada sola no cuenta para el tope de Chromium
        assert _acotar_cache_perfil(tmp_path, 1024) == 0
