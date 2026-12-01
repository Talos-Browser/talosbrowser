"""Tests de LATENCIA / nº de llamadas y de GARANTÍA RN-02 del solver reCAPTCHA. CERO red, CERO navegador.

Se sustituye la Page de Playwright por fakes deterministas y el modelo por un stub que CUENTA las
llamadas y duerme un poco (para simular latencia). Se verifica que el camino Set-of-Mark:
  * ESTÁTICO 4x4: hace un nº PEQUEÑO y ACOTADO de llamadas (≤ vote_k, ≪ 16 del per-tile viejo).
  * DINÁMICO 3x3: hace ≤ 1 llamada por pasada y ≤ max_passes en total.
  * respeta el token_budget_s (suma de latencias simuladas << presupuesto).
  * NUNCA propaga una excepción: si el modelo revienta, ``solve`` devuelve ``{"ok": False}`` (RN-02).
"""
from __future__ import annotations

import io
import time

import pytest

from talos.captcha.recaptcha import RecaptchaV2Solver

pytest.importorskip("PIL")      # mark_grid/compose dibujan con PIL (extra [captcha]); sin él no hay nada que medir


# --------------------------------------------------------------------------- #
# PNG sólido (para que mark_grid/compose corran PIL de verdad sobre las screenshots fake)
# --------------------------------------------------------------------------- #
def _solid_png(w: int, h: int) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (150, 150, 150)).save(buf, format="PNG")
    return buf.getvalue()


_GRID_PNG = _solid_png(400, 400)
_REF_PNG = _solid_png(80, 60)


# --------------------------------------------------------------------------- #
# Modelo stub: cuenta llamadas, duerme, y devuelve un guion de respuestas JSON
# --------------------------------------------------------------------------- #
class StubModel:
    def __init__(self, responses, sleep_s: float = 0.02, raise_on_grid: bool = False):
        # responses: lista de textos a devolver (se repite el último si se agota).
        self._responses = list(responses)
        self._i = 0
        self.sleep_s = sleep_s
        self.grid_calls = 0
        self.tile_calls = 0
        self.reasonings: list = []
        self.raise_on_grid = raise_on_grid

    def classify_grid(self, image, word, rows, cols, dynamic, *,
                      temperature=0.35, reasoning_effort="low", max_tokens=512):
        self.grid_calls += 1
        self.reasonings.append(reasoning_effort)
        if self.raise_on_grid:
            raise RuntimeError("boom: endpoint no disponible")
        time.sleep(self.sleep_s)
        if self._i < len(self._responses):
            r = self._responses[self._i]
            self._i += 1
            return r
        return self._responses[-1] if self._responses else "[]"

    def ask_image(self, image, prompt, *, max_tokens=64):   # camino per-tile (no debería usarse aquí)
        self.tile_calls += 1
        time.sleep(self.sleep_s)
        return "no"


# --------------------------------------------------------------------------- #
# Fakes de Playwright (mínimos): frame_locator / locator / tile / mouse / page
# --------------------------------------------------------------------------- #
class _FakeTile:
    def screenshot(self, timeout=None):
        return _solid_png(90, 90)

    def click(self, timeout=None):
        pass

    def bounding_box(self):
        return {"x": 10.0, "y": 10.0, "width": 90.0, "height": 90.0}


class _FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    def count(self):
        return self.page.count_for(self.selector)

    def nth(self, i):
        return _FakeTile()

    def inner_text(self, timeout=None):
        return self.page.instructions

    def screenshot(self, timeout=None):
        if self.selector.startswith(".rc-imageselect-desc"):
            return _REF_PNG
        return _GRID_PNG

    def bounding_box(self):
        return {"x": 10.0, "y": 10.0, "width": 30.0, "height": 30.0}

    def click(self, timeout=None):
        if self.selector == "#recaptcha-verify-button":
            self.page.verified = True
        elif self.selector == "#recaptcha-reload-button":
            self.page.reloads += 1


class _FakeFrameLocator:
    def __init__(self, page):
        self.page = page

    def locator(self, selector):
        return _FakeLocator(self.page, selector)


class _FakeMouse:
    def __init__(self):
        self.moves = 0

    def move(self, x, y, steps=1):
        self.moves += 1


class _FakeElement:
    def __init__(self, page):
        self.page = page

    def evaluate(self, script):
        return "TOKEN" if self.page.verified else ""


class FakePage:
    """Page determinista que reproduce el DOM de reCAPTCHA que toca ``solve``.

    ``kind`` = 'static' (16 tiles, 4x4) | 'dynamic' (9 tiles, 3x3). El token aparece SOLO tras pulsar
    verify (``verified``), para que el flujo recorra grilla → clasificar → click → verify → éxito.
    """

    def __init__(self, kind: str):
        self.kind = kind
        self.tiles = 16 if kind == "static" else 9
        self.instructions = ("Selecciona todas las imágenes con coches" if kind == "static"
                             else "Haz clic en Verificar cuando no quede ninguna")
        self.verified = False
        self.reloads = 0
        self.waits_ms = 0
        self.mouse = _FakeMouse()

    def frame_locator(self, sel):
        return _FakeFrameLocator(self)

    def query_selector(self, sel):
        return _FakeElement(self)

    def wait_for_timeout(self, ms):
        self.waits_ms += ms

    def count_for(self, selector: str) -> int:
        if selector == ".rc-imageselect-instructions":
            return 1
        if selector == ".rc-imageselect-tile":
            return self.tiles
        if selector == ".rc-imageselect-table-44":
            return 1 if self.tiles == 16 else 0
        if selector == ".rc-imageselect-table-33":
            return 1 if self.tiles == 9 else 0
        if selector.startswith(".rc-imageselect-desc"):
            return 1 if self.kind == "dynamic" else 0
        if selector in ("#recaptcha-anchor", "#recaptcha-verify-button", "#recaptcha-reload-button"):
            return 1
        return 0


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #
class TestLatenciaEstatico:
    def test_som_estatico_pocas_llamadas_y_resuelve(self) -> None:
        # El modelo marca las celdas 1..4 en cada muestra del voto; verify → token → éxito.
        model = StubModel(['{"celdas":[1,2,3,4]}'])
        solver = RecaptchaV2Solver(model, max_rounds=3, vote_k=3, token_budget_s=90)
        t0 = time.monotonic()
        res = solver.solve(FakePage("static"))
        wall = time.monotonic() - t0
        assert res["ok"] is True
        assert res["reason"] == "solved"
        # SoM: nº de llamadas ACOTADO por el voto y MUY por debajo del per-tile viejo (16).
        assert model.grid_calls <= solver.vote_k
        assert model.grid_calls < 16
        assert model.tile_calls == 0          # no cayó al fallback per-tile
        # Latencia simulada holgadamente dentro del presupuesto de TTL.
        assert wall < solver.token_budget_s
        # Estático usa reasoning 'none' (medido: 'low' agota max_tokens antes del JSON en
        # qwen3p7-plus → parse degradado a "todos los enteros", precision 0.21 vs 0.67).
        assert all(r == "none" for r in model.reasonings)

    def test_som_estatico_una_llamada_cuando_k1(self) -> None:
        # Demuestra la reducción 16 → 1 llamada (vote_k=1).
        model = StubModel(['{"celdas":[1,2]}'])
        solver = RecaptchaV2Solver(model, max_rounds=2, vote_k=1)
        res = solver.solve(FakePage("static"))
        assert res["ok"] is True
        assert model.grid_calls == 1


class TestLatenciaDinamico:
    def test_som_dinamico_una_llamada_por_pasada(self) -> None:
        # Pasada 1: marca la celda 1; pasada 2: vacío → termina. 2 pasadas = 2 llamadas.
        model = StubModel(['{"celdas":[1]}', '{"celdas":[]}'])
        solver = RecaptchaV2Solver(model, max_rounds=2, max_passes=8, token_budget_s=90)
        res = solver.solve(FakePage("dynamic"))
        assert res["ok"] is True
        assert res.get("dynamic") is True
        assert model.grid_calls <= solver.max_passes
        assert model.grid_calls == 2          # 1 pasada con acierto + 1 pasada vacía
        assert model.tile_calls == 0
        # Dinámico NO razona ('none') para no gastar el TTL por pasada.
        assert all(r == "none" for r in model.reasonings)


class TestRN02NoPropaga:
    def test_modelo_revienta_devuelve_ok_false_sin_lanzar(self) -> None:
        # classify_grid lanza SIEMPRE → picked=0 → reload → agota rondas → ok False (jamás excepción).
        model = StubModel(['{"celdas":[1]}'], raise_on_grid=True)
        solver = RecaptchaV2Solver(model, max_rounds=2, vote_k=3)
        res = solver.solve(FakePage("static"))
        assert res["ok"] is False            # RN-02: nunca un CUMPLE ante fallo
        assert isinstance(res.get("rounds"), int)

    def test_checkbox_passa_sin_reto(self) -> None:
        # Si el token llega tras el checkbox (reputación), ni se toca el modelo.
        model = StubModel(['{"celdas":[1]}'])
        solver = RecaptchaV2Solver(model)
        page = FakePage("static")
        page.verified = True                 # token disponible desde el primer sondeo
        res = solver.solve(page)
        assert res["ok"] is True
        assert res["reason"] == "checkbox_passed"
        assert model.grid_calls == 0
