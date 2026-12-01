"""IndexedDB en ``LiveSession.from_context(web_storage=True, indexed_db=True)``, con Chromium real.

Reutiliza la SPA sintética de ``test_webstorage_idb_real`` (127.0.0.1, puerto libre; el token vive en IndexedDB, no en
``localStorage``). Cubre: apagado = idéntico (sin IndexedDB capturada, 401, ``sync()`` sin clave ``storage``);
``indexed_db`` sin ``web_storage`` es un error; encendido, la vía HTTP llega al dato; lo renovado por HTTP vuelve al
registro vivo en ``sync()``; un cambio del navegador gana (compare-and-set) y la sesión lo toma; y lo que el
navegador renueva solo (sin HTTP) llega a la sesión en la próxima ``sync()``. Datos sintéticos."""
from __future__ import annotations

import json

import pytest

from tests import test_webstorage_real as R
from tests.test_webstorage_idb_real import JS_ESCRIBIR, JS_LEER, _vincular, sesion_idb  # noqa: F401
from tests.test_webstorage_real import _req
from talos.livesession import LiveSession

navegador, srv, cliente = R.navegador, R.srv, R.cliente


def test_apagado_es_identico_y_el_flag_exige_web_storage(cliente, srv, sesion_idb):  # noqa: F811
    with pytest.raises(ValueError):
        LiveSession.from_context(sesion_idb.ctx, indexed_db=True)
    live = LiveSession.from_context(sesion_idb.ctx, web_storage=True)
    try:
        assert live._web.idb == {} and live._idb_vivo is False
        assert _req(cliente, live)("GET", srv.a.base + "/api/data").status_code == 401
        assert "storage" not in live.sync()
    finally:
        live.close()


def test_con_indexed_db_la_via_http_llega_al_dato(cliente, srv, sesion_idb):  # noqa: F811
    live = LiveSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    try:
        req = _req(cliente, live)
        assert req("GET", srv.a.base + "/api/data").status_code == 401        # capturar no manda nada
        _vincular(live, srv)
        assert req("GET", srv.a.base + "/api/data").status_code == 200
        assert srv.a.ultimo_token == sesion_idb.token
    finally:
        live.close()


def test_sync_devuelve_lo_renovado_por_http_y_close_lo_entrega(cliente, srv, sesion_idb):  # noqa: F811
    live = LiveSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    try:
        _vincular(live, srv)
        r = _req(cliente, live)("POST", srv.a.base + "/api/refresh", body="{}", content_type="application/json")
        nuevo = json.loads(r.text)["access_token"]
        live.set_indexeddb(srv.a.base, "spa", "kv", "authUser", nuevo, json_path="auth.accessToken")
        r = live.sync()
        assert r["storage"] == {"updated": 1, "unchanged": 0, "conflict": 0, "skipped": 0}
        reg = sesion_idb.page.evaluate(JS_LEER)
        assert reg["token"] == nuevo and reg["uid"] == "u1" and reg["fecha"] is True and reg["bytes"] == [1, 2, 3]
        assert live.get_indexeddb(srv.a.base, "spa", "kv", "authUser", json_path="auth.accessToken") == nuevo
        assert _req(cliente, live)("GET", srv.a.base + "/api/data").status_code == 200
        assert srv.a.ultimo_token == nuevo
        # un segundo cambio del HTTP lo entrega close()
        tercero = "TERCERO.sintetico.valor"
        live.set_indexeddb(srv.a.base, "spa", "kv", "authUser", tercero, json_path="auth.accessToken")
    finally:
        live.close()
    assert sesion_idb.page.evaluate(JS_LEER)["token"] == tercero


def test_gana_el_navegador_y_la_sesion_toma_su_valor(cliente, srv, sesion_idb):  # noqa: F811
    live = LiveSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    try:
        _vincular(live, srv)
        live.set_indexeddb(srv.a.base, "spa", "kv", "authUser", "DE-HTTP", json_path="auth.accessToken")
        sesion_idb.page.evaluate(JS_ESCRIBIR, "DEL-NAVEGADOR")
        r = live.sync()
        assert r["storage"]["conflict"] == 1
        assert sesion_idb.page.evaluate(JS_LEER)["token"] == "DEL-NAVEGADOR"
        assert live.get_indexeddb(srv.a.base, "spa", "kv", "authUser", json_path="auth.accessToken") == "DEL-NAVEGADOR"
        assert not live.storage_renewed
    finally:
        live.close()


def test_lo_que_el_navegador_renueva_solo_llega_en_el_proximo_sync(cliente, srv, sesion_idb):  # noqa: F811
    live = LiveSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    try:
        _vincular(live, srv)
        sesion_idb.page.evaluate(JS_ESCRIBIR, "NAVEGADOR-RENOVO")
        assert live.get_indexeddb(srv.a.base, "spa", "kv", "authUser",
                                  json_path="auth.accessToken") == sesion_idb.token      # aún la foto vieja
        r = live.sync()
        assert r["storage"]["conflict"] == 0
        assert live.get_indexeddb(srv.a.base, "spa", "kv", "authUser",
                                  json_path="auth.accessToken") == "NAVEGADOR-RENOVO"
        assert live.storage_headers(srv.a.base + "/api/data") == {"Authorization": "Bearer NAVEGADOR-RENOVO"}
    finally:
        live.close()
