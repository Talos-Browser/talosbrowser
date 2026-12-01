"""D2, tema rn02extra: RN-02 en extracción, captcha y relevo. Un dato de otra fila no se entrega como el
pedido."""
from talos.ladder import _match_pairs
from talos.recipe import Field


def test_etiqueta_repetida_con_valores_distintos_no_entrega_la_primera_fila():
    pares = [("Estado", "VIGENTE"), ("Nombre", "A"), ("Estado", "CANCELADO")]
    assert _match_pairs(pares, Field("estado", "Estado")) is None


def test_etiqueta_repetida_con_el_mismo_valor_si_se_entrega():
    pares = [("Estado", "VIGENTE"), ("Estado:", " VIGENTE ")]
    assert _match_pairs(pares, Field("estado", "Estado")) == "VIGENTE"


def test_etiqueta_unica_sigue_igual():
    pares = [("Estado", "VIGENTE"), ("Estado civil", "SOLTERO")]
    assert _match_pairs(pares, Field("estado", "Estado")) == "VIGENTE"


def test_contencion_multipalabra_repetida_con_valores_distintos_es_none():
    pares = [("Fecha de expedicion del documento", "01/01/2000"), ("Fecha de expedicion del documento", "02/02/2001")]
    assert _match_pairs(pares, Field("f", "Fecha de expedicion")) is None


# ---- captcha/engine: un captcha no resuelto nunca cuenta como exito (cerrado antes; aqui queda fijado) ----------
from talos.captcha.engine import CaptchaEngine  # noqa: E402


class _Loc:
    def screenshot(self):
        return b"png"


class _PaginaCaptcha:
    """Siempre muestra un captcha de texto; el envio no lo quita."""
    url = "http://127.0.0.1/x"

    def evaluate(self, js, *a):
        return {"tipo": "texto", "tieneInput": True, "tieneSubmit": True, "nombrado": True}

    def locator(self, sel):
        return _Loc()

    def fill(self, *a):
        pass

    def click(self, *a):
        pass

    def wait_for_load_state(self, *a):
        pass

    def reload(self):
        pass


class _Solver:
    name = "falso"

    def __init__(self, respuesta):
        self.respuesta = respuesta

    def handles(self, kind):
        return True

    def solve(self, img, kind):
        return self.respuesta


def test_success_que_devuelve_none_no_es_exito():
    r = CaptchaEngine([_Solver("abc")], max_attempts=2).maybe_solve(_PaginaCaptcha(), lambda p: None)
    assert r["solved"] is False


def test_solver_que_devuelve_none_o_basura_no_es_exito():
    for resp in (None, "", "a\nb", 123):
        r = CaptchaEngine([_Solver(resp)], max_attempts=2).maybe_solve(_PaginaCaptcha(), lambda p: True)
        assert r["solved"] is False, resp


# ---- Config.kv_ambiguous_none: el interruptor de la etiqueta repetida -------------------------------------------
def test_kv_ambiguous_none_false_vuelve_a_la_primera_fila():
    pares = [("Estado", "VIGENTE"), ("Nombre", "A"), ("Estado", "CANCELADO")]
    assert _match_pairs(pares, Field("estado", "Estado"), ambiguous_none=False) == "VIGENTE"


def test_extract_fields_etiqueta_repetida_sigue_la_escalera_y_queda_en_none():
    from _fakes import FakePage
    from talos.ladder import extract_fields
    pares = [["Estado", "VIGENTE"], ["Estado", "CANCELADO"]]
    values, _, prov = extract_fields(FakePage(eval_value=pares), [Field("estado", "Estado")], model=None)
    assert values["estado"] is None and prov.get("estado") != "kv"
    values, _, prov = extract_fields(FakePage(eval_value=pares), [Field("estado", "Estado")], model=None,
                                     kv_ambiguous_none=False)
    assert values["estado"] == "VIGENTE" and prov["estado"] == "kv"


def test_el_runner_pasa_kv_ambiguous_none_solo_si_se_apaga():
    from types import SimpleNamespace

    from talos.config import Config
    from talos.runner import RecipeRunner
    r = RecipeRunner.__new__(RecipeRunner)
    r.talos = SimpleNamespace(config=Config())
    assert "kv_ambiguous_none" not in r._evidence_kw()
    r.talos = SimpleNamespace(config=Config(kv_ambiguous_none=False))
    assert r._evidence_kw()["kv_ambiguous_none"] is False


# ---- Config.kv_short_keys_none: una clave de una palabra no la toma un campo más largo (hallado con hypothesis)
def test_clave_de_una_palabra_no_la_toma_un_campo_mas_largo():
    pares = [("Estado", "Vigente")]
    assert _match_pairs(pares, Field("estado_civil", "Estado civil")) is None
    assert _match_pairs(pares, Field("estado_civil", "Estado civil"), short_keys_none=False) == "Vigente"
    # una clave de varias palabras dentro de la etiqueta casa igual, y la igualdad exacta también
    assert _match_pairs([("Estado civil", "Soltero")], Field("ec", "Estado civil del titular")) == "Soltero"
    assert _match_pairs(pares, Field("estado", "Estado")) == "Vigente"


def test_extract_fields_y_runner_con_kv_short_keys_none():
    from types import SimpleNamespace

    from _fakes import FakePage
    from talos.config import Config
    from talos.ladder import extract_fields
    from talos.runner import RecipeRunner
    pares = [["Estado", "Vigente"]]
    values, _, prov = extract_fields(FakePage(eval_value=pares), [Field("ec", "Estado civil")], model=None)
    assert values["ec"] is None and prov.get("ec") != "kv"
    values, _, prov = extract_fields(FakePage(eval_value=pares), [Field("ec", "Estado civil")], model=None,
                                     kv_short_keys_none=False)
    assert values["ec"] == "Vigente" and prov["ec"] == "kv"
    r = RecipeRunner.__new__(RecipeRunner)
    r.talos = SimpleNamespace(config=Config())
    assert "kv_short_keys_none" not in r._evidence_kw()
    r.talos = SimpleNamespace(config=Config(kv_short_keys_none=False))
    assert r._evidence_kw()["kv_short_keys_none"] is False
