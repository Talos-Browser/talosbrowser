"""Fakes mínimos para tests unitarios de la Fase 0 (sin navegador real).

Imitan lo justo de la API de Playwright que usan recipe/journal/ladder/runner. Los flujos que necesitan un
DOM anidado de verdad (grupos, aprendizaje de selector) se prueban EN VIVO, no aquí."""
from __future__ import annotations

from typing import Any


class FakeLocator:
    def __init__(self, page: "FakePage", selector: str, elements: list[dict]):
        self.page = page
        self.selector = selector
        self._els = list(elements)

    def count(self) -> int:
        return len(self._els)

    @property
    def first(self) -> "FakeLocator":
        return FakeLocator(self.page, self.selector, self._els[:1])

    def nth(self, i: int) -> "FakeLocator":
        return FakeLocator(self.page, self.selector, [self._els[i]] if 0 <= i < len(self._els) else [])

    def all(self) -> list["FakeLocator"]:
        return [FakeLocator(self.page, self.selector, [e]) for e in self._els]

    def is_visible(self) -> bool:
        return bool(self._els) and self._els[0].get("visible", True)

    def fill(self, value: str) -> None:
        self.page.actions.append(("fill", self.selector, value))
        if self._els:
            self._els[0]["value"] = value

    def click(self) -> None:
        self.page.actions.append(("click", self.selector))

    def select_option(self, value: str) -> None:
        self.page.actions.append(("select", self.selector, value))
        if self._els:
            self._els[0]["value"] = value

    def set_input_files(self, files) -> None:
        self.page.actions.append(("upload", self.selector, files))
        if self._els:
            self._els[0]["files"] = files if isinstance(files, list) else [files]

    def press(self, key: str) -> None:
        self.page.actions.append(("press", self.selector, key))

    def set_checked(self, checked: bool) -> None:
        self.page.actions.append(("check", self.selector, bool(checked)))
        if self._els:
            self._els[0]["checked"] = bool(checked)

    def press_sequentially(self, text: str, delay=None) -> None:
        self.page.actions.append(("type", self.selector, text))
        if self._els:
            self._els[0]["value"] = (self._els[0].get("value", "") or "") + text

    def input_value(self) -> str:
        return self._els[0].get("value", "") if self._els else ""

    def is_checked(self) -> bool:
        return bool(self._els[0].get("checked", False)) if self._els else False

    def inner_text(self) -> str:
        return self._els[0].get("text", "") if self._els else ""

    def all_inner_texts(self) -> list[str]:
        return [e.get("text", "") for e in self._els]

    def get_attribute(self, name: str) -> Any:
        return self._els[0].get("attrs", {}).get(name) if self._els else None

    def evaluate(self, js: str) -> Any:
        if not self._els:
            return None
        el = self._els[0]
        if "selectedOptions" in js:            # _select_echo_ok pide la etiqueta de la opción elegida
            return el.get("selected_label", "")
        return el.get("eval")


class FakeKeyboard:
    def __init__(self, page: "FakePage"):
        self.page = page

    def insert_text(self, text: str) -> None:
        self.page.actions.append(("insert_text", text))


class FakePage:
    def __init__(self, dom: dict | None = None, url: str = "https://example.com", eval_value: Any = None):
        self.dom = dom or {}          # {selector: [element-dict, ...]}
        self.url = url
        self.actions: list[tuple] = []
        self.eval_value = eval_value  # lo que devuelve page.evaluate(...) (markdown o tablas)
        self.keyboard = FakeKeyboard(self)

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector, self.dom.get(selector, []))

    def get_by_text(self, text: str, exact: bool = True) -> FakeLocator:
        matches = [e for els in self.dom.values() for e in els
                   if (e.get("text", "") == text if exact else text in e.get("text", ""))]
        return FakeLocator(self, f":text({text})", matches)

    def goto(self, url: str) -> None:
        self.url = url
        self.actions.append(("goto", url))

    def wait_for_load_state(self, state: str = "load") -> None:
        self.actions.append(("wait_load", state))

    def wait_for_timeout(self, ms: int) -> None:
        self.actions.append(("wait_ms", ms))

    def wait_for_selector(self, selector: str) -> None:
        self.actions.append(("wait_sel", selector))

    def evaluate(self, js: str, *args) -> Any:
        return self.eval_value

    def screenshot(self, **kw) -> bytes:
        return b"PNG"

    def content(self) -> str:
        return "<html></html>"


class FakeModel:
    """ExtractionModel falso: ``extract`` devuelve una instancia del schema con ``values`` preseteados."""

    def __init__(self, values: dict | None = None):
        self.values = values or {}

    def extract(self, content: str, schema, instruction: str | None = None):
        return schema(**{k: v for k, v in self.values.items() if k in schema.model_fields})


class ScriptedModel:
    """ExtractionModel que devuelve instancias PRE-CONSTRUIDAS en orden (una por ``extract``).

    Ignora el schema (el test encola el tipo correcto); si se agota la cola, repite la última. Registra cada
    llamada en ``self.calls`` para poder afirmar QUÉ se le preguntó. Sirve para guionizar el lazo del agente
    (una secuencia de AgentDecision) sin red ni navegador."""

    def __init__(self, outputs: list | None = None):
        self.outputs = list(outputs or [])
        self.calls: list[dict] = []
        self._i = 0

    def extract(self, content: str, schema, instruction: str | None = None):
        self.calls.append({"schema": getattr(schema, "__name__", str(schema)),
                           "content": content, "instruction": instruction})
        if self._i < len(self.outputs):
            out = self.outputs[self._i]
            self._i += 1
        elif self.outputs:
            out = self.outputs[-1]
        else:
            out = schema()
        if isinstance(out, BaseException):          # encolar una Exception simula un fallo del modelo (429/JSON)
            raise out
        return out


class FakeCaptcha:
    """Motor de captcha falso. ``calls`` registra el modo de cada llamada (``submit``): el runner debe pedir
    ``submit=False`` cuando un paso de la receta es quien envía."""

    def __init__(self, result: dict | None = None):
        self.result = result or {"solved": True, "reason": "sin_captcha", "attempts": 0}
        self.calls: list[dict] = []

    def maybe_solve(self, page, success_check=None, *, submit: bool = True, refill=None) -> dict:
        self.calls.append({"submit": submit, "refill": refill is not None})
        return dict(self.result)


class FakeTalos:
    """Talos falso para tests unitarios del runner."""

    def __init__(self, model=None, captcha: FakeCaptcha | None = None, recaptcha_solver=None):
        self.model = model
        self.extract_model = model          # enrutamiento por tarea (en los fakes, el mismo modelo)
        self.captcha_model = model
        self.ocr = None                     # seam de OCR (peldaño PDF)
        self.captcha = captcha or FakeCaptcha()
        self.recaptcha_solver = recaptcha_solver
