"""Captura de evidencia verificable: screenshot + HTML + hash SHA-256 + timestamp.
Para que la entidad pueda demostrar QUÉ vio y CUÁNDO (defensa legal)."""
from __future__ import annotations

import hashlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Page

from .result import Evidence


def capture(page: Page, evidence_dir: Path, label: str) -> Evidence:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc)
    stamp = ts.strftime("%Y%m%dT%H%M%SZ")
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in label)
    # El sello tiene resolución de SEGUNDOS: dos capturas con la misma etiqueta en el mismo segundo se pisaban (el
    # HTML y la captura de la primera quedaban con el contenido de la segunda y su sha256 ya no era el del archivo).
    # Se RESERVA el .html con creación exclusiva; si ya existe, ``_1``, ``_2``… (sin choque, el nombre de siempre).
    n = 0
    while True:
        base = evidence_dir / (f"{safe}_{stamp}" + (f"_{n}" if n else ""))
        html_path = base.with_suffix(".html")
        try:
            fd = os.open(html_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
            break
        except FileExistsError:
            n += 1
    png = base.with_suffix(".png")
    try:
        try:
            page.screenshot(path=str(png), full_page=True)
        except Exception:
            png = None
        content = page.content()
        # Se escriben BYTES: write_text traduce LF a CRLF en Windows y el archivo ya no tendría el hash registrado.
        data = content.encode("utf-8")
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            html_path.unlink()                     # sin HTML a medias que parezca evidencia
        except OSError:
            pass
        raise
    sha = hashlib.sha256(data).hexdigest()
    ev = Evidence(
        screenshot_path=png,
        html_path=html_path,
        sha256=sha,
        url=page.url,
        captured_at=ts.isoformat(),
    )
    rec = getattr(page, "_talos_warc", None)          # opt-in (Config.evidence_warc): WARC RECONSTRUIDO del navegador
    if rec is not None:
        try:
            from .warc import write_browser_exchanges
            intercambios = rec.exchanges()
            if intercambios:
                info = write_browser_exchanges(base.with_suffix(".warc.gz"), intercambios,
                                               include_secrets=rec.include_secrets, captured_at=ts)
                ev.warc_path, ev.warc_sha256 = info.path, info.sha256
        except Exception as exc:  # noqa: BLE001 — sin WARC queda la evidencia del DOM (y se dice)
            logging.getLogger("talos.evidence").warning("no se pudo escribir el WARC del navegador: %s", exc)
    return ev
