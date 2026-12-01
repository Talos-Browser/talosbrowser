from __future__ import annotations


import logging
import base64
import time
from dataclasses import dataclass, field
from typing import Any, Optional

# httpx se importa de forma PEREZOSA dentro de los métodos (igual que OcrSolver hace
# con cv2/pytesseract): así el extra de red sigue siendo opcional y el módulo importa
# aunque httpx no esté instalado. NO se importa a nivel de módulo a propósito.


# Tipos de captcha que este solver dice saber manejar (handles()).
_KINDS = ("recaptcha", "hcaptcha", "turnstile", "texto")


class _TaparClaves(logging.Filter):
    """httpx escribe en INFO la URL de cada petición, y la de ``res.php`` (GET, como la documenta 2Captcha) lleva la
    clave del servicio en el query: se tacha antes de que el registro salga."""

    def __init__(self) -> None:
        super().__init__()
        self.claves: set = set()

    def filter(self, record: logging.LogRecord) -> bool:
        if self.claves:
            try:
                msg = record.getMessage()
            except Exception:  # noqa: BLE001 — un registro mal armado no es asunto de este filtro
                return True
            if any(c in msg for c in self.claves):
                for c in self.claves:
                    msg = msg.replace(c, "***")
                record.msg, record.args = msg, None
        return True


_TAPAR_CLAVES = _TaparClaves()


def _tapar_clave_en_httpx(clave: Optional[str]) -> None:
    if not clave:
        return
    _TAPAR_CLAVES.claves.add(str(clave))
    lg = logging.getLogger("httpx")
    if _TAPAR_CLAVES not in lg.filters:
        lg.addFilter(_TAPAR_CLAVES)


@dataclass
class ServiceConfig:
    """Configuración del proveedor externo de resolución de captcha.

    Pensado para 2Captcha o CapSolver, pero sirve para cualquier servicio con la
    misma forma (enviar tarea -> obtener id -> hacer polling del resultado).

    Atributos:
        provider: "2captcha" | "capsolver" (selecciona el dialecto de la API).
        api_key: clave de API del servicio. NUNCA hardcodear; pásala por entorno/config.
        base_url: URL base del servicio. Si es None se usa la oficial del provider.
        poll_interval_s: segundos entre cada consulta de resultado (polling cortés).
        poll_timeout_s: tope total de espera antes de rendirse, en segundos.
        soft_id: identificador opcional de software (2Captcha lo usa para atribución).
    """

    provider: str = "2captcha"
    api_key: str = field(default="", repr=False)   # repr=False: la clave no se filtra en logs ni tracebacks
    base_url: Optional[str] = None
    poll_interval_s: float = 5.0
    poll_timeout_s: float = 180.0
    soft_id: Optional[int] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def resolved_base_url(self) -> str:
        """Devuelve la URL base efectiva (la explícita o la oficial del provider)."""
        if self.base_url:
            return self.base_url.rstrip("/")
        # Endpoints oficiales confirmados por la documentación de cada servicio.
        if self.provider == "capsolver":
            return "https://api.capsolver.com"
        # Por defecto: 2Captcha (dialecto in.php/res.php).
        return "https://2captcha.com"


class ServiceSolver:
    """Solver que delega la resolución a un servicio externo de pago (2Captcha/CapSolver).

    Cumple el Protocolo ``CaptchaSolver`` (atributo ``name`` + ``handles`` + ``solve``).
    Es el peldaño de la escalera para captcha de tipo *interactivo* (reCAPTCHA,
    hCaptcha, Turnstile) que el OCR/visión local no pueden resolver, y como respaldo
    para captcha de *texto*.

    IMPORTANTE sobre el contrato ``solve(image, kind)``:
        - Para ``kind == "texto"`` SÍ basta con la imagen: se envía el captcha de
          imagen al servicio y se devuelve el texto reconocido.
        - Para reCAPTCHA/hCaptcha/Turnstile la imagen NO sirve: el servicio necesita
          el ``sitekey`` y la ``url`` de la página para resolver el desafío y devolver
          un *token*. Como esos datos NO viajan por la firma ``solve(image, kind)``,
          este solver expone además :meth:`solve_recaptcha` (y el constructor acepta
          ``default_sitekey``/``default_page_url``). Al llamar ``solve(...)`` con un
          ``kind`` interactivo, se usan esos valores por defecto si están presentes;
          si no, se devuelve ``None`` (no se inventa nada).

    El token devuelto para los desafíos interactivos debe inyectarse después en la
    página (p. ej. en el textarea ``g-recaptcha-response`` / ``h-captcha-response``);
    eso es responsabilidad del motor que orquesta, no de este solver.
    """

    name = "service"

    def __init__(
        self,
        config: ServiceConfig,
        *,
        default_sitekey: Optional[str] = None,
        default_page_url: Optional[str] = None,
    ):
        """Crea el solver.

        Args:
            config: configuración del proveedor (clave, URLs, polling).
            default_sitekey: sitekey por defecto para desafíos interactivos, usado
                cuando se invoca ``solve(image, kind)`` con un ``kind`` no-texto.
            default_page_url: URL de la página por defecto, idem.
        """
        self.config = config
        self.default_sitekey = default_sitekey
        self.default_page_url = default_page_url
        self._client: Any = None  # httpx.Client perezoso

    # ------------------------------------------------------------------ Protocolo

    def handles(self, kind: str) -> bool:
        """Indica si este solver dice saber manejar ese tipo de captcha."""
        return kind in _KINDS

    def solve(self, image: bytes, kind: str) -> Optional[str]:
        """Resuelve el captcha delegando en el servicio externo.

        Para ``kind == "texto"`` envía la imagen y devuelve el texto.
        Para reCAPTCHA/hCaptcha/Turnstile requiere sitekey + url; usa los valores
        por defecto del constructor y, si faltan, devuelve ``None`` (ver docstring
        de la clase). Cualquier error de red/servicio se traga y se devuelve ``None``
        para que la escalada (CaptchaEngine) pueda pasar al siguiente peldaño.
        """
        try:
            if kind == "texto":
                return self._solve_image(image)
            if kind in ("recaptcha", "hcaptcha", "turnstile"):
                if not (self.default_sitekey and self.default_page_url):
                    # Sin sitekey/url no se puede; el contrato solve() no los recibe.
                    return None
                return self.solve_recaptcha(
                    self.default_sitekey, self.default_page_url, kind=kind
                )
            return None
        except Exception as _exc:
            logging.getLogger("talos.captcha.service").warning("el servicio de captcha falló (%s)", type(_exc).__name__)
            return None

    # ------------------------------------------------------------------ Públicos

    def solve_recaptcha(
        self,
        sitekey: str,
        url: str,
        *,
        kind: str = "recaptcha",
        invisible: bool = False,
        action: Optional[str] = None,
        min_score: Optional[float] = None,
    ) -> Optional[str]:
        """Resuelve un desafío interactivo (reCAPTCHA/hCaptcha/Turnstile) por token.

        Args:
            sitekey: la clave pública del widget (``data-sitekey`` en el HTML).
            url: la URL completa de la página donde aparece el captcha.
            kind: "recaptcha" | "hcaptcha" | "turnstile".
            invisible: True si es reCAPTCHA invisible.
            action: acción para reCAPTCHA v3 (opcional).
            min_score: score mínimo para reCAPTCHA v3 (opcional).

        Returns:
            El token de respuesta (string) listo para inyectar en la página, o
            ``None`` si el servicio no lo resolvió a tiempo.
        """
        if self.config.provider == "capsolver":
            task_id = self._capsolver_create_interactive(
                sitekey, url, kind, invisible, action, min_score
            )
            # CapSolver devuelve el token bajo una clave distinta según el tipo:
            # reCAPTCHA/hCaptcha -> 'gRecaptchaResponse'; Turnstile -> 'token'
            # (confirmado en docs.capsolver.com). Elegir mal la clave haría que un
            # Turnstile resuelto correctamente devolviera None.
            want = "token" if kind == "turnstile" else "gRecaptchaResponse"
            return self._capsolver_poll(task_id, want=want)
        # Dialecto 2Captcha (in.php/res.php).
        captcha_id = self._twocaptcha_create_interactive(
            sitekey, url, kind, invisible, action, min_score
        )
        return self._twocaptcha_poll(captcha_id)

    def close(self) -> None:
        """Cierra el cliente HTTP perezoso si fue creado."""
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None

    # --------------------------------------------------------------- HTTP perezoso

    def _http(self) -> Any:
        """Devuelve (creándolo la primera vez) el cliente httpx.

        Importa httpx aquí dentro para que sea una dependencia opcional: si no está
        instalado, lanza ``RuntimeError`` que ``solve()`` convierte en ``None``.
        """
        if self._client is None:
            try:
                import httpx
            except ImportError as exc:  # pragma: no cover - depende del entorno
                raise RuntimeError(
                    "ServiceSolver requiere 'httpx' (extra de red no instalado)."
                ) from exc
            self._client = httpx.Client(timeout=30.0)
        return self._client

    # ----------------------------------------------------------- Captcha de TEXTO

    def _solve_image(self, image: bytes) -> Optional[str]:
        """Envía una imagen de captcha de texto y devuelve el texto reconocido."""
        b64 = base64.b64encode(image).decode("ascii")
        if self.config.provider == "capsolver":
            task_id, direct = self._capsolver_create_image(b64)
            # CapSolver puede devolver el resultado directo en createTask para imágenes.
            if direct is not None:
                return direct
            return self._capsolver_poll(task_id, want="text")
        captcha_id = self._twocaptcha_create_image(b64)
        return self._twocaptcha_poll(captcha_id)

    # ============================================================ Dialecto 2Captcha
    #
    # Endpoints confirmados (https://2captcha.com/api-docs):
    #   - Enviar tarea:   POST/GET  {base}/in.php
    #   - Pedir resultado: GET       {base}/res.php
    # Respuestas en texto plano "OK|<id>" / "CAPCHA_NOT_READY" / "OK|<solucion>".
    # (Existe también la API v2 JSON en /createTask; aquí usamos la clásica por ser
    #  la más estable y documentada. TODO: migrar a v2 JSON si se prefiere uniformidad.)

    def _twocaptcha_create_image(self, image_b64: str) -> str:
        """Envía un captcha de imagen (method=base64) y devuelve el id de tarea."""
        client = self._http()
        data = {
            "key": self.config.api_key,
            "method": "base64",
            "body": image_b64,
            "json": "1",
        }
        if self.config.soft_id is not None:
            data["soft_id"] = str(self.config.soft_id)
        resp = client.post(f"{self.config.resolved_base_url()}/in.php", data=data)
        resp.raise_for_status()
        return self._twocaptcha_parse_create(resp.json())

    def _twocaptcha_create_interactive(
        self,
        sitekey: str,
        url: str,
        kind: str,
        invisible: bool,
        action: Optional[str],
        min_score: Optional[float],
    ) -> str:
        """Envía un desafío interactivo y devuelve el id de tarea."""
        client = self._http()
        # 'method' según el tipo de widget (nombres de la API clásica de 2Captcha).
        method = {
            "recaptcha": "userrecaptcha",
            "hcaptcha": "hcaptcha",
            "turnstile": "turnstile",
        }.get(kind, "userrecaptcha")
        data: dict[str, str] = {
            "key": self.config.api_key,
            "method": method,
            "sitekey": sitekey,
            "pageurl": url,
            "json": "1",
        }
        if kind == "recaptcha":
            # userrecaptcha usa 'googlekey' como alias de sitekey en la API clásica.
            data["googlekey"] = sitekey
            if invisible:
                data["invisible"] = "1"
            if action:
                data["action"] = action
                data["version"] = "v3"
            if min_score is not None:
                data["min_score"] = str(min_score)
        if self.config.soft_id is not None:
            data["soft_id"] = str(self.config.soft_id)
        resp = client.post(f"{self.config.resolved_base_url()}/in.php", data=data)
        resp.raise_for_status()
        return self._twocaptcha_parse_create(resp.json())

    @staticmethod
    def _twocaptcha_parse_create(payload: dict) -> str:
        """Extrae el id de tarea de la respuesta de /in.php o lanza si hubo error."""
        if str(payload.get("status")) == "1":
            return str(payload["request"])
        raise RuntimeError(f"2captcha in.php error: {payload.get('request')}")

    def _twocaptcha_poll(self, captcha_id: str) -> Optional[str]:
        """Hace polling a /res.php hasta obtener la solución o agotar el tiempo."""
        client = self._http()
        deadline = time.monotonic() + self.config.poll_timeout_s
        params = {
            "key": self.config.api_key,
            "action": "get",
            "id": captcha_id,
            "json": "1",
        }
        _tapar_clave_en_httpx(self.config.api_key)     # la clave va en el query y httpx escribe la URL en INFO
        while time.monotonic() < deadline:
            time.sleep(self.config.poll_interval_s)
            resp = client.get(f"{self.config.resolved_base_url()}/res.php", params=params)
            resp.raise_for_status()
            payload = resp.json()
            if str(payload.get("status")) == "1":
                return str(payload["request"])
            if str(payload.get("request")) == "CAPCHA_NOT_READY":
                continue
            # Cualquier otro 'request' es un error terminal (ERROR_*).
            return None
        return None

    # ============================================================ Dialecto CapSolver
    #
    # Endpoints confirmados (https://docs.capsolver.com):
    #   - Crear tarea:   POST {base}/createTask     (JSON)
    #   - Pedir result.: POST {base}/getTaskResult  (JSON)
    # ImageToTextTask suele devolver la solución directamente en createTask;
    # las tareas de token (ReCaptchaV2TaskProxyLess, etc.) son asíncronas.

    def _capsolver_create_image(self, image_b64: str) -> tuple[Optional[str], Optional[str]]:
        """Crea una tarea ImageToTextTask.

        Returns:
            (task_id, texto_directo). Si CapSolver resolvió en el acto, ``task_id``
            es None y se devuelve el texto; si quedó pendiente, al revés.
        """
        client = self._http()
        body = {
            "clientKey": self.config.api_key,
            "task": {
                "type": "ImageToTextTask",
                "body": image_b64,
                # TODO: 'module'/'score' opcionales según motor; se omiten por defecto.
            },
        }
        resp = client.post(f"{self.config.resolved_base_url()}/createTask", json=body)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errorId"):
            raise RuntimeError(f"capsolver createTask error: {payload.get('errorDescription')}")
        # Si vino la solución directa (status=ready) la devolvemos ya.
        solution = payload.get("solution") or {}
        if payload.get("status") == "ready" and solution:
            return None, solution.get("text")
        return str(payload["taskId"]), None

    def _capsolver_create_interactive(
        self,
        sitekey: str,
        url: str,
        kind: str,
        invisible: bool,
        action: Optional[str],
        min_score: Optional[float],
    ) -> str:
        """Crea una tarea de token (reCAPTCHA/hCaptcha/Turnstile) y devuelve taskId."""
        client = self._http()
        # Tipos *ProxyLess de CapSolver (sin proxy del cliente).
        task_type = {
            "recaptcha": "ReCaptchaV2TaskProxyLess",
            "hcaptcha": "HCaptchaTaskProxyLess",
            "turnstile": "AntiTurnstileTaskProxyLess",
        }.get(kind, "ReCaptchaV2TaskProxyLess")
        task: dict[str, Any] = {
            "type": task_type,
            "websiteURL": url,
            "websiteKey": sitekey,
        }
        if kind == "recaptcha" and invisible:
            task["isInvisible"] = True
        if kind == "recaptcha" and action:
            # reCAPTCHA v3 usa un tipo distinto; lo ajustamos.
            task["type"] = "ReCaptchaV3TaskProxyLess"
            task["pageAction"] = action
            if min_score is not None:
                task["minScore"] = min_score
        body = {"clientKey": self.config.api_key, "task": task}
        resp = client.post(f"{self.config.resolved_base_url()}/createTask", json=body)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errorId"):
            raise RuntimeError(f"capsolver createTask error: {payload.get('errorDescription')}")
        return str(payload["taskId"])

    def _capsolver_poll(self, task_id: Optional[str], *, want: str) -> Optional[str]:
        """Hace polling a /getTaskResult hasta tener solución o agotar el tiempo.

        Args:
            task_id: id devuelto por createTask (si es None, ya estaba resuelto fuera).
            want: clave dentro de ``solution`` a devolver ("text" o "gRecaptchaResponse").
        """
        if task_id is None:
            return None
        client = self._http()
        deadline = time.monotonic() + self.config.poll_timeout_s
        body = {"clientKey": self.config.api_key, "taskId": task_id}
        while time.monotonic() < deadline:
            time.sleep(self.config.poll_interval_s)
            resp = client.post(
                f"{self.config.resolved_base_url()}/getTaskResult", json=body
            )
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("errorId"):
                return None
            if payload.get("status") == "ready":
                solution = payload.get("solution") or {}
                return solution.get(want)
            # status == "processing" -> seguir esperando.
        return None
