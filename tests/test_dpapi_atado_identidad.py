"""DPAPI atado a la identidad: lo que quedaba por cerrar.

A. El residuo ``TSC1D``. Un ``.talos_session``, un ``.talos_account`` o una entrada de ``http_cache`` cifrados antes
   del atado (entropía fija) no dicen a quién pertenecen. Se miró el claro de cada uno: la sesión (``version``,
   ``saved_at``, ``cookies``) y el almacén de la cuenta (``version``, ``rev``, ``epoch``, contadores, ``cookies``) no
   nombran a su dueño; la caché sí (``clave`` en los metadatos, y el sha256 del cuerpo en ellos), y ya se rechazaba
   fuera de su sitio. Ahora el ``TSC1D`` legítimo se reescribe atado (``TSC2D``) en la PRIMERA lectura, de forma
   atómica y con el candado que corresponde; con ``TALOS_DPAPI_REJECT_V1=1`` (opt-in) no se abre ninguno.
B. ``import_profile`` de un perfil NO sellado con otro nombre: ``export_profile`` anota en un manifiesto la carpeta de
   origen (solo su nombre) y la sesión se re-sella para la de destino (DPAPI en el mismo usuario y equipo; AES con la
   clave). Si no se puede abrir, se deja como viene y se avisa. Un zip sin manifiesto, como antes.

Sin red ni Chromium. Lo de DPAPI se omite fuera de Windows; lo del AES corre en todos los SO."""
from __future__ import annotations

import io
import json
import logging
import os
import socket
import threading
import time
import zipfile
from dataclasses import replace

import pytest
from _fake_pw import FakeContext

from talos import seal as SEAL
from talos import session_cookies as S
from talos.account import AccountSnapshot, _AccountStore
from talos.browser import profile_path_for
from talos.config import Config
from talos.httpcache import HttpCache
from talos.profilelock import ProfileLock
from talos.session import export_profile, import_profile
from talos.session_cookies import SessionFileError

SECRETO = "cookie-sintetica-h3-NO-DEBE-FILTRARSE-9c2e"
_ENTROPIA_V1 = b"TalosBrowser/session-cookies/v1"       # la fija de antes (literal: no depende de la constante)
_ENV = "TALOS_DPAPI_REJECT_V1"
solo_windows = pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")


@pytest.fixture(autouse=True)
def _sin_entorno(monkeypatch):
    monkeypatch.setenv(_ENV, "0")      # por defecto un TSC1D no abre; estas pruebas miden la migración consciente
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)


@pytest.fixture(params=["dpapi", "aes"])
def modo(request, monkeypatch):
    """``dpapi``: Windows tal cual (se omite en los demás SO). ``aes``: sin DPAPI y con clave, como en Linux."""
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


def _cookie(value=SECRETO):
    return {"name": "sesion", "value": value, "domain": "127.0.0.1", "path": "/", "expires": -1, "httpOnly": True,
            "secure": False, "sameSite": "Lax"}


def _rec(value=SECRETO):
    return [{"cookie": _cookie(value), "seen_at": S._now()}]


def _snap(valor=SECRETO, rev=1):
    return AccountSnapshot(records=({"name": "sid", "value": valor, "domain": "127.0.0.1", "path": "/",
                                     "expires": -1},), rev=rev, epoch=1)


def _a_v1(raw: bytes, *, purpose: str, context: str) -> bytes:
    """El mismo contenido en el formato de antes del atado: ``TSC1D`` + DPAPI con la entropía fija."""
    return b"TSC1D" + S._dpapi(S._unseal(raw, purpose=purpose, context=context), protect=True,
                               entropy=_ENTROPIA_V1)


def _sesion_v1(prof, value=SECRETO, *, contexto=None):
    """``prof/.talos_session`` en el formato viejo, con la sesión de la carpeta ``contexto`` (por defecto, la suya)."""
    prof.mkdir(parents=True, exist_ok=True)
    S.write_records(prof, _rec(value))
    raw = _a_v1((prof / S.SESSION_FILE).read_bytes(), purpose="session-cookies", context=prof.name)
    (prof / S.SESSION_FILE).write_bytes(raw)
    return raw


def _almacen_v1(tmp_path, nombre="cuenta_a", rev=1):
    st = _AccountStore(tmp_path / nombre, nombre)
    st.transact(lambda cur: _snap(rev=rev))
    st.path.write_bytes(_a_v1(st.path.read_bytes(), purpose="account", context=nombre))
    return st


def _guardar(c, clave, cuerpo=b"CUERPO-PRIVADO-123", sellar=True):
    return c.guardar(clave, url="http://ejemplo.invalid/privado", cuerpo=cuerpo, headers={}, etag='"1"',
                     last_modified=None, vary={}, sellar=sellar)


def _cache_v1(tmp_path, clave="a" * 64):
    c = HttpCache(tmp_path / "hc")
    assert _guardar(c, clave)
    for ext in ("meta", "body"):
        p = tmp_path / "hc" / f"{clave}.{ext}"
        p.write_bytes(_a_v1(p.read_bytes(), purpose="http-cache", context=p.name))
    return c


# ---- A. el claro de cada tipo: ¿dice de quién es? ------------------------------------------------------------------
def test_el_claro_de_la_sesion_y_del_almacen_no_nombran_a_su_dueno(modo, tmp_path):
    """Por eso un ``TSC1D`` de esos dos no se puede rechazar por su contenido: no hay con qué comparar."""
    prof = tmp_path / "cuenta_a"
    prof.mkdir()
    S.write_records(prof, _rec())
    doc = json.loads(S._unseal((prof / S.SESSION_FILE).read_bytes(), context="cuenta_a"))
    assert set(doc) == {"version", "saved_at", "cookies"} and "cuenta_a" not in json.dumps(doc)
    st = _AccountStore(tmp_path / "x" / "cuenta_a", "cuenta_a")
    st.transact(lambda cur: _snap())
    doc = json.loads(S._unseal(st.path.read_bytes(), purpose="account", context="cuenta_a"))
    assert set(doc) == {"version", "rev", "epoch", "logins", "attempts", "last_error", "saved_at", "cookies"}
    assert "cuenta_a" not in json.dumps(doc)


@solo_windows
def test_cache_tsc1d_fuera_de_su_sitio_no_abre_ni_se_reescribe(tmp_path):
    """La caché sí dice de quién es: los metadatos llevan su ``clave`` y el sha256 del cuerpo. Los de A puestos como
    los de B no sirven a B (como un ``TSC2D`` ajeno) y no se reescriben: solo se ata lo que se validó."""
    ka, kb = "a" * 64, "b" * 64
    c = _cache_v1(tmp_path, ka)
    assert _guardar(c, kb, b"OTRO-CUERPO")
    hc = tmp_path / "hc"
    for ext in ("meta", "body"):
        (hc / f"{kb}.{ext}").write_bytes((hc / f"{ka}.{ext}").read_bytes())
    puestos = {ext: (hc / f"{kb}.{ext}").read_bytes() for ext in ("meta", "body")}
    assert c.buscar(kb) is None
    assert c.cuerpo(kb, {"sellado": True, "sha256": "0" * 64}) is None
    assert {ext: (hc / f"{kb}.{ext}").read_bytes() for ext in ("meta", "body")} == puestos   # sin tocar
    # Solo el cuerpo de A en el sitio del de B, con los metadatos de B buenos: el sha256 no cuadra.
    assert _guardar(c, kb, b"OTRO-CUERPO")
    (hc / f"{kb}.body").write_bytes(puestos["body"])               # el TSC1D del cuerpo de A
    assert c.cuerpo(kb, c.buscar(kb)) is None
    assert (hc / f"{kb}.body").read_bytes() == puestos["body"]


# ---- A. reescritura al LEER -----------------------------------------------------------------------------------------
@solo_windows
def test_sesion_tsc1d_queda_atada_en_la_primera_lectura(tmp_path, talos_log):
    prof = tmp_path / "id1"
    _sesion_v1(prof)
    ctx = FakeContext()
    assert S.SessionCookieKeeper(prof, "id1", max_age_s=None).restore(ctx)["restored"] == 1   # no se pierde
    raw = (prof / S.SESSION_FILE).read_bytes()
    assert raw.startswith(b"TSC2D") and SECRETO.encode() not in raw                # sin guardar: ya atada
    assert S.read_records(prof)[0]["cookie"]["value"] == SECRETO
    assert "dpapi_v1_rebound" in talos_log.getvalue() and SECRETO not in talos_log.getvalue()
    assert not list(prof.glob(".talos_session.*.tmp"))
    otra = tmp_path / "id2"
    otra.mkdir()
    (otra / S.SESSION_FILE).write_bytes(raw)                       # copiada después de esa lectura: ya no abre
    assert S.SessionCookieKeeper(otra, "id2", max_age_s=None).restore(FakeContext())["restored"] == 0


@solo_windows
def test_residuo_la_copia_tsc1d_abre_una_vez_y_queda_atada_a_donde_se_abrio(tmp_path):
    """Lo que no se puede cerrar sin el opt-in: una copia vieja de A puesta en B antes de que B la lea abre en B esa
    vez (no hay nada en ella que diga que es de A) y queda atada a B; de vuelta en A ya no abre."""
    a, b = tmp_path / "cuenta_a", tmp_path / "cuenta_b"
    raw_a = _sesion_v1(a)
    b.mkdir()
    (b / S.SESSION_FILE).write_bytes(raw_a)
    assert S.SessionCookieKeeper(b, "cuenta_b", max_age_s=None).restore(FakeContext())["restored"] == 1
    atada = (b / S.SESSION_FILE).read_bytes()
    assert atada.startswith(b"TSC2D")
    (a / S.SESSION_FILE).write_bytes(atada)
    with pytest.raises(SessionFileError, match="otra identidad"):
        S.read_records(a)


@solo_windows
def test_read_records_sin_rebind_no_escribe(tmp_path):
    """Leer sin el candado (``rebind=False``, el valor por defecto) no toca el archivo."""
    prof = tmp_path / "id1"
    raw = _sesion_v1(prof)
    assert S.read_records(prof)[0]["cookie"]["value"] == SECRETO
    assert (prof / S.SESSION_FILE).read_bytes() == raw


@solo_windows
def test_almacen_tsc1d_queda_atado_en_la_primera_lectura_sin_cambiar_rev(tmp_path):
    st = _almacen_v1(tmp_path)
    snap = st.read()
    assert snap.records[0]["value"] == SECRETO and snap.rev == 1
    raw = st.path.read_bytes()
    assert raw.startswith(b"TSC2D") and SECRETO.encode() not in raw
    assert st.read() == snap                                        # el mismo contenido: ni rev ni epoch cambian
    otra = _AccountStore(tmp_path / "cuenta_b", "cuenta_b")
    otra.folder.mkdir()
    otra.path.write_bytes(raw)
    assert otra.read() == AccountSnapshot()
    assert not list(st.folder.glob(".talos_account.*.tmp"))


@solo_windows
def test_almacen_tsc1d_se_ata_tambien_dentro_de_transact(tmp_path):
    st = _almacen_v1(tmp_path)
    assert st.transact(lambda cur: None).rev == 1                  # nada que escribir: igual queda atado
    assert st.path.read_bytes().startswith(b"TSC2D")


@solo_windows
def test_leer_el_almacen_no_espera_al_candado_de_otro(tmp_path):
    """Leer no toma candado. Si otro tiene el del almacén, la lectura no espera ni reescribe (quien lo tiene escribe
    ya atado); la siguiente lectura con el candado libre lo ata."""
    st = _almacen_v1(tmp_path)
    tomado, soltar = threading.Event(), threading.Event()

    def _dueno():
        lk = ProfileLock(st.folder / "store", "otro").acquire(0)
        tomado.set()
        soltar.wait(15)
        lk.release()

    t = threading.Thread(target=_dueno)
    t.start()
    try:
        assert tomado.wait(5)
        t0 = time.monotonic()
        assert st.read().records[0]["value"] == SECRETO
        assert time.monotonic() - t0 < 5                           # no esperó los 15 s del dueño
        assert st.path.read_bytes().startswith(b"TSC1D")
    finally:
        soltar.set()
        t.join()
    st.read()
    assert st.path.read_bytes().startswith(b"TSC2D")


@solo_windows
def test_reatar_no_pisa_una_escritura_mas_nueva(tmp_path, monkeypatch):
    """Carrera «lector de la foto vieja contra escritor»: un hilo lee el ``TSC1D`` (rev 1) sin candado y, antes de que
    lo reescriba, otro escribe rev 2. El lector toma el candado y ve que el archivo ya no es el que leyó: no lo pisa
    (sin esa comprobación volvía a rev 1 y se perdía la escritura)."""
    st = _almacen_v1(tmp_path)
    original = _AccountStore._reatar

    def _con_escritor(self, raw, claro, con_candado):
        if not con_candado:
            w = threading.Thread(target=lambda: _AccountStore(self.folder, self.name)
                                 .transact(lambda cur: replace(cur, rev=cur.rev + 1)))
            w.start()
            w.join()
        return original(self, raw, claro, con_candado)

    monkeypatch.setattr(_AccountStore, "_reatar", _con_escritor)
    assert st.read().rev == 1
    monkeypatch.setattr(_AccountStore, "_reatar", original)
    assert st.read().rev == 2 and st.path.read_bytes().startswith(b"TSC2D")


@solo_windows
def test_la_reescritura_lleva_el_candado_del_almacen(tmp_path, monkeypatch):
    """Carrera «escritor entre la comprobación y la publicación»: el lector reescribe con el candado del almacén, así
    que un escritor que llega justo entonces espera y escribe después (sin el candado terminaba antes y lo que
    publicaba el lector, rev 1, pisaba su rev 2)."""
    st = _almacen_v1(tmp_path)
    real = S.reemplazar
    escritor: list = []

    def _con_escritor(tmp, destino, plazo_s=None):
        if not escritor:
            w = threading.Thread(target=lambda: _AccountStore(st.folder, st.name)
                                 .transact(lambda cur: replace(cur, rev=cur.rev + 1)))
            escritor.append(w)
            w.start()
            w.join(3)                                   # con el candado tomado por el lector no puede terminar
        return real(tmp, destino, plazo_s)

    monkeypatch.setattr(S, "reemplazar", _con_escritor)
    assert st.read().rev == 1
    escritor[0].join(30)
    monkeypatch.setattr(S, "reemplazar", real)
    assert st.read().rev == 2 and st.path.read_bytes().startswith(b"TSC2D")


@solo_windows
def test_muchos_lectores_y_un_escritor_sobre_un_almacen_tsc1d(tmp_path):
    st = _almacen_v1(tmp_path)
    errores, revs = [], []
    arranque = threading.Barrier(9)

    def _lector():
        arranque.wait(10)
        try:
            for _ in range(15):
                revs.append(_AccountStore(st.folder, st.name).read().rev)
        except Exception as exc:  # noqa: BLE001
            errores.append(exc)

    def _escritor():
        arranque.wait(10)
        _AccountStore(st.folder, st.name).transact(lambda cur: replace(cur, rev=cur.rev + 1))

    hilos = [threading.Thread(target=_lector) for _ in range(8)] + [threading.Thread(target=_escritor)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(60)
    assert not errores and set(revs) <= {0, 1, 2}
    final = st.read()
    assert final.rev == 2 and final.records[0]["value"] == SECRETO   # la escritura no se perdió
    assert st.path.read_bytes().startswith(b"TSC2D")
    assert not list(st.folder.glob(".talos_account.*.tmp"))


@solo_windows
def test_cache_tsc1d_queda_atada_en_la_primera_lectura(tmp_path):
    ka = "a" * 64
    c = _cache_v1(tmp_path, ka)
    meta = c.buscar(ka)
    assert (tmp_path / "hc" / f"{ka}.meta").read_bytes().startswith(b"TSC2D")
    assert c.cuerpo(ka, meta) == b"CUERPO-PRIVADO-123"
    assert (tmp_path / "hc" / f"{ka}.body").read_bytes().startswith(b"TSC2D")
    assert c.cuerpo(ka, c.buscar(ka)) == b"CUERPO-PRIVADO-123"
    assert not list((tmp_path / "hc").glob(".tmp_*"))


@solo_windows
def test_cuerpo_publico_que_empieza_por_tsc1d_no_se_toca(tmp_path):
    """El cuerpo de una petición anónima va sin sellar: si empieza por ``TSC1D`` no es un blob de Talos."""
    c = HttpCache(tmp_path / "hc")
    k = "c" * 64
    cuerpo = b"TSC1D y lo que sigue es un archivo publico"
    assert _guardar(c, k, cuerpo, sellar=False)
    assert c.cuerpo(k, c.buscar(k)) == cuerpo
    assert (tmp_path / "hc" / f"{k}.body").read_bytes() == cuerpo
    assert c.cuerpo(k, c.buscar(k)) == cuerpo


@solo_windows
def test_corte_a_mitad_de_la_reescritura_deja_el_viejo_entero(tmp_path, monkeypatch, talos_log):
    """Si publicar el atado falla (disco, otro proceso con el archivo abierto más de lo que se espera), la lectura
    sale bien, el ``TSC1D`` queda entero, no queda temporal y la siguiente lectura lo ata."""
    prof = tmp_path / "id1"
    raw = _sesion_v1(prof)

    def _falla(tmp, destino, plazo_s=None):
        raise PermissionError("simulado")

    monkeypatch.setattr(S, "reemplazar", _falla)
    assert S.SessionCookieKeeper(prof, "id1", max_age_s=None).restore(FakeContext())["restored"] == 1
    assert (prof / S.SESSION_FILE).read_bytes() == raw
    assert not list(prof.glob(".talos_session.*.tmp"))
    assert "dpapi_v1_not_rebound" in talos_log.getvalue()
    monkeypatch.undo()
    monkeypatch.setenv(_ENV, "0")      # por defecto un TSC1D no abre; estas pruebas miden la migración consciente
    assert S.SessionCookieKeeper(prof, "id1", max_age_s=None).restore(FakeContext())["restored"] == 1
    assert (prof / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")


@solo_windows
def test_rebind_no_reescribe_si_el_archivo_cambio(tmp_path):
    prof = tmp_path / "id1"
    raw = _sesion_v1(prof)
    claro = S._unseal(raw, context="id1")
    S.write_records(prof, _rec("mas-nuevo"))                       # otro escribió entre la lectura y la reescritura
    nuevo = (prof / S.SESSION_FILE).read_bytes()
    assert S.rebind_v1(prof / S.SESSION_FILE, raw, claro, context="id1") is False
    assert (prof / S.SESSION_FILE).read_bytes() == nuevo


# ---- A. rechazar todo TSC1D (es el defecto; «=0» lo admite) ----------------------------------------
@solo_windows
@pytest.mark.parametrize("valor, abre", [(None, False), ("0", True), ("off", True), ("", False), ("1", False), ("true", False)])
def test_opt_in_rechaza_la_sesion_tsc1d(tmp_path, monkeypatch, talos_log, valor, abre):
    if valor is None:
        monkeypatch.delenv(_ENV, raising=False)       # sin la variable, rechaza
    else:
        monkeypatch.setenv(_ENV, valor)
    prof = tmp_path / "id1"
    raw = _sesion_v1(prof)
    ctx = FakeContext()
    assert S.SessionCookieKeeper(prof, "id1", max_age_s=None).restore(ctx)["restored"] == (1 if abre else 0)
    if abre:
        assert (prof / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    else:                               # como uno de otra identidad: sin sesión, con aviso; el archivo no se borra
        assert not ctx.jar and (prof / S.SESSION_FILE).read_bytes() == raw
        assert "session_restore_unreadable" in talos_log.getvalue() and _ENV in talos_log.getvalue()
        with pytest.raises(SessionFileError, match="TSC1D"):
            S.read_records(prof)


@solo_windows
def test_opt_in_rechaza_el_almacen_y_la_cache_tsc1d(tmp_path, monkeypatch, talos_log):
    st = _almacen_v1(tmp_path)
    c = _cache_v1(tmp_path)
    monkeypatch.setenv(_ENV, "1")
    assert st.read() == AccountSnapshot()
    assert st.path.read_bytes().startswith(b"TSC1D")
    assert c.buscar("a" * 64) is None
    assert _ENV in talos_log.getvalue() and SECRETO not in talos_log.getvalue()
    st.transact(lambda cur: _snap(rev=5))                          # lo siguiente que se guarda sale atado
    assert st.path.read_bytes().startswith(b"TSC2D") and st.read().rev == 5


def test_opt_in_no_toca_lo_atado_ni_el_aes(modo, tmp_path, monkeypatch):
    monkeypatch.setenv(_ENV, "1")
    prof = tmp_path / "id1"
    prof.mkdir()
    S.write_records(prof, _rec())
    assert S.read_records(prof)[0]["cookie"]["value"] == SECRETO
    st = _AccountStore(tmp_path / "cuenta_a", "cuenta_a")
    st.transact(lambda cur: _snap())
    assert st.read().records[0]["value"] == SECRETO
    c = HttpCache(tmp_path / "hc")
    assert _guardar(c, "a" * 64) and c.cuerpo("a" * 64, c.buscar("a" * 64)) == b"CUERPO-PRIVADO-123"


def test_sin_dpapi_un_tsc1d_sigue_sin_abrir_y_no_se_reescribe(tmp_path, monkeypatch):
    """En Linux (o sin DPAPI) nada cambia: un ``TSC1D`` da el mismo error de antes y ``rebind_v1`` no escribe."""
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    prof = tmp_path / "id1"
    prof.mkdir()
    (prof / S.SESSION_FILE).write_bytes(b"TSC1D" + b"\x01" * 64)
    with pytest.raises(SessionFileError, match="solo se abre en Windows"):
        S.read_records(prof, rebind=True)
    assert S.rebind_v1(prof / S.SESSION_FILE, b"TSC1D" + b"\x01" * 64, b"{}", context="id1") is False
    assert (prof / S.SESSION_FILE).read_bytes() == b"TSC1D" + b"\x01" * 64


# ---- B. import_profile de un perfil no sellado con otro nombre ------------------------------------------------
def _perfil(storage, ident="id1", value=SECRETO, cfg=None):
    prof = profile_path_for(cfg, ident) if cfg is not None else storage / ident
    prof.mkdir(parents=True, exist_ok=True)
    (prof / "Preferences").write_text("{}")
    S.write_records(prof, _rec(value))
    return prof


def _rehacer(z, destino, *, quitar=(), poner=None):
    with zipfile.ZipFile(z) as zi, zipfile.ZipFile(destino, "w") as zo:
        for n in zi.namelist():
            if n not in quitar and n not in (poner or {}):
                zo.writestr(n, zi.read(n))
        for n, datos in (poner or {}).items():
            zo.writestr(n, datos)
    return destino


def test_import_con_otro_nombre_resella_la_sesion(modo, tmp_path):
    _perfil(tmp_path / "s1")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    with zipfile.ZipFile(z) as zz:
        assert json.loads(zz.read(".talos_export.json")) == {"format": 1, "context": "id1"}
        sesion_zip = zz.read(S.SESSION_FILE)
    dest = import_profile(tmp_path / "s2", "id2", z)
    assert (dest / "Preferences").is_file() and not (dest / ".talos_export.json").exists()
    assert S.read_records(dest)[0]["cookie"]["value"] == SECRETO
    raw = (dest / S.SESSION_FILE).read_bytes()
    assert raw != sesion_zip and SECRETO.encode() not in raw
    otra = tmp_path / "s2" / "id1"                                  # atada a id2: en la carpeta de origen no abre
    otra.mkdir()
    (otra / S.SESSION_FILE).write_bytes(raw)
    with pytest.raises(SessionFileError, match="otra identidad"):
        S.read_records(otra)
    ctx = FakeContext()                                              # y el navegador la repone en id2
    assert S.SessionCookieKeeper(dest, "id2", max_age_s=None).restore(ctx)["restored"] == 1


def test_import_con_el_mismo_nombre_no_toca_la_sesion(modo, tmp_path):
    _perfil(tmp_path / "s1")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    dest = import_profile(tmp_path / "s2", "id1", z)
    with zipfile.ZipFile(z) as zz:
        assert (dest / S.SESSION_FILE).read_bytes() == zz.read(S.SESSION_FILE)
    assert S.read_records(dest)[0]["cookie"]["value"] == SECRETO


def test_el_manifiesto_no_lleva_datos_personales(modo, tmp_path):
    """Solo el nombre de la carpeta: ni rutas, ni usuario, ni equipo, ni hora. Con ``hide_identity``, el alias."""
    cfg = Config(storage_dir=tmp_path / "s1", hide_identity=True)
    prof = _perfil(tmp_path / "s1", "cuenta.personal", cfg=cfg)
    z = export_profile(tmp_path / "s1", "cuenta.personal", tmp_path / "p.zip", include_session=True,
                       hide_identity=True)
    with zipfile.ZipFile(z) as zz:
        texto = zz.read(".talos_export.json").decode("utf-8")
    assert json.loads(texto) == {"format": 1, "context": prof.name} and prof.name.startswith("h_")
    for dato in ("cuenta.personal", str(tmp_path), os.environ.get("USERNAME", "") or "\0",
                 os.environ.get("USER", "") or "\0", socket.gethostname()):
        assert dato not in texto
    cfg2 = Config(storage_dir=tmp_path / "s2", hide_identity=True)
    dest = import_profile(tmp_path / "s2", "otra.cuenta", z, hide_identity=True)
    assert dest == profile_path_for(cfg2, "otra.cuenta") and dest.name.startswith("h_")
    assert S.read_records(dest)[0]["cookie"]["value"] == SECRETO


def test_export_sin_sesion_no_lleva_manifiesto(modo, tmp_path):
    prof = _perfil(tmp_path / "s1")
    (prof / ".talos_export.json").write_text('{"viejo": 1}')      # uno que dejó un import de otra versión: no viaja
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip")
    with zipfile.ZipFile(z) as zz:
        assert sorted(zz.namelist()) == ["Preferences"]
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "q.zip", include_session=True)
    with zipfile.ZipFile(z) as zz:
        assert sorted(zz.namelist()) == [".talos_export.json", S.SESSION_FILE, "Preferences"]
        assert json.loads(zz.read(".talos_export.json"))["context"] == "id1"


def test_zip_viejo_sin_manifiesto_se_importa_como_antes(modo, tmp_path):
    _perfil(tmp_path / "s1")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    viejo = _rehacer(z, tmp_path / "viejo.zip", quitar={".talos_export.json"})
    dest = import_profile(tmp_path / "s2", "id2", viejo)
    with zipfile.ZipFile(viejo) as zz:
        assert (dest / S.SESSION_FILE).read_bytes() == zz.read(S.SESSION_FILE)
    with pytest.raises(SessionFileError, match="otra identidad"):
        S.read_records(dest)


def test_manifiesto_ilegible_se_importa_como_antes_y_avisa(modo, tmp_path, talos_log):
    _perfil(tmp_path / "s1")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    for i, malo in enumerate((b"no es json", b'["id1"]', b'{"context": ""}', b'{"sealed_context": "id1"}')):
        roto = _rehacer(z, tmp_path / f"roto{i}.zip", poner={".talos_export.json": malo})
        dest = import_profile(tmp_path / "s2", f"id2_{i}", roto)
        assert (dest / "Preferences").is_file() and not (dest / ".talos_export.json").exists()
        with zipfile.ZipFile(roto) as zz:
            assert (dest / S.SESSION_FILE).read_bytes() == zz.read(S.SESSION_FILE)
    log = talos_log.getvalue()
    assert log.count("profile_import_session_not_resealed") == 4 and "ilegible" in log


def test_aes_con_otra_clave_deja_la_sesion_como_viene_y_avisa_claro(tmp_path, monkeypatch, talos_log):
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    monkeypatch.setattr(SEAL, "_AVISADOS", set())
    monkeypatch.setenv(SEAL.ENV_KEY, SEAL.generate_key())
    _perfil(tmp_path / "s1")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    monkeypatch.setenv(SEAL.ENV_KEY, SEAL.generate_key())          # otra máquina con otra clave
    dest = import_profile(tmp_path / "s2", "id2", z)
    with zipfile.ZipFile(z) as zz:
        assert (dest / S.SESSION_FILE).read_bytes() == zz.read(S.SESSION_FILE)
    log = talos_log.getvalue()
    assert "profile_import_session_not_resealed" in log and "otra clave" in log and SECRETO not in log
    with pytest.raises(SessionFileError, match="otra clave"):
        S.read_records(dest)


def test_aes_sin_clave_al_importar_deja_la_sesion_y_avisa(tmp_path, monkeypatch, talos_log):
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    monkeypatch.setattr(SEAL, "_AVISADOS", set())
    clave = SEAL.generate_key()
    monkeypatch.setenv(SEAL.ENV_KEY, clave)
    _perfil(tmp_path / "s1")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    monkeypatch.delenv(SEAL.ENV_KEY)
    dest = import_profile(tmp_path / "s2", "id2", z)
    assert "no hay clave de sellado" in talos_log.getvalue()
    monkeypatch.setenv(SEAL.ENV_KEY, clave)
    with pytest.raises(SessionFileError, match="otra identidad"):   # como antes: atada a id1
        S.read_records(dest)
    dest = import_profile(tmp_path / "s3", "id2", z, seal_key=clave)   # con la clave por parámetro, sí
    monkeypatch.delenv(SEAL.ENV_KEY)
    assert S.read_records(dest, key=clave)[0]["cookie"]["value"] == SECRETO


def test_dpapi_en_un_equipo_sin_dpapi_se_deja_y_avisa(tmp_path, monkeypatch, talos_log):
    """Un zip de Windows importado en Linux: el DPAPI no se puede abrir allí (no es una puerta: no se puede)."""
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    z = tmp_path / "p.zip"
    sesion = b"TSC2D" + b"\x07" * 120
    with zipfile.ZipFile(z, "w") as zz:
        zz.writestr("Preferences", "{}")
        zz.writestr(S.SESSION_FILE, sesion)
        zz.writestr(".talos_export.json", json.dumps({"format": 1, "context": "id1"}))
    dest = import_profile(tmp_path / "s2", "id2", z)
    assert (dest / S.SESSION_FILE).read_bytes() == sesion
    assert "solo se abre en Windows" in talos_log.getvalue()


@solo_windows
def test_dpapi_de_otro_usuario_o_equipo_se_deja_y_avisa(tmp_path, talos_log):
    """Un blob DPAPI que este usuario no puede abrir (de otro usuario o equipo; aquí, uno que no descifra) se escribe
    como viene: re-sellar no lo abre."""
    _perfil(tmp_path / "s1")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    ajeno = b"TSC2D" + os.urandom(178)
    roto = _rehacer(z, tmp_path / "ajeno.zip", poner={S.SESSION_FILE: ajeno})
    dest = import_profile(tmp_path / "s2", "id2", roto)
    assert (dest / S.SESSION_FILE).read_bytes() == ajeno
    assert "profile_import_session_not_resealed" in talos_log.getvalue() and "DPAPI" in talos_log.getvalue()
    assert S.SessionCookieKeeper(dest, "id2", max_age_s=None).restore(FakeContext())["restored"] == 0


@solo_windows
def test_import_de_un_tsc1d_sale_atado_al_destino(tmp_path):
    prof = tmp_path / "s1" / "id1"
    (prof).mkdir(parents=True)
    (prof / "Preferences").write_text("{}")
    _sesion_v1(prof)
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    dest = import_profile(tmp_path / "s2", "id2", z)
    assert (dest / S.SESSION_FILE).read_bytes().startswith(b"TSC2D")
    assert S.read_records(dest)[0]["cookie"]["value"] == SECRETO


@solo_windows
def test_import_de_un_tsc1d_con_el_opt_in_se_deja_y_avisa(tmp_path, monkeypatch, talos_log):
    prof = tmp_path / "s1" / "id1"
    prof.mkdir(parents=True)
    (prof / "Preferences").write_text("{}")
    raw = _sesion_v1(prof)
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    monkeypatch.setenv(_ENV, "1")
    dest = import_profile(tmp_path / "s2", "id2", z)
    assert (dest / S.SESSION_FILE).read_bytes() == raw
    assert _ENV in talos_log.getvalue()


def test_import_overwrite_con_otro_nombre_resella(modo, tmp_path):
    _perfil(tmp_path / "s1", value="primera")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    dest = import_profile(tmp_path / "s2", "id2", z)
    _perfil(tmp_path / "s1", value="segunda")
    z = export_profile(tmp_path / "s1", "id1", tmp_path / "p.zip", include_session=True)
    assert import_profile(tmp_path / "s2", "id2", z, overwrite=True) == dest
    assert S.read_records(dest)[0]["cookie"]["value"] == "segunda"
