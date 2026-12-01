"""Sin los extras [tsa] (rfc3161-client) y [warc] (warcio), Talos funciona igual y SOLO la opción que los pide
falla, con un mensaje que dice cómo instalarlos. Se simula la ausencia con ``sys.modules[...] = None`` (import →
ImportError), así la prueba vale tenga o no el entorno los extras instalados."""
import hashlib
import sys
import types

import pytest

from talos import provenance as P
from talos.config import Config


@pytest.fixture
def sin_extras(monkeypatch):
    for m in ("rfc3161_client", "rfc3161_client.errors", "warcio", "warcio.warcwriter", "warcio.statusandheaders"):
        monkeypatch.setitem(sys.modules, m, None)


def test_talos_por_defecto_funciona_sin_los_extras(sin_extras, tmp_path):
    from talos import Talos
    t = Talos(config=Config(provenance_ledger=tmp_path / "l.jsonl"))
    ev = types.SimpleNamespace(sha256=hashlib.sha256(b"x").hexdigest(), url="u", captured_at="2026-01-01T00:00:00+00:00")
    assert P.seal_evidence(t, ev) is True
    rep = P.verify_file(tmp_path / "l.jsonl")
    assert rep.ok and rep.timestamps == [] and rep.timestamped_upto is None


def test_tsa_sin_extra_falla_al_crear_talos_con_mensaje_claro(sin_extras):
    from talos import Talos
    from talos.tsa import TimestampUnavailableError
    with pytest.raises(TimestampUnavailableError, match=r"\[tsa\].*rfc3161-client>=1\.0\.6"):
        Talos(config=Config(provenance_tsa_url="http://127.0.0.1:9/tsr"))
    with pytest.raises(TimestampUnavailableError):
        P.EvidenceLedger("no-se-crea.jsonl", tsa_url="http://127.0.0.1:9/tsr")


def test_verificar_sellos_sin_extra_falla_claro(sin_extras, tmp_path):
    from talos.tsa import TimestampUnavailableError
    led = P.EvidenceLedger(tmp_path / "l.jsonl")
    led.append(sha256="ab" * 32)
    assert P.verify_file(tmp_path / "l.jsonl").ok            # sin pedir sellos: igual que siempre
    with pytest.raises(TimestampUnavailableError, match=r"\[tsa\]"):
        P.verify_file(tmp_path / "l.jsonl", tsa_roots=b"")


def test_warc_sin_extra_falla_al_crear_talos_y_antes_de_escribir(sin_extras, tmp_path):
    from talos import Talos
    from talos.http import http_capture
    from talos.warc import HttpExchange, WarcUnavailableError
    with pytest.raises(WarcUnavailableError, match=r"\[warc\].*warcio"):
        Talos(config=Config(evidence_warc=True))
    with pytest.raises(WarcUnavailableError):
        http_capture(b"x", tmp_path / "ev", "l", exchange=HttpExchange(method="GET", url="http://e.invalid/"))
    assert not (tmp_path / "ev").exists()                     # nada escrito a medias
    assert http_capture(b"x", tmp_path / "ev", "l").sha256 == hashlib.sha256(b"x").hexdigest()


def test_version_vulnerable_de_rfc3161_client_se_rechaza(monkeypatch):
    import importlib.metadata as md

    from talos import tsa
    monkeypatch.setitem(sys.modules, "rfc3161_client", types.ModuleType("rfc3161_client"))
    real = md.version
    monkeypatch.setattr(md, "version", lambda d: "1.0.5" if d == "rfc3161-client" else real(d))
    with pytest.raises(tsa.TimestampUnavailableError, match="CVE-2026-33753"):
        tsa.require()
