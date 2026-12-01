"""Caché inyectada de subrecursos (``Config.resource_cache``, :mod:`talos.resourcecache`)."""
import contextlib
import hashlib
import http.server
import threading
import time
from email.utils import formatdate

import pytest

from talos import resourcecache as rc
from talos.config import Config, Headless


@pytest.fixture(autouse=True)
def _ram_limpia(monkeypatch):
    """Cada prueba con su RAM de proceso y su registro: el tope global no se arrastra de una a otra."""
    monkeypatch.setattr(rc, "_RAM", None)
    monkeypatch.setattr(rc.ResourceCache, "_registro", {})


def _e(cuerpo=b"x" * 100, vence=None, vary=None):
    return rc._Entrada(200, {"content-type": "text/css"}, vary or {}, vence or time.time() + 3600,
                       hashlib.sha256(cuerpo).hexdigest(), cuerpo)


# ---- reglas de guardado ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("cab, req, compartida, vida", [
    ({"cache-control": "max-age=100"}, {}, True, 100),
    ({"cache-control": "max-age=100, s-maxage=50"}, {}, True, 50),       # la compartida usa s-maxage
    ({"cache-control": "max-age=100, s-maxage=50"}, {}, False, 100),     # la privada lo ignora
    ({"cache-control": "private, max-age=100"}, {}, True, 0),
    ({"cache-control": "private, max-age=100"}, {}, False, 100),
    ({"cache-control": "no-store, max-age=100"}, {}, False, 0),
    ({"cache-control": "no-cache, max-age=100"}, {}, False, 0),
    ({"pragma": "no-cache"}, {}, True, 0),
    ({"cache-control": "max-age=100", "set-cookie": "a=1"}, {}, False, 0),
    ({"cache-control": "max-age=100", "vary": "Accept-Encoding, Cookie"}, {}, False, 0),
    ({"cache-control": "max-age=100", "vary": "*"}, {}, False, 0),
    ({"cache-control": "max-age=100"}, {"authorization": "Basic x"}, True, 0),
    ({"cache-control": "public, max-age=100"}, {"authorization": "Basic x"}, True, 100),
    ({"cache-control": "max-age=100"}, {"authorization": "Basic x"}, False, 100),
    ({"cache-control": "max-age=100"}, {"cookie": "sid=a"}, True, 0),           # /me.js armado con la cookie de A
    ({"cache-control": "public, max-age=100"}, {"cookie": "sid=a"}, True, 100),
    ({"cache-control": "max-age=100"}, {"cookie": "sid=a"}, False, 100),         # la privada es de esa identidad
    ({"cache-control": "max-age=100", "age": "30"}, {}, True, 70),
    ({"cache-control": "max-age=nada"}, {}, True, 0),
    ({}, {}, True, 0),                                                    # sin vida: no se guarda
])
def test_vida_util(cab, req, compartida, vida):
    assert rc.vida_util(cab, req, 1_000_000.0, compartida=compartida) == pytest.approx(vida)


def test_vida_por_expires_y_heuristica_de_last_modified():
    ahora = 1_700_000_000.0
    fecha = formatdate(ahora, usegmt=True)
    assert rc.vida_util({"date": fecha, "expires": formatdate(ahora + 600, usegmt=True)}, {}, ahora) == 600
    lm = formatdate(ahora - 10_000, usegmt=True)
    assert rc.vida_util({"date": fecha, "last-modified": lm}, {}, ahora) == pytest.approx(1000)   # 10 %
    lm_viejo = formatdate(ahora - 100 * 86400, usegmt=True)
    assert rc.vida_util({"date": fecha, "last-modified": lm_viejo}, {}, ahora) == 86400          # tope de un día


def test_vida_resta_la_edad_aparente():
    ahora = 1_700_000_000.0

    def hace(s):
        return formatdate(ahora - s, usegmt=True)
    assert rc.vida_util({"cache-control": "max-age=3600", "date": hace(600)}, {}, ahora) == pytest.approx(3000)
    assert rc.vida_util({"cache-control": "max-age=3600", "date": hace(7200)}, {}, ahora) == 0   # ya gastó su vida
    assert rc.vida_util({"cache-control": "max-age=3600", "date": hace(600), "age": "1000"}, {},
                        ahora) == pytest.approx(2600)                    # la mayor de las dos
    # Expires vencido según el Date del servidor (de hace dos horas): no se guarda
    assert rc.vida_util({"date": hace(7200), "expires": hace(3600)}, {}, ahora) == 0


def test_resolver_carpeta(tmp_path):
    assert rc.resolver_carpeta(None, tmp_path) is None and rc.resolver_carpeta(False, tmp_path) is None
    assert rc.resolver_carpeta(True, tmp_path) == tmp_path / "resource_cache"
    assert rc.resolver_carpeta(str(tmp_path / "x"), tmp_path) == tmp_path / "x"
    assert (rc.resolver_carpeta(True, tmp_path, scope="identity", profile_dir=tmp_path / "id1")
            == tmp_path / "id1" / "TalosResourceCache")


@pytest.mark.parametrize("kw", [dict(resource_cache_scope="todos"), dict(resource_cache_max_mb=-1),
                                dict(resource_cache_ram_mb=True), dict(resource_cache_max_mb=1.5)])
def test_config_invalida(kw):
    with pytest.raises(ValueError):
        Config(**kw)


def test_por_defecto_encendida_por_identidad():
    c = Config()
    assert c.resource_cache is True and c.resource_cache_scope == "identity"
    assert (c.resource_cache_max_mb, c.resource_cache_ram_mb) == (64, 16)


# ---- RAM ---------------------------------------------------------------------------------------------------------
def test_ram_lru_por_costo():
    c = _e().costo + 1                                          # cuerpo + cabeceras + fijo + la clave
    r = rc._Ram(int(2.5 * c))
    for k in "abc":
        r.put(k, _e(k.encode() * 100))
    assert r.get("a") is None and r.get("b") is not None and r.bytes == 2 * c
    r.put("d", _e(b"d" * 100))                                  # b se usó hace poco: sale c
    assert r.get("c") is None and r.get("b") is not None
    r.put("b", _e(b"B" * 3 * c))                                # más grande que el tope: no entra y quita la vieja
    assert r.get("b") is None and r.bytes == c


def test_ram_cuenta_cabeceras_y_entradas_vacias():
    r = rc._Ram(10_000)
    r.put("grande", rc._Entrada(200, {"x-relleno": "y" * 20_000}, {}, time.time() + 60, hashlib.sha256().hexdigest(),
                                b""))
    assert r.get("grande") is None and r.bytes == 0             # cuerpo vacío, cabeceras de 20 kB: no entra
    for i in range(1000):
        r.put(f"k{i}", _e(b""))
    assert r.bytes <= 10_000 and len(r._d) < 10_000 // rc._FIJO


def test_ram_una_por_proceso_con_un_tope_y_claves_separadas(tmp_path):
    a = rc.ResourceCache(tmp_path / "a", 0, 1000)
    b = rc.ResourceCache(tmp_path / "b", 0, 3000)
    assert a.ram is b.ram and a.ram.max_bytes == 3000           # el mayor manda; uno solo para todas
    a.guardar("k", _e(b"de-a" * 10))
    assert b.buscar("k", {}) is None                            # la misma clave en otra caché no se ve
    assert a.buscar("k", {}).cuerpo == b"de-a" * 10
    b.guardar("k", _e(b"de-b" * 10))
    a.clear()
    assert a.buscar("k", {}) is None and b.buscar("k", {}).cuerpo == b"de-b" * 10


def test_ram_cero_es_solo_disco(tmp_path):
    c = rc.ResourceCache(tmp_path, 2**20, 0)
    c.guardar("k", _e())
    assert c.ram is None and c.buscar("k", {}) is not None and c.stats["disco"] == 1


def test_vary_distinto_no_sirve(tmp_path):
    c = rc.ResourceCache(tmp_path, 2**20, 2**20)
    c.guardar("k", _e(vary={"accept": "image/webp"}))
    assert c.buscar("k", {"accept": "image/png"}) is None
    assert c.buscar("k", {"accept": "image/webp"}) is not None


# ---- disco -------------------------------------------------------------------------------------------------------
def test_disco_sobrevive_y_deduplica(tmp_path):
    d = rc._Disco(tmp_path, 2**20)
    d.put("k1", _e(b"igual" * 100))
    d.put("k2", _e(b"igual" * 100))                             # mismo contenido bajo otra clave
    assert len(list((tmp_path / "cuerpos").glob("*.bin"))) == 1
    assert d.bytes() == 2 * _e(b"igual" * 100).costo            # el tope cuenta las dos (cota superior)
    otro = rc._Disco(tmp_path, 2**20)                           # otra apertura (otro proceso, otro arranque)
    assert otro.get("k1").cuerpo == b"igual" * 100 and otro.get("k2") is not None


def _claves(d):
    return {r[0] for r in d._con().execute("SELECT clave FROM entradas")}


def test_disco_recorta_lo_vencido_y_luego_lo_menos_usado(tmp_path, monkeypatch):
    c = _e(b"1" * 300).costo                                    # las cinco cuestan lo mismo
    d = rc._Disco(tmp_path, int(3.4 * c))                       # caben 3; el 90 % (3,06) también deja 3
    reloj = [1000.0]
    monkeypatch.setattr(rc.time, "time", lambda: reloj[0])
    d.put("viejo", _e(b"1" * 300, vence=5000))
    reloj[0] += 100
    d.put("vencido", _e(b"2" * 300, vence=1150))
    reloj[0] += 100
    d.put("nuevo", _e(b"3" * 300, vence=5000))
    assert d.bytes() == 3 * c
    reloj[0] += 100                                             # 1300: «vencido» ya venció
    fuera = d.put("otro", _e(b"4" * 300, vence=5000))           # 4 > 3,4: primero sale lo vencido
    assert fuera == c and d.bytes() == 3 * c                    # 3 <= el 90 % del tope: ya no sale nada más
    assert _claves(d) == {"viejo", "nuevo", "otro"}             # (mirar el índice no cuenta como uso)
    reloj[0] += 100
    fuera = d.put("quinto", _e(b"5" * 300, vence=5000))         # 4 de nuevo, nada vencido: sale lo menos usado
    assert fuera == c and d.bytes() == 3 * c
    assert _claves(d) == {"nuevo", "otro", "quinto"}
    assert len(list((tmp_path / "cuerpos").glob("*.bin"))) == 3


def test_disco_muchas_entradas_vacias_respetan_el_tope(tmp_path):
    d = rc._Disco(tmp_path, 20_000)
    for i in range(500):
        d.put(f"k{i}", _e(b""))
    assert d.bytes() <= 20_000 and len(_claves(d)) < 20_000 // rc._FIJO


def test_disco_cuerpo_alterado_no_se_sirve_a_ninguna_clave(tmp_path):
    d = rc._Disco(tmp_path, 2**20)
    e = _e(b"original" * 50)
    d.put("k", e)
    d.put("k2", e)                                              # otra clave con el mismo cuerpo
    (tmp_path / "cuerpos" / f"{e.sha}.bin").write_bytes(b"plantado" * 50)
    assert d.get("k") is None                                   # RN-02: sha256 que no cuadra
    assert _claves(d) == set() and d.bytes() == 0 and not (tmp_path / "cuerpos" / f"{e.sha}.bin").exists()


def test_disco_cuerpo_borrado_no_se_sirve(tmp_path):
    d = rc._Disco(tmp_path, 2**20)
    e = _e()
    d.put("k", e)
    d.put("k2", e)
    (tmp_path / "cuerpos" / f"{e.sha}.bin").unlink()
    assert d.get("k") is None and _claves(d) == {"k2"}         # solo esa entrada: otro proceso puede reponerlo
    d.put("k3", e)                                              # se vuelve a escribir aunque «cuerpos» lo conozca
    assert d.get("k2").cuerpo == e.cuerpo


def test_disco_sha_invalido_no_sale_de_la_carpeta(tmp_path):
    afuera = tmp_path / "afuera.bin"
    afuera.write_bytes(b"no tocar")
    d = rc._Disco(tmp_path / "c", 2**20)
    malo = "../../afuera"
    con = d._con()
    con.execute("INSERT INTO entradas VALUES ('k', ?, 200, '{}', '{}', ?, 1, 0)", (malo, time.time() + 60))
    con.execute("INSERT INTO cuerpos VALUES (?, 1)", (malo,))
    assert d.get("k") is None and _claves(d) == set()
    d.clear()
    assert afuera.read_bytes() == b"no tocar"
    with pytest.raises(ValueError):
        d._archivo(malo)


@pytest.mark.skipif(rc.os.name != "nt", reason="MAX_PATH es de Windows")
def test_disco_en_carpeta_honda_pasa_de_max_path(tmp_path):
    # carpeta de ~235 caracteres: ella y el índice caben en 260, «cuerpos/<sha de 64>.bin» no (sin LongPathsEnabled,
    # os.replace fallaba con WinError 3 y el disco quedaba en pausa)
    honda = tmp_path / ("h" * max(1, 235 - len(str(tmp_path)) - 1))
    c = rc.ResourceCache(honda, 2**20, 0)
    e = _e(b"hondo" * 100)
    assert len(str(honda / "cuerpos" / f"{e.sha}.bin")) > 260
    c.guardar("k", e)
    assert c.stats["errores"] == 0 and c.buscar("k", {}).cuerpo == e.cuerpo
    c.clear()
    assert c.disco.bytes() == 0 and not list(c.disco.cuerpos.iterdir())


def test_disco_wal_con_tope(tmp_path):
    con = rc._Disco(tmp_path, 2**20)._con()        # sin tope, el WAL crecía hasta 4 MB por carpeta mientras vive
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert con.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 256
    assert con.execute("PRAGMA journal_size_limit").fetchone()[0] == 2**20


def test_disco_de_esquema_viejo_se_rehace(tmp_path):
    import sqlite3
    con = sqlite3.connect(str(tmp_path / "indice.sqlite"))
    con.execute("CREATE TABLE entradas (clave TEXT PRIMARY KEY, sha TEXT)")   # la de un borrador anterior
    con.commit()
    con.close()
    d = rc._Disco(tmp_path, 2**20)
    d.put("k", _e())
    assert d.get("k") is not None


def test_disco_borra_huerfanos_viejos(tmp_path):
    import os
    (tmp_path / "cuerpos").mkdir()
    viejo, nuevo = tmp_path / "cuerpos" / "abc.bin", tmp_path / "cuerpos" / "def.tmp"
    viejo.write_bytes(b"x")
    nuevo.write_bytes(b"x")
    os.utime(viejo, (time.time() - 3600, time.time() - 3600))
    rc._Disco(tmp_path, 2**20)
    assert not viejo.exists() and nuevo.exists()                # el reciente puede ser de otro proceso a medias


def test_dos_hilos_guardan_a_la_vez(tmp_path):
    c = rc.ResourceCache(tmp_path, 2**20, 0)
    errores = []

    def trabajo(i):
        try:
            for j in range(30):
                c.guardar(f"k{i}-{j}", _e(f"{i}-{j}".encode() * 50))
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)
    hilos = [threading.Thread(target=trabajo, args=(i,)) for i in range(4)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    assert not errores and c.stats["guardadas"] == 120 and c.bytes_disco() <= 2**20


def test_disco_roto_sigue_con_ram_y_vuelve_tras_la_pausa(tmp_path, monkeypatch):
    c = rc.ResourceCache(tmp_path, 2**20, 2**20)
    real = c.disco.put

    def falla(*a, **k):
        raise rc.sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(c.disco, "put", falla)
    c.guardar("k", _e())
    assert c.disco.roto and c.buscar("k", {}) is not None and c.stats["ram"] == 1
    monkeypatch.setattr(c.disco, "put", real)
    ahora = time.time() + rc._PAUSA_DISCO_S + 1
    monkeypatch.setattr(rc.time, "time", lambda: ahora)
    assert not c.disco.roto                                     # se vuelve a probar el disco
    c.guardar("k2", _e(b"2" * 100))
    assert c.disco.get("k2") is not None


def test_indice_ocupado_no_apaga_el_disco(tmp_path, monkeypatch):
    c = rc.ResourceCache(tmp_path, 2**20, 2**20)
    real = c.disco.put

    def ocupado(*a, **k):
        raise rc.sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(c.disco, "put", ocupado)
    c.guardar("k", _e())
    assert not c.disco.roto and c.stats["errores"] == 1          # solo se saltó ese guardado
    monkeypatch.setattr(c.disco, "put", real)
    c.guardar("k2", _e(b"2" * 100))
    assert c.disco.get("k2") is not None


# ---- cableado ----------------------------------------------------------------------------------------------------
class _CtxConOn:
    def __new__(cls, *a, **k):
        from _fake_pw import FakeContext

        class C(FakeContext):
            def on(self, evento, fn):
                self.calls.append(("on", evento))
        return C(*a, **k)


@pytest.mark.parametrize("scope", ["shared", "identity"])
def test_cableado_y_orden_de_las_rutas(tmp_path, scope):
    from _fake_pw import browser_with
    cfg = Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache=True,
                 resource_cache_scope=scope, block_resources=("image",))
    br = browser_with(cfg, _CtxConOn)
    with br.context("a") as ctx:
        cache = ctx.talos_resource_cache
        rutas = [p for p, _ in ctx.routes]
    assert rutas[0] is rc.PATRON and rutas[1] == "**/*"           # la caché, antes que el bloqueador: corre última
    assert ("on", "requestfinished") in ctx.calls                 # guarda lo que llegó entero, no cada «response»
    esperada = tmp_path / "p" / ("resource_cache" if scope == "shared" else "a/TalosResourceCache")
    assert cache.carpeta.resolve() == esperada.resolve() and cache.compartida is (scope == "shared")


@pytest.mark.parametrize("apagar", [None, False])
def test_apagada_no_instala_nada(tmp_path, apagar):
    from _fake_pw import FakeContext, browser_with
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache=apagar),
                      FakeContext)
    with br.context("a") as ctx:
        assert ctx.routes == [] and not hasattr(ctx, "talos_resource_cache")


def test_por_defecto_se_instala_por_identidad_y_dos_identidades_no_comparten(tmp_path):
    """Sin tocar ``resource_cache``: queda puesta, en el perfil de cada identidad, con carpeta y RAM propias."""
    from _fake_pw import browser_with
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache_mode="always"),
                      _CtxConOn)
    with br.context("a") as ca:
        a = ca.talos_resource_cache
    with br.context("b") as cb:
        b = cb.talos_resource_cache
    assert a.carpeta.resolve() == (tmp_path / "p" / "a" / "TalosResourceCache").resolve()
    assert b.carpeta.resolve() == (tmp_path / "p" / "b" / "TalosResourceCache").resolve()
    assert a is not b and a.compartida is False
    a.guardar("k", _e(b"solo de A"))
    assert a.buscar("k", {}) is not None and b.buscar("k", {}) is None      # lo de A no sale para B
    assert not (tmp_path / "p" / "resource_cache").exists()


def test_una_ruta_propia_es_compartida_aunque_el_alcance_sea_identity(tmp_path):
    from _fake_pw import browser_with
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e",
                             resource_cache=str(tmp_path / "mia"), resource_cache_mode="always"), _CtxConOn)
    with br.context("a") as ctx:
        c = ctx.talos_resource_cache
    assert c.carpeta.resolve() == (tmp_path / "mia").resolve() and c.compartida is True


def test_modo_invalido_da_error_claro():
    with pytest.raises(ValueError, match="resource_cache_mode"):
        Config(resource_cache_mode="siempre")
    assert Config().resource_cache_mode == "auto"          # defecto desde 2026-10-22
    assert Config(resource_cache_mode="always").resource_cache_mode == "always"


def test_modo_always_inyecta_aunque_no_haya_otras_rutas(tmp_path):
    from _fake_pw import browser_with
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache_mode="always"),
                      _CtxConOn)
    with br.context("a") as ctx:
        assert [p for p, _ in ctx.routes] == [rc.PATRON] and ctx.talos_resource_cache is not None


def test_modo_auto_es_el_defecto_y_sin_rutas_de_talos_deja_la_cache_nativa(tmp_path, monkeypatch):
    from _fake_pw import browser_with
    import talos.browser as B
    monkeypatch.setattr(B, "_STEALTH_DRIVER", "playwright")
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e"), _CtxConOn)
    with br.context("a") as ctx:
        assert ctx.routes == [] and not hasattr(ctx, "talos_resource_cache")


def test_modo_auto_con_patchright_inyecta_aunque_talos_no_ponga_rutas(tmp_path, monkeypatch):
    """Patchright mete los ``add_init_script`` por una ruta: Chromium ya no usa su caché HTTP, así que ``auto`` inyecta
    la de Talos (antes no: sin ninguna caché, cada recurso cacheable iba al servidor)."""
    from _fake_pw import browser_with
    import talos.browser as B
    monkeypatch.setattr(B, "_STEALTH_DRIVER", "patchright")
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache_mode="auto"),
                      _CtxConOn)
    with br.context("a") as ctx:
        assert [p for p, _ in ctx.routes] == [rc.PATRON] and ctx.talos_resource_cache is not None


def test_modo_auto_con_block_resources_inyecta_y_va_antes_del_bloqueador(tmp_path, monkeypatch):
    from _fake_pw import browser_with
    import talos.browser as B
    monkeypatch.setattr(B, "_STEALTH_DRIVER", "playwright")      # con patchright el contexto "b" también la lleva
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache_mode="auto",
                             block_resources=("image",)), _CtxConOn)
    with br.context("a") as ctx:
        assert [p for p, _ in ctx.routes][:2] == [rc.PATRON, "**/*"] and ctx.talos_resource_cache is not None
    with br.context("b", block_resources=()) as ctx:             # el argumento del contexto manda sobre el de Config
        assert ctx.routes == []


def test_modo_auto_con_la_guarda_de_redes_privadas_inyecta(tmp_path):
    from _fake_pw import browser_with
    cfg = Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache_mode="auto",
                 block_private_networks=True)
    br = browser_with(cfg, _CtxConOn)
    try:
        with br.context("a") as ctx:
            assert ctx.talos_resource_cache is not None
    finally:
        br.stop()


def test_si_no_se_puede_instalar_el_contexto_abre_igual(tmp_path):
    from _fake_pw import browser_with                # FakeContext no tiene .on: instalar() lanza
    br = browser_with(Config(storage_dir=tmp_path / "p", evidence_dir=tmp_path / "e", resource_cache=True,
                             resource_cache_mode="always"),
                      _CtxConOn)
    with br.context("a") as ctx:
        assert ctx is not None


class _CtxRegistro:
    """Contexto falso que lleva rutas y oyentes como Playwright: quitar compara el manejador."""

    def __init__(self):
        self.rutas, self.oyentes = [], []

    def route(self, patron, fn):
        self.rutas.append((patron, fn))

    def unroute(self, patron, fn):
        self.rutas = [(p, f) for p, f in self.rutas if not (p == patron and f == fn)]

    def on(self, evento, fn):
        self.oyentes.append((evento, fn))

    def remove_listener(self, evento, fn):
        self.oyentes = [(e, f) for e, f in self.oyentes if not (e == evento and f == fn)]


def test_desinstalar_quita_ruta_oyente_y_atributo(tmp_path):
    c = rc.ResourceCache(tmp_path, 0, 2**20)
    ctx = _CtxRegistro()
    for _ in range(3):
        c.instalar(ctx)
        assert ctx.talos_resource_cache is c
        c.desinstalar(ctx)
    assert ctx.rutas == [] and ctx.oyentes == [] and not hasattr(ctx, "talos_resource_cache")
    c.desinstalar(object())                                      # nada que quitar: no lanza


def test_hostgate_no_cuenta_lo_servido_por_la_cache():
    from talos.hostgate import HostGate
    g = HostGate()
    vistos = []
    g.report = lambda *a, **k: vistos.append(a)

    class Req:
        resource_type, timing = "script", {}

    class Resp:
        url, status, request = "https://a.test/x.js", 200, Req()
        headers = {rc.MARCA: rc.MARCA_VALOR}
    g.listener(sink=[])(Resp())
    assert vistos == []
    for cab in ({rc.MARCA: "hit"}, {}):                          # un servidor que imita la marca sí cuenta
        Resp.headers = cab
        g.listener(sink=[])(Resp())
    assert len(vistos) == 2


# ---- oyente de requestfinished (sin navegador) -------------------------------------------------------------------
class _Resp:
    def __init__(self, cuerpo, cab, status=200):
        self.status, self._b = status, cuerpo
        self.headers = {k.lower(): v for k, v in cab.items()}

    def all_headers(self):
        return dict(self.headers)

    def body(self):
        return self._b


class _Pagina:
    class main_frame:  # noqa: N801
        url = "https://a.test/"


class _Marco:
    page = _Pagina


class _Req:
    method, resource_type, url, frame = "GET", "script", "https://a.test/x.js", _Marco

    def __init__(self, resp, cab=None):
        self._r, self.headers = resp, dict(cab or {})

    def all_headers(self):
        return dict(self.headers)

    def response(self):
        return self._r


def _guardo(c, cuerpo, cab, cab_req=None):
    antes = c.stats["guardadas"]
    c._terminada(_Req(_Resp(cuerpo, cab), cab_req))
    return c.stats["guardadas"] - antes


def test_terminada_reglas(tmp_path):
    c = rc.ResourceCache(tmp_path, 0, 2**20)                    # compartida
    ok = {"cache-control": "max-age=600", "content-length": "10"}
    assert _guardo(c, b"0123456789", ok) == 1
    assert _guardo(c, b"01234", ok) == 0                        # RN-02: no mide lo que dice Content-Length
    assert _guardo(c, b"0123456789" * 3, {**ok, "content-encoding": "gzip"}) == 1   # el largo es del comprimido
    assert _guardo(c, b"0123456789", {**ok, rc.MARCA: rc.MARCA_VALOR}) == 0         # la sirvió esta caché
    assert _guardo(c, b"0123456789", ok, {"cookie": "sid=a"}) == 0                   # ver test_vida_util
    privada = rc.ResourceCache(tmp_path / "id", 0, 2**20, compartida=False)
    assert _guardo(privada, b"0123456789", ok, {"cookie": "sid=a"}) == 1


# ---- Chromium real -----------------------------------------------------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


_CC = {"/a.js": "public, max-age=3600", "/priv.js": "private, max-age=3600", "/nostore.js": "no-store",
       "/b.css": "max-age=3600", "/i.png": "max-age=3600"}


@contextlib.contextmanager
def _servidor(golpes):
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            golpes.append(self.path)
            if self.path in ("/t.js", "/me.js", "/pers"):
                return _especiales(self)
            if self.path == "/":
                cuerpo = (b"<html><head><link rel=stylesheet href='/b.css'></head><body><img src='/i.png'>"
                          b"<script src='/a.js'></script><script src='/priv.js'></script>"
                          b"<script src='/nostore.js'></script></body></html>")
                tipo, cc = "text/html", "no-store"
            elif self.path in _CC:
                tipo = {"js": "application/javascript", "css": "text/css",
                        "png": "image/png"}[self.path.rsplit(".", 1)[1]]
                nombre = self.path.strip("/").split(".")[0]
                cuerpo = (f"window.v_{nombre}=(window.v_{nombre}||0)+1;".encode() if tipo.endswith("script")
                          else b"body{color:red}" if tipo == "text/css" else b"\x89PNG\r\n\x1a\n")
                cuerpo += b" " * 2000
                cc = _CC[self.path]
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", tipo)
            self.send_header("Cache-Control", cc)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}/"
    finally:
        srv.shutdown()
        srv.server_close()


def _especiales(h):
    """``/pers``: página que carga ``/me.js`` (armado con la cookie de la petición; ``max-age`` sin ``private``: mal
    configurado, pero común) y ``/t.js`` (anuncia 20000 bytes, llegan 10000 y se corta)."""
    if h.path == "/t.js":
        h.send_response(200)
        h.send_header("Content-Type", "application/javascript")
        h.send_header("Cache-Control", "max-age=600")
        h.send_header("Content-Length", "20000")
        h.end_headers()
        h.wfile.write(b"window.T=(window.T||0)+1;" + b" " * (10000 - 25))
        h.wfile.flush()
        h.close_connection = True
        h.connection.shutdown(2)
        return
    if h.path == "/pers":
        cuerpo, tipo, cc = b"<html><body><script src='/me.js'></script><script src='/t.js'></script>", "text/html", \
            "no-store"
    else:
        cuerpo, tipo, cc = f"window.ME={h.headers.get('Cookie', '')!r};".encode(), "application/javascript", \
            "max-age=600"
    h.send_response(200)
    h.send_header("Content-Type", tipo)
    h.send_header("Cache-Control", cc)
    h.send_header("Content-Length", str(len(cuerpo)))
    h.end_headers()
    h.wfile.write(cuerpo)


def _global(pg, js: str):
    """``evaluate`` en el mundo principal: patchright evalúa por defecto en un mundo aislado (no ve ``window.X`` que
    puso el script de la página); playwright no tiene ``isolated_context``."""
    from talos import browser as _B
    return pg.evaluate(js, isolated_context=False) if _B._STEALTH_DRIVER == "patchright" else pg.evaluate(js)


def _visitar(br, identidad, url):
    with br.context(identidad) as ctx:
        pg = ctx.pages[0] if ctx.pages else ctx.new_page()
        pg.goto(url, wait_until="load")
        ok = _global(pg, "[window.v_a, window.v_priv, window.v_nostore]")
        pg.wait_for_timeout(300)                     # que el oyente termine de guardar antes de cerrar
    return ok


pytestmark_real = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@pytestmark_real
def test_real_compartida_sirve_a_otra_identidad_y_respeta_private_y_no_store(tmp_path):
    golpes: list = []
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=True, resource_cache_mode="always", resource_cache_scope="shared")
    with _servidor(golpes) as url, TalosBrowser_(cfg) as br:
        assert _visitar(br, "uno", url) == [1, 1, 1]
        golpes.clear()
        assert _visitar(br, "dos", url) == [1, 1, 1]               # los scripts corren igual desde la caché
    assert "/a.js" not in golpes and "/b.css" not in golpes and "/i.png" not in golpes
    assert golpes.count("/priv.js") == 1 and golpes.count("/nostore.js") == 1


@pytestmark_real
def test_real_compartida_no_guarda_lo_cortado_ni_lo_armado_con_la_cookie(tmp_path):
    golpes: list = []
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=True, resource_cache_mode="always", resource_cache_scope="shared")
    vio = {}
    with _servidor(golpes) as url, TalosBrowser_(cfg) as br:
        for ident in ("uno", "dos"):
            with br.context(ident) as ctx:
                ctx.add_cookies([{"name": "sid", "value": ident.upper(), "url": url}])
                pg = ctx.pages[0] if ctx.pages else ctx.new_page()
                pg.goto(url + "pers", wait_until="load")
                pg.wait_for_timeout(500)
                vio[ident] = _global(pg, "window.ME")
    assert vio == {"uno": "sid=UNO", "dos": "sid=DOS"}          # la de «uno» no le llega a «dos»
    assert golpes.count("/me.js") == 2 and golpes.count("/t.js") == 2   # nada de eso quedó guardado


@pytestmark_real
def test_real_por_identidad_separa_y_guarda_private(tmp_path):
    golpes: list = []
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=True, resource_cache_mode="always", resource_cache_scope="identity")
    with _servidor(golpes) as url, TalosBrowser_(cfg) as br:
        _visitar(br, "uno", url)
        golpes.clear()
        _visitar(br, "dos", url)                                  # otra identidad: su caché está vacía
        assert golpes.count("/a.js") == 1
        golpes.clear()
        _visitar(br, "uno", url)                                  # la suya: sirve también lo private
    assert "/a.js" not in golpes and "/priv.js" not in golpes and golpes.count("/nostore.js") == 1
    assert (tmp_path / "uno" / "TalosResourceCache" / "indice.sqlite").exists()


@pytestmark_real
def test_real_sobrevive_al_reinicio_y_no_sirve_un_cuerpo_alterado(tmp_path, monkeypatch):
    golpes: list = []
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=True, resource_cache_mode="always", resource_cache_scope="shared")
    with _servidor(golpes) as url:
        with TalosBrowser_(cfg) as br:
            _visitar(br, "uno", url)
        monkeypatch.setattr(rc, "_RAM", None)                       # «reinicio»: RAM y registro vacíos
        monkeypatch.setattr(rc.ResourceCache, "_registro", {})
        golpes.clear()
        with TalosBrowser_(cfg) as br:
            assert _visitar(br, "uno", url) == [1, 1, 1]
        assert "/a.js" not in golpes                                # salió del disco
        for f in (tmp_path / "resource_cache" / "cuerpos").glob("*.bin"):
            if f.read_bytes().startswith(b"window.v_a="):
                f.write_bytes(b"window.v_a=999;" + b" " * 2000)
        monkeypatch.setattr(rc, "_RAM", None)
        monkeypatch.setattr(rc.ResourceCache, "_registro", {})
        golpes.clear()
        with TalosBrowser_(cfg) as br:
            assert _visitar(br, "uno", url) == [1, 1, 1]            # RN-02: el plantado no corre
    assert golpes.count("/a.js") == 1


@pytestmark_real
def test_real_con_bloqueo_lo_bloqueado_no_sale_de_la_cache(tmp_path):
    golpes: list = []
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=True, resource_cache_mode="always", resource_cache_scope="shared")
    with _servidor(golpes) as url:
        with TalosBrowser_(cfg) as br:
            _visitar(br, "uno", url)                                # i.png queda guardada
        cfg_b = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=True, resource_cache_mode="always", resource_cache_scope="shared",
                   block_resources=("image",))
        golpes.clear()
        with TalosBrowser_(cfg_b) as br, br.context("uno") as ctx:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            pg.goto(url, wait_until="load")
            cargada = pg.evaluate("document.images[0].complete && document.images[0].naturalWidth > 0")
            assert ctx.talos_resource_blocker.snapshot() == {"image": 1}
    assert cargada is False and "/a.js" not in golpes


@pytestmark_real
def test_real_tope_de_disco(tmp_path):
    golpes: list = []
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, resource_cache=True, resource_cache_mode="always", resource_cache_scope="shared", resource_cache_max_mb=0)
    with _servidor(golpes) as url, TalosBrowser_(cfg) as br:          # disco 0 = solo RAM
        _visitar(br, "uno", url)
        golpes.clear()
        _visitar(br, "dos", url)
    assert "/a.js" not in golpes and not (tmp_path / "resource_cache").exists()


def TalosBrowser_(cfg):  # noqa: N802 — import perezoso: la recolección no lanza Playwright
    from talos.browser import TalosBrowser
    return TalosBrowser(cfg)


def test_tmp_huerfano_de_otro_proceso_lo_barre_un_proceso_ya_abierto(tmp_path):
    # Carpeta compartida: un proceso muere a mitad de un put y deja su .tmp. Solo se barría al ABRIR la caché, así que
    # un proceso largo que ya la tenía abierta no lo borraba nunca. Ahora el put lo barre cada _HUERFANO_S (10 min).
    import os
    import subprocess
    import sys
    from pathlib import Path
    raiz = Path(__file__).resolve().parents[1]
    carpeta = tmp_path / "rc"
    abierta = rc._Disco(carpeta, 10_000_000)                     # el proceso largo: abrió antes del corte
    env = dict(os.environ, PYTHONPATH=str(raiz) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    p = subprocess.Popen([sys.executable, str(raiz / "tests" / "_huerfano_child.py"), "resourcecache", str(carpeta)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(raiz))
    try:
        caja = {}
        h = threading.Thread(target=lambda: caja.setdefault("l", p.stdout.readline()))
        h.start()
        h.join(60)
        assert caja.get("l", "").strip() == "escrito", (caja, p.stderr.read()[:500] if p.poll() is not None else "")
    finally:
        p.kill()
        p.wait(30)
    tmps = list(abierta.cuerpos.glob("*.tmp"))
    assert len(tmps) == 1 and tmps[0].stat().st_size == 50_000             # el huérfano del proceso muerto
    viejo = tmps[0].stat().st_mtime - 3600
    os.utime(tmps[0], (viejo, viejo))
    abierta._barrer_en = 0.0                                               # ya pasaron los 10 min desde la apertura
    e = _e(b"z" * 100)
    abierta.put("otra", e)
    assert not tmps[0].exists()
    assert abierta.get("otra") is not None
