"""BUG-R1: ``Config.proxy`` y ``require_proxy`` llegan a las rutas auxiliares (cuenta, latido, comprobación, traspaso a
HTTP, descargas). Un origen local cuenta los golpes DIRECTOS (sin pasar por el proxy) y un proxy local de reenvío
cuenta los suyos; todo en 127.0.0.1 con puerto libre y sin Chromium (contexto falso de ``_http_ctx``)."""
from __future__ import annotations

import contextlib
import http.client
import http.server
import threading
import types
from urllib.parse import urlsplit

import pytest

from _http_ctx import HttpContext
from talos import Config
from talos.account import SessionHost
from talos.browser import TalosBrowser
from talos.cookiesession import TalosSession, egress_tag
from talos.download import download, fetch_file
from talos.http import EgressError, close_pool, egress_for, make_fetcher
from talos.sessioncheck import check_http, keepalive

_PDF = b"%PDF-1.4\n" + b"0" * 2048


# ---- servidores locales -------------------------------------------------------------------------------------
class _Origen:
    def __init__(self):
        self.mu = threading.Lock()
        self.directos = 0
        self.por_proxy = 0
        org = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                with org.mu:
                    if self.headers.get("X-Via-Proxy") == "1":
                        org.por_proxy += 1
                    else:
                        org.directos += 1
                if self.path.startswith("/doc.pdf"):
                    cuerpo, tipo = _PDF, "application/pdf"
                else:
                    cuerpo, tipo = b"<html><body>panel de la cuenta</body></html>", "text/html; charset=utf-8"
                self.send_response(200)
                self.send_header("Content-Type", tipo)
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    @property
    def golpes(self):
        with self.mu:
            return self.directos + self.por_proxy


class _Proxy:
    """Proxy HTTP de reenvío mínimo (petición en forma absoluta) que cuenta lo que pasa por él."""

    def __init__(self):
        self.mu = threading.Lock()
        self.hits = 0
        px = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _reenviar(self):
                u = urlsplit(self.path)
                if not u.scheme:
                    self.send_error(400)
                    return
                with px.mu:
                    px.hits += 1
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else None
                hdrs = {k: v for k, v in self.headers.items()
                        if k.lower() not in ("proxy-connection", "connection", "keep-alive", "proxy-authorization",
                                             "host", "content-length")}
                hdrs["X-Via-Proxy"] = "1"
                c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
                try:
                    c.request(self.command, u.path + (f"?{u.query}" if u.query else ""), body=body, headers=hdrs)
                    r = c.getresponse()
                    data = r.read()
                    self.send_response(r.status)
                    for k, v in r.getheaders():
                        if k.lower() not in ("transfer-encoding", "connection", "content-length", "keep-alive"):
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                finally:
                    c.close()

            do_GET = do_POST = _reenviar

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


@contextlib.contextmanager
def _servir(*servidores):
    hilos = []
    for s in servidores:
        t = threading.Thread(target=s.srv.serve_forever, daemon=True)
        t.start()
        hilos.append(t)
    try:
        yield
    finally:
        close_pool()                         # suelta los clientes con pooling (conexiones al proxy)
        for s in servidores:
            s.srv.shutdown()
            s.srv.server_close()
        for t in hilos:
            t.join(5)


@pytest.fixture
def red():
    org, px, px2 = _Origen(), _Proxy(), _Proxy()
    with _servir(org, px, px2):
        yield types.SimpleNamespace(org=org, px=px, px2=px2)


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    pytest.importorskip(request.param)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    return request.param


@pytest.fixture(autouse=True)
def _sin_hosts_vivos(tmp_path):
    yield
    with SessionHost._REGISTRY_MU:
        vivos = list(SessionHost._REGISTRY.values())
    for h in vivos:
        if str(tmp_path) in str(h.folder):
            h.close()


def _registros(base):
    host = urlsplit(base).hostname
    return [dict(name="sid", value="s-1", domain=host, path="/", expires=-1, httpOnly=True, secure=False,
                 sameSite="Lax")]


class _PwFalso:
    """``sync_playwright()`` falso: ``launch_persistent_context`` devuelve un :class:`HttpContext` y anota el proxy
    que Talos le pasó a Chromium. Sirve para recorrer ``TalosBrowser.context`` de verdad sin abrir un navegador."""

    def __init__(self):
        self.proxies = []
        self.chromium = self

    def launch_persistent_context(self, path, **kw):
        self.proxies.append(kw.get("proxy"))
        return _CtxNavegador()


class _CtxNavegador(HttpContext):
    """Lo que ``_open_context`` configura al lanzar (guiones y plazos por defecto) se acepta sin hacer nada."""

    def __getattr__(self, nombre):
        if nombre == "add_init_script" or nombre.startswith("set_default_"):
            return lambda *a, **k: None
        raise AttributeError(nombre)


def _tb(cfg):
    tb = TalosBrowser(cfg)
    tb._pw = _PwFalso()
    return tb


def _cuenta_kw(base):
    return dict(check_url=base + "/panel", login_when="/login", http_timeout_s=5)


# ---- TalosBrowser.account: la comprobación y el latido usan Config ------------------------------------------
def test_cuenta_comprueba_y_late_por_el_proxy_de_config(red, cliente, tmp_path):
    tb = TalosBrowser(Config(storage_dir=str(tmp_path), proxy=red.px.url))
    cuenta = tb.account("portal", **_cuenta_kw(red.org.base))
    cuenta.adopt_session(_registros(red.org.base))
    assert cuenta.check() is True
    hb = cuenta.start_heartbeat(3600)
    assert hb.tick() == "vivo"
    cuenta.close()
    assert red.org.directos == 0
    assert red.org.por_proxy == 2 and red.px.hits == 2


def test_cuenta_sin_politica_de_egreso_sale_directo_como_antes(red, tmp_path):
    tb = TalosBrowser(Config(storage_dir=str(tmp_path)))
    cuenta = tb.account("portal", **_cuenta_kw(red.org.base))
    assert cuenta.host.egress is None
    cuenta.adopt_session(_registros(red.org.base))
    assert cuenta.check() is True
    assert (red.org.directos, red.px.hits) == (1, 0)


def test_cuenta_con_require_proxy_sin_proxy_falla_antes_de_crear_nada(red, tmp_path):
    tb = TalosBrowser(Config(storage_dir=str(tmp_path), require_proxy=True))
    with pytest.raises(EgressError):
        tb.account("portal", **_cuenta_kw(red.org.base))
    with pytest.raises(EgressError):                    # un require_proxy=False del llamador no afloja Config
        tb.account("portal", require_proxy=False, **_cuenta_kw(red.org.base))
    assert [h for h in SessionHost._REGISTRY.values() if str(tmp_path) in str(h.folder)] == []
    assert red.org.golpes == 0


def test_proxy_explicito_de_la_cuenta_manda_sobre_config(red, tmp_path):
    tb = TalosBrowser(Config(storage_dir=str(tmp_path), proxy=red.px2.url))
    cuenta = tb.account("portal", proxy=red.px.url, **_cuenta_kw(red.org.base))
    cuenta.adopt_session(_registros(red.org.base))
    assert cuenta.check() is True
    assert (red.px.hits, red.px2.hits, red.org.directos) == (1, 0, 0)


# ---- préstamo por TalosBrowser: contexto marcado, sesión entregada y descarga ---------------------------------
def test_prestamo_marca_el_contexto_y_su_sesion_descarga_por_el_proxy(red, cliente, tmp_path):
    tb = _tb(Config(storage_dir=str(tmp_path / "perfiles"), proxy=red.px.url))
    cuenta = tb.account("portal", **_cuenta_kw(red.org.base))
    cuenta.adopt_session(_registros(red.org.base))
    with cuenta.lease(timeout_s=10) as ls:
        assert ls.ctx.talos_egress == (red.px.url, False)
        sess = ls.session
        assert sess.talos_egress == (red.px.url, False)
        r = download(sess, red.org.base + "/doc.pdf", tmp_path / "dl")
        r2 = fetch_file(ls.ctx, red.org.base + "/doc.pdf", tmp_path / "dl")
    assert r.ok and r2.ok, (r.reason, r.detail, r2.reason, r2.detail)
    assert tb._pw.proxies == [{"server": red.px.url}]           # Chromium recibió el mismo proxy
    assert red.org.directos == 0
    assert red.px.hits == 3                                     # comprobación del préstamo + 2 descargas


def test_ensure_login_entrega_la_sesion_con_el_egreso_de_la_cuenta(red, tmp_path):
    host = SessionHost("portal", storage_dir=tmp_path, proxy=red.px.url, **_cuenta_kw(red.org.base))
    host.adopt_session(_registros(red.org.base))
    sess = host.ensure_login(HttpContext())
    host.close()
    assert sess.talos_egress == (red.px.url, False)
    assert download(sess, red.org.base + "/doc.pdf", tmp_path / "dl").ok
    assert red.org.directos == 0 and red.px.hits == 2


# ---- SessionHost suelto ---------------------------------------------------------------------------------------
def test_sessionhost_require_proxy(red, tmp_path):
    with pytest.raises(EgressError):
        SessionHost("a", storage_dir=tmp_path, require_proxy=True, **_cuenta_kw(red.org.base))
    host = SessionHost("b", storage_dir=tmp_path, proxy=red.px.url, require_proxy=True, **_cuenta_kw(red.org.base))
    host.adopt_session(_registros(red.org.base))
    assert host.check() is True
    assert host.ensure_login().talos_egress == (red.px.url, True)
    host.close()
    assert red.org.directos == 0 and red.px.hits == 2


def test_shared_no_reutiliza_un_dueno_con_otro_egreso(red, tmp_path):
    kw = _cuenta_kw(red.org.base)
    directo = SessionHost.shared("portal", storage_dir=tmp_path, **kw)
    assert SessionHost.shared("portal", storage_dir=tmp_path, proxy=None, require_proxy=False, **kw) is directo
    secreto = red.px.url.replace("http://", "http://usuario:clave-secreta@")
    with pytest.raises(ValueError) as e:
        SessionHost.shared("portal", storage_dir=tmp_path, proxy=secreto, **kw)
    assert "clave-secreta" not in str(e.value) and "egreso" in str(e.value)
    tb = TalosBrowser(Config(storage_dir=str(tmp_path), proxy=red.px.url))
    with pytest.raises(ValueError):                      # la fachada tampoco hereda en silencio el dueño directo
        tb.account("portal", **kw)
    directo.close()
    con_proxy = tb.account("portal", **kw).host
    assert con_proxy is not directo and con_proxy.egress == (red.px.url, False)
    assert SessionHost.shared("portal", storage_dir=tmp_path, proxy=red.px.url, **kw) is con_proxy
    with pytest.raises(ValueError):                      # mismo proxy pero ahora exigido: otro egreso
        SessionHost.shared("portal", storage_dir=tmp_path, proxy=red.px.url, require_proxy=True, **kw)
    assert red.org.golpes == 0


def test_shared_carrera_de_hilos_con_egresos_distintos(tmp_path):
    """Carrera: N hilos piden a la vez la misma cuenta, la mitad directo y la mitad con proxy. Debe quedar UN dueño;
    los de su egreso reciben ESE objeto y los del otro, ``ValueError`` (nunca un dueño directo para quien exige
    proxy, ni dos dueños)."""
    kw = dict(check_url="http://127.0.0.1:9/panel", login_when="/login")
    n = 12
    barrera = threading.Barrier(n)
    out = [None] * n

    def pedir(i):
        extra = {"proxy": "http://127.0.0.1:9", "require_proxy": True} if i % 2 else {}
        barrera.wait()
        try:
            out[i] = SessionHost.shared("portal", storage_dir=tmp_path, **kw, **extra)
        except ValueError as e:
            out[i] = e

    hilos = [threading.Thread(target=pedir, args=(i,)) for i in range(n)]
    for t in hilos:
        t.start()
    for t in hilos:
        t.join(10)
    hosts = {id(x) for x in out if isinstance(x, SessionHost)}
    assert len(hosts) == 1
    dueno = next(x for x in out if isinstance(x, SessionHost))
    for i, x in enumerate(out):
        mismo_egreso = (dueno.egress is not None) == bool(i % 2)
        assert (x is dueno) if mismo_egreso else isinstance(x, ValueError)


# ---- funciones sueltas ----------------------------------------------------------------------------------------
def test_download_require_proxy_sin_proxy_no_hace_ninguna_peticion(red, tmp_path):
    dest = tmp_path / "dl"
    dest.mkdir()
    r = download(TalosSession(_registros(red.org.base)), red.org.base + "/doc.pdf", dest, require_proxy=True)
    assert (r.ok, r.reason) == (False, "egress") and "require_proxy" in r.detail
    llamadas = []
    r2 = fetch_file(HttpContext(), red.org.base + "/doc.pdf", dest, require_proxy=True,
                    page_action=lambda page: llamadas.append(page))
    assert r2.reason == "egress" and llamadas == []      # tampoco cae al navegador
    assert red.org.golpes == 0 and list(dest.iterdir()) == []


def test_download_proxy_explicito_manda_sobre_el_de_la_sesion(red, cliente, tmp_path):
    sess = TalosSession(_registros(red.org.base))
    sess.talos_egress = (red.px2.url, False)
    assert download(sess, red.org.base + "/doc.pdf", tmp_path, proxy=red.px.url).ok
    assert download(sess, red.org.base + "/doc.pdf", tmp_path).ok
    assert (red.px.hits, red.px2.hits, red.org.directos) == (1, 1, 0)


def test_download_sin_marca_ni_flag_sale_directo_como_antes(red, tmp_path):
    assert download(TalosSession(_registros(red.org.base)), red.org.base + "/doc.pdf", tmp_path).ok
    assert (red.org.directos, red.px.hits) == (1, 0)


def test_check_http_y_traspaso_heredan_el_egreso_del_contexto(red, tmp_path):
    ctx = HttpContext()
    ctx.add_cookies(_registros(red.org.base))
    ctx.talos_egress = (red.px.url, False)                # lo que pone TalosBrowser.context con Config.proxy
    assert check_http(ctx, red.org.base + "/panel", login_when="/login", timeout=5) is True
    sess = TalosSession.from_context(ctx)
    assert sess.talos_egress == (red.px.url, False)
    _n, get = make_fetcher(session=sess)                  # el traspaso documentado en docs/GUIA.md
    assert get(red.org.base + "/panel", "es-CO", 5).status_code == 200
    assert red.org.directos == 0 and red.px.hits == 2


def test_check_http_require_proxy_sin_proxy_lanza_sin_peticion(red):
    sess = TalosSession(_registros(red.org.base))
    with pytest.raises(EgressError):
        check_http(sess, red.org.base + "/panel", login_when="/login", require_proxy=True)
    sess.talos_egress = (None, True)                      # exigido por la sesión
    with pytest.raises(EgressError):
        check_http(sess, red.org.base + "/panel", login_when="/login")
    assert red.org.golpes == 0


def test_keepalive_require_proxy_no_arranca_el_hilo(red):
    antes = set(threading.enumerate())       # objetos, no ident: Linux reutiliza el ident de un hilo que terminó
    with pytest.raises(EgressError):
        keepalive(TalosSession(_registros(red.org.base)), red.org.base + "/panel", login_when="/login",
                  every_s=0.05, require_proxy=True)
    nuevos = [t for t in threading.enumerate() if t not in antes and t.name.startswith("talos-latido")]
    assert nuevos == [] and red.org.golpes == 0


def test_keepalive_late_por_el_proxy(red):
    hb = keepalive(TalosSession(_registros(red.org.base)), red.org.base + "/panel", login_when="/login",
                   every_s=3600, proxy=red.px.url, require_proxy=True, timeout=5)
    try:
        assert hb.tick() == "vivo"
    finally:
        hb.stop(5)
    assert red.org.directos == 0 and red.px.hits == 1


def test_egress_for_y_la_marca():
    assert egress_for(None, None) is None and egress_for("http://p:1", None) == "http://p:1"
    assert egress_tag((None, False)) is None and egress_tag(("", 0)) is None
    assert egress_tag(types.SimpleNamespace()) is None
    from unittest.mock import MagicMock
    assert egress_for(None, MagicMock()) is None          # un doble que «tiene» cualquier atributo no inventa egreso
    s = TalosSession()
    s.talos_egress = ("http://p:1", True)
    assert egress_for(None, s) == "http://p:1" and egress_for("http://q:2", s) == "http://q:2"
    s.talos_egress = (None, True)
    with pytest.raises(EgressError):
        egress_for(None, s)
    assert TalosSession().talos_egress is None and TalosSession.from_context(HttpContext()).talos_egress is None


# ---- fachada Talos: los pesos del detector no se bajan por la IP directa --------------------------------------
class _VLM:
    def ask_image(self, *a, **k):
        return ""


@pytest.mark.parametrize("cfg, esperado", [
    (Config(), {}),
    (Config(proxy="http://127.0.0.1:9"), {"allow_download": False}),
    (Config(require_proxy=True), {"allow_download": False}),
])
def test_talos_no_descarga_pesos_por_ip_directa_con_politica_de_egreso(monkeypatch, cfg, esperado):
    from talos import Talos
    from talos.captcha import objectdet
    vistos = []
    monkeypatch.setattr(objectdet, "get_default_detector", lambda **kw: vistos.append(kw))
    Talos(model=_VLM(), config=cfg)
    assert vistos == [esperado]


def test_detector_sin_descarga_no_cachea_el_none(monkeypatch):
    from talos.captcha import objectdet
    monkeypatch.setattr(objectdet, "_DEFAULT", None)
    monkeypatch.setattr(objectdet, "_DEFAULT_INTENTADO", False)
    pedidos = []
    monkeypatch.setattr(objectdet, "_construir_default", lambda allow_download=True: pedidos.append(allow_download))
    assert objectdet.get_default_detector(allow_download=False) is None
    assert objectdet._DEFAULT_INTENTADO is False          # otro llamador sin política aún puede descargarlos
    objectdet.get_default_detector()
    assert pedidos == [False, True] and objectdet._DEFAULT_INTENTADO is True


def test_construir_default_sin_descarga_no_toca_la_red(monkeypatch, tmp_path):
    from talos.captcha import objectdet
    if objectdet.ort is None or objectdet.cv2 is None or objectdet.np is None:
        pytest.skip("sin onnxruntime/cv2/numpy el detector ni se intenta")
    monkeypatch.delenv("TALOS_DETECTOR_WEIGHTS", raising=False)
    monkeypatch.setattr(objectdet, "_weights_dir", lambda: tmp_path)          # sin pesos en disco
    monkeypatch.setattr(objectdet, "ensure_weights", lambda *a, **k: pytest.fail("descargó pesos"))
    assert objectdet._construir_default(allow_download=False) is None
