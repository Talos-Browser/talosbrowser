"""Cookies de sesión que sobreviven al cierre (caso 01): guardar/reponer, tope, prefijos, secreto y atomicidad.
Sin navegador (contexto falso de ``_fake_pw``); el flujo con Chromium real está en ``test_browser_real.py``."""
import logging
import os
import threading

import pytest
from _fake_pw import FakeContext, browser_with

from talos import session_cookies as S
from talos.config import Config
from talos.session import export_profile

SECRETO = "valor-sintetico-NO-DEBE-FILTRARSE-9f3a"


@pytest.fixture
def talos_log():
    """Captura el logger ``talos`` (no propaga al raíz, así que ``caplog`` no lo ve)."""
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


def _cookie(name="sesion", value=SECRETO, **kw):
    c = {"name": name, "value": value, "domain": "127.0.0.1", "path": "/", "expires": -1, "httpOnly": True,
         "secure": False, "sameSite": "Lax"}
    c.update(kw)
    return c


def _cfg(tmp_path, **kw):
    kw.setdefault("resource_cache", None)       # estas pruebas miden las rutas del bloqueador, no la caché inyectada
    return Config(storage_dir=tmp_path, min_delay_ms=0, max_delay_ms=0, **kw)


def _open_close(br, ctx_jar=(), identity="id1", **ctx_kw):
    """Abre y cierra un contexto cuyo navegador ya trae ``ctx_jar``; devuelve el contexto falso."""
    holder = {}

    def factory():
        holder["ctx"] = FakeContext(jar=list(ctx_jar), **ctx_kw)
        return holder["ctx"]
    br._pw.chromium.factory = factory
    with br.context(identity) as ctx:
        holder["dentro"] = sorted(c["name"] for c in ctx.cookies())
    return holder


# ---- flujo del caso 01 -------------------------------------------------------------------------------------------
def test_la_cookie_de_sesion_vuelve_al_reabrir(tmp_path):
    br = browser_with(_cfg(tmp_path, persist_session_cookies=True))
    _open_close(br, [_cookie(), _cookie("persistente", "p", expires=4102444800)])
    h = _open_close(br)                               # el navegador nuevo arranca SIN la cookie de sesión
    assert h["dentro"] == ["sesion"]                  # repuesta antes de devolver el contexto
    repuesta = h["ctx"].jar[("sesion", "127.0.0.1", "/", None)]
    assert repuesta["value"] == SECRETO and repuesta["httpOnly"] is True and repuesta["sameSite"] == "Lax"


def test_solo_se_guardan_las_de_sesion_y_no_se_pisa_lo_vivo(tmp_path):
    br = browser_with(_cfg(tmp_path, persist_session_cookies=True))
    _open_close(br, [_cookie(), _cookie("persistente", "p", expires=4102444800)])
    recs = S.read_records(tmp_path / "id1")
    assert [r["cookie"]["name"] for r in recs] == ["sesion"]      # la persistente es asunto de Chromium
    # Si el navegador ya trae esa cookie (más nueva), la foto NO la pisa.
    h = _open_close(br, [_cookie(value="mas-nuevo")])
    assert h["ctx"].jar[("sesion", "127.0.0.1", "/", None)]["value"] == "mas-nuevo"
    assert ("add_cookies", 1) not in h["ctx"].calls


def test_flag_apagado_es_identico(tmp_path):
    # Sin persist_session_cookies ni block_resources: ni cookies(), ni add_cookies(), ni route(), ni archivo.
    br = browser_with(_cfg(tmp_path))
    holder = {}

    def factory():
        holder["ctx"] = FakeContext(jar=[_cookie()])
        return holder["ctx"]
    br._pw.chromium.factory = factory
    with br.context("id1"):
        pass
    assert [c[0] for c in holder["ctx"].calls] == ["add_init_script", "set_default_navigation_timeout",
                                                    "set_default_timeout", "close"]
    assert not (tmp_path / "id1" / S.SESSION_FILE).exists()
    # Un archivo de sesión previo tampoco se toca ni se lee con el flag apagado.
    (tmp_path / "id1" / S.SESSION_FILE).write_bytes(b"x")
    br._pw.chromium.factory = factory
    with br.context("id1"):
        pass
    assert (tmp_path / "id1" / S.SESSION_FILE).read_bytes() == b"x"
    assert "add_cookies" not in [c[0] for c in holder["ctx"].calls]


# ---- filtros al reponer ------------------------------------------------------------------------------------------
def _write(prof, recs):
    prof.mkdir(parents=True, exist_ok=True)
    S.write_records(prof, recs)


def test_descarta_vencidas_viejas_e_invalidas(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(S, "_now", lambda: now)
    prof = tmp_path / "p"
    _write(prof, [
        {"cookie": _cookie("ok"), "seen_at": now - 60},
        {"cookie": _cookie("vieja"), "seen_at": now - 13 * 3600},                     # > tope de 12 h
        {"cookie": _cookie("vencida", expires=now - 1), "seen_at": now - 60},
        {"cookie": _cookie("__Secure-x", secure=False), "seen_at": now - 60},          # exige secure
        {"cookie": _cookie("__Host-ruta", secure=True, path="/x"), "seen_at": now - 60},   # exige ruta /
        {"cookie": _cookie("__Host-dom", secure=True, domain=".e.test"), "seen_at": now - 60},  # sin dominio
        {"cookie": _cookie("__Host-ok", secure=True, domain="e.test"), "seen_at": now - 60},
        {"cookie": _cookie("none_sin_secure", sameSite="None"), "seen_at": now - 60},
        {"cookie": _cookie("futuro"), "seen_at": now + 3600},
        {"cookie": {"name": "rota"}, "seen_at": now},
    ])
    ctx = FakeContext()
    counts = S.SessionCookieKeeper(prof, "p", max_age_s=12 * 3600).restore(ctx)
    assert sorted(n for n, _, _, _ in ctx.jar) == ["__Host-ok", "ok"]
    assert counts == {"restored": 2, "expired": 1, "too_old": 1, "invalid": 6, "present": 0, "failed": 0}
    # Sin tope (None) la vieja sí vuelve.
    ctx2 = FakeContext()
    S.SessionCookieKeeper(prof, "p", max_age_s=None).restore(ctx2)
    assert ("vieja", "127.0.0.1", "/", None) in ctx2.jar


def test_lote_todo_o_nada_cae_a_una_por_una(tmp_path):
    prof = tmp_path / "p"
    _write(prof, [{"cookie": _cookie("a"), "seen_at": S._now()}, {"cookie": _cookie("mala"), "seen_at": S._now()},
                  {"cookie": _cookie("b"), "seen_at": S._now()}])
    ctx = FakeContext(reject={"mala"})
    counts = S.SessionCookieKeeper(prof, "p", max_age_s=None).restore(ctx)
    assert sorted(n for n, _, _, _ in ctx.jar) == ["a", "b"]
    assert counts["restored"] == 2 and counts["failed"] == 1


def test_seen_at_se_conserva_y_una_renovacion_rejuvenece(tmp_path, monkeypatch):
    t = [1_800_000_000.0]
    monkeypatch.setattr(S, "_now", lambda: t[0])
    prof = tmp_path / "p"
    prof.mkdir()
    k = S.SessionCookieKeeper(prof, "p", max_age_s=3600)
    ctx = FakeContext(jar=[_cookie("a", "v1"), _cookie("b", "w1")])
    k.save(ctx)
    t[0] += 1000
    k2 = S.SessionCookieKeeper(prof, "p", max_age_s=3600)
    ctx2 = FakeContext()
    k2.restore(ctx2)
    ctx2.jar[("b", "127.0.0.1", "/", None)]["value"] = "w2"          # el portal renovó b
    k2.save(ctx2)
    seen = {r["cookie"]["name"]: r["seen_at"] for r in S.read_records(prof)}
    assert seen == {"a": 1_800_000_000.0, "b": 1_800_001_000.0}
    t[0] += 3000                                                     # a: 4000 s (> tope) ; b: 3000 s
    ctx3 = FakeContext()
    S.SessionCookieKeeper(prof, "p", max_age_s=3600).restore(ctx3)
    assert [n for n, _, _, _ in ctx3.jar] == ["b"]


# ---- secreto -----------------------------------------------------------------------------------------------------
def test_el_archivo_no_contiene_el_valor_en_claro_en_windows(tmp_path):
    prof = tmp_path / "p"
    _write(prof, [{"cookie": _cookie(), "seen_at": S._now()}])
    raw = (prof / S.SESSION_FILE).read_bytes()
    if os.name == "nt":
        assert raw.startswith(b"TSC2D") and SECRETO.encode() not in raw and b"sesion" not in raw   # DPAPI
    else:
        assert raw.startswith(b"TSC1P")
        assert (os.stat(prof / S.SESSION_FILE).st_mode & 0o777) == 0o600
    assert S.read_records(prof)[0]["cookie"]["value"] == SECRETO


@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo en Windows")
def test_dpapi_rechaza_un_archivo_alterado_o_en_claro(tmp_path, talos_log):
    prof = tmp_path / "p"
    _write(prof, [{"cookie": _cookie(), "seen_at": S._now()}])
    p = prof / S.SESSION_FILE
    raw = bytearray(p.read_bytes())
    raw[-5] ^= 0xFF                                                   # 1 byte alterado → MAC de DPAPI falla
    p.write_bytes(bytes(raw))
    with pytest.raises(S.SessionFileError):
        S.read_records(prof)
    # Un archivo en claro plantado (sin DPAPI) no se acepta en Windows: no se puede fijar una sesión ajena.
    p.write_bytes(b"TSC1P" + b'{"version":1,"saved_at":0,"cookies":[{"cookie":{"name":"x","value":"y",'
                  b'"domain":"a.test","path":"/"},"seen_at":0}]}')
    ctx = FakeContext()
    counts = S.SessionCookieKeeper(prof, "p", max_age_s=None).restore(ctx)
    assert counts["restored"] == 0 and not ctx.jar
    assert "session_restore_unreadable" in talos_log.getvalue()


def test_los_logs_nunca_llevan_valores(tmp_path, talos_log):
    br = browser_with(_cfg(tmp_path, persist_session_cookies=True))
    _open_close(br, [_cookie()])
    _open_close(br)
    p = tmp_path / "id1" / S.SESSION_FILE
    p.write_bytes(p.read_bytes()[:-3])                                # ilegible → aviso
    _open_close(br, reject={"sesion"})
    texto = talos_log.getvalue()
    assert "session_saved" in texto and "session_restored" in texto and "session_restore_unreadable" in texto
    assert SECRETO not in texto
    assert "sesion" not in texto.replace("session", "")               # tampoco el nombre de la cookie


# ---- atomicidad y un solo escritor -------------------------------------------------------------------------------
def test_corte_a_mitad_deja_la_foto_anterior_completa(tmp_path, monkeypatch):
    prof = tmp_path / "p"
    _write(prof, [{"cookie": _cookie(value="viejo"), "seen_at": S._now()}])

    def boom(src, dst):
        raise OSError("corte de energía simulado")
    monkeypatch.setattr(S.os, "replace", boom)
    with pytest.raises(OSError):
        S.write_records(prof, [{"cookie": _cookie(value="nuevo"), "seen_at": S._now()}])
    monkeypatch.undo()
    assert S.read_records(prof)[0]["cookie"]["value"] == "viejo"
    assert not list(prof.glob(".talos_session.*.tmp"))               # el temporal no queda


def test_temporal_huerfano_se_limpia_al_reponer(tmp_path):
    prof = tmp_path / "p"
    prof.mkdir()
    huérfano = prof / ".talos_session.abc123.tmp"                     # proceso muerto entre write y replace
    huérfano.write_bytes(b"secreto a medias")
    S.SessionCookieKeeper(prof, "p", max_age_s=None).restore(FakeContext())
    assert not huérfano.exists()


def test_navegador_muerto_al_cerrar_no_vacia_la_foto(tmp_path):
    br = browser_with(_cfg(tmp_path, persist_session_cookies=True))
    _open_close(br, [_cookie()])
    br._pw.chromium.factory = lambda: FakeContext(close_raises=True)
    with br.context("id1") as ctx:
        ctx.dead = True                                               # watchdog mató Chromium: cookies() lanza
    assert S.read_records(tmp_path / "id1")[0]["cookie"]["value"] == SECRETO
    with br.context("id1"):                                           # y el candado quedó libre
        pass


def test_logout_vacia_la_foto(tmp_path):
    br = browser_with(_cfg(tmp_path, persist_session_cookies=True))
    _open_close(br, [_cookie()])
    holder = {}

    def factory():
        holder["ctx"] = FakeContext()
        return holder["ctx"]
    br._pw.chromium.factory = factory
    with br.context("id1") as ctx:
        ctx.jar.clear()                                               # el portal cerró la sesión
    assert S.read_records(tmp_path / "id1") == []


# ---- save_session --------------------------------------------------------------------------------------------
def test_save_session_explicito(tmp_path):
    br = browser_with(_cfg(tmp_path, persist_session_cookies=True))
    br._pw.chromium.factory = lambda: FakeContext(jar=[_cookie()])
    with br.context("id1") as ctx:
        assert br.save_session(ctx) == 1
        assert S.read_records(tmp_path / "id1")[0]["cookie"]["value"] == SECRETO   # ya en disco, antes de cerrar
        out = {}

        def otro_hilo():
            try:
                br.save_session(ctx)
            except Exception as exc:  # noqa: BLE001
                out["exc"] = exc
        t = threading.Thread(target=otro_hilo)
        t.start()
        t.join(10)
        assert isinstance(out["exc"], RuntimeError)                 # Playwright síncrono: solo el hilo dueño
    with pytest.raises(ValueError):
        br.save_session(ctx)                                         # ya cerrado


def test_save_session_desde_un_hilo_con_el_ident_del_dueno_muerto(tmp_path, monkeypatch):
    # Linux reutiliza el ident: si el hilo que abrió el contexto terminó, un hilo nuevo con su ident no es el dueño
    from _hilos import en_hilo_con_ident
    br = browser_with(_cfg(tmp_path, persist_session_cookies=True))
    br._pw.chromium.factory = lambda: FakeContext(jar=[_cookie()])
    caja = {}

    def abrir():
        caja["cm"] = br.context("id1")
        caja["ctx"] = caja["cm"].__enter__()
    a = threading.Thread(target=abrir)
    a.start()
    a.join()
    try:
        r = en_hilo_con_ident(monkeypatch, a.ident, lambda: br.save_session(caja["ctx"]))
        assert isinstance(r, RuntimeError), r
    finally:
        caja["cm"].__exit__(None, None, None)


def test_save_session_con_flag_apagado_no_es_silencioso(tmp_path):
    br = browser_with(_cfg(tmp_path))
    with br.context("id1") as ctx:
        with pytest.raises(ValueError):
            br.save_session(ctx)
    assert not (tmp_path / "id1" / S.SESSION_FILE).exists()


# ---- export_profile ----------------------------------------------------------------------------------------------
def test_export_excluye_sesion_y_candado_salvo_que_se_pida(tmp_path):
    import zipfile
    prof = tmp_path / "id1"
    (prof / "Default").mkdir(parents=True)
    (prof / "Default" / "Cookies").write_text("db")
    (prof / ".talos.lock").write_text("123")
    (prof / ".talos_session.x1.tmp").write_bytes(b"tmp")
    S.write_records(prof, [{"cookie": _cookie(), "seen_at": S._now()}])
    names = zipfile.ZipFile(export_profile(tmp_path, "id1", tmp_path / "a.zip")).namelist()
    assert names == ["Default/Cookies"]
    names = zipfile.ZipFile(export_profile(tmp_path, "id1", tmp_path / "b.zip", include_session=True)).namelist()
    # nunca el candado ni el temporal; con la sesión va el manifiesto con la carpeta de origen
    assert sorted(names) == [".talos_export.json", ".talos_session", "Default/Cookies"]
