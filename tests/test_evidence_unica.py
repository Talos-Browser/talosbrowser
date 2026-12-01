"""Evidencia del navegador (:func:`talos.evidence.capture`): dos capturas con la misma etiqueta en el MISMO segundo
(el sello del nombre tiene resolución de segundos) no se pisan. Antes la segunda sobrescribía el HTML y la captura
de la primera: su ``sha256`` (y el que quedó sellado en la cadena) ya no correspondía a ningún archivo."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from talos import evidence as ev_mod


class _Pagina:
    def __init__(self, html: str, png: bytes, url: str = "http://127.0.0.1:1/x"):
        self.html, self.png, self.url = html, png, url

    def screenshot(self, path: str, full_page: bool = True) -> None:
        Path(path).write_bytes(self.png)

    def content(self) -> str:
        return self.html


class _RelojQuieto:
    """``datetime`` con ``now`` fijo: las dos capturas caen en el mismo segundo sin depender de la velocidad."""
    from datetime import datetime as _dt, timezone as _tz
    _t = _dt(2026, 10, 21, 3, 4, 5, 123456, tzinfo=_tz.utc)

    @classmethod
    def now(cls, tz=None):
        return cls._t


def test_dos_capturas_en_el_mismo_segundo_no_se_pisan(tmp_path, monkeypatch):
    monkeypatch.setattr(ev_mod, "datetime", _RelojQuieto)
    a = ev_mod.capture(_Pagina("<html>primera</html>", b"png-a"), tmp_path, "read")
    b = ev_mod.capture(_Pagina("<html>segunda</html>", b"png-b"), tmp_path, "read")
    assert a.html_path != b.html_path and a.screenshot_path != b.screenshot_path
    for e, png in ((a, b"png-a"), (b, b"png-b")):
        assert hashlib.sha256(Path(e.html_path).read_bytes()).hexdigest() == e.sha256   # el hash es el del archivo
        assert Path(e.screenshot_path).read_bytes() == png
    assert a.html_path.name == "read_20261021T030405Z.html"      # sin choque: el mismo nombre que antes


def test_si_falla_el_contenido_no_queda_un_html_vacio(tmp_path, monkeypatch):
    monkeypatch.setattr(ev_mod, "datetime", _RelojQuieto)

    class _Rota(_Pagina):
        def content(self) -> str:
            raise RuntimeError("página cerrada")

    with pytest.raises(RuntimeError):
        ev_mod.capture(_Rota("", b"x"), tmp_path, "read")
    assert not list(tmp_path.glob("*.html"))


def test_http_capture_en_el_mismo_segundo_no_se_pisa(tmp_path, monkeypatch):
    from talos import http as H
    monkeypatch.setattr(H, "datetime", _RelojQuieto)
    a = H.http_capture(b"primera", tmp_path, "get", suffix=".json")
    b = H.http_capture(b"segunda", tmp_path, "get", suffix=".json")
    assert a.html_path != b.html_path
    for e, data in ((a, b"primera"), (b, b"segunda")):
        assert e.html_path.read_bytes() == data and e.sha256 == hashlib.sha256(data).hexdigest()
