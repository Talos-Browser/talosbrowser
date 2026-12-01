"""Tests del fast-path HTTP (transversal): gating + semántica de extracción + e2e sin navegador."""
import os

import pytest

from talos.fastpath import (_extract_static, _result_ok, _structural_names, _target_url,
                            can_fast_path, http_extract)
from talos.recipe import Field, Recipe, Step

selectolax = pytest.importorskip("selectolax")
from selectolax.lexbor import LexborHTMLParser as HTMLParser  # noqa: E402
from talos.fastpath import _fetcher  # noqa: E402


def test_fetcher_prefiere_curl_cffi_si_esta(monkeypatch):
    # con curl_cffi instalado, el fast-path usa el fingerprint TLS de Chrome real (no httpx delator)
    curl = pytest.importorskip("curl_cffi")
    monkeypatch.delenv("TALOS_HTTP_CLIENT", raising=False)       # el orden POR DEFECTO, aunque se fuerce en el entorno
    name, get = _fetcher("UA")
    assert name == "curl_cffi" and callable(get)


# ---- gating: cuándo aplica el atajo ---------------------------------------------------------------
def _recipe_estatica() -> Recipe:
    r = Recipe("r", start_url="https://e.com/buscar?q={query}", params=["query"])
    r.goto("https://e.com/buscar?q={query}").wait("load")
    r.add_field("titulo", selector="h1")
    return r


def test_can_fast_path_ok():
    assert can_fast_path(_recipe_estatica())


def test_can_fast_path_rehusa_captcha_login_form_y_campos_sin_selector():
    r = _recipe_estatica(); r.requires_captcha = True
    assert not can_fast_path(r)                                  # captcha → navegador

    r2 = _recipe_estatica(); r2.logged_in_when = ".perfil"
    assert not can_fast_path(r2)                                 # login → navegador

    r3 = _recipe_estatica(); r3.steps.append(Step(action="fill", target="q", value="x"))
    assert not can_fast_path(r3)                                 # hay un fill → necesita JS/form

    r4 = Recipe("r", start_url="https://e.com"); r4.goto()
    r4.add_field("x", selector=None)                             # campo sin selector → depende del LLM
    assert not can_fast_path(r4)

    r5 = _recipe_estatica(); r5.paginate("a.next")               # paginación → el crawl vive en el navegador
    assert not can_fast_path(r5)                                 # (si no, truncaría a la página 1)


def test_result_ok_lista_vacia_obligatoria_no_es_exito():
    # obligatorio con lista VACÍA → NO ok (antes pasaba como éxito y nunca caía al navegador, ALTO-2)
    campos = [Field(name="filas", selector=".row", many=True, optional=False)]
    assert not _result_ok({"filas": []}, campos)
    assert _result_ok({"filas": ["a"]}, campos)
    # sin obligatorios: al menos un dato real
    opt = [Field(name="a", selector=".a")]                       # optional=True por defecto
    assert not _result_ok({"a": None}, opt)
    assert _result_ok({"a": "x"}, opt)


def test_extract_static_separador_oculto_y_none():
    html = """
    <div id="d"><div>Estado:</div><b>VIGENTE</b></div>
    <p class="t">A</p><p class="t" style="display:none">OCULTO</p><p class="t"></p><p class="t">B</p>
    """
    fields = [Field(name="estado", selector="#d"), Field(name="ts", selector=".t", many=True)]
    data = _extract_static(HTMLParser(html), fields)
    assert data["estado"] == "Estado: VIGENTE"                   # separador (no 'Estado:VIGENTE')
    assert data["ts"] == ["A", "B"]                              # oculto y vacío descartados, sin None


# ---- render de la URL: un VALOR de dato con '/' + char de query NO es estructural (RN-02) --------
@pytest.mark.parametrize("bad", ["AB+12/2024", "a=b/c", "x%2F/y"])
def test_valor_con_char_de_query_y_slash_no_es_estructural(bad):
    # El valor trae '/' PERO también '+'/'='/'%' (semántica de x-www-form-urlencoded): NO debe empalmarse crudo
    # (eso lo trataría como origen/segmento y saltaría el percent-encoding). Debe seguir por render_url.
    tpl = "https://consulta.example/buscar?radicado={query}"
    assert "query" not in _structural_names(tpl, {"query": bad})


def test_target_url_percent_codifica_valor_con_mas_y_slash():
    # Regresión del hueco de _URL_UNSAFE: 'AB+12/2024' debe llegar percent-codificado (quote_plus), no crudo.
    # Crudo, el servidor form-decodearía '+' como ESPACIO → 'AB 12/2024' (OTRO registro) → viola RN-02.
    r = Recipe("r", start_url="https://consulta.example/buscar?radicado={query}", params=["query"])
    r.goto("https://consulta.example/buscar?radicado={query}").wait("load")
    url = _target_url(r, {"query": "AB+12/2024"})
    assert url == "https://consulta.example/buscar?radicado=AB%2B12%2F2024"
    assert "+12" not in url and "/2024" not in url               # nada crudo que corrompa la consulta


def test_render_goto_url_paridad_con_target_url():
    # La vía NAVEGADOR (page.goto / _entry_url / _robots_gate) debe rendir EXACTAMENTE la misma URL que el fast-path
    # ante el mismo {query} (RN-02): un '&' en el valor NO debe partir la query. render_goto_url == _target_url.
    from talos.fastpath import render_goto_url
    r = Recipe("r", start_url="https://consulta.example/buscar?razon={query}", params=["query"])
    r.goto("https://consulta.example/buscar?razon={query}").wait("load")
    vals = {"query": "A & B S.A.S."}
    fast = _target_url(r, vals)
    nav = render_goto_url("https://consulta.example/buscar?razon={query}", vals)
    assert fast == nav == "https://consulta.example/buscar?razon=A+%26+B+S.A.S."
    assert "&" not in nav.split("?", 1)[1].replace("%26", "")       # el '&' del dato va codificado, no crudo


def test_render_goto_url_respeta_passthrough_de_crawl():
    # Contrato de crawl: la URL entera viaja como un único {query} ya http(s) → NO se re-codifica (quote la rompería).
    from talos.fastpath import render_goto_url
    out = render_goto_url("{query}", {"query": "https://h.example/a?x=1&y=2"})
    assert out == "https://h.example/a?x=1&y=2"


def test_structuralidad_es_posicional_no_por_valor():
    # (hallazgo baja/RN-02) un {query} en posición de QUERY cuyo VALOR arranca con esquema ('http://...') NO es
    # estructural por POSICIÓN: antes se clasificaba por el valor y se empalmaba CRUDO → el '&' del valor se volvía
    # un parámetro nuevo y la consulta quedaba truncada (registro de OTRA entidad). Debe percent-codificarse por
    # render_url → MISMA URL que el transporte.
    from talos.fastpath import _structural_names, render_goto_url
    from talos.transport import render_url
    tmpl = "https://portal.example/buscar?u={query}&fmt=json"
    vals = {"query": "http://otro.com/x&admin=1"}
    assert "query" not in _structural_names(tmpl, vals)          # posicional: query en la query NO es estructural
    got = render_goto_url(tmpl, vals)
    assert got == render_url(tmpl, vals)                         # navegador == transporte (no divergen)
    assert got == "https://portal.example/buscar?u=http%3A%2F%2Fotro.com%2Fx%26admin%3D1&fmt=json"
    assert "&admin=1" not in got                                 # el '&' del dato va codificado, no como parámetro nuevo


def test_structural_origen_solo_al_arranque_de_la_plantilla():
    # (no-regresión) un valor-origen SÍ es estructural cuando el placeholder ARRANCA la plantilla ('{base}/...'):
    # esa es la región de esquema/authority. En cambio en posición de query NO, aunque el valor sea idéntico.
    from talos.fastpath import _structural_names
    base = "https://portal.example"
    assert "base" in _structural_names("{base}/consulta?doc={doc}", {"base": base, "doc": "1"})   # authority → crudo
    assert "u" not in _structural_names("https://h.example/x?u={u}", {"u": base})                  # query → render_url


def test_entry_url_percent_codifica_query():
    # Regresión RN-02 en la vía navegador: _entry_url (staticmethod) debe percent-codificar el {query}, no crudo.
    from talos.runner import RecipeRunner
    r = Recipe("r", start_url="https://consulta.example/buscar?razon={query}", params=["query"])
    r.goto("https://consulta.example/buscar?razon={query}").wait("load")
    url = RecipeRunner._entry_url(r, {"query": "A & B S.A.S."})
    assert url == "https://consulta.example/buscar?razon=A+%26+B+S.A.S."


def test_target_url_estructural_real_sigue_crudo():
    # No romper el caso legítimo: un '{base}'='https://h.example' (origen) SÍ es estructural → empalme crudo,
    # y el valor de query ('juan perez') percent-codificado por render_url. Ambas vías coexisten.
    r = Recipe("r", start_url="{base}/buscar?n={query}", params=["base", "query"])
    r.goto("{base}/buscar?n={query}").wait("load")
    url = _target_url(r, {"base": "https://h.example", "query": "juan perez"})
    assert url == "https://h.example/buscar?n=juan+perez"


# ---- semántica de extracción (idéntica a Field, sin red) -----------------------------------------
def test_extract_static_escalar_lista_attr_y_grupo():
    html = """
    <h1> Antecedentes </h1>
    <span class="tag">A</span><span class="tag">B</span>
    <a class="more" href="/detalle/1">ver</a>
    <ul>
      <li class="item"><span class="n">Ana</span><b class="p" data-p="x1">.</b></li>
      <li class="item"><span class="n">Beto</span><b class="p" data-p="x2">.</b></li>
      <li class="item"></li>
    </ul>
    """
    fields = [
        Field(name="titulo", selector="h1"),
        Field(name="tags", selector=".tag", many=True),
        Field(name="link", selector="a.more", attr="href"),
        Field(name="filas", row_selector=".item",
              item_fields=[Field(name="n", selector=".n"), Field(name="p", selector=".p", attr="data-p")]),
    ]
    data = _extract_static(HTMLParser(html), fields)
    assert data["titulo"] == "Antecedentes"                     # texto recortado
    assert data["tags"] == ["A", "B"]                           # lista
    assert data["link"] == "/detalle/1"                         # atributo
    assert data["filas"] == [{"n": "Ana", "p": "x1"}, {"n": "Beto", "p": "x2"}]  # grupo alineado, fila vacía descartada


def test_extract_static_dato_ausente_es_none_no_inventa():
    data = _extract_static(HTMLParser("<div>nada</div>"), [Field(name="x", selector=".no-existe")])
    assert data["x"] is None                                    # RN-02


def test_extract_static_selector_invalido_degrada_a_none():
    data = _extract_static(HTMLParser("<div>x</div>"), [Field(name="x", selector="::::bad")])
    assert data["x"] is None                                    # no propaga la excepción


# ---- e2e REAL sin navegador (red) -----------------------------------------------------------------
# Es la única prueba que sale a un sitio de terceros (quotes.toscrape.com, hecho para practicar extracción): no corre
# sola nunca, ni en local ni en un CI; solo a mano con TALOS_TEST_NETWORK=1. El resto va contra servidores locales.
@pytest.mark.skipif(os.environ.get("TALOS_TEST_NETWORK") != "1",
                    reason="contacta un sitio público (quotes.toscrape.com); solo con TALOS_TEST_NETWORK=1")
@pytest.mark.parametrize("_", [0])
def test_http_extract_quotes_sin_navegador(_):
    """Extrae 10 citas de quotes.toscrape.com (HTML estático) por GET, SIN Chromium."""
    r = Recipe("quotes", start_url="https://quotes.toscrape.com/")
    r.goto("https://quotes.toscrape.com/").wait("load")
    r.add_group("citas", row_selector=".quote",
                item_fields=[Field(name="texto", selector=".text"),
                             Field(name="autor", selector=".author")])
    try:
        res = http_extract(r, timeout=20.0)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"sin red: {exc}")
    if res is None or (not res.ok and res.error and "http:" in res.error):
        pytest.skip("sin red o sitio no disponible")
    assert res.ok
    citas = res.data["citas"]
    assert len(citas) == 10                                     # las 10 citas de la página 1
    assert all(c["texto"] and c["autor"] for c in citas)       # cada registro alineado (texto+autor)
