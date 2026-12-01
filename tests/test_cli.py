"""Auditoría de la CLI: ``talos survey`` no sale con 0 (ni escribe un manual vacío) cuando no pudo recorrer
ninguna página (inicio caído, no HTML, robots). Un recorrido con páginas sigue igual."""
import os
import stat

import pytest

from talos import cli
from talos.survey import SiteManual


def _falso(manual):
    return lambda url, **kw: manual


def test_survey_sin_ninguna_pagina_sale_con_1_y_no_escribe_el_manual(monkeypatch, capsys, tmp_path):
    m = SiteManual(origin="http://127.0.0.1:1", start_url="/", skipped=[{"url": "/", "motivo": "error de navegación"}])
    monkeypatch.setattr("talos.survey.survey", _falso(m))
    dest = tmp_path / "manual.json"
    with pytest.raises(SystemExit) as e:
        cli.main(["survey", "http://127.0.0.1:1/", "--out", str(dest)])
    assert e.value.code == 1 and not dest.exists()           # antes: código 0 y un manual vacío en disco
    assert "error de navegación" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        cli.main(["survey", "http://127.0.0.1:1/"])
    assert e.value.code == 1


def test_survey_con_paginas_sale_bien(monkeypatch, tmp_path):
    from talos.survey import PageInfo
    import dataclasses
    campos = {f.name: (f.default if f.default is not dataclasses.MISSING else "") for f in dataclasses.fields(PageInfo)
              if f.default_factory is dataclasses.MISSING}
    pagina = PageInfo(**{k: v for k, v in campos.items() if v is not dataclasses.MISSING})
    m = SiteManual(origin="http://x", start_url="/", pages=[pagina], skipped=[{"url": "/b", "motivo": "robots.txt"}])
    monkeypatch.setattr("talos.survey.survey", _falso(m))
    dest = tmp_path / "manual.json"
    cli.main(["survey", "http://x/", "--out", str(dest)])    # sin SystemExit
    assert len(SiteManual.load(dest).pages) == 1


@pytest.mark.skipif(os.name == "nt", reason="modo de archivo y enlaces simbólicos POSIX")
def test_provenance_key_nace_0600(tmp_path, monkeypatch):
    """La privada no pasa por un instante legible por otros (antes nacía con el umask, 0644, y luego chmod)."""
    pytest.importorskip("cryptography")
    import talos._permisos as lic
    monkeypatch.setattr(lic, "_restringir_a_usuario", lambda p: None)   # sin el chmod de después: cómo NACE
    viejo = os.umask(0o022)
    try:
        k = tmp_path / "k.pem"
        cli.main(["provenance-key", "--out", str(k)])
        assert stat.S_IMODE(k.stat().st_mode) == 0o600 and k.stat().st_size > 0
    finally:
        os.umask(viejo)


@pytest.mark.skipif(os.name == "nt", reason="enlaces simbólicos POSIX")
def test_provenance_key_no_escribe_a_traves_de_un_enlace_colgante(tmp_path):
    pytest.importorskip("cryptography")
    destino = tmp_path / "ajeno" / "robada.pem"
    destino.parent.mkdir()
    enlace = tmp_path / "enlace.pem"
    enlace.symlink_to(destino)                        # colgante: exists() da False
    with pytest.raises(SystemExit):
        cli.main(["provenance-key", "--out", str(enlace)])
    assert not destino.exists()                       # antes: la privada quedaba en el destino del enlace


def test_provenance_key_no_pisa_una_existente(tmp_path):
    pytest.importorskip("cryptography")
    k = tmp_path / "k.pem"
    k.write_bytes(b"vieja")
    with pytest.raises(SystemExit):
        cli.main(["provenance-key", "--out", str(k)])
    assert k.read_bytes() == b"vieja"
