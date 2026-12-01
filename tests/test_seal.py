"""Sellado portable sin DPAPI (:mod:`talos.seal`): AES-256-GCM con versión y AAD que ata cada archivo a su uso y su
identidad, clave de ``Config.seal_key`` / ``TALOS_SEAL_KEY`` / ``TALOS_SEAL_KEY_FILE``, migración desde el claro,
qué pasa sin clave (como antes, con aviso, y sin bajar al claro lo ya sellado) y que la clave no sale en ningún lado.

En Windows se simula la falta de DPAPI (``talos.seal.has_dpapi``), como las pruebas de ``webstorage``; en Linux no
hace falta (no hay DPAPI). Todo local y sin navegador (contexto falso de ``_fake_pw``)."""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import pickle
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
from _fake_pw import FakeContext, browser_with

from talos import seal as SEAL
from talos import session_cookies as S
from talos import webstorage as W
from talos.account import AccountSnapshot, SessionHost, _AccountStore
from talos.config import Config
from talos.cookiesession import TalosSession
from talos.httpcache import HttpCache, con_clave
from talos.session_cookies import SessionFileError

SECRETO = "cookie-sintetica-NO-DEBE-FILTRARSE-7c1e"
RAIZ = Path(__file__).resolve().parent.parent


@pytest.fixture
def sin_dpapi(monkeypatch):
    """Como en Linux: sin DPAPI y sin clave en el entorno (cada prueba pone la suya)."""
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)
    monkeypatch.setattr(SEAL, "_AVISADOS", set())
    return monkeypatch


@pytest.fixture
def talos_log():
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


def _cookie(name="sesion", value=SECRETO, **kw):
    c = {"name": name, "value": value, "domain": "127.0.0.1", "path": "/", "expires": -1, "httpOnly": True,
         "secure": False, "sameSite": "Lax"}
    c.update(kw)
    return c


def _rec(**kw):
    return [{"cookie": _cookie(**kw), "seen_at": S._now()}]


# ---- el formato ------------------------------------------------------------------------------------------------
def test_ida_y_vuelta_y_cabecera():
    k = SEAL.coerce_key(SEAL.generate_key())
    blob = SEAL.seal_aes(b"dato", k, purpose="p", context="c")
    assert blob[:4] == b"TSK1" and blob[4] == 1 and blob[5:13] == k.kid
    assert len(blob) == 4 + 1 + 8 + 8 + 12 + len(b"dato") + 16
    assert SEAL.open_aes(blob, k, purpose="p", context="c") == b"dato"
    assert SEAL.seal_aes(b"dato", k, purpose="p", context="c") != blob        # nonce nuevo cada vez


def test_clave_equivocada_identidad_ajena_uso_ajeno_y_sin_clave():
    k1, k2 = SEAL.coerce_key(SEAL.generate_key()), SEAL.coerce_key(SEAL.generate_key())
    blob = SEAL.seal_aes(b"x", k1, purpose="session-cookies", context="cuenta_a")
    with pytest.raises(SessionFileError, match="otra clave"):
        SEAL.open_aes(blob, k2, purpose="session-cookies", context="cuenta_a")
    with pytest.raises(SessionFileError, match="otra identidad"):
        SEAL.open_aes(blob, k1, purpose="session-cookies", context="cuenta_b")
    with pytest.raises(SessionFileError, match="otra identidad"):
        SEAL.open_aes(blob, k1, purpose="account", context="cuenta_a")
    with pytest.raises(SessionFileError, match="no hay clave"):
        SEAL.open_aes(blob, None, purpose="session-cookies", context="cuenta_a")


def test_la_atadura_en_claro_no_basta_la_decide_el_aad():
    """Reescribir la atadura visible con la de otra identidad no engaña: la etiqueta GCM cubre la cabecera y el
    propósito/contexto completos."""
    k = SEAL.coerce_key(SEAL.generate_key())
    blob = bytearray(SEAL.seal_aes(b"x", k, purpose="p", context="a"))
    blob[13:21] = SEAL._atadura("p", "b")
    with pytest.raises(SessionFileError, match="alterado"):
        SEAL.open_aes(bytes(blob), k, purpose="p", context="b")


@pytest.mark.parametrize("corte", [0, 3, 10, 33, 36, 40, -1, -16])
def test_truncado(corte):
    k = SEAL.coerce_key(SEAL.generate_key())
    blob = SEAL.seal_aes(b"contenido de la sesion", k, purpose="p")
    with pytest.raises(SessionFileError):
        SEAL.open_aes(blob[:corte], k, purpose="p")


def test_alterado_y_version_desconocida():
    k = SEAL.coerce_key(SEAL.generate_key())
    blob = bytearray(SEAL.seal_aes(b"contenido", k, purpose="p"))
    blob[-20] ^= 0x01
    with pytest.raises(SessionFileError, match="alterado"):
        SEAL.open_aes(bytes(blob), k, purpose="p")
    blob = bytearray(SEAL.seal_aes(b"contenido", k, purpose="p"))
    blob[4] = 9
    with pytest.raises(SessionFileError, match="versión"):
        SEAL.open_aes(bytes(blob), k, purpose="p")


# ---- la clave --------------------------------------------------------------------------------------------------
def test_formas_de_la_clave():
    crudo = os.urandom(32)
    b64 = base64.b64encode(crudo).decode()
    ref = SEAL.SealKey(crudo)
    assert SEAL.coerce_key(crudo) == ref
    assert SEAL.coerce_key(b64) == ref
    assert SEAL.coerce_key(b64 + "\n") == ref
    assert SEAL.coerce_key(base64.urlsafe_b64encode(crudo).decode().rstrip("=")) == ref
    assert SEAL.coerce_key(b64.encode()) == ref
    assert SEAL.coerce_key(None) is None and SEAL.coerce_key("") is None
    for malo in ("corta", base64.b64encode(os.urandom(16)).decode(), os.urandom(31), 42):
        with pytest.raises(SEAL.SealKeyError):
            SEAL.coerce_key(malo)


def test_orden_de_las_fuentes(sin_dpapi, tmp_path):
    a, b, c = (SEAL.generate_key() for _ in range(3))
    arch = tmp_path / "clave"
    arch.write_text(c + "\n")                                     # como `openssl rand -base64 32 > clave`
    sin_dpapi.setenv(SEAL.ENV_KEY_FILE, str(arch))
    assert SEAL.resolve_key() == SEAL.coerce_key(c)
    sin_dpapi.setenv(SEAL.ENV_KEY, b)
    assert SEAL.resolve_key() == SEAL.coerce_key(b)
    assert SEAL.resolve_key(a) == SEAL.coerce_key(a)
    arch.write_bytes(crudo := os.urandom(32))                      # 32 bytes crudos (head -c 32 /dev/urandom)
    sin_dpapi.delenv(SEAL.ENV_KEY)
    assert SEAL.resolve_key() == SEAL.SealKey(crudo)
    sin_dpapi.delenv(SEAL.ENV_KEY_FILE)
    assert SEAL.resolve_key() is None


def test_clave_mal_configurada_es_un_error_claro_y_no_cae_al_claro(sin_dpapi, tmp_path):
    sin_dpapi.setenv(SEAL.ENV_KEY_FILE, str(tmp_path / "no-existe"))   # secreto no montado
    with pytest.raises(SEAL.SealKeyError, match="TALOS_SEAL_KEY_FILE"):
        SEAL.resolve_key()
    with pytest.raises(SEAL.SealKeyError):
        S.write_records(tmp_path / "p", _rec())
    assert not (tmp_path / "p" / S.SESSION_FILE).exists()               # nada en claro
    (tmp_path / "vacia").write_bytes(b"")
    sin_dpapi.setenv(SEAL.ENV_KEY_FILE, str(tmp_path / "vacia"))
    with pytest.raises(SEAL.SealKeyError, match="vacío"):
        SEAL.resolve_key()
    with pytest.raises(ValueError):
        Config(seal_key="no-es-una-clave")


# ---- .talos_session ----------------------------------------------------------------------------------------------
def test_sesion_sellada_ida_y_vuelta(sin_dpapi, tmp_path):
    sin_dpapi.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec())
    raw = (prof / S.SESSION_FILE).read_bytes()
    assert raw.startswith(b"TSK1") and SECRETO.encode() not in raw and b"sesion" not in raw
    if os.name != "nt":
        assert ((prof / S.SESSION_FILE).stat().st_mode & 0o777) == 0o600
    assert S.read_records(prof)[0]["cookie"]["value"] == SECRETO


def test_sesion_de_otra_identidad_no_se_repone(sin_dpapi, tmp_path, talos_log):
    sin_dpapi.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    a, b = tmp_path / "cuenta_a", tmp_path / "cuenta_b"
    a.mkdir()
    b.mkdir()
    S.write_records(a, _rec())
    (b / S.SESSION_FILE).write_bytes((a / S.SESSION_FILE).read_bytes())   # el archivo de A puesto en B
    ctx = FakeContext()
    counts = S.SessionCookieKeeper(b, "cuenta_b", max_age_s=None).restore(ctx)
    assert counts["restored"] == 0 and not ctx.jar
    assert "session_restore_unreadable" in talos_log.getvalue() and "otra identidad" in talos_log.getvalue()
    assert SECRETO not in talos_log.getvalue()


def test_sesion_con_clave_cambiada_queda_ausente_con_aviso_y_se_resella(sin_dpapi, tmp_path, talos_log):
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec(), key=SEAL.generate_key())
    nueva = SEAL.generate_key()
    k = S.SessionCookieKeeper(prof, "id1", max_age_s=None, seal_key=nueva)
    ctx = FakeContext()
    assert k.restore(ctx)["restored"] == 0 and not ctx.jar              # RN-02: ausente, nunca inventada
    assert "otra clave" in talos_log.getvalue()
    ctx.jar = {S.cookie_key(c): c for c in [_cookie(value="renovada")]}  # se volvió a iniciar sesión
    k.save(ctx)
    assert S.read_records(prof, key=nueva)[0]["cookie"]["value"] == "renovada"


def test_sesion_truncada_queda_ausente(sin_dpapi, tmp_path, talos_log):
    sin_dpapi.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec())
    p = prof / S.SESSION_FILE
    p.write_bytes(p.read_bytes()[:-7])
    ctx = FakeContext()
    assert S.SessionCookieKeeper(prof, "id1", max_age_s=None).restore(ctx)["restored"] == 0
    assert "alterado o truncado" in talos_log.getvalue()


def test_migracion_desde_claro(sin_dpapi, tmp_path):
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec())                                     # sin clave: como antes, en claro
    assert (prof / S.SESSION_FILE).read_bytes().startswith(b"TSC1P")
    sin_dpapi.setenv(SEAL.ENV_KEY, SEAL.generate_key())               # se configura la clave
    k = S.SessionCookieKeeper(prof, "id1", max_age_s=None)
    ctx = FakeContext()
    assert k.restore(ctx)["restored"] == 1                             # lo viejo se sigue leyendo
    k.save(ctx)
    raw = (prof / S.SESSION_FILE).read_bytes()
    assert raw.startswith(b"TSK1") and SECRETO.encode() not in raw   # y se resella al guardar


def test_sin_clave_como_antes_con_un_aviso(sin_dpapi, tmp_path, talos_log):
    for n in ("a", "b"):
        (tmp_path / n).mkdir()
        S.write_records(tmp_path / n, _rec())
        assert (tmp_path / n / S.SESSION_FILE).read_bytes().startswith(b"TSC1P")
    assert talos_log.getvalue().count("seal_plaintext") == 1           # un aviso por proceso y uso
    assert "TALOS_SEAL_KEY" in talos_log.getvalue()


def test_sin_clave_no_se_baja_al_claro_lo_sellado(sin_dpapi, tmp_path):
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec(), key=SEAL.generate_key())
    antes = (prof / S.SESSION_FILE).read_bytes()
    with pytest.raises(SessionFileError, match="no se reescribe en claro"):
        S.write_records(prof, _rec(value="otra"))
    assert (prof / S.SESSION_FILE).read_bytes() == antes               # el sellado queda para cuando vuelva la clave
    assert [p.name for p in prof.iterdir()] == [S.SESSION_FILE]        # sin temporales


def test_config_seal_key_llega_al_perfil(sin_dpapi, tmp_path):
    clave = SEAL.generate_key()
    cfg = Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, persist_session_cookies=True, seal_key=clave)
    assert clave not in repr(cfg)
    br = browser_with(cfg)
    br._pw.chromium.factory = lambda: FakeContext(jar=[_cookie()])
    with br.context("id1"):
        pass
    p = tmp_path / "id1" / S.SESSION_FILE
    assert p.read_bytes().startswith(b"TSK1")
    assert S.read_records(tmp_path / "id1", key=clave)[0]["cookie"]["value"] == SECRETO
    holder = {}

    def fabrica():
        holder["ctx"] = FakeContext()
        return holder["ctx"]
    br._pw.chromium.factory = fabrica
    with br.context("id1") as ctx:
        assert [c["value"] for c in ctx.cookies()] == [SECRETO]         # repuesta al reabrir


def test_recrear_el_proceso_con_el_mismo_volumen_y_el_secreto(tmp_path):
    """Lo que hace Docker al recrear el contenedor: otro proceso, la misma carpeta y el secreto montado en un
    archivo (``TALOS_SEAL_KEY_FILE``). La sesión vuelve; sin el secreto queda ausente con aviso y no se pisa."""
    secreto = tmp_path / "run_secrets_talos_seal_key"
    secreto.write_text(SEAL.generate_key() + "\n")
    vol = tmp_path / "data"
    guion = (
        "import sys, talos.seal as SEAL\n"
        "SEAL.has_dpapi = lambda: False\n"
        "from talos import session_cookies as S\n"
        "from _fake_pw import FakeContext\n"
        "prof = sys.argv[2]\n"
        "k = S.SessionCookieKeeper(prof, 'id1', max_age_s=None)\n"
        "if sys.argv[1] == 'guardar':\n"
        "    import os; os.makedirs(prof, exist_ok=True)\n"
        "    k.save(FakeContext(jar=[{'name': 's', 'value': 'v-123', 'domain': 'a.test', 'path': '/', 'expires': -1}]))\n"
        "else:\n"
        "    ctx = FakeContext(); print(k.restore(ctx)['restored'], [c['value'] for c in ctx.cookies()])\n"
        "    try:\n"
        "        k.save(FakeContext(jar=[{'name': 's', 'value': 'otra', 'domain': 'a.test', 'path': '/', 'expires': -1}]))\n"
        "    except Exception as e: print('save:', type(e).__name__)\n")

    def correr(*args, con_secreto=True):
        env = {k: v for k, v in os.environ.items() if not k.startswith("TALOS_SEAL")}
        env["PYTHONPATH"] = os.pathsep.join([str(RAIZ), str(RAIZ / "tests")])
        if con_secreto:
            env[SEAL.ENV_KEY_FILE] = str(secreto)
        r = subprocess.run([sys.executable, "-c", guion, *args], capture_output=True, text=True, env=env,
                           cwd=str(tmp_path), timeout=120)
        assert r.returncode == 0, r.stderr[-2000:]
        return r.stdout.strip(), r.stderr
    correr("guardar", str(vol / "id1"))
    sellado = (vol / "id1" / S.SESSION_FILE).read_bytes()
    assert sellado.startswith(b"TSK1") and b"v-123" not in sellado
    out, err = correr("leer", str(vol / "id1"), con_secreto=False)       # contenedor recreado SIN el secreto
    assert out.splitlines() == ["0 []", "save: SessionFileError"]
    assert "no hay clave de sellado" in err
    assert (vol / "id1" / S.SESSION_FILE).read_bytes() == sellado       # nada se perdió en silencio
    out, _ = correr("leer", str(vol / "id1"))                            # con el secreto: vuelve
    assert out.splitlines()[0] == "1 ['v-123']"


def test_export_import_del_perfil_sellado(sin_dpapi, tmp_path):
    """El zip lleva la sesión sellada tal cual: abre donde esté la misma clave e importada con el mismo nombre de
    identidad; con otro nombre se re-sella con la clave para la carpeta nueva (antes no abría)."""
    from talos.session import export_profile, import_profile
    clave = SEAL.generate_key()
    sin_dpapi.setenv(SEAL.ENV_KEY, clave)
    (tmp_path / "a" / "id1").mkdir(parents=True)
    S.write_records(tmp_path / "a" / "id1", _rec())
    z = export_profile(tmp_path / "a", "id1", tmp_path / "p.zip", include_session=True)
    import zipfile
    with zipfile.ZipFile(z) as zz:
        assert SECRETO.encode() not in zz.read(S.SESSION_FILE)
    import_profile(tmp_path / "b", "id1", z)
    assert S.read_records(tmp_path / "b" / "id1")[0]["cookie"]["value"] == SECRETO
    import_profile(tmp_path / "b", "otra", z)
    assert S.read_records(tmp_path / "b" / "otra")[0]["cookie"]["value"] == SECRETO
    sin_dpapi.setenv(SEAL.ENV_KEY, SEAL.generate_key())                # otra máquina con otra clave
    with pytest.raises(SessionFileError, match="otra clave"):
        S.read_records(tmp_path / "b" / "id1")


# ---- .talos_account ------------------------------------------------------------------------------------------------
def _snap(valor=SECRETO):
    return AccountSnapshot(records=({"name": "sid", "value": valor, "domain": "127.0.0.1", "path": "/",
                                     "expires": -1},), rev=1, epoch=1)


def test_almacen_de_cuenta_sellado_y_atado_a_su_nombre(sin_dpapi, tmp_path, caplog):
    clave = SEAL.coerce_key(SEAL.generate_key())
    a = _AccountStore(tmp_path / "a", "cuenta_a", clave)
    a.transact(lambda cur: _snap())
    raw = a.path.read_bytes()
    assert raw.startswith(b"TSK1") and SECRETO.encode() not in raw
    assert a.read().records[0]["value"] == SECRETO
    b = _AccountStore(tmp_path / "b", "cuenta_b", clave)
    b.folder.mkdir()
    b.path.write_bytes(raw)                                             # el almacén de A en la carpeta de B
    caplog.set_level(logging.WARNING, logger="talos.account")
    assert b.read() == AccountSnapshot()
    assert "otra identidad" in caplog.text and SECRETO not in caplog.text
    assert _AccountStore(a.folder, "cuenta_a", SEAL.coerce_key(SEAL.generate_key())).read() == AccountSnapshot()
    assert "otra clave" in caplog.text


def test_almacen_de_cuenta_migra_y_no_se_baja_al_claro(sin_dpapi, tmp_path):
    claro = _AccountStore(tmp_path / "c", "cuenta")
    claro.transact(lambda cur: _snap())
    assert claro.path.read_bytes().startswith(b"TSC1P")
    clave = SEAL.coerce_key(SEAL.generate_key())
    sellado = _AccountStore(tmp_path / "c", "cuenta", clave)
    assert sellado.read().records[0]["value"] == SECRETO                # se lee lo de antes
    sellado.transact(lambda cur: AccountSnapshot(records=cur.records, rev=cur.rev + 1, epoch=cur.epoch))
    assert sellado.path.read_bytes().startswith(b"TSK1")                # y se resella al escribir
    antes = sellado.path.read_bytes()
    with pytest.raises(SessionFileError, match="no se reescribe en claro"):
        claro.transact(lambda cur: _snap("otro"))
    assert sellado.path.read_bytes() == antes


def test_session_host_recibe_la_clave_de_config(sin_dpapi, tmp_path):
    clave = SEAL.generate_key()
    br = browser_with(Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, seal_key=clave))
    cuenta = br.account("c1", check_url="http://127.0.0.1:9/panel", login_when="url:/login")
    try:
        assert cuenta.host._store._key == SEAL.coerce_key(clave)
        assert clave not in repr(cuenta.host) and clave not in repr(cuenta.host._cfg)
        assert SessionHost.shared("c1", storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel",
                                  login_when="url:/login", seal_key=clave) is cuenta.host   # misma clave = mismo
        with pytest.raises(ValueError):
            SessionHost.shared("c1", storage_dir=tmp_path, check_url="http://127.0.0.1:9/panel",
                               login_when="url:/login", seal_key=SEAL.generate_key())
    finally:
        cuenta.host.close()


# ---- caché HTTP ----------------------------------------------------------------------------------------------------
def _guardar(c, clave_entrada, cuerpo=b"CUERPO-PRIVADO-123"):
    return c.guardar(clave_entrada, url="http://ejemplo.invalid/privado", cuerpo=cuerpo, headers={}, etag='"1"',
                     last_modified=None, vary={})


def test_cache_sellada_atada_a_su_entrada(sin_dpapi, tmp_path):
    c = HttpCache(tmp_path / "hc", seal_key=SEAL.generate_key())
    ka, kb = "a" * 64, "b" * 64
    assert _guardar(c, ka) and _guardar(c, kb, b"OTRO-CUERPO")
    crudo = b"".join(p.read_bytes() for p in (tmp_path / "hc").iterdir())
    assert b"CUERPO-PRIVADO-123" not in crudo and b"ejemplo.invalid" not in crudo
    assert (tmp_path / "hc" / ".sealed").exists()
    if os.name != "nt":
        assert {p.stat().st_mode & 0o777 for p in (tmp_path / "hc").iterdir()} == {0o600}
    assert c.cuerpo(ka, c.buscar(ka)) == b"CUERPO-PRIVADO-123"
    for ext in ("meta", "body"):                                       # la entrada de A puesta como la de B
        (tmp_path / "hc" / f"{kb}.{ext}").write_bytes((tmp_path / "hc" / f"{ka}.{ext}").read_bytes())
    assert c.buscar(kb) is None
    assert HttpCache(tmp_path / "hc", seal_key=SEAL.generate_key()).buscar(ka) is None   # otra clave: no hay entrada


def test_cache_sin_clave_no_escribe_en_claro_en_una_carpeta_sellada(sin_dpapi, tmp_path):
    _guardar(HttpCache(tmp_path / "hc", seal_key=SEAL.generate_key()), "a" * 64)
    sin = HttpCache(tmp_path / "hc")
    assert sin.buscar("a" * 64) is None
    assert not _guardar(sin, "c" * 64)
    crudo = b"".join(p.read_bytes() for p in (tmp_path / "hc").iterdir())
    assert b"CUERPO-PRIVADO-123" not in crudo
    assert not (tmp_path / "hc" / ("c" * 64 + ".meta")).exists()


def test_cache_migra_desde_claro_y_config_seal_key(sin_dpapi, tmp_path):
    claro = HttpCache(tmp_path / "hc")
    assert _guardar(claro, "a" * 64)
    clave = SEAL.generate_key()
    c = con_clave(tmp_path / "hc", Config(seal_key=clave))
    assert isinstance(c, HttpCache)
    assert c.cuerpo("a" * 64, c.buscar("a" * 64)) == b"CUERPO-PRIVADO-123"   # lo viejo se lee
    assert _guardar(c, "a" * 64)
    assert (tmp_path / "hc" / ("a" * 64 + ".meta")).read_bytes().startswith(b"TSK1")
    assert con_clave(tmp_path / "hc", Config()) == tmp_path / "hc"          # sin Config.seal_key: como antes


# ---- TalosSession.save ---------------------------------------------------------------------------------------------
def test_talos_session_sellada_sin_allow_plaintext(sin_dpapi, tmp_path):
    clave = SEAL.generate_key()
    s = TalosSession([{"name": "SID", "value": SECRETO, "domain": "127.0.0.1", "path": "/"}])
    ruta = s.save(tmp_path / "s.talos", seal_key=clave)
    raw = ruta.read_bytes()
    assert raw.startswith(b"TSK1") and SECRETO.encode() not in raw
    assert TalosSession.load(ruta, seal_key=clave).get("SID") == SECRETO
    with pytest.raises(SessionFileError, match="otra clave"):
        TalosSession.load(ruta, seal_key=SEAL.generate_key())
    with pytest.raises(SessionFileError, match="TALOS_SEAL_KEY"):
        TalosSession.load(ruta)
    otro = tmp_path / "id1"                                            # un .talos_session no pasa por TalosSession
    otro.mkdir()
    S.write_records(otro, _rec(), key=clave)
    with pytest.raises(SessionFileError, match="otra identidad o de otro uso"):
        TalosSession.load(otro / S.SESSION_FILE, seal_key=clave)


def test_talos_session_migra_desde_claro(sin_dpapi, tmp_path):
    s = TalosSession([{"name": "SID", "value": SECRETO, "domain": "127.0.0.1", "path": "/"}])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        ruta = s.save(tmp_path / "s.talos", allow_plaintext=True)
    assert ruta.read_bytes().startswith(b"TSS1P")
    sin_dpapi.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    with pytest.raises(SessionFileError):
        TalosSession.load(ruta)                                        # en claro sigue pidiendo allow_plaintext
    TalosSession.load(ruta, allow_plaintext=True).save(ruta)           # y con la clave se resella sin pedirlo
    assert ruta.read_bytes().startswith(b"TSK1")
    assert TalosSession.load(ruta).get("SID") == SECRETO


@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo en Windows")
def test_en_windows_con_clave_sigue_mandando_dpapi(tmp_path, monkeypatch):
    monkeypatch.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec())
    assert (prof / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    assert W.seal(b"{}").startswith(b"TSS1D")
    # Un archivo AES (p. ej. de un volumen de Linux) se abre en Windows con la clave, y sin ella queda ausente.
    doc = {"version": 1, "saved_at": 0, "cookies": _rec()}
    (prof / S.SESSION_FILE).write_bytes(SEAL.seal_aes(json.dumps(doc).encode(), SEAL.resolve_key(),
                                                      purpose="session-cookies", context="id1"))
    assert S.read_records(prof)[0]["cookie"]["value"] == SECRETO
    monkeypatch.delenv(SEAL.ENV_KEY)
    with pytest.raises(SessionFileError, match="no hay clave"):
        S.read_records(prof)


# ---- centinela: la clave no sale en ningún lado ---------------------------------------------------------------------
def _formas(crudo: bytes):
    return (base64.b64encode(crudo).decode(), base64.urlsafe_b64encode(crudo).decode().rstrip("="), crudo.hex(),
            base64.b64encode(crudo).decode()[:24])


def test_la_clave_no_aparece_en_logs_errores_repr_ni_archivos(sin_dpapi, tmp_path, talos_log):
    crudo = os.urandom(32)
    clave = base64.b64encode(crudo).decode()
    sin_dpapi.setenv(SEAL.ENV_KEY, clave)
    textos = [repr(Config(seal_key=clave)), str(Config(seal_key=clave)), repr(SEAL.resolve_key()),
              str(SEAL.resolve_key())]
    with pytest.raises(TypeError):
        pickle.dumps(SEAL.resolve_key())
    prof = tmp_path / "id1"
    prof.mkdir()
    k = S.SessionCookieKeeper(prof, "id1", max_age_s=None)
    k.save(FakeContext(jar=[_cookie()]))
    k.restore(FakeContext())
    textos.append(repr(k.__dict__))
    _AccountStore(tmp_path / "acc", "cuenta").transact(lambda cur: _snap())
    _guardar(HttpCache(tmp_path / "hc"), "a" * 64)
    TalosSession([{"name": "SID", "value": "v", "domain": "a.test", "path": "/"}]).save(tmp_path / "s.talos")
    for fallo in (lambda: SEAL.open_aes((prof / S.SESSION_FILE).read_bytes(), SEAL.resolve_key(),
                                        purpose="otro"),
                  lambda: TalosSession.load(tmp_path / "s.talos", seal_key=SEAL.generate_key())):
        with pytest.raises(SessionFileError) as e:
            fallo()
        textos += [str(e.value), repr(e.value)]
    # Clave mal formada con un centinela dentro: el mensaje no la repite.
    sin_dpapi.setenv(SEAL.ENV_KEY, "CENTINELA-clave-mala-" + clave[:10])
    with pytest.raises(SEAL.SealKeyError) as e:
        SEAL.resolve_key()
    assert "CENTINELA" not in str(e.value) and clave[:10] not in str(e.value)
    textos.append(talos_log.getvalue())
    archivos = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    for forma in _formas(crudo):
        for t in textos:
            assert forma not in t
        assert forma.encode() not in archivos
    assert crudo not in archivos
    assert json.dumps(textos)                                          # todo es texto serializable (nada raro)
