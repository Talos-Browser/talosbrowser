"""WARC/1.1 (ISO 28500) del intercambio HTTP de la vía sin navegador. Opt-in (``Config.evidence_warc``), extra
``[warc]`` (``warcio``, Apache-2.0, de Webrecorder; import perezoso).

Un archivo ``.warc.gz`` por captura con dos registros enlazados (``WARC-Concurrent-To``): ``request`` (línea de
petición + cabeceras + cuerpo) y ``response`` (línea de estado + cabeceras + cuerpo), con ``WARC-Block-Digest`` y
``WARC-Payload-Digest`` en SHA-256 (hex). El ``WARC-Payload-Digest`` de la respuesta es el MISMO sha256 que la
evidencia (:func:`talos.http.http_capture`), y el sha256 del archivo WARC se sella en la cadena
(``meta["warc"]``). Se abre con ``warcio`` y con los visores estándar (ReplayWeb.page).

Lo que NO es (dicho para no dar confianza falsa):

- No son los bytes del socket: no hay TLS ni marco HTTP/2. Es lo que entrega el cliente (curl_cffi o httpx) del
  ÚLTIMO salto (las redirecciones previas no se escriben; sus URL quedan en ``WARC-Talos-Hops``).
- El cuerpo es el DECODIFICADO (sin ``Content-Encoding`` ni ``chunked``): esas cabeceras se conservan renombradas
  ``X-Talos-Orig-<nombre>`` y ``Content-Length`` se ajusta al cuerpo escrito, para que el registro se pueda
  reproducir. Con HTTP/2 o 3 la línea de estado se escribe como ``HTTP/1.1`` y la versión real va en
  ``WARC-Protocol``.
- Con curl_cffi las cabeceras que agrega la suplantación de Chrome (User-Agent, sec-ch-ua, Accept…) no son
  visibles para Talos: el registro ``request`` solo trae las que Talos pasó (``WARC-Talos-Request-Headers:
  partial``). Con httpx van todas (``complete``).
- Secretos: los VALORES de ``Cookie``, ``Set-Cookie``, ``Authorization`` y ``Proxy-Authorization`` se censuran por
  defecto (``WARC-Talos-Redacted`` dice cuáles), y también los de las cabeceras que la sesión puso desde el
  almacenamiento web (``resp.talos.secret_headers``, :mod:`talos.webstorage`); ``include_secrets=True`` los
  conserva. La URL y el cuerpo de la petición van completos: un token en la query o una contraseña en un POST NO se
  censuran."""
from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from .errors import TalosError

SECRET_HEADERS = ("cookie", "set-cookie", "authorization", "proxy-authorization")
REDACTED = "[censurado por Talos]"
_DECODIFICADAS = ("content-encoding", "transfer-encoding")
_CURL_VERSION = {1: "HTTP/1.0", 2: "HTTP/1.1", 3: "HTTP/2", 4: "HTTP/2", 5: "HTTP/2", 30: "HTTP/3", 31: "HTTP/3"}
_INSTALAR = "pip install 'talosbrowser[warc] @ git+https://github.com/talos-browser/talosbrowser'  (warcio)"


class WarcUnavailableError(TalosError, RuntimeError):
    """Falta el extra opcional ``[warc]`` (``warcio``)."""


def require():
    """El módulo ``warcio`` o :class:`WarcUnavailableError` con cómo instalarlo."""
    try:
        import warcio
        from warcio.warcwriter import WARCWriter  # noqa: F401 — que el escritor esté de verdad
    except ImportError as e:
        raise WarcUnavailableError(f"evidence_warc requiere el extra opcional [warc]: {_INSTALAR}. Falta: {e}") from e
    return warcio


@dataclass
class HttpExchange:
    """Instantánea en datos puros de una petición y su respuesta (sin warcio): lo que se escribe en el WARC."""
    method: str
    url: str
    request_headers: List[Tuple[str, str]] = field(default_factory=list)
    request_body: bytes = b""
    status: int = 0
    reason: str = ""
    http_version: str = "HTTP/1.1"
    response_headers: List[Tuple[str, str]] = field(default_factory=list)
    client: str = ""
    request_headers_complete: bool = False
    hops: List[str] = field(default_factory=list)
    secret_headers: List[str] = field(default_factory=list)   # además de SECRET_HEADERS (minúsculas)
    kind: str = ""                                            # vía navegador: "xhr"/"fetch" (vacío = documento)
    warning: str = ""                                         # vía navegador: por qué el registro va sin cuerpo


def _pares(h: Any) -> List[Tuple[str, str]]:
    """Cabeceras como lista de pares (repetidas incluidas, con su casing original si el cliente lo da)."""
    if h is None:
        return []
    raw = getattr(h, "raw", None)
    if isinstance(raw, list) and all(isinstance(p, tuple) and len(p) == 2 for p in raw):
        return [(_txt(k), _txt(v)) for k, v in raw]
    for m in ("multi_items",):
        fn = getattr(h, m, None)
        if callable(fn):
            try:
                return [(str(k), str(v)) for k, v in fn()]
            except Exception:  # noqa: BLE001
                pass
    try:
        return [(str(k), str(v)) for k, v in dict(h).items()]
    except Exception:  # noqa: BLE001
        return []


def _txt(x: Any) -> str:
    return x.decode("latin-1") if isinstance(x, (bytes, bytearray)) else str(x)


def _version(resp: Any) -> str:
    v = getattr(resp, "http_version", None)
    if isinstance(v, int):
        return _CURL_VERSION.get(v, "HTTP/1.1")
    s = str(v or "HTTP/1.1").upper()
    return s if s.startswith("HTTP/") else "HTTP/1.1"


def exchange_from_response(resp: Any, *, method: Optional[str] = None,
                           request_body: Optional[bytes] = None) -> Optional[HttpExchange]:
    """:class:`HttpExchange` de una respuesta NATIVA de curl_cffi o httpx (o un doble con la misma forma). ``None``
    si no hay de dónde sacar la petición. Nunca lanza."""
    try:
        req = getattr(resp, "request", None)
        mod = type(resp).__module__ or ""
        cliente = "curl_cffi" if mod.startswith("curl_cffi") else ("httpx" if mod.startswith("httpx") else mod)
        url = str(getattr(req, "url", "") or getattr(resp, "url", "") or "")
        if not url:
            return None
        cuerpo = request_body
        if cuerpo is None and req is not None:
            for attr in ("content", "body"):
                try:
                    c = getattr(req, attr, None)
                except Exception:  # noqa: BLE001 — httpx: RequestNotRead en peticiones en streaming
                    c = None
                if isinstance(c, (bytes, bytearray)):
                    cuerpo = bytes(c)
                    break
        traza = getattr(resp, "talos", None)
        return HttpExchange(
            method=str(method or getattr(req, "method", "") or "GET").upper(), url=url,
            request_headers=_pares(getattr(req, "headers", None)), request_body=cuerpo or b"",
            status=int(getattr(resp, "status_code", 0) or 0),
            reason=str(getattr(resp, "reason_phrase", None) or getattr(resp, "reason", None) or ""),
            http_version=_version(resp), response_headers=_pares(getattr(resp, "headers", None)),
            client=cliente, request_headers_complete=(cliente == "httpx"),
            hops=list(getattr(traza, "urls", []) or [])[:-1],
            secret_headers=[str(x).lower() for x in (getattr(traza, "secret_headers", None) or [])
                            if isinstance(x, str)])
    except Exception:  # noqa: BLE001 — la evidencia WARC es best-effort: sin forma reconocible, no hay intercambio
        return None


def _censurar(pares: Iterable[Tuple[str, str]], incluir: bool, censuradas: set,
              extra: Iterable[str] = ()) -> List[Tuple[str, str]]:
    secretas = set(SECRET_HEADERS) | {str(x).lower() for x in extra}
    out = []
    for k, v in pares:
        if not incluir and k.lower() in secretas:
            censuradas.add(k.lower())
            v = REDACTED
        out.append((k, v))
    return out


def _uri_publica(url: str, incluir: bool, censuradas: set) -> str:
    """``url`` sin ``usuario:clave@``: la credencial dentro de la URL es un secreto como ``Authorization`` y se tapa
    igual (``url-userinfo`` en ``WARC-Talos-Redacted``). Con ``include_secrets`` va tal cual."""
    if incluir or "@" not in (url or ""):
        return url
    p = urlsplit(url)
    if p.username is None and p.password is None:
        return url
    censuradas.add("url-userinfo")
    return urlunsplit((p.scheme, p.netloc.rsplit("@", 1)[-1], p.path, p.query, p.fragment))


def _cabeceras_respuesta(pares: List[Tuple[str, str]], n: int) -> List[Tuple[str, str]]:
    """Cuerpo DECODIFICADO: Content-Encoding/Transfer-Encoding se conservan renombrados y Content-Length = ``n``."""
    out, hubo_largo = [], False
    for k, v in pares:
        kl = k.lower()
        if kl in _DECODIFICADAS:
            out.append((f"X-Talos-Orig-{k}", v))
        elif kl == "content-length":
            hubo_largo = True
            if v.strip() != str(n):
                out.append((f"X-Talos-Orig-{k}", v))
            out.append(("Content-Length", str(n)))
        else:
            out.append((k, v))
    if not hubo_largo:
        out.append(("Content-Length", str(n)))
    return out


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass
class WarcInfo:
    path: Path
    sha256: str                 # del ARCHIVO .warc.gz (lo que se sella en la cadena)
    payload_sha256: str         # del cuerpo de la respuesta (== Evidence.sha256)
    redacted: List[str]


def write_exchange(path: "str | Path", exchange: HttpExchange, body: bytes, *,
                   include_secrets: bool = False, captured_at: Optional[datetime] = None) -> WarcInfo:
    """Escribe ``path`` (``.warc.gz``) con los registros ``request`` y ``response`` de ``exchange`` (``body`` = el
    cuerpo de la respuesta). Sin ``warcio`` → :class:`WarcUnavailableError` (no se escribe nada)."""
    require()
    from warcio.statusandheaders import StatusAndHeaders
    from warcio.warcwriter import WARCWriter

    p = Path(path)
    ts = (captured_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    fecha = ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond:06d}Z"
    censuradas: set = set()
    body = bytes(body or b"")
    partes = urlsplit(exchange.url)
    destino = (partes.path or "/") + (f"?{partes.query}" if partes.query else "")
    req_h = _censurar(exchange.request_headers, include_secrets, censuradas, exchange.secret_headers)
    if not any(k.lower() == "host" for k, _ in req_h) and partes.netloc:
        req_h.insert(0, ("Host", partes.netloc.rsplit("@", 1)[-1]))
    resp_h = _cabeceras_respuesta(_censurar(exchange.response_headers, include_secrets, censuradas,
                                            exchange.secret_headers), len(body))
    uri = _uri_publica(exchange.url, include_secrets, censuradas)
    saltos = [_uri_publica(h, include_secrets, censuradas) for h in exchange.hops]
    http_req = StatusAndHeaders(f"{exchange.method} {destino} HTTP/1.1", req_h, is_http_request=True)
    http_resp = StatusAndHeaders(f"{exchange.status} {exchange.reason}".strip(), resp_h, protocol="HTTP/1.1")
    comunes = {"WARC-Date": fecha}
    if exchange.http_version not in ("HTTP/1.0", "HTTP/1.1"):
        comunes["WARC-Protocol"] = exchange.http_version.lower().replace("http/", "h").replace("h2.0", "h2")
    if censuradas:
        comunes["WARC-Talos-Redacted"] = ", ".join(sorted(censuradas))
    if exchange.client:
        comunes["WARC-Talos-Client"] = exchange.client
    if saltos:
        comunes["WARC-Talos-Hops"] = " ".join(saltos)

    def _registro(writer, tipo, http_headers, payload, extra):
        http_headers.compute_headers_buffer()
        bloque = http_headers.headers_buff + payload
        cab = dict(comunes, **extra)
        cab["WARC-Block-Digest"] = _sha(bloque)
        cab["WARC-Payload-Digest"] = _sha(payload)
        return writer.create_warc_record(uri, tipo, payload=io.BytesIO(payload), length=len(payload),
                                         http_headers=http_headers, warc_headers_dict=cab)

    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "wb") as fh:
        w = WARCWriter(fh, gzip=True, warc_version="WARC/1.1")
        resp_rec = _registro(w, "response", http_resp, body, {})
        rid = resp_rec.rec_headers.get_header("WARC-Record-ID")
        req_rec = _registro(w, "request", http_req, exchange.request_body or b"", {
            "WARC-Concurrent-To": rid,
            "WARC-Talos-Request-Headers": "complete" if exchange.request_headers_complete else "partial"})
        w.write_record(resp_rec)
        w.write_record(req_rec)
    tmp.replace(p)
    data = p.read_bytes()
    return WarcInfo(path=p, sha256=hashlib.sha256(data).hexdigest(),
                    payload_sha256=hashlib.sha256(body).hexdigest(), redacted=sorted(censuradas))


# --------------------------------------------------------------------------------------------------------------
# Vía del NAVEGADOR: RECONSTRUCCIÓN del documento principal (y su cadena de redirecciones) desde Playwright.
# Chromium no expone los bytes del cable: lo que se escribe es lo que Playwright informa (método, URL, cabeceras de
# ``all_headers()``/``headers_array()``, estado y ``body()`` decodificado). Cada registro lleva ``Talos-Capture:
# browser`` y el ``warcinfo`` lo dice; NO es una captura cruda. El ``WARC-Payload-Digest`` de la respuesta final es
# el del cuerpo de RED, que NO coincide con ``Evidence.sha256`` (esa es del DOM serializado por ``page.content()``).

CAPTURE_BROWSER = "browser"
XHR_TIPOS = ("xhr", "fetch")
XHR_MAX = 50                       # topes por defecto de Config.evidence_warc_xhr (número, cuerpo, total)
XHR_BODY_MAX = 1 << 20
XHR_TOTAL_MAX = 8 << 20


class _Intercambios(list):
    """Lista de ``(HttpExchange, cuerpo)`` con el conteo de XHR que no cupieron (``xhr_omitidos``) para el warcinfo."""
    xhr_omitidos = 0


class NavRecorder:
    """Se instala en una ``page`` (``install``) ANTES de navegar y guarda la última respuesta de navegación del marco
    principal. El handler solo toma referencias (nada de leer el cuerpo ahí); :meth:`exchanges` materializa la cadena
    después, desde el hilo principal. Best-effort: nunca rompe la página."""

    def __init__(self, include_secrets: bool = False, secrets: Iterable[str] = (), *, xhr: bool = False,
                 xhr_max: int = XHR_MAX, xhr_body_max: int = XHR_BODY_MAX, xhr_total_max: int = XHR_TOTAL_MAX):
        self.include_secrets = bool(include_secrets)
        self.xhr = bool(xhr)                 # opt-in (Config.evidence_warc_xhr): también los XHR/fetch de la página
        self.xhr_max, self.xhr_body_max, self.xhr_total_max = int(xhr_max), int(xhr_body_max), int(xhr_total_max)
        self._xhr: List[Any] = []            # referencias (Response); los cuerpos se leen después, en exchanges()
        self._xhr_omitidos = 0
        self.secrets = list(secrets or ())   # valores DECLARADOS (Config.secret_params): se tapan en URL/cabeceras/cuerpo
        self._last: Any = None
        self._page: Any = None
        self._crudo: Optional["RawSink"] = None   # con el proxy MITM del contexto (evidence_warc_raw), ver install

    def install(self, page: Any) -> "NavRecorder":
        self._page = page
        try:                        # Config.evidence_warc_raw: el contexto sale por el proxy MITM (talos.mitm)
            mitm = getattr(page.context, "talos_mitm", None)
        except Exception:  # noqa: BLE001
            mitm = None
        if getattr(type(mitm), "es_mitm_talos", False) and self._crudo is None:     # un doble (Mock) no cuenta
            sink = self._crudo = RawSink(self.include_secrets, self.secrets)
            mitm.subscribe(sink)

            def _soltar(*_a, _m=mitm, _s=sink) -> None:      # una página cerrada deja de juntar (lo junto queda)
                _m.unsubscribe(_s)
            try:
                page.on("close", _soltar)
            except Exception:  # noqa: BLE001
                pass
        try:
            page.on("response", self._on)
            page._talos_warc = self
        except Exception:  # noqa: BLE001 — sin page.on utilizable no hay WARC de navegador (la evidencia sigue)
            pass
        return self

    def _on(self, response: Any) -> None:
        try:
            req = response.request
            if self.xhr and self._crudo is None and req.resource_type in XHR_TIPOS:
                if len(self._xhr) < self.xhr_max:
                    self._xhr.append(response)
                else:
                    self._xhr_omitidos += 1
                return
            if req.is_navigation_request() and req.frame == self._page.main_frame:
                self._last = response
        except Exception:  # noqa: BLE001
            pass

    def _intercambio(self, req: Any, r: Any, cuerpo: bytes, kind: str = "", warning: str = "") -> HttpExchange:
        try:
            post = req.post_data_buffer
        except Exception:  # noqa: BLE001
            post = None
        try:
            cab_req = list(dict(req.all_headers()).items())
        except Exception:  # noqa: BLE001
            cab_req = list(dict(req.headers).items())
        try:
            cab_resp = [(h["name"], h["value"]) for h in r.headers_array()]
        except Exception:  # noqa: BLE001
            cab_resp = list(dict(r.headers).items())
        url, post = str(req.url), bytes(post or b"")
        if self.secrets:                              # el cuerpo de la RESPUESTA es la página/el dato: no se toca
            from .secretos import tapar
            url, post, cab_req, cab_resp = (tapar(url, self.secrets), tapar(post, self.secrets),
                                            tapar(cab_req, self.secrets), tapar(cab_resp, self.secrets))
        return HttpExchange(
            method=str(req.method or "GET").upper(), url=url, request_headers=cab_req,
            request_body=post, status=int(r.status or 0),
            reason=str(getattr(r, "status_text", "") or ""), response_headers=cab_resp,
            client="playwright-chromium", request_headers_complete=True, kind=kind, warning=warning)

    def exchanges(self) -> List[Tuple[HttpExchange, bytes]]:
        """[(intercambio, cuerpo)] de la cadena, del primer salto al documento final, y después los XHR/fetch si
        ``xhr``. [] si no hay respuesta de documento. Con el proxy MITM (``evidence_warc_raw``): los intercambios CRUDOS
        del contexto (:class:`RawExchanges`)."""
        resp = self._last
        crudo = self._crudo
        if crudo is not None:
            out = crudo.snapshot()
            try:
                out.documento = str(resp.url) if resp is not None else None
            except Exception:  # noqa: BLE001
                out.documento = None
            if out.documento and self.secrets:
                from .secretos import tapar
                out.documento = tapar(out.documento, self.secrets)
            return out
        if resp is None:
            return _Intercambios()
        cadena = []
        req = resp.request
        while req is not None:
            cadena.append(req)
            req = req.redirected_from
        cadena.reverse()
        out = _Intercambios()
        for i, req in enumerate(cadena):
            final = i == len(cadena) - 1
            r = resp if final else req.response()
            if r is None:
                continue
            try:
                cuerpo = r.body() if final else b""       # el cuerpo de una redirección no se expone
            except Exception:  # noqa: BLE001
                cuerpo = b""
            out.append((self._intercambio(req, r, cuerpo), cuerpo))
        total, omitidos = 0, self._xhr_omitidos
        for r in self._xhr:                               # materializa aquí, nunca en el manejador
            try:
                req = r.request
                kind = str(req.resource_type)
                aviso, cuerpo = "", b""
                try:
                    largo = int(dict(r.headers).get("content-length", "0") or 0)
                except Exception:  # noqa: BLE001
                    largo = 0
                if largo > self.xhr_body_max:
                    aviso = f"cuerpo omitido: {largo} bytes superan el tope por cuerpo ({self.xhr_body_max})"
                else:
                    try:
                        cuerpo = r.body()
                    except Exception as e:  # noqa: BLE001 — redirección, cancelada o ya no disponible
                        aviso = f"cuerpo omitido: no se pudo leer ({type(e).__name__})"
                    if not aviso and len(cuerpo) > self.xhr_body_max:
                        aviso = f"cuerpo omitido: {len(cuerpo)} bytes superan el tope por cuerpo ({self.xhr_body_max})"
                    elif not aviso and total + len(cuerpo) > self.xhr_total_max:
                        aviso = f"cuerpo omitido: supera el tope total de cuerpos ({self.xhr_total_max})"
                    if aviso:
                        cuerpo = b""
                total += len(cuerpo)
                out.append((self._intercambio(req, r, cuerpo, kind, aviso), cuerpo))
            except Exception:  # noqa: BLE001 — un XHR ilegible no tumba el resto: se cuenta como omitido
                omitidos += 1
        out.xhr_omitidos = omitidos
        return out


def write_browser_exchanges(path: "str | Path", exchanges: List[Tuple[HttpExchange, bytes]], *,
                            include_secrets: bool = False, captured_at: Optional[datetime] = None) -> WarcInfo:
    """Escribe ``path`` (``.warc.gz``): un ``warcinfo`` que declara la reconstrucción y, por salto, ``response`` +
    ``request`` enlazados, todos con la cabecera ``Talos-Capture: browser``. Sin ``warcio`` → WarcUnavailableError.
    Con intercambios CRUDOS (:class:`RawExchanges`, del proxy MITM) escribe :func:`write_raw_exchanges`."""
    require()
    if isinstance(exchanges, RawExchanges):
        return write_raw_exchanges(path, exchanges, captured_at=captured_at)
    if not exchanges:
        raise ValueError("sin intercambios de navegador que escribir")
    from warcio.statusandheaders import StatusAndHeaders
    from warcio.warcwriter import WARCWriter

    p = Path(path)
    ts = (captured_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    fecha = ts.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts.microsecond:06d}Z"
    censuradas: set = set()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    cuerpo_final = b""
    xhr_omit = int(getattr(exchanges, "xhr_omitidos", 0) or 0)
    n_xhr = sum(1 for e, _ in exchanges if e.kind)
    nota = ""
    if n_xhr or xhr_omit:
        nota = (f" Incluye {n_xhr} XHR/fetch de la pagina (Talos-Resource-Type); {xhr_omit} no entraron por los topes "
                "o por ilegibles; los registros sin cuerpo llevan WARC-Talos-Warning.")
    with open(tmp, "wb") as fh:
        w = WARCWriter(fh, gzip=True, warc_version="WARC/1.1")
        info = w.create_warcinfo_record(p.name, {
            "software": "TalosBrowser", "format": "WARC File Format 1.1",
            "description": ("RECONSTRUCCION desde Playwright/Chromium de la via del navegador: documento principal y "
                            "redirecciones. NO son los bytes del cable (Chromium no los expone); cuerpo decodificado." + nota),
            "talos-capture": CAPTURE_BROWSER})
        info.rec_headers.replace_header("WARC-Date", fecha)
        info.rec_headers.add_header("Talos-Capture", CAPTURE_BROWSER)
        w.write_record(info)
        for exch, body in exchanges:
            body = bytes(body or b"")
            if not exch.kind:
                cuerpo_final = body
            partes = urlsplit(exch.url)
            destino = (partes.path or "/") + (f"?{partes.query}" if partes.query else "")
            req_h = _censurar(exch.request_headers, include_secrets, censuradas)
            if not any(k.lower() == "host" for k, _ in req_h) and partes.netloc:
                req_h.insert(0, ("Host", partes.netloc.rsplit("@", 1)[-1]))
            resp_h = _cabeceras_respuesta(_censurar(exch.response_headers, include_secrets, censuradas), len(body))
            http_req = StatusAndHeaders(f"{exch.method} {destino} HTTP/1.1", req_h, is_http_request=True)
            http_resp = StatusAndHeaders(f"{exch.status} {exch.reason}".strip(), resp_h, protocol="HTTP/1.1")
            comunes = {"WARC-Date": fecha, "Talos-Capture": CAPTURE_BROWSER, "WARC-Talos-Client": exch.client}
            if exch.kind:
                comunes["Talos-Resource-Type"] = exch.kind
            if exch.warning:
                comunes["WARC-Talos-Warning"] = exch.warning

            uri = _uri_publica(exch.url, include_secrets, censuradas)

            def _reg(tipo, http_headers, payload, extra, _u=uri, _c=comunes):
                http_headers.compute_headers_buffer()
                cab = dict(_c, **extra)
                cab["WARC-Block-Digest"] = _sha(http_headers.headers_buff + payload)
                cab["WARC-Payload-Digest"] = _sha(payload)
                return w.create_warc_record(_u, tipo, payload=io.BytesIO(payload), length=len(payload),
                                            http_headers=http_headers, warc_headers_dict=cab)

            resp_rec = _reg("response", http_resp, body, {})
            req_rec = _reg("request", http_req, exch.request_body or b"", {
                "WARC-Concurrent-To": resp_rec.rec_headers.get_header("WARC-Record-ID"),
                "WARC-Talos-Request-Headers": "complete"})
            w.write_record(resp_rec)
            w.write_record(req_rec)
    tmp.replace(p)
    return WarcInfo(path=p, sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                    payload_sha256=hashlib.sha256(cuerpo_final).hexdigest(), redacted=sorted(censuradas))


# --------------------------------------------------------------------------------------------------------------
# Vía del navegador, modo CRUDO (opt-in ``Config.evidence_warc_raw``): el contexto sale por el proxy MITM local de
# Talos (:mod:`talos.mitm`), que ve cada petición y respuesta HTTP/1.1 tal como viajan dentro del TLS entre el proxy y
# el servidor. Cada registro lleva ``Talos-Capture: raw``; el bloque es la cabeza y el cuerpo TAL COMO VIAJARON (con su
# ``Transfer-Encoding`` y su ``Content-Encoding``), salvo los valores censurados de las cabeceras secretas y, en la
# petición, los valores de ``secret_params``. El cuerpo de la RESPUESTA no se toca (es la página o el dato).

CAPTURE_RAW = "raw"
RAW_MAX = 200                      # topes por registrador (Config.evidence_warc_raw): intercambios, cuerpo, total
RAW_BODY_MAX = 1 << 20
RAW_TOTAL_MAX = 8 << 20


@dataclass
class RawExchange:
    """Un intercambio HTTP/1.1 crudo visto por el proxy MITM (datos puros, sin warcio)."""
    url: str
    method: str
    request_head: bytes                    # línea de petición + cabeceras + línea vacía, como viajó al servidor
    request_body: bytes = b""              # el cuerpo como viajó (hasta el tope de lo que se guarda)
    request_body_len: int = 0              # bytes del cuerpo que viajaron en total
    response_head: bytes = b""
    response_body: bytes = b""
    response_body_len: int = 0
    response_full_sha256: str = ""         # sha256 de TODO el cuerpo de la respuesta que viajó (también lo no guardado)
    status: int = 0
    ip: Optional[str] = None               # la IP a la que conectó el proxy (None si la resolvió un proxy de salida)
    started_at: Optional[datetime] = None
    tls: Optional[dict] = None             # versión, cifrado, sha256 del certificado del servidor, verified
    websocket: bool = False
    complete: bool = True                  # False: la conexión se cortó antes del fin del cuerpo de la respuesta
    request_truncated: bool = False
    response_truncated: bool = False
    redacted: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


class RawExchanges(list):
    """Lista de :class:`RawExchange` de un registrador, con los omitidos por los topes y la URL del documento."""
    omitidos = 0
    documento: Optional[str] = None


def _censurar_cabeza(cabeza: bytes, incluir: bool, secretos: List[str], censuradas: set) -> bytes:
    """La cabeza cruda con los VALORES de :data:`SECRET_HEADERS` reemplazados (también sus líneas de continuación) y,
    con ``secretos``, sus valores tapados (``secret_params``). El resto de los bytes queda igual.
    ``Proxy-Authorization`` (la credencial del proxy de salida, no del sitio) se censura también con ``incluir``."""
    nombres = ("proxy-authorization",) if incluir else SECRET_HEADERS
    out, tapada = [], False
    for i, ln in enumerate(cabeza.split(b"\n")):
        fin = b"\r" if ln.endswith(b"\r") else b""
        texto = ln[:-1] if fin else ln
        if i > 0 and texto[:1] in (b" ", b"\t") and tapada:               # continuación (obs-fold) de una secreta
            ln = b" " + REDACTED.encode("ascii") + fin
        elif i > 0 and b":" in texto:
            nombre = texto.split(b":", 1)[0]
            clave = nombre.strip().lower().decode("latin-1")
            tapada = clave in nombres
            if tapada:
                censuradas.add(clave)
                ln = nombre + b": " + REDACTED.encode("ascii") + fin
        else:
            tapada = False
        out.append(ln)
    cabeza = b"\n".join(out)
    if secretos:
        from .secretos import tapar
        nueva = tapar(cabeza, secretos)
        if nueva != cabeza:
            censuradas.add("secret_params")
        cabeza = nueva
    return cabeza


class RawSink:
    """Registrador de intercambios crudos de un proxy MITM (uno por página con ``NavRecorder``). Censura AL RECIBIR
    (lo guardado ya va censurado) y aplica los topes: ``max_n`` intercambios (los demás se cuentan en
    ``omitidos``), ``body_max`` bytes por cuerpo (lo demás se corta: ``WARC-Truncated: length``) y ``total_max`` de
    cuerpos en total (lo que no cabe va sin cuerpo y con aviso). Seguro entre hilos: lo llaman los del proxy."""

    def __init__(self, include_secrets: bool = False, secrets: Iterable[str] = (), *, max_n: int = RAW_MAX,
                 body_max: int = RAW_BODY_MAX, total_max: int = RAW_TOTAL_MAX):
        import threading
        self.include_secrets = bool(include_secrets)
        self.secrets = list(secrets or ())
        self.max_n, self.body_max, self.total_max = int(max_n), int(body_max), int(total_max)
        self._items: List[RawExchange] = []
        self._total = 0
        self.omitidos = 0
        self._mu = threading.Lock()

    def wants(self) -> bool:
        """¿Guardaría los cuerpos de un intercambio más? (si no, el proxy no los junta)."""
        with self._mu:
            return len(self._items) < self.max_n and self._total < self.total_max

    def add(self, ex: RawExchange) -> None:
        with self._mu:
            if len(self._items) >= self.max_n:
                self.omitidos += 1
                return
        censuradas: set = set()
        req_head = _censurar_cabeza(ex.request_head, self.include_secrets, self.secrets, censuradas)
        resp_head = _censurar_cabeza(ex.response_head, self.include_secrets, self.secrets, censuradas)
        url, req_body = ex.url, bytes(ex.request_body or b"")
        req_trunc = ex.request_truncated or ex.request_body_len > len(req_body)
        if self.secrets:
            from .secretos import tapar
            url2, cuerpo2 = tapar(url, self.secrets), tapar(req_body, self.secrets)
            if (url2, cuerpo2) != (url, req_body):
                censuradas.add("secret_params")
            url, req_body = url2, cuerpo2
        resp_body = bytes(ex.response_body or b"")
        resp_trunc = ex.response_truncated or ex.response_body_len > len(resp_body)
        if len(req_body) > self.body_max:              # el proxy junta un margen para tapar antes de cortar
            req_body, req_trunc = req_body[:self.body_max], True
        if len(resp_body) > self.body_max:
            resp_body, resp_trunc = resp_body[:self.body_max], True
        avisos = list(ex.warnings)
        with self._mu:
            if len(self._items) >= self.max_n:
                self.omitidos += 1
                return
            if self._total + len(req_body) + len(resp_body) > self.total_max:
                if req_body or resp_body:
                    avisos.append(f"cuerpos omitidos: superan el tope total de cuerpos ({self.total_max})")
                req_trunc = req_trunc or ex.request_body_len > 0
                resp_trunc = resp_trunc or ex.response_body_len > 0
                req_body = resp_body = b""
            self._total += len(req_body) + len(resp_body)
            self._items.append(RawExchange(
                url=url, method=ex.method, request_head=req_head, request_body=req_body,
                request_body_len=ex.request_body_len, response_head=resp_head, response_body=resp_body,
                response_body_len=ex.response_body_len, response_full_sha256=ex.response_full_sha256,
                status=ex.status, ip=ex.ip, started_at=ex.started_at, tls=dict(ex.tls) if ex.tls else None,
                websocket=ex.websocket, complete=ex.complete, request_truncated=req_trunc,
                response_truncated=resp_trunc, redacted=sorted(censuradas), warnings=avisos))

    def snapshot(self) -> RawExchanges:
        with self._mu:
            out = RawExchanges(self._items)
            out.omitidos = self.omitidos
        return out


def write_raw_exchanges(path: "str | Path", crudos: RawExchanges, *,
                        captured_at: Optional[datetime] = None) -> WarcInfo:
    """Escribe ``path`` (``.warc.gz``): un ``warcinfo`` que declara la captura cruda y, por intercambio, ``response``
    + ``request`` enlazados con ``Talos-Capture: raw``, ``WARC-IP-Address`` (si se conoce), ``WARC-Protocol``/
    ``WARC-Cipher-Suite`` y el sha256 del certificado del servidor. El bloque es la cabeza + el cuerpo como viajaron
    (ya censurados por :class:`RawSink`); ``WARC-Payload-Digest`` es el sha256 de los bytes del cuerpo tal como están
    en el bloque (con su ``chunked`` y su gzip: así lo verifica ``warcio``). Sin ``warcio`` → WarcUnavailableError."""
    require()
    if not crudos:
        raise ValueError("sin intercambios crudos que escribir")
    from warcio.recordloader import ArcWarcRecord
    from warcio.statusandheaders import StatusAndHeaders
    from warcio.warcwriter import WARCWriter

    p = Path(path)
    ts = (captured_at or datetime.now(timezone.utc)).astimezone(timezone.utc)

    def _fecha(t: Optional[datetime]) -> str:
        t = (t or ts).astimezone(timezone.utc)
        return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z"

    principal = -1                                   # el último intercambio del documento principal (si se sabe)
    if crudos.documento:
        for i, ex in enumerate(crudos):
            if ex.url == crudos.documento and ex.method == "GET":
                principal = i
    redactadas: set = set()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    cuerpo_principal = b""
    with open(tmp, "wb") as fh:
        w = WARCWriter(fh, gzip=True, warc_version="WARC/1.1")
        info = w.create_warcinfo_record(p.name, {
            "software": "TalosBrowser", "format": "WARC File Format 1.1",
            "description": ("CAPTURA CRUDA de la via del navegador: cada peticion y respuesta HTTP/1.1 tal como viajo "
                            "entre el proxy local de Talos (MITM) y el servidor, dentro del TLS. Los valores de las "
                            "cabeceras secretas van censurados (WARC-Talos-Redacted); el cuerpo de la respuesta va "
                            "intacto, con su Transfer-Encoding y su Content-Encoding. El navegador hablo HTTP/1.1 con el "
                            "proxy (sin HTTP/2); de un WebSocket solo va el handshake. "
                            f"{len(crudos)} intercambios; {int(crudos.omitidos or 0)} no entraron por los topes."),
            "talos-capture": CAPTURE_RAW})
        info.rec_headers.replace_header("WARC-Date", _fecha(ts))
        info.rec_headers.add_header("Talos-Capture", CAPTURE_RAW)
        w.write_record(info)
        for i, ex in enumerate(crudos):
            redactadas.update(ex.redacted)
            comunes = [("WARC-Date", _fecha(ex.started_at)), ("WARC-Target-URI", ex.url),
                       ("Talos-Capture", CAPTURE_RAW), ("WARC-Talos-Client", "playwright-chromium+talos-mitm"),
                       ("WARC-Protocol", "http/1.1")]
            if ex.ip:
                comunes.append(("WARC-IP-Address", ex.ip))
            if ex.tls:
                if ex.tls.get("version"):
                    comunes.append(("WARC-Protocol", str(ex.tls["version"]).lower().replace("tlsv", "tls/")))
                if ex.tls.get("cipher"):
                    comunes.append(("WARC-Cipher-Suite", str(ex.tls["cipher"])))
                if ex.tls.get("cert_sha256"):
                    comunes.append(("WARC-Talos-TLS-Cert-SHA256", str(ex.tls["cert_sha256"])))
                comunes.append(("WARC-Talos-TLS-Verified", "true" if ex.tls.get("verified") else "false"))
            if ex.redacted:
                comunes.append(("WARC-Talos-Redacted", ", ".join(ex.redacted)))
            if ex.websocket:
                comunes.append(("Talos-Resource-Type", "websocket"))
            for a in ex.warnings:
                comunes.append(("WARC-Talos-Warning", a))
            if i == principal:
                comunes.append(("Talos-Main-Document", "true"))
                cuerpo_principal = ex.response_body

            def _reg(tipo, cabeza, cuerpo, extra, _c=comunes):
                bloque = bytes(cabeza) + bytes(cuerpo)
                tipo_mime = f"application/http; msgtype={tipo}"
                cab = StatusAndHeaders("", [("WARC-Type", tipo), ("WARC-Record-ID", w._make_warc_id())] + list(_c)
                                       + list(extra) + [("WARC-Block-Digest", _sha(bloque)),
                                                        ("WARC-Payload-Digest", _sha(bytes(cuerpo))),
                                                        ("Content-Type", tipo_mime)], protocol="WARC/1.1")
                return ArcWarcRecord("warc", tipo, cab, io.BytesIO(bloque), None, tipo_mime, len(bloque))

            extra_resp = []
            if ex.response_truncated:
                extra_resp += [("WARC-Truncated", "length"), ("WARC-Talos-Original-Length", str(ex.response_body_len))]
            if not ex.complete:
                extra_resp.append(("WARC-Talos-Warning", "la conexion se corto antes del fin del cuerpo"))
            if ex.response_full_sha256:
                extra_resp.append(("WARC-Talos-Full-Payload-Digest", "sha256:" + ex.response_full_sha256))
            resp_rec = _reg("response", ex.response_head, ex.response_body, extra_resp)
            extra_req = [("WARC-Concurrent-To", resp_rec.rec_headers.get_header("WARC-Record-ID"))]
            if ex.request_truncated:
                extra_req += [("WARC-Truncated", "length"), ("WARC-Talos-Original-Length", str(ex.request_body_len))]
            req_rec = _reg("request", ex.request_head, ex.request_body, extra_req)
            w.write_record(resp_rec)
            w.write_record(req_rec)
    tmp.replace(p)
    return WarcInfo(path=p, sha256=hashlib.sha256(p.read_bytes()).hexdigest(),
                    payload_sha256=hashlib.sha256(cuerpo_principal).hexdigest(), redacted=sorted(redactadas))
