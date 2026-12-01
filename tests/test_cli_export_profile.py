"""``talos export-profile`` de un perfil inexistente: mensaje legible y código 1, sin traza."""
import pytest

from talos.cli import main


def test_export_profile_inexistente_mensaje_y_codigo_1(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        main(["export-profile", "fantasma", str(tmp_path / "out.zip"), "--storage-dir", str(tmp_path / "perfiles")])
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "fantasma" in err and "perfiles" in err and "Traceback" not in err
    assert not (tmp_path / "out.zip").exists()


def test_export_profile_existente_sigue_funcionando(tmp_path, capsys):
    (tmp_path / "perfiles" / "ana").mkdir(parents=True)
    (tmp_path / "perfiles" / "ana" / "dato.txt").write_text("x")
    main(["export-profile", "ana", str(tmp_path / "out.zip"), "--storage-dir", str(tmp_path / "perfiles")])
    assert (tmp_path / "out.zip").exists() and "exportado" in capsys.readouterr().out


@pytest.mark.parametrize("orden", ["export-profile", "import-profile"])
def test_error_de_clave_de_sellado_sale_con_mensaje_y_codigo_1(tmp_path, capsys, monkeypatch, orden):
    """Con ``seal_profile``, una clave ausente u otra es un error esperable: mensaje y código 1, sin traza."""
    import talos.cli as cli
    from talos.seal import SealKeyError

    def falla(*a, **k):
        raise SealKeyError("archivo sellado con otra clave (aaaa; la actual es bbbb)")
    monkeypatch.setattr(cli, orden.replace("-", "_"), falla)
    with pytest.raises(SystemExit) as e:
        main([orden, "ana", str(tmp_path / "x.zip"), "--storage-dir", str(tmp_path / "perfiles")])
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "otra clave" in err and "ana" in err and "Traceback" not in err
