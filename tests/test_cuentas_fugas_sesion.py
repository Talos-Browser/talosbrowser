"""Fugas entre cuentas.

1. ``SessionHost.lease(ctx)`` / ``ensure_login(ctx)`` con un contexto que :class:`~talos.browser.TalosBrowser` abrió
   para OTRA identidad le ponía la sesión de esta cuenta (y al devolver subía al almacén lo que ese contexto cambió):
   lo de una cuenta llegaba al perfil de otra. Ahora ``TalosBrowser`` marca el contexto (``ctx.talos_identity``) y la
   cuenta rechaza uno marcado con otra identidad (:class:`~talos.account.ForeignContextError`). Sin marca (contexto
   creado fuera de Talos), como antes; ``reject_foreign_context=False`` vuelve a lo de antes.
2. ``ProxyPool(pins_path=...)`` guardaba las identidades en claro (una identidad puede ser un correo). Con
   ``hide_identities=True`` (opt-in) cada identidad va con su alias de :mod:`talos.identityalias` (HMAC con la sal de
   la carpeta de los pins); un archivo de antes se sigue leyendo y se reescribe sin las identidades en claro.

Servidores en 127.0.0.1 (puerto libre), cuentas y correos sintéticos."""
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from _http_ctx import HttpContext, login_http
from _login_site import Sitio, servir
from talos import account as A
from talos.account import SessionHost
from talos.proxypool import ProxyEndpoint, ProxyPool

LW = "url:/login"
RAIZ = Path(__file__).resolve().parents[1]


def _host(tmp_path, base, nombre="cuenta-a", **kw):
    kw.setdefault("login", login_http(base))
    return SessionHost(nombre, storage_dir=tmp_path, check_url=base + "/panel", login_when=LW, **kw)


def _sid(tok):
    return [{"name": "sid", "value": tok, "domain": "127.0.0.1", "path": "/", "expires": -1}]


def _ctx_de(identidad):
    """Contexto falso marcado como lo marca ``TalosBrowser.context(identidad)``, con una cookie propia."""
    ctx = HttpContext()
    ctx.add_cookies([{"name": "propia", "value": "de-" + str(identidad), "domain": "127.0.0.1", "path": "/"}])
    ctx.talos_identity = identidad
    return ctx


# ---- 1. el contexto de otra identidad no recibe la sesión de esta cuenta ---------------------------------------
@pytest.mark.parametrize("ajena", ["cuenta-b", "cuenta-b#s0", "cuenta-a#s0x", "cuenta-a#", "cuenta-A", "cuenta-b#w1",
                                   "cuenta-a#w", "cuenta-a#wx"])
def test_prestamo_con_el_contexto_de_otra_identidad_falla_sin_tocar_nada(tmp_path, ajena):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        host.adopt_session(_sid(sitio.iniciar()))
        antes = host.snapshot()
        ctx = _ctx_de(ajena)
        with pytest.raises(A.ForeignContextError, match="otra identidad"):
            with host.lease(ctx, timeout_s=5):
                pass
        assert ctx.value("sid") is None                      # la sesión de cuenta-a no llegó al perfil ajeno
        assert ctx.pages == []                               # ni se abrió una pestaña
        despues = host.snapshot()
        assert (despues.rev, despues.records) == (antes.rev, antes.records)   # nada del ajeno subió al almacén
        assert sitio.inicios == 1 and host.logins == 0
        with host.lease(HttpContext(), timeout_s=5):         # el puesto se soltó: el siguiente préstamo entra
            pass
        host.close()


def test_ensure_login_con_el_contexto_de_otra_identidad_falla(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        host.adopt_session(_sid(sitio.iniciar()))
        ctx = _ctx_de("cuenta-b")
        with pytest.raises(A.ForeignContextError):
            host.ensure_login(ctx, timeout_s=5)
        with pytest.raises(A.ForeignContextError):
            A.Account(host, browser=None).ensure_login(ctx, timeout_s=5)
        assert ctx.value("sid") is None and not host.busy
        host.close()


def test_el_error_es_un_error_de_cuenta_y_no_lleva_cookies(tmp_path):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        tok = sitio.iniciar()
        host.adopt_session(_sid(tok))
        with pytest.raises(A.AccountError) as e:
            host.ensure_login(_ctx_de("cuenta-b"), timeout_s=5)
        assert isinstance(e.value, A.ForeignContextError) and tok not in str(e.value)
        assert "reject_foreign_context" in str(e.value)
        host.close()


@pytest.mark.parametrize("propia", [None, "cuenta-a", "cuenta-a#s0", "cuenta-a#s3", "cuenta-a#s12", "cuenta-a#w1",
                                    "cuenta-a#w12"])
def test_contexto_sin_marca_o_de_la_cuenta_sigue_como_antes(tmp_path, propia):
    """Uso legítimo: un contexto creado fuera de Talos (sin marca), el perfil con el nombre de la cuenta, uno de los
    puestos de su grupo (``slot_identity``, también de otro proceso con otro ``max_concurrent``) o un worker de
    ``run_concurrent`` (``<cuenta>#w<n>``, clon del perfil de la cuenta)."""
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        tok = sitio.iniciar()
        host.adopt_session(_sid(tok))
        ctx = HttpContext() if propia is None else _ctx_de(propia)
        with host.lease(ctx, timeout_s=5) as ls:
            assert ctx.value("sid") == tok
            ls.page.goto(base + "/dato")
            assert "DATO-42" in ls.page.content()
        ctx2 = HttpContext() if propia is None else _ctx_de(propia)
        assert host.ensure_login(ctx2, timeout_s=5) is not None and ctx2.value("sid") == tok
        assert sitio.inicios == 1
        host.close()


@pytest.mark.parametrize("marca", [object(), 42, b"cuenta-b"])
def test_una_marca_que_no_es_texto_cuenta_como_sin_marca(tmp_path, marca):
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base)
        tok = sitio.iniciar()
        host.adopt_session(_sid(tok))
        ctx = HttpContext()
        ctx.talos_identity = marca
        with host.lease(ctx, timeout_s=5):
            assert ctx.value("sid") == tok
        host.close()


def test_reject_foreign_context_false_vuelve_a_lo_de_antes(tmp_path):
    """Lo de antes: la sesión de la cuenta llega al contexto ajeno (la fuga que el defecto cierra)."""
    sitio = Sitio()
    with servir(sitio) as base:
        host = _host(tmp_path, base, reject_foreign_context=False)
        tok = sitio.iniciar()
        host.adopt_session(_sid(tok))
        ctx = _ctx_de("cuenta-b")
        with host.lease(ctx, timeout_s=5):
            assert ctx.value("sid") == tok
        host.close()


def test_shared_compara_reject_foreign_context(tmp_path):
    kw = dict(storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel", login_when=LW)
    h = SessionHost.shared("cuenta-a", **kw)
    try:
        assert SessionHost.shared("cuenta-a", **kw) is h and h.reject_foreign_context is True
        with pytest.raises(ValueError, match="otra configuración"):
            SessionHost.shared("cuenta-a", reject_foreign_context=False, **kw)
    finally:
        h.close()


# ---- 1b. con Chromium real: TalosBrowser marca sus contextos ---------------------------------------------------
def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
        return bool(exe) and Path(exe).exists()
    except Exception:  # noqa: BLE001
        return False


chromium = pytest.mark.skipif(not _chromium_ok(), reason="Chromium de Playwright no disponible")


@chromium
def test_chromium_la_cuenta_rechaza_el_perfil_de_otra_y_presta_el_suyo(tmp_path):
    from talos.browser import TalosBrowser
    from talos.config import Config
    sitio = Sitio()
    with servir(sitio) as base, TalosBrowser(Config(storage_dir=str(tmp_path / "perfiles"))) as b:
        cuenta = b.account("cuenta-a", check_url=base + "/panel", login_when=LW, login=None)
        tok = sitio.iniciar()
        cuenta.host.adopt_session(_sid(tok))
        try:
            with cuenta.lease(timeout_s=60) as ls:              # su propio grupo: sigue igual
                assert ls.ctx.talos_identity == cuenta.host.slot_identity(0)
                assert any(c["name"] == "sid" and c["value"] == tok for c in ls.ctx.cookies())
            with b.context("cuenta-b") as ctx_b:
                assert ctx_b.talos_identity == "cuenta-b"
                with pytest.raises(A.ForeignContextError):
                    with cuenta.host.lease(ctx_b, timeout_s=10):
                        pass
                with pytest.raises(A.ForeignContextError):
                    cuenta.ensure_login(ctx_b, timeout_s=10)
                assert not [c for c in ctx_b.cookies() if c["name"] == "sid"]   # nada de cuenta-a en cuenta-b
                assert ctx_b.pages == [] or all(p.url == "about:blank" for p in ctx_b.pages)
            with b.context("cuenta-a") as ctx_a:                # el perfil con el nombre de la cuenta: legítimo
                with cuenta.host.lease(ctx_a, timeout_s=30):
                    assert any(c["name"] == "sid" and c["value"] == tok for c in ctx_a.cookies())
        finally:
            cuenta.host.close()
    assert sitio.inicios == 1


@chromium
def test_chromium_cdp_marca_el_contexto_propio_y_no_el_por_defecto(tmp_path):
    from test_browser_cdp import chrome_ajeno
    from talos.browser import TalosBrowser
    from talos.config import Config
    with chrome_ajeno() as (url, _proc):
        with TalosBrowser(Config(cdp_url=url, storage_dir=str(tmp_path))) as b:
            with b.context("cuenta-b") as ctx:
                assert ctx.talos_identity == "cuenta-b"
        with TalosBrowser(Config(cdp_url=url, cdp_default_context=True, storage_dir=str(tmp_path))) as b:
            with b.context("cuenta-b") as ctx:                  # el contexto del navegador ajeno: sin marca
                assert getattr(ctx, "talos_identity", None) is None


# ---- 2. ProxyPool(hide_identities=True): los pins sin las identidades en claro ---------------------------------
EPS = [ProxyEndpoint("http://127.0.0.1:18001", label="a"), ProxyEndpoint("http://127.0.0.1:18002", label="b")]
CORREO = "ana.prueba@ejemplo.test"


def _texto(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_hide_identities_no_guarda_la_identidad_y_otra_instancia_ve_el_pin(tmp_path, caplog):
    p = tmp_path / "pins.json"
    with caplog.at_level(logging.DEBUG, logger="talos"):
        pool = ProxyPool(EPS, pins_path=p, hide_identities=True)
        ep = pool.acquire(CORREO)
    assert CORREO not in _texto(p) and "ana" not in _texto(p)
    assert all(k.startswith("h_") and len(k) == 34 for k in json.loads(_texto(p)))
    assert CORREO not in caplog.text                          # los logs del pool tampoco la nombran
    assert pool.current(CORREO) == ep and pool.acquire(CORREO) == ep
    otro = ProxyPool(EPS, pins_path=p, hide_identities=True)
    assert otro.current(CORREO) == ep and otro.acquire(CORREO) == ep
    assert CORREO not in json.dumps(otro.stats())


def test_sin_hide_identities_el_archivo_sigue_como_antes(tmp_path):
    p = tmp_path / "pins.json"
    ProxyPool(EPS, pins_path=p).acquire(CORREO)
    assert list(json.loads(_texto(p))) == [CORREO]
    assert not (tmp_path / ".talos_names").exists()


def test_archivo_viejo_en_claro_se_lee_y_se_reescribe_sin_identidades(tmp_path):
    p = tmp_path / "pins.json"
    viejo = ProxyPool(EPS, pins_path=p)
    ep1, ep2 = viejo.acquire(CORREO), viejo.acquire("otra@ejemplo.test")
    assert ep1 != ep2 and CORREO in _texto(p)
    nuevo = ProxyPool(EPS, pins_path=p, hide_identities=True)
    assert "@" not in _texto(p)                              # se reescribió al cargar, sin esperar a usarlas
    assert nuevo.current(CORREO) == ep1 and nuevo.acquire(CORREO) == ep1        # misma IP: no rota
    assert nuevo.current("otra@ejemplo.test") == ep2
    assert len(json.loads(_texto(p))) == 2
    tercero = ProxyPool(EPS, pins_path=p, hide_identities=True)
    assert tercero.current(CORREO) == ep1 and tercero.current("otra@ejemplo.test") == ep2


def test_archivo_viejo_con_la_url_en_claro_tambien(tmp_path):
    p = tmp_path / "pins.json"
    p.write_text(json.dumps({CORREO: EPS[1].url}), encoding="utf-8")       # formato de antes del sha256
    pool = ProxyPool(EPS, pins_path=p, hide_identities=True)
    assert pool.acquire(CORREO) == EPS[1]
    assert CORREO not in _texto(p) and EPS[1].url not in _texto(p)


def test_rotate_con_hide_identities(tmp_path):
    p = tmp_path / "pins.json"
    pool = ProxyPool(EPS, pins_path=p, hide_identities=True)
    ep = pool.acquire(CORREO)
    pool.rotate(CORREO)
    assert json.loads(_texto(p)) == {}
    otro = pool.acquire(CORREO)
    assert otro != ep and CORREO not in _texto(p)
    assert ProxyPool(EPS, pins_path=p, hide_identities=True).current(CORREO) == otro


def test_hide_identities_sin_pins_path_no_crea_nada(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pool = ProxyPool(EPS, hide_identities=True)
    ep = pool.acquire(CORREO)
    assert pool.current(CORREO) == ep and list(tmp_path.iterdir()) == []


def test_con_clave_de_sellado_la_sal_va_sellada(tmp_path):
    from talos import seal as S
    clave = S.SealKey(os.urandom(32))
    p = tmp_path / "pins.json"
    ProxyPool(EPS, pins_path=p, hide_identities=True, seal_key=clave).acquire(CORREO)
    assert S.is_sealed((tmp_path / ".talos_names").read_bytes())
    assert CORREO not in _texto(p)


def test_en_storage_dir_usa_la_sal_de_hide_identity(tmp_path):
    """Los pins en ``storage_dir`` usan la misma sal que ``Config.hide_identity``: para una identidad de letras,
    dígitos y ``-_.#`` el alias del pin es el nombre de la carpeta de su perfil."""
    from talos.browser import profile_path_for
    from talos.config import Config
    from talos.identityalias import alias
    p = tmp_path / "pins.json"
    pool = ProxyPool(EPS, pins_path=p, hide_identities=True)
    pool.acquire(CORREO)
    pool.acquire("cuenta_a")
    claves = set(json.loads(_texto(p)))
    carpeta = profile_path_for(Config(storage_dir=str(tmp_path), hide_identity=True), "cuenta_a").name
    assert claves == {alias(tmp_path, CORREO), carpeta}


_HIJO = r"""
import json, sys
from talos.proxypool import ProxyEndpoint, ProxyPool
eps = [ProxyEndpoint("http://127.0.0.1:18001", label="a"), ProxyEndpoint("http://127.0.0.1:18002", label="b")]
pool = ProxyPool(eps, pins_path=sys.argv[1], hide_identities=True)
yo = sys.argv[2]
out = {"comun": pool.acquire("comun@ejemplo.test").url}
for i in range(15):
    out[f"{yo}{i}"] = pool.acquire(f"{yo}{i}@ejemplo.test").url
print(json.dumps(out))
"""


def test_dos_procesos_con_el_mismo_pins_path_ven_los_mismos_pins(tmp_path):
    """Dos procesos que arrancan a la vez sobre una carpeta vacía: crean UNA sal (``identityalias``), ningún pin se
    pierde en la fusión del archivo y la identidad común queda en un solo endpoint para los dos."""
    p = tmp_path / "pins.json"
    env = dict(os.environ, PYTHONPATH=str(RAIZ))
    hijos = [subprocess.Popen([sys.executable, "-c", _HIJO, str(p), yo], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, text=True) for yo in ("x", "y")]
    salidas = []
    for h in hijos:
        out, err = h.communicate(timeout=120)
        assert h.returncode == 0, err[-2000:]
        salidas.append(json.loads(out.strip().splitlines()[-1]))
    assert salidas[0]["comun"] == salidas[1]["comun"]
    assert "@" not in _texto(p) and len(json.loads(_texto(p))) == 31
    pool = ProxyPool(EPS, pins_path=p, hide_identities=True)
    assert pool.current("comun@ejemplo.test").url == salidas[0]["comun"]
    for s, yo in zip(salidas, ("x", "y")):
        for i in range(15):
            assert pool.current(f"{yo}{i}@ejemplo.test").url == s[f"{yo}{i}"]
