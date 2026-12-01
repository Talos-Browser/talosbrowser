"""Varias cuentas propias del mismo sitio, sin que nada de una llegue a otra.

Escenario: 2 o 3 identidades en el mismo proceso (hilos, ``TalosBrowser`` compartido) o en procesos separados que
comparten el volumen de perfiles (dos contenedores con el mismo directorio montado). Cada prueba nombra lo que pasaba
antes del arreglo.
"""
from __future__ import annotations

import json

import pytest

from talos.proxypool import ProxyEndpoint, ProxyPool, _clave_disco


# ---- proxypool: dos procesos con el mismo pins_path --------------------------------------------------------------

def _eps():
    return [ProxyEndpoint("http://127.0.0.1:9001", label="e1"), ProxyEndpoint("http://127.0.0.1:9002", label="e2")]


def test_rotacion_de_otro_proceso_no_se_deshace(tmp_path):
    """Antes: el proceso B guardaba su vista vieja de TODOS los pins (``merged.update(self._pins)``) y devolvía al disco
    el endpoint viejo de una cuenta que el proceso A acababa de rotar: la cuenta quedaba alternando de IP entre los
    dos contenedores (cada uno reescribía el suyo)."""
    pins = tmp_path / "pins.json"
    a, b = ProxyPool(_eps(), pins_path=pins), None
    viejo = a.acquire("cuenta_a")
    b = ProxyPool(_eps(), pins_path=pins)            # el otro contenedor arranca y carga {cuenta_a: viejo}
    a.report(viejo, systemic=True)                   # el endpoint de cuenta_a quedó quemado: A la rota a propósito
    a.rotate("cuenta_a")
    nuevo = a.acquire("cuenta_a")
    assert nuevo.url != viejo.url
    b.acquire("cuenta_b")                            # B fija OTRA cuenta y guarda
    disco = json.loads(pins.read_text(encoding="utf-8"))
    assert disco["cuenta_a"] == _clave_disco(nuevo.url)
    assert ProxyPool(_eps(), pins_path=pins).current("cuenta_a").url == nuevo.url
    assert b.current("cuenta_a").url == nuevo.url    # B adopta la rotación al guardar (su vista se refresca)


def test_rotacion_sin_volver_a_fijar_no_resucita(tmp_path):
    """Antes: A rota una cuenta (sin fijarla de nuevo todavía) y el siguiente guardado de B la resucitaba en disco con
    el endpoint quemado."""
    pins = tmp_path / "pins.json"
    a = ProxyPool(_eps(), pins_path=pins)
    a.acquire("cuenta_a")
    b = ProxyPool(_eps(), pins_path=pins)
    a.rotate("cuenta_a")
    b.acquire("cuenta_b")
    assert "cuenta_a" not in json.loads(pins.read_text(encoding="utf-8"))


def test_pins_de_cada_proceso_se_conservan(tmp_path):
    """Uso legítimo intacto: lo que fija cada proceso queda en disco y el que fijó gana en SU cuenta."""
    pins = tmp_path / "pins.json"
    a, b = ProxyPool(_eps(), pins_path=pins), ProxyPool(_eps(), pins_path=pins)
    ea = a.acquire("cuenta_a")
    eb = b.acquire("cuenta_b")
    ec = a.acquire("cuenta_c")
    disco = json.loads(pins.read_text(encoding="utf-8"))
    assert disco == {"cuenta_a": _clave_disco(ea.url), "cuenta_b": _clave_disco(eb.url),
                     "cuenta_c": _clave_disco(ec.url)}
    assert a.acquire("cuenta_a").url == ea.url and b.acquire("cuenta_b").url == eb.url


def test_pins_ilegibles_se_rehacen_con_la_memoria(tmp_path):
    """Como antes del arreglo: un archivo de pins dañado se reescribe con lo que el proceso tiene en memoria (no se
    queda solo con la cuenta recién fijada)."""
    pins = tmp_path / "pins.json"
    a = ProxyPool(_eps(), pins_path=pins)
    ea = a.acquire("cuenta_a")
    pins.write_text("{dañado", encoding="utf-8")
    eb = a.acquire("cuenta_b")
    assert json.loads(pins.read_text(encoding="utf-8")) == {"cuenta_a": _clave_disco(ea.url),
                                                            "cuenta_b": _clave_disco(eb.url)}


# ---- hide_identity: el nombre de la cuenta no queda en el disco ni en los errores --------------------------------

def _oculta(tmp_path, nombre):
    import warnings

    from talos.browser import profile_path_for
    from talos.config import Config
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        cfg = Config(storage_dir=tmp_path / "st", hide_identity=True, spoof_fingerprint=True)
    prof = profile_path_for(cfg, nombre)                 # anota el alias
    prof.mkdir(parents=True)
    return cfg, prof


def test_fp_json_no_guarda_el_nombre_de_la_cuenta(tmp_path):
    """Antes: con ``spoof_fingerprint`` el ``fp.json`` de la carpeta ``h_<HMAC>`` llevaba ``"identity": "<cuenta>"`` en
    claro: quien tuviera el volumen (aun sin la clave que sella la sal) leía qué cuenta es cada carpeta."""
    from talos.browser import TalosBrowser
    cfg, prof = _oculta(tmp_path, "cuenta_secreta_fp")
    b = TalosBrowser(cfg)
    fp = b._fingerprint_for(prof, "cuenta_secreta_fp")
    assert fp is not None
    texto = (prof / "fp.json").read_text(encoding="utf-8")
    assert "cuenta_secreta_fp" not in texto and prof.name in texto
    again = b._fingerprint_for(prof, "cuenta_secreta_fp")    # el anclado se reusa igual (mismo dispositivo)
    assert (again.user_agent, again.screen, again.webgl_renderer) == (fp.user_agent, fp.screen, fp.webgl_renderer)


def test_fp_json_sin_hide_identity_sigue_igual(tmp_path):
    import warnings

    from talos.browser import TalosBrowser
    from talos.config import Config
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        b = TalosBrowser(Config(storage_dir=tmp_path / "st", spoof_fingerprint=True))
    prof = b.profile_dir("cuenta_visible_fp")
    b._fingerprint_for(prof, "cuenta_visible_fp")
    assert json.loads((prof / "fp.json").read_text(encoding="utf-8"))["identity"] == "cuenta_visible_fp"


def test_lease_timeout_nombra_el_alias(tmp_path):
    """Antes: ``LeaseTimeoutError`` (que acaba en logs y en ``RunResult.error``) nombraba la cuenta en claro aunque el
    ``repr`` y el ``ValueError`` de ``SessionHost`` ya usaran el alias."""
    import pytest

    from talos.account import LeaseTimeoutError, SessionHost
    _, prof = _oculta(tmp_path, "cuenta_secreta_lt")
    h = SessionHost("cuenta_secreta_lt", storage_dir=tmp_path / "st", check_url="http://127.0.0.1:9/",
                    login_when="never", folder_name=prof.name, http_check=False, max_concurrent=1)
    try:
        assert h._slots.acquire(timeout=1)                 # el único puesto, ocupado
        with pytest.raises(LeaseTimeoutError) as e:
            with h.lease(object(), timeout_s=0):
                pass
        assert "cuenta_secreta_lt" not in str(e.value) and prof.name in str(e.value)
    finally:
        h._slots.release()
        h.close()


def test_cooldown_de_proxypool_nombra_el_alias(tmp_path):
    """Antes: el ``EgressError`` del endpoint fijado en cooldown nombraba la identidad en claro (los otros mensajes de
    ``acquire`` ya usaban ``identity_label``)."""
    import pytest

    from talos.http import EgressError
    _oculta(tmp_path, "cuenta_secreta_px")
    pool = ProxyPool(_eps()[:1])
    ep = pool.acquire("cuenta_secreta_px")
    pool.report(ep, systemic=True)
    with pytest.raises(EgressError) as e:
        pool.acquire("cuenta_secreta_px")
    assert "cuenta_secreta_px" not in str(e.value) and "cooldown" in str(e.value)


# ---- caso real: tres cuentas del mismo sitio con Chromium (hilos y procesos sobre el mismo volumen) ---------------

_CHROMIUM: list = []


def _requiere_chromium():
    import pytest
    if not _CHROMIUM:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                pw.chromium.launch(headless=True).close()
            _CHROMIUM.append(True)
        except Exception:  # noqa: BLE001
            _CHROMIUM.append(False)
    if not _CHROMIUM[0]:
        pytest.skip("Chromium de Playwright no disponible")


def _cfg(storage, **kw):
    import warnings

    from talos.config import Config
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return Config(storage_dir=storage, persist_session_cookies=True, resource_cache_mode="always", **kw)


def _ronda(cfg, base, cuentas, *, login: bool) -> dict:
    """Cada cuenta en SU hilo y con su TalosBrowser (Playwright síncrono es por hilo), todas a la vez sobre el mismo
    storage_dir. Devuelve lo que vio cada una."""
    import threading

    from _multicuenta_sitio import mirar
    from talos.browser import TalosBrowser
    vistos: dict = {}
    barrera = threading.Barrier(len(cuentas))

    def una(nombre):
        try:
            with TalosBrowser(cfg) as nav, nav.context(nombre, identity_wait_s=30) as ctx:
                page = ctx.new_page()
                barrera.wait(30)
                page.goto(base + (f"/login?u={nombre}" if login else "/panel"))
                page.wait_for_load_state("load")
                vistos[nombre] = mirar(page)
        except Exception as exc:  # noqa: BLE001
            vistos[nombre] = {"error": repr(exc)}

    hilos = [threading.Thread(target=una, args=(n,)) for n in cuentas]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(120)
    return vistos


def _propio(visto, nombre):
    return visto == {"panel": nombre, "me": nombre, "ls": nombre, "cookie": f"pref=de-{nombre}", "url": "/panel"}


_CLAVE = "A" * 43 + "="                              # base64 de 32 bytes, sintética


@pytest.mark.parametrize("variante,kw,pedidos_me", [
    ("defecto", {}, 1),
    ("hide_identity", {"hide_identity": True, "seal_key": _CLAVE, "spoof_fingerprint": True}, 1),
    ("shared", {"browser_model": "shared", "seal_key": _CLAVE}, 1),
    ("cache_compartida", {"resource_cache_scope": "shared"}, 2),        # private: una caché compartida no lo guarda
    ("perfil_sellado", {"seal_profile": True, "seal_key": _CLAVE}, 1),  # en Windows no aplica (DPAPI): como defecto
])
def test_tres_cuentas_en_hilos_no_se_ven_entre_si(tmp_path, variante, kw, pedidos_me):
    """Tres cuentas a la vez (hilos) con el mismo storage_dir, la caché de subrecursos encendida (RAM compartida por
    el proceso) y las cookies de sesión persistentes: cada una ve solo lo suyo al iniciar sesión y al volver sin
    iniciar (sesión repuesta del perfil, ``/me.js`` privado servido desde SU caché o pedido de nuevo con SU sesión)."""
    _requiere_chromium()
    from _multicuenta_sitio import sitio_local
    from talos.sealedprofile import applies
    cuentas = ["cuenta_ana", "cuenta_beto", "cuenta_caro"]
    cfg = _cfg(tmp_path / "st", **kw)
    if variante == "perfil_sellado" and applies(cfg):
        pedidos_me = 2              # donde el sellado aplica, la caché de la identidad va en su carpeta en RAM y se
                                    # borra al cerrar (docs/GUIA.md, «Perfil sellado»): la segunda ronda lo pide de nuevo
    with sitio_local() as (sitio, base):
        r1 = _ronda(cfg, base, cuentas, login=True)
        assert all(_propio(r1[n], n) for n in cuentas), r1
        r2 = _ronda(cfg, base, cuentas, login=False)
        assert all(_propio(r2[n], n) for n in cuentas), r2
        for n in cuentas:
            assert sitio.hits[("/me.js", n)] == pedidos_me, dict(sitio.hits)
        assert sitio.hits[("/me.js", "-")] == 0
    if kw.get("hide_identity"):                   # ni las carpetas ni los archivos propios de Talos nombran la cuenta
        raiz = tmp_path / "st"                    # (el historial de Chromium y las cachés guardan lo que mandó el
        for f in raiz.rglob("*"):                 # sitio, que aquí lleva el usuario: es del sitio, no de Talos)
            assert not any(n in f.name for n in cuentas), f
            de_talos = f.parent == raiz or f.name.startswith(".talos") or f.name == "fp.json"
            if de_talos and f.is_file() and f.stat().st_size < 2_000_000:
                datos = f.read_bytes()
                assert not any(n.encode() in datos for n in cuentas), f


def test_dos_procesos_mismo_volumen(tmp_path):
    """Dos «contenedores» con el mismo volumen: el hijo tiene ``ana`` abierta; este proceso no puede abrirla (candado
    del SO, sin esperar) pero sí abre ``beto`` a la vez y no ve nada de ``ana``. Al soltarla el hijo, ``ana`` se abre
    aquí con SU sesión (las cookies de sesión pasan por el volumen, no por la memoria)."""
    _requiere_chromium()
    import multiprocessing

    import pytest

    import _multicuenta_hijo as hijo
    from _multicuenta_sitio import mirar, sitio_local
    from talos.browser import TalosBrowser
    from talos.profilelock import ProfileInUseError
    storage = tmp_path / "st"
    cfg = _cfg(storage)
    mp = multiprocessing.get_context("spawn")
    with sitio_local() as (sitio, base):
        listo, soltar, out = mp.Event(), mp.Event(), mp.Queue()
        p = mp.Process(target=hijo.abrir_y_retener, args=(str(storage), "ana", base, listo, soltar, out,
                                                           {"persist_session_cookies": True,
                                                            "resource_cache_mode": "always"}))
        p.start()
        try:
            assert listo.wait(120)
            tipo, visto_ana = out.get(timeout=30)
            assert tipo == "visto" and _propio(visto_ana, "ana"), visto_ana
            with TalosBrowser(cfg) as nav:
                with pytest.raises(ProfileInUseError):
                    with nav.context("ana", identity_wait_s=0):
                        pass
                with nav.context("beto", identity_wait_s=0) as ctx:
                    page = ctx.new_page()
                    page.goto(base + "/panel")             # sin sesión propia: al inicio de sesión, nada de ana
                    assert page.url.endswith("/login") and "ana" not in page.content()
                    page.goto(base + "/login?u=beto")
                    page.wait_for_load_state("load")
                    assert _propio(mirar(page), "beto")
            soltar.set()
            assert out.get(timeout=60) == ("cerrado", None)
            p.join(60)
            with TalosBrowser(cfg) as nav, nav.context("ana", identity_wait_s=10) as ctx:
                page = ctx.new_page()
                page.goto(base + "/panel")
                page.wait_for_load_state("load")
                assert _propio(mirar(page), "ana")
        finally:
            soltar.set()
            p.join(30)
            if p.is_alive():
                p.terminate()
