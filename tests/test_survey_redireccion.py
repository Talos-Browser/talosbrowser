"""Auditoría de ``talos.survey``: el recorrido no sale del host tras una redirección ni manda los ``params`` a otro
host, y ``_asignar`` no confunde ``id`` con ``video``. Navegador falso (sin red ni Chromium)."""
from contextlib import contextmanager
from types import SimpleNamespace

from talos.config import Config, Headless
from talos.survey import _asignar, survey

A, B, C = "http://a.test", "http://b.test", "http://c.test"


def _enlace(href, texto="ir"):
    return {"texto": texto, "href": href, "descarga": False, "rel": "", "nav": True}


def _form(action, campo="documento"):
    return {"id": "", "name": "", "action": action, "method": "get", "formless": False, "sel": "form",
            "fields": [{"tag": "input", "name": campo, "id": "doc", "type": "text", "label": "Documento",
                        "placeholder": "", "required": False, "options": [], "sel": "#doc"}],
            "buttons": [{"texto": "Buscar", "type": "submit", "sel": "#buscar"}]}


def _datos(titulo, enlaces=(), forms=()):
    return {"title": titulo, "headings": [titulo], "forms": list(forms), "enlaces": list(enlaces), "tablas": [],
            "iframes": [], "ctype": "text/html"}


SITIO = {
    f"{A}/": _datos("Inicio A", [_enlace(f"{A}/ir", "Afiliados"), _enlace(f"{A}/consulta", "Consulta")]),
    f"{A}/consulta": _datos("Consulta A", forms=[_form(f"{C}/buscar")]),      # envía a OTRO host
    f"{B}/": _datos("Inicio B", [_enlace(f"{B}/b1", "Uno"), _enlace(f"{B}/b2", "Dos")], forms=[_form(f"{B}/buscar")]),
    f"{B}/b1": _datos("B1"), f"{B}/b2": _datos("B2"), f"{B}/buscar": _datos("Resultado B"),
    f"{C}/buscar": _datos("Resultado C"),
}
REDIRIGE = {f"{A}/ir": f"{B}/"}


class _Pagina:
    def __init__(self):
        self.url = "about:blank"
        self.visitas, self.tecleado = [], []

    def on(self, *a):
        pass

    def goto(self, u, **kw):
        u = REDIRIGE.get(u, u)
        self.url = u
        self.visitas.append(u)
        return SimpleNamespace(headers={"content-type": "text/html"}, status=200 if u in SITIO else 404)

    def evaluate(self, js, *a):
        return SITIO.get(self.url.split("?")[0], _datos("404"))

    def wait_for_load_state(self, *a, **kw):
        pass

    def wait_for_timeout(self, ms):
        pass

    def fill(self, sel, valor, **kw):
        self.tecleado.append((self.url, sel, valor))

    def click(self, sel, **kw):
        forma = SITIO[self.url.split("?")[0]]["forms"][0]
        self.url = forma["action"] + "?documento=x"
        self.visitas.append(self.url)

    @contextmanager
    def expect_navigation(self, **kw):
        yield


class _Nav:
    def __init__(self, page):
        self.page = page

    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        yield SimpleNamespace(pages=[self.page])


def _recorrer(monkeypatch, **kw):
    page = _Pagina()
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda cfg: _Nav(page))
    m = survey(f"{A}/", config=Config(headless=Headless.NEW, min_delay_ms=0, max_delay_ms=0), respect_robots=False,
               max_pages=20, max_depth=3, **kw)
    return m, page


def test_un_enlace_que_redirige_a_otro_host_no_se_anota_ni_se_siguen_sus_enlaces(monkeypatch):
    m, page = _recorrer(monkeypatch)
    assert f"{B}/b1" not in page.visitas and f"{B}/b2" not in page.visitas
    assert not any(p.url.startswith(B) for p in m.pages)
    assert {"url": f"{B}/", "motivo": "otro host"} in m.skipped
    assert [p.url for p in m.pages] == ["/", "/consulta"]                 # el sitio A, completo


def test_los_params_no_van_a_un_formulario_de_otro_host(monkeypatch):
    m, page = _recorrer(monkeypatch, params={"documento": "1001"}, submit_search=True)
    assert page.tecleado == []                    # ni el de B (tras la redirección) ni el que envía a C
    assert not any(v.startswith(C) for v in page.visitas)


def test_la_redireccion_de_la_pagina_de_inicio_fija_el_host(monkeypatch):
    REDIRIGE[f"{A}/"] = f"{B}/"                   # p. ej. http→https o sin www→www: el sitio pedido es B
    try:
        m, page = _recorrer(monkeypatch, params={"documento": "1001"}, submit_search=True)
    finally:
        del REDIRIGE[f"{A}/"]
    assert f"{B}/b1" in page.visitas and f"{B}/b2" in page.visitas
    assert (f"{B}/", "#doc", "1001") in page.tecleado      # su propio formulario sí se prueba


# ---- _asignar --------------------------------------------------------------------------------------------------------
def _campo(nombre):
    return {"name": nombre, "id": "", "label": "", "placeholder": "", "type": "text"}


def test_asignar_prefiere_el_nombre_exacto():
    f = {"fields": [_campo("video"), _campo("id")]}
    assert _asignar(f, {"id": "123", "video": "abc"}) == {0: "abc", 1: "123"}
    assert _asignar(f, {"id": "123"}) == {1: "123"}


def test_asignar_no_casa_un_nombre_corto_dentro_de_otro():
    f = {"fields": [_campo("video"), _campo("buscar")]}
    assert _asignar(f, {"id": "123"}) == {}               # dos campos de texto y ninguno es «id»: se abstiene


def test_asignar_sigue_casando_lo_contenido_con_sentido():
    f = {"fields": [{"name": "doc", "id": "", "label": "Número de documento", "placeholder": "", "type": "text"},
                    _campo("tipo_x")]}
    assert _asignar(f, {"documento": "1001"}) == {0: "1001"}
    assert _asignar({"fields": [_campo("q")]}, {"query": "zapatos"}) == {0: "zapatos"}   # uno y uno: ese
