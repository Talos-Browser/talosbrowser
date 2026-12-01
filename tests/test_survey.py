"""survey: el mapa de un sitio local (Chromium real + servidor en 127.0.0.1, puerto libre, datos sintéticos).

El sitio tiene menú, profundidad, formularios (GET de consulta, POST destructivo, login), XHR, un enlace destructivo, un
logout, una descarga, un robots que prohíbe una ruta y una página con un dato personal SINTÉTICO. Se comprueba que el
manual traiga la estructura y NO traiga datos, y que el recorrido no pise lo prohibido."""
from __future__ import annotations

import contextlib
import http.server
import json
import threading
from collections import Counter
from urllib.parse import parse_qs, urlparse

import pytest

from talos.config import Config, Headless
from talos.survey import (SiteManual, _forma, _plantilla_url, _texto, survey)

PERSONA = "Mariana Sintetica Prueba"
DOC_PERSONAL = "98765432"
CORREO = "mariana.sintetica@example.test"
TOKEN = "tok_ABCDEF1234567890ZZ"

_NAV = ('<nav><a href="/">Inicio</a> <a href="/consultas/">Consultas</a> <a href="/ayuda">Ayuda</a> '
        '<a href="/logout">Salir</a></nav>')


def _pag(titulo, cuerpo, nav=True):
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{titulo}</title></head><body>'
            f'{_NAV if nav else ""}{cuerpo}</body></html>')


class _Sitio:
    def __init__(self):
        self.hits = Counter()
        self.puerto = 0
        self.metodos = []

    def url(self, ruta="/"):
        return f"http://127.0.0.1:{self.puerto}{ruta}"

    def responder(self, metodo, ruta, qs, cuerpo):
        self.hits[f"{metodo} {ruta}"] += 1
        if ruta == "/robots.txt":
            return 200, "User-agent: *\nDisallow: /privado/\n", "text/plain"
        if ruta == "/":
            return 200, _pag("Portal de pruebas", (
                "<h1>Portal de pruebas</h1><p>Sección de servicios</p>"
                '<a href="/consultas/">Consultas</a> <a href="/eliminar?id=3">Eliminar cuenta</a> '
                '<a href="/descargas/informe.pdf">Informe</a> <a href="/archivo">Bajar archivo</a> <a href="/misterio">Ver más</a> '
                '<a href="/privado/">Zona privada</a> <a href="/ficha/12345">Ficha uno</a> '
                '<a href="/ficha/67890">Ficha dos</a> <a href="/perfil">Mi perfil</a> '
                '<form method="post" action="/contacto"><label for="msg">Mensaje</label>'
                '<input id="msg" name="msg"><button type="submit">Enviar mensaje</button></form>')), "text/html"
        if ruta == "/consultas/":
            return 200, _pag("Consultas", '<h1>Consultas</h1><a href="/consultas/licencias">Licencias</a> '
                             '<a href="/consultas/multas">Multas</a>'), "text/html"
        if ruta == "/consultas/licencias":
            return 200, _pag("Licencias", (
                "<h1>Consulta de licencias</h1>"
                '<form method="get" action="/consultas/buscar"><label for="doc">Número de documento</label>'
                '<input id="doc" name="documento" required>'
                '<label for="tp">Tipo</label><select id="tp" name="tipo"><option>comercial</option>'
                '<option>industrial</option></select>'
                '<input type="hidden" name="csrf_token" value="oculto-123">'
                '<button type="submit">Consultar</button></form>'
                '<a href="/consultas/licencias/detalle">Detalle</a>'
                '<iframe src="/marco" width="300" height="100"></iframe>'
                "<script>fetch('/api/resumen?sid=" + TOKEN + "&pagina=2').then(r=>r.json()).then(j=>{"
                "document.body.insertAdjacentHTML('beforeend','<p id=r>'+j.titular+'</p>')});</script>")), "text/html"
        if ruta == "/consultas/licencias/detalle":
            return 200, _pag("Detalle", "<h1>Detalle profundo</h1>"), "text/html"
        if ruta == "/consultas/multas":
            return 200, _pag("Multas", (
                "<h1>Multas</h1><table><thead><tr><th>Placa</th><th>Valor</th></tr></thead>"
                "<tbody><tr><td>ABC123</td><td>$ 1.250.000</td></tr></tbody></table>")), "text/html"
        if ruta == "/consultas/buscar":
            doc = (qs.get("documento") or [""])[0]
            return 200, _pag("Resultado", (
                f"<h1>Resultado</h1><table><thead><tr><th>Documento</th><th>Titular</th><th>Estado</th></tr></thead>"
                f"<tbody><tr><td>{doc}</td><td>{PERSONA}</td><td>VIGENTE</td></tr></tbody></table>"
                "<script>fetch('/api/consulta',{method:'POST',headers:{'Content-Type':'application/json'},"
                "body:JSON.stringify({documento:'" + doc + "',tipo:'x',token:'secretoXYZ'})}).then(r=>r.json())"
                ".then(j=>{document.body.insertAdjacentHTML('beforeend','<p id=ok>'+j.estado+'</p>')});</script>")), \
                "text/html"
        if ruta == "/api/resumen":
            return 200, json.dumps({"titular": PERSONA, "saldo": 4321.5, "activo": True, "nota": None,
                                    "items": [{"id": 7, "correo": CORREO, "vence": "2027-01-01"}],
                                    "anidado": {"a": {"b": {"c": {"d": {"e": 1}}}}}}), "application/json"
        if ruta == "/api/consulta":
            return 200, json.dumps({"estado": "VIGENTE", "titular": PERSONA, "doc": DOC_PERSONAL}), "application/json"
        if ruta == "/marco":
            return 200, _pag("Marco", "<p>Contenido del marco</p>", nav=False), "text/html"
        if ruta == "/perfil":
            return 200, _pag("Perfil", (
                f"<h1>Hola {PERSONA}</h1><h2>Documento {DOC_PERSONAL}</h2><p>Correo: {CORREO}</p>"
                f"<p>Teléfono 3001234567</p>")), "text/html"
        if ruta.startswith("/ficha/"):
            return 200, _pag("Ficha", "<h1>Ficha de predio</h1>"), "text/html"
        if ruta in ("/archivo", "/misterio"):
            return 200, "contenido", "application/octet-stream"
        if ruta == "/ayuda":
            return 200, _pag("Ayuda", "<h1>Ayuda</h1>"), "text/html"
        if ruta == "/privado/":
            return 200, _pag("Privado", "<h1>Privado</h1>"), "text/html"
        if ruta in ("/eliminar", "/logout", "/contacto"):
            return 200, _pag("Hecho", "<h1>Hecho</h1>"), "text/html"
        return 404, "no existe", "text/plain"


@contextlib.contextmanager
def _servir():
    sitio = _Sitio()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _go(self, metodo):
            u = urlparse(self.path)
            cuerpo = ""
            if metodo == "POST":
                cuerpo = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
            st, body, ct = sitio.responder(metodo, u.path, parse_qs(u.query), cuerpo)
            data = body.encode()
            self.send_response(st)
            self.send_header("Content-Type", ct)
            if u.path in ("/archivo", "/misterio"):
                self.send_header("Content-Disposition", "attachment; filename=x.bin")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = lambda self: self._go("GET")        # noqa: E731
        do_POST = lambda self: self._go("POST")      # noqa: E731

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    sitio.puerto = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield sitio
    finally:
        srv.shutdown()
        srv.server_close()


def _cfg(tmp_path, **kw):
    return Config(headless=Headless.NEW, storage_dir=tmp_path / "perfiles", evidence_dir=tmp_path / "ev",
                  min_delay_ms=0, max_delay_ms=0, **kw)


@pytest.fixture(scope="module")
def mapa(tmp_path_factory):
    """Un único recorrido (con envío de búsqueda) que comparten casi todas las pruebas: abre Chromium una vez."""
    tmp = tmp_path_factory.mktemp("survey")
    with _servir() as sitio:
        m = survey(sitio.url("/"), config=_cfg(tmp), max_pages=30, max_depth=2,
                   params={"documento": "1001"}, submit_search=True)
        yield sitio, m


def _urls(m):
    return [p.url for p in m.pages]


# ------------------------------------------------------------------------------------------------ puras
def test_plantillas_de_url_y_redaccion():
    o = "http://h:1"
    assert _plantilla_url("http://h:1/ficha/12345?x=1&token=abc&tipo=uno", origen=o) == \
        "/ficha/{id}?x={x}&<secreto>={secreto}&tipo=uno"
    assert _plantilla_url("http://h:1/api?doc=5&sid=zz", origen=o, claves=True) == "/api?doc&<secreto>"
    assert _plantilla_url("http://otro:2/a/9", origen=o) == "http://otro:2/a/{id}"
    assert _texto("Escribe a ana@example.test o llama 3001234567, año 2026") == \
        "Escribe a {email} o llama {n}, año {n}"
    assert _texto("Paso 1 de 3") == "Paso 1 de 3"


def test_un_valor_corto_que_nombra_a_la_persona_no_se_guarda():
    # ``tipo=uno`` es estructura; ``usuario=mariana`` o ``name=ana`` nombran a la cuenta: solo queda el marcador
    o = "http://h:1"
    assert _plantilla_url("http://h:1/p?usuario=mariana&tipo=uno&name=ana&Email=x", origen=o) == \
        "/p?usuario={usuario}&tipo=uno&name={name}&Email={Email}"
    from talos.survey import _encabezado
    assert _encabezado("Ficha de Mariana Sintetica") == "" and _encabezado("Ficha del predio") == "Ficha del predio"


def test_forma_sin_valores_y_con_topes():
    f = _forma({"a": "hola", "n": 3, "b": True, "z": None, "l": [{"x": 1}, {"x": 2}],
                "p": {"q": {"r": {"s": {"t": {"u": 1}}}}}, "ana@example.test": 1})
    assert f["a"] == "string" and f["n"] == "number" and f["b"] == "boolean" and f["z"] == "null"
    assert f["l"] == [{"x": "number"}]
    assert "hola" not in json.dumps(f) and "ana@example.test" not in json.dumps(f)
    assert f["p"]["q"]["r"]["s"] == "object"          # tope de profundidad
    assert _forma({f"k{i}": 1 for i in range(50)})["…"].startswith("+")


# ------------------------------------------------------------------------------------------------ recorrido
def test_topes_de_profundidad_y_de_paginas(mapa, tmp_path):
    sitio, m = mapa
    u = _urls(m)
    assert "/" in u and "/consultas/" in u and "/consultas/licencias" in u
    assert "/consultas/licencias/detalle" not in u          # profundidad 3 con max_depth=2
    assert m.truncated is True                               # quedaban enlaces por seguir
    with _servir() as s2:
        m2 = survey(s2.url("/"), config=_cfg(tmp_path), max_pages=2, max_depth=2)
    assert len(m2.pages) == 2 and m2.truncated is True


def test_una_pagina_por_plantilla_de_url(mapa):
    _, m = mapa
    assert sum(1 for u in _urls(m) if u.startswith("/ficha/")) == 1
    assert "/ficha/{id}" in _urls(m)


def test_no_pisa_lo_destructivo_ni_salir_ni_descargas_ni_robots(mapa):
    sitio, m = mapa
    for ruta in ("GET /eliminar", "GET /logout", "GET /archivo", "GET /privado/", "GET /descargas/informe.pdf",
                 "POST /contacto"):
        assert sitio.hits[ruta] == 0, ruta
    # una descarga que no se delata ni por la extensión ni por el texto se pide UNA vez (GET), no entra al mapa y se anota
    assert sitio.hits["GET /misterio"] <= 1 and "/misterio" not in _urls(m)
    assert {"url": "/misterio", "motivo": "descarga"} in m.skipped
    motivos = {(s["url"], s["motivo"]) for s in m.skipped}
    assert ("/eliminar?id={id}", "destructivo") in motivos
    assert any(mo == "salir" for _, mo in motivos)
    assert any(mo == "descarga" for _, mo in motivos)
    assert ("/privado/", "robots.txt") in motivos


def test_sin_respetar_robots_si_lo_pide_quien_llama(tmp_path):
    with _servir() as s:
        m = survey(s.url("/"), config=_cfg(tmp_path), max_pages=30, max_depth=1, respect_robots=False)
        assert s.hits["GET /privado/"] == 1 and "/privado/" in _urls(m)


def test_formulario_con_campos_etiqueta_tipo_opciones_y_obligatorio(mapa):
    _, m = mapa
    lic = next(p for p in m.pages if p.url == "/consultas/licencias")
    f = lic.forms[0]
    assert f.method == "get" and f.action == "/consultas/buscar" and f.buttons == ["Consultar"]
    doc = next(c for c in f.fields if c.name == "documento")
    assert doc.label == "Número de documento" and doc.required is True and doc.type == "text"
    tipo = next(c for c in f.fields if c.name == "tipo")
    assert tipo.type == "select" and tipo.options == ["comercial", "industrial"]
    assert not any("csrf" in (c.name or "") for c in f.fields)       # hidden: ni existe ni su nombre


def test_menu_titulos_tablas_e_iframes(mapa):
    _, m = mapa
    assert [n["texto"] for n in m.pages[0].nav] == ["Inicio", "Consultas", "Ayuda", "Salir"]
    assert m.pages[0].title == "Portal de pruebas" and "Portal de pruebas" in m.pages[0].headings
    multas = next(p for p in m.pages if p.url == "/consultas/multas")
    assert multas.tables == [["Placa", "Valor"]]
    lic = next(p for p in m.pages if p.url == "/consultas/licencias")
    assert lic.iframes == ["/marco"]
    assert any(p.url == "/marco" and p.via == "iframe" for p in m.pages)


def test_endpoints_con_metodo_parametros_y_forma_sin_valores(mapa):
    _, m = mapa
    g = next(e for e in m.endpoints if e.url.startswith("/api/resumen"))
    assert g.method == "GET" and g.response_type == "json" and g.status == 200
    assert g.query_params == ["<secreto>", "pagina"] and g.url == "/api/resumen?<secreto>&pagina"
    assert g.shape["titular"] == "string" and g.shape["saldo"] == "number" and g.shape["activo"] == "boolean"
    assert g.shape["items"] == [{"id": "number", "correo": "string", "vence": "string"}]
    assert g.pages == ["/consultas/licencias"]
    p = next(e for e in m.endpoints if e.url == "/api/consulta")
    assert p.method == "POST" and p.body_type == "json" and p.body_keys == ["documento", "tipo", "<secreto>"]
    assert p.shape == {"estado": "string", "titular": "string", "doc": "string"}


def test_submit_search_descubre_el_resultado_y_su_xhr(mapa):
    sitio, m = mapa
    res = next(p for p in m.pages if p.via == "busqueda")
    assert res.url.startswith("/consultas/buscar?documento={documento}") or res.url == "/consultas/buscar?documento={documento}&tipo={tipo}" \
        or res.url.startswith("/consultas/buscar")
    assert "1001" not in res.url
    assert res.tables == [["Documento", "Titular", "Estado"]]
    assert sitio.hits["GET /consultas/buscar"] == 1
    assert any(e.url == "/api/consulta" for e in m.endpoints)


def test_sin_submit_search_no_envia_formularios(tmp_path):
    with _servir() as s:
        m = survey(s.url("/"), config=_cfg(tmp_path), max_pages=30, max_depth=2, params={"documento": "1001"})
        assert s.hits["GET /consultas/buscar"] == 0 and not any(p.via == "busqueda" for p in m.pages)


# ------------------------------------------------------------------------------------------------ privacidad
def test_el_manual_no_trae_datos(mapa):
    _, m = mapa
    crudo = m.to_json() + m.to_prompt(max_chars=100_000)
    for dato in (PERSONA, "Mariana", DOC_PERSONAL, CORREO, "3001234567", TOKEN, "secretoXYZ", "oculto-123", "4321",
                 "1001", "1.250.000", "ABC123", "2027-01-01", "VIGENTE"):
        assert dato not in crudo, dato
    perfil = next(p for p in m.pages if p.url == "/perfil")
    assert perfil.headings == ["Documento {n}"]            # el saludo con el nombre se descarta; el número, a marcador


def test_ocultar_saca_un_texto_conocido_de_todo_el_manual(tmp_path):
    with _servir() as s:
        m = survey(s.url("/"), config=_cfg(tmp_path), max_pages=30, max_depth=2, ocultar=["Multas"])
    crudo = m.to_json()
    assert "Multas" not in crudo and "{oculto}" in crudo


def test_cookies_y_cabeceras_no_estan(mapa):
    _, m = mapa
    crudo = m.to_json().lower()
    for palabra in ("cookie", "set-cookie", "authorization", "user-agent"):
        assert palabra not in crudo


# ------------------------------------------------------------------------------------------------ manual
def test_to_json_from_json_save_load(mapa, tmp_path):
    _, m = mapa
    again = SiteManual.from_json(m.to_json())
    assert again.to_dict() == m.to_dict()
    ruta = tmp_path / "manual.json"
    m.save(ruta)
    assert SiteManual.load(ruta).to_dict() == m.to_dict()
    assert b"\r\n" not in ruta.read_bytes()


def test_to_prompt_es_compacto_y_respeta_el_tope(mapa):
    _, m = mapa
    txt = m.to_prompt(max_chars=100_000)
    assert txt.startswith("MAPA DEL SITIO") and "formulario GET /consultas/buscar" in txt
    assert "Número de documento (documento, text, obligatorio)" in txt and "ENDPOINTS" in txt
    assert "MENÚ:" in txt and "Consultas -> /consultas/" in txt
    corto = m.to_prompt(max_chars=900)
    assert len(corto) <= 900 and corto.startswith("MAPA DEL SITIO")
    minimo = m.to_prompt(max_chars=120)
    assert len(minimo) <= 120 and minimo.endswith("recortado)")


def test_url_de_arma_la_url_real(mapa):
    sitio, m = mapa
    assert m.url_de("/consultas/licencias") == sitio.url("/consultas/licencias")
    assert m.url_de("/ficha/{id}") is None


# ------------------------------------------------------------------------------------------------ resumen con modelo
class _Modelo:
    def __init__(self):
        self.usage_log = []
        self.contenidos = []

    def extract(self, content, schema, instruction=None):
        self.contenidos.append(content)
        self.usage_log.append({"prompt_tokens": 111, "completion_tokens": 22})
        return schema(que_hace="Portal de consultas.", secciones=[{"ruta": "/consultas/", "para_que": "consultar"}],
                      formularios=[{"donde": "/consultas/licencias", "consulta": "licencias por documento"}],
                      endpoints=[{"endpoint": "GET /api/resumen", "devuelve": "resumen"}])


def test_resumen_con_modelo_y_tokens(tmp_path):
    modelo = _Modelo()
    with _servir() as s:
        m = survey(s.url("/"), config=_cfg(tmp_path), max_pages=6, max_depth=1, model=modelo)
    assert m.summary["que_hace"] == "Portal de consultas." and m.usage == {"llamadas": 1, "prompt_tokens": 111,
                                                                          "completion_tokens": 22}
    assert len(modelo.contenidos) == 1 and PERSONA not in modelo.contenidos[0]
    assert "RESUMEN: Portal de consultas." in m.to_prompt(max_chars=100_000)


def test_sin_modelo_no_hay_resumen_ni_tokens(mapa):
    _, m = mapa
    assert m.summary is None and m.usage is None


def test_un_modelo_que_falla_no_pierde_el_mapa(tmp_path):
    class Roto:
        usage_log: list = []

        def extract(self, *a, **k):
            raise RuntimeError("429")
    with _servir() as s:
        m = survey(s.url("/"), config=_cfg(tmp_path), max_pages=3, max_depth=1, model=Roto())
    assert m.pages and m.summary is None


# ------------------------------------------------------------------------------------------------ CLI
def test_cli_survey_pasa_los_argumentos_y_escribe_el_manual(monkeypatch, capsys, tmp_path):
    from talos import cli
    vistos = {}

    def falso(url, **kw):
        vistos.update(url=url, **kw)
        return SiteManual(origin="http://x", start_url="/")
    monkeypatch.setattr("talos.survey.survey", falso)
    monkeypatch.setattr(cli, "_model_from_env", lambda rol=None: "MODELO")
    dest = tmp_path / "manual.json"
    cli.main(["survey", "http://x/", "--max-pages", "7", "--max-depth", "1", "--param", "doc=5", "--submit-search",
              "--describe", "--identity", "cuenta1", "--out", str(dest)])
    assert vistos["max_pages"] == 7 and vistos["max_depth"] == 1 and vistos["params"] == {"doc": "5"}
    assert vistos["submit_search"] is True and vistos["model"] == "MODELO" and vistos["identity"] == "cuenta1"
    assert SiteManual.load(dest).origin == "http://x"
    cli.main(["survey", "http://x/"])
    assert vistos["model"] is None and vistos["params"] is None
    assert capsys.readouterr().out.startswith("MAPA DEL SITIO")
