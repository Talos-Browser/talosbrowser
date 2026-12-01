"""La caché HTTP ante un ``cookie_header`` que falla, con los dos clientes."""
from __future__ import annotations

import threading

import pytest

from talos.http import make_fetcher


# ---- 5 · caché HTTP: un cookie_header que falla no vuelve anónima la petición de una cuenta --------------------------
class _SesionQueFallaUnaVez:
    """Mezcla para una TalosSession cuyo primer ``cookie_header`` lanza (un fallo transitorio)."""
    fallos = 1

    def cookie_header(self, url, *, explicit=True):
        if self.fallos:
            self.fallos -= 1
            raise RuntimeError("fallo transitorio")
        return super().cookie_header(url, explicit=explicit)


@pytest.fixture
def sitio_con_etag():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            privado = "sid=CUENTA" in (self.headers.get("Cookie") or "")
            cuerpo = b"PRIVADO-DE-LA-CUENTA" if privado else b"PUBLICO"
            etag = '"e-priv"' if privado else '"e-anon"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/p"
    srv.shutdown()
    srv.server_close()


def _en_claro(d, marca: bytes) -> bool:
    return any(marca in p.read_bytes() for p in d.rglob("*") if p.is_file())


@pytest.mark.parametrize("cliente", ["curl_cffi", "httpx"])
def test_cookie_header_que_falla_no_guarda_lo_privado_como_anonimo(sitio_con_etag, tmp_path, monkeypatch, cliente):
    """Antes: el fallo se tragaba, la clave de caché salía ``anon`` y la respuesta CON la cookie (la petición sí la
    llevaba: el segundo ``cookie_header`` funcionó) quedaba guardada como anónima y en claro (sin sellar)."""
    if cliente == "curl_cffi":
        pytest.importorskip("curl_cffi")
    from talos.cookiesession import TalosSession
    monkeypatch.setenv("TALOS_HTTP_CLIENT", cliente)
    cache = tmp_path / "hc"
    _, anon = make_fetcher(http_cache=cache)
    assert anon(sitio_con_etag, "es", 10).content == b"PUBLICO"
    sess = type("S", (_SesionQueFallaUnaVez, TalosSession), {})(
        [{"name": "sid", "value": "CUENTA", "domain": "127.0.0.1", "path": "/"}])
    _, cuenta = make_fetcher(session=sess, http_cache=cache)
    assert cuenta(sitio_con_etag, "es", 10).content == b"PRIVADO-DE-LA-CUENTA"
    assert not _en_claro(cache, b"PRIVADO-DE-LA-CUENTA")
    # Caso bueno: lo anónimo sigue en caché y se revalida como siempre.
    assert anon(sitio_con_etag, "es", 10).content == b"PUBLICO"
