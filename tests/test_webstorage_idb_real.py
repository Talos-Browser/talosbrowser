"""IndexedDB de punta a punta: Chromium real inicia sesión en una SPA sintética (127.0.0.1, puerto libre) que guarda
su token en IndexedDB (no en ``localStorage``) y llama a una API con ``Authorization: Bearer``; después la vía HTTP
de Talos (curl_cffi y httpx) lo usa con una regla explícita. Un segundo origen (127.0.0.2) hace de host ajeno.

Cubre: con ``indexed_db=True`` la vía HTTP llega al dato y sin él recibe 401; el token no llega a 127.0.0.2 ni directo
ni tras un 302; no aparece en repr, logs, evidencia ni WARC; la sesión guardada va cifrada y, cargada, sirve; un
contexto NUEVO repuesto con ``storage_state()`` conserva el registro (fecha y binario incluidos); lo renovado por HTTP
vuelve al registro vivo (con la página abierta y sin ella) conservando los tipos, y no pisa un cambio del navegador.
Reutiliza el servidor y los fixtures de ``test_webstorage_real``. Datos sintéticos."""
from __future__ import annotations

import json
import logging
import os
import warnings

import pytest

from tests import test_webstorage_real as R
from tests.test_webstorage_real import _req, _sin_secretos_en_archivos
from talos import http as H
from talos.cookiesession import TalosSession

# Los fixtures de la prueba hermana (navegador real, servidores 127.0.0.1/127.0.0.2, clientes HTTP).
navegador, srv, cliente = R.navegador, R.srv, R.cliente

SPA_IDB = """<!doctype html><html><head><title>cargando</title></head><body><div id="out"></div><script>
const abrir = () => new Promise((res, rej) => {
  const r = indexedDB.open('spa', 1);
  r.onupgradeneeded = () => { r.result.createObjectStore('kv', {keyPath: 'k'}); r.result.createObjectStore('plano'); };
  r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error);
});
const pedir = (db, almacen, clave) => new Promise((res, rej) => {
  const q = db.transaction(almacen).objectStore(almacen).get(clave);
  q.onsuccess = () => res(q.result); q.onerror = () => rej(q.error);
});
(async () => {
  const db = await abrir();
  let reg = await pedir(db, 'kv', 'authUser');
  if (!reg) {
    const r = await fetch('/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                     body: JSON.stringify({user: 'demo', pass: 'clave-sintetica'})});
    const j = await r.json();
    reg = {k: 'authUser', auth: {accessToken: j.access_token, uid: 'u1'}, creado: new Date(0),
           bytes: new Uint8Array([1, 2, 3]), blob: new Blob(['hola']), mapa: new Map([[1, 2]])};
    await new Promise((res, rej) => {
      const t = db.transaction(['kv', 'plano'], 'readwrite');
      t.objectStore('kv').put(reg);
      t.objectStore('plano').put(j.tab_token, 'tab');
      t.oncomplete = res; t.onerror = () => rej(t.error);
    });
  }
  const d = await fetch('/api/data', {headers: {'Authorization': 'Bearer ' + reg.auth.accessToken}});
  document.getElementById('out').textContent = d.status + ':' + (await d.text());
  document.title = 'listo';
})();
</script></body></html>"""

JS_LEER = """async () => {
  const db = await new Promise((res, rej) => { const r = indexedDB.open('spa'); r.onsuccess = () => res(r.result);
                                               r.onerror = () => rej(r.error); });
  const r = await new Promise((res, rej) => { const q = db.transaction('kv').objectStore('kv').get('authUser');
                                              q.onsuccess = () => res(q.result); q.onerror = () => rej(q.error); });
  db.close();
  if (!r) return null;
  return {token: r.auth.accessToken, uid: r.auth.uid, fecha: r.creado instanceof Date, ms: +r.creado,
          bytes: r.bytes instanceof Uint8Array ? Array.from(r.bytes) : null,
          blob: r.blob instanceof Blob, mapa: r.mapa instanceof Map, blobClase: Object.prototype.toString.call(r.blob),
          mapaPares: r.mapa instanceof Map ? Array.from(r.mapa.entries()) : null};
}"""
JS_ESCRIBIR = """async (token) => {
  const db = await new Promise((res, rej) => { const r = indexedDB.open('spa'); r.onsuccess = () => res(r.result);
                                               r.onerror = () => rej(r.error); });
  const t = db.transaction('kv', 'readwrite'); const os = t.objectStore('kv');
  const r = await new Promise((res) => { const q = os.get('authUser'); q.onsuccess = () => res(q.result); });
  r.auth.accessToken = token; os.put(r);
  await new Promise((res) => { t.oncomplete = res; });
  db.close();
}"""


@pytest.fixture
def sesion_idb(navegador, srv, monkeypatch):
    monkeypatch.setattr(R, "SPA", SPA_IDB)
    ctx = navegador.new_context()
    pg = ctx.new_page()
    pg.goto(srv.a.base + "/")
    pg.wait_for_function("document.title === 'listo'", timeout=30_000)
    assert pg.text_content("#out").startswith("200:")
    reg = pg.evaluate(JS_LEER)
    assert pg.evaluate("localStorage.length") == 0                      # el token NO está en localStorage
    from types import SimpleNamespace
    yield SimpleNamespace(ctx=ctx, page=pg, token=reg["token"], navegador=navegador)
    ctx.close()


def _vincular(sess, srv, **kw):
    sess.bind_indexeddb_header(srv.a.base, "spa", "kv", "authUser", json_path="auth.accessToken", **kw)


def test_con_indexed_db_llega_al_dato_y_sin_el_401(cliente, srv, sesion_idb):
    sin = TalosSession.from_context(sesion_idb.ctx, web_storage=True)            # solo localStorage/sessionStorage
    assert sin._web.idb == {}
    assert _req(cliente, sin)("GET", srv.a.base + "/api/data").status_code == 401

    sess = TalosSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    req = _req(cliente, sess)
    assert req("GET", srv.a.base + "/api/data").status_code == 401              # capturar no manda nada
    cands = {(c["area"], c["json_path"], c["kind"]) for c in sess.storage_candidates()}
    assert ("indexedDB", "auth.accessToken", "jwt") in cands
    _vincular(sess, srv)
    r = req("GET", srv.a.base + "/api/data")
    assert r.status_code == 200 and srv.a.ultimo_token == sesion_idb.token
    assert r.talos.secret_headers == ["authorization"]
    # un registro que es una cadena (sin json_path)
    sess.bind_indexeddb_header(srv.a.base, "spa", "plano", "tab", header="X-Tab-Token", scheme=None)
    assert req("GET", srv.a.base + "/api/tab").status_code == 200


def test_el_token_de_indexeddb_no_llega_a_otro_origen(cliente, srv, sesion_idb):
    # El segundo origen tiene SU propia IndexedDB con otro token: ni lo toma la regla del primero ni al revés.
    otra = sesion_idb.ctx.new_page()
    otra.route("**/*", lambda ruta: ruta.fulfill(status=200, content_type="text/html", body="<title>b</title>"))
    otra.goto(srv.b.base + "/")
    otra.evaluate("""async () => { await new Promise((res, rej) => { const r = indexedDB.open('spa', 1);
        r.onupgradeneeded = () => { r.result.createObjectStore('kv', {keyPath: 'k'}); };
        r.onsuccess = () => { const t = r.result.transaction('kv', 'readwrite');
          t.objectStore('kv').put({k: 'authUser', auth: {accessToken: 'TOKEN-AJENO-SINTETICO'}});
          t.oncomplete = () => res(); }; r.onerror = () => rej(r.error); }); }""")
    otra.close()
    sess = TalosSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    assert sess.get_indexeddb(srv.b.base, "spa", "kv", "authUser", json_path="auth.accessToken") == "TOKEN-AJENO-SINTETICO"
    _vincular(sess, srv)
    req = _req(cliente, sess)
    assert req("GET", srv.b.base + "/eco").status_code == 200
    assert req("GET", srv.a.base + "/redir-b").status_code == 200
    assert all("authorization" not in v.cab for v in srv.b.de("/eco"))
    assert sesion_idb.token not in repr([v.cab for v in srv.b.vistas])
    # aun con 127.0.0.2 en el ámbito: directo sí, tras el 302 no
    sess2 = TalosSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    _vincular(sess2, srv, scope=[srv.b.base])
    req2 = _req(cliente, sess2)
    req2("GET", srv.a.base + "/redir-b")
    assert "authorization" not in srv.b.de("/eco")[-1].cab
    req2("GET", srv.b.base + "/eco")
    assert srv.b.de("/eco")[-1].cab.get("authorization") == "Bearer " + sesion_idb.token


def test_sin_token_en_repr_logs_evidencia_ni_warc(cliente, srv, sesion_idb, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    sess = TalosSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    _vincular(sess, srv)
    req = _req(cliente, sess)
    r = req("GET", srv.a.base + "/api/data")
    assert r.status_code == 200
    try:
        import warcio  # noqa: F401
        con_warc = True
    except ImportError:
        con_warc = False
    ev = H.http_capture(r.content, tmp_path, "api", url=srv.a.base + "/api", exchange=r if con_warc else None)
    if con_warc:
        import gzip
        assert b"authorization: [censurado por talos]" in gzip.decompress(ev.warc_path.read_bytes()).lower()
    assert _sin_secretos_en_archivos(tmp_path, [sesion_idb.token]) == (2 if con_warc else 1)
    for t in (repr(sess), repr(vars(sess)), repr(sess._web), repr(sess.storage_bindings), repr(r.talos),
              repr(sess.storage_candidates()), caplog.text):
        assert sesion_idb.token not in t


def test_sesion_guardada_cifrada_cargada_y_contexto_nuevo(cliente, srv, sesion_idb, tmp_path):
    sess = TalosSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    _vincular(sess, srv)
    if os.name == "nt":
        ruta = sess.save(tmp_path / "spa.sesion")
        assert ruta.read_bytes().startswith(b"TSS1D")
        cargada = TalosSession.load(ruta)
        _sin_secretos_en_archivos(tmp_path, [sesion_idb.token, "accessToken"])
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ruta = sess.save(tmp_path / "spa.sesion", allow_plaintext=True)
        cargada = TalosSession.load(ruta, allow_plaintext=True)
    r = _req(cliente, cargada)("GET", srv.a.base + "/api/data")
    assert r.status_code == 200

    # Contexto NUEVO (otro "contenedor"): Playwright repone el IndexedDB; la SPA lo lee sin volver a iniciar sesión.
    nuevo = sesion_idb.navegador.new_context(storage_state=cargada.storage_state())
    try:
        pg = nuevo.new_page()
        pg.goto(srv.a.base + "/")
        pg.wait_for_function("document.title === 'listo'", timeout=30_000)
        assert len(srv.a.de("/login")) == 1                              # no hubo un segundo inicio de sesión
        reg = pg.evaluate(JS_LEER)
        assert reg["token"] == sesion_idb.token and reg["uid"] == "u1"
        assert reg["fecha"] is True and reg["ms"] == 0                   # la fecha viaja
        assert reg["bytes"] == [1, 2, 3]                                 # el binario tipado viaja
        assert reg["blob"] is False                                      # el Blob NO viaja (llega como objeto vacío)
        # El Map llega vacío con Playwright 1.61 y completo con 1.64.1 (medidos los dos); si llega, con su contenido.
        assert reg["mapa"] is False or reg["mapaPares"] == [[1, 2]]
    finally:
        nuevo.close()


def test_renovacion_vuelve_al_registro_vivo_conservando_tipos(cliente, srv, sesion_idb):
    sess = TalosSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    _vincular(sess, srv)
    r = _req(cliente, sess)("POST", srv.a.base + "/api/refresh", body="{}", content_type="application/json")
    nuevo = json.loads(r.text)["access_token"]
    sess.set_indexeddb(srv.a.base, "spa", "kv", "authUser", nuevo, json_path="auth.accessToken")
    assert _req(cliente, sess)("GET", srv.a.base + "/api/data").status_code == 200
    assert sess.storage_to_context(sesion_idb.ctx) == {"updated": 1, "unchanged": 0, "conflict": 0, "skipped": 0}
    reg = sesion_idb.page.evaluate(JS_LEER)
    assert reg["token"] == nuevo and reg["uid"] == "u1"
    assert reg["fecha"] is True and reg["bytes"] == [1, 2, 3] and reg["blob"] is True and reg["mapa"] is True
    sesion_idb.page.reload()
    sesion_idb.page.wait_for_function("document.title === 'listo'", timeout=30_000)
    assert sesion_idb.page.text_content("#out").startswith("200:") and srv.a.ultimo_token == nuevo

    # Sin páginas abiertas: página temporal sin red, que se cierra.
    sesion_idb.page.close()
    tercero = "TERCERO.sintetico.valor"
    sess.set_indexeddb(srv.a.base, "spa", "kv", "authUser", tercero, json_path="auth.accessToken")
    antes = len(srv.a.vistas)
    assert sess.storage_to_context(sesion_idb.ctx)["updated"] == 1
    assert len(srv.a.vistas) == antes and sesion_idb.ctx.pages == []
    pg = sesion_idb.ctx.new_page()
    pg.goto(srv.a.base + "/")
    pg.wait_for_function("document.title === 'listo'", timeout=30_000)
    assert pg.evaluate(JS_LEER)["token"] == tercero
    assert not sess.storage_renewed


def test_renovacion_no_pisa_un_cambio_del_navegador(cliente, srv, sesion_idb):
    sess = TalosSession.from_context(sesion_idb.ctx, web_storage=True, indexed_db=True)
    _vincular(sess, srv)
    sess.set_indexeddb(srv.a.base, "spa", "kv", "authUser", "DE-HTTP", json_path="auth.accessToken")
    sesion_idb.page.evaluate(JS_ESCRIBIR, "DEL-NAVEGADOR")
    assert sess.storage_to_context(sesion_idb.ctx)["conflict"] == 1
    assert sesion_idb.page.evaluate(JS_LEER)["token"] == "DEL-NAVEGADOR"
    assert not sess.storage_renewed                                      # el conflicto se da por entregado
    # un registro que no existe en el navegador no se crea
    sess.set_indexeddb(srv.a.base, "spa", "kv", "nuevo", "X", json_path="auth.accessToken")
    assert sess.storage_to_context(sesion_idb.ctx)["conflict"] == 1
