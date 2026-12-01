"""Observabilidad de TalosBrowser: logging estructurado y métricas en memoria.

Este módulo no tiene dependencias externas (solo stdlib). Ofrece dos piezas:

- ``get_logger(name)``: devuelve un ``logging.Logger`` configurado una sola vez,
  con un formato estructurado tipo ``clave=valor`` cómodo para grep/ingesta.
- ``Metrics``: contadores en memoria (sin estado persistente) para registrar el
  resultado de cada consulta y resumir tasas de éxito, intentos de captcha,
  resolución por solver y latencia.

Pensado para conectarse con ``talos.result.Result`` y el ``meta["captcha"]`` que
produce ``talos.captcha.engine.CaptchaEngine`` (de donde salen ``attempts`` y
``solver``), pero ``Metrics.record`` recibe valores planos y no acopla nada.
"""
from __future__ import annotations

import json
import logging
import math
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

# Nombre raíz de los loggers de la librería. Todos los loggers obtenidos con
# ``get_logger`` cuelgan de este, para poder ajustar nivel/handlers en bloque.
_ROOT_LOGGER_NAME = "talos"

# Formato estructurado: timestamp ISO, nivel, logger y mensaje. El mensaje en sí
# se recomienda escribirlo como pares ``clave=valor`` (ver ``log_kv``).
_LOG_FORMAT = "%(asctime)s level=%(levelname)s logger=%(name)s %(message)s"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"

# Guarda contra reconfigurar el handler del logger raíz más de una vez.
_CONFIGURED = False
_CONFIG_LOCK = Lock()


def _ensure_root_configured() -> None:
    """Configura (idempotente) el logger raíz ``talos`` con un único handler.

    Se hace de forma perezosa la primera vez que alguien pide un logger, para no
    tocar la configuración global de ``logging`` al importar el paquete.
    """
    global _CONFIGURED
    if _CONFIGURED:
        return
    with _CONFIG_LOCK:
        if _CONFIGURED:  # otro hilo pudo ganar la carrera
            return
        root = logging.getLogger(_ROOT_LOGGER_NAME)
        if not root.handlers:
            handler = logging.StreamHandler(stream=sys.stderr)
            handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT))
            root.addHandler(handler)
            root.setLevel(logging.INFO)
        # Evita que los registros suban al root global (doble impresión).
        root.propagate = False
        _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """Devuelve un logger estructurado bajo el espacio de nombres ``talos``.

    Args:
        name: Nombre del componente (p. ej. ``"engine"`` o un ``__name__``). Si
            ya empieza por ``"talos"`` se respeta tal cual; si no, se le antepone
            ``"talos."`` para que herede el handler/nivel del logger raíz.

    Returns:
        Un ``logging.Logger`` listo para usar. La configuración del handler se
        aplica una sola vez por proceso.
    """
    _ensure_root_configured()
    if name == _ROOT_LOGGER_NAME or name.startswith(_ROOT_LOGGER_NAME + "."):
        full_name = name
    else:
        full_name = f"{_ROOT_LOGGER_NAME}.{name}"
    return logging.getLogger(full_name)


_ALIAS_IDENTIDAD: dict = {}   # identidad → alias, solo las de Config.hide_identity (talos.identityalias)


def register_identity_alias(identity: str, alias: str) -> None:
    """Anota que ``identity`` se muestra como ``alias`` en los logs de Talos de este proceso."""
    _ALIAS_IDENTIDAD[str(identity)] = alias


def identity_label(identity: Any) -> Any:
    """Cómo nombrar ``identity`` en un log: su alias si se anotó (``Config.hide_identity``), si no, ella misma."""
    return _ALIAS_IDENTIDAD.get(str(identity), identity) if _ALIAS_IDENTIDAD else identity


# Una URL dentro de un valor de log: el usuario:clave@ , la query y el fragmento pueden llevar claves, tokens o ids de
# cuenta (p. ej. el ``?token=`` de un navegador remoto por CDP). Del log solo salen esquema, host y ruta.
_RX_URL = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^\s/?#]*@)?([^\s?#]*)(\?[^\s#]*)?(#\S*)?")


def _sin_secretos_url(text: str) -> str:
    """``text`` con las URL que contenga sin credenciales (``***@``), sin query (``?***``) y sin fragmento."""
    if "://" not in text:
        return text
    return _RX_URL.sub(lambda m: m.group(1) + ("***@" if m.group(2) else "") + m.group(3)
                       + ("?***" if m.group(4) else ""), text)


def log_kv(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    """Emite una línea estructurada ``event=... clave=valor ...``.

    Atajo para mantener un formato consistente sin acoplar a ningún backend de
    logging concreto. Los valores se serializan con ``repr`` cuando contienen
    espacios para que la línea siga siendo parseable.

    Args:
        logger: Logger destino (típicamente de ``get_logger``).
        level: Nivel de ``logging`` (p. ej. ``logging.INFO``).
        event: Nombre del evento, sin espacios.
        **fields: Pares clave/valor a anexar a la línea.

    Con ``Config.hide_identity`` (opt-in) el campo ``identity`` sale con su alias (:func:`identity_label`).
    """
    parts = [f"event={event}"]
    for key, value in fields.items():
        if key == "identity" and _ALIAS_IDENTIDAD:
            value = identity_label(value)
        text = _sin_secretos_url(str(value))
        # Entrecomillar (repr) también ante saltos de línea o caracteres de control: un valor con salto de línea fabricaría una
        # línea de log falsa (falsificación de registros).
        raro = "=" in text or any(c.isspace() or not c.isprintable() for c in text)
        parts.append(f"{key}={text!r}" if raro else f"{key}={text}")
    logger.log(level, " ".join(parts))


@dataclass
class _SourceStats:
    """Acumulador por fuente. Privado: el resumen se expone vía ``summary()``."""
    total: int = 0
    ok: int = 0
    captcha_attempts_total: int = 0
    latency_ms_total: float = 0.0

    def add(self, ok: bool, captcha_attempts: int, latency_ms: float) -> None:
        """Suma una observación a los acumuladores de la fuente."""
        self.total += 1
        if ok:
            self.ok += 1
        self.captcha_attempts_total += captcha_attempts
        self.latency_ms_total += latency_ms


@dataclass
class _SolverStats:
    """Acumulador por solver de captcha (intentos vs. resoluciones con éxito)."""
    attempts: int = 0
    solved: int = 0


@dataclass
class Metrics:
    """Contadores de observabilidad en memoria (thread-safe, sin persistencia).

    Registra el desenlace de cada consulta con ``record`` y produce un resumen
    agregado con ``summary``/``to_json``. No depende de Playwright ni de ningún
    otro componente: se le pasan valores planos.

    Ejemplo:
        >>> m = Metrics()
        >>> m.record("mi_fuente", ok=True, captcha_attempts=2,
        ...          latency_ms=1234.5, solver="ocr")
        >>> m.summary()["sources"]["mi_fuente"]["success_rate"]
        1.0
    """

    _sources: dict[str, _SourceStats] = field(default_factory=lambda: defaultdict(_SourceStats))
    _solvers: dict[str, _SolverStats] = field(default_factory=lambda: defaultdict(_SolverStats))
    _lock: Lock = field(default_factory=Lock, repr=False, compare=False)
    _logger: logging.Logger = field(
        default_factory=lambda: get_logger("metrics"), repr=False, compare=False
    )

    def record(
        self,
        source: str,
        ok: bool,
        captcha_attempts: int = 0,
        latency_ms: float = 0.0,
        solver: str | None = None,
    ) -> None:
        """Registra el resultado de una consulta.

        Args:
            source: Nombre de la fuente consultada (``Source.name``).
            ok: ``True`` si la consulta terminó con éxito.
            captcha_attempts: Número de intentos de captcha gastados (de
                ``Result.captcha_attempts`` / ``meta["captcha"]["attempts"]``).
            latency_ms: Latencia total de la consulta en milisegundos.
            solver: Nombre del solver que cerró el captcha
                (``meta["captcha"]["solver"]``), o ``None`` si no hubo captcha o
                no se resolvió por un solver concreto.
        """
        latency_ms = float(latency_ms)
        if not math.isfinite(latency_ms) or latency_ms < 0:
            latency_ms = 0.0          # un NaN/inf envenenaría para siempre el promedio (y ``to_json`` saldría inválido)
        with self._lock:
            self._sources[source].add(ok, int(captcha_attempts), latency_ms)
            # Atribuimos el/los intentos de captcha al solver indicado. Si hubo
            # un solver nombrado asumimos que él resolvió (lo llama el engine solo
            # en caso de éxito); el conteo de intentos da la tasa de resolución.
            if solver is not None:
                stats = self._solvers[solver]
                stats.attempts += max(int(captcha_attempts), 1)
                if ok:
                    stats.solved += 1
        log_kv(
            self._logger,
            logging.INFO,
            "record",
            source=source,
            ok=ok,
            captcha_attempts=int(captcha_attempts),
            latency_ms=round(float(latency_ms), 2),
            solver=solver,
        )

    def summary(self) -> dict[str, Any]:
        """Devuelve un resumen agregado de todas las observaciones.

        Returns:
            Un ``dict`` con la forma::

                {
                  "totals": {"queries": int, "ok": int, "success_rate": float},
                  "sources": {
                     "<fuente>": {
                        "queries": int, "ok": int, "success_rate": float,
                        "avg_captcha_attempts": float, "avg_latency_ms": float,
                     }, ...
                  },
                  "solvers": {
                     "<solver>": {"attempts": int, "solved": int,
                                  "solve_rate": float}, ...
                  },
                }

            Las tasas son fracciones en ``[0, 1]``; los promedios valen ``0.0``
            cuando no hay observaciones (nunca dividen por cero).
        """
        with self._lock:
            sources: dict[str, Any] = {}
            grand_total = 0
            grand_ok = 0
            for name, st in self._sources.items():
                grand_total += st.total
                grand_ok += st.ok
                sources[name] = {
                    "queries": st.total,
                    "ok": st.ok,
                    "success_rate": _ratio(st.ok, st.total),
                    "avg_captcha_attempts": _avg(st.captcha_attempts_total, st.total),
                    "avg_latency_ms": round(_avg(st.latency_ms_total, st.total), 2),
                }
            solvers: dict[str, Any] = {}
            for name, sv in self._solvers.items():
                solvers[name] = {
                    "attempts": sv.attempts,
                    "solved": sv.solved,
                    "solve_rate": _ratio(sv.solved, sv.attempts),
                }

        return {
            "totals": {
                "queries": grand_total,
                "ok": grand_ok,
                "success_rate": _ratio(grand_ok, grand_total),
            },
            "sources": sources,
            "solvers": solvers,
        }

    def to_json(self, indent: int | None = 2) -> str:
        """Serializa ``summary()`` a una cadena JSON.

        Args:
            indent: Sangría para ``json.dumps`` (``None`` para una sola línea).

        Returns:
            El resumen agregado como JSON UTF-8 (sin escapar acentos).
        """
        return json.dumps(self.summary(), indent=indent, ensure_ascii=False)

    def reset(self) -> None:
        """Vacía todos los contadores (útil entre lotes o en tests)."""
        with self._lock:
            self._sources.clear()
            self._solvers.clear()


def _ratio(part: int, whole: int) -> float:
    """Fracción ``part/whole`` en ``[0, 1]``; ``0.0`` si ``whole`` es 0."""
    return (part / whole) if whole else 0.0


def _avg(total: float, count: int) -> float:
    """Promedio ``total/count``; ``0.0`` si ``count`` es 0."""
    return (total / count) if count else 0.0
