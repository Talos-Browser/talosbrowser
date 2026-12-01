"""Un archivo descargado nunca se publica con el nombre de los temporales que el barrido de
:mod:`talos.download` borra (``.talos-dl-*.part``).

El nombre lo elige el servidor (``Content-Disposition`` o la URL). Con ``.talos-dl-x.part`` la descarga daba
``ok=True`` y, una hora después, la descarga siguiente a la misma carpeta lo borraba como si fuera un temporal
huérfano: ``res.path`` apuntaba a un archivo que ya no estaba."""
from __future__ import annotations

import hashlib
import http.server
import os
import threading
import time

import pytest

from talos import download as D
from talos.cookiesession import TalosSession
from talos.download import download

PDF = b"%PDF-1.4\n" + b"contenido sintetico\n" * 50 + b"%%EOF\n"


@pytest.fixture(params=["curl_cffi", "httpx"])
def cliente(request, monkeypatch):
    pytest.importorskip(request.param)
    monkeypatch.setenv("TALOS_HTTP_CLIENT", request.param)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    return request.param


@pytest.fixture
def base():
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            nombre = self.path.rsplit("/", 1)[-1]
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            if nombre == "cd":
                self.send_header("Content-Disposition", 'attachment; filename=".talos-dl-informe.part"')
            self.send_header("Content-Length", str(len(PDF)))
            self.end_headers()
            self.wfile.write(PDF)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    hilo = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    hilo.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("ruta", ["/cd", "/.talos-dl-de-la-url.part"])
def test_un_nombre_de_temporal_no_se_publica_tal_cual_ni_lo_borra_el_barrido(cliente, base, tmp_path, ruta):
    dest = tmp_path / "descargas"
    r = download(TalosSession(), base + ruta, dest)
    assert r.ok, (r.reason, r.detail)
    assert not (r.filename.startswith(".talos-dl-") and r.filename.endswith(".part"))
    assert r.path.read_bytes() == PDF and r.sha256 == hashlib.sha256(PDF).hexdigest()
    viejo = time.time() - 2 * 3600                                  # pasó más de la hora del barrido
    os.utime(r.path, (viejo, viejo))
    D._BARRIDOS.clear()
    r2 = download(TalosSession(), base + "/otro.pdf", dest)        # esta descarga barre la carpeta
    assert r2.ok, (r2.reason, r2.detail)
    assert r.path.exists()                                          # sin el arreglo: borrado como temporal huérfano


def test_publicar_renombra_solo_el_patron_del_barrido(tmp_path):
    for nombre, esperado in ((".talos-dl-x.part", "_.talos-dl-x.part"), (".talos-dl-x.pdf", ".talos-dl-x.pdf"),
                             ("talos-dl-x.part", "talos-dl-x.part"), ("informe.part", "informe.part")):
        tmp = tmp_path / f"tmp-{len(list(tmp_path.iterdir()))}"
        tmp.write_bytes(b"x")
        destino = tmp_path / "d"
        destino.mkdir(exist_ok=True)
        assert D._publicar(tmp, destino, nombre, overwrite=False).name == esperado
