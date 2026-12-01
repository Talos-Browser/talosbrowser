"""``os.replace`` concurrente al mismo destino en Windows (PermissionError WinError 5) en las escrituras que
publican con un temporal. Cada prueba cuenta las publicaciones PERDIDAS (un ``os.replace`` que terminó en error tras
agotar el plazo) con varios escritores a la vez; sin el reintento por plazo, casi siempre hay alguna."""
from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from talos import _atomico

WIN = os.name == "nt"
HILOS, VUELTAS = 6, 40


@pytest.fixture
def perdidas(monkeypatch):
    """Cuenta los temporales que NO llegaron a publicarse (intentos que terminaron en PermissionError definitivo)."""
    real = os.replace
    mu = threading.Lock()
    estado = {"vistos": set(), "ok": set()}

    def espia(a, b, *x, **k):
        clave = str(a)
        with mu:
            estado["vistos"].add(clave)
        real(a, b, *x, **k)
        with mu:
            estado["ok"].add(clave)

    monkeypatch.setattr(os, "replace", espia)
    return lambda: len(estado["vistos"] - estado["ok"])


def _a_la_vez(fn):
    errores = []

    def corre(i):
        try:
            for j in range(VUELTAS):
                fn(i, j)
        except BaseException as e:          # noqa: BLE001
            errores.append(e)

    ts = [threading.Thread(target=corre, args=(i,)) for i in range(HILOS)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return errores


def _a_la_vez_repetido(fn, perdidas, reps=3):
    """Hay carrera de verdad en casi todas las corridas: se repite y se exige 0 errores y 0 publicaciones perdidas."""
    for _ in range(reps):
        assert _a_la_vez(fn) == []
    assert perdidas() == 0


@pytest.mark.skipif(not WIN, reason="el defecto es de Windows")
def test_corpus_atomic_write_text_a_la_vez(tmp_path, perdidas):
    from talos.corpus import _atomic_write_text
    _a_la_vez_repetido(lambda i, j: _atomic_write_text(tmp_path / "index.json", f"{i}-{j}"), perdidas)


@pytest.mark.skipif(not WIN, reason="el defecto es de Windows")
def test_httpcache_guardar_desde_varias_instancias(tmp_path, perdidas):
    from talos.httpcache import HttpCache
    caches = [HttpCache(tmp_path / "h") for _ in range(HILOS)]     # una por «proceso»: no comparten el candado de hilos
    fallos = []

    def guarda(i, j):
        ok = caches[i].guardar("k1", url="http://x.test/", cuerpo=b"x" * 64, headers={}, etag=None,
                               last_modified=None, vary={}, sellar=False)
        if not ok:
            fallos.append(1)

    _a_la_vez_repetido(guarda, perdidas)
    assert fallos == []


@pytest.mark.skipif(not WIN, reason="el defecto es de Windows")
def test_renderpredict_save_desde_varias_instancias(tmp_path, perdidas):
    from talos.renderpredict import RenderPredictor
    preds = [RenderPredictor(tmp_path / "rp.json") for _ in range(HILOS)]
    _a_la_vez_repetido(lambda i, j: preds[i]._save(), perdidas)


@pytest.mark.skipif(not WIN, reason="el defecto es de Windows")
def test_library_guardar_cache_desde_varias_instancias(tmp_path, perdidas):
    from talos.library import RecipeLibrary
    libs = [RecipeLibrary(tmp_path / "lib") for _ in range(HILOS)]
    for lib in libs:
        lib._decisiones = {"q": "r"}
    _a_la_vez_repetido(lambda i, j: libs[i]._guardar_cache(), perdidas)


@pytest.mark.skipif(not WIN, reason="el defecto es de Windows")
def test_download_publicar_overwrite_al_mismo_nombre(tmp_path, perdidas):
    from talos import download as D

    def publica(i, j):
        tmp = tmp_path / f".talos-dl-{i}-{j}.part"
        tmp.write_bytes(b"x")
        D._publicar(tmp, tmp_path, "a.bin", True)

    _a_la_vez_repetido(publica, perdidas)


def test_reemplazar_reintenta_el_permiso_solo_en_windows(tmp_path, monkeypatch):
    """El ayudante reintenta en Windows; en POSIX llama una sola vez y deja subir el error."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"1")
    b.write_bytes(b"0")
    real = os.replace
    llamadas = []

    def falla_dos_veces(x, y):
        llamadas.append(1)
        if len(llamadas) <= 2:
            raise PermissionError(5, "denegado")
        real(x, y)

    monkeypatch.setattr(os, "replace", falla_dos_veces)
    if WIN:
        _atomico.reemplazar(a, b)
        assert len(llamadas) == 3 and b.read_bytes() == b"1"
    else:
        with pytest.raises(PermissionError):
            _atomico.reemplazar(a, b)
        assert len(llamadas) == 1


def test_reemplazar_sin_destino_no_insiste(tmp_path, monkeypatch):
    """Sin destino existente, un PermissionError es un permiso de verdad: sube de inmediato (no espera el plazo)."""
    llamadas = []

    def niega(x, y):
        llamadas.append(1)
        raise PermissionError(5, "denegado")

    monkeypatch.setattr(os, "replace", niega)
    with pytest.raises(PermissionError):
        _atomico.reemplazar(tmp_path / "a", tmp_path / "no_existe", 5.0)
    assert len(llamadas) == 1


def test_reemplazar_otros_errores_suben_sin_reintento(tmp_path):
    with pytest.raises(FileNotFoundError):
        _atomico.reemplazar(Path(tmp_path) / "no_hay", Path(tmp_path) / "d")
