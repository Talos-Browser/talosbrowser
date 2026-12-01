"""El ``robots.txt`` de ``survey(respect_robots=True)`` sale por el egreso del ``Config``.

Antes ``survey`` armaba ``RobotsChecker()`` sin proxy ni guarda: con ``Config.proxy`` el ``GET /robots.txt`` salía por
la IP directa de la máquina (la fuga B1 que el runner ya había cerrado), y con ``Config.block_private_networks`` una
redirección de ``robots.txt`` hacia la red interna se seguía. El navegador es un doble (no hace falta Chromium: la
lectura de robots.txt va antes de la primera navegación). 127.0.0.1 hace de «público» y 127.0.0.2 de interno."""
import contextlib

import talos.browser as _browser
from talos.config import Config
from talos.survey import survey

from tests.test_netguard_residuos import _responder, _servidor
from tests.test_sitemap_ssrf import cliente  # noqa: F401 — fixture: los dos clientes HTTP, 127.0.0.1 «público»


class _Pagina:
    def on(self, *a):
        pass

    def goto(self, *a, **k):
        raise RuntimeError("sin navegación en la prueba")


class _Navegador:
    def __init__(self, cfg):
        self.cfg = cfg

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @contextlib.contextmanager
    def context(self, identity=None):
        yield type("Ctx", (), {"pages": [_Pagina()]})()


def test_robots_de_survey_pasa_por_la_guarda(cliente, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(_browser, "TalosBrowser", _Navegador)
    with _servidor("127.0.0.2", lambda h: _responder(h, b"User-agent: *\nAllow: /\n", ctype="text/plain")) as (
            interno, golpes):
        def publico(h):
            _responder(h, b"", status=302, extra=(("Location", interno + "/robots.txt"),))
        with _servidor("127.0.0.1", publico) as (base, golpes_pub):
            cfg = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
            survey(base + "/", config=cfg, max_pages=1)
            assert golpes_pub and golpes == [], golpes
            survey(base + "/", config=Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"), max_pages=1)
            assert [p for _h, p in golpes] == ["/robots.txt"]                    # apagada: como antes


def test_robots_de_survey_sale_por_el_proxy_del_config(monkeypatch, tmp_path):
    monkeypatch.setattr(_browser, "TalosBrowser", _Navegador)
    with _servidor("127.0.0.1", lambda h: _responder(h, b"User-agent: *\nAllow: /\n", ctype="text/plain")) as (
            sitio, golpes_sitio), _servidor("127.0.0.1", lambda h: _responder(h, b"", status=404)) as (proxy, golpes_px):
        survey(sitio + "/", config=Config(proxy=proxy, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"),
               max_pages=1)
    assert golpes_sitio == [], "robots.txt salió directo, sin el proxy del Config"
    assert [p for _h, p in golpes_px] == [sitio + "/robots.txt"]
