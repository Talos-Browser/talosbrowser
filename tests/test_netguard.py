"""Guarda SSRF (``talos.netguard``, ``Config.block_private_networks``): clasificación de IP, formas raras del host,
todas las IP del DNS, cada salto HTTP (redirecciones) con la IP fijada, ``read`` y el navegador (ruta + proxy local).

Todo es local: servidores en 127.0.0.1 / 127.0.0.2 con puerto libre. Para tener un destino «público» de prueba,
``_publica_127_0_0_1`` hace que la guarda trate SOLO a 127.0.0.1 como pública; 127.0.0.2 sigue siendo loopback (el
«servicio interno» que un agente engañado querría leer)."""
import contextlib
import http.server
import os
import socket
import threading
from pathlib import Path

import pytest

from talos import netguard as ng
from talos.config import Config
from talos.netguard import BlockedDestinationError, GuardProxy, NetGuard, blocked_reason, parse_ip

_SECRETO = b"<html><body><h1>interno</h1><p>SECRETO-INTERNO-42 con texto de relleno para que no parezca vacio.</p></body></html>"


@contextlib.contextmanager
def _servidor(host, manejar):
    golpes = []

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            golpes.append(self.path)
            manejar(self)

    srv = http.server.ThreadingHTTPServer((host, 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://{host}:{srv.server_address[1]}", golpes
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _html(h, cuerpo: bytes, status=200, extra=()):
    h.send_response(status)
    h.send_header("Content-Type", "text/html; charset=utf-8")
    h.send_header("Content-Length", str(len(cuerpo)))
    for k, v in extra:
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(cuerpo)


@contextlib.contextmanager
def _interno():
    with _servidor("127.0.0.2", lambda h: _html(h, _SECRETO)) as (base, golpes):
        yield base, golpes


@pytest.fixture
def _publica_127_0_0_1(monkeypatch):
    real = ng.blocked_reason
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) == "127.0.0.1" else real(ip))


# ---- clasificación ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("host", [
    "127.0.0.1", "127.1", "2130706433", "0x7f000001", "0x7f.1", "0177.0.0.1", "017700000001", "127.0.0.1.",
    "0", "0.0.0.0", "localhost", "LOCALHOST.", "app.localhost", "[::1]", "::", "::ffff:127.0.0.1",
    "[::ffff:7f00:1]", "::ffff:8.8.8.8", "fe80::1%eth0", "fd00::1", "fc00::1", "fec0::1", "ff02::1",
    "169.254.169.254", "10.0.0.1", "172.16.0.1", "172.31.255.255", "192.168.1.1", "100.64.0.1", "100.127.255.255",
    "224.0.0.1", "239.255.255.250", "255.255.255.255", "240.0.0.1", "198.18.0.1", "192.0.2.1", "192.0.0.8",
    "64:ff9b::7f00:1", "64:ff9b:1::1", "2002:7f00:1::", "2001::1", "::127.0.0.1", "2001:db8::1",
    "１２７.０.０.１", "127。0。0。1", "0x0a.0.0.1", "10.1"])
def test_bloquea_internas_y_formas_raras(host):
    with pytest.raises(BlockedDestinationError) as e:
        NetGuard().check_host(host, 80)
    assert e.value.reason and "block_private_networks" in str(e.value)


@pytest.mark.parametrize("host", ["8.8.8.8", "1.1.1.1", "100.128.0.1", "172.32.0.1", "11.0.0.1",
                                  "2606:4700:4700::1111", "64:ff9b::808:808", "134744072"])
def test_deja_pasar_publicas(host):
    assert NetGuard().check_host(host, 443)          # IP literal pública: se devuelve tal cual (sin DNS)


def test_formas_raras_se_leen_como_chromium():
    assert str(parse_ip("2130706433")) == "127.0.0.1"
    assert str(parse_ip("0x7f.1")) == "127.0.0.1"
    assert str(parse_ip("0177.0.0.1")) == "127.0.0.1"
    assert str(parse_ip("127.1")) == "127.0.0.1"
    assert str(parse_ip("134744072")) == "8.8.8.8"
    assert parse_ip("ejemplo.com") is None and parse_ip("09.0.0.1") is None and parse_ip("1.2.3.4.5") is None
    assert blocked_reason("169.254.169.254").startswith("link-local")


def test_revisa_todas_las_ip_del_dns(monkeypatch):
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["93.184.215.14", "10.0.0.5"])
    with pytest.raises(BlockedDestinationError, match="10.0.0.5"):
        NetGuard().check_url("https://mixto.example/x")
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["93.184.215.14", "2606:4700::1"])
    assert NetGuard().check_url("https://publico.example/x") == ["93.184.215.14", "2606:4700::1"]


def test_no_resuelve_es_bloqueo_fail_closed():
    with pytest.raises(BlockedDestinationError, match="no se pudo resolver"):
        NetGuard().check_url("http://no-existe.invalid/")


def test_esquemas_y_exentos():
    g = NetGuard(allow_hosts=["Intranet.Local."])
    for url in ("file:///etc/passwd", "ftp://8.8.8.8/x", "gopher://8.8.8.8/", "http:///sin-host"):
        with pytest.raises(BlockedDestinationError):
            g.check_url(url)
    assert g.check_url("http://intranet.local/x") is None          # exento: el operador lo fijó
    assert len(g.blocked) == 4 and g.last_error() is not None


@pytest.mark.parametrize("url", ["http://127.0.0.2\\@93.184.215.14/", "http://a@b@127.0.0.2/",
                                 "http://93.184.215.14\t.127.0.0.2/", "http://ejemplo.com /x"])
def test_autoridad_ambigua_se_bloquea(url):
    with pytest.raises(BlockedDestinationError, match="ambigua"):
        NetGuard().check_url(url)


def test_config_apagada_por_defecto():
    c = Config()
    assert c.block_private_networks is False and c.private_network_allow == ()


# ---- camino HTTP (cada salto, IP fijada) -----------------------------------------------------------------------
_CLIENTES = ["curl_cffi", "httpx"]


@pytest.mark.parametrize("cliente", _CLIENTES)
def test_flag_apagado_identico(monkeypatch, cliente):
    from talos.http import make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    with _interno() as (base, golpes):
        hecho = make_fetcher()
        assert hecho is not None
        _n, get = hecho
        assert get.guard is None
        assert b"SECRETO-INTERNO-42" in get(base + "/", timeout=10).content and golpes == ["/"]


@pytest.mark.parametrize("cliente", _CLIENTES)
def test_redireccion_a_interna_se_bloquea_sin_tocarla(monkeypatch, _publica_127_0_0_1, cliente):
    from talos.http import make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    with _interno() as (interno, golpes_internos):
        with _servidor("127.0.0.1", lambda h: _html(h, b"", 302, [("Location", interno + "/admin")])) as (pub, g):
            _n, get = make_fetcher(block_private=True)
            with pytest.raises(BlockedDestinationError, match="127.0.0.2"):
                get(pub + "/salta", timeout=10)
            assert g == ["/salta"] and golpes_internos == []
            with pytest.raises(BlockedDestinationError):
                get(interno + "/", timeout=10)                       # directo: tampoco
            assert golpes_internos == []


@pytest.mark.parametrize("cliente", _CLIENTES)
def test_conecta_a_la_ip_revisada_sin_segunda_resolucion(monkeypatch, _publica_127_0_0_1, cliente):
    """``fijada.invalid`` no existe en ningún DNS: si el cliente resolviera por su cuenta, fallaría. Solo funciona si
    conecta a la IP que la guarda revisó (rebinding cerrado en el camino HTTP directo)."""
    from talos.http import make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    llamadas = []

    def resolver(h, p=None):
        llamadas.append(h)
        return ["127.0.0.1"]
    monkeypatch.setattr(ng, "resolve_host", resolver)
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>publico-fijado</p>")) as (base, golpes):
        puerto = base.rsplit(":", 1)[1]
        _n, get = make_fetcher(block_private=True)
        r = get(f"http://fijada.invalid:{puerto}/x", timeout=10)
        assert r.status_code == 200 and b"publico-fijado" in r.content and golpes == ["/x"]
        assert llamadas == ["fijada.invalid"]


@pytest.mark.parametrize("host", ["ｆｉｊａｄａ.invalid", "fijadá.invalid",
                                  "fijada。invalid"])
def test_ip_revisada_tambien_con_host_no_ascii_en_curl(monkeypatch, _publica_127_0_0_1, host):
    """curl pasa un host no ASCII (ancho completo, IDN, punto ideográfico) a su forma ASCII ANTES de mirar
    ``CURLOPT_RESOLVE``. Con la entrada fijada en la forma cruda no casaba: curl resolvía el nombre por su cuenta
    (``fijada.invalid`` no existe: fallaba con un error de DNS), es decir, un rebinding volvía a cambiar el destino."""
    pytest.importorskip("curl_cffi")
    from talos.http import close_pool, make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])
    close_pool()                                     # sin entradas RESOLVE de otras pruebas en la sesión del hilo
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>publico-fijado</p>")) as (base, golpes):
        puerto = base.rsplit(":", 1)[1]
        _n, get = make_fetcher(block_private=True)
        r = get(f"http://{host}:{puerto}/x?q=1", timeout=10)
        assert r.status_code == 200 and b"publico-fijado" in r.content and golpes == ["/x?q=1"]
    close_pool()


@pytest.mark.parametrize("host", ["fijada.invalid＼127.0.0.2", "fijada.invalid％２ｆx"])
def test_host_no_ascii_cuya_forma_ascii_partiria_la_url_se_bloquea(monkeypatch, _publica_127_0_0_1, host):
    """NFKC vuelve la barra invertida y el '%' de ancho completo en ASCII (``urlsplit`` solo vigila ``/?#@:``): esa
    forma no puede ir como host en la URL de curl (la partiría o curl la decodificaría en otro host, sin fijar).
    Aunque un DNS la «resolviera», se bloquea."""
    pytest.importorskip("curl_cffi")
    from talos.http import make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])
    _n, get = make_fetcher(block_private=True)
    with pytest.raises(BlockedDestinationError, match="ASCII"):
        get(f"http://{host}/x", timeout=5)


def test_httpx_con_guarda_respeta_el_proxy_del_entorno(monkeypatch, _publica_127_0_0_1):
    """Sin ``Config.proxy`` pero con ``HTTP_PROXY`` en el entorno, httpx sale por ese proxy. El cliente de la guarda
    (transporte propio para fijar la IP) dejaba de leer el entorno: con la guarda encendida el salto salía DIRECTO,
    por la IP de la máquina. Con la guarda va por ese proxy como túnel a la IP revisada (``CONNECT 127.0.0.1:puerto``,
    no el nombre, que su DNS podría resolver a otra IP); sin ella, como siempre. ``NO_PROXY`` sigue yendo directo, a la
    IP revisada."""
    pytest.importorskip("httpx")
    from test_netguard_residuos import _proxy_salida

    from talos.http import close_pool, make_fetcher
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])
    for var in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>directo</p>")) as (base, golpes), \
            _proxy_salida(dns={"fijada.invalid": "127.0.0.1"}) as sal:
        monkeypatch.setenv("HTTP_PROXY", sal.url())
        puerto = base.rsplit(':', 1)[1]
        url = f"http://fijada.invalid:{puerto}/x"
        try:
            for guarda in (False, True):
                close_pool()
                _n, get = make_fetcher(block_private=guarda)
                assert b"directo" in get(url, timeout=10).content, guarda
            assert sal.pedidos == [("GET", url, True), ("CONNECT", f"127.0.0.1:{puerto}", True)] and len(golpes) == 2
            monkeypatch.setenv("NO_PROXY", "fijada.invalid")
            close_pool()
            _n, get = make_fetcher(block_private=True)
            assert b"directo" in get(url, timeout=10).content and len(sal.pedidos) == 2 and len(golpes) == 3
        finally:
            close_pool()


def test_read_con_guarda_falla_claro_sin_contenido(tmp_path, _publica_127_0_0_1):
    from talos import Talos
    cfg = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    t = Talos(config=cfg)
    with _interno() as (interno, golpes):
        r = t.read(interno + "/")
        assert r.ok is False and "block_private_networks" in (r.error or "") and not r.markdown and golpes == []
        with _servidor("127.0.0.1", lambda h: _html(h, b"", 302, [("Location", interno + "/x")])) as (pub, _g):
            r = t.read(pub + "/salta")                           # el salto HTTP se bloquea y NO cae al navegador
            assert r.ok is False and "127.0.0.2" in r.error and not r.markdown and golpes == []
        for raro in ("http://2130706434:1/", "http://0x7f.2:1/", "http://[::1]:1/", "http://localhost:1/", "http://169.254.169.254/"):
            r = t.read(raro)
            assert r.ok is False and "block_private_networks" in r.error, raro


def test_read_flag_apagado_lee_loopback(tmp_path):
    from talos import Talos
    t = Talos(config=Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"))
    with _interno() as (interno, golpes):
        r = t.read(interno + "/")
        assert r.ok and "SECRETO-INTERNO-42" in r.markdown and golpes == ["/"]


# ---- proxy local del navegador ----------------------------------------------------------------------------------
def _pedir(proxy_url, crudo: bytes) -> bytes:
    host, port = proxy_url.rsplit("//", 1)[1].split(":")
    with socket.create_connection((host, int(port)), timeout=10) as s:
        s.sendall(crudo)
        datos = b""
        while True:
            t = s.recv(65536)
            if not t:
                return datos
            datos += t


def test_guard_proxy_niega_internas_y_reenvia_publicas(_publica_127_0_0_1):
    g = NetGuard()
    gp = GuardProxy(g).start()
    try:
        with _interno() as (interno, golpes):
            hp = interno.split("//")[1]
            assert _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\nHost: {hp}\r\n\r\n".encode()).startswith(b"HTTP/1.1 403")
            assert _pedir(gp.url, f"GET {interno}/ HTTP/1.1\r\nHost: {hp}\r\n\r\n".encode()) == b""   # corte
            assert golpes == [] and g.blocked and g.blocked[-1][0] == "127.0.0.2"
            assert _pedir(gp.url, b"GET http://ejemplo.com:99999/ HTTP/1.1\r\n\r\n") == b""    # puerto inválido
            assert _pedir(gp.url, b"BASURA\r\n\r\n").startswith(b"HTTP/1.1 400")
            for malo in (b"99999", b"65536", b"0"):    # Windows envolvía 99999 a 34463 y conectaba allí
                assert _pedir(gp.url, b"CONNECT ejemplo.com:" + malo + b" HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 400")
        with _servidor("127.0.0.1", lambda h: _html(h, b"<p>via-proxy</p>")) as (pub, golpes):
            hp = pub.split("//")[1]
            r = _pedir(gp.url, f"GET {pub}/a?b=1 HTTP/1.1\r\nHost: {hp}\r\nProxy-Connection: keep-alive\r\n\r\n".encode())
            assert r.startswith(b"HTTP/1.") and b"via-proxy" in r and golpes == ["/a?b=1"]
    finally:
        gp.close()


# ---- navegador (Chromium real) ----------------------------------------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_navegador_redireccion_iframe_y_fetch_a_interna(tmp_path, _publica_127_0_0_1):
    """La ruta de Playwright NO ve el salto de una redirección (medido): sin el proxy local, ``read`` entregaba el
    contenido interno. Con la guarda: la redirección falla con error claro y el iframe/fetch a la red interna se
    abortan mientras la página pública carga."""
    from talos import Talos
    cfg = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    t = Talos(config=cfg)
    with _interno() as (interno, golpes):
        pagina = (f"<html><body><h1>publica</h1><p>Texto publico de relleno suficiente para la lectura.</p>"
                  f"<iframe src='{interno}/frame'></iframe><p id='js'></p><script>fetch('{interno}/api')"
                  f".then(r=>r.text()).then(t=>document.getElementById('js').textContent=t)"
                  f".catch(()=>document.getElementById('js').textContent='fetch-bloqueado')</script>"
                  f"</body></html>").encode()

        def pub(h):
            if h.path == "/salta":
                _html(h, b"", 302, [("Location", interno + "/x")])
            else:
                _html(h, pagina)
        with _servidor("127.0.0.1", pub) as (base, _g):
            r = t.read(base + "/salta", prefer_http=False)
            assert r.ok is False and "127.0.0.2" in (r.error or "") and not r.markdown
            r = t.read(base + "/", prefer_http=False, wait_for=1500)
            assert r.ok and "publica" in r.markdown and "SECRETO" not in (r.markdown or "")
        assert golpes == []


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_navegador_flag_apagado_sigue_la_redireccion(tmp_path):
    """Control: sin la guarda el navegador sigue la redirección a 127.0.0.2 (comportamiento de siempre)."""
    from talos import Talos
    t = Talos(config=Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"))
    with _interno() as (interno, golpes):
        with _servidor("127.0.0.1", lambda h: _html(h, b"", 302, [("Location", interno + "/x")])) as (base, _g):
            r = t.read(base + "/salta", prefer_http=False)
            assert r.ok and "SECRETO-INTERNO-42" in r.markdown and "/x" in golpes


def test_no_hay_hilos_del_proxy_vivos_tras_cerrar():
    gp = GuardProxy(NetGuard()).start()
    gp.close()
    assert not any(th.name == "talos-netguard-proxy" for th in threading.enumerate())
    assert os.environ.get("TALOS_HTTP_CLIENT") in (None, "", "curl_cffi", "httpx")


def test_transporte_aprendido_con_guarda_no_toca_la_interna():
    """``replay_transport`` (el XHR aprendido) con ``block_private``: la petición a 127.0.0.2 no sale; apagado, sí."""
    from talos.recipe import Field, Recipe, Transport
    from talos.transport import replay_transport

    def api(h):
        cuerpo = b'{"dato": "SECRETO-INTERNO-42"}'
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(cuerpo)))
        h.end_headers()
        h.wfile.write(cuerpo)
    with _servidor("127.0.0.2", api) as (interno, golpes):
        receta = Recipe(name="t", start_url=interno + "/", fields=[Field(name="dato", selector="#d")],
                        transport=Transport(url=interno + "/api?q={query}", map={"dato": "dato"}))
        r = replay_transport(receta, "x", block_private=True)
        assert r is not None and r.ok is False and golpes == []
        r = replay_transport(receta, "x")
        assert r is not None and r.status == 200 and len(golpes) == 1      # apagado: la petición sí llega


def _con_ld(h):
    cuerpo = (b'<html><head><script type="application/ld+json">{"sku": "SECRETO-INTERNO-42"}</script></head>'
              b'<body><p id="sku">SECRETO-INTERNO-42</p></body></html>')
    _html(h, cuerpo)


def test_json_embebido_con_guarda_no_toca_la_interna():
    """``embedded_extract`` (el JSON embebido) con ``block_private``: el GET a 127.0.0.2 no sale; apagado, sí."""
    from talos.embedded import embedded_extract
    from talos.recipe import Field, Recipe

    with _servidor("127.0.0.2", _con_ld) as (interno, golpes):
        receta = Recipe(name="e", start_url=interno + "/p", fields=[Field(name="sku", selector="#sku", optional=False)],
                        embedded={"map": {"sku": ["ld:0", "sku"]}}).goto(interno + "/p")
        r = embedded_extract(receta, "", {}, block_private=True)
        assert r is not None and r.ok is False and golpes == []
        r = embedded_extract(receta, "", {})
        assert r is not None and r.ok is True and r.data["sku"] == "SECRETO-INTERNO-42" and len(golpes) == 1


def test_runner_lleva_la_guarda_al_json_embebido(tmp_path):
    """Con ``block_private_networks`` la vía del JSON embebido del runner tampoco sale a la red interna (antes de
    2026-10-23 la recibían el transporte y el fast-path, no esta)."""
    from talos import Talos
    from talos.recipe import Field, Recipe
    from talos.runner import RecipeRunner

    def runner(**kw):
        cfg = Config(evidence_dir=tmp_path / "ev", storage_dir=tmp_path / "pf", min_delay_ms=0, max_delay_ms=0,
                     prefer_http=True, embedded_json=True, **kw)
        return RecipeRunner(Talos(config=cfg))

    with _servidor("127.0.0.2", _con_ld) as (interno, golpes):
        receta = Recipe(name="e", start_url=interno + "/p", fields=[Field(name="sku", selector="#sku", optional=False)],
                        embedded={"map": {"sku": ["ld:0", "sku"]}}).goto(interno + "/p")
        assert runner(block_private_networks=True)._try_embedded(receta, "", {}) is None
        assert golpes == []
        res = runner()._try_embedded(receta, "", {})
        assert res is not None and res.data["sku"] == "SECRETO-INTERNO-42" and len(golpes) == 1
