"""Sellado de tiempo RFC 3161 para el registro de evidencia (:mod:`talos.provenance`). Opt-in, extra ``[tsa]``.

Una Autoridad de Sellado de Tiempo (TSA) firma ``(hash, genTime, nonce)``. Pedirle un token sobre el
``entry_hash`` de la CABEZA de la cadena demuestra, a un tercero que confíe en esa TSA, que esa entrada —y por los
enlaces ``prev`` todas las anteriores— ya existía en ``genTime``. No depende del reloj local del operador.

Lo que se le manda a la TSA es el canónico de la entrada (el mismo que se hashea y se firma): la TSA lo resume
con SHA-256, así que el ``messageImprint`` del token ES el ``entry_hash`` de la entrada sellada.

Qué NO hace: no consulta revocación (CRL/OCSP) del certificado de la TSA; no confía en ningún certificado que venga
DENTRO del token (solo sirven para armar la cadena hasta una raíz que quien verifica pasa explícitamente).

Biblioteca: ``rfc3161-client`` (Apache-2.0, Trail of Bits) >= 1.0.6, que corrige CVE-2026-33753. Import perezoso:
sin ella Talos funciona igual y solo falla, con un mensaje claro, quien pide sellar o verificar sellos."""
from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

from .provenance import ProvenanceError

MIN_VERSION = (1, 0, 6)                 # CVE-2026-33753 corregido en 1.0.6
CONTENT_TYPE_QUERY = "application/timestamp-query"
SHA256_OID = "2.16.840.1.101.3.4.2.1"
_MAX_TSR_BYTES = 256 * 1024             # una respuesta TSA real pesa 1-8 KB; más que esto no se acepta
_INSTALAR = "pip install 'talosbrowser[tsa] @ git+https://github.com/talos-browser/talosbrowser'  (rfc3161-client>=1.0.6)"


class TimestampError(ProvenanceError):
    """La TSA no respondió, respondió algo inválido, o falta la dependencia."""


class TimestampUnavailableError(TimestampError):
    """Falta el extra opcional ``[tsa]`` (``rfc3161-client`` >= 1.0.6)."""


def _version_tuple(v: str) -> Tuple[int, ...]:
    partes = []
    for p in v.split(".")[:3]:
        m = re.match(r"\d+", p)
        partes.append(int(m.group(0)) if m else 0)
    return tuple(partes)


def require():
    """Devuelve el módulo ``rfc3161_client`` o lanza :class:`TimestampUnavailableError` con cómo instalarlo."""
    try:
        import rfc3161_client
    except ImportError as e:
        raise TimestampUnavailableError(f"el sellado de tiempo RFC 3161 requiere el extra opcional [tsa]: "
                                        f"{_INSTALAR}. Falta: {e}") from e
    try:
        from importlib.metadata import version
        v = version("rfc3161-client")
    except Exception:  # noqa: BLE001 — instalado sin metadatos (vendorizado): no se puede comprobar la versión
        v = getattr(rfc3161_client, "__version__", "")
    if v and _version_tuple(v) < MIN_VERSION:
        raise TimestampUnavailableError(f"rfc3161-client {v} es vulnerable (CVE-2026-33753); se exige >= 1.0.6: "
                                        f"{_INSTALAR}")
    return rfc3161_client


# ---- errores sin secretos ----------------------------------------------------------------------------------
_CREDENCIALES_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]*@")


def safe_error(exc: BaseException, limite: int = 200) -> str:
    """Texto de un error apto para el registro y los logs: tipo + mensaje corto, sin ``usuario:clave@`` de URLs
    (un error de proxy puede citar la URL del proxy con sus credenciales)."""
    msg = _CREDENCIALES_URL.sub(r"\1***@", str(exc))
    return f"{type(exc).__name__}: {msg}"[:limite]


# ---- DER: orden del SET OF certificates ---------------------------------------------------------------------
def _tlv(buf: bytes, i: int) -> Tuple[int, int, int]:
    """(tag, inicio del contenido, fin) del TLV DER que empieza en ``i``. Solo longitudes definidas."""
    if i + 2 > len(buf):
        raise ValueError("DER truncado")
    tag, n = buf[i], buf[i + 1]
    if tag & 0x1F == 0x1F:
        raise ValueError("tag DER de varios bytes no esperado aquí")
    j = i + 2
    if n & 0x80:
        k = n & 0x7F
        if k == 0 or k > 4 or j + k > len(buf):
            raise ValueError("longitud DER indefinida o inválida")
        n = int.from_bytes(buf[j:j + k], "big")
        j += k
    if j + n > len(buf):
        raise ValueError("DER truncado")
    return tag, j, j + n


def _hijos(buf: bytes, ini: int, fin: int) -> List[Tuple[int, int, int, int]]:
    out, i = [], ini
    while i < fin:
        tag, c0, c1 = _tlv(buf, i)
        out.append((tag, i, c0, c1))
        i = c1
    if i != fin:
        raise ValueError("DER desalineado")
    return out


def sort_certificate_set(der: bytes) -> Optional[bytes]:
    """La misma TimeStampResp con el ``SET OF`` de ``SignedData.certificates`` en orden DER (X.690 11.6).

    Hay TSAs reales que lo emiten desordenado (la de DigiCert en la prueba de 2026-10-20; también ``openssl ts
    -reply``) y ``rfc3161-client`` lo rechaza (``InvalidSetOrdering``). Ese conjunto NO entra en la firma CMS (que
    cubre el TSTInfo por ``signedAttrs``): reordenarlo no cambia lo firmado ni ninguna longitud. Se usa solo para
    PARSEAR y verificar; lo que se guarda es siempre la respuesta original de la TSA. ``None`` si no hay nada que
    reordenar o la estructura no es la esperada."""
    try:
        t, a0, a1 = _tlv(der, 0)                              # TimeStampResp
        if t != 0x30 or a1 != len(der):
            return None
        hijos = _hijos(der, a0, a1)
        if len(hijos) < 2 or hijos[1][0] != 0x30:              # sin timeStampToken
            return None
        ci = _hijos(der, hijos[1][2], hijos[1][3])             # ContentInfo: OID, [0] EXPLICIT
        if len(ci) != 2 or ci[1][0] != 0xA0:
            return None
        sd = _hijos(der, ci[1][2], ci[1][3])                   # SignedData
        if len(sd) != 1 or sd[0][0] != 0x30:
            return None
        certs = [h for h in _hijos(der, sd[0][2], sd[0][3]) if h[0] == 0xA0]   # certificates [0] IMPLICIT SET OF
        if len(certs) != 1:
            return None
        _t, _i, c0, c1 = certs[0]
        elems = [der[i:f] for _tg, i, _c, f in _hijos(der, c0, c1)]
        largo = max((len(e) for e in elems), default=0)
        orden = sorted(elems, key=lambda e: e.ljust(largo, b"\0"))
        if orden == elems:
            return None
        out = der[:c0] + b"".join(orden) + der[c1:]
        return out if len(out) == len(der) else None
    except (ValueError, IndexError):
        return None


def _decode(R, raw: bytes):
    """``decode_timestamp_response`` tolerante SOLO al desorden del SET OF certificates (ver
    :func:`sort_certificate_set`); cualquier otro error de parseo se propaga."""
    try:
        return R.decode_timestamp_response(raw)
    except ValueError as e:
        if "InvalidSetOrdering" not in str(e):
            raise
        arreglada = sort_certificate_set(raw)
        if arreglada is None:
            raise
        return R.decode_timestamp_response(arreglada)


# ---- pedir un token ----------------------------------------------------------------------------------------
def default_requester(*, proxy: Optional[str] = None, require_proxy: bool = False) -> Callable:
    """El ``request`` del egreso único de Talos (:func:`talos.http.make_requester`): proxy-aware y fail-closed. Lee
    el cuerpo en streaming y corta al pasar ``_MAX_TSR_BYTES``: una respuesta gigante no llega entera a la RAM."""
    from types import SimpleNamespace

    from .http import close_response, iter_body, make_requester
    par = make_requester(proxy=proxy, require_proxy=require_proxy, stream=True)
    if par is None:
        raise TimestampError("sin cliente HTTP para hablar con la TSA (instala el extra [fast]: curl_cffi o httpx)")
    request = par[1]

    def send(method: str, url: str, **kw: Any) -> Any:
        resp = request(method, url, **kw)
        try:
            partes: List[bytes] = []
            n = 0
            if getattr(resp, "status_code", None) == 200:    # de un error no hace falta el cuerpo
                for trozo in iter_body(resp):
                    n += len(trozo)
                    if n > _MAX_TSR_BYTES:
                        raise TimestampError(f"respuesta de la TSA demasiado grande (más de {_MAX_TSR_BYTES} bytes)")
                    partes.append(trozo)
            return SimpleNamespace(status_code=getattr(resp, "status_code", None), content=b"".join(partes))
        finally:
            close_response(resp)
    return send


def request_token(canonical: bytes, url: str, *, requester: Optional[Callable] = None,
                  timeout: float = 10.0) -> dict:
    """Pide a la TSA de ``url`` un token sobre ``canonical`` (resumido con SHA-256 por la biblioteca).

    Devuelve ``{"tsr": <respuesta DER en base64>, "nonce": "<entero en texto>", "gen_time": ISO-8601}``. Antes de
    devolver comprueba lo que la TSA no puede negociar: estado GRANTED, imprint == sha256(canonical) con SHA-256, y
    el mismo nonce que se mandó. NO comprueba la firma (eso exige una raíz de confianza: :func:`verify_token`).
    Cualquier fallo → :class:`TimestampError`."""
    R = require()
    req = (R.TimestampRequestBuilder().hash_algorithm(R.HashAlgorithm.SHA256).data(canonical)
           .nonce(nonce=True).cert_request(cert_request=True).build())
    send = requester or default_requester()
    try:
        resp = send("POST", url, timeout=timeout, body=req.as_bytes(), content_type=CONTENT_TYPE_QUERY,
                    headers={"Accept": "application/timestamp-reply"})
    except TimestampError:
        raise
    except Exception as e:  # noqa: BLE001 — red caída, timeout, egreso bloqueado
        raise TimestampError(f"la TSA no respondió: {safe_error(e)}") from None
    status = getattr(resp, "status_code", None)
    raw = getattr(resp, "content", b"") or b""
    if status != 200:
        raise TimestampError(f"la TSA respondió HTTP {status}")
    if len(raw) > _MAX_TSR_BYTES:
        raise TimestampError(f"respuesta de la TSA demasiado grande ({len(raw)} bytes)")
    try:
        tsr = _decode(R, bytes(raw))
    except Exception as e:  # noqa: BLE001
        raise TimestampError(f"respuesta de la TSA ilegible: {safe_error(e)}") from None
    if int(tsr.status) != 0:                           # solo GRANTED (el verificador tampoco acepta otro)
        raise TimestampError(f"la TSA rechazó la petición (PKIStatus {tsr.status})")
    info = tsr.tst_info
    imprint = info.message_imprint
    if imprint.hash_algorithm.dotted_string != SHA256_OID or imprint.message != hashlib.sha256(canonical).digest():
        raise TimestampError("la TSA selló otro hash (imprint distinto del pedido)")
    if req.nonce is None or info.nonce != req.nonce:
        raise TimestampError("la TSA devolvió otro nonce (respuesta reutilizada o ajena)")
    return {"tsr": base64.b64encode(bytes(raw)).decode("ascii"), "nonce": str(req.nonce),
            "gen_time": _iso(info.gen_time)}


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


# ---- almacén de confianza ----------------------------------------------------------------------------------
_PEM_CERT = re.compile(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", re.S)


def _cargar_paquete(bloques: list) -> list:
    """Un paquete PEM de varias raíces (p. ej. el de ``certifi``): uno por uno, y el que ``cryptography`` no acepte
    se omite en vez de invalidar el paquete entero (medido con certifi: una raíz con número de serie no positivo da
    ``CryptographyDeprecationWarning`` hoy y será un error en una versión futura). Ninguno legible → error."""
    import warnings

    from cryptography import x509
    out: list = []
    for b in bloques:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                out.append(x509.load_pem_x509_certificate(b))
        except ValueError:
            continue
    if not out:
        raise TimestampError("ningún certificado legible en el paquete de confianza")
    return out


def load_certs(fuentes: Any) -> list:
    """Certificados X.509 de ``fuentes``: un ``x509.Certificate``, bytes PEM (uno o varios) o DER, una ruta a un
    archivo PEM/DER, o una lista de cualquiera de esas. Lo que no se pueda leer → :class:`TimestampError`."""
    from cryptography import x509
    if fuentes is None:
        return []
    if isinstance(fuentes, (list, tuple, set)):
        out: list = []
        for f in fuentes:
            out.extend(load_certs(f))
        return out
    if isinstance(fuentes, x509.Certificate):
        return [fuentes]
    if isinstance(fuentes, (str, Path)):
        try:
            fuentes = Path(fuentes).read_bytes()
        except OSError as e:
            raise TimestampError(f"no se pudo leer el certificado de confianza: {e}") from None
    if isinstance(fuentes, (bytes, bytearray)):
        data = bytes(fuentes)
        bloques = _PEM_CERT.findall(data)
        if len(bloques) > 1:
            return _cargar_paquete(bloques)
        try:
            if b"-----BEGIN" in data:
                return list(x509.load_pem_x509_certificates(data))
            return [x509.load_der_x509_certificate(data)]
        except ValueError as e:
            raise TimestampError(f"certificado de confianza ilegible: {e}") from None
    raise TimestampError(f"tipo de certificado no admitido: {type(fuentes).__name__}")


# ---- verificar un token ------------------------------------------------------------------------------------
def verify_token(tsr_b64: str, digest: bytes, *, roots: list, intermediates: Optional[list] = None,
                 nonce: Optional[int] = None) -> dict:
    """Verifica la respuesta TSA ``tsr_b64`` contra ``digest`` (32 bytes, SHA-256).

    Comprueba: estado GRANTED; firma CMS de la TSA y su cadena hasta una de ``roots`` (válida en ``genTime``),
    certificado de la TSA con EKU ``timeStamping`` crítico; imprint SHA-256 == ``digest``; ``nonce`` si se da.
    Los certificados que trae el token solo arman la cadena: la confianza sale SOLO de ``roots``/``intermediates``.

    Devuelve ``{"ok": bool, "reason": str, "gen_time": datetime|None, "accuracy_s": float, "tsa": str}``."""
    R = require()
    from rfc3161_client.errors import VerificationError
    res: dict = {"ok": False, "reason": "", "gen_time": None, "accuracy_s": 0.0, "tsa": ""}
    try:
        raw = base64.b64decode(tsr_b64, validate=True)
        tsr = _decode(R, raw)
        info = tsr.tst_info
    except Exception as e:  # noqa: BLE001 — base64 o DER inválido
        res["reason"] = f"token ilegible: {safe_error(e, 120)}"
        return res
    try:
        res["gen_time"] = info.gen_time if info.gen_time.tzinfo else info.gen_time.replace(tzinfo=timezone.utc)
        acc = info.accuracy
        if acc is not None:
            res["accuracy_s"] = float(acc.seconds or 0) + (acc.millis or 0) / 1e3 + (acc.micros or 0) / 1e6
        try:
            res["tsa"] = str(getattr(info.name, "value", "") or "")
        except Exception:  # noqa: BLE001 — sin nombre de TSA (campo opcional)
            res["tsa"] = ""
    except Exception as e:  # noqa: BLE001
        res["reason"] = f"TSTInfo ilegible: {safe_error(e, 120)}"
        return res
    if info.message_imprint.hash_algorithm.dotted_string != SHA256_OID:
        res["reason"] = "el imprint no es SHA-256"
        return res
    if info.message_imprint.message != digest:
        res["reason"] = "imprint distinto del entry_hash sellado (token de otra entrada o entrada alterada)"
        return res
    if nonce is not None and info.nonce != nonce:
        res["reason"] = "nonce del token distinto del registrado"
        return res
    if not roots:
        res["reason"] = "sin raíz de confianza para la TSA"
        return res
    b = R.VerifierBuilder(roots=list(roots), intermediates=list(intermediates or []),
                          nonce=nonce if nonce is not None else None)
    try:
        b.build().verify(tsr, digest)
    except VerificationError as e:
        texto = str(e)
        if "certificates" in texto or "pkcs7" in texto.lower():
            res["reason"] = "firma o cadena de la TSA no confiable con las raíces dadas"
        else:
            res["reason"] = f"token inválido: {texto[:160]}"
        return res
    except Exception as e:  # noqa: BLE001 — cualquier otra cosa del verificador = no verifica
        res["reason"] = f"token inválido: {safe_error(e, 160)}"
        return res
    res["ok"] = True
    return res


def tolerance(accuracy_s: float, skew_s: float) -> timedelta:
    return timedelta(seconds=max(0.0, float(accuracy_s or 0)) + max(0.0, float(skew_s or 0)))


def parse_iso(s: Any) -> Optional[datetime]:
    """``captured_at`` ISO-8601 → datetime con zona (UTC si no trae). ``None`` si no se puede leer."""
    if not isinstance(s, str) or not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


__all__: List[str] = ["TimestampError", "TimestampUnavailableError", "request_token", "verify_token",
                      "load_certs", "require", "safe_error"]
