"""IndexedDB en el traspaso navegador↔HTTP (opt-in ``indexed_db=True``): pruebas SIN navegador, con el formato que da
``context.storage_state(indexed_db=True)`` de Playwright 1.51+ (valores planos ``value`` y serializados
``valueEncoded``). Cubre la vista JSON, las reglas, el ámbito de origen, la censura, la persistencia sellada, el
estado para un contexto nuevo y que apagado sea idéntico. Datos sintéticos."""
from __future__ import annotations

import json
import logging
import warnings

import pytest

from talos import seal as SEAL
from talos import webstorage as W
from talos.cookiesession import TalosSession

TOK = "aaaa.bbbb.cccc-sintetico"
A = "http://127.0.0.1:8123"
B = "http://127.0.0.2:8123"


def _o(pares):
    return {"o": [{"k": k, "v": v} for k, v in pares], "id": 1}


def _bases(token=TOK):
    """Una SPA tipo Firebase: registro con ``keyPath`` serializado (fecha, binario, Blob vacío), otro plano con clave
    explícita (cadena y lista)."""
    codif = _o([
        ("k", "authUser"),                              # los primitivos van tal cual (así los da Playwright)
        ("auth", {"o": [{"k": "accessToken", "v": token}, {"k": "uid", "v": "u1"}], "id": 2}),
        ("creado", {"d": "1970-01-01T00:00:00.000Z"}),
        ("bytes", {"ta": {"b": "AQID", "k": "ui8"}}),
        ("blob", {"o": [], "id": 3}),
    ])
    return [{"name": "spa", "version": 1, "stores": [
        {"name": "kv", "autoIncrement": False, "keyPath": "k", "records": [{"valueEncoded": codif}], "indexes": []},
        {"name": "plano", "autoIncrement": False, "indexes": [], "records": [
            {"key": "tok", "value": "token-plano-sintetico"},
            {"key": ["x", 2], "value": {"a": {"b": "profundo"}}},
            {"key": "num", "value": 7},
        ]},
    ]}]


class _Ctx:
    """Contexto falso: ``storage_state`` acepta ``indexed_db`` (o no, como Playwright viejo)."""

    def __init__(self, origenes, acepta_idb=True):
        self.origenes, self.acepta_idb, self.llamadas, self.pages = origenes, acepta_idb, [], []

    def cookies(self, *a, **k):
        return []

    def storage_state(self, **kw):
        self.llamadas.append(dict(kw))
        if kw and not self.acepta_idb:
            raise TypeError("unexpected keyword argument 'indexed_db'")
        return {"cookies": [], "origins": [
            {k: v for k, v in o.items() if k != "indexedDB" or kw.get("indexed_db")} for o in self.origenes]}


def _ctx(**kw):
    return _Ctx([{"origin": A, "localStorage": [{"name": "ls", "value": "uno"}], "indexedDB": _bases()},
                 {"origin": B, "localStorage": [], "indexedDB": _bases("OTRO.token.ajeno")}], **kw)


def _sess(**kw):
    return TalosSession.from_context(_ctx(**kw), web_storage=True, indexed_db=True)


# ---- vista JSON ---------------------------------------------------------------------------------------------------
def test_vista_json_de_registros_planos_y_serializados():
    v = W.vistas_idb(_bases())
    k = W.idb_key("spa", "kv", "authUser")                   # la clave sale del keyPath dentro del valor
    doc = json.loads(v[k])
    assert doc["auth"] == {"accessToken": TOK, "uid": "u1"}
    assert doc["creado"] == "1970-01-01T00:00:00.000Z"       # una fecha es su cadena ISO
    assert doc["bytes"] is None                              # un arreglo tipado no tiene vista
    assert doc["blob"] == {}                                 # Blob: Playwright lo serializa vacío
    assert json.loads(v[W.idb_key("spa", "plano", "tok")]) == "token-plano-sintetico"
    assert json.loads(v[W.idb_key("spa", "plano", ["x", 2])]) == {"a": {"b": "profundo"}}


def test_vista_ignora_ciclos_y_claves_no_json():
    ciclo = {"o": [{"k": "yo", "v": {"ref": 1}}, {"k": "n", "v": {"n": 1}}], "id": 1}
    bases = [{"name": "d", "stores": [{"name": "s", "records": [
        {"key": "c", "valueEncoded": ciclo},
        {"keyEncoded": {"d": "1970-01-01T00:00:00.000Z"}, "value": "x"},      # clave de fecha: no viaja
        {"key": True, "value": "x"},
        {"value": "sin clave ni keyPath"},
    ]}]}]
    v = W.vistas_idb(bases)
    assert set(v) == {W.idb_key("d", "s", "c")}
    assert json.loads(v[W.idb_key("d", "s", "c")]) == {"yo": None, "n": 1}


def test_idb_key_y_validacion():
    assert W._parse_idb_key(W.idb_key("d", "s", ["a", 1])) == ("d", "s", ["a", 1])
    for malo in ("no json", "[1,2,3]", '["d","s",null]', '["d","s",true]', '["","s","k"]', '["d","s",[]]'):
        assert W._parse_idb_key(malo) is None
    with pytest.raises(ValueError):
        W.StorageBinding.make(A, "no-es-ident", area="indexedDB")


# ---- captura y reglas ---------------------------------------------------------------------------------------------
def test_captura_con_indexed_db_y_regla_con_json_path():
    sess = _sess()
    sess.bind_indexeddb_header(A, "spa", "kv", "authUser", json_path="auth.accessToken")
    assert sess.storage_headers(A + "/api") == {"Authorization": "Bearer " + TOK}
    assert sess.storage_headers(B + "/api") == {}                        # nunca a otro origen
    assert sess.get_indexeddb(A, "spa", "kv", "authUser", json_path="auth.uid") == "u1"
    # el registro del otro origen existe pero solo vale con una regla de SU origen
    assert sess.get_indexeddb(B, "spa", "kv", "authUser", json_path="auth.accessToken") == "OTRO.token.ajeno"
    assert sess.get_indexeddb(A, "spa", "kv", "authUser", json_path="auth.accessToken") == TOK


def test_regla_sobre_registro_cadena_y_sin_cadena_no_manda_nada():
    sess = _sess()
    sess.bind_indexeddb_header(A, "spa", "plano", "tok", header="X-Tok", scheme=None)
    assert sess.storage_headers(A + "/x") == {"X-Tok": "token-plano-sintetico"}
    sess.bind_indexeddb_header(A, "spa", "plano", "num", header="X-Num", scheme=None)          # un número: RN-02
    sess.bind_indexeddb_header(A, "spa", "kv", "ausente", header="X-Aus", json_path="a.b", scheme=None)
    sess.bind_indexeddb_header(A, "spa", "plano", ["x", 2], header="X-Obj", scheme=None)       # objeto sin json_path
    assert sess.storage_headers(A + "/x") == {"X-Tok": "token-plano-sintetico"}


def test_regla_sin_area_nunca_lee_indexeddb():
    sess = _sess()
    sess.bind_storage_header(A, W.idb_key("spa", "plano", "tok"), header="X-T", scheme=None)
    assert sess.storage_headers(A + "/x") == {}


def test_apagado_es_identico():
    ctx = _ctx()
    sess = TalosSession.from_context(ctx, web_storage=True)
    assert ctx.llamadas == [{}]                                          # storage_state() sin argumentos, como hoy
    assert sess._web.idb == {} and all("indexedDB" not in a for a in sess._web.datos.values())
    assert "indexedDB" not in json.dumps(sess._web.to_doc())
    assert "idb" not in repr(sess._web)
    with pytest.raises(ValueError):
        TalosSession.from_context(ctx, indexed_db=True)                  # exige web_storage=True


def test_playwright_viejo_degrada_a_solo_localstorage(caplog):
    caplog.set_level(logging.WARNING)
    sess = _sess(acepta_idb=False)
    assert sess.get_storage(A, "ls") == "uno" and sess._web.idb == {}
    assert "talos_indexeddb_unsupported" in caplog.text


def test_tope_de_tamano_omite_almacenes(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(W, "_MAX_IDB_BYTES", 400)
    sess = _sess()
    assert "talos_indexeddb_truncated" in caplog.text
    assert sum(len(st["records"]) for b in sess._web.idb[A] for st in b["stores"]) < 4


# ---- censura ----------------------------------------------------------------------------------------------------
def test_los_valores_no_aparecen_en_repr_ni_logs(caplog):
    caplog.set_level(logging.DEBUG)
    sess = _sess()
    sess.bind_indexeddb_header(A, "spa", "kv", "authUser", json_path="auth.accessToken")
    sess.storage_headers(A + "/api")
    for t in (repr(sess), repr(vars(sess)), repr(sess._web), str(sess._web), repr(sess.storage_bindings),
              repr(sess.storage_candidates()), caplog.text):
        assert TOK not in t and "token-plano-sintetico" not in t
    with pytest.raises(TypeError):
        import pickle
        pickle.dumps(sess._web)


def test_candidatas_listan_el_jwt_de_indexeddb_sin_valores():
    from base64 import urlsafe_b64encode as b64
    cab = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    jwt = f"{cab}.eyJzdWIiOiJ4In0.firma"
    ctx = _Ctx([{"origin": A, "localStorage": [], "indexedDB": [
        {"name": "d", "stores": [{"name": "s", "records": [{"key": "k", "value": {"t": {"jwt": jwt}}}]}]}]}])
    sess = TalosSession.from_context(ctx, web_storage=True, indexed_db=True)
    c = sess.storage_candidates()
    assert c == [{"origin": A, "area": "indexedDB", "key": W.idb_key("d", "s", "k"), "json_path": "t.jwt",
                  "kind": "jwt", "length": len(jwt)}]
    assert jwt not in repr(c)


# ---- renovación y persistencia ----------------------------------------------------------------------------------
def test_set_indexeddb_deja_pendiente_y_usa_el_nuevo():
    sess = _sess()
    sess.bind_indexeddb_header(A, "spa", "kv", "authUser", json_path="auth.accessToken")
    sess.set_indexeddb(A, "spa", "kv", "authUser", "NUEVO", json_path="auth.accessToken")
    assert sess.storage_headers(A + "/x") == {"Authorization": "Bearer NUEVO"}
    assert sess.storage_renewed
    with pytest.raises(ValueError):
        sess.set_indexeddb(A, "spa", "kv", "authUser", "no es json")      # sin json_path: JSON de todo el registro


def test_recaptura_conserva_lo_pendiente():
    sess = _sess()
    sess.set_indexeddb(A, "spa", "kv", "authUser", "NUEVO", json_path="auth.accessToken")
    sess.capture_storage(_ctx(), indexed_db=True)
    assert sess.get_indexeddb(A, "spa", "kv", "authUser", json_path="auth.accessToken") == "NUEVO"


def test_guardar_y_cargar_sellado_incluye_indexeddb(monkeypatch, tmp_path):
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    clave = SEAL.generate_key()
    sess = _sess()
    sess.bind_indexeddb_header(A, "spa", "kv", "authUser", json_path="auth.accessToken")
    sess.set_indexeddb(A, "spa", "kv", "authUser", "RENOVADO.sintetico", json_path="auth.accessToken")
    ruta = sess.save(tmp_path / "s.sesion", seal_key=clave)
    crudo = ruta.read_bytes()
    assert SEAL.is_sealed(crudo) and TOK.encode() not in crudo and b"RENOVADO" not in crudo
    otra = TalosSession.load(ruta, seal_key=clave)
    assert otra.storage_headers(A + "/x") == {"Authorization": "Bearer RENOVADO.sintetico"}
    assert otra.storage_renewed and otra.get_indexeddb(A, "spa", "plano", "tok") == "token-plano-sintetico"
    # el estado crudo viaja (fecha y binario incluidos) para reponerlo en un contexto nuevo
    est = otra.storage_state()
    assert est["cookies"] == [] and {o["origin"] for o in est["origins"]} == {A, B}
    kv = next(o for o in est["origins"] if o["origin"] == A)["indexedDB"][0]["stores"][0]["records"][0]["valueEncoded"]
    cod = {p["k"]: p["v"] for p in kv["o"]}
    assert cod["creado"] == {"d": "1970-01-01T00:00:00.000Z"} and cod["bytes"]["ta"]["k"] == "ui8"
    assert {p["k"]: p["v"] for p in cod["auth"]["o"]}["accessToken"] == "RENOVADO.sintetico"   # renovado aplicado
    from talos.session_cookies import SessionFileError
    with pytest.raises(SessionFileError):
        TalosSession.load(ruta, seal_key=SEAL.generate_key())            # otra clave: no abre


def test_guardar_sin_clave_ni_dpapi_no_escribe_en_claro(monkeypatch, tmp_path):
    from talos.session_cookies import SessionFileError
    monkeypatch.setattr(SEAL, "has_dpapi", lambda: False)
    monkeypatch.delenv(SEAL.ENV_KEY, raising=False)
    monkeypatch.delenv(SEAL.ENV_KEY_FILE, raising=False)
    with pytest.raises(SessionFileError):
        _sess().save(tmp_path / "s.sesion")
    assert not (tmp_path / "s.sesion").exists()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        _sess().save(tmp_path / "s.sesion", allow_plaintext=True)
    assert TalosSession.load(tmp_path / "s.sesion", allow_plaintext=True).get_indexeddb(
        A, "spa", "plano", "tok") == "token-plano-sintetico"


def test_documento_viejo_sin_idb_carga_igual():
    st = W.WebStorageState.from_doc({"data": {A: {"localStorage": {"a": "b"}}}, "bindings": [], "pending": []})
    assert st.idb == {} and st.get(A, "a") == "b"


# ---- hojas renovadas en el estado crudo ---------------------------------------------------------------------------
def test_aplicar_renovado_idb_en_valores_planos_y_serializados():
    bases = _bases()
    k = W.idb_key("spa", "plano", ["x", 2])
    W.aplicar_renovado_idb(bases, k, '{"a":{"b":"profundo"}}', '{"a":{"b":"nuevo","c":[1,{"d":"e"}]}}')
    reg = bases[0]["stores"][1]["records"][1]
    assert reg["value"] == {"a": {"b": "nuevo", "c": [1, {"d": "e"}]}}
    kv = W.idb_key("spa", "kv", "authUser")
    previo = W.vistas_idb(_bases())[kv]
    nuevo = json.loads(previo)
    nuevo["auth"]["accessToken"] = "N"
    del nuevo["auth"]["uid"]
    nuevo["auth"]["extra"] = {"x": 1}
    W.aplicar_renovado_idb(bases, kv, previo, json.dumps(nuevo))
    vista = json.loads(W.vistas_idb(bases)[kv])
    assert vista["auth"] == {"accessToken": "N", "extra": {"x": 1}}
    assert vista["creado"] == "1970-01-01T00:00:00.000Z"
    enc = bases[0]["stores"][0]["records"][0]["valueEncoded"]
    assert {p["k"]: p["v"] for p in enc["o"]}["bytes"]["ta"]["k"] == "ui8"        # lo que no es JSON queda intacto
