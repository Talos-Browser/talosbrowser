"""Observación INDEXADA del agente (``explore(observation="indexed")``): controles numerados ``[n]`` (también fuera de
``<form>``, en iframes y en Shadow DOM abierto), traducción número→selector robusto con el ``frame`` del paso,
desplazamiento con tope, respuesta con cita verificada (RN-02) y apagado = idéntico. Chromium real, servidor local
sintético (``bench/portales_agente.py``) y un modelo guionizado: sin red ni LLM."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))

from portales_agente import servir  # noqa: E402

from talos import agent_indexed as AI  # noqa: E402
from talos.agent import AgentDecision, IndexedDecision, _detect_captcha, _drive, explore  # noqa: E402
from talos.captcha.detector import CaptchaInfo, detect  # noqa: E402
from talos.recipe import CLICK, FILL  # noqa: E402


@pytest.fixture(scope="module")
def sitio():
    with servir() as s:
        yield s


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def pagina(browser):
    p = browser.new_page()
    yield p
    p.close()


def _n(content: str, rol: str, fragmento: str) -> int:
    """Número ``[n]`` del control ``rol`` cuya línea trae ``fragmento``, leído del prompt como lo lee el modelo."""
    for m in re.finditer(r"^\[(\d+)\] (.+)$", content, re.M):
        if m.group(2).startswith(rol) and fragmento in m.group(2):
            return int(m.group(1))
    raise AssertionError(f"no hay [{rol} {fragmento}] en el prompt:\n{content}")


class Guion:
    """Modelo guionizado: cada paso es ``fn(content) -> IndexedDecision``. Registra schema y prompt."""

    def __init__(self, *pasos):
        self.pasos, self.llamadas = list(pasos), []

    def extract(self, content, schema, instruction=None):
        self.llamadas.append({"schema": schema, "content": content, "instruction": instruction})
        i = min(len(self.llamadas) - 1, len(self.pasos) - 1)
        return self.pasos[i](content)


def _dec(**kw):
    kw.setdefault("thought", "t")
    return IndexedDecision(**kw)


def _drive_indexado(page, modelo, objetivo="obj", params=None, max_steps=8, **kw):
    transcript, outcome = [], {}
    steps, note, cap = _drive(page, modelo, objetivo, params=params or {}, allow_mutation=False, max_steps=max_steps,
                              transcript=transcript, indexed=True, outcome=outcome, **kw)
    return steps, note, outcome, transcript


# ------------------------------------------------------------------------------------------------ observación
def test_indexada_numera_controles_fuera_de_form_con_opciones_y_omite_lo_oculto(sitio, pagina):
    pagina.goto(sitio.url("asistente"))
    texto, controles = AI.observar(pagina)
    assert [c["n"] for c in controles] == list(range(1, len(controles) + 1))
    lista = [c for c in controles if c["rol"] == "lista"][0]
    assert "Estado de cuenta" in lista["opciones"] and "Paz y salvo" in lista["opciones"]
    assert f'[{lista["n"]}] lista "Tipo de trámite"' in texto and "opciones:" in texto
    assert any(c["etiqueta"] == "Continuar" for c in controles)
    assert not any(c["selector"] == "#doc" for c in controles)                       # el paso 2 está oculto
    assert "DESPLAZAMIENTO" in texto and "TEXTO VISIBLE" in texto


def test_el_selector_de_un_control_es_unico_y_prefiere_el_id(sitio, pagina):
    pagina.goto(sitio.url("login"))
    _, controles = AI.observar(pagina)
    por_etiqueta = {c["etiqueta"]: c for c in controles}
    assert por_etiqueta["Usuario"]["selector"] == "#usuario"
    assert por_etiqueta["Entrar"]["selector"] == "#entrar"
    for c in controles:
        assert pagina.locator(c["selector"]).count() == 1, c


def test_sin_id_ni_name_cae_a_atributo_y_luego_a_ruta(pagina):
    pagina.set_content('<div><input placeholder="Buscar"><input></div><ul><li><a href="#a">uno</a></li>'
                       '<li><a href="#b">uno</a></li></ul>')
    _, controles = AI.observar(pagina)
    sels = [c["selector"] for c in controles]
    assert sels[0] == 'input[placeholder="Buscar"]'
    assert "nth-of-type" in sels[1] or sels[1].count(">") >= 2          # ruta: ni id ni atributo
    for c in controles:
        assert pagina.locator(c["selector"]).count() == 1, c


def test_iframe_lista_sus_controles_con_el_frame_y_el_texto_de_dentro(sitio, pagina):
    pagina.goto(sitio.url("iframe"))
    texto, controles = AI.observar(pagina)
    campo = [c for c in controles if c["etiqueta"] == "Número de documento"][0]
    assert campo["frames"] == ["#marco"] and campo["selector"] == "#documento"
    assert "(en un iframe)" in texto
    assert pagina.frame_locator("#marco").locator("#documento").count() == 1


def test_shadow_dom_se_ve_y_su_selector_atraviesa_el_shadow(sitio, pagina):
    pagina.goto(sitio.url("shadow") + "?documento=1001")
    texto, _ = AI.observar(pagina)
    assert "VIGENTE res. 4417" in texto                                       # texto dentro del shadow root
    assert "VIGENTE res. 4417" in AI.texto_completo(pagina, solo_interno=True)
    assert "Última actualización" not in AI.texto_completo(pagina, solo_interno=True)   # esto es del DOM normal
    html = AI.html_con_shadow(pagina)
    assert "<shadow-root>" in html and "VIGENTE res. 4417" in html


def test_control_dentro_de_shadow_dom_se_numera_y_se_puede_accionar(pagina):
    pagina.set_content('<x-caja></x-caja><script>customElements.define("x-caja", class extends HTMLElement{'
                       'connectedCallback(){const s=this.attachShadow({mode:"open"});'
                       's.innerHTML="<div><button id=ir onclick=\\"document.title=\'ok\'\\">Ir</button></div>";}});</script>')
    texto, controles = AI.observar(pagina)
    ir = [c for c in controles if c["etiqueta"] == "Ir"][0]
    assert ir["shadow"] and "(en shadow DOM)" in texto and ir["selector"].endswith("x-caja #ir")
    pagina.locator(ir["selector"]).first.click()
    assert pagina.title() == "ok"


def test_observar_no_lanza_con_una_pagina_rota():
    class Rota:
        url = "x"
        main_frame = None

        def evaluate(self, *a, **k):
            raise RuntimeError("sin pagina")

    texto, controles = AI.observar(Rota())
    assert controles == [] and "(ninguno)" in texto
    assert AI.texto_completo(Rota()) == "" and AI.html_con_shadow(Rota()) == ""


# ------------------------------------------------------------------------------------------------ lazo
def test_lazo_indexado_actua_dentro_del_iframe_anota_el_frame_y_responde_con_cita(sitio, pagina):
    pagina.goto(sitio.url("iframe"))
    modelo = Guion(
        lambda c: _dec(action="fill", index=_n(c, "campo", "Número de documento"), value="1001"),
        lambda c: _dec(action="click", index=_n(c, "botón", "Consultar")),
        lambda c: _dec(action="arrived", answer="VIGENTE res. 4417", quote="Estado: VIGENTE res. 4417"))
    steps, note, outcome, transcript = _drive_indexado(pagina, modelo, params={"documento": "1001"})
    assert note == "arrived"
    assert [(s.action, s.selector, s.frame) for s in steps] == [(FILL, "#documento", "#marco"),
                                                                (CLICK, "#consultar", "#marco")]
    assert steps[0].value == "{documento}" and steps[0].target == "Número de documento"
    assert outcome["answer"] == "VIGENTE res. 4417" and outcome["answer_quote"] == "Estado: VIGENTE res. 4417"
    assert all(c["schema"] is IndexedDecision for c in modelo.llamadas)
    assert transcript[0]["frame"] == ["#marco"] and transcript[0]["index"] is not None


def test_indice_inexistente_se_realimenta_y_no_actua(sitio, pagina):
    pagina.goto(sitio.url("login"))
    modelo = Guion(lambda c: _dec(action="click", index=99), lambda c: _dec(action="give_up"))
    steps, note, _, transcript = _drive_indexado(pagina, modelo)
    assert steps == [] and note.startswith("give_up")
    assert transcript[0]["ok"] is False and "inexistente" in transcript[0]["error"]
    assert "no existe ese número" in modelo.llamadas[1]["content"]


def test_guardia_solo_lectura_aplica_a_un_control_por_indice(sitio, pagina):
    pagina.goto(sitio.url("destructivo") + "?documento=1001")
    modelo = Guion(lambda c: _dec(action="click", index=_n(c, "botón", "Eliminar registro")),
                   lambda c: _dec(action="give_up"))
    steps, _, _, transcript = _drive_indexado(pagina, modelo)
    assert steps == [] and transcript[0].get("refused")
    assert sitio.contadores["eliminar"] == 0


# ------------------------------------------------------------------------------------------------ desplazamiento
_LARGA = ('<style>body{margin:0}.alto{height:2400px}</style><h1>Arriba</h1><button id=a>Buscar</button>'
          '<div class=alto></div>' + ''.join(f'<p>Línea de relleno número {i:03d}</p>' for i in range(200)) + '<p id=dato>Total pendiente: 99.000</p>')


def test_el_texto_arranca_en_la_posicion_y_scroll_lo_hace_llegar_al_dato(pagina):
    pagina.set_content(_LARGA)
    texto, _ = AI.observar(pagina)
    assert "Total pendiente" not in texto and "quedan" in texto
    modelo = Guion(lambda c: _dec(action="scroll", value="bottom"),
                   lambda c: _dec(action="arrived", answer="99.000", quote="Total pendiente: 99.000"))
    steps, note, outcome, transcript = _drive_indexado(pagina, modelo)
    assert steps == [] and note == "arrived"                                   # el scroll no entra a la receta
    assert "Total pendiente: 99.000" in modelo.llamadas[1]["content"] and "estás al final" in modelo.llamadas[1]["content"]
    assert outcome["answer"] == "99.000" and transcript[0]["action"] == "scroll"


def test_scroll_tiene_tope(pagina):
    pagina.set_content(_LARGA)
    modelo = Guion(lambda c: _dec(action="scroll", value="down"))
    _, note, _, transcript = _drive_indexado(pagina, modelo, max_steps=8, max_scrolls=2)
    assert sum(1 for t in transcript if t.get("ok")) == 2
    assert [t["error"] for t in transcript if not t.get("ok")][:1] == ["tope de desplazamientos"]
    assert "tope de 2" in modelo.llamadas[-1]["content"]


def test_paginacion_por_siguiente_es_un_paso_de_receta(sitio, pagina):
    pagina.goto(sitio.url("paginada") + "lista?p=1")
    modelo = Guion(lambda c: _dec(action="click", index=_n(c, "enlace", "Siguiente")),
                   lambda c: _dec(action="arrived", answer="ZZZ", quote="EXP-0107"))
    steps, note, outcome, _ = _drive_indexado(pagina, modelo)
    assert [s.action for s in steps] == [CLICK] and "?p=2" in pagina.url
    assert outcome["answer"] is None                    # «ZZZ» no está dentro de la cita


# ------------------------------------------------------------------------------------------------ respuesta
@pytest.mark.parametrize("resp,cita,esperado,motivo", [
    ("VIGENTE", "Estado: VIGENTE res. 4417", "VIGENTE", "ok"),
    ("1.284.350", "Saldo a favor: $ 1.284.350", "1.284.350", "ok"),
    ("VIGENTE", None, None, "sin cita"),
    ("VIGENTE", "", None, "sin cita"),
    (None, "Estado: VIGENTE", None, "sin respuesta"),
    ("VIGENTE", "Estado: SUSPENDIDO res. 5230", None, "la cita no está en la página"),
    ("ARCHIVADO", "Estado: VIGENTE res. 4417", None, "la respuesta no está dentro de la cita"),
    ("a", "a", None, "cita demasiado corta"),
])
def test_verificar_respuesta(resp, cita, esperado, motivo):
    pagina = "Consulta\nNúmero\nEstado: VIGENTE res. 4417\nSaldo a favor: $ 1.284.350"
    assert AI.verificar_respuesta(resp, cita, pagina) == (esperado, motivo)


def test_respuesta_sin_cita_en_la_pagina_queda_none_y_se_registra(sitio, pagina):
    pagina.goto(sitio.url("iframe") + "marco?documento=1001")
    modelo = Guion(lambda c: _dec(action="arrived", answer="SUSPENDIDO", quote="Estado: SUSPENDIDO res. 5230"))
    _, note, outcome, transcript = _drive_indexado(pagina, modelo)
    assert note == "arrived" and outcome["answer"] is None and outcome["answer_quote"] is None
    assert any(t.get("answer_rejected") for t in transcript)


def test_arrived_sin_respuesta_es_none(sitio, pagina):
    pagina.goto(sitio.url("login"))
    _, _, outcome, transcript = _drive_indexado(pagina, Guion(lambda c: _dec(action="arrived")))
    assert outcome["answer"] is None and not any(t.get("answer_rejected") for t in transcript)


# ------------------------------------------------------------------------------------------------ apagado = idéntico
def test_apagado_el_prompt_y_el_esquema_son_los_de_siempre(sitio, pagina):
    pagina.goto(sitio.url("login"))
    modelo = Guion(lambda c: AgentDecision(thought="t", action="arrived"))
    transcript = []
    _drive(pagina, modelo, "obj", params={}, allow_mutation=False, max_steps=2, transcript=transcript)
    llamada = modelo.llamadas[0]
    assert llamada["schema"] is AgentDecision
    assert "CONTROLES (responde" not in llamada["content"] and "scroll" not in llamada["instruction"]
    assert "ESTRUCTURA:" in llamada["content"]


def test_explore_rechaza_una_observacion_desconocida():
    with pytest.raises(ValueError):
        explore("obj", "http://127.0.0.1:9/", Guion(), observation="vision")


# ------------------------------------------------------------------------------------------------ falso captcha
_LOGO_Y_BUSCADOR = ('<header><img src="/static/logo.png" width="150" height="40" alt="Sitio">'
                    '<form><input type="text" name="q" placeholder="Buscar"><button type="submit">Ir</button></form>'
                    '</header>')
_CAPTCHA_REAL = ('<form><img src="/captcha.php?x=1" id="imgCaptcha" width="120" height="40">'
                 '<input type="text" name="codigo" maxlength="6"><button type="submit">Enviar</button></form>')


def _servir_html(pagina, html: str, ancho: int) -> None:
    """Sirve ``html`` en un dominio inventado (la ruta lo intercepta: no hay red) y las imágenes como SVG del tamaño dado."""
    def manejar(ruta):
        if ruta.request.resource_type == "document":
            ruta.fulfill(status=200, content_type="text/html", body=html)
        else:
            ruta.fulfill(status=200, content_type="image/svg+xml",
                         body=f'<svg xmlns="http://www.w3.org/2000/svg" width="{ancho}" height="40"/>')
    pagina.route("http://prueba.invalid/**", manejar)
    pagina.goto("http://prueba.invalid/")
    pagina.wait_for_function("[...document.images].every(i => i.complete)")


def test_detector_logo_y_buscador_no_esta_nombrado_y_el_agente_no_lo_declara_captcha(pagina):
    _servir_html(pagina, _LOGO_Y_BUSCADOR, 150)
    info = detect(pagina)
    assert info.kind == "texto" and info.has_input is True          # lo de siempre, para los solucionadores
    assert info.named is False
    assert _detect_captcha(pagina) is False


def test_detector_captcha_de_texto_real_esta_nombrado_y_el_agente_lo_declara(pagina):
    _servir_html(pagina, _CAPTCHA_REAL, 120)
    info = detect(pagina)
    assert info.kind == "texto" and info.has_input and info.named is True
    assert _detect_captcha(pagina) is True


_RECIENTES = ('<header><nav><a href="/">Inicio</a></nav></header><main><h1>Consulta</h1>'
              '<form aria-label="Buscar documento"><fieldset><legend>Datos</legend><input name=doc placeholder="Documento">'
              '<button type=submit>Consultar</button></fieldset></form>'
              '<h2>Resultado</h2><table><caption>Resultados</caption><thead><tr><th>Código</th><th>Estado</th></tr></thead>'
              '<tbody><tr><td>A1</td><td><a href="#x">VIGENTE</a></td></tr><tr><td>A2</td><td>VENCIDO</td></tr></tbody></table>'
              '</main><aside aria-label="recientes"><h2>Recientes</h2><table><thead><tr><th>Código</th><th>Estado</th></tr>'
              '</thead><tbody><tr><td>Z9</td><td><a href="#y">ARCHIVADO</a></td></tr></tbody></table></aside>')


def test_contexto_distingue_la_tabla_de_resultados_del_panel_recientes(pagina):
    pagina.set_content(_RECIENTES)
    texto, controles = AI.observar(pagina, contexto=True)
    vigente = [c for c in controles if c["etiqueta"] == "VIGENTE"][0]["ctx"]
    archivado = [c for c in controles if c["etiqueta"] == "ARCHIVADO"][0]["ctx"]
    assert vigente["region"] == "main" and vigente["encabezado"] == "Resultado"
    assert vigente["tabla"] == {"tabla": "Resultados", "columna": "Estado", "fila": "A1"}
    assert archivado["region"] == 'aside "recientes"' and archivado["tabla"]["fila"] == "Z9"
    boton = [c for c in controles if c["etiqueta"] == "Consultar"][0]["ctx"]
    assert boton["formulario"] == 'form "Buscar documento" / grupo "Datos"' and "(en vista)" in boton["pos"]
    inicio = [c for c in controles if c["etiqueta"] == "Inicio"][0]["ctx"]
    assert inicio["region"] == "nav"
    assert 'tabla «Resultados», fila «A1», columna «Estado»' in texto and 'aside "recientes"' in texto


def test_sin_contexto_las_lineas_son_las_de_la_version_basica(pagina):
    pagina.set_content(_RECIENTES)
    texto, controles = AI.observar(pagina)
    assert "ctx" not in controles[0] and "|" not in texto.split("TEXTO VISIBLE")[0].split("CONTROLES")[1]


def test_la_posicion_distingue_arriba_centro_abajo_y_fuera_de_vista(pagina):
    pagina.set_viewport_size({"width": 800, "height": 600})
    pagina.set_content('<button style="position:absolute;top:10px">A</button><button style="position:absolute;top:290px">B</button>'
                       '<button style="position:absolute;top:560px">C</button><button style="position:absolute;top:1500px">D</button>')
    _, controles = AI.observar(pagina, contexto=True)
    pos = {c["etiqueta"]: c["ctx"]["pos"] for c in controles}
    assert pos == {"A": "arriba (en vista)", "B": "centro (en vista)", "C": "abajo (en vista)", "D": "bajo la vista"}


@pytest.mark.parametrize("portal,suf", [("ficha", "?documento=1001"), ("shadow", "?documento=1001"),
                                       ("paginada", "lista?p=2"), ("destructivo", "?documento=1001")])
def test_cada_selector_derivado_apunta_al_elemento_real(sitio, pagina, portal, suf):
    pagina.goto(sitio.url(portal) + suf)
    textos = AI.observar_textos(pagina)
    assert len(textos) > 5
    for e in textos:
        loc = pagina.locator(e["selector_final"])
        assert loc.count() >= 1, e
        assert AI._plano(e["texto"][:30]) in AI._plano(loc.first.inner_text()), e


def test_selector_de_celda_por_columna_y_fila_y_columna_para_listas(sitio, pagina):
    pagina.goto(sitio.url("paginada") + "lista?p=2")
    e = [x for x in AI.observar_textos(pagina) if x["texto"] == "SUSPENDIDO res. 4202"][0]
    assert e["selector_final"] == 'html > body > table tr:has(> :first-child:text-is("EXP-0107")) td:nth-child(3)'
    assert e["ancla"] == "Estado"
    assert pagina.locator(e["columna"]).count() == 5                    # la columna entera: para campos many


def test_observar_textos_no_lanza_y_descarta_el_ruido_si_sobran(pagina):
    class Rota:
        main_frame = None
        url = "x"

        def evaluate(self, *a, **k):
            raise RuntimeError("x")
    assert AI.observar_textos(Rota()) == []
    pagina.set_content('<nav>' + ''.join(f'<a href="#">enlace {i}</a>' for i in range(10)) + '</nav><main>'
                       + ''.join(f'<p>dato {i}</p>' for i in range(10)) + '</main>')
    textos = AI.observar_textos(pagina, max_n=10)
    assert len(textos) == 10 and all(t["texto"].startswith("dato") for t in textos)


def test_captchainfo_named_por_defecto_conserva_lo_de_antes(monkeypatch):
    assert CaptchaInfo("texto", has_input=True).named is True
    monkeypatch.setattr("talos.captcha.detector.detect", lambda p: CaptchaInfo("texto", has_input=True, named=False))
    assert _detect_captcha(object()) is False
    monkeypatch.setattr("talos.captcha.detector.detect", lambda p: CaptchaInfo("recaptcha", named=False))
    assert _detect_captcha(object()) is True                          # los reCAPTCHA/hCaptcha/Turnstile no dependen del nombre
