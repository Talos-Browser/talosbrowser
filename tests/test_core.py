"""Tests unitarios de TalosBrowser.

Estos tests son deterministas y NO usan red ni navegador real: todo lo que
necesitaría un Page de Playwright se sustituye por fakes mínimos y se aísla
``detect`` mediante ``monkeypatch``. Cubren los contratos centrales:

1. ``Config.launch_args`` (flags anti-throttle en modo INVISIBLE) y
   ``Config.playwright_headless`` (sólo True en modo OLD).
2. ``CaptchaInfo.present`` / ``CaptchaInfo.is_text``.
3. Escalada de ``CaptchaEngine``: dos solvers (malo -> bueno) y verificación de
   que tras un rechazo se sube al segundo peldaño.
4. ``locators._key`` (normalización de etiquetas).
5. ``draft.draft_from_inspection`` (genera el nombre de clase y el ``smart_fill``
   del primer input).
"""
from __future__ import annotations

from typing import Optional

import pytest

from talos import locators as L
from talos.captcha import engine as engine_mod
from talos.captcha.detector import CaptchaInfo
from talos.captcha.engine import CaptchaEngine
from talos.config import INVISIBLE_ARGS, Config, Headless
from talos.draft import draft_from_inspection


# --------------------------------------------------------------------------- #
# 1. Config: launch_args y playwright_headless
# --------------------------------------------------------------------------- #
class TestConfig:
    """Contrato de :class:`talos.config.Config`."""

    def test_invisible_incluye_flags_anti_throttle(self) -> None:
        """En modo INVISIBLE deben aparecer TODOS los flags anti-throttling."""
        args = Config(headless=Headless.INVISIBLE).launch_args()
        for flag in INVISIBLE_ARGS:
            if flag.startswith("--disable-features="):
                continue          # va fusionado con el de Playwright (se comprueba abajo)
            assert flag in args, f"falta el flag anti-throttle: {flag}"
        # Señales concretas que matan el throttling de ventana oculta en Windows.
        assert "--disable-background-timer-throttling" in args
        assert "--disable-backgrounding-occluded-windows" in args
        assert "--disable-renderer-backgrounding" in args
        # con la fusión (por defecto) va dentro del único --disable-features, junto a la lista de Playwright
        assert any(x.startswith("--disable-features=") and x.endswith(",CalculateNativeWinOcclusion") for x in args)
        assert "--disable-features=CalculateNativeWinOcclusion" in Config(headless=Headless.INVISIBLE, merge_disable_features=False).launch_args()

    def test_invisible_anexa_extra_args(self) -> None:
        """``extra_args`` se concatena al final, sin perder los flags base."""
        cfg = Config(headless=Headless.INVISIBLE, extra_args=["--mute-audio"])
        args = cfg.launch_args()
        assert args[-1] == "--mute-audio"
        assert "--window-position=-32000,-32000" in args

    def test_modo_new_no_trae_flags_invisible(self) -> None:
        """El modo NEW usa ``--headless=new`` y NO los flags de ventana oculta."""
        args = Config(headless=Headless.NEW).launch_args()
        assert "--headless=new" in args
        assert "--window-position=-32000,-32000" not in args

    @pytest.mark.parametrize(
        "modo, esperado",
        [
            (Headless.OLD, True),
            (Headless.INVISIBLE, False),
            (Headless.NEW, False),
            (Headless.VISIBLE, False),
        ],
    )
    def test_playwright_headless_solo_en_old(
        self, modo: Headless, esperado: bool
    ) -> None:
        """``playwright_headless`` es True únicamente en modo OLD."""
        assert Config(headless=modo).playwright_headless is esperado


# --------------------------------------------------------------------------- #
# 2. CaptchaInfo: present / is_text
# --------------------------------------------------------------------------- #
class TestCaptchaInfo:
    """Propiedades derivadas de :class:`talos.captcha.detector.CaptchaInfo`."""

    def test_ninguno_no_present_ni_text(self) -> None:
        info = CaptchaInfo(kind="ninguno")
        assert info.present is False
        assert info.is_text is False

    def test_texto_present_y_is_text(self) -> None:
        info = CaptchaInfo(kind="texto", has_input=True, has_submit=True)
        assert info.present is True
        assert info.is_text is True

    def test_recaptcha_present_pero_no_text(self) -> None:
        """Un reCAPTCHA está presente pero no es de texto (se enruta aparte)."""
        info = CaptchaInfo(kind="recaptcha")
        assert info.present is True
        assert info.is_text is False


# --------------------------------------------------------------------------- #
# Fakes para la escalada del CaptchaEngine
# --------------------------------------------------------------------------- #
class _FakeLocator:
    """Locator mínimo: sólo necesita ``screenshot()`` para el engine."""

    def screenshot(self) -> bytes:
        return b"img-bytes"


class FakePage:
    """Page mínima y determinista que implementa sólo lo que toca el engine.

    Registra las llamadas relevantes en ``self.calls`` para poder verificarlas.
    No habla con red ni con un navegador real.
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fills: list[tuple[str, str]] = []
        self.clicks: list[str] = []
        self.reloads = 0

    def locator(self, selector: str) -> _FakeLocator:
        self.calls.append(f"locator:{selector}")
        return _FakeLocator()

    def fill(self, selector: str, value: str) -> None:
        self.fills.append((selector, value))

    def click(self, selector: str) -> None:
        self.clicks.append(selector)

    def wait_for_load_state(self, state: str = "load") -> None:
        self.calls.append(f"wait:{state}")

    def reload(self) -> None:
        self.reloads += 1

    def evaluate(self, js: str, *args):
        # Estado del formulario (sin el captcha) estable entre recargas: la consulta sobrevive → se puede reintentar.
        return []


class _FakeSolver:
    """Solver determinista: siempre devuelve la misma respuesta fija."""

    def __init__(self, name: str, answer: Optional[str]) -> None:
        self.name = name
        self._answer = answer
        self.solve_calls = 0

    def handles(self, kind: str) -> bool:
        return kind == "texto"

    def solve(self, image: bytes, kind: str) -> Optional[str]:
        self.solve_calls += 1
        return self._answer


class TestCaptchaEngineEscalada:
    """La 'escalera': si el primer solver es rechazado, sube al segundo."""

    def test_escala_al_segundo_solver_tras_rechazo(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Solver malo (respuesta rechazada) -> escala al solver bueno -> OK."""
        # detect() siempre reporta un captcha de texto con input y submit, hasta
        # que ``success`` lo dé por bueno (el engine corta antes de re-detectar).
        info = CaptchaInfo(kind="texto", has_input=True, has_submit=True)
        monkeypatch.setattr(engine_mod, "detect", lambda page: info)

        bad = _FakeSolver("malo", "WRONG")
        good = _FakeSolver("bueno", "RIGHT")
        engine = CaptchaEngine([bad, good], max_attempts=4)

        page = FakePage()
        # ``success`` sólo acepta la respuesta del segundo solver.
        result = engine.maybe_solve(
            page, success=lambda _p: page.fills[-1][1] == "RIGHT"
        )

        assert result["solved"] is True
        assert result["solver"] == "bueno"
        assert result["answer"] == "RIGHT"
        # Dos intentos: el primero (malo) y el segundo (bueno).
        assert result["attempts"] == 2
        # Cada solver se usó exactamente una vez (escalada de un peldaño/intento).
        assert bad.solve_calls == 1
        assert good.solve_calls == 1
        # Tras el rechazo del primero, refrescó el captcha una vez.
        assert page.reloads == 1
        # Llenó el input y pulsó submit en ambos intentos.
        assert page.fills == [
            ('[data-talos="input"]', "WRONG"),
            ('[data-talos="input"]', "RIGHT"),
        ]
        assert page.clicks == ['[data-talos="submit"]', '[data-talos="submit"]']

    def test_sin_captcha_resuelve_sin_solvers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Si no hay captcha, devuelve solved sin tocar ningún solver."""
        monkeypatch.setattr(
            engine_mod, "detect", lambda page: CaptchaInfo(kind="ninguno")
        )
        engine = CaptchaEngine([_FakeSolver("x", "y")])
        result = engine.maybe_solve(FakePage())
        assert result == {"solved": True, "reason": "sin_captcha", "attempts": 0}

    def test_captcha_no_texto_requiere_servicio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Un reCAPTCHA (no texto) no se resuelve por la escalera de OCR/visión."""
        monkeypatch.setattr(
            engine_mod, "detect", lambda page: CaptchaInfo(kind="recaptcha")
        )
        engine = CaptchaEngine([_FakeSolver("x", "y")])
        result = engine.maybe_solve(FakePage())
        assert result["solved"] is False
        assert result["reason"] == "requiere_servicio:recaptcha"


# --------------------------------------------------------------------------- #
# 4. locators._key: normalización
# --------------------------------------------------------------------------- #
class TestLocatorsKey:
    """``locators._key`` deja sólo ``[a-z0-9]`` en minúsculas."""

    @pytest.mark.parametrize(
        "entrada, esperado",
        [
            ("Número de documento", "numerodedocumento"),
            ("CÓDIGO-Seguridad_2", "codigoseguridad2"),
            ("  Espacios  ", "espacios"),
            ("ABC123", "abc123"),
            ("!!!", ""),
        ],
    )
    def test_key_normaliza(self, entrada: str, esperado: str) -> None:
        assert L._key(entrada) == esperado


# --------------------------------------------------------------------------- #
# 5. draft.draft_from_inspection: clase + smart_fill del primer input
# --------------------------------------------------------------------------- #
class TestDraftFromInspection:
    """El borrador es determinista y refleja la inspección recibida."""

    def _inspection(self) -> dict:
        return {
            "title": "Consulta de Antecedentes",
            "forms": [
                {
                    "inputs": [
                        {"tag": "input", "type": "hidden", "name": "csrf"},
                        {
                            "tag": "input",
                            "type": "text",
                            "label": "Número de documento",
                        },
                        {"tag": "input", "type": "text", "label": "Tipo"},
                    ],
                    "buttons": [{"text": "Consultar"}],
                }
            ],
            "captcha": {"present": True, "kind": "texto"},
        }

    def test_genera_clase_y_primer_smart_fill(self) -> None:
        code = draft_from_inspection(
            "https://ejemplo.example/consulta", "mi fuente", self._inspection()
        )
        # Nombre de clase derivado del name ("mi fuente" -> "MiFuente").
        assert "class MiFuente(Source):" in code
        # smart_fill del PRIMER input de texto (saltando el hidden).
        assert 'L.smart_fill(page, "Número de documento", query)' in code
        # name/start_url/identity poblados.
        assert 'name = "mi fuente"' in code
        assert 'start_url = "https://ejemplo.example/consulta"' in code
        # El segundo input se sugiere comentado, no activo.
        assert '# L.smart_fill(page, "Tipo", "...")' in code

    def test_sin_inputs_deja_todo_a_mano(self) -> None:
        """Sin inputs de texto, el borrador deja un TODO en vez de smart_fill."""
        info = {"title": "x", "forms": [], "captcha": {}}
        code = draft_from_inspection("http://x", "fuente", info)
        assert "no se detectaron inputs de texto" in code
        assert "L.smart_fill(page" not in code
