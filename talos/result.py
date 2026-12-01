from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Evidence:
    """Prueba verificable de una consulta (para defensa legal de la entidad)."""
    screenshot_path: Path | None = None
    html_path: Path | None = None
    sha256: str | None = None
    url: str | None = None
    captured_at: str | None = None  # ISO-8601 UTC
    warc_path: Path | None = None   # opt-in (Config.evidence_warc): WARC/1.1 de la petición y la respuesta HTTP
    warc_sha256: str | None = None  # sha256 de ese archivo .warc.gz (se sella en la cadena de provenance)


@dataclass
class Result:
    source: str
    query: str
    ok: bool
    data: Any = None
    evidence: Evidence | None = None
    captcha_attempts: int = 0
    error: str | None = None
    meta: dict = field(default_factory=dict)
