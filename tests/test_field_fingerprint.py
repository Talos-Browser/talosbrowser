"""Huella estructural de los CAMPOS de extracción (``Config.heal_fingerprint``) y ``Field.frame``.

Chromium real sobre HTML sintético local. Cubre: el campo aprende la huella cuando su selector lee el dato; con id,
clases o etiquetas cambiados lo halla por la huella (procedencia ``fingerprint``); sin ganadora clara se abstiene
(RN-02); con el flag apagado todo es idéntico; no guarda el valor; modos de texto; el campo dentro de un iframe; el
estado aprendido se guarda y se superpone (``learned``); ``talos record`` graba el ``frame`` del campo."""
from __future__ import annotations

import json

import pytest
from playwright.sync_api import sync_playwright

from talos import learned
from talos.ladder import extract_fields
from talos.record import assemble_recipe
from talos.recipe import Field, Recipe

V1 = """<body><h1>Consulta</h1><table class="ficha">
<tr><th>Estado</th><td id="est" class="estado">VIGENTE</td></tr>
<tr><th>Saldo</th><td id="sal" class="saldo">1.250</td></tr>
<tr><th>Fecha de corte</th><td id="fec" class="fecha">2026-01-05</td></tr></table>
<a id="doc" class="pdf" href="/cert/77">Descargar</a></body>"""
# ids y ETIQUETAS cambiados (las clases se conservan): el selector cacheado muere y el clave-valor no encuentra la etiqueta
V2_TEXTOS = """<body><h1>Consulta</h1><table class="ficha">
<tr><th>Situación jurídica</th><td id="q1" class="estado">SUSPENDIDO</td></tr>
<tr><th>Valor adeudado</th><td id="q2" class="saldo">9.900</td></tr>
<tr><th>Corte</th><td id="q3" class="fecha">2026-02-07</td></tr></table>
<a id="d2" class="pdf" href="/cert/88">Bajar</a></body>"""
# ids y CLASES cambiados (las etiquetas se conservan)
V2_IDS = (V1.replace("VIGENTE", "SUSPENDIDO").replace("1.250", "9.900").replace("2026-01-05", "2026-02-07")
          .replace('id="est" class="estado"', 'id="a1" class="x1"').replace('id="sal" class="saldo"', 'id="a2" class="x2"')
          .replace('id="fec" class="fecha"', 'id="a3" class="x3"').replace('id="doc" class="pdf"', 'id="a4" class="x4"')
          .replace("/cert/77", "/cert/88"))
# todo cambiado (id, clases y etiquetas): la huella no llega al umbral y se abstiene
V3_TODO = """<body><h1>Consulta</h1><table class="ficha">
<tr><th>Situación jurídica</th><td id="q1" class="a">SUSPENDIDO</td></tr>
<tr><th>Valor adeudado</th><td id="q2" class="b">9.900</td></tr>
<tr><th>Corte</th><td id="q3" class="c">2026-02-07</td></tr></table></body>"""
GEMELOS = """<body><section><span class="v">AAA</span></section><section><span class="v">BBB</span></section></body>"""


@pytest.fixture(scope="module")
def pw_page():
    with sync_playwright() as p:
        br = p.chromium.launch()
        pg = br.new_page()
        yield pg
        br.close()


def _campos():
    return [Field("estado", selector="#est"), Field("saldo", selector="#sal"), Field("fecha", selector="#fec"),
            Field("doc", selector="#doc", attr="href")]


def _aprender(pg, campos, **kw):
    pg.set_content(V1)
    out: dict = {}
    v, _s, prov = extract_fields(pg, campos, None, heal_fp=True, fp_out=out, **kw)
    assert set(prov.values()) == {"cached"}, (v, prov)
    for f in campos:
        f.fingerprint = out.get(f.name)
    return v, out


# ---------------------------------------------------------------- aprender
def test_el_campo_aprende_su_huella_sin_guardar_el_valor(pw_page):
    campos = _campos()
    v, out = _aprender(pw_page, campos)
    assert v["estado"] == "VIGENTE" and set(out) == {"estado", "saldo", "fecha", "doc"}
    crudo = json.dumps(out, ensure_ascii=False)
    for dato in ("VIGENTE", "1.250", "2026-01-05", "/cert/77"):
        assert dato not in crudo                       # la huella dice DÓNDE está el dato, nunca el dato
    assert out["estado"]["tag"] == "td" and out["estado"]["txt"] == "Estado" and out["doc"]["tag"] == "a"
    assert len(crudo) < 800


def test_no_reaprende_si_ya_traia_huella_y_los_many_y_grupos_no_la_llevan(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    out: dict = {}
    extract_fields(pw_page, campos, None, heal_fp=True, fp_out=out)
    assert out == {}                                   # ya la traían: una corrida más no la toca
    lista = Field("filas", selector="td", many=True)
    out = {}
    v, _s, _p = extract_fields(pw_page, [lista], None, heal_fp=True, fp_out=out)
    assert v["filas"] and out == {}
    r = Recipe("t")
    r.fields = [lista]
    r.cache_field_fingerprint("filas", {"tag": "td"})
    assert lista.fingerprint is None and r.revision == 0


def test_flag_apagado_es_identico(pw_page):
    campos = _campos()
    pw_page.set_content(V1)
    v0, s0, p0 = extract_fields(pw_page, campos, None)
    out: dict = {}
    v1, s1, p1 = extract_fields(pw_page, campos, None, heal_fp=False, fp_out=out)
    assert (v0, s0, p0) == (v1, s1, p1) and out == {}
    for f in campos:                                   # con huella guardada, el flag apagado tampoco la usa
        f.fingerprint = {"tag": "td", "cls": ["estado"], "txt": "Estado", "pos": 0.33, "path": ["tr", "tbody", "table", "body"]}
    pw_page.set_content(V2_TEXTOS)
    v, _s, p = extract_fields(pw_page, campos, None, heal_fp=False)
    assert all(x is None for x in v.values()) and p == {}


# ---------------------------------------------------------------- encontrar por la huella
def test_con_ids_y_etiquetas_cambiados_lo_halla_por_la_huella(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    pw_page.set_content(V2_TEXTOS)
    v, sels, prov = extract_fields(pw_page, campos, None, heal_fp=True, fp_out={})
    assert v == {"estado": "SUSPENDIDO", "saldo": "9.900", "fecha": "2026-02-07", "doc": "/cert/88"}
    assert set(prov.values()) == {"fingerprint"} and sels == {}      # una adivinanza no se cachea como selector
    v, _s, prov = extract_fields(pw_page, campos, None)              # sin el flag: se rinde, como siempre
    assert all(x is None for x in v.values()) and prov == {}


def test_con_ids_y_clases_cambiados_lo_resuelve_algo_y_da_el_dato_correcto(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    pw_page.set_content(V2_IDS)
    v, _s, prov = extract_fields(pw_page, campos, None, heal_fp=True, fp_out={})
    assert v == {"estado": "SUSPENDIDO", "saldo": "9.900", "fecha": "2026-02-07", "doc": "/cert/88"}, prov
    assert prov["doc"] == "fingerprint"


def test_sin_ganadora_clara_se_abstiene(pw_page):
    campos = _campos()
    _aprender(pw_page, campos)
    pw_page.set_content(V3_TODO)                       # id, clases y etiquetas distintos: no llega al umbral
    v, _s, prov = extract_fields(pw_page, campos[:3], None, heal_fp=True, fp_out={})
    assert all(x is None for x in v.values()) and prov == {}
    # gemelos: dos candidatas con la misma huella y datos DISTINTOS -> ni una ni otra
    f = Field("x", selector="section:nth-child(1) .v")
    pw_page.set_content(GEMELOS)
    out: dict = {}
    assert extract_fields(pw_page, [f], None, heal_fp=True, fp_out=out)[0] == {"x": "AAA"}
    f.fingerprint, f.selector = out["x"], ".ya-no-existe"
    assert extract_fields(pw_page, [f], None, heal_fp=True, fp_out={})[0] == {"x": None}


def test_un_campo_que_falta_no_se_queda_con_el_dato_de_un_parecido(pw_page):
    # la página trae #home pero no #ph: la huella de #ph (un <p> sin clases ni etiqueta) se parece a #home, y aun así
    # no debe leer su valor: sin rasgos propios no basta, y #home ya lo leyó otro campo (un nodo, un campo)
    pw_page.set_content("<body><div><p id='ph'>Popup</p><p id='home'>Inicio</p></div></body>")
    fs = [Field("ph", selector="#ph"), Field("home", selector="#home")]
    out: dict = {}
    extract_fields(pw_page, fs, None, heal_fp=True, fp_out=out)
    for f in fs:
        f.fingerprint = out[f.name]
    pw_page.set_content("<body><div><p id='home'>Inicio</p></div></body>")
    v, _s, prov = extract_fields(pw_page, fs, None, heal_fp=True, fp_out={})
    assert v == {"ph": None, "home": "Inicio"} and prov == {"home": "cached"}
    # con rasgos propios pero el nodo ya leído por otro campo: tampoco
    a, b = Field("a", selector=".va"), Field("b", selector=".vb")
    pw_page.set_content("<body><div><p class='va'>uno</p><p class='vb'>dos</p></div></body>")
    out = {}
    extract_fields(pw_page, [a, b], None, heal_fp=True, fp_out=out)
    a.fingerprint, b.fingerprint = out["a"], out["b"]
    pw_page.set_content("<body><div><p class='va'>uno</p></div></body>")
    v, _s, _p = extract_fields(pw_page, [a, b], None, heal_fp=True, fp_out={})
    assert v == {"a": "uno", "b": None}


def test_un_td_y_el_b_que_contiene_son_el_mismo_dato_no_una_ambiguedad(pw_page):
    f = Field("estado", selector="td.estado")
    pw_page.set_content("<body><table><tr><th>Estado</th><td class='estado'>VIGENTE</td></tr><tr><th>Otro</th><td>X</td></tr></table>")
    out: dict = {}
    extract_fields(pw_page, [f], None, heal_fp=True, fp_out=out)
    f.fingerprint, f.selector = out["estado"], None
    pw_page.set_content("<body><table><tr><th>Estado</th><td class='estado'><b>ANULADO</b></td></tr><tr><th>Otro</th><td>X</td></tr></table>")
    v, _s, prov = extract_fields(pw_page, [f], None, heal_fp=True, fp_out={})
    assert v == {"estado": "ANULADO"} and prov["estado"] in ("fingerprint", "kv")


def test_modos_de_texto_hashed_y_none(pw_page):
    for modo in ("hashed", "none"):
        campos = _campos()
        _, out = _aprender(pw_page, campos, fp_text=modo)
        assert "Estado" not in json.dumps(out)         # la etiqueta no queda legible
        pw_page.set_content(V2_TEXTOS)
        v, _s, prov = extract_fields(pw_page, campos, None, heal_fp=True, fp_text=modo, fp_out={})
        assert v["estado"] == "SUSPENDIDO" and prov["estado"] == "fingerprint", (modo, v, prov)


def test_un_valor_oculto_no_cuenta(pw_page):
    f = Field("zzz", selector="#est")
    pw_page.set_content("<body><table><tr><th>Estado</th><td id='est' class='estado'>VIGENTE</td></tr></table>")
    out: dict = {}
    extract_fields(pw_page, [f], None, heal_fp=True, fp_out=out)
    f.fingerprint = out["zzz"]
    pw_page.set_content("<body><table><tr><th>Estado</th><td id='z' class='estado' style='display:none'>FANTASMA</td></tr></table>")
    assert extract_fields(pw_page, [f], None, heal_fp=True, fp_out={})[0] == {"zzz": None}


# ---------------------------------------------------------------- Recipe: serialización, hash
def test_recipe_roundtrip_hash_y_cache():
    r = Recipe("t", start_url="http://e/").add_field("a", selector="#a", frame="#marco")
    r.add_field("b", selector="#b")
    h0 = r.structural_hash()
    r.cache_field_fingerprint("b", {"tag": "td", "pos": 0})
    assert r.fields[1].fingerprint == {"tag": "td", "pos": 0} and r.revision == 1
    assert r.structural_hash() == h0                   # la huella es estado aprendido: fuera del hash
    r.cache_field_fingerprint("b", {"tag": "td", "pos": 0})
    assert r.revision == 1                             # sin cambios no mueve la revisión
    r2 = Recipe.from_json(r.to_json())
    assert r2.fields[0].frame == "#marco" and r2.fields[1].fingerprint == {"tag": "td", "pos": 0}
    assert r2.fields[1].to_dict().get("frame") is None and "fingerprint" not in r2.fields[0].to_dict()
    r3 = Recipe("t", start_url="http://e/").add_field("a", selector="#a").add_field("b", selector="#b")
    assert r3.structural_hash() != h0                  # el frame declarado SÍ entra al hash (cambiarlo decertifica)


# ---------------------------------------------------------------- Field.frame
MARCO = ("<body><p>Anterior: <b class='ant'>CANCELADO</b></p><p>Estado: <b class='estado'>VIGENTE</b></p>"
         "<table><tr><th>Saldo</th><td id='sal'>1.250</td></tr></table></body>")
MARCO2 = ("<body><p>Anterior: <b class='ant'>CANCELADO</b></p><p>Situación actual: <b class='estado'>SUSPENDIDO</b></p>"
          "<table><tr><th>Valor</th><td id='v9'>9.900</td></tr></table></body>")


def _con_marco(html: str, ident: str = "marco") -> str:
    return f"<body><h1>Portal</h1><b class='estado'>PRINCIPAL</b><iframe id='{ident}' srcdoc=\"{html}\"></iframe></body>"


def test_campo_en_iframe_se_lee_dentro_del_marco_y_aprende_su_huella(pw_page):
    pw_page.set_content(_con_marco(MARCO.replace('"', "&quot;")))
    f = Field("estado", selector=".estado", frame="#marco")
    out: dict = {}
    v, sels, prov = extract_fields(pw_page, [f, Field("titulo", selector="h1")], None, heal_fp=True, fp_out=out)
    assert v == {"estado": "VIGENTE", "titulo": "Portal"} and prov["estado"] == "cached" and "estado" in out
    # sin frame, el mismo selector lee el del documento principal (otro dato)
    assert extract_fields(pw_page, [Field("estado", selector=".estado")], None)[0] == {"estado": "PRINCIPAL"}
    # el selector murió y el marco cambió de texto: la huella lo halla DENTRO del marco, no en el principal
    f.fingerprint, f.selector = out["estado"], "#no-existe"
    pw_page.set_content(_con_marco(MARCO2.replace('"', "&quot;")))
    v, _s, prov = extract_fields(pw_page, [f], None, heal_fp=True, fp_out={})
    assert v == {"estado": "SUSPENDIDO"} and prov["estado"] == "fingerprint", (v, prov)


def test_campo_en_iframe_que_no_esta_es_none_no_un_dato_de_otro_lado(pw_page):
    pw_page.set_content("<body><b class='estado'>PRINCIPAL</b></body>")
    f = Field("estado", selector=".estado", frame="#marco")
    import talos.ladder as L
    orig = L._frame_of
    L._frame_of = lambda page, spec, timeout=10000: orig(page, spec, timeout=400)
    try:
        v, _s, prov = extract_fields(pw_page, [f], None)
    finally:
        L._frame_of = orig
    assert v == {"estado": None} and prov == {"estado": "marco_no_hallado"}


def test_marcos_anidados_con_lista(pw_page):
    interno = MARCO.replace('"', "&quot;")
    pw_page.set_content("<body><iframe id='fuera' src='about:blank'></iframe></body>")
    fr = [f for f in pw_page.frames if f != pw_page.main_frame][0]
    fr.set_content(f"<body><iframe id='dentro' srcdoc=\"{interno}\"></iframe></body>")
    f = Field("estado", selector=".estado", frame=["#fuera", "#dentro"])
    assert extract_fields(pw_page, [f], None)[0] == {"estado": "VIGENTE"}


def test_fastpath_no_toma_campos_de_iframe():
    from talos.fastpath import can_fast_path
    base = Recipe("t", start_url="http://e/").goto().add_field("a", selector="#a")
    assert can_fast_path(base)
    marco = Recipe("t", start_url="http://e/").goto().add_field("a", selector="#a", frame="#marco")
    assert not can_fast_path(marco)


# ---------------------------------------------------------------- record
def test_record_ensambla_el_frame_del_campo():
    acc = [{"kind": "field", "selector": ".estado", "label": "Estado", "frame": "#marco"},
           {"kind": "field", "selector": "#sal", "label": "Saldo"}]
    r = assemble_recipe("x", "http://e/", acc)
    assert [(f.name, f.frame) for f in r.fields] == [("estado", "#marco"), ("saldo", None)]


def test_overlay_gana_el_archivo_si_el_autor_cambio_el_campo():
    r = Recipe("t").add_field("a", selector="#a").add_field("b", selector="#b")
    r.fields[0].fingerprint = {"tag": "td", "pos": 0.5}
    r.fields[1].fingerprint = {"tag": "span", "pos": 0}
    guardado = learned.extract(r)
    nueva = Recipe("t").add_field("a", selector="#a").add_field("b", selector="#b")
    assert learned.overlay(nueva, guardado)
    assert nueva.fields[0].fingerprint == {"tag": "td", "pos": 0.5} and nueva.fields[1].fingerprint == {"tag": "span", "pos": 0}
    # el autor corrigió a mano el selector de «b»: en ese campo gana el archivo y su huella vieja se descarta
    editada = Recipe("t").add_field("a", selector="#a").add_field("b", selector="#b2")
    keep = learned.file_changes(learned.extract(editada), {**learned.extract(Recipe("t").add_field("a", selector="#a").add_field("b", selector="#b"))})
    assert keep["fields"] == {1}
    assert learned.overlay(editada, guardado, keep)
    assert editada.fields[0].fingerprint == {"tag": "td", "pos": 0.5} and editada.fields[1].fingerprint is None
