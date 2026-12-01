"""GET condicional / caché de validadores en la vía HTTP (``talos.httpcache`` + ``make_fetcher(http_cache=...)``).

Cada prueba de red corre con LOS DOS clientes (``curl_cffi`` y ``httpx``) contra un servidor local en 127.0.0.1 con
puerto libre. Cuerpos y cookies inventados.

Riesgos que cubre: una entrada de una cuenta que sirve a otra (la prueba de las dos cuentas), un 304 sin entrada
válida tomado por éxito, una revalidación presentada como captura fresca, guardar lo que no debe (``no-store``,
``Vary: *``, ``Set-Cookie``), el tope de la carpeta, y que apagado todo siga idéntico.
"""
from __future__ import annotations

import hashlib
import os
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from talos import http as H
from talos import httpcache as HC


class _HTTPD(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _Srv:
    """``/p``: página por cuenta (cookie ``acct``), con ETag del contenido y soporte de If-None-Match.
    ``/lm``: solo Last-Modified. ``extra[path] = [(cabecera, valor)]`` añade cabeceras a la respuesta."""

    def __init__(self):
        self.vistas: list = []
        self.bytes_cuerpo = 0
        self.version = {"": 1}
        self.extra: dict = {}
        self.lm = "Wed, 21 Oct 2026 07:28:00 GMT"
        srv = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                cab = {k.lower(): v for k, v in self.headers.items()}
                srv.vistas.append((self.path, cab))
                cuenta = ""
                for par in cab.get("cookie", "").split(";"):
                    if par.strip().startswith("acct="):
                        cuenta = par.strip()[5:]
                if self.path == "/lm":
                    cuerpo = b"<html><body>pagina lm</body></html>"
                    etag = None
                    if cab.get("if-modified-since") == srv.lm:
                        return self._resp(304, b"", [("Last-Modified", srv.lm)])
                    cab_r = [("Last-Modified", srv.lm)]
                elif self.path == "/redir":
                    return self._resp(302, b"", [("Location", "/p")])
                else:
                    cuerpo = (f"<html><body>pagina de {cuenta or 'anon'} v{srv.version.get(cuenta, 1)}"
                              f"</body></html>").encode()
                    cuerpo = cuerpo.replace(b"</body>", b"<p>" + b"texto de relleno para el lector. " * 40 + b"</p></body>")
                    etag = '"' + hashlib.md5(cuerpo).hexdigest()[:10] + '"'
                    if cab.get("if-none-match") == etag:
                        return self._resp(304, b"", [("ETag", etag)])
                    cab_r = [("ETag", etag)]
                cab_r += srv.extra.get(self.path.split("?")[0], [])
                srv.bytes_cuerpo += len(cuerpo)
                self._resp(200, cuerpo, cab_r)

            def _resp(self, status, cuerpo, cabs):
                self.send_response(status)
                for k, v in cabs:
                    self.send_header(k, v)
                if status != 304:
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(cuerpo)))
                self.end_headers()
                self.wfile.write(cuerpo)

        self.httpd = _HTTPD(("127.0.0.1", 0), _H)
        self.port = self.httpd.server_address[1]
        self.hilo = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.hilo.start()

    def url(self, ruta):
        return f"http://127.0.0.1:{self.port}{ruta}"

    def condicionales(self, ruta):
        return [c for p, c in self.vistas if p == ruta and ("if-none-match" in c or "if-modified-since" in c)]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.hilo.join(timeout=5)


@pytest.fixture
def srv():
    s = _Srv()
    yield s
    s.close()


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    pytest.importorskip(request.param)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    return request.param


def _fetcher(tmp_path, cookies=None, **kw):
    r = H.make_fetcher(cookies=cookies, http_cache=tmp_path / "hc", **kw)
    assert r is not None
    return r[1]


# ---- camino feliz ----------------------------------------------------------------------------------------------
def test_304_reusa_el_cuerpo_y_marca_revalidacion(cliente, srv, tmp_path):
    get = _fetcher(tmp_path)
    r1 = get(srv.url("/p"))
    assert r1.status_code == 200 and not getattr(r1, "revalidated", False)
    bytes1 = srv.bytes_cuerpo
    r2 = get(srv.url("/p"))
    assert srv.bytes_cuerpo == bytes1                      # el segundo no bajó el cuerpo
    assert len(srv.condicionales("/p")) == 1
    assert r2.revalidated is True and r2.network_status == 304
    assert r2.status_code == 200 and r2.content == r1.content and r2.text == r1.text
    assert r2.body_sha256 == hashlib.sha256(r1.content).hexdigest()
    assert r2.headers.get("Content-Type", "").startswith("text/html")
    assert r2.talos.urls == [srv.url("/p")]


def test_solo_last_modified(cliente, srv, tmp_path):
    get = _fetcher(tmp_path)
    r1 = get(srv.url("/lm"))
    r2 = get(srv.url("/lm"))
    assert srv.condicionales("/lm")[0]["if-modified-since"] == srv.lm
    assert r2.revalidated and r2.content == r1.content


def test_el_contenido_nuevo_se_baja_y_reemplaza(cliente, srv, tmp_path):
    get = _fetcher(tmp_path)
    get(srv.url("/p"))
    srv.version[""] = 2
    r2 = get(srv.url("/p"))
    assert not getattr(r2, "revalidated", False) and b"v2" in r2.content
    r3 = get(srv.url("/p"))
    assert r3.revalidated and b"v2" in r3.content


# ---- identidad: la prueba de las dos cuentas -------------------------------------------------------------------
def test_una_cuenta_no_recibe_la_entrada_de_otra(cliente, srv, tmp_path):
    a = _fetcher(tmp_path, cookies={"acct": "A"})
    b = _fetcher(tmp_path, cookies={"acct": "B"})
    anon = _fetcher(tmp_path)
    ra = a(srv.url("/p"))
    n = len(srv.vistas)
    rb = b(srv.url("/p"))
    assert b"pagina de B" in rb.content and not getattr(rb, "revalidated", False)
    assert len(srv.vistas) == n + 1 and not srv.condicionales("/p")      # B NO mandó validadores de A
    assert b"pagina de A" in ra.content
    ranon = anon(srv.url("/p"))
    assert b"pagina de anon" in ranon.content and not srv.condicionales("/p")
    # cada una sí revalida con la suya
    assert a(srv.url("/p")).content == ra.content
    assert b(srv.url("/p")).content == rb.content
    assert len(srv.condicionales("/p")) == 2


def test_solo_last_modified_dos_cuentas_no_se_cruzan(cliente, srv, tmp_path):
    a = _fetcher(tmp_path, cookies={"acct": "A"})
    b = _fetcher(tmp_path, cookies={"acct": "B"})
    a(srv.url("/lm"))
    b(srv.url("/lm"))
    assert not srv.condicionales("/lm")                    # el If-Modified-Since de A no viaja en la petición de B


def test_clave_distinta_por_identidad_y_por_url():
    k1 = HC.clave_de("http://x/", HC.huella_identidad("acct=A"), "ua", "en")
    k2 = HC.clave_de("http://x/", HC.huella_identidad("acct=B"), "ua", "en")
    k3 = HC.clave_de("http://x/", HC.huella_identidad(None), "ua", "en")
    k4 = HC.clave_de("http://x/2", HC.huella_identidad("acct=A"), "ua", "en")
    assert len({k1, k2, k3, k4}) == 4


def test_vary_distinto_no_manda_validadores(cliente, srv, tmp_path):
    srv.extra["/p"] = [("Vary", "Accept-Language")]
    get = _fetcher(tmp_path)
    get(srv.url("/p"), "es-CO")
    get(srv.url("/p"), "en-US")                            # otra variante: sin validadores
    assert not srv.condicionales("/p")
    assert get(srv.url("/p"), "en-US").revalidated


# ---- lo que no se guarda ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("cabeceras", [
    [("Cache-Control", "no-store")], [("Vary", "*")], [("Set-Cookie", "s=1")],
    [("Cache-Control", "private, No-Store")],
])
def test_no_se_guarda(cliente, srv, tmp_path, cabeceras):
    srv.extra["/p"] = cabeceras
    get = _fetcher(tmp_path)
    get(srv.url("/p"))
    r2 = get(srv.url("/p"))
    assert not srv.condicionales("/p") and not getattr(r2, "revalidated", False)
    assert not list((tmp_path / "hc").glob("*.meta")) if (tmp_path / "hc").exists() else True


def test_no_se_guarda_una_redireccion(cliente, srv, tmp_path):
    get = _fetcher(tmp_path)
    get(srv.url("/redir"))
    r2 = get(srv.url("/redir"))
    assert not srv.condicionales("/p") and not getattr(r2, "revalidated", False)


# ---- RN-02: un 304 sin entrada válida no es éxito --------------------------------------------------------------
@pytest.mark.parametrize("dano", ["borrar_cuerpo", "alterar_cuerpo"])
def test_304_con_entrada_danada_repite_el_get_limpio(cliente, srv, tmp_path, dano):
    get = _fetcher(tmp_path)
    r1 = get(srv.url("/p"))
    cuerpo = next((tmp_path / "hc").glob("*.body"))
    if dano == "borrar_cuerpo":
        cuerpo.unlink()
    else:
        cuerpo.write_bytes(b"basura")
    n = len(srv.vistas)
    r2 = get(srv.url("/p"))
    assert len(srv.vistas) == n + 2                        # el condicional (304) y el GET limpio
    assert not srv.condicionales("/p")[1:]                 # el segundo NO lleva validadores
    assert not getattr(r2, "revalidated", False) and r2.status_code == 200 and r2.content == r1.content
    assert get(srv.url("/p")).revalidated                  # y la entrada quedó repuesta


def test_meta_de_otra_clave_se_rechaza(tmp_path):
    c = HC.HttpCache(tmp_path / "hc")
    assert c.guardar("a" * 64, url="u", cuerpo=b"x", headers={}, etag='"1"', last_modified=None, vary={})
    (tmp_path / "hc" / ("b" * 64 + ".meta")).write_bytes((tmp_path / "hc" / ("a" * 64 + ".meta")).read_bytes())
    assert c.buscar("b" * 64) is None and c.buscar("a" * 64) is not None


# ---- tope y permisos -------------------------------------------------------------------------------------------
def test_tope_por_entrada_y_lru_por_bytes(tmp_path):
    sonda = HC.HttpCache(tmp_path / "sonda")
    sonda.guardar("f" * 64, url="u", cuerpo=b"A" * 1000, headers={}, etag='"0"', last_modified=None, vary={})
    una = sum(p.stat().st_size for p in (tmp_path / "sonda").iterdir())      # lo que pesa UNA entrada sellada
    c = HC.HttpCache(tmp_path / "hc", max_bytes=int(una * 2.5), max_entry_bytes=1200)
    assert not c.guardar("e" * 64, url="u", cuerpo=b"z" * 1300, headers={}, etag='"1"', last_modified=None, vary={})
    ks = [f"{i:064d}" for i in range(4)]
    for i, k in enumerate(ks):
        assert c.guardar(k, url="u", cuerpo=bytes([65 + i]) * 1000, headers={}, etag=f'"{i}"', last_modified=None,
                         vary={})
        os.utime(tmp_path / "hc" / f"{k}.meta", (1000 + i, 1000 + i))
        if i == 1:                                         # se usa la 0: no debe ser la primera en salir
            os.utime(tmp_path / "hc" / f"{ks[0]}.meta", (5000, 5000))
    total = sum(p.stat().st_size for p in (tmp_path / "hc").iterdir())
    assert total <= una * 2.5
    assert c.buscar(ks[0]) is not None and c.buscar(ks[3]) is not None
    assert c.buscar(ks[1]) is None and c.buscar(ks[2]) is None          # sale lo menos reciente


@pytest.mark.skipif(os.name == "nt", reason="0600 solo se verifica en POSIX; en Windows va sellado con DPAPI")
def test_permisos_0600(tmp_path):
    c = HC.HttpCache(tmp_path / "hc")
    c.guardar("c" * 64, url="u", cuerpo=b"secreto", headers={}, etag='"1"', last_modified=None, vary={})
    for p in (tmp_path / "hc").iterdir():
        assert (p.stat().st_mode & 0o777) == 0o600


def test_el_cuerpo_no_queda_en_claro_ni_la_url(tmp_path):
    c = HC.HttpCache(tmp_path / "hc")
    c.guardar("d" * 64, url="http://ejemplo.invalid/privado", cuerpo=b"CUERPO-PRIVADO-123", headers={},
              etag='"1"', last_modified=None, vary={})
    crudo = b"".join(p.read_bytes() + p.name.encode() for p in (tmp_path / "hc").iterdir())
    if os.name == "nt":                                   # DPAPI: sellado
        assert b"CUERPO-PRIVADO-123" not in crudo and b"ejemplo.invalid" not in crudo
    assert b"privado" not in b"".join(p.name.encode() for p in (tmp_path / "hc").iterdir())


# ---- apagado = idéntico ----------------------------------------------------------------------------------------
def test_apagado_no_cambia_nada(cliente, srv, tmp_path):
    r = H.make_fetcher()
    get = r[1]
    get(srv.url("/p"))
    r2 = get(srv.url("/p"))
    assert not srv.condicionales("/p") and not hasattr(r2, "revalidated")
    assert not (tmp_path / "hc").exists()
    assert HC.resolver_carpeta(None) is None and HC.resolver_carpeta(False) is None


def test_resolver_carpeta(tmp_path):
    assert HC.resolver_carpeta(True, tmp_path) == tmp_path / "http_cache"
    assert HC.resolver_carpeta(str(tmp_path / "x")) == tmp_path / "x"
    with pytest.raises(ValueError):
        HC.resolver_carpeta(True)


# ---- integración: fast-path y read() ---------------------------------------------------------------------------
def test_fastpath_marca_la_revalidacion(cliente, srv, tmp_path):
    from talos.fastpath import http_extract
    from talos.recipe import Field, Recipe
    rec = Recipe(name="r", start_url=srv.url("/p"), fields=[Field(name="t", selector="body")])
    a = http_extract(rec, "", None, http_cache=tmp_path / "hc")
    b = http_extract(rec, "", None, http_cache=tmp_path / "hc")
    assert a is not None and a.ok and not a.revalidated
    assert b.ok and b.revalidated and b.body_sha256 == hashlib.sha256(a.body).hexdigest() and b.body == a.body
    sin = http_extract(rec, "", None)
    assert sin.ok and not sin.revalidated and sin.body_sha256 is None


def test_read_http_marca_revalidacion(cliente, srv, tmp_path):
    from talos.config import Config
    from talos.reader import _read_http
    cfg = Config(http_cache=str(tmp_path / "hc"), evidence_dir=tmp_path / "ev")
    talos = SimpleNamespace(config=cfg, _govern=lambda u: None)
    kw = dict(main_content=False, include_links=False, include_images=False, include_tags=None, exclude_tags=None,
              evidence=True, max_chars=None, timeout=10.0)
    r1 = _read_http(talos, srv.url("/p"), None, ("markdown",), **kw)
    r2 = _read_http(talos, srv.url("/p"), None, ("markdown",), **kw)
    assert r1 is not None and r2 is not None
    assert not r1.meta.get("revalidated")
    assert r2.meta["revalidated"] is True and r2.metadata["body_sha256"]
    assert r2.evidence is not None and r2.evidence.sha256 == r1.evidence.sha256


# ---- por dónde sale: cliente y proxy (sin la contraseña) -------------------------------------------------------
def test_via_de_separa_cliente_y_proxy_sin_la_contrasena():
    us = "http://user-country-us:clave-de-prueba@proxy.local:8080"
    v = HC.via_de("curl_cffi", us)
    assert "clave-de-prueba" not in v and "user-country-us@proxy.local:8080" in v
    assert v == HC.via_de("curl_cffi", "http://user-country-us:otra-clave@proxy.local:8080")
    otras = {HC.via_de("curl_cffi", "http://user-country-de:clave-de-prueba@proxy.local:8080"),
             HC.via_de("httpx", us), HC.via_de("curl_cffi", None), HC.via_de("curl_cffi", "http://proxy.local:8081")}
    assert len(otras | {v}) == 5
    assert HC.clave_de("http://x/", "anon", "ua", "en", v) != HC.clave_de("http://x/", "anon", "ua", "en")


def test_otro_cliente_no_reusa_la_entrada(srv, tmp_path, monkeypatch):
    pytest.importorskip("curl_cffi")
    pytest.importorskip("httpx")
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "curl_cffi")
    _fetcher(tmp_path)(srv.url("/p"))
    monkeypatch.setenv("TALOS_HTTP_CLIENT", "httpx")      # otro Accept y otra UA real: otra variante
    get = _fetcher(tmp_path)
    get(srv.url("/p"))
    assert not srv.condicionales("/p")
    assert get(srv.url("/p")).revalidated                 # el mismo cliente sí revalida con la suya


# ---- un 200 que ya no se deja guardar se lleva la entrada vieja ------------------------------------------------
@pytest.mark.parametrize("cabeceras", [[("Cache-Control", "no-store")], [("Set-Cookie", "s=1")]])
def test_un_200_que_ya_no_se_puede_guardar_borra_la_entrada(cliente, srv, tmp_path, cabeceras):
    get = _fetcher(tmp_path)
    get(srv.url("/p"))
    srv.version[""] = 2                                   # contenido nuevo (otro ETag): responde 200…
    srv.extra["/p"] = cabeceras                           # …y ya no deja guardarlo
    r2 = get(srv.url("/p"))
    assert b"v2" in r2.content and not getattr(r2, "revalidated", False)
    assert not list((tmp_path / "hc").glob("*.meta")) and not list((tmp_path / "hc").glob("*.body"))
    n = len(srv.condicionales("/p"))
    get(srv.url("/p"))
    assert len(srv.condicionales("/p")) == n              # sin entrada no hay validador que mandar


# ---- la procedencia sella la revalidación (nunca como captura fresca) ------------------------------------------
def test_read_sella_la_revalidacion_en_la_procedencia(cliente, srv, tmp_path):
    import json
    from talos import Talos
    from talos.config import Config
    led = tmp_path / "prov.jsonl"
    t = Talos(config=Config(storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev", min_delay_ms=0,
                            max_delay_ms=0, http_cache=str(tmp_path / "hc"), provenance_ledger=led))
    r1 = t.read(srv.url("/p"), evidence=True)
    r2 = t.read(srv.url("/p"), evidence=True)
    assert r1.ok and r2.ok and r2.metadata.get("revalidated") is True
    filas = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(filas) == 2
    assert "revalidated" not in json.dumps(filas[0])
    assert filas[1]["meta"]["revalidated"] is True and filas[1]["meta"]["body_sha256"] == r2.metadata["body_sha256"]


def test_runner_sella_la_revalidacion_en_la_procedencia(tmp_path):
    import json
    from _fakes import FakeTalos
    from talos.config import Config
    from talos.recipe import Recipe
    from talos.runner import RecipeRunner
    led = tmp_path / "prov.jsonl"
    t = FakeTalos()
    t.capture_evidence = True
    t.config = Config(storage_dir=tmp_path, evidence_dir=tmp_path / "ev", provenance_ledger=led)
    rr = RecipeRunner(t)
    rec = Recipe("r", start_url="https://p/x")
    fresca = SimpleNamespace(body=b"<html>1</html>", url="https://p/x")
    reval = SimpleNamespace(body=b"<html>1</html>", url="https://p/x", revalidated=True,
                            body_sha256=hashlib.sha256(b"<html>1</html>").hexdigest())
    assert rr._http_evidence(rec, "q", fresca, "fastpath", ".html") is not None
    assert rr._http_evidence(rec, "q", reval, "fastpath", ".html") is not None
    filas = [json.loads(x) for x in led.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert "revalidated" not in filas[0]["meta"]
    assert filas[1]["meta"]["revalidated"] is True and filas[1]["meta"]["body_sha256"] == reval.body_sha256


def _hijo_a_medias(*args):
    """Lanza ``tests/_huerfano_child.py`` y espera su «escrito» (temporal escrito, sin renombrar): devuelve el proceso."""
    import subprocess
    import sys
    from pathlib import Path
    raiz = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=str(raiz) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    p = subprocess.Popen([sys.executable, str(raiz / "tests" / "_huerfano_child.py"), *map(str, args)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(raiz))
    caja = {}
    h = threading.Thread(target=lambda: caja.setdefault("l", p.stdout.readline()))
    h.start()
    h.join(60)
    if caja.get("l", "").strip() != "escrito":
        p.kill()
        raise AssertionError(f"el hijo no llegó a escribir: {caja.get('l')!r} {p.stderr.read()[:500]!r}")
    return p


def test_part_huerfano_de_un_proceso_muerto_a_mitad_se_borra_al_guardar(tmp_path):
    # Un proceso muere entre escribir el temporal y renombrarlo: el .tmp_*.part quedaba para siempre (el recorte solo
    # miraba .meta/.body: ni lo borraba ni lo contaba en el tope). Ahora, pasados 10 min, el siguiente guardado lo
    # borra; uno reciente no se toca (puede ser la escritura en curso de otro proceso).
    carpeta = tmp_path / "hc"
    p = _hijo_a_medias("httpcache", carpeta)
    p.kill()
    p.wait(30)
    partes = list(carpeta.glob(".tmp_*.part"))
    assert len(partes) == 1 and partes[0].stat().st_size == 50_000        # el huérfano que deja el proceso muerto
    viejo = partes[0].stat().st_mtime - 3600
    os.utime(partes[0], (viejo, viejo))
    reciente = carpeta / ".tmp_otro.part"
    reciente.write_bytes(b"z" * 10)
    c = HC.HttpCache(carpeta)
    assert c.guardar("b" * 64, url="http://127.0.0.1/y", cuerpo=b"ok", headers={}, etag='"e"',
                     last_modified=None, vary={}, sellar=False)
    assert not partes[0].exists() and reciente.exists()
    assert c.cuerpo("b" * 64, c.buscar("b" * 64)) == b"ok"
