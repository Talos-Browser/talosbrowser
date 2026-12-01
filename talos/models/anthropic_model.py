from __future__ import annotations

import base64
import threading
from typing import Any, Type, TypeVar

from pydantic import BaseModel

from .._usage import record as _anotar_en_corrida
from ..errors import TalosError
from .openai_compat import _schema_text

T = TypeVar("T", bound=BaseModel)

# Beta que habilita el respaldo del lado del servidor ante un rechazo (solo API de Claude, no Bedrock/Vertex/Foundry).
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ModelRefusalError(TalosError, RuntimeError):
    """El modelo se negó a responder (``stop_reason == "refusal"``). Nunca se convierte en un dato (RN-02)."""


class ModelTruncatedError(TalosError, RuntimeError):
    """La respuesta se cortó por ``max_tokens``: un JSON o un texto a medias no se usa (RN-02)."""


def _esquema_para_api(schema) -> dict:
    """JSON-schema que acepta la API de salida estructurada: ``additionalProperties: false`` en todo objeto y sin los
    límites (``minimum``/``maxLength``…). Con el SDK instalado lo hace ``anthropic.transform_schema`` (que mueve los
    límites a la descripción); sin él, una versión mínima propia (los límites se reponen al validar con Pydantic)."""
    try:
        from anthropic import transform_schema
    except ImportError:
        pass
    else:
        return transform_schema(schema)

    def limpiar(nodo):
        if isinstance(nodo, dict):
            out = {k: limpiar(v) for k, v in nodo.items()
                   if k not in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "default")}
            if out.get("type") == "object" or "properties" in out:
                out["additionalProperties"] = False
            return out
        if isinstance(nodo, list):
            return [limpiar(x) for x in nodo]
        return nodo
    return limpiar(schema.model_json_schema())


class AnthropicModel:
    """Modelo intercambiable sobre la API de Claude (SDK oficial ``anthropic``). Mismos roles que
    :class:`talos.models.openai_compat.OpenAICompatModel`: ``extract`` (también el agente ``explore`` y el enrutador
    de recetas), ``ask_text``, ``read_captcha``, ``read_field``, ``ask_image`` y ``classify_grid``.

    - **Razonamiento:** en Opus 5.5 no se puede apagar (``thinking`` disabled o ``budget_tokens`` dan 400), así que
      Talos NUNCA manda ``thinking``; la profundidad se controla con ``effort`` (``output_config``): ``"low"`` por
      defecto, ``"medium"``/``"high"``/``"xhigh"``/``"max"`` la suben, ``None`` no manda nada y decide la API.
    - **Sin ``temperature``/``top_p``/``top_k``** (la API los rechaza con 400) ni prefill del asistente.
    - **Salida estructurada** (``extract``): ``output_config.format`` con el esquema de Pydantic; la respuesta se valida
      con Pydantic. Si la API rechaza el esquema (400 que lo nombra) se reintenta UNA vez pidiendo el JSON en el
      prompt (como ``OpenAICompatModel``) y se recuerda (``_schema_ok``).
    - ``stop_reason`` ``refusal`` o ``max_tokens`` → excepción (:class:`ModelRefusalError`,
      :class:`ModelTruncatedError`): nunca un dato inventado ni a medias.
    - ``fallbacks="default"`` (el defecto; beta ``server-side-fallback-2026-07-01`` de la API de Claude) reintenta
      del lado del servidor con otro modelo si el pedido se rechaza. ``None`` = sin respaldo. Se manda también con
      ``base_url``: con una pasarela que no conozca la beta, ``fallbacks=None`` (la CLI lo pone sola con
      ``TALOS_BASE_URL``).
    - Los errores tipados del SDK (``anthropic.RateLimitError``…) se propagan tal cual.
    """
    _talos_usage_scope = True

    def __init__(self, model: str = "claude-opus-5-5", *, api_key: str | None = None, base_url: str | None = None,
                 effort: str | None = "low", fallbacks: str | None = "default",
                 extract_max_tokens: int = 16000, captcha_max_tokens: int = 1024, min_tokens: int = 1024,
                 client: Any = None):
        self.model = model
        self.effort = effort
        self.fallbacks = fallbacks
        self.extract_max_tokens = extract_max_tokens
        self.captcha_max_tokens = captcha_max_tokens
        # El razonamiento gasta del mismo cupo que la respuesta: un ``max_tokens`` muy chico (64 en ask_text) la
        # dejaría cortada. Todo pedido usa al menos ``min_tokens``.
        self.min_tokens = min_tokens
        self.usage_log: list[dict] = []
        self._usage_lock = threading.Lock()
        self._usage_cap = 5000
        self._schema_ok = True                             # se apaga si la API rechaza el esquema
        if client is None:
            try:
                import anthropic
            except ImportError as exc:
                raise ImportError("Falta el extra de Claude:  pip install 'talosbrowser[anthropic] @ git+https://github.com/talos-browser/talosbrowser'") from exc
            kw = {k: v for k, v in (("api_key", api_key), ("base_url", base_url)) if v}
            client = anthropic.Anthropic(**kw)             # sin clave, el SDK la resuelve del entorno
        self._client = client

    def __repr__(self) -> str:                             # sin la clave
        return f"AnthropicModel(model={self.model!r}, effort={self.effort!r}, fallbacks={self.fallbacks!r})"

    # --- Contabilidad de tokens ----------------------------------------------
    def _record_usage(self, response, purpose: str) -> None:
        """Lee ``response.usage`` y lo acumula, etiquetado. Nunca lanza."""
        try:
            u = getattr(response, "usage", None)
            if u is None:
                return
            def n(nombre):
                v = getattr(u, nombre, 0)
                return v if isinstance(v, int) else 0
            entry = {
                "purpose": purpose,
                "prompt_tokens": n("input_tokens") + n("cache_creation_input_tokens") + n("cache_read_input_tokens"),
                "completion_tokens": n("output_tokens"),
            }
            with self._usage_lock:
                self.usage_log.append(entry)
                if len(self.usage_log) > self._usage_cap:
                    del self.usage_log[:-self._usage_cap]
            _anotar_en_corrida(self, entry)
        except Exception:  # noqa: BLE001 — la telemetría jamás debe tumbar una llamada real
            pass

    def reset_usage(self) -> list[dict]:
        with self._usage_lock:
            prev, self.usage_log = self.usage_log, []
        return prev

    def usage_totals(self) -> dict:
        by: dict[str, dict] = {}
        tin = tout = 0
        with self._usage_lock:
            snapshot = list(self.usage_log)
        for e in snapshot:
            tin += e["prompt_tokens"]
            tout += e["completion_tokens"]
            p = by.setdefault(e["purpose"], {"calls": 0, "input_tokens": 0, "output_tokens": 0})
            p["calls"] += 1
            p["input_tokens"] += e["prompt_tokens"]
            p["output_tokens"] += e["completion_tokens"]
        return {"calls": len(snapshot), "input_tokens": tin, "output_tokens": tout, "by_purpose": by}

    # --- Llamada común --------------------------------------------------------
    def _create(self, purpose: str, *, max_tokens: int, messages: list, system: str | None = None,
                fmt: dict | None = None):
        """Una llamada a ``messages.create`` (o ``beta.messages.create`` con respaldo). Devuelve el texto de la
        respuesta; lanza si fue un rechazo o se cortó."""
        kw: dict = {"model": self.model, "max_tokens": max(max_tokens, self.min_tokens), "messages": messages}
        if system:
            kw["system"] = system
        cfg: dict = {}
        if self.effort is not None:
            cfg["effort"] = self.effort
        if fmt is not None:
            cfg["format"] = fmt
        if cfg:
            kw["output_config"] = cfg
        if self.fallbacks is not None:
            r = self._client.beta.messages.create(fallbacks=self.fallbacks, betas=[FALLBACK_BETA], **kw)
        else:
            r = self._client.messages.create(**kw)
        self._record_usage(r, purpose)
        stop = getattr(r, "stop_reason", None)
        if stop == "refusal":
            raise ModelRefusalError(f"{self.model} rechazó la petición ({purpose})")
        if stop == "max_tokens":
            raise ModelTruncatedError(f"{self.model}: respuesta cortada por max_tokens ({purpose}); suba el tope")
        return "".join(getattr(b, "text", "") or "" for b in (getattr(r, "content", None) or [])
                       if getattr(b, "type", None) == "text").strip()

    @staticmethod
    def _imagen(image: bytes, prompt: str) -> list:
        b64 = base64.b64encode(image).decode()
        return [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64}},
            {"type": "text", "text": prompt},
        ]}]

    @staticmethod
    def _ultima_linea(text: str) -> str:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return lines[-1] if lines else ""

    # --- VisionModel ----------------------------------------------------------
    def read_captcha(self, image: bytes, hint: str | None = None) -> str:
        prompt = ("Lee los caracteres de este CAPTCHA. Responde SOLO los caracteres, "
                  "sin espacios, sin comillas y sin explicación.")
        if hint:
            prompt += f" Pista: {hint}."
        text = self._create("captcha_text", max_tokens=self.captcha_max_tokens, messages=self._imagen(image, prompt))
        return self._ultima_linea(text).replace(" ", "")

    def read_field(self, image: bytes, description: str, *, max_tokens: int | None = None) -> str:
        """Valor de un campo en una imagen, TAL CUAL (conserva espacios). Vacío si no se ve (RN-02)."""
        prompt = (f"En esta imagen, lee el valor del campo «{description}». Responde SOLO el valor tal como "
                  "aparece (conserva espacios y mayúsculas), sin comillas ni explicación. Si el dato no se "
                  "ve, responde exactamente: NO_ENCONTRADO.")
        text = self._create("field_vision", max_tokens=max_tokens or self.captcha_max_tokens,
                            messages=self._imagen(image, prompt))
        text = self._ultima_linea(text)
        return "" if text.upper().strip(".") == "NO_ENCONTRADO" else text

    def ask_image(self, image: bytes, prompt: str, *, max_tokens: int = 64) -> str:
        return self._create("captcha_tile", max_tokens=max_tokens, messages=self._imagen(image, prompt))

    def classify_grid(self, image: bytes, word: str, rows: int, cols: int, dynamic: bool,
                      *, temperature: float = 0.35, reasoning_effort: str | None = "low",
                      max_tokens: int = 512) -> str:
        """Cuadrícula reCAPTCHA en una llamada (devuelve el texto crudo que parsea ``gridmark.parse_cells``).
        ``temperature`` y ``reasoning_effort`` se ignoran: la API de Claude rechaza el primero y el segundo se
        controla con el ``effort`` del modelo."""
        n = rows * cols
        ref_line = ("Encima de la cuadrícula hay una imagen de EJEMPLO del objeto buscado. " if dynamic else "")
        prompt = (
            f"Esto es un reto reCAPTCHA. La imagen es una cuadrícula de {rows}x{cols} celdas; cada "
            f"celda lleva en su esquina superior-izquierda un NÚMERO del 1 al {n} "
            f"(orden: izquierda a derecha, arriba a abajo). {ref_line}"
            f"Identifica TODAS las celdas que contienen (aunque sea una PARTE) de lo que pide este "
            f"reto: \"{word}\". Mira la cuadrícula COMPLETA: un mismo objeto puede cruzar varias "
            f"celdas contiguas; marca cada celda con cualquier parte visible del objeto. Ignora el "
            f"ruido o grano de las imágenes. Responde SOLO JSON: {{\"celdas\":[n,...]}} con los "
            f"números que cumplen; usa [] si ninguna."
        )
        return self._create("captcha_grid", max_tokens=max_tokens, messages=self._imagen(image, prompt))

    # --- Texto general ----------------------------------------------------------
    def ask_text(self, prompt: str, *, max_tokens: int = 64) -> str:
        text = self._create("ask_text", max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}])
        return self._ultima_linea(text) or text

    # --- ExtractionModel ----------------------------------------------------------
    def extract(self, content: str, schema: Type[T], instruction: str | None = None) -> T:
        system = ("Extrae datos del CONTENIDO y devuélvelos como JSON que cumpla el SCHEMA. "
                  "Usa null donde no haya dato; NUNCA inventes. Responde SOLO JSON válido.")
        if instruction:
            system += f" {instruction}"
        user = f"SCHEMA:\n{_schema_text(schema)}\n\nCONTENIDO:\n{content}"
        messages = [{"role": "user", "content": user}]
        text = None
        if self._schema_ok:
            fmt = {"type": "json_schema", "schema": _esquema_para_api(schema)}
            try:
                text = self._create("extract", max_tokens=self.extract_max_tokens, messages=messages,
                                    system=system, fmt=fmt)
            except (ModelRefusalError, ModelTruncatedError):
                raise
            except Exception as exc:  # noqa: BLE001
                # Solo el 400 que nombra el esquema/formato cae al respaldo; otro error (red, clave, límite) se propaga.
                msg = str(exc).lower()
                if getattr(exc, "status_code", None) != 400 or not ("schema" in msg or "format" in msg):
                    raise
        if text is None:
            r = self._create("extract", max_tokens=self.extract_max_tokens, messages=messages, system=system)
            self._schema_ok = False
            text = r
        if text.startswith("```"):
            text = text.strip("`")
            text = text[4:].strip() if text.lower().startswith("json") else text
        return schema.model_validate_json(text or "{}")
