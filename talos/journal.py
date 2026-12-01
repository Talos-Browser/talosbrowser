"""Diario de ejecución (checkpoint) — reanudar una receta SIN reempezar si el sitio se cae o se pausa.

El runner registra el resultado de cada paso (hecho/fallido/saltado) con su estado (URL, hash del DOM). Al
reanudar, se saltan los pasos ya hechos y se sigue desde el checkpoint. Es DATOS (JSON), se persiste y relee.

Guard de identidad: el diario guarda el ``recipe_hash`` (estructura) y la ``query``. Reanudar con
una receta cambiada o con otra consulta invalida el diario (los índices mienten) → :meth:`matches` lo detecta
y :meth:`load_or_new` empieza uno nuevo en vez de saltar pasos sobre un estado equivocado.

Sellado: con ``sealed=True`` (el runner lo pone con ``Config.seal_profile``) :meth:`save` escribe el diario
sellado con AES-256-GCM (:mod:`talos.seal`, propósito ``journal``), porque guarda la URL entera de cada paso (con los
tokens de su query), la consulta y los errores. :meth:`load` abre uno sellado con la clave; sin ella o con otra, error
claro (nunca se empieza limpio encima de un diario sellado). Sin ``sealed``: JSON en claro, como siempre.
"""
from __future__ import annotations


import logging
import json
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ._atomico import reemplazar

_PROPOSITO_SELLO = "journal"

PENDING = "pending"
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"   # paso opcional que falló pero no aborta
QUARANTINED = "quarantined"   # DECISIÓN completada: "NO enviar" (el gate pre-submit falló). Distinto de FAILED
                              # (fallo técnico): el dato/portal-ítem se aísla (DLQ) para revisión asíncrona. NO
                              # cuenta como done (is_done) → al reanudar se re-navega y se re-evalúa el gate.
AMBIGUOUS = "ambiguous"       # submit DESPACHADO pero SIN confirmar (timeout ambiguo): quizá envió, quizá no. NO
                              # cuenta como done → al reanudar el SubmitLedger decide (jamás auto-retry a ciegas).
DRY_RUN_SKIP = "dry_run_skip"  # submit saltado por dry-run. NO cuenta como done (a diferencia de SKIPPED) → un
                               # resume real re-alcanza el submit (dry-run NO envenena el resume).


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class StepRecord:
    index: int
    action: str
    status: str = PENDING
    url: Optional[str] = None            # URL tras ejecutar el paso (para re-navegar al reanudar)
    dom_hash: Optional[str] = None       # firma de la página (detecta cambios entre corridas)
    screenshot: Optional[str] = None
    selector_used: Optional[str] = None  # selector con que se resolvió (cacheado/sanado)
    error: Optional[str] = None
    at: Optional[str] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> "StepRecord":
        kw: dict[str, Any] = {k: d.get(k) for k in cls.__dataclass_fields__ if k in d}
        return cls(**kw)


@dataclass
class Journal:
    recipe_name: str
    query: str = ""
    recipe_hash: Optional[str] = None    # structural_hash de la receta (guard de reanudación)
    records: list[StepRecord] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    sealed: bool = field(default=False, compare=False)       # save() sella (no se serializa)
    seal_key: Any = field(default=None, repr=False, compare=False)   # None = TALOS_SEAL_KEY / TALOS_SEAL_KEY_FILE
    # Valores de Config.secret_params de ESTA corrida (no se serializa): record() los tapa en ``error`` y ``url`` antes de
    # que lleguen al diario (y al checkpoint en disco), donde un mensaje de paso puede ecoar lo que se tecleó.
    secretos: list = field(default_factory=list, repr=False, compare=False)

    def record(self, index: int, action: str, status: str, **kw: Any) -> StepRecord:
        """Registra (o ACTUALIZA) el resultado de un paso. Al reintentar un paso, ``error`` y
        ``selector_used`` se SOBREESCRIBEN siempre (aunque el nuevo sea None) para no arrastrar el
        diagnóstico de la corrida anterior; ``url``/``dom_hash``/``screenshot`` se conservan si no se pasan."""
        rec = self._by_index(index)
        if rec is None:
            rec = StepRecord(index=index, action=action)
            self.records.append(rec)
        rec.action = action
        rec.status = status
        rec.at = _now()
        # Siempre-sobreescribir (evita error/selector rancios de un intento previo):
        rec.error = kw.get("error")
        rec.selector_used = kw.get("selector_used")
        # Conservar-si-no-se-pasa (el último estado conocido de la página sirve para reanudar):
        for k in ("url", "dom_hash", "screenshot"):
            if kw.get(k) is not None:
                setattr(rec, k, kw[k])
        if self.secretos:
            from .secretos import tapar
            rec.error, rec.url = tapar(rec.error, self.secretos), tapar(rec.url, self.secretos)
        return rec

    def _by_index(self, index: int) -> Optional[StepRecord]:
        for r in self.records:
            if r.index == index:
                return r
        return None

    def is_done(self, index: int) -> bool:
        r = self._by_index(index)
        return r is not None and r.status in (DONE, SKIPPED)

    def resume_from(self) -> int:
        """Índice del PRIMER paso no completado (0 si nada se hizo)."""
        i = 0
        while self.is_done(i):
            i += 1
        return i

    def url_before(self, index: int) -> Optional[str]:
        """URL registrada por el ÚLTIMO paso completado antes de ``index`` (para re-navegar al reanudar)."""
        best = None
        for r in self.records:
            if r.index < index and r.status in (DONE, SKIPPED) and r.url:
                if best is None or r.index > best.index:
                    best = r
        return best.url if best else None

    def last_error(self) -> Optional[str]:
        for r in reversed(self.records):
            if r.status == FAILED and r.error:
                return r.error
        return None

    def matches(self, recipe_hash: str, query: str) -> bool:
        """¿Este diario corresponde a esta receta+consulta? (guard antes de reanudar)."""
        return self.query == query and (self.recipe_hash is None or self.recipe_hash == recipe_hash)

    # --- serialización -----------------------------------------------------------------------------
    def to_dict(self) -> dict:
        d = {"recipe_name": self.recipe_name, "query": self.query,
             "records": [r.to_dict() for r in self.records], "meta": self.meta}
        if self.recipe_hash:
            d["recipe_hash"] = self.recipe_hash
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Journal":
        return cls(recipe_name=d["recipe_name"], query=d.get("query", ""),
                   recipe_hash=d.get("recipe_hash"),
                   records=[StepRecord.from_dict(r) for r in d.get("records", [])],
                   meta=dict(d.get("meta", {})))

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, text: str) -> "Journal":
        return cls.from_dict(json.loads(text))

    def save(self, path: "str | Path") -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        # Temporal ÚNICO por escritura: con «<checkpoint>.tmp» fijo, dos escritores del mismo checkpoint se truncaban
        # el temporal y ``save`` lanzaba o publicaba un JSON a medias (pasada f6).
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            if self.sealed:                 # sin clave → SealKeyError: nunca en claro si se pidió sellado
                from . import seal as S
                k = S.resolve_key(self.seal_key)
                if k is None:
                    raise S.SealKeyError("el diario sellado (seal_profile) necesita una clave de sellado: define "
                                         "TALOS_SEAL_KEY, TALOS_SEAL_KEY_FILE o Config.seal_key")
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(S.seal_aes(self.to_json().encode("utf-8"), k, purpose=_PROPOSITO_SELLO))
            else:
                tmp.write_text(self.to_json(), encoding="utf-8")
            reemplazar(tmp, p)              # atómico: un corte/OOM a mitad no deja el checkpoint corrupto
        finally:
            try:
                tmp.unlink()                # solo existe si no se publicó
            except OSError:
                pass

    @classmethod
    def load(cls, path: "str | Path", *, seal_key: Any = None) -> "Journal":
        """Lee un diario en claro o sellado (este se abre con ``seal_key`` o la clave del entorno; sin ella, con otra
        o alterado: :class:`~talos.session_cookies.SessionFileError`). Uno sellado vuelve con ``sealed=True``."""
        raw = Path(path).read_bytes()
        from . import seal as S
        if S.is_sealed(raw):
            j = cls.from_json(S.open_aes(raw, S.resolve_key(seal_key), purpose=_PROPOSITO_SELLO).decode("utf-8"))
            j.sealed, j.seal_key = True, seal_key
            return j
        return cls.from_json(raw.decode("utf-8"))

    @classmethod
    def load_or_new(cls, path: "str | Path | None", recipe_name: str, query: str,
                    recipe_hash: str, *, seal_key: Any = None) -> "Journal":
        """Para reanudar: carga el checkpoint si existe Y corresponde (misma receta+consulta); si no,
        devuelve un diario NUEVO. Así ``resume=True`` de verdad continúa en vez de reempezar/pisar. Un diario
        sellado que no se puede abrir (sin clave, otra clave, alterado) es un error, no un «empezar limpio»."""
        if path:
            p = Path(path)
            if p.exists():
                from . import seal as S
                from .session_cookies import SessionFileError
                try:
                    j = cls.load(p, seal_key=seal_key)
                    if j.matches(recipe_hash, query):
                        return j
                except SessionFileError:
                    if S.file_is_sealed(p):
                        raise
                    logging.getLogger("talos.journal").warning("checkpoint corrupto o ilegible: se empieza limpio "
                                                               "(SessionFileError)")
                except Exception as _exc:  # noqa: BLE001 — checkpoint corrupto → empezar limpio
                    logging.getLogger("talos.journal").warning("checkpoint corrupto o ilegible: se empieza limpio (%s)", type(_exc).__name__)
                    pass
        return cls(recipe_name=recipe_name, query=query, recipe_hash=recipe_hash)
