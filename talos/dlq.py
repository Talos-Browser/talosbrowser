"""Cola de MUERTOS (DLQ) consultable + redacción de PII para el tool de escritura desatendido.

Se señaló que "cuarentena = DLQ" pero no había un ARTEFACTO consultable: los ítems aislados quedaban solo
en journals dispersos + eventos webhook. :class:`Quarantine` escribe un JSON por ítem cuarentenado/ambiguo en un
directorio → el operador revisa la cola offline (``items()``), corrige el dato/receta y re-corre (``skip_when`` +
el ledger garantizan que nada se envíe dos veces). :func:`redact` enmascara la PII (cédulas) en lo que se PERSISTE.
Retención: purgar la carpeta es tarea del consumidor (como una papelera de documentos) — Talos minimiza la PII en
reposo, no gestiona el ciclo de vida.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def redact(s, keep: int = 4) -> str:
    """Enmascara PII conservando los últimos ``keep`` caracteres (una cédula '1234567' → '***4567'). '' → ''."""
    s = str(s if s is not None else "")
    if not s:
        return ""
    if len(s) <= keep:
        return "*" * len(s)
    return "*" * (len(s) - keep) + s[-keep:]


def scrub_free_text(text, query=None) -> str:
    """Enmascara PII en un texto LIBRE (razón/error) que va a persistirse. Los portales ecoan el documento de identidad
    consultada en sus mensajes ('No existe persona con cedula 1234567'), así que redactar SOLO la ``query`` dejaba
    la misma cédula EN CLARO dentro de ``reason`` — derrotando la garantía PII-en-reposo. Enmascara: (1) el valor
    exacto de la ``query`` dondequiera que aparezca; (2) cualquier corrida de >=6 dígitos (cédulas/NITs)."""
    text = str(text if text is not None else "")
    if not text:
        return text
    qs = str(query if query is not None else "").strip()
    if len(qs) >= 3 and qs in text:
        text = text.replace(qs, redact(qs))
    return re.sub(r"\d{6,}", lambda m: redact(m.group(0)), text)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slug(s: str) -> str:
    return "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(s))[:40]


@dataclass
class QuarantineRecord:
    recipe: str
    query: str
    reason: str
    outcome: str
    at: str
    evidence: Optional[str] = None
    idem_key: Optional[str] = None      # clave del ledger → casar el ítem cuarentenado con su entrada de ledger

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


class Quarantine:
    """DLQ en disco: un JSON por ítem. ``redact_pii=True`` enmascara la cédula (query) antes de persistir."""

    def __init__(self, directory: "str | Path", *, redact_pii: bool = False):
        self.dir = Path(directory)
        self.redact_pii = redact_pii

    def record(self, recipe: str, query: str, reason: str, outcome: str,
               evidence: Optional[str] = None, idem_key: Optional[str] = None) -> Path:
        q = redact(query) if self.redact_pii else str(query or "")
        # El ``reason`` es texto libre que suele ECOAR la misma cédula (mensaje de error del portal). Con
        # redact_pii, pasarlo por el scrubber ANTES de persistir cierra la fuga que la redacción de la query no cubría.
        reason_txt = scrub_free_text(reason, query) if self.redact_pii else str(reason or "")
        idem = str(idem_key) if idem_key else None
        qs = str(query if query is not None else "").strip()
        if idem and self.redact_pii and len(qs) >= 3 and qs in idem:
            # La clave por defecto es json.dumps([receta, consulta]): con redact_pii la consulta tampoco va en claro
            # aquí. Solo se tapa su valor exacto (no las corridas de dígitos): una clave con hash_key queda igual y se
            # sigue casando con el ledger.
            idem = idem.replace(qs, redact(qs))
        rec = QuarantineRecord(recipe=str(recipe), query=q, reason=reason_txt[:300],
                               outcome=str(outcome or ""), at=_now(),
                               evidence=str(evidence) if evidence else None,
                               idem_key=idem)
        self.dir.mkdir(parents=True, exist_ok=True)
        name = f"{_now().replace(':', '').replace('.', '')}_{_slug(recipe)}_{uuid.uuid4().hex[:8]}.json"
        path = self.dir / name
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)                            # atómico
        return path

    def items(self) -> list:
        """Todos los registros de la cola (para revisión offline), del más nuevo al más viejo."""
        if not self.dir.exists():
            return []
        out = []
        for p in sorted(self.dir.glob("*.json"), reverse=True):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:  # noqa: BLE001 — un archivo corrupto no rompe la lectura de la cola
                continue
        return out
