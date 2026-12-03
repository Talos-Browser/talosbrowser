"""Primer uso de Talos: URL mala, receta con errata, Ctrl+C y ``python -m talos`` dan errores claros.
Sin Chromium: los dobles de ``tests/test_cobertura_reader.py``."""
import json
import subprocess
import sys
import warnings
from types import SimpleNamespace

import pytest

from talos import reader as RD
from talos.cli import main
from talos.recipe import Recipe, RecipeError, RecipeWarning
from tests.test_cobertura_reader import _Page, _nav, _T


# ==== read(): URLs que no se pueden navegar ======================================================================
@pytest.mark.parametrize("url,frase", [
    ("http://", "sin servidor"),
    ("https:///ruta", "sin servidor"),
    ("ftp://servidor/x", "esquema no soportado"),
    ("ws://servidor/", "esquema no soportado"),
])
def test_read_url_no_navegable_se_rechaza_sin_lanzar_navegador(monkeypatch, tmp_path, url, frase):
    monkeypatch.setattr(RD, "_read_browser", lambda *a, **k: pytest.fail("no debe abrir un navegador"))
    monkeypatch.setattr(RD, "_read_http", lambda *a, **k: pytest.fail("no debe pedir por HTTP"))
    r = RD.read(_T(tmp_path), url)
    assert r.ok is False and frase in r.error and "Page.goto" not in r.error


@pytest.mark.parametrize("url", ["https://ejemplo.com/", "http://127.0.0.1:8000/x", "http://[::1]:8000/", "file:///tmp/a.html",
                                 "data:text/html,hola", "about:blank"])
def test_url_valida_pasa(url):
    assert RD._url_invalida(url) is None


@pytest.mark.parametrize("crudo,esperado", [
    ("Page.goto: net::ERR_NAME_NOT_RESOLVED at http://x.invalid/\nCall log:\n  - navigating to ...", "DNS"),
    ("Page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:2/\nCall log:\n  - x", "rechazó la conexión"),
    ("Page.goto: net::ERR_TOO_MANY_REDIRECTS at http://h/loop\nCall log:\n  - x", "redirecciones"),
    ("Page.goto: net::ERR_CERT_DATE_INVALID at https://h/\nCall log:\n  - x", "certificado"),
    ("Page.goto: Timeout 30000ms exceeded.\nCall log:\n  - navigating", "30 s"),
    ("Page.goto: Protocol error (Page.navigate): Cannot navigate to invalid URL\nCall log:\n", "URL inválida"),
    ("BrowserType.launch: Executable doesn't exist at /x/chrome\n+----+\n| Looks like Playwright was just installed |",
     "playwright install chromium"),
    ("Connection closed while reading from the driver", "libatomic1"),
])
def test_error_de_navegacion_en_una_linea_y_en_espanol(crudo, esperado):
    msg = RD._error_navegacion(RuntimeError(crudo))
    assert esperado in msg and "Call log" not in msg and "\n" not in msg
    if "net::" in crudo:
        assert "net::ERR_" in msg          # el código de Chromium se conserva para buscarlo


def test_read_con_timeout_lo_pasa_al_goto_del_navegador(monkeypatch, tmp_path):
    pedidos = []

    class _P(_Page):
        def goto(self, url, **kw):
            pedidos.append(kw)
            return super().goto(url)

    _nav(tmp_path, _P(), monkeypatch, timeout=7)
    _nav(tmp_path, _P(), monkeypatch)
    assert pedidos == [{"timeout": 7000}, {}]      # sin timeout, como siempre (el plazo de la página)


def test_read_error_del_navegador_sale_limpio(monkeypatch, tmp_path):
    def _boom(*a, **k):
        raise RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED at http://x.invalid/\nCall log:\n  - navigating")

    monkeypatch.setattr(RD, "_read_browser", _boom)
    r = RD.read(_T(tmp_path), "http://x.invalid/", prefer_http=False)
    assert r.ok is False and "DNS" in r.error and "Call log" not in r.error


# ==== recetas con errata =========================================================================================
def test_receta_con_clave_de_primer_nivel_mal_escrita_avisa_y_sugiere():
    with pytest.warns(RecipeWarning, match="stepz.*steps"):
        r = Recipe.from_dict({"name": "x", "stepz": []})
    assert r.steps == []                           # se ignora, como antes


def test_receta_sin_erratas_ni_comentarios_no_avisa():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        Recipe.from_dict({"name": "x", "version": 1, "_comentario": "hola", "$schema": "s", "steps": []})
        Recipe.from_dict(Recipe("y", start_url="http://127.0.0.1/").to_dict())


def test_receta_que_no_es_un_objeto_da_error_claro():
    with pytest.raises(RecipeError, match="objeto JSON"):
        Recipe.from_dict([])


# ==== CLI: errores en una línea, Ctrl+C y --version =================================================================
def _correr(argv, capsys):
    with pytest.raises(SystemExit) as e:
        main(argv)
    cap = capsys.readouterr()
    return e.value.code, cap.err


@pytest.mark.parametrize("contenido,frase", [
    ('{"name": "x", "steps": [{"action": "gotoo"}]}', "gotoo"),
    ("{no es json", "no es JSON"),
    ("[]", "objeto JSON"),
])
def test_cli_run_receta_mala_no_imprime_traceback(tmp_path, capsys, contenido, frase):
    f = tmp_path / "r.json"
    f.write_text(contenido, encoding="utf-8")
    codigo, err = _correr(["run", str(f)], capsys)
    assert codigo == 1 and frase in err and "Traceback" not in err and "TALOS_DEBUG" in err


def test_cli_run_receta_inexistente(tmp_path, capsys):
    codigo, err = _correr(["run", str(tmp_path / "no_esta.json")], capsys)
    assert codigo == 1 and "no existe" in err and "no_esta.json" in err and "Traceback" not in err


def test_cli_import_profile_con_un_zip_roto(tmp_path, capsys):
    z = tmp_path / "malo.zip"
    z.write_text("no es un zip", encoding="utf-8")
    codigo, err = _correr(["import-profile", "cuenta1", str(z), "--storage-dir", str(tmp_path / "s")], capsys)
    assert codigo == 1 and "Traceback" not in err


def test_cli_talos_debug_deja_pasar_el_traceback(tmp_path, monkeypatch):
    monkeypatch.setenv("TALOS_DEBUG", "1")
    with pytest.raises(RecipeError):
        main(["run", _receta_mala(tmp_path)])


def _receta_mala(tmp_path):
    f = tmp_path / "m.json"
    f.write_text("{no", encoding="utf-8")
    return str(f)


def test_cli_ctrl_c_sale_con_130_y_una_linea(monkeypatch, capsys):
    from talos import cli

    def _interrumpe(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_parser", lambda: SimpleNamespace(
        parse_args=lambda argv: SimpleNamespace(func=_interrumpe)))
    codigo, err = _correr([], capsys)
    assert codigo == 130 and "Ctrl+C" in err and "Traceback" not in err


def test_python_m_talos_y_version():
    import talos
    for argv in (["-m", "talos", "--version"], ["-m", "talos.cli", "--version"]):
        p = subprocess.run([sys.executable, *argv], capture_output=True, text=True, timeout=60)
        assert p.returncode == 0 and talos.__version__ in p.stdout, (p.stdout, p.stderr)


def test_read_con_timeout_menor_a_un_milisegundo_no_quita_el_plazo(monkeypatch, tmp_path):
    pedidos = []

    class _P(_Page):
        def goto(self, url, **kw):
            pedidos.append(kw)
            return super().goto(url)

    _nav(tmp_path, _P(), monkeypatch, timeout=0.0001)
    assert pedidos == [{"timeout": 1}]             # 0 en Playwright significa «sin plazo»


@pytest.mark.parametrize("malo", [-1, -0.5, float("nan")])
def test_read_rechaza_timeout_negativo_o_nan(malo):
    r = RD.read(SimpleNamespace(), "https://example.test/", timeout=malo)
    assert r.ok is False and "timeout inválido" in r.error


@pytest.mark.parametrize("valor,debe_relanzar", [("0", False), ("", False), ("no", False), ("1", True), ("true", True), ("ON", True)])
def test_cli_talos_debug_solo_con_valores_afirmativos(tmp_path, monkeypatch, capsys, valor, debe_relanzar):
    monkeypatch.setenv("TALOS_DEBUG", valor)
    if debe_relanzar:
        with pytest.raises(RecipeError):
            main(["run", _receta_mala(tmp_path)])
    else:
        with pytest.raises(SystemExit) as e:
            main(["run", _receta_mala(tmp_path)])
        assert e.value.code == 1 and "Traceback" not in capsys.readouterr().err


def test_cli_error_de_navegacion_sin_query_de_la_url(monkeypatch, capsys):
    monkeypatch.delenv("TALOS_DEBUG", raising=False)

    class Boom(Exception):
        pass
    Boom.__module__ = "playwright._impl._errors"

    def falla(args):
        raise Boom('Page.goto: net::ERR_NAME_NOT_RESOLVED at https://ejemplo.invalid/p?token=SECRETO123&a=1')

    monkeypatch.setattr("talos.cli._parser", lambda: type("P", (), {"parse_args": lambda self, a: type("A", (), {"func": staticmethod(falla)})()})())
    with pytest.raises(SystemExit) as e:
        main(["x"])
    err = capsys.readouterr().err
    assert e.value.code == 1 and "SECRETO123" not in err and "[query censurada]" in err
