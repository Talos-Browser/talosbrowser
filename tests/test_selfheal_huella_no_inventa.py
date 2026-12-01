"""Lo no hallado no se inventa en el self-heal por huella (``structfp.field_pick``) y en el agente."""
import pytest

from talos import structfp
from talos.ladder import extract_fields
from talos.recipe import Field


class _Raiz:
    """Raíz falsa: ``evaluate`` devuelve las candidatas ya calculadas."""

    def __init__(self, cands):
        self._c = cands

    def evaluate(self, js, attr=None):
        return self._c


def _cand(txt, val, pos, vis=True):
    return {"tag": "span", "cls": ["f"], "txt": txt, "path": ["div", "form"], "pos": pos, "vis": vis, "val": val}


FP_INICIO = {"tag": "span", "cls": ["f"], "txt": "Fecha de inicio", "path": ["div", "form"], "pos": 0.0}


def test_fecha_de_fin_no_casa_con_fecha_de_inicio():
    # la página ya no tiene «Fecha de inicio»: solo la vecina «Fecha de fin»; entregar su valor sería un dato falso
    raiz = _Raiz([_cand("Fecha de fin", "2026-12-31", 0.0)])
    assert structfp.field_pick(raiz, FP_INICIO) is None


def test_fecha_de_fin_no_casa_aunque_haya_otras_etiquetas():
    raiz = _Raiz([_cand("Fecha de fin", "2026-12-31", 0.0), _cand("Estado", "VIGENTE", 1.0)])
    assert structfp.field_pick(raiz, FP_INICIO) is None


def test_apagado_vuelve_a_lo_de_antes():
    raiz = _Raiz([_cand("Fecha de fin", "2026-12-31", 0.0)])
    hit = structfp.field_pick(raiz, FP_INICIO, label_strict=False)
    assert hit and hit["value"] == "2026-12-31"


def test_etiqueta_igual_sigue_curando():
    raiz = _Raiz([_cand("Fecha de inicio", "2026-01-01", 0.0), _cand("Fecha de fin", "2026-12-31", 1.0)])
    hit = structfp.field_pick(raiz, FP_INICIO)
    assert hit and hit["value"] == "2026-01-01"


def test_variacion_menor_de_etiqueta_sigue_curando():
    # «Fecha de inicio:» / «Fecha inicio» / plural: la misma palabra distintiva, o casi
    for et in ("Fecha de inicio:", "Fecha inicio", "Fechas de inicio", "FECHA DE INICIO"):
        raiz = _Raiz([_cand(et, "2026-01-01", 0.0)])
        hit = structfp.field_pick(raiz, FP_INICIO)
        assert hit and hit["value"] == "2026-01-01", et


def test_etiqueta_con_palabra_extra_sigue_curando():
    # una es subconjunto de la otra: no hay palabra que las distinga
    raiz = _Raiz([_cand("Fecha de inicio del contrato", "2026-01-01", 0.0)])
    hit = structfp.field_pick(raiz, FP_INICIO)
    assert hit and hit["value"] == "2026-01-01"


def test_huella_sin_etiqueta_no_cambia():
    fp = {"tag": "span", "cls": ["f"], "txt": "", "path": ["div", "form"], "pos": 0.0}
    raiz = _Raiz([_cand("Lo que sea", "x", 0.0)])
    assert structfp.field_pick(raiz, fp, label_strict=True) == structfp.field_pick(raiz, fp, label_strict=False)


# ---------------------------------------------------------------- Chromium real, por la escalera
_P1 = """<body><table><tr><th>Fecha de inicio</th><td id="ini" class="f">2026-01-01</td></tr>
<tr><th>Fecha de fin</th><td id="fin" class="f">2026-12-31</td></tr></table></body>"""
# la fecha de inicio desaparece (sin su fila): solo queda la vecina
_P2 = """<body><table><tr><th>Fecha de fin</th><td id="z2" class="f">2027-06-30</td></tr></table></body>"""
# otro id, mismas etiquetas: debe seguir curando
_P3 = _P1.replace('id="ini"', 'id="q1"').replace('id="fin"', 'id="q2"').replace("2026-01-01", "2027-01-01")


@pytest.fixture(scope="module")
def pw_page():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        br = p.chromium.launch()
        yield br.new_page()
        br.close()


def _aprende(pg):
    campos = [Field("inicio", selector="#ini"), Field("fin", selector="#fin")]
    pg.set_content(_P1)
    out: dict = {}
    extract_fields(pg, campos, None, heal_fp=True, fp_out=out)
    for f in campos:
        f.fingerprint = out[f.name]
    return campos


def test_escalera_no_entrega_la_fecha_vecina(pw_page):
    campos = _aprende(pw_page)
    pw_page.set_content(_P2)
    v, _s, _p = extract_fields(pw_page, [campos[0]], None, heal_fp=True)
    assert v["inicio"] is None                       # no hay fecha de inicio


def test_escalera_apagado_como_antes(pw_page):
    campos = _aprende(pw_page)
    pw_page.set_content(_P2)
    v, _s, p = extract_fields(pw_page, [campos[0]], None, heal_fp=True, label_strict=False)
    assert v["inicio"] == "2027-06-30" and p["inicio"] == "fingerprint"


def test_relevo_remote_listo_sin_desafio_detectable_es_ok():
    """Documentado en docs/GUIA.md («Cuándo termina»): sin ``until`` y sin desafío que el detector vea, «Listo» = ok."""
    from test_handoff import _Corrida, _Pagina
    pg = _Pagina()
    pg.tipo = "ninguno"                                    # nada detectable desde el principio
    c = _Corrida(pg, timeout_s=20)
    assert c.persona.abrir() == 200
    c.persona.post("/done", {})
    r = c.terminar()
    assert (r.ok, r.how) == (True, "human")


class _Ctx:
    def __init__(self, page):
        self.pages = [page]


class _Browser:
    def __init__(self, page):
        self._p = page

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def context(self, identity="default", **kw):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            yield _Ctx(self._p)
        return cm()


def _explorar(monkeypatch, detect):
    from _fakes import FakePage, ScriptedModel

    from talos import agent as A
    from talos.config import Config
    page = FakePage(eval_value="resultados")
    monkeypatch.setattr("talos.browser.TalosBrowser", lambda cfg: _Browser(page))
    monkeypatch.setattr("talos.captcha.detector.detect", detect)
    model = ScriptedModel([A.AgentDecision(thought="t", action="arrived"), A.ProposedFields()])
    return A.explore("consultar", "https://e.test/", model, config=Config(explore_observation="classic"))


def _detector_roto(page):
    raise RuntimeError("la página no se pudo leer")


def test_captcha_lectura_fallida_queda_anotada(monkeypatch):
    res = _explorar(monkeypatch, _detector_roto)
    assert res.recipe.requires_captcha is False            # no se afirma nada...
    assert res.recipe.meta["explore"]["captcha_no_leido"] is True      # ...pero se dice que no se leyó
    assert {"captcha_no_leido": True} in res.transcript


def test_captcha_lectura_buena_sin_captcha_no_anota_nada(monkeypatch):
    from types import SimpleNamespace
    res = _explorar(monkeypatch, lambda p: SimpleNamespace(present=False, kind="ninguno"))
    assert res.recipe.requires_captcha is False
    assert "captcha_no_leido" not in res.recipe.meta["explore"]
    assert {"captcha_no_leido": True} not in res.transcript


def test_captcha_con_evidencia_sigue_igual(monkeypatch):
    from types import SimpleNamespace
    res = _explorar(monkeypatch, lambda p: SimpleNamespace(present=True, kind="recaptcha"))
    assert res.recipe.requires_captcha is True
    assert "captcha_no_leido" not in res.recipe.meta["explore"]


def test_detect_captcha_sigue_devolviendo_bool(monkeypatch):
    from talos import agent as A
    monkeypatch.setattr("talos.captcha.detector.detect", _detector_roto)
    assert A._detect_captcha(object()) is False


def test_escalera_id_cambiado_sigue_curando(pw_page):
    campos = _aprende(pw_page)
    pw_page.set_content(_P3)
    v, _s, p = extract_fields(pw_page, campos, None, heal_fp=True)
    assert v == {"inicio": "2027-01-01", "fin": "2026-12-31"} and set(p.values()) == {"fingerprint"}
