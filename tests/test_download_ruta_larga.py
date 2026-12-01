"""Si la ruta de destino no cabe, ``download`` acorta el nombre (conserva la extensión) o, como último recurso, no
pierde lo bajado y da ``reason='path_too_long'``. El límite se simula (portátil) y, en Windows, se prueba el real."""
from __future__ import annotations

import errno
import http.server
import os
import threading
from pathlib import Path

import pytest

from talos import download as D
from talos.download import download

PDF = b"%PDF-1.4\n" + b"contenido sintetico\n" * 50 + b"%%EOF\n"


@pytest.fixture
def base(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            nombre = self.path.strip("/")
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'attachment; filename="{nombre}"')
            self.send_header("Content-Length", str(len(PDF)))
            self.end_headers()
            self.wfile.write(PDF)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _limitar(monkeypatch, maximo):
    """Hace que link/replace fallen como un SO con nombres de a lo más ``maximo`` caracteres."""
    link, replace = os.link, os.replace

    def _revisa(dst):
        if len(Path(dst).name) > maximo:
            raise OSError(errno.ENAMETOOLONG, "File name too long")

    monkeypatch.setattr(D.os, "link", lambda a, b, **k: (_revisa(b), link(a, b, **k))[1])
    monkeypatch.setattr(D.os, "replace", lambda a, b, **k: (_revisa(b), replace(a, b, **k))[1])


def _tmp(carpeta):
    t = Path(carpeta) / ".talos-dl-xx.part"
    t.write_bytes(PDF)
    return t


def test_nombre_largo_se_acorta_y_conserva_extension(tmp_path, monkeypatch):
    _limitar(monkeypatch, 60)
    final = D._publicar(_tmp(tmp_path), tmp_path, "n" * 120 + ".pdf", False)
    assert final.suffix == ".pdf" and final.read_bytes() == PDF


def test_colision_conserva_sufijo_y_extension(tmp_path, monkeypatch):
    _limitar(monkeypatch, 60)
    nombre = "n" * 120 + ".pdf"
    a = D._publicar(_tmp(tmp_path), tmp_path, nombre, False)
    b = D._publicar(_tmp(tmp_path), tmp_path, nombre, False)
    assert a != b and b.name.endswith(" (1).pdf") and b.read_bytes() == PDF


def test_ni_corto_cabe_no_pierde_lo_bajado(tmp_path, monkeypatch):
    _limitar(monkeypatch, 2)
    with pytest.raises(D.RutaDemasiadoLarga) as e:
        D._publicar(_tmp(tmp_path), tmp_path, "n" * 20 + ".pdf", False)
    assert e.value.recuperado.read_bytes() == PDF


def test_download_acorta(tmp_path, monkeypatch, base):
    _limitar(monkeypatch, 60)
    r = download(None, base + "/" + "n" * 120 + ".pdf", tmp_path)
    assert r.ok and r.path.suffix == ".pdf" and r.size == len(PDF) and len(r.filename) <= 60
    assert r.suggested_name == "n" * 120 + ".pdf"          # el nombre que eligió, entero, para quien lo necesite


def test_download_path_too_long_devuelve_lo_recuperable(tmp_path, monkeypatch, base):
    _limitar(monkeypatch, 2)
    r = download(None, base + "/" + "n" * 30 + ".pdf", tmp_path)
    assert not r.ok and r.reason == "path_too_long" and r.size == len(PDF) and r.sha256
    assert r.path is not None and r.path.read_bytes() == PDF
    assert r.suggested_name == "n" * 30 + ".pdf"


def test_otro_error_de_so_no_se_confunde(tmp_path, monkeypatch, base):
    def malo(*a, **k):
        raise PermissionError(errno.EACCES, "denegado")
    monkeypatch.setattr(D.os, "link", malo)
    monkeypatch.setattr(D.os, "replace", malo)
    r = download(None, base + "/a.pdf", tmp_path)
    assert not r.ok and r.reason == "error" and r.detail == "PermissionError"


@pytest.mark.skipif(os.name != "nt", reason="el límite de 260 es de Windows")
def test_windows_real_ruta_profunda(tmp_path, base):
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
            if winreg.QueryValueEx(k, "LongPathsEnabled")[0]:
                pytest.skip("rutas largas habilitadas")
    except OSError:
        pass
    dest = tmp_path
    while len(str(dest)) < 200:
        dest = dest / ("d" * 38)
    dest.mkdir(parents=True)
    r = download(None, base + "/" + "n" * 120 + ".pdf", dest)
    assert r.ok and r.path.suffix == ".pdf" and r.size == len(PDF)
    assert len(str(r.path)) < 260


def test_page_download_path_too_long_devuelve_lo_recuperable(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace as NS

    class Pagina:
        @contextmanager
        def expect_download(self, timeout=None):
            info = NS(value=None)
            yield info
            info.value = NS(suggested_filename="n" * 30 + ".pdf", url="http://127.0.0.1/x", failure=lambda: None,
                            save_as=lambda ruta: Path(ruta).write_bytes(PDF), delete=lambda: None)

        def click(self, selector):
            pass

    _limitar(monkeypatch, 2)
    r = D.page_download(Pagina(), "#a", tmp_path, timeout=5)
    assert not r.ok and r.reason == "path_too_long" and r.via == "browser" and r.size == len(PDF) and r.sha256
    assert r.path is not None and r.path.read_bytes() == PDF
