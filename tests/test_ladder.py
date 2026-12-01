"""Tests de la escalera de extracción (peldaños 1/2/3/4) — v2 (3-tupla con procedencia)."""
from _fakes import FakeModel, FakePage

from talos.ladder import _match_in_tables, _norm_label, extract_fields, extract_tables, ocr_extract
from talos.recipe import Field


def test_rung1_cached_selectors_visibles():
    page = FakePage(dom={"#n": [{"text": "Juan Pérez", "visible": True}],
                         "#items": [{"text": "a"}, {"text": "b"}]})
    fields = [Field("nombre", selector="#n"), Field("items", selector="#items", many=True)]
    values, sels, prov = extract_fields(page, fields, model=None)
    assert values["nombre"] == "Juan Pérez"
    assert values["items"] == ["a", "b"]
    assert sels["nombre"] == "#n"
    assert prov["nombre"] == "cached"


def test_rung1_skips_hidden():
    page = FakePage(dom={"#h": [{"text": "placeholder oculto", "visible": False}]})
    values, sels, _ = extract_fields(page, [Field("x", selector="#h")], model=None)
    assert values["x"] is None            # elemento oculto no es un dato
    assert "x" not in sels


def test_read_attr():
    page = FakePage(dom={"#link": [{"text": "ver", "attrs": {"href": "/cert.pdf"}, "visible": True}]})
    values, _, _ = extract_fields(page, [Field("url", selector="#link", attr="href")], model=None)
    assert values["url"] == "/cert.pdf"


def test_rn02_missing_is_none():
    page = FakePage(dom={})
    values, sels, _ = extract_fields(page, [Field("x", selector="#no")], model=None)
    assert values["x"] is None
    assert "x" not in sels


def test_rung3_schema_llm_for_pending():
    page = FakePage(dom={}, eval_value="# Resultado\nNombre: Ana\nEstado: vigente")
    model = FakeModel({"nombre": "Ana", "estado": "vigente", "ausente": None})
    fields = [Field("nombre", "Nombre"), Field("estado", "Estado"), Field("ausente", "No está")]
    values, _, prov = extract_fields(page, fields, model=model)
    assert values["nombre"] == "Ana"
    assert values["estado"] == "vigente"
    assert values["ausente"] is None
    assert prov["nombre"] == "llm"


def test_invalid_field_name_does_not_kill_rung3():
    # Un nombre inválido para Pydantic (guion bajo inicial) no debe tumbar todo el peldaño 3.
    page = FakePage(dom={}, eval_value="v1 v2")
    model = FakeModel({"_interno": "v1", "normal": "v2"})
    values, _, _ = extract_fields(page, [Field("_interno", "x"), Field("normal", "y")], model=model)
    assert values["normal"] == "v2"       # el campo válido se extrajo pese al inválido


def test_cached_wins_over_llm():
    page = FakePage(dom={"#n": [{"text": "cacheado", "visible": True}]}, eval_value="Nombre: otro")
    model = FakeModel({"nombre": "del-llm"})
    values, sels, prov = extract_fields(page, [Field("nombre", selector="#n")], model=model)
    assert values["nombre"] == "cacheado"
    assert prov["nombre"] == "cached"


def test_extract_tables():
    page = FakePage(eval_value=[{"headers": ["a", "b"], "records": [{"a": "1", "b": "2"}]}])
    assert extract_tables(page) == [{"headers": ["a", "b"], "records": [{"a": "1", "b": "2"}]}]


def test_extract_tables_blindaje_no_lista():
    # eval_value no-lista (p.ej. markdown string) → [] en vez de romper el peldaño 2
    assert extract_tables(FakePage(eval_value="markdown suelto")) == []


# --- Peldaño 2: tablas CLAVE-VALOR (la forma dominante de los portales del Estado) ------------------
def test_norm_label():
    assert _norm_label("Fecha de Expedición:") == "fecha de expedicion"
    assert _norm_label("  Estado  ") == "estado"
    assert _norm_label(None) == ""


def test_match_in_tables_exacto():
    tablas = [{"headers": [], "records": [["Estado", "VIGENTE"],
                                          ["Fecha de expedición", "09/01/1996"]]}]
    assert _match_in_tables(tablas, Field("estado", "Estado del antecedente")) == "VIGENTE"     # alt exacto
    assert _match_in_tables(tablas, Field("fecha_expedicion", "Fecha de expedición")) == "09/01/1996"
    assert _match_in_tables(tablas, Field("otro", "Otro campo")) is None


def test_match_in_tables_no_confunde_token_corto():
    # 'estado' NO debe agarrar 'Estado civil', ni 'fecha' 'Fecha de nacimiento' (el falso positivo de M1)
    tablas = [{"headers": [], "records": [["Estado civil", "Casado"], ["Fecha de nacimiento", "01/01/1990"]]}]
    assert _match_in_tables(tablas, Field("estado", "Estado")) is None
    assert _match_in_tables(tablas, Field("fecha", "Fecha")) is None


def test_match_in_tables_contencion_multi_palabra():
    # una etiqueta de 2+ palabras SÍ casa por secuencia de tokens (no ambigua)
    tablas = [{"headers": [], "records": [["Fecha de expedición documento", "09/01/1996"]]}]
    assert _match_in_tables(tablas, Field("fexp", "Fecha de expedición")) == "09/01/1996"


def test_match_in_tables_dict_de_un_par():
    tablas = [{"headers": ["Nombre"], "records": [{"Nombre": "Ana Ruiz"}]}]
    assert _match_in_tables(tablas, Field("nombre", "Nombre")) == "Ana Ruiz"


def test_extract_fields_peldano2_kv_sin_llm():
    # campo sin selector cacheado, SIN modelo → lo resuelve el par clave-valor (determinista, 0 LLM)
    page = FakePage(eval_value=[["Estado", "VIGENTE"]])       # pares que devuelve extract_kv
    values, sels, prov = extract_fields(page, [Field("estado", "Estado del antecedente")], model=None)
    assert values["estado"] == "VIGENTE"
    assert prov["estado"] == "kv"             # peldaño 2, no LLM


def test_extract_fields_peldano2_gana_al_llm():
    # si el par clave-valor resuelve, NO se paga LLM (aunque haya modelo)
    page = FakePage(eval_value=[["Estado", "VIGENTE"]])
    model = FakeModel({"estado": "del-llm"})
    values, _, prov = extract_fields(page, [Field("estado", "Estado")], model=model)
    assert values["estado"] == "VIGENTE" and prov["estado"] == "kv"


# --- peldaño OCR/PDF (el dato llega en un PDF, no en el DOM) ----------------------------------------
def test_ocr_extract_del_texto_ocr():
    ocr = lambda data: "Estado: VIGENTE\nCédula: 1234567"           # callable OCR (seam)
    got = ocr_extract(b"%PDF-1.4...", [Field("estado", "Estado")], FakeModel({"estado": "VIGENTE"}), ocr)
    assert got["estado"] == "VIGENTE"


def test_ocr_extract_seam_objeto_to_text():
    class _OCR:
        def to_text(self, data):
            return "texto ocr"
    got = ocr_extract(b"x", [Field("x", "X")], FakeModel({"x": "v"}), _OCR())
    assert got["x"] == "v"


def test_ocr_extract_degrada_sin_ocr_modelo_o_datos():
    assert ocr_extract(b"x", [Field("a", "A")], FakeModel({"a": "1"}), None) == {}     # sin OCR
    assert ocr_extract(b"x", [Field("a", "A")], None, lambda d: "t") == {}             # sin modelo
    assert ocr_extract(b"", [Field("a", "A")], FakeModel({}), lambda d: "t") == {}     # sin datos


# --- peldaño 4 (visión): FakeModel no lo dispara → hace falta un modelo que VEA -----------------------
class _VisionModel:
    """Modelo con read_captcha (visión). FakeModel no tiene → el peldaño 4 nunca se ejercitaba."""
    def __init__(self):
        self.vision_calls = 0

    def extract(self, content, schema, instruction=None):
        return schema()                                  # nada por LLM → fuerza el peldaño 4

    def read_captcha(self, image, hint=None):
        self.vision_calls += 1
        return "VISTO:" + (hint or "")


def test_peldano4_vision_no_crashea_y_extrae():
    page = FakePage(dom={}, eval_value="")               # sin tabla, sin selector, LLM vacío → peldaño 4
    vm = _VisionModel()
    values, _, prov = extract_fields(page, [Field("x", "Descripción X")], model=vm)
    assert values["x"] == "VISTO:Descripción X"          # ANTES: TypeError (faltaba 'model') abortaba todo
    assert prov["x"] == "vision" and vm.vision_calls == 1


def test_peldano4_respeta_presupuesto_de_vison():
    page = FakePage(dom={}, eval_value="")
    vm = _VisionModel()
    extract_fields(page, [Field(f"c{i}", f"campo {i}") for i in range(6)], model=vm)
    assert vm.vision_calls == 3                           # cap _VISION_BUDGET, no 6 capturas/llamadas
