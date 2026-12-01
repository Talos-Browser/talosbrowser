"""``Config.merge_disable_features``: un solo ``--disable-features=`` con la unión Playwright + Talos + usuario.

Chromium se queda con la última aparición del switch; antes la de Talos (``CalculateNativeWinOcclusion``) anulaba la
lista de Playwright. Unitarias sobre ``launch_args`` y una prueba con Chromium real (servidores locales en 127.0.0.x,
puerto libre) que observa una función de la lista de Playwright (``ThirdPartyStoragePartitioning``) desde un iframe
de otro sitio: apagada con el flag, encendida sin él. Datos sintéticos."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from talos.browser import TalosBrowser
from talos.config import (
    PLAYWRIGHT_DISABLED_FEATURES_1_61,
    Config,
    Headless,
    fusionar_features,
    parsear_features_del_driver,
    playwright_features,
)


def _dis(args):
    return [a for a in args if a.startswith("--disable-features=")]


def _lista(args):
    (a,) = _dis(args)
    return a.split("=", 1)[1].split(",")


# --------------------------------------------------------------------------- #
# unitarias
# --------------------------------------------------------------------------- #
def test_por_defecto_encendido():
    assert Config().merge_disable_features is True


def test_invisible_une_playwright_y_talos_sin_duplicados():
    lista = _lista(Config(headless=Headless.INVISIBLE).launch_args())
    dis, _, _ = playwright_features()
    assert lista == list(dis) + ["CalculateNativeWinOcclusion"]
    assert len(lista) == len(set(lista))


def test_usuario_con_su_propio_disable_features_se_une_y_no_duplica():
    cfg = Config(headless=Headless.INVISIBLE,
                 extra_args=["--disable-features=Translate,MiFuncion", "--mute-audio"])
    args = cfg.launch_args()
    lista = _lista(args)                       # exactamente UNA aparición
    assert lista.count("Translate") == 1
    dis, _, _ = playwright_features()          # Playwright 1.61 trae Translate en su lista y 1.62+ no: se deriva
    esperado = list(dis) + [f for f in ("CalculateNativeWinOcclusion", "Translate", "MiFuncion") if f not in dis]
    assert lista == esperado                   # Playwright, luego Talos, luego el usuario, sin repetir
    assert lista[-1] == "MiFuncion"
    assert "AvoidUnnecessaryBeforeUnloadCheckSync" in lista
    assert args[-1] == "--mute-audio"


def test_flag_apagado_deja_los_args_de_antes():
    for modo in (Headless.INVISIBLE, Headless.NEW, Headless.VISIBLE, Headless.OLD):
        cfg = Config(headless=modo, merge_disable_features=False, extra_args=["--disable-features=X"])
        antes = Config(headless=modo, merge_disable_features=False, extra_args=["--disable-features=X"])
        args = cfg.launch_args()
        assert args == antes.launch_args()
        if modo == Headless.INVISIBLE:
            assert "--disable-features=CalculateNativeWinOcclusion" in args
        assert "--disable-features=X" in args      # sin fusionar: dos apariciones, como antes
    sin = Config(headless=Headless.INVISIBLE, merge_disable_features=False).launch_args()
    assert _dis(sin) == ["--disable-features=CalculateNativeWinOcclusion"]


def test_sin_disable_features_en_args_no_se_agrega_ninguno():
    """NEW/VISIBLE sin flags del usuario: Playwright pone el suyo, Talos no añade nada."""
    assert _dis(Config(headless=Headless.NEW).launch_args()) == []
    assert _dis(Config(headless=Headless.VISIBLE).launch_args()) == []


def test_enable_features_del_usuario_conserva_el_de_playwright():
    args = Config(headless=Headless.NEW, extra_args=["--enable-features=Foo", "--enable-features=Bar,Foo"]).launch_args()
    (e,) = [a for a in args if a.startswith("--enable-features=")]
    _, ena, _ = playwright_features()
    assert e.split("=", 1)[1].split(",") == list(ena) + ["Foo", "Bar"]


def test_fusionar_features_conserva_posicion_y_orden():
    r = fusionar_features(["--a", "--disable-features=B,C", "--x", "--disable-features=C,D"], "disable-features", ("A", "B"))
    assert r == ["--a", "--disable-features=A,B,C,D", "--x"]
    assert fusionar_features(["--a"], "disable-features", ("A",)) == ["--a"]


def test_parser_del_driver():
    js = '''disabledFeatures = [
      // See https://github.com/x/y/issues/1 "no"
      "Uno",
      "Dos",
    ].filter(Boolean);
    "--enable-features=CDPScreenshotNewSurface",'''
    assert parsear_features_del_driver(js) == (("Uno", "Dos"), ("CDPScreenshotNewSurface",))
    assert parsear_features_del_driver("nada") is None


def test_copia_fija_coincide_con_el_driver_instalado_1_61():
    dis, ena, origen = playwright_features()
    if origen.startswith("copia"):
        pytest.skip("el driver no se pudo leer: se usa la copia fija")
    from importlib.metadata import version
    paquete = origen.split(":")[0]               # "patchright" o "playwright": el que leyó playwright_features()
    if not version(paquete).startswith("1.61"):
        pytest.skip(f"driver {paquete} {version(paquete)}: la copia fija es de Playwright 1.61")
    assert tuple(dis) == PLAYWRIGHT_DISABLED_FEATURES_1_61
    assert ena == ("CDPScreenshotNewSurface",)


def test_sin_driver_legible_cae_a_la_copia(monkeypatch):
    import talos.config as C
    monkeypatch.setattr("builtins.__import__", _sin_playwright(__import__))
    C.playwright_features.cache_clear()
    try:
        dis, ena, origen = C.playwright_features()
    finally:
        monkeypatch.undo()
        C.playwright_features.cache_clear()
    assert origen == "copia-1.61" and dis == PLAYWRIGHT_DISABLED_FEATURES_1_61


def _sin_playwright(real):
    def imp(nombre, *a, **k):
        if nombre.split(".")[0] in ("patchright", "playwright"):
            raise ImportError(nombre)
        return real(nombre, *a, **k)
    return imp


# --------------------------------------------------------------------------- #
# Chromium real
# --------------------------------------------------------------------------- #
_OTRO = "<!doctype html><title>b</title><script>localStorage.setItem('k','v')</script>"
_LEE = ("<!doctype html><title>l</title><script>parent.postMessage({v: localStorage.getItem('k')}, '*')"
        ";window.name='leyo'</script>")


class _Srv:
    def __init__(self, host, cuerpos):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                b = cuerpos.get(self.path.split("?")[0], "").replace("%PUERTO_B%", getattr(self.server, "pb", ""))
                b = b.encode()
                self.send_response(200 if b else 404)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def log_message(self, *a):
                pass
        self.httpd = ThreadingHTTPServer((host, 0), H)
        self.base = f"http://{host}:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def cerrar(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _valor_en_iframe(tmp_path, merge: bool, modelo="persistent"):
    """Escribe ``localStorage`` en 127.0.0.2 de primer nivel y lo lee desde un iframe de 127.0.0.2 dentro de 127.0.0.1.
    Con ``ThirdPartyStoragePartitioning`` apagado el iframe comparte el almacenamiento (ve 'v'); encendido, particionado
    (ve None)."""
    b = _Srv("127.0.0.2", {"/set": _OTRO, "/lee": _LEE})
    a = _Srv("127.0.0.1", {"/": f"<!doctype html><title>a</title><iframe id=f src='{b.base}/lee'></iframe>"})
    cfg = Config(headless=Headless.INVISIBLE, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e",
                 merge_disable_features=merge, browser_model=modelo)
    try:
        with TalosBrowser(cfg) as br, br.context("mdf") as ctx:
            pg = ctx.new_page()
            pg.goto(b.base + "/set")
            pg.goto(a.base + "/")
            fr = next(f for f in pg.frames if f != pg.main_frame)
            fr.wait_for_load_state("load")
            return fr.evaluate("localStorage.getItem('k')")
    finally:
        a.cerrar()
        b.cerrar()


@pytest.mark.parametrize("modelo", ["persistent", "driver"])
def test_real_invisible_funcion_de_playwright_apagada_con_el_flag_y_encendida_sin_el(tmp_path, modelo):
    pytest.importorskip("playwright")
    from talos import browser as _B
    if _B._STEALTH_DRIVER == "patchright":
        pytest.skip("patchright + ventana (INVISIBLE): el documento de un iframe nunca llega (docs/GUIA.md, «Patchright»)")
    try:
        con = _valor_en_iframe(tmp_path / "fusion", True, modelo)
        sin = _valor_en_iframe(tmp_path / "previo", False, modelo)
    except Exception as e:  # noqa: BLE001
        if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
            pytest.skip("Chromium de Playwright no disponible")
        raise
    assert con == "v", "con la fusión, ThirdPartyStoragePartitioning (de Playwright) debe quedar apagada"
    assert sin is None, "sin la fusión, el --disable-features de Talos anula el de Playwright (comportamiento de antes)"
