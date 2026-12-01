"""Con DPAPI (Windows) los archivos de ``session_cookies._seal`` van atados a su propósito y su contexto, como el
AES (:mod:`talos.seal`). Antes la entropía era fija: el ``.talos_session`` del perfil A copiado al perfil B abría, y B
arrancaba con la sesión de A (medido). Lo mismo con el almacén de la cuenta y con una entrada de ``http_cache``.

Cada caso de copia corre con DPAPI (solo en Windows) y con el AES (simulando la falta de DPAPI, como ``test_seal``):
la regla es que DPAPI ata exactamente lo mismo que el AES. El formato viejo (``TSC1D``, entropía fija) se lee y el
siguiente guardado lo reescribe atado. Y los caminos que copian o mueven un perfil (clon del worker, puestos de la
cuenta, ``hide_identity``, ``export_profile``/``import_profile``, el perfil sellado) siguen como antes o como con el
AES. Sin red salvo 127.0.0.1; las dos últimas pruebas abren Chromium real."""
from __future__ import annotations

import contextlib
import http.server
import json
import logging
import os
import threading
from dataclasses import replace

import pytest
from _fake_pw import FakeContext, browser_with
from _http_ctx import HttpContext, login_http
from _login_site import Sitio, servir

from talos import seal as SEAL
from talos import session_cookies as S
from talos.account import AccountSnapshot, SessionHost, _AccountStore
from talos.browser import profile_path_for
from talos.concurrent import _seed_worker_profile
from talos.config import Config
from talos.cookiesession import TalosSession
from talos.httpcache import HttpCache
from talos.session import export_profile, import_profile
from talos.session_cookies import SessionFileError

SECRETO = "cookie-sintetica-dpapi-NO-DEBE-FILTRARSE-41d7"
_ENTROPIA_V1 = b"TalosBrowser/session-cookies/v1"       # la fija de antes (literal: no depende de la constante)
solo_windows = pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")


@pytest.fixture(autouse=True)
def _migracion_consciente(monkeypatch):
    """i1: por defecto un TSC1D no abre; estas pruebas miden lo que pasa cuando el dueño lo admite (``=0``)."""
    monkeypatch.setenv("TALOS_DPAPI_REJECT_V1", "0")


@pytest.fixture(params=["dpapi", "aes"])
def modo(request, monkeypatch):
    """``dpapi``: Windows tal cual (se omite en los demás SO). ``aes``: sin DPAPI y con clave, como en Linux."""
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)
    if request.param == "dpapi":
        if os.name != "nt":
            pytest.skip("DPAPI solo existe en Windows")
    else:
        monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
        monkeypatch.setattr(SEAL, "_AVISADOS", set())
        monkeypatch.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    return request.param


@pytest.fixture
def talos_log():
    """El logger ``talos`` no propaga al raíz: se captura aparte."""
    import io
    lg = logging.getLogger("talos")
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setLevel(logging.DEBUG)
    old = lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    yield buf
    lg.removeHandler(h)
    lg.setLevel(old)


def _magia(modo: str) -> bytes:
    return b"TSC2D" if modo == "dpapi" else b"TSK1"


def _cookie(name="sesion", value=SECRETO, **kw):
    c = {"name": name, "value": value, "domain": "127.0.0.1", "path": "/", "expires": -1, "httpOnly": True,
         "secure": False, "sameSite": "Lax"}
    c.update(kw)
    return c


def _rec(**kw):
    return [{"cookie": _cookie(**kw), "seen_at": S._now()}]


def _snap(valor=SECRETO):
    return AccountSnapshot(records=({"name": "sid", "value": valor, "domain": "127.0.0.1", "path": "/",
                                     "expires": -1},), rev=1, epoch=1)


def _guardar(c, clave_entrada, cuerpo=b"CUERPO-PRIVADO-123"):
    return c.guardar(clave_entrada, url="http://ejemplo.invalid/privado", cuerpo=cuerpo, headers={}, etag='"1"',
                     last_modified=None, vary={})


def _a_v1(raw: bytes, *, purpose: str, context: str) -> bytes:
    """El mismo contenido en el formato de antes del atado: ``TSC1D`` + DPAPI con la entropía fija."""
    return b"TSC1D" + S._dpapi(S._unseal(raw, purpose=purpose, context=context), protect=True,
                               entropy=_ENTROPIA_V1)


# ---- la entropía -------------------------------------------------------------------------------------------------
def test_la_entropia_separa_proposito_y_contexto_sin_ambiguedad():
    e = S._entropia
    pares = [("ab", "c"), ("a", "bc"), ("a\0b", "c"), ("a", "b\0c"), ("session-cookies", ""),
             ("session-cookies", "x"), ("account", "x"), ("http-cache", "x")]
    assert len({e(p, c) for p, c in pares}) == len(pares)
    assert e("account", "x") == e("account", "x")
    assert not e("session-cookies", "").startswith(_ENTROPIA_V1)    # nunca la fija de antes


# ---- copias entre identidades: con DPAPI, igual que con el AES -------------------------------------------------
def test_sesion_de_a_copiada_en_b_no_se_repone(modo, tmp_path, talos_log):
    a, b = tmp_path / "cuenta_a", tmp_path / "cuenta_b"
    a.mkdir()
    b.mkdir()
    S.write_records(a, _rec())
    raw = (a / S.SESSION_FILE).read_bytes()
    assert raw.startswith(_magia(modo)) and SECRETO.encode() not in raw
    (b / S.SESSION_FILE).write_bytes(raw)                              # el archivo de A puesto en B
    ctx = FakeContext()
    counts = S.SessionCookieKeeper(b, "cuenta_b", max_age_s=None).restore(ctx)
    assert counts["restored"] == 0 and not ctx.jar                    # sin sesión, nunca la de otra
    log = talos_log.getvalue()
    assert "session_restore_unreadable" in log and "otra identidad" in log and SECRETO not in log
    with pytest.raises(SessionFileError, match="otra identidad"):
        S.read_records(b)
    assert S.read_records(a)[0]["cookie"]["value"] == SECRETO        # en su carpeta sigue abriendo


def test_sesion_de_a_copiada_en_b_por_el_navegador(modo, tmp_path):
    """El mismo caso por ``TalosBrowser.context`` (contexto falso): B abre sin la cookie y A la repone."""
    cfg = Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, resource_cache=None,
                 persist_session_cookies=True)
    br = browser_with(cfg)
    vistos = {}
    for ident, jar in (("cuenta_a", [_cookie()]), ("cuenta_b", [])):
        br._pw.chromium.factory = lambda jar=jar: FakeContext(jar=list(jar))
        with br.context(ident):
            pass
    (tmp_path / "cuenta_b" / S.SESSION_FILE).write_bytes((tmp_path / "cuenta_a" / S.SESSION_FILE).read_bytes())
    br._pw.chromium.factory = FakeContext
    for ident in ("cuenta_b", "cuenta_a"):
        with br.context(ident) as ctx:
            vistos[ident] = sorted(c["name"] for c in ctx.cookies())
    assert vistos == {"cuenta_b": [], "cuenta_a": ["sesion"]}


def test_almacen_de_cuenta_de_a_copiado_en_b_queda_vacio(modo, tmp_path, caplog):
    a = _AccountStore(tmp_path / "a", "cuenta_a")
    a.transact(lambda cur: _snap())
    raw = a.path.read_bytes()
    assert raw.startswith(_magia(modo)) and SECRETO.encode() not in raw
    b = _AccountStore(tmp_path / "b", "cuenta_b")
    b.folder.mkdir()
    b.path.write_bytes(raw)                                            # el almacén de A en la carpeta de B
    caplog.set_level(logging.WARNING, logger="talos.account")
    assert b.read() == AccountSnapshot()
    assert "otra identidad" in caplog.text and SECRETO not in caplog.text
    assert a.read().records[0]["value"] == SECRETO


def test_un_blob_no_pasa_por_otro_proposito_con_el_mismo_contexto(modo, tmp_path):
    """El almacén de la cuenta «x» puesto como ``.talos_session`` de la carpeta «x»: mismo contexto, otro propósito."""
    st = _AccountStore(tmp_path / "x", "x")
    st.transact(lambda cur: _snap())
    (tmp_path / "x" / S.SESSION_FILE).write_bytes(st.path.read_bytes())
    with pytest.raises(SessionFileError):
        S.read_records(tmp_path / "x")


def test_entrada_de_cache_copiada_con_otro_nombre_no_abre(modo, tmp_path):
    c = HttpCache(tmp_path / "hc")
    ka, kb = "a" * 64, "b" * 64
    assert _guardar(c, ka) and _guardar(c, kb, b"OTRO-CUERPO")
    assert (tmp_path / "hc" / f"{ka}.meta").read_bytes().startswith(_magia(modo))
    for ext in ("meta", "body"):                                       # la entrada de A puesta como la de B
        (tmp_path / "hc" / f"{kb}.{ext}").write_bytes((tmp_path / "hc" / f"{ka}.{ext}").read_bytes())
    assert c.buscar(kb) is None
    # El campo «clave» de los metadatos ya lo frenaba; el atado frena también el cuerpo suelto (lo de A no se abre
    # como el archivo de B, aunque nadie mirara su sha256).
    assert c._leer(tmp_path / "hc" / f"{kb}.body") is None
    assert c.cuerpo(ka, c.buscar(ka)) == b"CUERPO-PRIVADO-123"


def test_talos_session_save_ata_lo_mismo_que_su_aes(modo, tmp_path):
    """``TalosSession.save`` va a la ruta que elige el usuario y su AES solo ata el propósito (sin contexto): con
    DPAPI tampoco se ata la ruta. Movido a otra carpeta y con otro nombre, abre igual con los dos."""
    s = TalosSession([{"name": "SID", "value": SECRETO, "domain": "127.0.0.1", "path": "/"}])
    r1 = tmp_path / "a" / "s.talos"
    s.save(r1)
    raw = r1.read_bytes()
    assert raw.startswith(b"TSS1D" if modo == "dpapi" else b"TSK1")
    r2 = tmp_path / "b" / "otra.talos"
    r2.parent.mkdir()
    r2.write_bytes(raw)
    assert TalosSession.load(r2).get("SID") == SECRETO


# ---- el formato viejo (TSC1D): se lee y el siguiente guardado lo ata ---------------------------------------------
@solo_windows
def test_sesion_tsc1d_vieja_se_repone_y_al_guardar_queda_atada(tmp_path, monkeypatch):
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec())
    viejo = _a_v1((prof / S.SESSION_FILE).read_bytes(), purpose="session-cookies", context="id1")
    (prof / S.SESSION_FILE).write_bytes(viejo)
    k = S.SessionCookieKeeper(prof, "id1", max_age_s=None)
    ctx = FakeContext()
    assert k.restore(ctx)["restored"] == 1                            # al actualizar no se pierde la sesión
    k.save(ctx)
    raw = (prof / S.SESSION_FILE).read_bytes()
    assert raw.startswith(b"TSC2D") and S.read_records(prof)[0]["cookie"]["value"] == SECRETO
    otra = tmp_path / "id2"
    otra.mkdir()
    (otra / S.SESSION_FILE).write_bytes(raw)                          # ya atada: en otra carpeta no abre
    with pytest.raises(SessionFileError, match="otra identidad"):
        S.read_records(otra)


@solo_windows
def test_residuo_una_copia_tsc1d_de_otra_identidad_abre_hasta_que_se_guarda(tmp_path, monkeypatch):
    """Comportamiento documentado: el formato viejo no lleva a quién pertenece, así que una copia vieja
    de A en B abre en B; el primer guardado de B la deja atada a B (con lo que B tenga en ese momento)."""
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    a, b = tmp_path / "cuenta_a", tmp_path / "cuenta_b"
    a.mkdir()
    b.mkdir()
    S.write_records(a, _rec())
    (b / S.SESSION_FILE).write_bytes(_a_v1((a / S.SESSION_FILE).read_bytes(), purpose="session-cookies",
                                           context="cuenta_a"))
    assert S.read_records(b)[0]["cookie"]["value"] == SECRETO         # el residuo
    S.write_records(b, _rec(value="propia-de-b"))
    assert (b / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    (a / S.SESSION_FILE).write_bytes((b / S.SESSION_FILE).read_bytes())
    with pytest.raises(SessionFileError):
        S.read_records(a)


@solo_windows
def test_almacen_y_cache_tsc1d_viejos_se_leen_y_se_reescriben_atados(tmp_path, monkeypatch):
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    st = _AccountStore(tmp_path / "a", "cuenta_a")
    st.transact(lambda cur: _snap())
    st.path.write_bytes(_a_v1(st.path.read_bytes(), purpose="account", context="cuenta_a"))
    assert st.read().records[0]["value"] == SECRETO
    st.transact(lambda cur: replace(cur, rev=cur.rev + 1))
    assert st.path.read_bytes().startswith(b"TSC2D") and st.read().rev == 2

    c = HttpCache(tmp_path / "hc")
    ka = "a" * 64
    assert _guardar(c, ka)
    for ext in ("meta", "body"):
        p = tmp_path / "hc" / f"{ka}.{ext}"
        p.write_bytes(_a_v1(p.read_bytes(), purpose="http-cache", context=p.name))
    assert c.cuerpo(ka, c.buscar(ka)) == b"CUERPO-PRIVADO-123"
    assert _guardar(c, ka, b"NUEVO")
    assert all((tmp_path / "hc" / f"{ka}.{ext}").read_bytes().startswith(b"TSC2D") for ext in ("meta", "body"))


# ---- caminos que copian o mueven un perfil o su almacén --------------------------------------------------------
def test_clon_del_worker_sigue_con_la_sesion_de_su_base(modo, tmp_path):
    base = tmp_path / "id1"
    (base / "Default").mkdir(parents=True)
    (base / "Default" / "Preferences").write_text("{}")
    S.write_records(base, _rec())
    _seed_worker_profile(tmp_path, "id1", "id1#w1")
    w = tmp_path / "id1#w1"
    assert (w / "Default" / "Preferences").is_file()
    if modo == "dpapi":     # re-sellado para el clon: el worker repone la sesión de su base, como antes del atado
        assert (w / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
        assert S.read_records(w)[0]["cookie"]["value"] == SECRETO
    else:                   # con el AES no se re-sella (como hasta ahora): el worker no la abre y guarda la suya
        with pytest.raises(SessionFileError, match="otra identidad"):
            S.read_records(w)
    assert S.read_records(base)[0]["cookie"]["value"] == SECRETO
    assert not list(tmp_path.glob("*.tmp-*")) and not list(w.glob(".talos_session.*.tmp"))


@solo_windows
def test_clon_del_worker_desde_una_base_tsc1d_y_con_hide_identity(tmp_path, monkeypatch):
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    cfg = Config(storage_dir=tmp_path, hide_identity=True)
    base = profile_path_for(cfg, "id1")
    base.mkdir(parents=True)
    S.write_records(base, _rec())
    (base / S.SESSION_FILE).write_bytes(_a_v1((base / S.SESSION_FILE).read_bytes(), purpose="session-cookies",
                                              context=base.name))
    _seed_worker_profile(tmp_path, "id1", "id1#w1", config=cfg)
    w = profile_path_for(cfg, "id1#w1")
    assert w.name.startswith("h_") and w != base
    assert (w / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")        # el viejo de la base sale atado al clon
    assert S.read_records(w)[0]["cookie"]["value"] == SECRETO


def test_hide_identity_repone_la_sesion_en_su_carpeta_derivada(modo, tmp_path):
    cfg = Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, resource_cache=None,
                 persist_session_cookies=True, hide_identity=True)
    br = browser_with(cfg)
    br._pw.chromium.factory = lambda: FakeContext(jar=[_cookie()])
    with br.context("id1"):
        pass
    br._pw.chromium.factory = FakeContext
    with br.context("id1") as ctx:
        nombres = sorted(c["name"] for c in ctx.cookies())
    prof = profile_path_for(cfg, "id1")
    assert nombres == ["sesion"]
    assert prof.name.startswith("h_") and (prof / S.SESSION_FILE).read_bytes().startswith(_magia(modo))


class _NavFalso:
    """Lo que SessionHost usa de TalosBrowser: ``profile_dir`` y ``context`` con el candado de perfil de verdad."""
    def __init__(self, storage):
        self.storage = storage
        self.abiertos = []

    def profile_dir(self, identity):
        return self.storage / identity

    def context(self, identity, identity_wait_s=0):
        from talos.profilelock import ProfileLock

        @contextlib.contextmanager
        def _cm():
            lk = ProfileLock(self.profile_dir(identity), identity).acquire(identity_wait_s)
            self.abiertos.append(identity)
            try:
                yield HttpContext()
            finally:
                lk.release()
        return _cm()


def _dato(ctx, base):
    p = ctx.new_page()
    p.goto(base + "/dato")
    return "DATO-42" in p.content()


def test_puestos_de_la_cuenta_leen_el_almacen_atado_a_su_nombre(modo, tmp_path):
    """Los puestos ``<carpeta>#s<i>`` no copian nada: todos leen el almacén de la cuenta (atado a su nombre). Otro
    dueño de la misma cuenta (como otro proceso) lo abre sin volver a iniciar sesión."""
    sitio = Sitio()
    with servir(sitio) as base:
        kw = dict(storage_dir=tmp_path, check_url=base + "/panel", login_when="url:/login", login=login_http(base))
        host = SessionHost("cuenta", max_concurrent=2, **kw)
        otro = SessionHost("cuenta", max_concurrent=3, **kw)
        try:
            nav = _NavFalso(tmp_path)
            with host.lease(nav) as a, host.lease(nav) as b:
                assert sorted(nav.abiertos) == ["cuenta#s0", "cuenta#s1"]
                assert _dato(a.ctx, base) and _dato(b.ctx, base)
            assert host._store.path.read_bytes().startswith(_magia(modo))
            with otro.lease(HttpContext()) as ls:
                assert _dato(ls.ctx, base)
        finally:
            host.close()
            otro.close()
    assert sitio.inicios == 1


def test_export_import_de_la_sesion(modo, tmp_path):
    """Con el mismo nombre en otro ``storage_dir`` abre (como antes); con otro nombre, ahora también: el manifiesto
    dice la carpeta de origen e ``import_profile`` la re-sella (antes no abría, con DPAPI ni con el AES)."""
    prof = tmp_path / "s1" / "id1"
    prof.mkdir(parents=True)
    (prof / "Preferences").write_text("{}")
    S.write_records(prof, _rec())
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    misma = import_profile(tmp_path / "s2", "id1", z)
    assert S.read_records(misma)[0]["cookie"]["value"] == SECRETO
    otra = import_profile(tmp_path / "s2", "id2", z)
    assert (otra / "Preferences").is_file()
    assert S.read_records(otra)[0]["cookie"]["value"] == SECRETO
    (misma / S.SESSION_FILE).write_bytes((otra / S.SESSION_FILE).read_bytes())    # y quedó atada a id2
    with pytest.raises(SessionFileError, match="otra identidad"):
        S.read_records(misma)


@solo_windows
def test_perfil_sellado_no_copia_un_tsc2d(tmp_path, monkeypatch):
    """``sealedprofile._resellar_sesion`` re-sella solo un AES; un DPAPI (atado o no) no se copia, como antes. (Con
    DPAPI ``seal_profile`` no aplica: este camino solo corre fuera de Windows.)"""
    from talos.sealedprofile import _resellar_sesion
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    src, dst = tmp_path / "id1", tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    S.write_records(src, _rec())
    assert _resellar_sesion(src, dst, SEAL.coerce_key(SEAL.generate_key()), "id1#w1") is False
    assert not (dst / S.SESSION_FILE).exists()


# ---- Chromium real -----------------------------------------------------------------------------------------------
def _chromium_ok() -> bool:
    if os.name != "nt":
        return False
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


@contextlib.contextmanager
def _servidor():
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            body = b"ok"
            self.send_response(200)
            if self.path.startswith("/poner"):
                self.send_header("Set-Cookie", f"sesion={SECRETO}; Path=/; HttpOnly")
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    hilo = threading.Thread(target=srv.serve_forever, daemon=True)
    hilo.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(not _chromium_ok(), reason="Windows con Chromium de Playwright")
def test_real_copia_en_otra_cuenta_no_entra_y_el_worker_si(tmp_path, monkeypatch):
    from talos.browser import TalosBrowser
    from talos.config import Headless
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    cfg = Config(headless=Headless.NEW, storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0,
                 persist_session_cookies=True)
    vistos = {}
    with _servidor() as base:
        with TalosBrowser(cfg) as nav:
            with nav.context("cuenta_a") as ctx:
                ctx.new_page().goto(base + "/poner")
        raw = (tmp_path / "cuenta_a" / S.SESSION_FILE).read_bytes()
        assert raw.startswith(b"TSC2D") and SECRETO.encode() not in raw
        (tmp_path / "cuenta_b").mkdir()
        (tmp_path / "cuenta_b" / S.SESSION_FILE).write_bytes(raw)       # copia de otro perfil
        _seed_worker_profile(tmp_path, "cuenta_a", "cuenta_a#w1")
        with TalosBrowser(cfg) as nav:
            for ident in ("cuenta_b", "cuenta_a#w1", "cuenta_a"):
                with nav.context(ident) as ctx:
                    vistos[ident] = [c["value"] for c in ctx.cookies() if c["name"] == "sesion"]
    assert vistos == {"cuenta_b": [], "cuenta_a#w1": [SECRETO], "cuenta_a": [SECRETO]}
    assert json.loads(S._unseal((tmp_path / "cuenta_a#w1" / S.SESSION_FILE).read_bytes(),
                                context="cuenta_a#w1"))["version"] == 1
