"""OpenTelemetry OPCIONAL (``Config.otel=True`` + extra ``[otel]``): spans ``talos.run_recipe`` → ``talos.step`` →
``talos.fetch``.

Cero costo apagado: este módulo NO importa ``opentelemetry`` al cargarse; solo lo hace :func:`activar` cuando
``Config.otel`` es verdadero. Sin el paquete instalado avisa una vez y sigue sin spans. Con el flag apagado cada punto
de instrumentación es la lectura de una ``ContextVar`` y un ``nullcontext`` compartido.

Los atributos NO llevan datos sensibles: nunca valores de campos, cookies, cabeceras, query ni fragmento de URL ni
credenciales de la URL. Solo host, ruta SIN query, método, estados, contadores y tiempos (ms). Los spans los recoge
el ``TracerProvider`` global que configure quien integra (SDK/exportador a su elección).
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import re
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

log = logging.getLogger("talos.otel")

_estado: contextvars.ContextVar = contextvars.ContextVar("talos_otel", default=None)   # (tracer, módulo trace)
_NADA = contextlib.nullcontext()
_avisado = False


def activo() -> bool:
    """¿Hay spans activos en este contexto?"""
    return _estado.get() is not None


@contextlib.contextmanager
def activar(habilitado: bool):
    """Enciende los spans dentro del bloque si ``habilitado`` y ``opentelemetry-api`` está instalado."""
    global _avisado
    if not habilitado:
        yield
        return
    try:
        from opentelemetry import trace            # import perezoso: solo con el flag encendido
    except ImportError:
        if not _avisado:
            _avisado = True
            log.warning("Config.otel=True pero falta opentelemetry-api (pip install 'talosbrowser[otel] @ git+https://github.com/talos-browser/talosbrowser'): sin spans")
        yield
        return
    token = _estado.set((trace.get_tracer("talos"), trace))
    try:
        yield
    finally:
        _estado.reset(token)


def span(nombre: str, atributos: Optional[Dict[str, Any]] = None):
    """Gestor de contexto de un span (hijo del actual). Sin spans activos devuelve un ``nullcontext`` que entrega
    ``None``: quien lo usa debe tolerar ``None`` (ver :func:`poner`)."""
    st = _estado.get()
    if st is None:
        return _NADA
    return _span(st, nombre, atributos)


@contextlib.contextmanager
def _span(st, nombre: str, atributos: Optional[Dict[str, Any]]):
    tracer, trace = st
    attrs = {k: v for k, v in (atributos or {}).items() if v is not None}
    with tracer.start_as_current_span(nombre, attributes=attrs, record_exception=False,
                                      set_status_on_exception=False) as sp:
        try:
            yield sp
        except BaseException as exc:
            # solo el TIPO del error: el mensaje puede traer la URL con su query o un valor del usuario
            try:
                sp.set_status(trace.Status(trace.StatusCode.ERROR))
                sp.set_attribute("error.type", type(exc).__name__)
            except Exception:  # noqa: BLE001
                pass
            raise


def poner(sp: Any, **atributos: Any) -> None:
    """Pone atributos (descartando ``None``) en un span; tolera ``sp=None`` y jamás lanza."""
    if sp is None:
        return
    for k, v in atributos.items():
        if v is None:
            continue
        try:
            sp.set_attribute(k, v)
        except Exception:  # noqa: BLE001
            pass


_SEG_ID = re.compile(r"\d{4,}|[0-9a-fA-F]{16,}")


def url_segura(url: str) -> Dict[str, Any]:
    """Host y ruta SIN query, fragmento ni credenciales (``user:pass@``) de la URL. Los segmentos de la ruta que
    llevan un identificador (4+ dígitos seguidos, hex/uuid largo: una cédula, un NIT, un id de trámite que la receta
    pone en la ruta con ``{param}``) salen como ``{n}``: la ruta no filtra el valor de un parámetro. Un nombre en
    palabras dentro de la ruta (``/persona/juan-perez``) no se puede distinguir de una ruta fija y sí sale."""
    try:
        u = urlsplit(url or "")
        path = "/".join("{n}" if _SEG_ID.search(s) else s for s in (u.path or "/").split("/"))
        return {"server.address": u.hostname or "", "url.path": path or "/"}
    except Exception:  # noqa: BLE001
        return {}


def atributos_fetch(resp: Any) -> Dict[str, Any]:
    """Estado, saltos y tiempos del último salto de una respuesta de :func:`talos.httpflow.send` (sin datos del
    usuario). Lo que el cliente no midió (``None``) no se emite."""
    out: Dict[str, Any] = {}
    status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        out["http.response.status_code"] = status
    tr = getattr(resp, "talos", None)
    if tr is not None:
        out["talos.redirects"] = getattr(tr, "redirects", 0)
        t = getattr(tr, "timing", None)
        if t is not None:
            for k in ("dns_ms", "connect_ms", "tls_ms", "ttfb_ms", "total_ms"):
                v = getattr(t, k, None)
                if v is not None:
                    out[f"talos.{k}"] = v
            ver = getattr(t, "http_version", None)
            if isinstance(ver, str) and ver.upper().startswith("HTTP/"):
                out["network.protocol.version"] = ver[5:]      # convención semántica de OTel: "1.1", "2", "3"
            if isinstance(getattr(t, "reused", None), bool):
                out["talos.connection_reused"] = t.reused
    return out
