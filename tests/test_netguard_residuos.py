"""Residuos de la guarda SSRF (``Config.block_private_networks``) que se cierran aquí: ``talos.download`` (cada salto
con la IP fijada y su respaldo por navegador), ``talos.aio`` (``make_async_fetcher`` con la ``AsyncSession``
compartida del loop, sin carrera entre corrutinas) y el navegador con ``Config.proxy`` (``GuardProxy`` encadenado al
proxy de salida).

Todo es local: servidores en 127.0.0.x con puerto libre. Como en ``tests/test_netguard.py``, la guarda trata como
«públicas» SOLO las IP que diga la prueba (127.0.0.1 y, para las pruebas de varios hosts, 127.0.0.3); 127.0.0.2 sigue
siendo loopback (el «servicio interno»). Los nombres ``*.invalid`` no existen en ningún DNS: si un cliente resolviera
por su cuenta (sin la IP revisada), la petición fallaría."""
import base64
import contextlib
import http.server
import socket
import threading
from pathlib import Path

import pytest

from talos import netguard as ng
from talos.netguard import BlockedDestinationError, NetGuard

_PDF = b"%PDF-1.4\n" + b"contenido-publico-del-pdf " * 40 + b"\n%%EOF\n"
_SECRETO = b"%PDF-1.4\nSECRETO-INTERNO-42\n%%EOF\n"


def _clientes():
    out = []
    try:
        import curl_cffi  # noqa: F401
        out.append("curl_cffi")
    except ImportError:
        pass
    try:
        import httpx  # noqa: F401
        out.append("httpx")
    except ImportError:
        pass
    return out


_CLIENTES = _clientes()


@contextlib.contextmanager
def _servidor(host, manejar, port=0):
    golpes = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            golpes.append((self.headers.get("Host"), self.path))
            manejar(self)

    class S(http.server.ThreadingHTTPServer):
        daemon_threads = True
        block_on_close = False                   # no esperar a las conexiones keep-alive del pool del cliente

        def server_bind(self):                   # sin getfqdn (DNS inverso: ~4 s por servidor en Windows)
            import socketserver
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

    srv = S((host, port), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://{host}:{srv.server_address[1]}", golpes
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(5)


def _responder(h, cuerpo: bytes, status=200, ctype="application/pdf", extra=()):
    h.send_response(status)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(cuerpo)))
    for k, v in extra:
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(cuerpo)


@contextlib.contextmanager
def _interno():
    with _servidor("127.0.0.2", lambda h: _responder(h, _SECRETO)) as (base, golpes):
        yield base, golpes


@pytest.fixture
def _publicas(monkeypatch):
    """La guarda trata 127.0.0.1 y 127.0.0.3 como públicas; el resto, como siempre."""
    real = ng.blocked_reason
    monkeypatch.setattr(ng, "blocked_reason", lambda ip: None if str(ip) in ("127.0.0.1", "127.0.0.3") else real(ip))


def _archivos(d: Path):
    return sorted(p.name for p in d.rglob("*")) if d.exists() else []


# ==== 1) talos.download ==========================================================================================
@pytest.mark.parametrize("cliente", _CLIENTES)
def test_download_flag_apagado_identico(monkeypatch, tmp_path, cliente):
    """Control: sin la guarda ``download`` baja de 127.0.0.2 como siempre."""
    from talos.download import download
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    with _interno() as (interno, golpes):
        r = download({}, interno + "/doc.pdf", tmp_path / "d", timeout=10)
        assert r.ok and r.path.read_bytes() == _SECRETO and len(golpes) == 1


@pytest.mark.parametrize("cliente", _CLIENTES)
def test_download_guarda_bloquea_directo_y_redireccion_sin_archivo(monkeypatch, tmp_path, _publicas, cliente):
    from talos.download import download
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    destino = tmp_path / "d"
    with _interno() as (interno, golpes_internos):
        r = download({}, interno + "/doc.pdf", destino, timeout=10, block_private=True)
        assert not r.ok and r.reason == "blocked" and "127.0.0.2" in r.detail and "block_private_networks" in r.detail
        assert r.path is None and golpes_internos == [] and _archivos(destino) == []

        def pub(h):
            _responder(h, b"", 302, "text/html", [("Location", interno + "/doc.pdf")])
        with _servidor("127.0.0.1", pub) as (base, golpes):
            r = download({}, base + "/salta", destino, timeout=10, block_private=True)
            assert not r.ok and r.reason == "blocked" and "127.0.0.2" in r.detail
            assert len(golpes) == 1 and golpes_internos == [] and _archivos(destino) == []
        for raro in ("http://2130706434:1/x.pdf", "http://localhost:1/x.pdf", "file:///C:/Windows/win.ini"):
            r = download({}, raro, destino, timeout=5, block_private=True)
            assert not r.ok and r.reason == "blocked", raro
        assert _archivos(destino) == []


@pytest.mark.parametrize("cliente", _CLIENTES)
def test_download_guarda_conecta_a_la_ip_revisada(monkeypatch, tmp_path, _publicas, cliente):
    """En streaming también: ``fijada.invalid`` solo funciona si se conecta a la IP que revisó la guarda."""
    from talos.download import download
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    llamadas = []

    def resolver(h, p=None):
        llamadas.append(h)
        return ["127.0.0.1"]
    monkeypatch.setattr(ng, "resolve_host", resolver)
    with _servidor("127.0.0.1", lambda h: _responder(h, _PDF)) as (base, golpes):
        puerto = base.rsplit(":", 1)[1]
        r = download({}, f"http://fijada.invalid:{puerto}/a.pdf", tmp_path / "d", timeout=10, block_private=True)
        assert r.ok and r.path.read_bytes() == _PDF and llamadas == ["fijada.invalid"]
        assert golpes == [(f"fijada.invalid:{puerto}", "/a.pdf")]


@pytest.mark.parametrize("cliente", _CLIENTES)
def test_download_exentos_por_nombre(monkeypatch, tmp_path, cliente):
    """``allow_hosts`` exime por nombre (el operador confía en ese DNS); el resto sigue bloqueado."""
    from talos.download import download
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    with _interno() as (interno, golpes):
        r = download({}, interno + "/doc.pdf", tmp_path / "d", timeout=10, block_private=True,
                     allow_hosts=["127.0.0.2"])
        assert r.ok and r.path.read_bytes() == _SECRETO and len(golpes) == 1


class _CtxGuardado:
    """Contexto mínimo como el de un ``TalosBrowser`` con ``Config.block_private_networks`` (``talos_netguard``)."""

    def __init__(self, guard):
        self.talos_netguard = guard
        self.pages = []

    def cookies(self, urls=None):
        return []

    def add_cookies(self, cookies):
        pass


def test_fetch_file_hereda_la_guarda_del_contexto_y_no_cae_al_navegador(tmp_path, _publicas):
    from talos.download import fetch_file
    clics = []

    class _Pagina:
        def expect_download(self, timeout=None):
            raise AssertionError("no debe caer al navegador ante 'blocked'")

        def click(self, sel):
            clics.append(sel)

    ctx = _CtxGuardado(NetGuard())
    with _interno() as (interno, golpes):
        r = fetch_file(ctx, interno + "/doc.pdf", tmp_path / "d", timeout=10, page_action="#x", page=_Pagina())
        assert not r.ok and r.reason == "blocked" and golpes == [] and clics == [] and _archivos(tmp_path / "d") == []
        ctx_exento = _CtxGuardado(NetGuard(["127.0.0.2"]))   # private_network_allow del contexto
        r = fetch_file(ctx_exento, interno + "/doc.pdf", tmp_path / "d", timeout=10)
        assert r.ok and len(golpes) == 1
        r = fetch_file(_CtxGuardado(None), interno + "/doc.pdf", tmp_path / "e", timeout=10)   # sin guarda
        assert r.ok and len(golpes) == 2


class _Descarga:
    def __init__(self, url, datos=_PDF):
        self.url, self._datos, self.suggested_filename = url, datos, "a.pdf"
        self.borrado = False

    def failure(self):
        return None

    def save_as(self, ruta):
        Path(ruta).write_bytes(self._datos)

    def delete(self):
        self.borrado = True


class _PaginaDl:
    def __init__(self, descarga, guard):
        self.descarga = descarga
        self.context = type("C", (), {"talos_netguard": guard})()

    @contextlib.contextmanager
    def expect_download(self, timeout=None):
        info = type("I", (), {"value": None})()
        yield info
        info.value = self.descarga

    def click(self, sel):
        pass


def test_page_download_revisa_la_url_de_la_descarga(tmp_path, _publicas):
    """Defensa en profundidad del respaldo por navegador: la URL final de la descarga va a la guarda del contexto."""
    from talos.download import page_download
    d = _Descarga("http://127.0.0.2:8123/secreto.pdf", _SECRETO)
    r = page_download(_PaginaDl(d, NetGuard()), "#b", tmp_path / "d")
    assert not r.ok and r.reason == "blocked" and "127.0.0.2" in r.detail and d.borrado
    assert _archivos(tmp_path / "d") == []
    for url in ("http://127.0.0.1:8123/a.pdf", "blob:http://127.0.0.1/abc", "data:application/pdf;base64,AAAA"):
        r = page_download(_PaginaDl(_Descarga(url), NetGuard()), "#b", tmp_path / "ok", overwrite=True)
        assert r.ok, url
    r = page_download(_PaginaDl(_Descarga("http://127.0.0.2:8123/s.pdf"), None), "#b", tmp_path / "sin")
    assert r.ok                                   # sin guarda: como siempre


# ==== 2) talos.aio ===============================================================================================
def _correr(coro):
    import asyncio

    from talos.aio import aclose_http

    async def envuelto():
        try:
            return await coro
        finally:
            await aclose_http()
    return asyncio.run(envuelto())


def _html(h, cuerpo: bytes, status=200, extra=()):
    _responder(h, cuerpo, status, "text/html; charset=utf-8", extra)


@pytest.fixture
def _curl(monkeypatch):
    pytest.importorskip("curl_cffi")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")


def test_aio_flag_apagado_identico(_curl):
    from talos.aio import make_async_fetcher
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>SECRETO-INTERNO-42</p>")) as (interno, golpes):
        _n, aget = make_async_fetcher()
        assert aget.guard is None
        r = _correr(aget(interno + "/", timeout=10))
        assert r.status_code == 200 and b"SECRETO-INTERNO-42" in r.content and len(golpes) == 1


def test_aio_guarda_bloquea_directo_y_redireccion(_curl, _publicas):
    from talos.aio import make_async_fetcher
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>SECRETO-INTERNO-42</p>")) as (interno, golpes_internos):
        with _servidor("127.0.0.1", lambda h: _html(h, b"", 302, [("Location", interno + "/admin")])) as (pub, g):
            _n, aget = make_async_fetcher(block_private=True)

            async def main():
                with pytest.raises(BlockedDestinationError, match="127.0.0.2"):
                    await aget(pub + "/salta", timeout=10)
                with pytest.raises(BlockedDestinationError):
                    await aget(interno + "/", timeout=10)
                for raro in ("http://2130706434:1/", "http://localhost:1/", "http://[::1]:1/", "file:///etc/passwd"):
                    with pytest.raises(BlockedDestinationError):
                        await aget(raro, timeout=5)
            _correr(main())
            assert len(g) == 1 and golpes_internos == []


def _concurrentes(n, max_clients, monkeypatch):
    """``n`` peticiones simultáneas a ``n`` nombres distintos (``hI.invalid``), la mitad a cada servidor «público»
    (127.0.0.1 y 127.0.0.3), con un pool de ``max_clients`` transferencias (las demás esperan turno)."""
    import asyncio

    from talos.aio import make_async_fetcher
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>servidor-A</p>")) as (base_a, golpes_a), \
            _servidor("127.0.0.3", lambda h: _html(h, b"<p>servidor-B</p>")) as (base_b, golpes_b):
        pa, pb = base_a.rsplit(":", 1)[1], base_b.rsplit(":", 1)[1]
        destino = {f"h{i}.invalid": ("127.0.0.1" if i % 2 == 0 else "127.0.0.3") for i in range(n)}
        monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: [destino[h]])
        _n, aget = make_async_fetcher(block_private=True, max_clients=max_clients)

        async def una(i):
            puerto = pa if i % 2 == 0 else pb
            try:
                r = await aget(f"http://h{i}.invalid:{puerto}/q{i}", timeout=15)
            except Exception as exc:  # noqa: BLE001
                return i, type(exc).__name__
            esperado = b"servidor-A" if i % 2 == 0 else b"servidor-B"
            return i, "ok" if (r.status_code == 200 and esperado in r.content) else f"mal:{r.status_code}"

        async def todas():
            return await asyncio.gather(*(una(i) for i in range(n)))
        res = _correr(todas())
        return res, list(golpes_a), list(golpes_b), pa, pb


def test_aio_concurrentes_a_hosts_distintos_cada_una_con_su_ip(_curl, _publicas, monkeypatch):
    """La carrera: 40 corrutinas comparten la ``AsyncSession`` con 2 transferencias a la vez. Cada petición debe salir
    con SU entrada RESOLVE revisada (si no, curl resolvería ``hI.invalid`` por su cuenta y fallaría) y llegar al
    servidor de su nombre."""
    n = 40
    res, golpes_a, golpes_b, pa, pb = _concurrentes(n, 2, monkeypatch)
    assert [e for _i, e in res] == ["ok"] * n, [r for r in res if r[1] != "ok"]
    assert sorted(golpes_a) == sorted((f"h{i}.invalid:{pa}", f"/q{i}") for i in range(0, n, 2))
    assert sorted(golpes_b) == sorted((f"h{i}.invalid:{pb}", f"/q{i}") for i in range(1, n, 2))


class _Compartida:
    """Modelo de la versión ingenua: la entrada RESOLVE en un sitio compartido por todas las corrutinas (como un
    atributo de la sesión): la petición que retoma su turno lee la última que se puso."""

    def __init__(self):
        self.v = None

    def set(self, v):
        self.v = v

    def reset(self, _marca):
        pass

    def get(self):
        return self.v


def test_aio_control_la_entrada_compartida_tiene_carrera(_curl, _publicas, monkeypatch):
    """Control de la prueba anterior: con la entrada compartida (lo ingenuo) las peticiones que esperan turno salen
    con la entrada de otra y fallan. Así se ve que la prueba anterior detecta la carrera."""
    import talos.aio as aio
    monkeypatch.setattr(aio, "_RESOLVE_TAREA", _Compartida())
    res, _ga, _gb, _pa, _pb = _concurrentes(40, 2, monkeypatch)
    fallos = [r for r in res if r[1] != "ok"]
    assert len(fallos) >= 5, res


def test_aio_sin_ip_revisada_no_entrega_el_contenido(_curl, _publicas, monkeypatch):
    """Fail-closed: si curl conectara a otra IP que la revisada (p. ej. una curl_cffi que dejara de leer la opción por
    petición), la respuesta se cierra y sube ``BlockedDestinationError``."""
    import talos.aio as aio
    from talos.aio import make_async_fetcher
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>publico</p>")) as (base, golpes):
        puerto = base.rsplit(":", 1)[1]
        _n, aget = make_async_fetcher(block_private=True)
        assert _correr(aget(f"http://nombre.invalid:{puerto}/", timeout=10)).status_code == 200
        monkeypatch.setattr(aio, "_ip_revisada", lambda ip, revisadas: False)
        with pytest.raises(BlockedDestinationError, match="IP revisada"):
            _correr(aget(f"http://nombre.invalid:{puerto}/", timeout=10))
        assert len(golpes) == 2


@pytest.mark.parametrize("host", ["ｎｏｍｂｒｅ.invalid", "nombré.invalid"])
def test_aio_host_no_ascii_sale_con_su_ip_revisada(_curl, _publicas, monkeypatch, host):
    """curl pasa el host no ASCII a ASCII antes de mirar la entrada RESOLVE: con la forma cruda no casaba y curl
    resolvía por su cuenta (``nombre.invalid`` no existe: error de DNS; con un rebinding, otra IP)."""
    from talos.aio import make_async_fetcher
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>publico</p>")) as (base, golpes):
        puerto = base.rsplit(":", 1)[1]
        _n, aget = make_async_fetcher(block_private=True)
        r = _correr(aget(f"http://{host}:{puerto}/", timeout=10))
        assert r.status_code == 200 and b"publico" in r.content and len(golpes) == 1


def test_aio_hereda_la_guarda_de_la_sesion(_curl):
    """Como ``make_fetcher``/``make_requester``: una sesión que nació de un contexto con la guarda
    (``talos_netguard``) la enciende también en ``make_async_fetcher`` aunque no se pida (antes salía sin guarda)."""
    from talos.aio import make_async_fetcher
    from talos.cookiesession import TalosSession
    s = TalosSession()
    s.talos_netguard = NetGuard(["intranet.example"])
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>SECRETO-INTERNO-42</p>")) as (interno, golpes):
        _n, aget = make_async_fetcher(session=s)
        assert aget.guard is not None and "intranet.example" in aget.guard.allow_hosts
        with pytest.raises(BlockedDestinationError):
            _correr(aget(interno + "/", timeout=10))
        assert golpes == []
        _n, sin = make_async_fetcher(session=TalosSession())    # sin guarda en la sesión: idéntico a antes
        assert sin.guard is None


def test_sesion_guardada_conserva_la_guarda_heredada(tmp_path, monkeypatch):
    """La sesión que nació de un contexto con la guarda la enciende en el HTTP que sale de ella. Guardarla y cargarla
    la perdía (el egreso exigido sí se conservaba): la cargada salía a redes internas sin guarda."""
    import warnings

    from talos import webstorage as W
    from talos.cookiesession import TalosSession
    from talos.http import make_fetcher
    monkeypatch.setattr(W, "_hay_dpapi", lambda: False)             # mismo camino en Windows y en Linux

    def _ida_y_vuelta(s, nombre):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return TalosSession.load(s.save(tmp_path / nombre, allow_plaintext=True), allow_plaintext=True)

    s = TalosSession({"sid": "1"})
    s.talos_netguard = NetGuard(["Intranet.Example."])
    cargada = _ida_y_vuelta(s, "con_guarda")
    hecho = make_fetcher(session=cargada)
    assert hecho is not None
    _n, get = hecho
    assert get.guard is not None and get.guard.allow_hosts == frozenset({"intranet.example"})
    with pytest.raises(BlockedDestinationError):
        get("http://127.0.0.2:1/", timeout=5)
    sin = _ida_y_vuelta(TalosSession({"sid": "1"}), "sin_guarda")   # sin guarda al guardar: idéntico a antes
    assert sin.talos_netguard is None and make_fetcher(session=sin)[1].guard is None


def test_aio_ip_revisada_compara_direcciones():
    from talos.aio import _ip_revisada
    assert _ip_revisada("127.0.0.1", ["127.0.0.1"]) and _ip_revisada("::1", ["0:0::1"])
    assert not _ip_revisada("127.0.0.2", ["127.0.0.1"]) and not _ip_revisada("", ["127.0.0.1"])


def test_asynctalos_read_hereda_la_guarda_por_la_via_sync(tmp_path, _publicas):
    """``AsyncTalos.read`` corre ``Talos.read`` en un hilo con el ``Config`` del ``Talos`` del hilo: la guarda va
    incluida (destino directo y salto de redirección), sin abrir el navegador."""
    import asyncio

    from talos import Talos
    from talos.aio import AsyncTalos
    from talos.config import Config
    cfg = Config(block_private_networks=True, storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e")
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>SECRETO-INTERNO-42</p>")) as (interno, golpes):
        with _servidor("127.0.0.1", lambda h: _html(h, b"", 302, [("Location", interno + "/x")])) as (pub, _g):
            async def main():
                async with AsyncTalos(lambda: Talos(config=cfg), max_workers=2) as at:
                    return await at.read(interno + "/"), await at.read(pub + "/salta")
            directo, salto = asyncio.run(main())
    assert directo.ok is False and "block_private_networks" in (directo.error or "") and not directo.markdown
    assert salto.ok is False and "127.0.0.2" in (salto.error or "") and not salto.markdown
    assert golpes == []


# ==== 3) GuardProxy encadenado al proxy de salida (Config.proxy) ===================================================
class _ProxySalida:
    """Proxy de salida de prueba (127.0.0.1, puerto libre) con Basic auth: ``CONNECT`` y forma absoluta. Resuelve
    los nombres con SU tabla ``dns`` (el DNS del proxy) y anota ``(método, destino, credencial correcta)``."""

    def __init__(self, usuario="usuario-prueba", clave="clave-prueba", dns=None):
        import socketserver
        self.usuario, self.clave = usuario, clave
        self.esperado = "Basic " + base64.b64encode(f"{usuario}:{clave}".encode()).decode()
        self.dns = dict(dns or {})
        self.pedidos = []
        dueño = self

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                dueño._atender(self.request)

        class S(socketserver.ThreadingTCPServer):
            daemon_threads = True
            block_on_close = False

        self._srv = S(("127.0.0.1", 0), H)
        self._th = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._th.start()

    def url(self, clave=None):
        return f"http://{self.usuario}:{clave or self.clave}@127.0.0.1:{self._srv.server_address[1]}"

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()
        self._th.join(5)

    def _atender(self, cli):
        from urllib.parse import urlsplit
        cli.settimeout(20)
        try:
            cab = b""
            while b"\r\n\r\n" not in cab:
                trozo = cli.recv(65536)
                if not trozo:
                    return
                cab += trozo
            cabeza, resto = cab.split(b"\r\n\r\n", 1)
            lineas = cabeza.decode("latin-1").split("\r\n")
            metodo, destino, version = lineas[0].split(" ")
            auth = [v.strip() for k, _, v in (ln.partition(":") for ln in lineas[1:]) if k.lower() == "proxy-authorization"]
            ok = auth == [self.esperado]
            self.pedidos.append((metodo, destino, ok))
            if not ok:
                cli.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"prueba\"\r\n"
                            b"Content-Length: 0\r\nConnection: close\r\n\r\n")
                return
            if metodo == "CONNECT":
                host, _, puerto = destino.rpartition(":")
                up = socket.create_connection((self.dns.get(host, host.strip("[]")), int(puerto)), timeout=10)
                cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if resto:
                    up.sendall(resto)
            else:
                u = urlsplit(destino)
                up = socket.create_connection((self.dns.get(u.hostname, u.hostname), u.port or 80), timeout=10)
                otras = [ln for ln in lineas[1:] if not ln.lower().startswith(("proxy-", "connection"))]
                ruta = (u.path or "/") + (("?" + u.query) if u.query else "")
                up.sendall(("\r\n".join([f"{metodo} {ruta} {version}", *otras, "Connection: close"]) + "\r\n\r\n")
                           .encode("latin-1") + resto)
            ida = threading.Thread(target=ng._tubo, args=(cli, up), daemon=True)
            ida.start()
            ng._tubo(up, cli)
            ida.join(10)
            up.close()
        except OSError:
            pass
        finally:
            cli.close()


@contextlib.contextmanager
def _proxy_salida(**kw):
    p = _ProxySalida(**kw)
    try:
        yield p
    finally:
        p.close()


def _pedir(proxy_url, datos: bytes, despues: bytes = b"", timeout=10) -> bytes:
    """Manda ``datos`` al proxy; si responde 200 a un CONNECT, manda ``despues`` por el túnel. Lee hasta el cierre."""
    host, port = proxy_url.split("//")[1].rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=timeout) as s:
        s.sendall(datos)
        out = b""
        while True:
            try:
                trozo = s.recv(65536)
            except OSError:
                break
            if not trozo:
                break
            out += trozo
            if despues and out.startswith(b"HTTP/1.1 200 Connection Established\r\n\r\n"):
                s.sendall(despues)
                despues = b""
        return out


def _token(gp):
    return "Proxy-Authorization: Basic " + base64.b64encode(":".join(gp.credentials).encode()).decode() + "\r\n"


def test_upstream_supported():
    for si in ("http://u:p@proxy.ejemplo:3128", "http://10.0.0.1:8080", "https://h:443", "https://h",
               "socks5://u:p@h:1080", "socks5h://h", "socks4://h:1080", "socks4a://h:1080"):
        assert ng.upstream_supported(si), si
    for no in ("ftp://h:21", "socks://h:1080", "", None, "http://:80", "http://h:0"):
        assert not ng.upstream_supported(no), no
    with pytest.raises(ValueError):
        ng.GuardProxy(NetGuard(), upstream="ftp://h:21")


def test_guard_proxy_encadena_al_proxy_de_salida(_publicas):
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>SECRETO-INTERNO-42</p>")) as (interno, golpes_internos), \
            _servidor("127.0.0.1", lambda h: _html(h, b"<p>via-salida</p>")) as (pub, golpes), \
            _proxy_salida() as sal:
        gp = ng.GuardProxy(NetGuard(), upstream=sal.url()).start()
        try:
            hp_pub, hp_int = pub.split("//")[1], interno.split("//")[1]
            usuario, clave = gp.credentials
            assert usuario == "talos" and len(clave) >= 24 and clave not in sal.url()
            # sin la credencial de la instancia: 407 y nada sale
            r = _pedir(gp.url, f"CONNECT {hp_pub} HTTP/1.1\r\nHost: {hp_pub}\r\n\r\n".encode())
            assert r.startswith(b"HTTP/1.1 407") and b"Proxy-Authenticate: Basic" in r and sal.pedidos == []
            # interno: 403 (CONNECT) o corte (HTTP plano) sin pedirle nada al proxy de salida
            r = _pedir(gp.url, f"CONNECT {hp_int} HTTP/1.1\r\n{_token(gp)}\r\n".encode())
            assert r.startswith(b"HTTP/1.1 403") and sal.pedidos == []
            assert _pedir(gp.url, f"GET {interno}/ HTTP/1.1\r\nHost: {hp_int}\r\n{_token(gp)}\r\n".encode()) == b""
            assert sal.pedidos == [] and golpes_internos == []
            # público por CONNECT: el túnel lo abre el proxy de salida, con SU credencial
            pedido = f"GET /t HTTP/1.1\r\nHost: {hp_pub}\r\nConnection: close\r\n\r\n".encode()
            r = _pedir(gp.url, f"CONNECT {hp_pub} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"via-salida" in r and sal.pedidos == [("CONNECT", hp_pub, True)]
            # forma rara de la IP revisada: al proxy de salida le llega la forma canónica (no la puede leer distinto)
            puerto = hp_pub.rsplit(":", 1)[1]
            r = _pedir(gp.url, f"CONNECT 0x7f.1:{puerto} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"via-salida" in r and sal.pedidos[-1] == ("CONNECT", f"127.0.0.1:{puerto}", True)
            # HTTP plano: por el túnel hasta la IP revisada, en forma de origen; la credencial de la instancia no viaja
            r = _pedir(gp.url, f"GET {pub}/a?b=1 HTTP/1.1\r\nHost: {hp_pub}\r\n{_token(gp)}\r\n".encode())
            assert b"via-salida" in r and sal.pedidos[-1] == ("CONNECT", hp_pub, True)
            assert [p for _h, p in golpes] == ["/t", "/t", "/a?b=1"] and len(sal.pedidos) == 3
        finally:
            gp.close()


def test_guard_proxy_salida_que_niega_da_502(_publicas):
    with _servidor("127.0.0.1", lambda h: _html(h, b"<p>x</p>")) as (pub, golpes), _proxy_salida() as sal:
        gp = ng.GuardProxy(NetGuard(), upstream=sal.url(clave="mala")).start()
        try:
            hp = pub.split("//")[1]
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode())
            assert r.startswith(b"HTTP/1.1 502") and sal.pedidos == [("CONNECT", hp, False)] and golpes == []
        finally:
            gp.close()


def test_guard_proxy_exento_con_salida_no_resuelve_local(monkeypatch, _publicas):
    """Un host de ``private_network_allow`` va igual por el proxy de salida, que lo resuelve (sin DNS local)."""
    def no_resolver(h, p=None):
        raise AssertionError("no debe resolver localmente un exento con proxy de salida")
    monkeypatch.setattr(ng, "resolve_host", no_resolver)
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>intranet</p>")) as (interno, golpes), \
            _proxy_salida(dns={"intranet.invalid": "127.0.0.2"}) as sal:
        gp = ng.GuardProxy(NetGuard(["intranet.invalid"]), upstream=sal.url()).start()
        try:
            hp = "intranet.invalid:" + interno.rsplit(":", 1)[1]
            pedido = f"GET / HTTP/1.1\r\nHost: {hp}\r\nConnection: close\r\n\r\n".encode()
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"intranet" in r and sal.pedidos == [("CONNECT", hp, True)] and len(golpes) == 1
        finally:
            gp.close()


def test_residuo_rebinding_por_el_dns_del_proxy_de_salida(monkeypatch, _publicas):
    """Residuo CERRADO: con proxy de salida, si su DNS dice otra cosa que el DNS local (rebinding, split-horizon), el
    proxy conectaría a la interna aunque la guarda revisó una IP pública. Ahora GuardProxy le pide el túnel a la IP
    REVISADA (``CONNECT 127.0.0.1:puerto``), también para el HTTP plano: el DNS del proxy no interviene. Control: con
    ``proxy_dns`` (para un proxy que no admite CONNECT a una IP) el proxy recibe el nombre y el residuo vuelve."""
    monkeypatch.setattr(ng, "resolve_host", lambda h, p=None: ["127.0.0.1"])        # DNS local: «público»
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>SECRETO-INTERNO-42</p>")) as (interno, golpes), \
            _proxy_salida(dns={"rebind.invalid": "127.0.0.2"}) as sal:                 # DNS del proxy: interno
        puerto = interno.rsplit(":", 1)[1]
        hp = "rebind.invalid:" + puerto
        pedido = f"GET / HTTP/1.1\r\nHost: {hp}\r\nConnection: close\r\n\r\n".encode()
        gp = ng.GuardProxy(NetGuard(), upstream=sal.url()).start()
        try:
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"SECRETO-INTERNO-42" not in r and golpes == []
            assert sal.pedidos == [("CONNECT", f"127.0.0.1:{puerto}", True)]          # la IP revisada, no el nombre
            r = _pedir(gp.url, f"GET http://{hp}/ HTTP/1.1\r\nHost: {hp}\r\n{_token(gp)}\r\n".encode())
            assert b"SECRETO-INTERNO-42" not in r and golpes == []
            assert sal.pedidos[-1] == ("CONNECT", f"127.0.0.1:{puerto}", True)
        finally:
            gp.close()
        gp = ng.GuardProxy(NetGuard(proxy_dns=True), upstream=sal.url()).start()
        try:
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"SECRETO-INTERNO-42" in r and len(golpes) == 1                        # control: con proxy_dns sigue
        finally:
            gp.close()


def test_guarda_red_con_proxy_http_encadena_y_con_socks_queda_la_ruta(tmp_path, monkeypatch):
    """Con un proxy http:// o SOCKS el proxy local encadena a él (SOCKS antes quedaba solo con la ruta); un esquema que
    no sabe encadenar deja solo la ruta, con el proxy tal cual."""
    from talos.browser import TalosBrowser
    from talos.config import Config
    b = TalosBrowser(Config(block_private_networks=True, proxy="http://usuario-prueba:clave-prueba@127.0.0.1:9"))
    try:
        guard, pw = b._guarda_red()
        assert guard is not None and pw["server"] == b._guard_proxy.url and pw["bypass"] == "<-loopback>"
        assert (pw["username"], pw["password"]) == b._guard_proxy.credentials and "clave-prueba" not in str(pw)
        assert b._guard_proxy._salida == ("127.0.0.1", 9)
    finally:
        b.stop()
    b = TalosBrowser(Config(block_private_networks=True, proxy="socks5://usuario-prueba:clave-prueba@127.0.0.1:9"))
    try:
        guard, pw = b._guarda_red()
        assert guard is not None and pw["server"] == b._guard_proxy.url and b._guard_proxy._salida == ("127.0.0.1", 9)
        assert "clave-prueba" not in str(pw)
    finally:
        b.stop()
    monkeypatch.setattr(ng, "upstream_supported", lambda url: False)   # esquema que no encadena: solo la ruta
    b = TalosBrowser(Config(block_private_networks=True, proxy="socks5://usuario-prueba:clave-prueba@127.0.0.1:9"))
    try:
        guard, pw = b._guarda_red()
        assert guard is not None and pw["server"] == "socks5://127.0.0.1:9" and getattr(b, "_guard_proxy", None) is None
    finally:
        b.stop()
    b = TalosBrowser(Config(block_private_networks=True))       # sin proxy de salida: credencial igual
    try:
        guard, pw = b._guarda_red()
        assert b._guard_proxy._salida is None and b._guard_proxy.credentials is not None
        assert (pw["username"], pw["password"]) == b._guard_proxy.credentials
    finally:
        b.stop()
    b = TalosBrowser(Config(proxy="http://usuario-prueba:clave-prueba@127.0.0.1:9"))   # apagado: idéntico
    guard, pw = b._guarda_red()
    assert guard is None and pw == {"server": "http://127.0.0.1:9", "username": "usuario-prueba",
                                    "password": "clave-prueba"}


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001
        return False


def _pagina_publica(interno):
    pagina = (f"<html><body><h1>publica</h1><p>Texto publico de relleno suficiente para la lectura.</p>"
              f"<iframe src='{interno}/frame'></iframe><p id='js'></p><script>fetch('{interno}/api')"
              f".then(r=>r.text()).then(t=>document.getElementById('js').textContent=t)"
              f".catch(()=>document.getElementById('js').textContent='fetch-bloqueado')</script>"
              f"</body></html>").encode()

    def manejar(h):
        if h.path == "/salta":
            _html(h, b"", 302, [("Location", interno + "/x")])
        else:
            _html(h, pagina)
    return manejar


@pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")
def test_navegador_con_proxy_de_salida_y_guarda(tmp_path, _publicas, monkeypatch):
    """Chromium real con ``Config.proxy`` y la guarda: todo sale por GuardProxy → proxy de salida (con su
    autenticación). La redirección a la interna falla con error claro, el iframe y el fetch no llegan, y la página
    pública se lee a través del proxy de salida. Control: con solo la ruta (lo de antes, y lo que queda con SOCKS) la
    misma redirección SÍ entrega el contenido interno."""
    from talos import Talos
    from talos.config import Config
    with _servidor("127.0.0.2", lambda h: _html(h, b"<p>SECRETO-INTERNO-42 con relleno de texto.</p>")) as \
            (interno, golpes), _proxy_salida() as sal:
        with _servidor("127.0.0.1", _pagina_publica(interno)) as (base, _g):
            cfg = Config(block_private_networks=True, proxy=sal.url(), storage_dir=tmp_path / "p",
                         evidence_dir=tmp_path / "e")
            t = Talos(config=cfg)
            r = t.read(base + "/salta", prefer_http=False)
            assert r.ok is False and "127.0.0.2" in (r.error or "") and not r.markdown
            r = t.read(base + "/", prefer_http=False, wait_for=1500)
            assert r.ok and "publica" in r.markdown and "SECRETO" not in (r.markdown or "")
            assert golpes == []
            assert ("CONNECT", base.split("//")[1], True) in sal.pedidos     # por el proxy de salida, a la IP revisada
            assert sal.pedidos and all(ok for _m, _d, ok in sal.pedidos)      # GuardProxy manda la credencial siempre
            assert not any("127.0.0.2" in d for _m, d, _ok in sal.pedidos)

            monkeypatch.setattr(ng, "upstream_supported", lambda url: False)     # solo la ruta
            t2 = Talos(config=Config(block_private_networks=True, proxy=sal.url(), storage_dir=tmp_path / "p2",
                                     evidence_dir=tmp_path / "e2"))
            r = t2.read(base + "/salta", prefer_http=False)
            assert r.ok and "SECRETO-INTERNO-42" in r.markdown and golpes            # el residuo de antes


@contextlib.contextmanager
def _salida_que_graba(ventana=1.2):
    """Proxy de salida mínimo que GRABA todo lo que le llega por cada conexión durante ``ventana`` s y luego responde
    200 (como un proxy keep-alive que leyera también lo que viene detrás de la primera petición)."""
    grabado = []
    srv = socket.create_server(("127.0.0.1", 0))
    srv.settimeout(0.2)
    fin = threading.Event()

    def atender(c):
        import time
        datos, limite = b"", time.monotonic() + ventana
        c.settimeout(0.1)
        while time.monotonic() < limite:
            try:
                trozo = c.recv(65536)
            except OSError:
                continue
            if not trozo:
                break
            datos += trozo
        grabado.append(datos)
        try:
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        finally:
            c.close()

    def bucle():
        while not fin.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            threading.Thread(target=atender, args=(c,), daemon=True).start()
    th = threading.Thread(target=bucle, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.getsockname()[1]}", grabado
    finally:
        fin.set()
        th.join(5)
        srv.close()


def test_guard_proxy_salida_solo_reenvia_la_primera_peticion(_publicas):
    """HTTP plano por el proxy de salida EN FORMA ABSOLUTA (con ``proxy_dns``; sin él va por el túnel a la IP
    revisada): lo que el cliente mande DESPUÉS de la primera petición (en el mismo envío o más tarde por la misma
    conexión: keep-alive, encadenado) podría ir a otro host, que el proxy de salida resolvería sin revisar. Solo se
    reenvían la primera petición y su cuerpo declarado."""
    import time
    with _salida_que_graba() as (url_salida, grabado):
        gp = ng.GuardProxy(NetGuard(proxy_dns=True), upstream=url_salida).start()
        try:
            host, port = gp.url.split("//")[1].rsplit(":", 1)
            segunda = b"GET http://127.0.0.2:8123/secreto HTTP/1.1\r\nHost: 127.0.0.2:8123\r\n\r\n"
            primera = (f"POST http://127.0.0.1:8123/form HTTP/1.1\r\nHost: 127.0.0.1:8123\r\n{_token(gp)}"
                       f"Content-Length: 5\r\n\r\n").encode()
            with socket.create_connection((host, int(port)), timeout=10) as s:
                s.sendall(primera + b"ab")                 # parte del cuerpo junto con la cabecera...
                time.sleep(0.2)
                s.sendall(b"cde" + segunda)                # ...el resto, y detrás otra petición a la interna
                time.sleep(0.2)
                s.sendall(segunda)                         # y otra más por la misma conexión
                s.settimeout(5)
                r = s.recv(65536)
            assert r.startswith(b"HTTP/1.1 200") and len(grabado) == 1
            g = grabado[0]
            assert g.count(b" HTTP/1.1\r\n") == 1 and b"127.0.0.2" not in g and g.endswith(b"\r\n\r\nabcde"), g
            assert b"Connection: close" in g and gp.credentials[1].encode() not in g
            # un cuerpo sin final conocido (chunked) no se reenvía por el proxy de salida
            r = _pedir(gp.url, (f"POST http://127.0.0.1:8123/x HTTP/1.1\r\nHost: 127.0.0.1:8123\r\n{_token(gp)}"
                                f"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n").encode())
            assert r.startswith(b"HTTP/1.1 400") and len(grabado) == 1
        finally:
            gp.close()


def test_largo_cuerpo():
    assert ng._largo_cuerpo(["Host: a"]) == 0 and ng._largo_cuerpo(["Content-Length: 12"]) == 12
    assert ng._largo_cuerpo(["Content-Length: 3", "content-length: 3"]) == 3
    for malo in (["Content-Length: 3", "Content-Length: 4"], ["Content-Length: -1"], ["Content-Length: 1e3"],
                 ["Transfer-Encoding: chunked"], ["Content-Length: 3", "Transfer-Encoding: chunked"]):
        assert ng._largo_cuerpo(malo) is None, malo


# ---- la sesión que nace de un contexto con la guarda la lleva al HTTP ------------------------------------------
class _CtxConGuarda:
    def __init__(self, guard):
        self.talos_netguard = guard

    def cookies(self):
        return []


def test_from_context_copia_la_guarda_y_make_fetcher_la_hereda():
    from talos.cookiesession import TalosSession
    from talos.http import make_fetcher
    from talos.netguard import BlockedDestinationError, NetGuard

    g = NetGuard(("intranet.ejemplo",))
    s = TalosSession.from_context(_CtxConGuarda(g))
    assert s.talos_netguard is g
    hecho = make_fetcher(session=s)                      # sin block_private: lo enciende la sesión
    if hecho is None:
        pytest.skip("sin cliente HTTP")
    assert hecho[1].guard is not None and "intranet.ejemplo" in hecho[1].guard.allow_hosts
    with pytest.raises(BlockedDestinationError):
        hecho[1]("http://127.0.0.1:9/")
    assert TalosSession.from_context(_CtxConGuarda(None)).talos_netguard is None
    assert make_fetcher(session=TalosSession())[1].guard is None      # sin guarda: idéntico a antes



def test_sessionhost_entrega_la_sesion_con_la_guarda_del_contexto(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from _http_ctx import HttpContext

    from talos.account import SessionHost

    g = NetGuard(("intranet.ejemplo",))
    with _servidor("127.0.0.1", lambda h: _responder(h, b"panel", ctype="text/html")) as (base, _g):
        host = SessionHost("portal", storage_dir=tmp_path, check_url=base + "/panel", login_when="/login",
                           http_timeout_s=5)
        host.adopt_session([dict(name="sid", value="s-1", domain="127.0.0.1", path="/", expires=-1,
                                 httpOnly=True, secure=False, sameSite="Lax")])
        try:
            ctx = HttpContext()
            ctx.talos_netguard = g
            assert host.ensure_login(ctx).talos_netguard is g
            assert host.ensure_login(HttpContext()).talos_netguard is None       # sin guarda: como antes
        finally:
            host.close()


def test_guard_proxy_sin_salida_con_credencial(_publicas):
    """``auth=True`` sin ``upstream`` (lo que pide ``TalosBrowser``): sin la credencial, ``407`` y nada sale; con ella,
    sale directo y la cabecera ``Proxy-Authorization`` no llega al destino. Sin ``auth``: abierto, como antes."""
    cabeceras = []

    def manejar(h):
        cabeceras.append({k.lower(): v for k, v in h.headers.items()})
        _html(h, b"<p>publica</p>")

    with _servidor("127.0.0.1", manejar) as (pub, golpes):
        hp = pub.split("//")[1]
        gp = ng.GuardProxy(NetGuard(), auth=True).start()
        try:
            usuario, clave = gp.credentials
            assert usuario == "talos" and len(clave) >= 24
            for pedido in (f"CONNECT {hp} HTTP/1.1\r\nHost: {hp}\r\n\r\n",
                           f"GET {pub}/a HTTP/1.1\r\nHost: {hp}\r\n\r\n",
                           f"GET {pub}/a HTTP/1.1\r\nHost: {hp}\r\nProxy-Authorization: Basic dGFsb3M6bWFsYQ==\r\n\r\n"):
                assert _pedir(gp.url, pedido.encode()).startswith(b"HTTP/1.1 407")
            assert golpes == []
            r = _pedir(gp.url, f"GET {pub}/a HTTP/1.1\r\nHost: {hp}\r\n{_token(gp)}\r\n".encode())
            assert b"publica" in r and len(golpes) == 1 and "proxy-authorization" not in cabeceras[-1]
            pedido = f"GET /t HTTP/1.1\r\nHost: {hp}\r\nConnection: close\r\n\r\n".encode()
            r = _pedir(gp.url, f"CONNECT {hp} HTTP/1.1\r\n{_token(gp)}\r\n".encode(), pedido)
            assert b"publica" in r and len(golpes) == 2
        finally:
            gp.close()
        abierto = ng.GuardProxy(NetGuard()).start()                  # sin auth: idéntico a antes
        try:
            assert abierto.credentials is None
            assert b"publica" in _pedir(abierto.url, f"GET {pub}/b HTTP/1.1\r\nHost: {hp}\r\n\r\n".encode())
        finally:
            abierto.close()
