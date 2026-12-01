"""Cobertura de ``talos.cli``: cada subcomando con dobles (sin navegador real ni red)."""
from __future__ import annotations

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from talos import cli
from talos.recipe import Recipe


class _Page:
    def __init__(self):
        self.calls = []

    def goto(self, url):
        self.calls.append(("goto", url))

    def wait_for_load_state(self, st):
        self.calls.append(("wait", st))

    def wait_for_timeout(self, ms):
        self.calls.append(("timeout", ms))


class _Ctx:
    def __init__(self, page, pages=True):
        self.page, self._pages = page, pages

    @property
    def pages(self):
        return [self.page] if self._pages else []

    def new_page(self):
        return self.page

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _browser(page, pages=True, registro=None):
    class _B:
        def __init__(self, cfg):
            if registro is not None:
                registro["cfg"] = cfg

        def context(self, ident):
            if registro is not None:
                registro["ident"] = ident
            return _Ctx(page, pages)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    return _B


def test_inspect_imprime_el_json_de_la_pagina(monkeypatch, capsys):
    page = _Page()
    monkeypatch.setattr(cli, "TalosBrowser", _browser(page))
    monkeypatch.setattr(cli, "inspect_page", lambda p: {"forms": [], "titulo": "Ñandú"})
    cli.main(["inspect", "https://e.test/"])
    out = capsys.readouterr().out
    assert '"titulo": "Ñandú"' in out
    assert page.calls == [("goto", "https://e.test/"), ("wait", "networkidle")]


def test_draft_a_stdout_y_a_archivo(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "draft_source", lambda url, name: f"# {url} {name}")
    cli.main(["draft", "https://e.test", "mi"])
    assert capsys.readouterr().out.strip() == "# https://e.test mi"
    destino = tmp_path / "s.py"
    cli.main(["draft", "https://e.test", "mi", "--out", str(destino)])
    assert destino.read_text(encoding="utf-8") == "# https://e.test mi"
    assert "Borrador escrito en" in capsys.readouterr().out


def test_sources_lista_las_incluidas(monkeypatch, capsys):
    import talos.sources as srcs
    monkeypatch.setattr(srcs, "BUILTIN_SOURCES", [SimpleNamespace(name="uno"), SimpleNamespace(name="dos")])
    cli.main(["sources"])
    out = capsys.readouterr().out
    assert "  - uno" in out and "  - dos" in out and "Fuentes incluidas" in out


def test_storage_kw():
    assert cli._storage_kw(SimpleNamespace(storage_dir="x")) == {"storage_dir": Path("x")}
    assert cli._storage_kw(SimpleNamespace(storage_dir=None)) == {}
    assert cli._storage_kw(SimpleNamespace()) == {}


def test_login_abre_perfil_visible_y_espera_enter(monkeypatch, capsys, tmp_path):
    page, reg = _Page(), {}
    monkeypatch.setattr(cli, "TalosBrowser", _browser(page, registro=reg))
    monkeypatch.setattr("builtins.input", lambda *a: "")
    cli.main(["login", "cuenta1", "--url", "https://e.test/", "--storage-dir", str(tmp_path)])
    assert reg["ident"] == "cuenta1"
    assert reg["cfg"].headless.name == "VISIBLE" and Path(reg["cfg"].storage_dir) == tmp_path
    assert page.calls == [("goto", "https://e.test/")]
    assert "Perfil 'cuenta1' abierto" in capsys.readouterr().out


def test_login_sin_stdin_y_sin_paginas_abre_una_y_espera_plazo(monkeypatch):
    page = _Page()
    monkeypatch.setattr(cli, "TalosBrowser", _browser(page, pages=False))

    def _eof(*a):
        raise EOFError

    monkeypatch.setattr("builtins.input", _eof)
    cli.main(["login", "c"])
    assert page.calls == [("goto", "https://accounts.google.com"), ("timeout", 120000)]


def test_export_profile_inexistente_sale_con_1_y_mensaje_en_stderr(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["export-profile", "nadie", str(tmp_path / "o.zip"), "--storage-dir", str(tmp_path)])
    assert e.value.code == 1
    assert "No existe el perfil 'nadie'" in capsys.readouterr().err


def test_export_import_profile_ida_y_vuelta(tmp_path, capsys):
    base = tmp_path / "perfiles"
    (base / "p1").mkdir(parents=True)
    (base / "p1" / "dato.txt").write_text("hola", encoding="utf-8")
    zp = tmp_path / "p1.zip"
    cli.main(["export-profile", "p1", str(zp), "--storage-dir", str(base)])
    assert zp.exists() and "exportado" in capsys.readouterr().out
    destino = tmp_path / "otro"
    cli.main(["import-profile", "p1", str(zp), "--storage-dir", str(destino)])
    assert "importado" in capsys.readouterr().out
    hallados = [p for p in destino.rglob("dato.txt")]
    assert len(hallados) == 1 and hallados[0].read_text(encoding="utf-8") == "hola"


def test_record_imprime_o_guarda_la_receta(monkeypatch, capsys, tmp_path):
    import importlib
    mod = importlib.import_module("talos.record")
    monkeypatch.setattr(mod, "record", lambda url, name: Recipe(name, start_url=url))
    cli.main(["record", "https://e.test/", "r1"])
    assert '"r1"' in capsys.readouterr().out
    destino = tmp_path / "r.json"
    cli.main(["record", "https://e.test/", "r1", "--out", str(destino)])
    assert Recipe.from_json(destino.read_text(encoding="utf-8")).name == "r1"
    assert "Receta grabada en" in capsys.readouterr().out


def test_model_from_env_sin_clave_aborta_sin_construir(monkeypatch):
    for v in ("TALOS_API_KEY", "FIREWORKS_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    with pytest.raises(SystemExit) as e:
        cli._model_from_env()
    assert "API key" in str(e.value)


def test_model_from_env_usa_las_variables_y_sin_filtrar_la_clave(monkeypatch):
    pytest.importorskip("openai")
    monkeypatch.setenv("TALOS_MODEL", "m-x")
    monkeypatch.setenv("TALOS_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("TALOS_API_KEY", "clave-sintetica-123")
    m = cli._model_from_env()
    assert "clave-sintetica-123" not in repr(m)
    assert getattr(m, "model", "m-x") == "m-x"


def test_model_from_env_razonamiento_apagado_salvo_que_se_pida(monkeypatch):
    pytest.importorskip("openai")
    monkeypatch.setenv("TALOS_API_KEY", "clave-sintetica-123")
    monkeypatch.delenv("TALOS_REASONING_EFFORT", raising=False)
    assert cli._model_from_env().extract_reasoning_effort == "none"
    monkeypatch.setenv("TALOS_REASONING_EFFORT", "low")
    assert cli._model_from_env().extract_reasoning_effort == "low"
    monkeypatch.setenv("TALOS_REASONING_EFFORT", "provider")
    assert cli._model_from_env().extract_reasoning_effort is None


def _explore_falso(ok, campos=("a",)):
    rec = Recipe("r", start_url="https://e.test/")
    for c in campos:
        rec.add_field(c, c, selector="#" + c)
    vistos = {}

    def _explore(objective, url, model, **kw):
        vistos.update(objective=objective, url=url, model=model, **kw)
        return SimpleNamespace(recipe=rec, ok=ok, note="nota")

    return _explore, vistos


def test_explore_ok_pasa_parametros_y_corpus(monkeypatch, capsys, tmp_path):
    fake, vistos = _explore_falso(True)
    monkeypatch.setattr("talos.agent.explore", fake)
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: "MODELO")
    dest = tmp_path / "out.json"
    cli.main(["explore", "https://e.test/", "buscar {x}", "--param", "x=1", "--param", "mal", "--param", "k=a=b",
              "--corpus", str(tmp_path / "corpus"), "--allow-mutation", "--max-steps", "5",
              "--name", "n", "--out", str(dest)])
    assert vistos["params"] == {"x": "1", "k": "a=b"}            # 'mal' (sin '=') se descarta
    assert vistos["allow_mutation"] is True and vistos["max_steps"] == 5 and vistos["name"] == "n"
    assert vistos["model"] == "MODELO"
    assert Path(vistos["config"].corpus_dir) == tmp_path / "corpus"
    out = capsys.readouterr().out
    assert "# explore: OK" in out and "Receta escrita en" in out
    assert dest.exists()


def test_explore_observation_se_pasa_solo_si_se_da(monkeypatch):
    from talos.agent import _OBSERVACIONES
    assert cli._OBSERVACIONES_EXPLORE == _OBSERVACIONES          # la copia de la CLI no se desfasa
    fake, vistos = _explore_falso(True)
    monkeypatch.setattr("talos.agent.explore", fake)
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: None)
    cli.main(["explore", "https://e.test/", "obj", "--observation", "indexed"])
    assert vistos["observation"] == "indexed"
    vistos.clear()
    cli.main(["explore", "https://e.test/", "obj"])
    assert "observation" not in vistos                              # sin la opción, explore usa su defecto
    with pytest.raises(SystemExit):
        cli.main(["explore", "https://e.test/", "obj", "--observation", "vision"])


def test_explore_parcial_imprime_la_receta_y_sale_con_1(monkeypatch, capsys):
    fake, vistos = _explore_falso(False)
    monkeypatch.setattr("talos.agent.explore", fake)
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: None)
    with pytest.raises(SystemExit) as e:
        cli.main(["explore", "https://e.test/", "obj"])
    assert e.value.code == 1
    assert vistos["config"] is None and vistos["params"] == {}
    out = capsys.readouterr().out
    assert "# explore: PARCIAL" in out and '"name"' in out


def test_force_utf8_stdio_tolera_streams_sin_reconfigure(monkeypatch):
    class _Sin:
        pass

    class _Con:
        def __init__(self):
            self.args = None

        def reconfigure(self, **kw):
            self.args = kw

    con = _Con()
    monkeypatch.setattr(sys, "stdout", con)
    monkeypatch.setattr(sys, "stderr", _Sin())
    cli._force_utf8_stdio()
    assert con.args == {"encoding": "utf-8", "errors": "replace"}


def test_provenance_key_no_sobrescribe_y_crea_clave_privada(tmp_path, capsys):
    destino = tmp_path / "k.pem"
    cli.main(["provenance-key", "--out", str(destino)])
    assert destino.stat().st_size > 0
    out = capsys.readouterr().out
    assert "Clave pública (b64" in out
    antes = destino.read_bytes()
    with pytest.raises(SystemExit) as e:
        cli.main(["provenance-key", "--out", str(destino)])
    assert "Ya existe" in str(e.value)
    assert destino.read_bytes() == antes                       # la clave existente no se toca


def test_ejecucion_como_modulo_invoca_main(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["talos", "sources"])
    # runpy ejecuta una copia aparte del modulo (run_name __main__); el modulo normal no se toca.
    with pytest.warns(RuntimeWarning):
        runpy.run_module("talos.cli", run_name="__main__")
    assert "Fuentes incluidas:" in capsys.readouterr().out
