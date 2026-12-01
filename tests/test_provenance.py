"""Provenance grado-tribunal: cadena de evidencia firmada, verificable por un tercero y a prueba de manipulación."""
import json
import types

import pytest

from talos import provenance as P
from talos.result import Evidence


# ---- cadena básica ----------------------------------------------------------------------------------------
def test_round_trip_sin_firma(tmp_path):
    led = P.EvidenceLedger(tmp_path / "prov.jsonl")
    e0 = led.append(sha256="a" * 64, url="https://p/1", captured_at="2026-08-18T00:00:00+00:00")
    e1 = led.append(sha256="b" * 64, url="https://p/2", captured_at="2026-08-18T00:01:00+00:00", meta={"q": "123"})
    assert e0["seq"] == 0 and e0["prev"] == P.GENESIS
    assert e1["seq"] == 1 and e1["prev"] == e0["entry_hash"]

    led2 = P.EvidenceLedger(tmp_path / "prov.jsonl")               # se relee de disco
    assert len(led2) == 2 and led2.head == e1["entry_hash"]
    rep = P.verify_chain(led2.entries())
    assert rep.ok and rep.count == 2 and rep.signed is False


# ---- manipulación (sin firma: la cadena de hashes ya la delata) -------------------------------------------
def test_alterar_contenido_se_detecta(tmp_path):
    led = P.EvidenceLedger(tmp_path / "p.jsonl")
    led.append(sha256="a" * 64, captured_at="t0")
    led.append(sha256="b" * 64, captured_at="t1")
    entries = led.entries()
    entries[0]["sha256"] = "c" * 64                                # alterar el contenido, sin tocar entry_hash
    rep = P.verify_chain(entries)
    assert not rep.ok and any("entry_hash" in p["reason"] for p in rep.problems)


def test_alterar_y_rehashear_rompe_el_eslabon(tmp_path):
    led = P.EvidenceLedger(tmp_path / "p.jsonl")
    led.append(sha256="a" * 64, captured_at="t0")
    led.append(sha256="b" * 64, captured_at="t1")
    entries = led.entries()
    entries[0]["sha256"] = "c" * 64                                # atacante altera contenido...
    entries[0]["entry_hash"] = P._entry_hash({k: entries[0].get(k) for k in P._CONTENT_KEYS})  # ...y recomputa su hash
    rep = P.verify_chain(entries)                                  # aun asi la 1 apunta al hash VIEJO de la 0
    assert not rep.ok and any("prev" in p["reason"] for p in rep.problems)


def test_quitar_entrada_se_detecta(tmp_path):
    led = P.EvidenceLedger(tmp_path / "p.jsonl")
    for i, h in enumerate("abc"):
        led.append(sha256=h * 64, captured_at=f"t{i}")
    entries = led.entries()
    del entries[1]
    assert not P.verify_chain(entries).ok


def test_reordenar_se_detecta(tmp_path):
    led = P.EvidenceLedger(tmp_path / "p.jsonl")
    led.append(sha256="a" * 64, captured_at="t0")
    led.append(sha256="b" * 64, captured_at="t1")
    entries = led.entries()
    entries[0], entries[1] = entries[1], entries[0]
    assert not P.verify_chain(entries).ok


# ---- firma (verificación por un tercero) ------------------------------------------------------------------
def test_firmado_verifica_con_la_publica(tmp_path):
    priv, pub = P.generate_keypair()
    led = P.EvidenceLedger(tmp_path / "p.jsonl", private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    led.append(sha256="b" * 64, captured_at="t1")
    rep = P.verify_chain(led.entries(), public_b64=pub)
    assert rep.ok and rep.signed


def test_firmado_con_clave_equivocada_falla(tmp_path):
    priv, _ = P.generate_keypair()
    _, otra_pub = P.generate_keypair()
    led = P.EvidenceLedger(tmp_path / "p.jsonl", private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    rep = P.verify_chain(led.entries(), public_b64=otra_pub)
    assert not rep.ok and any("firma inválida" in p["reason"] for p in rep.problems)


def test_firmado_con_contenido_alterado_falla_la_firma(tmp_path):
    priv, pub = P.generate_keypair()
    led = P.EvidenceLedger(tmp_path / "p.jsonl", private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    entries = led.entries()
    entries[0]["sha256"] = "z" * 64
    assert not P.verify_chain(entries, public_b64=pub).ok


def test_firmado_sin_dar_publica_se_marca(tmp_path):
    priv, _ = P.generate_keypair()
    led = P.EvidenceLedger(tmp_path / "p.jsonl", private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    rep = P.verify_chain(led.entries())                           # firmado pero sin pública para verificar
    assert not rep.ok and any("clave pública" in p["reason"] for p in rep.problems)


# ---- integración con Evidence + verify_file ---------------------------------------------------------------
def test_append_evidence(tmp_path):
    led = P.EvidenceLedger(tmp_path / "p.jsonl")
    entry = led.append_evidence(Evidence(sha256="a" * 64, url="https://p", captured_at="t0"), meta={"receta": "r"})
    assert entry is not None and entry["sha256"] == "a" * 64 and entry["meta"]["receta"] == "r"
    assert led.append_evidence(Evidence(sha256=None)) is None      # sin hash no hay nada demostrable → no sella


def test_verify_file_y_manipulacion_en_disco(tmp_path):
    priv, pub = P.generate_keypair()
    path = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(path, private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")
    led.append(sha256="b" * 64, captured_at="t1")
    assert P.verify_file(path, pub).ok
    assert not P.verify_file(tmp_path / "nope.jsonl").ok           # inexistente

    lines = path.read_text(encoding="utf-8").splitlines()          # editar el archivo como un atacante
    obj = json.loads(lines[0])
    obj["sha256"] = "x" * 64
    lines[0] = json.dumps(obj)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert not P.verify_file(path, pub).ok


def test_verify_file_corta_por_tamano_antes_de_materializar_linea(tmp_path, monkeypatch):
    """DoS: un JSONL adversario de UNA sola línea gigante (sin '\\n') NO debe agotar la RAM del verificador.
    El tope se aplica sobre el TAMAÑO del archivo ANTES de que ``for line in fh`` materialice la línea."""
    monkeypatch.setattr(P, "_MAX_VERIFY_BYTES", 1024)              # tope pequeño para el test
    path = tmp_path / "gigante.jsonl"
    # Una única línea sin salto de línea, mayor que el tope: si el troceo por líneas fuera la única barrera,
    # CPython la materializaría entera en RAM antes del chequeo. El pre-chequeo por st_size corta antes.
    path.write_bytes(b'{"x":"' + b"A" * 4096 + b'"}')
    assert path.stat().st_size > 1024 and b"\n" not in path.read_bytes()
    rep = P.verify_file(path)
    assert not rep.ok
    assert any("excede el tope" in pr["reason"] for pr in rep.problems)


def test_verify_file_no_crashea_con_bytes_no_utf8(tmp_path):
    """El registro lo produce un operador POSIBLEMENTE adversario: un byte no-UTF-8 crudo (0xff) NO debe hacer
    CRASHear verify_file con UnicodeDecodeError (que es ValueError, no OSError → no lo atrapaba el except), sino
    reportar el problema por-línea. La línea ofensiva se vuelve JSON inválido y cae en la ruta de línea corrupta."""
    path = tmp_path / "adversario.jsonl"
    path.write_bytes(b'{"seq":0}\n\xff basura\n')
    rep = P.verify_file(path)                                       # NO debe lanzar
    assert not rep.ok
    assert any("corrupta" in pr["reason"] for pr in rep.problems)


def test_load_tolera_write_desgarrado_multibyte(tmp_path):
    """Garantía documentada: una línea truncada por un crash NO debe volver INABRIBLE todo el registro. Un write
    desgarrado que parte un carácter UTF-8 multibyte (byte líder 0xc3 suelto) antes solo fallaba con
    UnicodeDecodeError (no JSONDecodeError) y dejaba el registro permanentemente inabrible/in-appendable."""
    path = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(path)
    e0 = led.append(sha256="a" * 64, url="https://p/josé", captured_at="t0")   # entrada legítima con no-ASCII
    # Simular un write desgarrado a mitad de un carácter multibyte al final del archivo.
    with path.open("ab") as fh:
        fh.write(b'{"url":"https://p/jos\xc3')                      # cola con byte líder UTF-8 suelto (sin continuar)
    led2 = P.EvidenceLedger(path)                                   # NO debe lanzar UnicodeDecodeError
    assert len(led2) == 1                                           # la entrada íntegra previa sigue legible
    e1 = led2.append(sha256="b" * 64, captured_at="t1")            # y el registro sigue APPEND-able
    assert e1["seq"] == 1 and e1["prev"] == e0["entry_hash"]


def test_head_y_load_toleran_dict_sin_entry_hash(tmp_path):
    """Un dict JSON-válido pero SIN ``entry_hash`` (edición externa / append de otra herramienta) NO debe
    tumbar el siguiente append con KeyError: ``_load`` lo descarta y ``head`` degrada a GENESIS."""
    path = tmp_path / "p.jsonl"
    led = P.EvidenceLedger(path)
    led.append(sha256="a" * 64, captured_at="t0")
    # Otra herramienta añade una línea que es un dict válido pero NO es una entrada de la cadena.
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"foo": 1}) + "\n")
    led2 = P.EvidenceLedger(path)                                  # relee de disco (tolerante)
    assert len(led2) == 1                                          # el dict basura se descarta en _load
    e1 = led2.append(sha256="b" * 64, captured_at="t1")           # NO revienta con KeyError
    assert e1["seq"] == 1 and e1["prev"] == led2.entries()[0]["entry_hash"]
    assert P.verify_chain(P.EvidenceLedger(path).entries()).count == 2


# ---- cableado en el runner --------------------------------------------------------------------------------
def _runner(config):
    from talos.runner import RecipeRunner
    return RecipeRunner(types.SimpleNamespace(config=config))


def test_seal_evidence_sella_y_verifica(tmp_path):
    from talos.config import Config
    from talos.recipe import Recipe
    priv, pub = P.generate_keypair()
    keyfile = tmp_path / "key.pem"
    keyfile.write_bytes(priv)
    ledger = tmp_path / "prov.jsonl"
    runner = _runner(Config(provenance_ledger=ledger, provenance_key=keyfile))
    r = Recipe(name="consulta")
    runner._seal_evidence(r, "123", Evidence(sha256="a" * 64, url="https://p", captured_at="t0"), ok=True)
    runner._seal_evidence(r, "456", Evidence(sha256="b" * 64, url="https://p", captured_at="t1"), ok=True)

    rep = P.verify_file(ledger, pub)
    assert rep.ok and rep.count == 2 and rep.signed
    assert P.EvidenceLedger(ledger).entries()[0]["meta"] == {"recipe": "consulta", "query": "123", "ok": True}


def test_seal_evidence_off_por_defecto_no_hace_nada(tmp_path):
    from talos.config import Config
    from talos.recipe import Recipe
    runner = _runner(Config())                                     # provenance_ledger = None
    runner._seal_evidence(Recipe(name="c"), "1", Evidence(sha256="a" * 64), ok=True)  # no lanza, no crea nada
    assert getattr(runner.talos, "_prov_ledger", None) is None


# ---- CLI --------------------------------------------------------------------------------------------------
def test_cli_provenance_key_genera_privada(tmp_path):
    from talos.cli import main
    keyfile = tmp_path / "k.pem"
    main(["provenance-key", "--out", str(keyfile)])
    assert keyfile.exists() and keyfile.read_bytes().startswith(b"-----BEGIN PRIVATE KEY-----")


def test_cli_verify_evidence_exit_code(tmp_path):
    from talos.cli import main
    priv, pub = P.generate_keypair()
    path = tmp_path / "l.jsonl"
    led = P.EvidenceLedger(path, private_pem=priv)
    led.append(sha256="a" * 64, captured_at="t0")

    with pytest.raises(SystemExit) as ok:
        main(["verify-evidence", str(path), "--pubkey", pub])
    assert ok.value.code == 0                                      # cadena íntegra → 0

    path.write_text(path.read_text(encoding="utf-8").replace("a" * 64, "z" * 64), encoding="utf-8")
    with pytest.raises(SystemExit) as bad:
        main(["verify-evidence", str(path), "--pubkey", pub])
    assert bad.value.code == 1                                     # manipulada → 1

