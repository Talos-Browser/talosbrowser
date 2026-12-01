"""Almacenamiento web en el traspaso navegadorâ†’HTTP (opt-in, :mod:`talos.webstorage`), con dobles: sin red ni
navegador. Las pruebas con Chromium real y servidores locales estÃ¡n en ``test_webstorage_real.py``.

Riesgos que cubre: el token viaja a otro origen (directo, por puerto o esquema distinto, tras una redirecciÃ³n
301/302/303/307/308 o un autoenvÃ­o, aunque la cadena vuelva al origen o el destino estÃ© en el ``scope``); un valor del
almacenamiento inyecta cabeceras (CR/LF); una regla mal formada (origen con ruta o credenciales, ``Cookie``/``Host``);
el valor aparece en ``repr``, logs, mensajes de error, WARC o en el archivo guardado; la vuelta al navegador pisa un
token mÃ¡s nuevo del navegador (dos escritores) o pierde uno llegado durante la entrega; sin DPAPI se guarda en claro
sin pedirlo. Y con el flag apagado, nada cambia. Valores sintÃ©ticos."""
from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import pickle
import warnings

import pytest

from talos import webstorage as W
from talos.cookiesession import TalosSession
from talos.httpflow import send
from talos.session_cookies import SessionFileError

A = "http://127.0.0.1:8123"
B = "http://127.0.0.2:8123"
TOKEN = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJkZW1vIn0.FIRMA-SINTETICA-QWERTY-0123456789"
REFRESCO = "REFRESCO-SINTETICO-abcdefghijklmnop"
AUTH = json.dumps({"access_token": TOKEN, "refresh_token": REFRESCO, "user": "demo"}, separators=(",", ":"))


# ---- dobles ----------------------------------------------------------------------------------------------------
class _Pagina:
    """PÃ¡gina doble: ``evaluate`` sin argumento lee su sessionStorage; con ``[Ã¡rea, cambios]`` aplica el mismo
    compare-and-set que el JS de :data:`talos.webstorage._JS_CAS`."""

    def __init__(self, ctx, url, session=None, origen_js=None, al_evaluar=None):
        self.ctx, self.url, self.ss = ctx, url, dict(session or {})
        self.origen_js, self.al_evaluar, self.rutas = origen_js, al_evaluar, 0

    def evaluate(self, js, arg=None):
        if arg is None:
            return [self.origen_js or W.origin_of(self.url), dict(self.ss)]
        if self.al_evaluar:
            self.al_evaluar()
        area, cambios = arg
        s = self.ctx.ls.setdefault(W.origin_of(self.url), {}) if area == "localStorage" else self.ss
        r = []
        for k, previo, nuevo in cambios:
            actual = s.get(k)
            if actual == nuevo:
                r.append(0)
                continue
            if actual != previo:
                r.append(-1)
                continue
            if nuevo is None:
                s.pop(k, None)
            else:
                s[k] = nuevo
            r.append(1)
        return r

    def route(self, patron, fn):
        self.rutas += 1

    def goto(self, url, **kw):
        self.url = url

    def close(self):
        self.ctx.pages.remove(self)
        self.ctx.cerradas += 1


class _Ctx:
    def __init__(self, ls=None):
        self.ls = {o: dict(d) for o, d in (ls or {}).items()}
        self.pages: list = []
        self.cerradas = 0

    def cookies(self):
        return []

    def storage_state(self):
        return {"cookies": [], "origins": [{"origin": o, "localStorage": [{"name": k, "value": v} for k, v in d.items()]}
                                           for o, d in self.ls.items()]}

    def abrir(self, url, **kw):
        p = _Pagina(self, url, **kw)
        self.pages.append(p)
        return p

    def new_page(self):
        return self.abrir("about:blank")


class _Resp:
    def __init__(self, status=200, headers=None, text=""):
        self.status_code, self.headers, self.text = status, dict(headers or {}), text


def _uno(rutas):
    """``one`` doble: ``rutas[url] = _Resp``; anota (mÃ©todo, url, cabeceras) de cada salto."""
    vistos = []

    def one(method, url, headers, body, timeout):
        vistos.append((method, url, dict(headers)))
        return rutas.get(url) or _Resp(200, text="ok")
    one.vistos = vistos
    return one


def _sesion(**bind):
    ctx = _Ctx({A: {"auth": AUTH, "jwt": TOKEN}})
    s = TalosSession.from_context(ctx, web_storage=True)
    if bind is not None:
        kw = {"json_path": "access_token"}
        kw.update(bind)
        s.bind_storage_header(A, kw.pop("key", "auth"), **kw)
    return s


def _auth(cab):
    return {k.lower(): v for k, v in cab.items()}.get("authorization")


# ---- apagado = idÃ©ntico ------------------------------------------------------------------------------------------
def test_sin_activar_nada_cambia():
    ctx = _Ctx({A: {"auth": AUTH}})
    s = TalosSession.from_context(ctx)
    assert s._web is None and s.storage_headers(A + "/api") == {} and s.storage_bindings == ()
    one = _uno({})
    r = send(one, s, "GET", A + "/api", headers={"Accept": "x"})
    assert one.vistos == [("GET", A + "/api", {"Accept": "x"})]
    assert r.talos.secret_headers == []


def test_capturar_sin_regla_no_manda_nada():
    ctx = _Ctx({A: {"auth": AUTH}})
    s = TalosSession.from_context(ctx, web_storage=True)
    assert s.get_storage(A, "auth", json_path="access_token") == TOKEN
    one = _uno({})
    send(one, s, "GET", A + "/api")
    assert one.vistos[0][2] == {}


# ---- la regla ----------------------------------------------------------------------------------------------------
def test_regla_mismo_origen_con_json_path():
    s = _sesion()
    assert s.storage_headers(A + "/api/x?y=1") == {"Authorization": "Bearer " + TOKEN}
    assert s.storage_headers("http://127.0.0.1:8124/x") == {}        # otro puerto = otro origen
    assert s.storage_headers("http://127.0.0.1/x") == {}
    assert s.storage_headers("https://127.0.0.1:8123/x") == {}      # otro esquema = otro origen
    assert s.storage_headers(B + "/api") == {}
    assert s.storage_headers("ftp://127.0.0.1:8123/") == {}


def test_regla_valor_crudo_y_cabecera_propia():
    s = _sesion(key="jwt", json_path=None, header="X-Api-Token", scheme=None)
    assert s.storage_headers(A + "/") == {"X-Api-Token": TOKEN}


def test_origen_por_defecto_normalizado():
    s = TalosSession()
    s._estado_web().replace_captured({"https://app.ejemplo.test": {"localStorage": {"t": "abc"}}})
    s.bind_storage_header("HTTPS://App.Ejemplo.test:443/", "t", scheme="Token")
    assert s.storage_headers("https://app.ejemplo.test/x") == {"Authorization": "Token abc"}
    assert s.storage_headers("https://app.ejemplo.test:443/x") == {"Authorization": "Token abc"}
    assert s.storage_headers("http://app.ejemplo.test/x") == {}


def test_ruta_json_ausente_o_valor_no_json_no_manda():
    s = _sesion(json_path="no.existe")
    assert s.storage_headers(A + "/") == {}
    s2 = _sesion(key="jwt", json_path="access_token")              # 'jwt' no es JSON
    assert s2.storage_headers(A + "/") == {}
    s3 = TalosSession()
    s3._estado_web().replace_captured({A: {"localStorage": {"l": json.dumps({"t": [{"v": "uno"}, {"v": "dos"}]})}}})
    s3.bind_storage_header(A, "l", json_path=["t", "1", "v"])
    assert s3.storage_headers(A + "/") == {"Authorization": "Bearer dos"}
    s4 = TalosSession()
    s4._estado_web().replace_captured({A: {"localStorage": {"l": json.dumps({"t": 5})}}})
    s4.bind_storage_header(A, "l", json_path="t")                   # no es cadena: no se inventa
    assert s4.storage_headers(A + "/") == {}


@pytest.mark.parametrize("malo", ["abc\r\nX-Inyectada: 1", "abc\nX: 1", "abc\x00", "Ã±andÃº"])
def test_valor_con_caracteres_de_control_no_se_manda(malo):
    s = TalosSession()
    s._estado_web().replace_captured({A: {"localStorage": {"t": malo}}})
    s.bind_storage_header(A, "t")
    assert s.storage_headers(A + "/") == {}
    one = _uno({})
    send(one, s, "GET", A + "/")
    assert one.vistos[0][2] == {}


@pytest.mark.parametrize("origen", [A + "/ruta", "http://u:clave-secreta@127.0.0.1:8123", A + "?q=1", A + "#f",
                                    "ftp://127.0.0.1", "127.0.0.1:8123", "", None])
def test_origen_invalido(origen):
    with pytest.raises(ValueError) as e:
        TalosSession().bind_storage_header(origen, "k")
    assert "clave-secreta" not in str(e.value)


@pytest.mark.parametrize("cab", ["Cookie", "host", "Proxy-Authorization", "Content-Length", "Mala Cabecera",
                                 "X:Y", "", "Transfer-Encoding"])
def test_cabecera_reservada_o_invalida(cab):
    with pytest.raises(ValueError):
        TalosSession().bind_storage_header(A, "k", header=cab)


def test_esquema_area_y_json_path_invalidos():
    s = TalosSession()
    with pytest.raises(ValueError):
        s.bind_storage_header(A, "k", scheme="Bearer x")
    with pytest.raises(ValueError):
        s.bind_storage_header(A, "k", area="indexedDB")
    with pytest.raises(ValueError):
        s.bind_storage_header(A, "k", json_path="a..b")
    with pytest.raises(ValueError):
        s.bind_storage_header(A, "")
    with pytest.raises(ValueError):
        s.bind_storage_header(A, "k", scope=[B + "/api"])


def test_reglas_solapadas_y_reemplazo():
    s = _sesion()
    with pytest.raises(ValueError):
        s.bind_storage_header(A, "jwt")                              # otra regla Authorization en el mismo origen
    s.bind_storage_header(A, "auth", json_path="refresh_token")     # misma (origen, clave, cabecera): reemplaza
    assert len(s.storage_bindings) == 1
    assert s.storage_headers(A + "/") == {"Authorization": "Bearer " + REFRESCO}
    s.bind_storage_header(A, "jwt", header="X-Otra", scheme=None)  # otra cabecera: convive
    assert s.storage_headers(A + "/") == {"Authorization": "Bearer " + REFRESCO, "X-Otra": TOKEN}
    assert s.unbind_storage_header(A, "auth") == 1
    assert s.storage_headers(A + "/") == {"X-Otra": TOKEN}


def test_scope_explicito_directo():
    s = _sesion(scope=[B])
    assert s.storage_headers(B + "/api") == {"Authorization": "Bearer " + TOKEN}
    assert s.storage_headers("http://127.0.0.3:8123/api") == {}


# ---- el bucle de saltos: nunca a otro origen -------------------------------------------------------------------
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redireccion_a_otro_origen_no_lleva_el_token_ni_con_scope(status):
    s = _sesion(scope=[B])                                           # B estÃ¡ en el Ã¡mbito: directo SÃ viajarÃ­a
    one = _uno({A + "/r": _Resp(status, {"Location": B + "/eco"})})
    r = send(one, s, "POST" if status in (307, 308) else "GET", A + "/r", body="x" if status in (307, 308) else None)
    assert [u for _, u, _ in one.vistos] == [A + "/r", B + "/eco"]
    assert _auth(one.vistos[0][2]) == "Bearer " + TOKEN
    assert _auth(one.vistos[1][2]) is None
    assert r.talos.secret_headers == ["authorization"]


@pytest.mark.parametrize("destino", ["http://127.0.0.1:8124/eco", "https://127.0.0.1:8123/eco", B + "/eco"])
def test_redireccion_ida_y_vuelta_no_recupera_el_token(destino):
    s = _sesion(scope=[B])
    one = _uno({A + "/r": _Resp(302, {"Location": destino}), destino: _Resp(302, {"Location": A + "/fin"})})
    send(one, s, "GET", A + "/r")
    assert [u for _, u, _ in one.vistos] == [A + "/r", destino, A + "/fin"]
    assert [_auth(h) for _, _, h in one.vistos] == ["Bearer " + TOKEN, None, None]


def test_redireccion_mismo_origen_conserva_el_token():
    s = _sesion()
    one = _uno({A + "/r": _Resp(302, {"Location": "/dentro"})})
    send(one, s, "GET", A + "/r")
    assert [_auth(h) for _, _, h in one.vistos] == ["Bearer " + TOKEN, "Bearer " + TOKEN]


def test_autoenvio_a_otro_origen_no_lleva_el_token():
    s = _sesion(scope=[B])
    form = (f"<html><body onload='document.forms[0].submit()'><form method='post' action='{B}/acs'>"
            "<input type='hidden' name='SAMLResponse' value='firmado'></form></body></html>")
    one = _uno({A + "/sso": _Resp(200, {"Content-Type": "text/html"}, form)})
    r = send(one, s, "GET", A + "/sso", follow_autopost=True, autopost_hosts=["127.0.0.2"])
    assert [(m, u) for m, u, _ in one.vistos] == [("GET", A + "/sso"), ("POST", B + "/acs")]
    assert _auth(one.vistos[1][2]) is None
    assert r.talos.autopost and r.talos.autopost[0].followed


def test_cabecera_explicita_de_quien_llama_manda():
    s = _sesion()
    one = _uno({})
    r = send(one, s, "GET", A + "/", headers={"authorization": "Basic propia"})
    assert one.vistos[0][2] == {"authorization": "Basic propia"}
    assert r.talos.secret_headers == []


def test_sesion_doble_sin_storage_headers_no_rompe():
    class _Doble:
        def cookie_header(self, url, explicit=True):
            return None

        def extract(self, url, sc):
            return False

        def storage_headers(self, url):
            raise RuntimeError("roto")

    one = _uno({})
    send(one, _Doble(), "GET", A + "/")
    assert one.vistos[0][2] == {}


# ---- candidatas: listar sin valores ------------------------------------------------------------------------------
def test_candidatas_listan_sin_valores():
    ctx = _Ctx({A: {"auth": AUTH, "jwt": TOKEN, "tema": "oscuro", "session_id": "S" * 20,
                    "perfil": json.dumps({"nombre": "demo", "idioma": "es"})}})
    s = TalosSession.from_context(ctx, web_storage=True)
    cands = s.storage_candidates()
    vistas = {(c["key"], c["json_path"], c["kind"]) for c in cands}
    assert ("jwt", None, "jwt") in vistas
    assert ("auth", "access_token", "jwt") in vistas
    assert ("auth", "refresh_token", "name") in vistas
    assert ("session_id", None, "name") in vistas
    assert not any(c["key"] in ("tema", "perfil") for c in cands)
    texto = repr(cands)
    assert TOKEN not in texto and REFRESCO not in texto and "S" * 20 not in texto
    assert s.storage_headers(A + "/") == {}                          # listar no crea reglas


# ---- secretos: repr, logs, pickle ---------------------------------------------------------------------------------
def test_repr_logs_y_pickle_sin_valores(caplog):
    caplog.set_level(logging.DEBUG)
    ctx = _Ctx({A: {"auth": AUTH}})
    ctx.abrir(A + "/app", session={"tab": TOKEN})
    s = TalosSession.from_context(ctx, web_storage=True)
    regla = s.bind_storage_header(A, "auth", json_path="access_token")
    one = _uno({A + "/r": _Resp(302, {"Location": B + "/x"})})
    r = send(one, s, "GET", A + "/r")
    s.set_storage(A, "auth", "NUEVO-" + TOKEN, json_path="access_token")
    s.storage_to_context(ctx)
    for texto in (repr(s), str(s), repr(vars(s)), repr(s._web), str(s._web), repr(regla), repr(s.storage_bindings),
                  repr(r.talos), caplog.text):
        assert TOKEN not in texto and REFRESCO not in texto
    with pytest.raises(TypeError):
        pickle.dumps(s._web)


# ---- vuelta al navegador: compare-and-set -------------------------------------------------------------------------
def test_vuelta_con_pagina_abierta_y_json_conservado():
    ctx = _Ctx({A: {"auth": AUTH}})
    ctx.abrir(A + "/app")
    s = TalosSession.from_context(ctx, web_storage=True)
    s.bind_storage_header(A, "auth", json_path="access_token")
    s.set_storage(A, "auth", "TOKEN-RENOVADO-1", json_path="access_token")
    assert s.storage_renewed and s.storage_headers(A + "/") == {"Authorization": "Bearer TOKEN-RENOVADO-1"}
    assert s.storage_to_context(ctx) == {"updated": 1, "unchanged": 0, "conflict": 0, "skipped": 0}
    doc = json.loads(ctx.ls[A]["auth"])
    assert doc == {"access_token": "TOKEN-RENOVADO-1", "refresh_token": REFRESCO, "user": "demo"}
    assert not s.storage_renewed
    assert s.storage_to_context(ctx) == {"updated": 0, "unchanged": 0, "conflict": 0, "skipped": 0}


def test_vuelta_sin_pagina_usa_pagina_temporal_y_la_cierra():
    ctx = _Ctx({A: {"auth": AUTH}})
    s = TalosSession.from_context(ctx, web_storage=True)
    s.set_storage(A, "nuevo", "v1")
    assert s.storage_to_context(ctx)["updated"] == 1
    assert ctx.ls[A]["nuevo"] == "v1" and ctx.pages == [] and ctx.cerradas == 1


def test_dos_escritores_gana_el_navegador_mas_nuevo():
    """Carrera: el navegador renueva el token (su JS) mientras HTTP tambiÃ©n lo renueva. La vuelta no lo pisa."""
    ctx = _Ctx({A: {"auth": AUTH}})
    ctx.abrir(A + "/app")
    s = TalosSession.from_context(ctx, web_storage=True)
    s.set_storage(A, "auth", "DE-HTTP", json_path="access_token")
    ctx.ls[A]["auth"] = json.dumps({"access_token": "DEL-NAVEGADOR"})   # el navegador renovÃ³ entretanto
    assert s.storage_to_context(ctx) == {"updated": 0, "unchanged": 0, "conflict": 1, "skipped": 0}
    assert json.loads(ctx.ls[A]["auth"]) == {"access_token": "DEL-NAVEGADOR"}
    assert not s.storage_renewed                                     # el conflicto se da por resuelto (navegador)


def test_cambio_llegado_durante_la_entrega_no_se_pierde():
    ctx = _Ctx({A: {"auth": AUTH}})
    s = TalosSession.from_context(ctx, web_storage=True)
    ctx.abrir(A + "/app", al_evaluar=lambda: s.set_storage(A, "auth", "SEGUNDO", json_path="access_token"))
    s.set_storage(A, "auth", "PRIMERO", json_path="access_token")
    assert s.storage_to_context(ctx)["updated"] == 1
    assert s.storage_renewed                                          # el SEGUNDO sigue pendiente
    assert s.get_storage(A, "auth", json_path="access_token") == "SEGUNDO"
    ctx.pages[0].al_evaluar = None
    assert s.storage_to_context(ctx)["updated"] == 1
    assert json.loads(ctx.ls[A]["auth"])["access_token"] == "SEGUNDO"


def test_previo_es_el_del_navegador_y_volver_al_original_anula():
    ctx = _Ctx({A: {"t": "orig"}})
    s = TalosSession.from_context(ctx, web_storage=True)
    s.set_storage(A, "t", "uno")
    s.set_storage(A, "t", "dos")
    assert s._web.pendientes[(A, "localStorage", "t")] == ("orig", "dos")
    s.set_storage(A, "t", "orig")
    assert not s.storage_renewed


def test_session_storage_sin_pagina_queda_pendiente():
    ctx = _Ctx({})
    s = TalosSession()
    s.set_storage(A, "tab", "v", area="sessionStorage")
    assert s.storage_to_context(ctx) == {"updated": 0, "unchanged": 0, "conflict": 0, "skipped": 1}
    assert s.storage_renewed and ctx.pages == []
    p = ctx.abrir(A + "/app")
    assert s.storage_to_context(ctx)["updated"] == 1 and p.ss == {"tab": "v"}


def test_captura_nueva_no_revierte_lo_pendiente():
    ctx = _Ctx({A: {"auth": AUTH}})
    s = TalosSession.from_context(ctx, web_storage=True)
    s.set_storage(A, "auth", "PENDIENTE", json_path="access_token")
    s.capture_storage(ctx)
    assert s.get_storage(A, "auth", json_path="access_token") == "PENDIENTE"


def test_session_storage_con_origen_falso_se_descarta():
    ctx = _Ctx({})
    ctx.abrir(A + "/app", session={"tab": "bueno"})
    ctx.abrir("http://127.0.0.3:9/x", session={"tab": "malo"}, origen_js=A)   # el JS dice ser A: no se cree
    s = TalosSession.from_context(ctx, web_storage=True)
    assert s.get_storage(A, "tab", area="sessionStorage") == "bueno"
    assert s.get_storage("http://127.0.0.3:9", "tab") is None


def test_captura_filtrada_por_url():
    ctx = _Ctx({A: {"k": "a"}, B: {"k": "b"}})
    s = TalosSession.from_context(ctx, url=B + "/x", web_storage=True)
    assert s.get_storage(B, "k") == "b" and s.get_storage(A, "k") is None


def test_contexto_roto_no_revienta():
    class _Roto:
        pages = property(lambda self: (_ for _ in ()).throw(RuntimeError("x")))

        def cookies(self):
            raise RuntimeError("muerto")

        def storage_state(self):
            raise RuntimeError("muerto")

    s = TalosSession.from_context(_Roto(), web_storage=True)
    assert s.storage_headers(A) == {} and len(s) == 0


# ---- persistencia ------------------------------------------------------------------------------------------------
def _crudo_sin_secretos(raw: bytes):
    for secreto in (TOKEN, REFRESCO, "access_token"):
        for forma in (secreto.encode(), base64.b64encode(secreto.encode()), secreto.encode("utf-16-le")):
            assert forma not in raw


@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")
def test_guardar_cifrado_dpapi_y_cargar(tmp_path):
    s = _sesion(scope=[B])
    s.update([{"name": "SID", "value": "cookie-sintetica-9", "domain": "127.0.0.1", "path": "/"}])
    s.set_storage(A, "auth", "RENOVADO-PENDIENTE", json_path="access_token")
    ruta = s.save(tmp_path / "sesion.talos")
    raw = ruta.read_bytes()
    assert raw.startswith(b"TSS1D")
    _crudo_sin_secretos(raw)
    assert b"cookie-sintetica-9" not in raw and b"RENOVADO-PENDIENTE" not in raw
    s2 = TalosSession.load(ruta)
    assert s2.storage_headers(A + "/") == {"Authorization": "Bearer RENOVADO-PENDIENTE"}
    assert s2.storage_headers(B + "/") == {"Authorization": "Bearer RENOVADO-PENDIENTE"}
    assert s2.storage_renewed and s2.get("SID") == "cookie-sintetica-9"
    assert list(tmp_path.iterdir()) == [ruta]                        # sin temporales huÃ©rfanos
    # Alterado: el MAC de DPAPI lo rechaza, sin contenido en el mensaje.
    malo = bytearray(raw)
    malo[-5] ^= 0xFF
    ruta.write_bytes(bytes(malo))
    with pytest.raises(SessionFileError) as e:
        TalosSession.load(ruta)
    assert TOKEN not in str(e.value)


@pytest.mark.skipif(os.name != "nt", reason="DPAPI solo existe en Windows")
def test_blob_de_cookies_de_sesion_no_se_carga_como_talos_session(tmp_path):
    from talos import session_cookies as SC
    p = tmp_path / "otro"
    p.write_bytes(b"TSS1D" + SC._dpapi(b'{"version":1,"kind":"talos-session"}', protect=True))  # entropÃ­a ajena
    with pytest.raises(SessionFileError):
        TalosSession.load(p)


def test_sin_dpapi_no_guarda_en_claro_sin_pedirlo(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(W, "_hay_dpapi", lambda: False)
    s = _sesion()
    ruta = tmp_path / "sesion.talos"
    with pytest.raises(SessionFileError):
        s.save(ruta)
    assert not ruta.exists() and list(tmp_path.iterdir()) == []
    caplog.set_level(logging.DEBUG)
    with warnings.catch_warnings(record=True) as avisos:
        warnings.simplefilter("always")
        s.save(ruta, allow_plaintext=True)
    assert any("EN CLARO" in str(a.message) for a in avisos)
    assert "talos_session_saved_plaintext" in caplog.text and TOKEN not in caplog.text
    raw = ruta.read_bytes()
    assert raw.startswith(b"TSS1P")
    if os.name != "nt":
        assert (ruta.stat().st_mode & 0o777) == 0o600
    with pytest.raises(SessionFileError):
        TalosSession.load(ruta)                                      # leer en claro tambiÃ©n se pide
    assert TalosSession.load(ruta, allow_plaintext=True).storage_headers(A + "/") == {
        "Authorization": "Bearer " + TOKEN}


def test_archivo_en_claro_no_se_acepta_con_dpapi(tmp_path, monkeypatch):
    p = tmp_path / "plano"
    p.write_bytes(b"TSS1P" + b'{"version":1,"kind":"talos-session"}')
    monkeypatch.setattr(W, "_hay_dpapi", lambda: True)
    with pytest.raises(SessionFileError):
        TalosSession.load(p, allow_plaintext=True)                   # un archivo plantado en claro no fija sesiÃ³n


def test_el_proxy_no_se_guarda_y_la_cargada_exige_egreso(tmp_path, monkeypatch):
    from talos.http import EgressError, make_fetcher
    monkeypatch.setattr(W, "_hay_dpapi", lambda: False)             # para poder leer el contenido guardado
    s = _sesion()
    s.talos_egress = ("http://usuario:clave-proxy@10.9.9.9:3128", False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        ruta = s.save(tmp_path / "s", allow_plaintext=True)
    assert b"clave-proxy" not in ruta.read_bytes() and b"10.9.9.9" not in ruta.read_bytes()
    s2 = TalosSession.load(ruta, allow_plaintext=True)
    assert s2.talos_egress == (None, True)
    with pytest.raises(EgressError):
        make_fetcher(session=s2)


# ---- WARC: censura tambiÃ©n las cabeceras propias de las reglas --------------------------------------------------
def test_warc_censura_la_cabecera_de_la_regla(tmp_path):
    pytest.importorskip("warcio")
    from talos.warc import HttpExchange, exchange_from_response, write_exchange

    def _escribir(secretas, nombre):
        ex = HttpExchange(method="GET", url=A + "/api", request_headers=[("X-Api-Token", TOKEN), ("Accept", "*/*")],
                          status=200, response_headers=[("Content-Type", "text/plain")], secret_headers=secretas)
        info = write_exchange(tmp_path / nombre, ex, b"dato")
        return gzip.decompress(info.path.read_bytes()), info

    sin, _ = _escribir([], "sin_marca.warc.gz")
    assert TOKEN.encode() in sin                                       # la prueba distingue: sin la marca, se verÃ­a
    con, info = _escribir(["x-api-token"], "marcada.warc.gz")
    assert TOKEN.encode() not in con and "x-api-token" in info.redacted
    # La marca sale de resp.talos (lo que el bucle de saltos inyectÃ³).
    s = _sesion(key="jwt", json_path=None, header="X-Api-Token", scheme=None)
    r = send(_uno({}), s, "GET", A + "/api")
    r.request = type("Req", (), {"url": A + "/api", "method": "GET", "headers": {"X-Api-Token": TOKEN}})()
    assert exchange_from_response(r).secret_headers == ["x-api-token"]
