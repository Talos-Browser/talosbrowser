"""Auditoría del servidor MCP: la IP literal que el operador escribió en una receta queda exenta de la guarda
SSRF SOLO en el puerto que escribió. Antes se eximía la IP entera: un cliente MCP (que no es de confianza) que pusiera
``http://127.0.0.1:<otro puerto>/`` en un parámetro de la receta llegaba a cualquier otro servicio de esa IP (Redis,
un panel de administración, el depurador de Chromium…). Sin el SDK ``mcp``: se prueba directo sobre ``ServicioTalos``."""
import contextlib
import http.server
import threading

import pytest

from talos.config import Config
from talos.mcp.server import ServicioTalos
from talos.netguard import BlockedDestinationError, NetGuard
from talos.recipe import Field, Recipe, Step

from tests.test_mcp_seguridad import _con_falso, _TalosFalso
from tests.test_mcp_server import _chromium_ok


@contextlib.contextmanager
def _servicio(cuerpo: bytes):
    vistos: list = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            vistos.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", vistos
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _receta(carpeta, base: str) -> None:
    carpeta.mkdir(exist_ok=True)
    Recipe(name="mixta", start_url=base + "/", identity="mcp-f4",
           steps=[Step(action="goto", url=base + "/"), Step(action="goto", url="{destino}")],
           fields=[Field(name="dato", selector="#dato")]).save(carpeta / "mixta.json")


def test_la_ip_literal_se_exime_solo_en_su_puerto(tmp_path):
    carpeta = tmp_path / "recetas"
    _receta(carpeta, "http://127.0.0.1:8123")
    s = ServicioTalos(carpeta)
    falso = _con_falso(s, _TalosFalso(data={"a": 1}))
    s.run_recipe("mixta", "", {"destino": "http://127.0.0.1:6379/"})
    g = NetGuard(falso.vistos[-1].private_network_allow)
    assert g.check_url("http://127.0.0.1:8123/otra/ruta") is None        # lo que escribió el operador: exento
    for ajeno in ("http://127.0.0.1:6379/", "http://127.0.0.1/", "https://127.0.0.1/",
                  "http://127.0.0.1:9222/json/version", "http://127.0.0.2:8123/"):
        with pytest.raises(BlockedDestinationError):                      # otro servicio de la misma IP: guarda
            g.check_url(ajeno)
    assert s.config.private_network_allow == ()                           # la config del servidor no cambia


def test_puerto_por_defecto_ipv6_y_localhost(tmp_path):
    carpeta = tmp_path / "recetas"
    carpeta.mkdir()
    Recipe(name="r", start_url="http://10.0.0.5/x",
           steps=[Step(action="goto", url="https://[::1]:8443/a"), Step(action="goto", url="http://localhost:8080/")]
           ).save(carpeta / "r.json")
    s = ServicioTalos(carpeta)
    falso = _con_falso(s, _TalosFalso(data={}))
    s.run_recipe("r")
    g = NetGuard(falso.vistos[-1].private_network_allow)
    for bueno in ("http://10.0.0.5/y", "http://10.0.0.5:80/", "https://[::1]:8443/b", "http://localhost:8080/c"):
        assert g.check_url(bueno) is None, bueno
    for malo in ("http://10.0.0.5:22/", "https://10.0.0.5/", "http://[::1]:8080/", "http://localhost:6379/"):
        with pytest.raises(BlockedDestinationError):
            g.check_url(malo)


def test_allow_host_sin_puerto_sigue_eximiendo_todos_los_puertos():
    """``--allow-host``/``private_network_allow`` con un nombre o una IP sin puerto: igual que antes."""
    g = NetGuard(("intranet.local", "127.0.0.1"))
    assert g.check_host("intranet.local", 80) is None and g.check_host("intranet.local", 8443) is None
    assert g.check_url("http://127.0.0.1:6379/") is None
    g = NetGuard(("127.0.0.1:8123", "[::1]:9000"))                         # con puerto: solo ese
    assert g.check_url("http://127.0.0.1:8123/") is None and g.check_url("http://[::1]:9000/") is None
    for malo in ("http://127.0.0.1:8124/", "http://[::1]:9001/", "http://127.0.0.2:8123/"):
        with pytest.raises(BlockedDestinationError):
            g.check_url(malo)


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no instalado")
def test_cliente_mcp_no_llega_a_otro_servicio_de_la_ip_de_la_receta(tmp_path):
    """De punta a punta, con Chromium real: la receta del operador lee su servicio en 127.0.0.1:A y el cliente pone
    ``destino`` = 127.0.0.1:B (otro servicio local). B no recibe ninguna petición."""
    html = b"<html><body><p id='dato'>publico</p></body></html>"
    with _servicio(html) as (base_a, vistos_a), _servicio(b"<p id='dato'>SECRETO-INTERNO</p>") as (base_b, vistos_b):
        carpeta = tmp_path / "recetas"
        _receta(carpeta, base_a)
        cfg = Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "evidencia")
        r = ServicioTalos(carpeta, config=cfg).run_recipe("mixta", "", {"destino": base_b + "/admin"})
    assert vistos_a, "la receta del operador no llegó a su propio servicio"
    assert vistos_b == [], f"el cliente MCP llegó a otro servicio de la IP de la receta: {vistos_b}"
    assert "SECRETO-INTERNO" not in str(r.get("data"))
