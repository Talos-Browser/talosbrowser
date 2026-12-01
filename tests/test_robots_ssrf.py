"""El ``robots.txt`` que lee el runner (``respect_robots=True``) también pasa por la guarda SSRF
cuando ``Config.block_private_networks`` está encendido. Antes salía por ``urllib`` sin revisar: un sitio público cuyo
``robots.txt`` redirige a la red interna hacía que Talos la pidiera antes de la receta. Con la guarda apagada, igual
que antes (urllib). 127.0.0.1 hace de «público» y 127.0.0.2 de servicio interno, como en ``test_sitemap_ssrf``."""
from types import SimpleNamespace

from talos.config import Config
from talos.runner import RecipeRunner

from tests.test_netguard_residuos import _responder, _servidor
from tests.test_sitemap_ssrf import cliente  # noqa: F401 — fixture: los dos clientes HTTP, 127.0.0.1 «público»


def _runner(cfg):
    return RecipeRunner(SimpleNamespace(config=cfg))


def test_robots_del_runner_no_sigue_una_redireccion_a_la_red_interna(cliente, tmp_path):  # noqa: F811
    with _servidor("127.0.0.2", lambda h: _responder(h, b"User-agent: *\nAllow: /\n", ctype="text/plain")) as (
            interno, golpes):
        def publico(h):
            _responder(h, b"", status=302, extra=(("Location", interno + "/robots.txt"),))
        with _servidor("127.0.0.1", publico) as (base, golpes_pub):
            cfg = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
            _runner(cfg)._robots().can_fetch(base + "/x")
            assert golpes_pub and golpes == [], golpes
            _runner(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"))._robots().can_fetch(base + "/x")
            assert [p for _h, p in golpes] == ["/robots.txt"]                    # apagada: como antes


def test_robots_del_runner_se_rehace_si_cambia_la_guarda(cliente, tmp_path):  # noqa: F811
    r = _runner(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"))
    sin = r._robots()
    assert sin.guard is None and r._robots() is sin                              # cacheado mientras no cambie
    r.talos.config = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    con = r._robots()
    assert con is not sin and con.guard and con.guard["block_private"] is True
