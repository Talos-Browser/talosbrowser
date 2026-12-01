"""``capture_all`` no mezcla el ``sessionStorage`` de varias pestañas del mismo origen. Es de cada
pestaña: en una SPA que guarda el token solo ahí, cada pestaña puede tener la sesión de OTRA cuenta, y antes ganaba en
silencio la última pestaña. Una clave con valores distintos no se captura; lo que no se contradice, sí. Con dobles,
sin red ni navegador; valores sintéticos."""
import logging

from talos import webstorage as W
from talos.cookiesession import TalosSession

A = "http://127.0.0.1:8123"
TOKEN_1 = "TOKEN-SINTETICO-DE-LA-CUENTA-UNO"
TOKEN_2 = "TOKEN-SINTETICO-DE-LA-CUENTA-DOS"


class _Pagina:
    def __init__(self, url, session):
        self.url, self.ss = url, dict(session)

    def evaluate(self, js, arg=None):
        if arg is None:
            return [W.origin_of(self.url), dict(self.ss)]
        area, cambios = arg                               # el compare-and-set de W._JS_CAS (solo sessionStorage)
        assert area == "sessionStorage"
        r = []
        for k, previo, nuevo in cambios:
            actual = self.ss.get(k)
            if actual == nuevo:
                r.append(0)
            elif actual != previo:
                r.append(-1)
            else:
                self.ss[k] = nuevo
                r.append(1)
        return r


class _Ctx:
    def __init__(self):
        self.pages = []

    def cookies(self):
        return []

    def storage_state(self):
        return {"cookies": [], "origins": []}

    def abrir(self, url, **session):
        self.pages.append(_Pagina(url, session))


def test_clave_distinta_en_dos_pestanas_no_se_captura(caplog):
    ctx = _Ctx()
    ctx.abrir(A + "/app", token=TOKEN_1, idioma="es")
    ctx.abrir(A + "/otra", token=TOKEN_2, idioma="es", tema="oscuro")
    with caplog.at_level(logging.WARNING, logger="talos.webstorage"):
        ss = W.capture_from_context(ctx)[A]["sessionStorage"]
    assert "token" not in ss                                  # antes: TOKEN_2 (la última pestaña)
    assert ss == {"idioma": "es", "tema": "oscuro"}           # lo que no se contradice se junta, como antes
    assert "talos_sessionstorage_ambiguous keys=1 tabs=2" in caplog.text
    assert TOKEN_1 not in caplog.text and TOKEN_2 not in caplog.text


def test_pestanas_iguales_o_vacias_se_capturan_como_siempre():
    """Caso bueno: una pestaña abierta con window.open copia el sessionStorage (mismo valor), y una pestaña sin nada
    no cuenta."""
    ctx = _Ctx()
    ctx.abrir(A + "/app", token=TOKEN_1)
    ctx.abrir(A + "/popup", token=TOKEN_1)
    ctx.abrir(A + "/vacia")
    assert W.capture_from_context(ctx) == {A: {"sessionStorage": {"token": TOKEN_1}}}


def test_la_regla_no_manda_el_token_de_otra_pestana():
    """Con la sesión: tras una captura con una sola pestaña, se abre otra con otra cuenta y se vuelve a capturar. La
    cabecera no sale con el token de ninguna de las dos (ni queda el de la captura vieja)."""
    ctx = _Ctx()
    ctx.abrir(A + "/app", token=TOKEN_1)
    s = TalosSession.from_context(ctx, web_storage=True)
    s.bind_storage_header(A, "token", area="sessionStorage")
    assert s.storage_headers(A + "/api") == {"Authorization": "Bearer " + TOKEN_1}
    ctx.abrir(A + "/app", token=TOKEN_2)
    s.capture_storage(ctx)
    assert s.storage_headers(A + "/api") == {}
    assert s.get_storage(A, "token", area="sessionStorage") is None


def test_renovado_vuelve_a_todas_las_pestanas_que_tenian_el_anterior():
    """Caso bueno con renovación: dos pestañas con el mismo token (una copiada con window.open) y una tercera con
    otra cuenta. Lo renovado por HTTP va a las dos primeras (antes solo a la primera: la recaptura se quedaba con el
    token viejo de la otra); la de la otra cuenta queda intacta."""
    ctx = _Ctx()
    ctx.abrir(A + "/app", token=TOKEN_1)
    ctx.abrir(A + "/popup", token=TOKEN_1)
    s = TalosSession.from_context(ctx, web_storage=True)
    s.bind_storage_header(A, "token", area="sessionStorage")
    s.set_storage(A, "token", "RENOVADO-POR-HTTP", area="sessionStorage")
    ctx.abrir(A + "/otra-cuenta", token=TOKEN_2)
    assert s.storage_to_context(ctx) == {"updated": 1, "unchanged": 0, "conflict": 0, "skipped": 0}
    assert [p.ss["token"] for p in ctx.pages] == ["RENOVADO-POR-HTTP", "RENOVADO-POR-HTTP", TOKEN_2]
    ctx.pages.pop()                                      # se cierra la de la otra cuenta
    s.capture_storage(ctx)
    assert s.storage_headers(A + "/api") == {"Authorization": "Bearer RENOVADO-POR-HTTP"}
