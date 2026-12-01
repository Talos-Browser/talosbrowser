"""Talos.run con una fuente (ruta Source) devuelve ok=False en vez de lanzar si la evidencia del error falla."""
from talos import Config, Talos
from talos.sources.base import Source


class _Cierra(Source):
    name = "cierra"
    start_url = "about:blank"
    requires_captcha = False

    def navigate(self, page, query):
        page.close()                      # la pestaña muere a mitad de la corrida
        raise RuntimeError("la pestana murio")

    def extract(self, page):
        return None


def test_error_con_pagina_cerrada_no_lanza(tmp_path):
    cfg = Config(evidence_dir=tmp_path / "ev", storage_dir=tmp_path / "perfil")
    t = Talos(sources=[_Cierra()], config=cfg)
    res = t.run("cierra", "x")
    assert res.ok is False
    assert "murio" in (res.error or "")
