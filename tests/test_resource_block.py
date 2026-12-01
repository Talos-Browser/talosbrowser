"""Bloqueo de recursos (velocidad L3): no descargar imágenes/fuentes/media cuando solo se quiere el dato."""
import types

from talos.runner import _make_resource_blocker


class _Route:
    """Route falsa: registra si se abortó o se dejó pasar (fallback)."""

    def __init__(self, resource_type):
        self.request = types.SimpleNamespace(resource_type=resource_type)
        self.calls = []

    def abort(self):
        self.calls.append("abort")

    def fallback(self):
        self.calls.append("fallback")


def _decide(handler, resource_type):
    r = _Route(resource_type)
    handler(r)
    return r.calls[-1] if r.calls else None


def test_bloquea_los_tipos_indicados_y_deja_pasar_el_resto():
    h = _make_resource_blocker(("image", "media", "font"))
    assert _decide(h, "image") == "abort"
    assert _decide(h, "media") == "abort"
    assert _decide(h, "font") == "abort"
    # lo que condiciona el render NO se bloquea → fallback (compone con otras rutas)
    assert _decide(h, "document") == "fallback"
    assert _decide(h, "script") == "fallback"
    assert _decide(h, "stylesheet") == "fallback"
    assert _decide(h, "xhr") == "fallback"
    assert _decide(h, "fetch") == "fallback"


def test_case_insensitive():
    h = _make_resource_blocker(("Image",))
    assert _decide(h, "IMAGE") == "abort"


def test_vacio_deja_pasar_todo():
    h = _make_resource_blocker(())
    assert _decide(h, "image") == "fallback"


def test_ante_error_deja_pasar():
    # una route cuyo .abort() explota no debe colgar: cae a fallback.
    h = _make_resource_blocker(("image",))

    class _Boom(_Route):
        def abort(self):
            raise RuntimeError("boom")

    r = _Boom("image")
    h(r)                                # no debe propagar
    assert r.calls == ["fallback"]
