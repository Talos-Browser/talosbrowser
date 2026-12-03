"""El ``robots.txt`` que lee el runner (``respect_robots=True``) también pasa por la guarda SSRF
cuando ``Config.block_private_networks`` está encendido. Antes salía por ``urllib`` sin revisar: un sitio público cuyo
``robots.txt`` redirige a la red interna hacía que Talos la pidiera antes de la receta. Con la guarda apagada, igual
que antes (urllib). 127.0.0.1 hace de «público» y 127.0.0.2 de servicio interno, como en ``test_sitemap_ssrf``."""
import logging
from types import SimpleNamespace

import pytest

from talos.config import Config
from talos.robots import RobotsChecker
from talos.runner import RecipeRunner

from tests.test_netguard_residuos import _responder, _servidor
from tests.test_sitemap_ssrf import cliente  # noqa: F401 — fixture: los dos clientes HTTP, 127.0.0.1 «público»


def _runner(cfg):
    return RecipeRunner(SimpleNamespace(config=cfg))


@pytest.fixture
def robots_sin_azar(monkeypatch):
    """El control «guarda apagada» sale por ``urllib`` y ``RobotsChecker`` traga cualquier fallo de red (fail-open, con
    un ``debug``): un plazo de 5 s agotado por una máquina cargada o un proxy del entorno (``HTTP_PROXY`` de otra
    prueba, el del sistema) dejaban ``golpes`` vacío y la prueba medía la máquina, no la guarda. Aquí el plazo va holgado
    y el entorno sin proxy."""
    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setitem(RobotsChecker.__init__.__kwdefaults__, "timeout", 60.0)


def test_robots_del_runner_no_sigue_una_redireccion_a_la_red_interna(  # noqa: F811
        cliente, tmp_path, robots_sin_azar, caplog):
    caplog.set_level(logging.DEBUG, logger="talos.robots")
    with _servidor("127.0.0.2", lambda h: _responder(h, b"User-agent: *\nAllow: /\n", ctype="text/plain")) as (
            interno, golpes):
        def publico(h):
            _responder(h, b"", status=302, extra=(("Location", interno + "/robots.txt"),))
        with _servidor("127.0.0.1", publico) as (base, golpes_pub):
            cfg = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
            _runner(cfg)._robots().can_fetch(base + "/x")
            assert golpes_pub and golpes == [], golpes
            _runner(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"))._robots().can_fetch(base + "/x")
            assert [p for _h, p in golpes] == ["/robots.txt"], caplog.text    # apagada: como antes


def test_robots_del_runner_se_rehace_si_cambia_la_guarda(cliente, tmp_path):  # noqa: F811
    r = _runner(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"))
    sin = r._robots()
    assert sin.guard is None and r._robots() is sin                              # cacheado mientras no cambie
    r.talos.config = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    con = r._robots()
    assert con is not sin and con.guard and con.guard["block_private"] is True
