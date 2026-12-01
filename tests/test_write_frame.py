"""Tests de Step.frame (P6): roundtrip/hash + _frame_root (cadena de FrameLocator) + DATE/PICK/UPLOAD enmarcados."""
from _fakes import FakeLocator, FakePage, FakeTalos

from talos.recipe import Recipe
from talos.runner import RecipeRunner


# --- fakes de iframe: un FrameLocator que resuelve contra su PROPIO DOM (no el del top) -------------
class _FrameLoc:
    """FrameLocator falso: ``locator`` resuelve contra su dom; registra las acciones en ``self.actions`` (como
    FakePage) para poder afirmar que el write ocurrió DENTRO del iframe, no en el documento top."""

    def __init__(self, dom):
        self.dom = dom
        self.actions: list[tuple] = []
        self.keyboard = None

    def locator(self, selector):
        return FakeLocator(self, selector, self.dom.get(selector, []))

    def frame_locator(self, s):
        return self                                   # una capa basta para el test


class _PageWithFrame(FakePage):
    def __init__(self, frame, frame_sel, **kw):
        super().__init__(**kw)
        self._frame, self._frame_sel = frame, frame_sel

    def frame_locator(self, sel):
        return self._frame if sel == self._frame_sel else _FrameLoc({})


def _vals(**k):
    return {"query": "", "start_url": "", **k}


def _el(**ev):
    return {"visible": True, "eval": ev}


_OSEL = '[role="option"], li[role="option"], [role="listbox"] li, .autocomplete-option'


def test_frame_roundtrip_and_hash():
    r = Recipe("w").fill("C", "1", selector="#c", frame="#marco")
    r2 = Recipe.from_json(r.to_json())
    assert r2.steps[0].frame == "#marco"
    r3 = r.copy()
    r3.steps[0].frame = "#otro"
    assert r3.structural_hash() != r.structural_hash()    # frame es ESTRUCTURAL (cambia dónde actúa)


def test_frame_nested_roundtrip():
    r = Recipe("w").fill("C", "1", selector="#c", frame=["#exterior", "#interior"])
    assert Recipe.from_json(r.to_json()).steps[0].frame == ["#exterior", "#interior"]


def test_frame_root_none_is_page():
    page = FakePage()
    assert RecipeRunner._frame_root(page, None) is page


def test_frame_root_builds_chain():
    class _FL:
        def __init__(self, chain):
            self.chain = chain

        def frame_locator(self, s):
            return _FL(self.chain + [s])

    class _P:
        def frame_locator(self, s):
            return _FL([s])

    assert RecipeRunner._frame_root(_P(), "#a").chain == ["#a"]
    assert RecipeRunner._frame_root(_P(), ["#a", "#b"]).chain == ["#a", "#b"]


# --- DATE/PICK/UPLOAD deben actuar DENTRO del iframe cuando el paso declara frame (asimetría corregida) --
def test_date_escribe_dentro_del_iframe():
    # (media) el top tiene un DECOY con el mismo selector; sin el fix _do_date escribiría AHÍ (o fallaría) y la
    # traza/gate —que sí leen dentro del frame— quedarían desalineados → submit en blanco. Con el fix va al frame.
    frame = _FrameLoc({"#f": [_el(tag="input", type="date")]})
    page = _PageWithFrame(frame, "#form", dom={"#f": [_el(tag="input", type="text")]})   # decoy en el top
    r = Recipe("w").date("Fecha", "2026-07-17", selector="#f", frame="#form")
    RecipeRunner(FakeTalos())._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("fill", "#f", "2026-07-17") in frame.actions           # escrito DENTRO del iframe (native)
    assert not any(a[0] in ("fill", "type") for a in page.actions)  # NADA se escribió en el decoy del top


def test_pick_elige_opcion_dentro_del_iframe():
    frame = _FrameLoc({"#p": [_el(tag="input", type="text")],
                       _OSEL: [{"visible": True, "text": "Colombia"}]})
    page = _PageWithFrame(frame, "#form")
    r = Recipe("w").pick("País", "colom", selector="#p", option="Colombia", frame="#form")
    RecipeRunner(FakeTalos())._exec_step(page, r, 0, r.steps[0], _vals(), True)
    assert ("click", _OSEL) in frame.actions                       # la opción se eligió en el listbox del iframe
    assert not any(a[0] == "click" for a in page.actions)


def test_upload_sube_archivo_dentro_del_iframe():
    frame = _FrameLoc({"#file": [_el(tag="input", type="file")]})
    page = _PageWithFrame(frame, "#form")
    r = Recipe("w").upload("Adjunto", "{archivo}", selector="#file", frame="#form")   # absoluta: por parámetro
    RecipeRunner(FakeTalos())._exec_step(page, r, 0, r.steps[0], {**_vals(), "archivo": "/tmp/a.pdf"}, True)
    assert any(a[0] == "upload" and a[1] == "#file" for a in frame.actions)   # set_input_files DENTRO del iframe
    assert not any(a[0] == "upload" for a in page.actions)
