from __future__ import annotations

import base64
import json
import threading
from typing import Type, TypeVar

from pydantic import BaseModel

from .._usage import record as _anotar_en_corrida

try:
    from openai import OpenAI
except ImportError:  # pragma: no cover
    OpenAI = None

T = TypeVar("T", bound=BaseModel)

# Marca que pone ``talos.ladder`` en el modelo dinámico de la extracción (``Config.llm_compact_schema``).
SCHEMA_STYLE_ATTR = "__talos_schema_style__"


def compact_schema_text(schema) -> str:
    """Schema en forma COMPACTA para el prompt: un objeto JSON ``{"campo": "descripción (texto o null)"}``.

    Medido con un modelo real de 1,5B: −44 % de tokens de entrada frente al
    JSON-schema completo de Pydantic. Sin ``title``/``anyOf``/``default``."""
    out = {}
    for k, v in schema.model_json_schema().get("properties", {}).items():
        lista = v.get("type") == "array" or any(x.get("type") == "array" for x in v.get("anyOf", []))
        out[k] = f"{v.get('description') or k} ({'lista de textos' if lista else 'texto'} o null)"
    return json.dumps(out, ensure_ascii=False)


def _schema_text(schema) -> str:
    """Texto del schema en el prompt: compacto si el llamador marcó el modelo, si no el JSON-schema completo de siempre."""
    if getattr(schema, SCHEMA_STYLE_ATTR, None) == "compact":
        return compact_schema_text(schema)
    return json.dumps(schema.model_json_schema(), ensure_ascii=False)


def _parametro_rechazado(exc: Exception) -> str | None:
    """Qué parámetro rechazó el endpoint: ``"temperature"``, ``"max_tokens"`` (solo si el error pide
    ``max_completion_tokens``), ``"reasoning"`` o ``None``. Manda el ``param`` del error de OpenAI; sin él, lo que nombre
    el mensaje (otros endpoints compatibles no lo traen)."""
    param = str(getattr(exc, "param", None) or "").lower()
    msg = str(exc).lower()
    texto = param or msg
    if "temperature" in texto:
        return "temperature"
    if "max_tokens" in texto and "max_completion_tokens" in msg:
        return "max_tokens"
    if "reasoning" in texto:
        return "reasoning"
    return None


def _es_transitorio(exc: Exception) -> bool:
    """Error de red, de tiempo o del servidor (408/409/429/5xx): reintentar igual no prueba que el endpoint rechace un
    parámetro, así que no debe apagar para siempre una capacidad (``response_format``)."""
    st = getattr(exc, "status_code", None)
    if isinstance(st, int) and (st in (408, 409, 429) or st >= 500):
        return True
    return any(w in type(exc).__name__ for w in ("Timeout", "Connection"))


class OpenAICompatModel:
    """Modelo intercambiable sobre CUALQUIER endpoint OpenAI-compatible.

    Funciona igual con:
      - Ollama local (gratis, privado):  OpenAICompatModel("qwen2.5vl", "http://localhost:11434/v1")
      - DashScope (Qwen nube):           OpenAICompatModel("qwen-vl-max", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", api_key=...)
      - OpenAI / OpenRouter / vLLM:       cambia base_url y model
                                          (OpenAI: OpenAICompatModel("gpt-5.6-terra", "https://api.openai.com/v1", api_key=...))

    Implementa los dos roles (VisionModel + ExtractionModel). Cambiar de "modelo X"
    es cambiar este objeto; nada más en la librería se entera.
    """
    # Cada llamada se anota también en el ámbito de la corrida que la hizo (talos._usage): costo exacto por corrida
    # aunque la instancia se comparta entre hilos. El log global (usage_log) sigue como siempre.
    _talos_usage_scope = True

    def __init__(self, model: str, base_url: str, api_key: str = "not-needed",
                 *, temperature: float = 0.0, captcha_max_tokens: int = 256,
                 captcha_reasoning_effort: str | None = "none",
                 extract_max_tokens: int | None = None, extract_reasoning_effort: str | None = "none"):
        if OpenAI is None:
            raise ImportError("Falta el extra de visión:  pip install 'talosbrowser[vision] @ git+https://github.com/talos-browser/talosbrowser'")
        self.model = model
        self.temperature = temperature
        self.captcha_max_tokens = captcha_max_tokens
        # Para leer un captcha NO queremos que el modelo "razone": cuesta tokens y latencia.
        # "none" apaga el pensamiento en Fireworks/Qwen3 (probado: 0.6s vs 4.2s, 7 vs 66 tokens).
        # Si tu proveedor no acepta este parámetro, pásalo como None.
        self.captcha_reasoning_effort = captcha_reasoning_effort
        # Extracción (también el agente explore y el enrutador de recetas): cap de tokens + razonamiento por
        # instancia. Por defecto "none" = APAGADO (con el razonamiento encendido los
        # modelos fallan más; medido: qwen3.7-plus 607-724 tokens de razonamiento y 11-13 s → 0 y 1,7 s, misma
        # respuesta). Otro valor ("low"...) lo enciende; None = no se manda y decide el proveedor. Si el endpoint
        # rechaza el parámetro, se reintenta UNA vez sin él y se recuerda (self._reasoning_ok). Tareas con ajustes
        # distintos = instancias distintas en Talos(model=, extract_model=, captcha_model=).
        self.extract_max_tokens = extract_max_tokens
        self.extract_reasoning_effort = extract_reasoning_effort
        self._reasoning_ok = True
        self._temperature_ok = True                        # se apaga si el endpoint rechaza temperature (extracción)
        self._max_completion = False                       # max_tokens va como max_completion_tokens si lo pide
        # Contabilidad de tokens (instrumentación P0): cada llamada registra su usage etiquetado por
        # propósito. El runner hace reset_usage() al empezar y usage_totals() al terminar → costo por corrida.
        # Protegido por lock (un consumidor corre en ThreadPool compartiendo una instancia) y ACOTADO (la ruta
        # Source no resetea → sin tope crecería sin cota).
        self.usage_log: list[dict] = []
        self._usage_lock = threading.Lock()
        self._usage_cap = 5000
        self._json_mode = True                             # se apaga si el endpoint rechaza response_format
        self._client = OpenAI(base_url=base_url, api_key=api_key)

    # --- Contabilidad de tokens (observabilidad de costo) --------------------
    def _record_usage(self, response, purpose: str) -> None:
        """Lee ``response.usage`` (si el endpoint lo devuelve) y lo acumula, etiquetado. Nunca lanza."""
        try:
            u = getattr(response, "usage", None)
            if u is None:
                return
            entry = {
                "purpose": purpose,
                "prompt_tokens": int(getattr(u, "prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
            }
            with self._usage_lock:
                self.usage_log.append(entry)
                if len(self.usage_log) > self._usage_cap:      # backstop anti-fuga (ruta sin reset)
                    del self.usage_log[:-self._usage_cap]
            _anotar_en_corrida(self, entry)
        except Exception:  # noqa: BLE001 — la telemetría jamás debe tumbar una llamada real
            pass

    def reset_usage(self) -> list[dict]:
        """Vacía y devuelve el log de usage acumulado (el runner lo llama al empezar una corrida)."""
        with self._usage_lock:
            prev, self.usage_log = self.usage_log, []
        return prev

    def usage_totals(self) -> dict:
        """Resumen del usage acumulado: llamadas + tokens totales + desglose por propósito."""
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

    # --- VisionModel ---------------------------------------------------------
    def read_captcha(self, image: bytes, hint: str | None = None) -> str:
        b64 = base64.b64encode(image).decode()
        prompt = ("Lee los caracteres de este CAPTCHA. Responde SOLO los caracteres, "
                  "sin espacios, sin comillas y sin explicación.")
        if hint:
            prompt += f" Pista: {hint}."
        extra = ({"extra_body": {"reasoning_effort": self.captcha_reasoning_effort}}
                 if self.captcha_reasoning_effort is not None else {})
        r = self._client.chat.completions.create(
            model=self.model, temperature=self.temperature,
            max_tokens=self.captcha_max_tokens,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ]}],
            **extra,
        )
        self._record_usage(r, "captcha_text")
        msg = r.choices[0].message
        text = (msg.content or "").strip()
        # Red de seguridad: si el cupo se gastó pensando, la respuesta puede quedar
        # en reasoning_content con content vacío (patrón stop_reason=length).
        if not text:
            text = (getattr(msg, "reasoning_content", "") or "").strip()
        # Modelos que razonan a veces dejan la respuesta en la última línea no vacía.
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            text = lines[-1]
        return text.replace(" ", "")

    # --- Lectura de un CAMPO (texto de una página/imagen; NO captcha) -------------------------------
    def read_field(self, image: bytes, description: str, *, max_tokens: int | None = None) -> str:
        """Lee el valor de un campo ``description`` en una imagen y lo devuelve TAL CUAL (conserva los espacios).

        A diferencia de ``read_captcha`` (prompt de captcha; quita los espacios), no altera el texto: «Juan
        Perez Gomez» sale así. Vacío si el dato no se ve (RN-02: el llamador lo trata como no hallado)."""
        b64 = base64.b64encode(image).decode()
        prompt = (f"En esta imagen, lee el valor del campo «{description}». Responde SOLO el valor tal como "
                  "aparece (conserva espacios y mayúsculas), sin comillas ni explicación. Si el dato no se "
                  "ve, responde exactamente: NO_ENCONTRADO.")
        extra = ({"extra_body": {"reasoning_effort": self.captcha_reasoning_effort}}
                 if self.captcha_reasoning_effort is not None else {})
        r = self._client.chat.completions.create(
            model=self.model, temperature=self.temperature,
            max_tokens=max_tokens or self.captcha_max_tokens,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ]}],
            **extra,
        )
        self._record_usage(r, "field_vision")
        msg = r.choices[0].message
        text = (msg.content or "").strip()
        if not text and getattr(r.choices[0], "finish_reason", None) != "length":
            # (cortado por el tope, lo que hay en reasoning_content es el razonamiento a medias, no el valor: RN-02)
            text = (getattr(msg, "reasoning_content", "") or "").strip()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        text = lines[-1] if lines else ""
        return "" if text.upper().strip(".") == "NO_ENCONTRADO" else text

    # --- Visión general (clasificar/describir una imagen) --------------------
    def ask_image(self, image: bytes, prompt: str, *, max_tokens: int = 64) -> str:
        """Pregunta libre sobre una imagen (ej. clasificar una casilla de reCAPTCHA)."""
        b64 = base64.b64encode(image).decode()
        extra = ({"extra_body": {"reasoning_effort": self.captcha_reasoning_effort}}
                 if self.captcha_reasoning_effort is not None else {})
        r = self._client.chat.completions.create(
            model=self.model, temperature=self.temperature, max_tokens=max_tokens,
            messages=[{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ]}],
            **extra,
        )
        self._record_usage(r, "captcha_tile")
        msg = r.choices[0].message
        return ((msg.content or "").strip()
                or (getattr(msg, "reasoning_content", "") or "").strip())

    # --- Visión de GRILLA (Set-of-Mark: clasificar una cuadrícula reCAPTCHA de una vez) ----
    def classify_grid(self, image: bytes, word: str, rows: int, cols: int, dynamic: bool,
                      *, temperature: float = 0.35, reasoning_effort: str | None = "low",
                      max_tokens: int = 512) -> str:
        """Clasifica TODA la cuadrícula reCAPTCHA en UNA llamada (Set-of-Mark).

        La ``image`` es la grilla ya MARCADA por ``captcha.gridmark.mark_grid`` (cada celda con su
        número 1..N en la esquina superior-izquierda); en retos dinámicos puede traer apilada la
        miniatura de ejemplo. Devuelve el TEXTO crudo del modelo (que ``gridmark.parse_cells`` parsea
        a ``set[int]``) — así el parseo queda puro y testeable sin red.

        A diferencia de ``read_captcha``/``ask_image`` (razonamiento apagado por defecto), aquí SÍ
        conviene razonar un poco (``reasoning_effort='low'`` en estático; ``'none'`` en dinámico para
        no gastar el presupuesto de TTL). ``temperature`` > 0 habilita el voto multi-muestra
        (self-consistency) del caller. NO reutiliza ``ask_image`` a propósito: ese usa
        ``temperature=0`` fijo y NO debe cambiar (los captchas de TEXTO que ya funcionan dependen de él).

        Robusto: si el endpoint RECHAZA ``reasoning_effort`` (algunos solo aceptan 'none'), reintenta
        UNA vez con ``reasoning_effort='none'`` antes de propagar el error (el caller degrada a per-tile
        o a ok=False → REVISIÓN HUMANA; nunca NO_CUMPLE).
        """
        b64 = base64.b64encode(image).decode()
        n = rows * cols
        ref_line = ("Encima de la cuadrícula hay una imagen de EJEMPLO del objeto buscado. "
                    if dynamic else "")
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
        messages = [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
        ]}]

        def _call(effort: str | None):
            extra = ({"extra_body": {"reasoning_effort": effort}} if effort is not None else {})
            r = self._client.chat.completions.create(
                model=self.model, temperature=temperature, max_tokens=max_tokens,
                messages=messages, **extra,
            )
            self._record_usage(r, "captcha_grid")
            msg = r.choices[0].message
            return ((msg.content or "").strip()
                    or (getattr(msg, "reasoning_content", "") or "").strip())

        try:
            return _call(reasoning_effort)
        except Exception:  # noqa: BLE001 — el endpoint pudo rechazar 'low'; reintentar sin razonamiento
            if reasoning_effort not in (None, "none"):
                return _call("none")
            raise

    # --- Texto general (responder una pregunta corta de formulario) ----------
    def ask_text(self, prompt: str, *, max_tokens: int = 64) -> str:
        """Pregunta de texto corta (p.ej. una pregunta de seguridad / conocimiento general
        de un formulario). Devuelve la última línea no vacía de la respuesta. Razonamiento
        apagado por defecto (igual que el captcha): estas preguntas no lo necesitan."""
        extra = ({"extra_body": {"reasoning_effort": self.captcha_reasoning_effort}}
                 if self.captcha_reasoning_effort is not None else {})
        r = self._client.chat.completions.create(
            model=self.model, temperature=self.temperature, max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
            **extra,
        )
        self._record_usage(r, "ask_text")
        msg = r.choices[0].message
        text = (msg.content or "").strip()
        if not text:
            text = (getattr(msg, "reasoning_content", "") or "").strip()
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        return lines[-1] if lines else text

    # --- ExtractionModel -----------------------------------------------------
    def _create_extract(self, kw: dict):
        """La llamada de extracción con ``reasoning_effort``. Si el endpoint rechaza un parámetro que manda Talos y el
        error lo nombra, se repite la llamada sin él y se recuerda para no pagar el 400 cada vez: ``reasoning_effort``;
        ``temperature`` (un modelo de razonamiento de OpenAI puede aceptar solo el valor por defecto); ``max_tokens``,
        que pasa a ``max_completion_tokens`` cuando el error lo pide. Otro error se propaga."""
        kw = dict(kw)
        if not self._temperature_ok:
            kw.pop("temperature", None)
        if self._max_completion and "max_tokens" in kw:
            kw["max_completion_tokens"] = kw.pop("max_tokens")
        razonar = self.extract_reasoning_effort is not None and self._reasoning_ok
        while True:                                        # cada reintento quita un parámetro: termina
            extra = {"extra_body": {"reasoning_effort": self.extract_reasoning_effort}} if razonar else {}
            try:
                return self._client.chat.completions.create(**kw, **extra)
            except Exception as exc:  # noqa: BLE001
                rechazado = _parametro_rechazado(exc)
                if rechazado == "temperature" and "temperature" in kw:
                    kw.pop("temperature")
                    self._temperature_ok = False
                elif rechazado == "max_tokens" and "max_tokens" in kw:
                    kw["max_completion_tokens"] = kw.pop("max_tokens")
                    self._max_completion = True
                elif rechazado == "reasoning" and razonar:
                    razonar = False
                    self._reasoning_ok = False
                else:
                    raise

    def extract(self, content: str, schema: Type[T], instruction: str | None = None) -> T:
        system = ("Extrae datos del CONTENIDO y devuélvelos como JSON que cumpla el SCHEMA. "
                  "Usa null donde no haya dato; NUNCA inventes. Responde SOLO JSON válido.")
        if instruction:
            system += f" {instruction}"
        base: dict = {
            "model": self.model, "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content":
                    f"SCHEMA:\n{_schema_text(schema)}"
                    f"\n\nCONTENIDO:\n{content}"},
            ],
        }
        if self.extract_max_tokens:
            base["max_tokens"] = self.extract_max_tokens
        # Decodificación RESTRINGIDA: pedir JSON mode sube la validez a ~96-98% y habilita bajar a un
        # modelo barato sin más fallos de parseo. Fallback si el endpoint no lo soporta (se degrada al
        # prompt-and-parse de siempre; el saneo de fences + Pydantic sigue de red). Se MEMOIZA el rechazo
        # (self._json_mode=False) solo cuando el reintento sin response_format SÍ funciona → no re-paga el
        # round-trip 400 cada vez; si ambos fallan, era un error real y propaga.
        if self._json_mode:
            try:
                r = self._create_extract(dict(base, response_format={"type": "json_object"}))
            except Exception as exc:  # noqa: BLE001
                r = self._create_extract(base)
                if not _es_transitorio(exc):      # 429/5xx/tiempo/red no dicen nada de response_format: no se apaga
                    self._json_mode = False
        else:
            r = self._create_extract(base)
        self._record_usage(r, "extract")
        msg = r.choices[0].message
        text = (msg.content or "").strip()
        if not text:  # mismo fallback: la respuesta pudo quedar en reasoning_content
            text = (getattr(msg, "reasoning_content", "") or "").strip()
        if not text:
            text = "{}"
        if text.startswith("```"):  # tolerar fences ```json ... ```
            text = text.strip("`")
            text = text[4:].strip() if text.lower().startswith("json") else text
        return schema.model_validate_json(text)
