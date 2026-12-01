"""Huella de los campos de LISTA (``many``) y de los GRUPOS (``Config.heal_fingerprint_lists``).

Chromium real sobre HTML sintético. Cubre: aprende la huella (sin valores) al leer la lista o el grupo por su selector;
con ids y clases cambiados lee la lista correcta por la huella; dos tablas parecidas -> se abstiene; columnas
permutadas -> la del encabezado correcto (o se abstiene si el encabezado ya no está); lista vacía legítima -> sin dato,
no la de otra lista; un ítem que ya lee otro campo -> se abstiene; flag apagado = como antes; el estado se guarda en el
almacén aprendido."""
from __future__ import annotations

import json

import pytest
from playwright.sync_api import sync_playwright

from talos import learned, listfp
from talos.ladder import extract_fields
from talos.recipe import Field, Recipe

TABLA = """<body><h1>Expedientes</h1><p>Página 1 de 3</p><table class="tabla"><thead><tr><th>Código</th><th>Asunto</th>
<th>Estado</th></tr></thead><tbody>{filas}</tbody></table></body>"""
F1 = [("EXP-0101", "Solicitud alfa", "VIGENTE res. 4100"), ("EXP-0102", "Solicitud beta", "SUSPENDIDO res. 4117"),
      ("EXP-0103", "Solicitud gamma", "VENCIDO res. 4134")]
F2 = [("EXP-0201", "Concepto delta", "ARCHIVADO res. 5100"), ("EXP-0202", "Concepto epsilon", "VIGENTE res. 5117")]


def _filas(fs, orden=(0, 1, 2)):
    return "".join("<tr>" + "".join(f"<td>{f[k]}</td>" for k in orden) + "</tr>" for f in fs)


V1 = TABLA.format(filas=_filas(F1))
# ids y clases cambiados, mismos encabezados y mismo título
V_IDS = TABLA.replace('class="tabla"', 'id="zz9" class="c7f3"').format(filas=_filas(F2))
# columnas permutadas (Estado primero, luego Código y Asunto; los encabezados viajan con ellas) y clase cambiada: el
# selector cacheado ya no encuentra nada
V_PERM = ("""<body><h1>Expedientes</h1><table class="x1"><thead><tr><th>Estado</th><th>Código</th><th>Asunto</th></tr>
</thead><tbody>""" + _filas(F2, (2, 0, 1)) + "</tbody></table></body>")
# encabezados renombrados y clase cambiada
V_RENOMBRADO = V_IDS.replace("Código", "Radicado").replace("Asunto", "Tema").replace("Estado</th>", "Situación</th>")
# dos tablas con la misma forma: la huella del contenedor no las distingue
V_GEMELAS = ("<body><h1>Expedientes</h1>" + TABLA.split("<h1>Expedientes</h1><p>Página 1 de 3</p>")[1]
             .replace("</body>", "").format(filas=_filas(F2)).replace('class="tabla"', 'class="otra"')
             + TABLA.split("<h1>Expedientes</h1><p>Página 1 de 3</p>")[1].replace("</body>", "")
             .format(filas=_filas(F1)).replace('class="tabla"', 'class="otra"') + "</body>")
# la tabla de los expedientes ya no está, pero hay OTRA tabla con otro título y otras clases
V_OTRA = """<body><h1>Pagos</h1><table class="pagos"><thead><tr><th>Fecha</th><th>Valor</th></tr></thead><tbody>
<tr><td>2026-01-02</td><td>10.000</td></tr><tr><td>2026-02-03</td><td>20.000</td></tr></tbody></table></body>"""
# la tabla sigue (misma clase y título) pero sin filas: la lista está vacía de verdad
V_VACIA = TABLA.format(filas="")

LISTAS = [("codigo", "table.tabla tbody tr td:nth-child(1)"), ("asunto", "table.tabla tbody tr td:nth-child(2)"),
          ("estado", "table.tabla tbody tr td:nth-child(3)")]


@pytest.fixture(scope="module")
def pw_page():
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        yield pg
        br.close()


def _campos():
    return [Field(n, selector=s, many=True) for n, s in LISTAS]


def _aprender(pg, campos, html=V1, **kw):
    pg.set_content(html)
    out: dict = {}
    v, _s, prov = extract_fields(pg, campos, None, heal_fp=True, fp_lists=True, fp_out=out, **kw)
    assert set(prov.values()) == {"cached"}, (v, prov)
    for f in campos:
        f.fingerprint = out.get(f.name)
    return v, out


def _correr(pg, campos, html, **kw):
    pg.set_content(html)
    ev: list = []
    out: dict = {}
    v, _s, prov = extract_fields(pg, campos, None, heal_fp=True, fp_lists=True, fp_out=out, fp_events=ev, **kw)
    return v, prov, ev


# ---------------------------------------------------------------- aprender
def test_aprende_la_huella_de_cada_lista_sin_guardar_valores(pw_page):
    campos = _campos()
    v, out = _aprender(pw_page, campos)
    assert v["estado"] == [f[2] for f in F1] and set(out) == {"codigo", "asunto", "estado"}
    crudo = json.dumps(out, ensure_ascii=False)
    for f in F1:
        for dato in f:
            assert dato not in crudo                   # dice DÓNDE están los datos, nunca los datos
    e = out["asunto"]
    assert e["kind"] == "list" and e["cont"]["tag"] == "table" and e["cont"]["txt"] == "Expedientes"
    assert e["rel"] == ["tbody", "tr", "td"] and e["col"] == 2 and e["th"] == "Asunto" and e["n"] == 3
    assert "tabla" in e["cont"]["cls"]
    assert len(crudo) < 1500


def test_no_reaprende_y_flag_apagado_no_aprende(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    out: dict = {}
    extract_fields(pw_page, campos, None, heal_fp=True, fp_lists=True, fp_out=out)
    assert out == {}                                   # ya la traían
    sin = _campos()
    pw_page.set_content(V1)
    out = {}
    v, _s, prov = extract_fields(pw_page, sin, None, heal_fp=True, fp_out=out)     # fp_lists apagado
    assert out == {} and v["codigo"] == [f[0] for f in F1] and set(prov.values()) == {"cached"}


def test_flag_apagado_es_identico_aunque_la_huella_este(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    pw_page.set_content(V_IDS)
    v, _s, prov = extract_fields(pw_page, campos, None, heal_fp=True)               # sin fp_lists
    assert v == {"codigo": None, "asunto": None, "estado": None}
    assert "fingerprint" not in prov.values()


# ---------------------------------------------------------------- curar
def test_con_ids_y_clases_cambiados_lee_las_listas_correctas(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    v, prov, ev = _correr(pw_page, campos, V_IDS)
    assert v == {"codigo": [f[0] for f in F2], "asunto": [f[1] for f in F2], "estado": [f[2] for f in F2]}
    assert set(prov.values()) == {"fingerprint"}
    assert {e["field"] for e in ev} == {"codigo", "asunto", "estado"} and all(e["kind"] == "list" for e in ev)


def test_columnas_permutadas_lee_la_del_encabezado(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    v, prov, _ev = _correr(pw_page, campos, V_PERM)
    assert v["codigo"] == [f[0] for f in F2] and v["asunto"] == [f[1] for f in F2] and v["estado"] == [f[2] for f in F2]


def test_encabezado_ausente_se_abstiene(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    v, prov, ev = _correr(pw_page, campos, V_RENOMBRADO)
    assert v == {"codigo": None, "asunto": None, "estado": None} and ev == []


def test_dos_tablas_parecidas_se_abstiene(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    v, prov, ev = _correr(pw_page, campos, V_GEMELAS)
    assert v == {"codigo": None, "asunto": None, "estado": None} and "fingerprint" not in prov.values()


def test_elige_por_la_huella_entre_dos_tablas_si_una_se_parece_mas(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    # la tabla del título «Expedientes» (clases cambiadas) y otra de pagos: gana la de los expedientes
    html = V_IDS.replace("</body>", "") + V_OTRA.replace("<body>", "") + "</body>"
    v, prov, _ev = _correr(pw_page, campos, html)
    assert v["codigo"] == [f[0] for f in F2] and set(prov.values()) == {"fingerprint"}


def test_lista_vacia_legitima_no_toma_la_de_otra_lista(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    v, _prov, _ev = _correr(pw_page, campos, V_VACIA)          # la tabla está, sin filas
    assert v == {"codigo": None, "asunto": None, "estado": None}
    v, _prov, _ev = _correr(pw_page, campos, V_OTRA)           # la tabla no está; solo hay otra distinta
    assert v == {"codigo": None, "asunto": None, "estado": None}


def test_un_item_que_ya_lee_otro_campo_se_abstiene(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    # «asunto» sigue por su selector, pero «estado» (curado por la huella) caería en una columna que ya lee otro campo
    campos[0].selector = "table td:nth-child(3)"               # «codigo» lee la columna 3 (la de estado)
    v, prov, _ev = _correr(pw_page, campos, V_IDS)
    assert v["codigo"] == [f[2] for f in F2] and prov["codigo"] == "cached"
    assert v["estado"] is None                                  # su columna ya la leyó «codigo»
    assert v["asunto"] == [f[1] for f in F2] and prov["asunto"] == "fingerprint"


def test_sin_rasgos_propios_no_busca(pw_page):
    pw_page.set_content("<body><ul><li>uno</li><li>dos</li></ul><ul><li>tres</li></ul></body>")
    f = Field("items", selector="ul:first-of-type li", many=True)
    out: dict = {}
    extract_fields(pw_page, [f], None, heal_fp=True, fp_lists=True, fp_out=out)
    f.fingerprint = out.get("items")
    pw_page.set_content("<body><ul><li>cuatro</li><li>cinco</li></ul><ul><li>seis</li></ul></body>")
    v, _s, prov = extract_fields(pw_page, [Field("items", selector="ul.no li", many=True, fingerprint=f.fingerprint)],
                                 None, heal_fp=True, fp_lists=True)
    assert v["items"] is None                       # dos <ul> sin clase ni título: no se adivina


# ---------------------------------------------------------------- listas no tabulares
LISTA = """<body><section class="resultados"><h2>Resultados</h2><ul class="items"><li class="it">uno</li><li class="it">dos
</li><li class="it">tres</li></ul></section></body>"""


def test_lista_ul_se_cura_por_el_contenedor(pw_page):
    f = Field("nombres", selector="ul.items li", many=True)
    pw_page.set_content(LISTA)
    out: dict = {}
    extract_fields(pw_page, [f], None, heal_fp=True, fp_lists=True, fp_out=out)
    assert out["nombres"]["rel"] == ["li"] and "col" not in out["nombres"]
    f.fingerprint = out["nombres"]
    pw_page.set_content(LISTA.replace('class="items"', 'class="zz"').replace('class="it"', 'class="q"')
                        .replace("uno", "cuatro").replace("dos", "cinco").replace("tres", "seis"))
    v, _s, prov = extract_fields(pw_page, [f], None, heal_fp=True, fp_lists=True)
    assert v["nombres"] == ["cuatro", "cinco", "seis"] and prov["nombres"] == "fingerprint"


# ---------------------------------------------------------------- grupos
GRUPO = """<body><h1>Expedientes</h1><div class="lista"><div class="fila"><span class="cod">EXP-1</span>
<span class="est">VIGENTE</span></div><div class="fila"><span class="cod">EXP-2</span><span class="est">VENCIDO</span>
</div></div></body>"""


def _grupo(sel_fila="div.fila"):
    return Field("filas", row_selector=sel_fila, item_fields=[Field("cod", selector="span.cod"),
                                                              Field("est", selector="span.est")])


def test_grupo_aprende_y_se_cura(pw_page):
    g = _grupo()
    pw_page.set_content(GRUPO)
    out: dict = {}
    v, _s, prov = extract_fields(pw_page, [g], None, heal_fp=True, fp_lists=True, fp_out=out)
    assert prov["filas"] == "group" and v["filas"][0] == {"cod": "EXP-1", "est": "VIGENTE"}
    fp = out["filas"]
    assert fp["group"] is True and set(fp["subs"]) == {"cod", "est"}
    assert "EXP-1" not in json.dumps(fp)
    g.fingerprint = fp
    nuevo = (GRUPO.replace('class="lista"', 'class="ll2"').replace('class="fila"', 'class="r"').replace("cod", "c9")
             .replace('class="est"', 'class="e9"').replace("EXP-1", "EXP-7").replace("EXP-2", "EXP-8"))
    pw_page.set_content(nuevo)
    ev: list = []
    v, _s, prov = extract_fields(pw_page, [g], None, heal_fp=True, fp_lists=True, fp_events=ev)
    assert prov["filas"] == "fingerprint" and v["filas"] == [{"cod": "EXP-7", "est": "VIGENTE"},
                                                             {"cod": "EXP-8", "est": "VENCIDO"}]
    assert ev and ev[0]["kind"] == "group"
    # flag apagado: el grupo sin filas sigue siendo None
    pw_page.set_content(nuevo)
    v, _s, prov = extract_fields(pw_page, [g], None, heal_fp=True)
    assert v["filas"] is None


def test_grupo_en_tabla_con_columnas_permutadas(pw_page):
    g = Field("regs", row_selector="table.tabla tbody tr",
              item_fields=[Field("codigo", selector="td:nth-child(1)"), Field("estado", selector="td:nth-child(3)")])
    pw_page.set_content(V1)
    out: dict = {}
    extract_fields(pw_page, [g], None, heal_fp=True, fp_lists=True, fp_out=out)
    assert out["regs"]["subs"]["estado"]["th"] == "Estado"
    g.fingerprint = out["regs"]
    pw_page.set_content(V_PERM)
    v, _s, prov = extract_fields(pw_page, [g], None, heal_fp=True, fp_lists=True)
    assert prov["regs"] == "fingerprint"
    assert v["regs"] == [{"codigo": f[0], "estado": f[2]} for f in F2]


def test_grupo_con_dos_contenedores_iguales_se_abstiene(pw_page):
    g = _grupo()
    pw_page.set_content(GRUPO)
    out: dict = {}
    extract_fields(pw_page, [g], None, heal_fp=True, fp_lists=True, fp_out=out)
    g.fingerprint = out["filas"]
    un = GRUPO.replace('class="fila"', 'class="r"').replace("<h1>Expedientes</h1>", "")
    pw_page.set_content("<body><h1>Expedientes</h1>" + un.split("<body>")[1].replace("</body>", "")
                        + un.split("<body>")[1].replace("</body>", "").replace("EXP-1", "EXP-5") + "</body>")
    v, _s, prov = extract_fields(pw_page, [g], None, heal_fp=True, fp_lists=True)
    assert v["filas"] is None


# ---------------------------------------------------------------- modos de texto, receta y almacén
def test_modos_de_texto_hashed_y_none(pw_page):
    for modo, clave in (("hashed", "thh"), ("none", None)):
        campos = _campos()
        pw_page.set_content(V1)
        out: dict = {}
        extract_fields(pw_page, campos, None, heal_fp=True, fp_lists=True, fp_out=out, fp_text=modo)
        e = out["asunto"]
        assert "th" not in e and "Asunto" not in json.dumps(e) and "Expedientes" not in json.dumps(e)
        if clave:
            assert e[clave]
        for f in campos:
            f.fingerprint = out[f.name]


def test_hashed_cura_con_columnas_permutadas(pw_page):
    campos = _campos()
    pw_page.set_content(V1)
    out: dict = {}
    extract_fields(pw_page, campos, None, heal_fp=True, fp_lists=True, fp_out=out, fp_text="hashed")
    for f in campos:
        f.fingerprint = out[f.name]
    v, prov, _ev = _correr(pw_page, campos, V_PERM, fp_text="hashed")
    assert v["codigo"] == [f[0] for f in F2] and v["estado"] == [f[2] for f in F2]


def test_receta_guarda_la_huella_de_lista_y_el_almacen_la_superpone():
    r = Recipe("t")
    lista = Field("filas", selector="td", many=True)
    r.fields = [lista]
    r.cache_field_fingerprint("filas", {"tag": "td"})
    assert lista.fingerprint is None and r.revision == 0       # una huella de escalar no entra en una lista
    fp = {"kind": "list", "cont": {"tag": "table", "cls": ["tabla"]}, "rel": ["tbody", "tr", "td"], "n": 3}
    r.cache_field_fingerprint("filas", fp)
    assert lista.fingerprint == fp and r.revision == 1
    assert Recipe.from_json(r.to_json()).fields[0].fingerprint == fp
    assert "fingerprint" in learned.extract(r)["fields"][0]
    assert listfp.es_de_lista(fp) and not listfp.es_de_lista({"tag": "td"})


def test_el_runner_la_enciende_por_defecto_y_false_la_apaga():
    """Encendida por defecto desde 2026-10-23; ``heal_fingerprint_lists=False`` = como antes, y
    sin ``heal_fingerprint`` no hay huella de ninguna clase."""
    from types import SimpleNamespace

    from talos.config import Config
    from talos.runner import RecipeRunner

    def kw(cfg):
        return RecipeRunner(SimpleNamespace(config=cfg))._field_fp_kw({}, [])

    assert Config().heal_fingerprint_lists is True
    assert kw(Config()).get("fp_lists") is True
    assert "fp_lists" not in kw(Config(heal_fingerprint_lists=False))
    assert kw(Config(heal_fingerprint=False)) == {}
