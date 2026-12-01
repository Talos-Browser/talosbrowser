"""``verify_file`` no certifica un registro con texto que no está firmado.

Sin la clave privada se podía meter en una entrada firmada (1) una clave JSON repetida, ``"url": "<falsa>", "url":
"<real>"``: ``json.loads`` se queda con la última (la firmada) y el registro salía ``authenticated=True``, mientras
quien lo lee en crudo o con un parser que toma la primera ve la URL falsa; y (2) un campo fuera del contenido firmado
(``"nota": ...``), que también pasaba. Las dos son texto del registro que nadie firmó."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("cryptography")

from talos.provenance import EvidenceLedger, generate_keypair, verify_chain, verify_file  # noqa: E402


@pytest.fixture
def registro(tmp_path):
    priv, pub = generate_keypair()
    p = tmp_path / "ledger.jsonl"
    led = EvidenceLedger(p, private_pem=priv)
    for i in range(3):
        led.append(sha256="%064x" % i, url=f"https://sitio.invalid/{i} x",
                   captured_at=f"2026-10-2{i}T00:00:00+00:00", meta={"n": i, "q": "ñandú"})
    return p, pub


def _reescribir(p, i, fn):
    lineas = p.read_bytes().splitlines()
    lineas[i] = fn(lineas[i])
    p.write_bytes(b"\n".join(lineas) + b"\n")


def test_el_registro_legitimo_sigue_autenticado(registro, tmp_path):
    p, pub = registro
    r = verify_file(p, pub, expected_count=3, require_signed=True)
    assert r.ok and r.authenticated and r.problems == []
    sin_firma = tmp_path / "sin.jsonl"
    led = EvidenceLedger(sin_firma)
    led.append(sha256="a" * 64, url="https://x.invalid/", captured_at="2026-10-23T00:00:00+00:00")
    r = verify_file(sin_firma)
    assert r.ok and not r.authenticated


def test_una_clave_repetida_no_pasa_por_autentica(registro):
    p, pub = registro
    _reescribir(p, 1, lambda ln: ln.replace(b'"url": ', b'"url": "https://falsa.invalid/", "url": ', 1))
    assert json.loads(p.read_bytes().splitlines()[1])["url"].startswith("https://sitio.invalid/1")
    r = verify_file(p, pub)
    assert not r.ok and not r.authenticated
    assert any("duplicada" in x["reason"] and x["index"] == 1 for x in r.problems), r.problems


def test_una_clave_repetida_dentro_de_meta_tampoco(registro):
    p, pub = registro
    _reescribir(p, 2, lambda ln: ln.replace(b'"meta": {', b'"meta": {"n": 99, ', 1))
    r = verify_file(p, pub)
    assert not r.ok and not r.authenticated and any("duplicada" in x["reason"] for x in r.problems)


def test_un_campo_fuera_del_contenido_firmado_no_pasa(registro):
    p, pub = registro
    _reescribir(p, 0, lambda ln: ln[:-1] + b', "nota": "agregada despues"}')
    r = verify_file(p, pub)
    assert not r.ok and not r.authenticated
    assert any("nota" in x["reason"] and x["index"] == 0 for x in r.problems), r.problems
    # lo mismo si se le pasan las entradas a verify_chain
    entradas = [json.loads(x) for x in p.read_bytes().splitlines()]
    assert not verify_chain(entradas, pub).authenticated
