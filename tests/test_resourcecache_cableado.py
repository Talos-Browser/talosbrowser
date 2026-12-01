"""Caché de subrecursos (:mod:`talos.resourcecache`) y su cableado en ``TalosBrowser.context()``."""
import hashlib
import shutil
import time

import pytest

from talos import resourcecache as rc
from talos.config import Config


@pytest.fixture(autouse=True)
def _ram_limpia(monkeypatch):
    monkeypatch.setattr(rc, "_RAM", None)
    monkeypatch.setattr(rc.ResourceCache, "_registro", {})


def _e(cuerpo):
    return rc._Entrada(200, {"content-type": "text/css"}, {}, time.time() + 3600, hashlib.sha256(cuerpo).hexdigest(),
                       cuerpo)


class _CtxConOn:
    def __new__(cls, *a, **k):
        from _fake_pw import FakeContext

        class C(FakeContext):
            def on(self, evento, fn):
                self.calls.append(("on", evento))
        return C(*a, **k)


def _navegador(tmp_path):
    from _fake_pw import browser_with
    return browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache_mode="always"),
                        _CtxConOn)


def test_cerrar_el_contexto_suelta_el_indice_de_la_identidad(tmp_path):
    # Antes: cada identidad usada dejaba indice.sqlite (+ -wal y -shm) abierto hasta salir del proceso, también tras
    # TalosBrowser.stop(): 3 handles por identidad y, en Windows, el perfil ya cerrado no se podía borrar (WinError 32).
    br = _navegador(tmp_path)
    with br.context("a") as ctx:
        cache = ctx.talos_resource_cache
        cache.guardar("k", _e(b"de A"))
        assert getattr(cache.disco._local, "con", None) is not None
    assert getattr(cache.disco._local, "con", None) is None
    shutil.rmtree(tmp_path / "p" / "a")


def test_reemplazar_una_entrada_con_otro_cuerpo_no_deja_el_viejo_fuera_del_tope(tmp_path):
    # Antes: la misma URL vuelta a bajar con otro contenido (otro despliegue de app.js, un banner que rota) dejaba el
    # cuerpo viejo en cuerpos/ y en la tabla «cuerpos»: no contaba para el tope (que suma entradas), el recorte no
    # corría (el total no subía) y el barrido de huérfanos no lo tocaba (seguía en la tabla). Medido: tope 20 000 B,
    # 200 reemplazos de 1 050 B → 180 000 B en disco, sin cota.
    d = rc._Disco(tmp_path, 20_000)
    for i in range(50):
        d.put("k", _e(f"v{i:04d};".encode() * 150))
    archivos = list((tmp_path / "cuerpos").iterdir())
    assert len(archivos) == 1 and sum(f.stat().st_size for f in archivos) <= d.max_bytes
    assert d._con().execute("SELECT COUNT(*) FROM cuerpos").fetchone()[0] == 1
    assert d.get("k").cuerpo == b"v0049;" * 150


def test_reemplazar_no_borra_un_cuerpo_que_otra_entrada_sigue_usando(tmp_path):
    d = rc._Disco(tmp_path, 1_000_000)
    comun = b"jquery" * 100
    d.put("a", _e(comun))
    d.put("b", _e(comun))                                        # el mismo cuerpo bajo dos claves (deduplicado)
    d.put("a", _e(b"otro" * 100))                                # «a» cambia; «b» sigue con el común
    assert d.get("b").cuerpo == comun and d.get("a").cuerpo == b"otro" * 100


def test_tras_soltar_el_indice_la_misma_identidad_sigue_sirviendo_del_disco(tmp_path):
    br = _navegador(tmp_path)
    with br.context("a") as ctx:
        cache = ctx.talos_resource_cache
        cache.guardar("k", _e(b"de A"))
    cache.ram.drop_prefijo(cache._prefijo)                    # que salga del disco, no de la RAM caliente
    with br.context("a") as ctx:
        assert ctx.talos_resource_cache is cache
        e = cache.buscar("k", {})
    assert e is not None and e.cuerpo == b"de A" and cache.stats["disco"] == 1
