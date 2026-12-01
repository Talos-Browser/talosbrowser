"""Tests del SubmitLedger — el registro durable at-most-once (F3)."""
import json

import pytest

from talos.submitledger import (AMBIGUOUS, COMMITTED, INFLIGHT, NONE, LedgerCorrupt, SubmitLedger)


def test_ledger_lifecycle(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    assert L.state("k") == NONE
    L.mark_inflight("k", query="123")
    assert L.state("k") == INFLIGHT
    L.mark_committed("k", receipt="RAD-1")
    assert L.state("k") == COMMITTED
    assert L.entry("k")["receipt"] == "RAD-1"


def test_ledger_persists_across_instances(tmp_path):
    p = tmp_path / "l.json"
    SubmitLedger(p).mark_committed("k")
    assert SubmitLedger(p).state("k") == COMMITTED          # durable (independiente de la instancia)


def test_ledger_missing_file_is_fresh_not_corrupt(tmp_path):
    L = SubmitLedger(tmp_path / "nope.json")
    L.selfcheck()                                           # inexistente = fresco (no lanza)
    assert L.state("k") == NONE


def test_ledger_corrupt_fails_closed(tmp_path):
    p = tmp_path / "l.json"
    p.write_text("{bad json", encoding="utf-8")
    L = SubmitLedger(p)
    with pytest.raises(LedgerCorrupt):                      # NO se trata como 'fresco' → fail-closed
        L.selfcheck()
    with pytest.raises(LedgerCorrupt):
        L.state("k")


def test_ledger_root_not_dict_is_corrupt(tmp_path):
    p = tmp_path / "l.json"
    p.write_text("[1,2,3]", encoding="utf-8")
    with pytest.raises(LedgerCorrupt):
        SubmitLedger(p).selfcheck()


def test_ledger_atomic_write_leaves_valid_json_and_no_tmp(tmp_path):
    p = tmp_path / "l.json"
    L = SubmitLedger(p)
    L.mark_inflight("k")
    json.loads(p.read_text(encoding="utf-8"))               # archivo COMPLETO y válido
    assert not p.with_suffix(p.suffix + ".tmp").exists()    # sin residuo temporal


def test_ledger_history_is_append_only(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    L.mark_inflight("k")
    L.mark_ambiguous("k", reason="timeout")
    hist = L.entry("k")["history"]
    assert [h["state"] for h in hist] == [INFLIGHT, AMBIGUOUS]   # forense: no se pisa


def test_ledger_not_sent_reverts_to_none(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    L.mark_inflight("k")
    L.mark_not_sent("k", reason="elemento no resuelto")
    assert L.state("k") == NONE                             # click no despachado = seguro reintentar


def test_ledger_keys_are_independent(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    L.mark_committed("a")
    L.mark_inflight("b")
    assert L.state("a") == COMMITTED and L.state("b") == INFLIGHT


# --- claim(): compare-and-set atómico (at-most-once cross-proceso) ---------------------------------
def test_claim_on_none_wins_and_marks_inflight(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    prev, won = L.claim("k", query="1")
    assert won is True and prev == NONE
    assert L.state("k") == INFLIGHT


def test_claim_loses_if_already_committed(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    L.mark_committed("k")
    prev, won = L.claim("k")
    assert won is False and prev == COMMITTED
    assert L.state("k") == COMMITTED                  # NO lo tocó


def test_claim_loses_if_inflight(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    L.mark_inflight("k")
    assert L.claim("k") == (INFLIGHT, False)


def test_second_claim_loses(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    assert L.claim("k")[1] is True                    # 1er claim gana
    assert L.claim("k")[1] is False                   # ya inflight → el 2º NO reclama (anti-doble)


def test_claim_across_instances_same_file(tmp_path):
    # dos instancias sobre el MISMO archivo = simula dos procesos: solo UNA reclama
    p = tmp_path / "l.json"
    a, b = SubmitLedger(p), SubmitLedger(p)
    assert a.claim("k")[1] is True
    assert b.claim("k")[1] is False


def test_reads_take_file_lock_concurrent_with_writes(tmp_path):
    # (hallazgo baja/concurrencia-windows) las LECTURAS (state/entry/selfcheck) ahora toman el MISMO file-lock que
    # _write/claim. Sin él, en Windows una lectura con self.path abierto solapaba el os.replace de OTRA instancia y lo
    # hacía fallar con WinError 5 (PermissionError, NO LedgerLockError) → fallo/cuarentena espuria. Con lock, lecturas
    # y escrituras de instancias distintas se serializan: ninguna operación revienta ni corrompe el archivo.
    import threading

    p = tmp_path / "l.json"
    SubmitLedger(p).mark_inflight("seed")                       # que exista un archivo válido para leer
    errors: list = []

    def writes(base: str):
        try:
            for i in range(30):
                SubmitLedger(p)._set(f"{base}-{i}", INFLIGHT)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    def reads():
        try:
            for _ in range(60):
                L = SubmitLedger(p)
                L.selfcheck()
                L.state("seed")
                L.entry("seed")
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=writes, args=("a",)),
               threading.Thread(target=writes, args=("b",)),
               threading.Thread(target=reads),
               threading.Thread(target=reads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors                                  # ningún WinError 5 / excepción cruda de plataforma
    assert SubmitLedger(p).state("seed") == INFLIGHT           # el archivo sigue coherente (no torn/corrupto)


def test_claim_allowed_from_permits_forced_reclaim(tmp_path):
    L = SubmitLedger(tmp_path / "l.json")
    L.mark_ambiguous("k")
    assert L.claim("k")[1] is False                       # default (solo none) NO reclama un ambiguo
    prev, won = L.claim("k", allowed_from=(NONE, INFLIGHT, AMBIGUOUS))   # force_resubmit
    assert won is True and prev == AMBIGUOUS and L.state("k") == INFLIGHT
