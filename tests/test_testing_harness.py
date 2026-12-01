"""Tests del harness de escritura (:mod:`talos.testing`): WriteGuard (fake routes, sin navegador) y
MockPortal (server local real vía urllib, sin navegador)."""
import urllib.parse
import urllib.request

from talos.testing import MockPortal, Stub, WriteGuard


# --- WriteGuard: fakes mínimos de Route/Request de Playwright ---------------------------------------
class _FakeRequest:
    def __init__(self, method, url, post_data=None):
        self.method = method
        self.url = url
        self.post_data = post_data


class _FakeRoute:
    def __init__(self, request):
        self.request = request
        self.action = None
        self.fulfilled = None

    def continue_(self):
        self.action = "continue"

    def fallback(self):                 # sin más rutas, fallback() deja pasar como continue_()
        self.action = "continue"

    def abort(self):
        self.action = "abort"

    def fulfill(self, **kw):
        self.action = "fulfill"
        self.fulfilled = kw


def test_writeguard_get_passes_and_is_not_logged():
    g = WriteGuard()
    r = _FakeRoute(_FakeRequest("GET", "http://x/form"))
    g._handle(r)
    assert r.action == "continue"
    assert g.count("POST") == 0 and g.ledger == []      # lecturas no ensucian el ledger


def test_writeguard_unmatched_post_is_aborted_and_logged():
    g = WriteGuard()
    r = _FakeRoute(_FakeRequest("POST", "http://x/enviar", "cedula=123"))
    g._handle(r)
    assert r.action == "abort"                          # fail-closed: la escritura no prevista NO sale
    assert g.count("POST") == 1
    assert g.ledger[0]["post_data"] == "cedula=123"
    assert g.ledger[0]["resolution"] == "aborted"
    assert g.escaped() == []                            # nada escapó al server


def test_writeguard_stub_fulfills_and_transitions_state():
    g = WriteGuard(stubs=[Stub(url="**/enviar*", body="<div id='radicado'>RAD-1</div>", set_state="radicado")])
    r = _FakeRoute(_FakeRequest("POST", "http://x/enviar?a=1", "cedula=123"))
    g._handle(r)
    assert r.action == "fulfill"
    assert "radicado" in r.fulfilled["body"]
    assert g.state == "radicado"                        # scenario avanzó
    assert g.count("POST") == 1 and g.ledger[0]["resolution"] == "fulfilled"


def test_writeguard_scenario_require_state_gates_the_stub():
    g = WriteGuard(stubs=[Stub(url="**", require_state="radicado", body="ok")])
    r1 = _FakeRoute(_FakeRequest("POST", "http://x/e"))
    g._handle(r1)
    assert r1.action == "abort"                         # estado inicial None != 'radicado' → sin stub → abort
    g.state = "radicado"
    r2 = _FakeRoute(_FakeRequest("POST", "http://x/e"))
    g._handle(r2)
    assert r2.action == "fulfill"                       # ahora el stub aplica


def test_writeguard_continue_mode_marks_escaped():
    g = WriteGuard(on_unmatched_write="continue")       # modo PELIGROSO (opt-in)
    r = _FakeRoute(_FakeRequest("POST", "http://x/e"))
    g._handle(r)
    assert r.action == "continue"
    assert len(g.escaped()) == 1 and g.escaped()[0]["resolution"] == "passed"


def test_writeguard_put_delete_also_intercepted():
    g = WriteGuard()
    for m in ("PUT", "PATCH", "DELETE"):
        g._handle(_FakeRoute(_FakeRequest(m, "http://x/r")))
    assert g.count("PUT") == 1 and g.count("DELETE") == 1 and len(g.ledger) == 3


# --- MockPortal: server local real, vía urllib (sin navegador) -------------------------------------
def _get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=5) as resp:
        return resp.read().decode("utf-8")


def _post(url: str, data: dict) -> str:
    body = urllib.parse.urlencode(data).encode()
    with urllib.request.urlopen(url, data=body, timeout=5) as resp:
        return resp.read().decode("utf-8")


def test_mockportal_serves_the_form():
    with MockPortal() as p:
        html = _get(p.base_url + "/")
        assert 'id="cedula"' in html and 'id="enviar"' in html and 'name="tipo"' in html
        assert 'type="checkbox"' in html and p.post_count == 0


def test_mockportal_valid_post_records_and_confirms():
    with MockPortal() as p:
        html = _post(p.base_url + "/enviar", {"cedula": "1234567", "tipo": "natural", "acepto": "si"})
        assert 'id="radicado"' in html and "RAD-00001" in html
        assert p.post_count == 1 and p.received[0]["cedula"] == "1234567"


def test_mockportal_invalid_post_shows_error_signals_and_no_record():
    with MockPortal() as p:
        html = _post(p.base_url + "/enviar", {"cedula": "abc", "tipo": "natural", "acepto": "si"})
        assert 'role="alert"' in html and 'aria-invalid="true"' in html and 'invalid-feedback' in html
        assert 'id="radicado"' not in html
        assert p.post_count == 0                        # inválido NO se registra


def test_mockportal_missing_checkbox_is_invalid():
    with MockPortal() as p:
        # sin 'acepto' (checkbox no marcado no se envía) → inválido
        html = _post(p.base_url + "/enviar", {"cedula": "1234567", "tipo": "natural"})
        assert 'role="alert"' in html and p.post_count == 0


def test_mockportal_entry_witness_after_filing():
    with MockPortal(entry_witness=True) as p:
        _post(p.base_url + "/enviar", {"cedula": "1234567", "tipo": "natural", "acepto": "si"})
        assert 'id="radicado"' in _get(p.base_url + "/?cedula=1234567")   # testigo en la entrada
        assert 'id="radicado"' not in _get(p.base_url + "/?cedula=999999")  # otra cédula, sin testigo


def test_mockportal_entry_witness_can_be_disabled():
    with MockPortal(entry_witness=False) as p:
        _post(p.base_url + "/enviar", {"cedula": "1234567", "tipo": "natural", "acepto": "si"})
        assert 'id="radicado"' not in _get(p.base_url + "/?cedula=1234567")  # portal SIN testigo de entrada
