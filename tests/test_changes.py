"""Tests de change-tracking (F4): diff SIMÉTRICO (BUG-C), gate de salud (RN-02), RFC 6902, SnapshotStore
atómico/fail-open, e integración en run(). Sin navegador ni red."""
import json
import os
from pathlib import Path
from typing import List
from unittest import mock

from talos.changes import (ChangeLog, SnapshotStore, symmetric_diff, to_json_patch, track)
from talos.runner import RecipeRunner, RunResult


# --- symmetric_diff (BUG-C: NO reusar drift.compare) -----------------------------------------------
def test_symmetric_diff_add_remove_modify():
    d = symmetric_diff({"a": "1", "b": "2"}, {"a": "1", "b": "9", "c": "3"})
    assert {c["field"] for c in d} == {"b", "c"}          # b modificado, c agregado; a igual → omitido


def test_symmetric_diff_detects_removal():
    d = symmetric_diff({"sancion": "si"}, {})            # campo que DESAPARECE (drift.compare lo perdería)
    assert d == [{"field": "sancion", "before": "si", "after": None}]


def test_symmetric_diff_norm_whitespace_case():
    assert symmetric_diff({"e": "VIGENTE"}, {"e": "  vigente "}) == []   # normalizado → igual


def test_symmetric_diff_ignore():
    assert symmetric_diff({"e": "x", "nro": "A"}, {"e": "x", "nro": "B"}, ignore=("nro",)) == []


# --- to_json_patch (RFC 6902) ----------------------------------------------------------------------
def test_json_patch_ops():
    ch = [{"field": "a", "before": None, "after": "x"},
          {"field": "b", "before": "1", "after": None},
          {"field": "c", "before": "1", "after": "2"}]
    assert to_json_patch(ch) == [{"op": "add", "path": "/a", "value": "x"},
                                 {"op": "remove", "path": "/b"},
                                 {"op": "replace", "path": "/c", "value": "2"}]


# --- SnapshotStore ---------------------------------------------------------------------------------
def test_snapshotstore_put_get_keys(tmp_path):
    s = SnapshotStore(tmp_path)
    s.put("recipe|123", {"key": "recipe|123", "data": {"a": 1}, "norm_hash": "h", "version": 1})
    assert s.get("recipe|123")["data"] == {"a": 1}
    assert s.keys() == ["recipe|123"]
    assert s.get("no-existe") is None


def test_snapshotstore_corrupt_is_fail_open(tmp_path):
    s = SnapshotStore(tmp_path)
    s.put("k", {"key": "k", "data": {"a": 1}, "norm_hash": "h", "version": 1})
    s._path("k").write_text("{ roto", encoding="utf-8")
    assert s.get("k") is None                            # corrupto → None (fail-OPEN; nada irreversible depende)


def test_snapshotstore_put_usa_tmp_unico_por_escritura(tmp_path):
    """Dos escrituras concurrentes de la MISMA clave (change_store compartido en el crawl paralelo) NO deben
    pisarse el mismo temporal: el tmp lleva pid+uuid. Con un tmp FIJO ('<hash>.json.tmp'), 8 write_text
    simultáneos al MISMO archivo se truncarían entre sí; con nombre único cada tmp queda ÍNTEGRO (JSON válido).
    (El ``os.replace`` se intercepta como no-op: la carrera de renombrado al MISMO destino es una realidad del
    SO en Windows, ajena a este fix; aquí se verifica la unicidad del tmp y la ausencia de truncamiento.)"""
    import threading

    s = SnapshotStore(tmp_path)
    tmps: List[str] = []
    lock = threading.Lock()

    def _spy_replace(src, dst):                          # no-op: sólo registra el tmp (no renombra en carrera)
        with lock:
            tmps.append(str(src))

    barrier = threading.Barrier(8)

    def _writer(n):
        barrier.wait()                                   # alinear los 8 write_text en el instante de máximo riesgo
        s.put("recipe|123", {"key": "recipe|123", "data": {"w": n}, "norm_hash": "h", "version": n})

    with mock.patch.object(os, "replace", _spy_replace):
        threads = [threading.Thread(target=_writer, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert len(set(tmps)) == len(tmps) == 8              # 8 escrituras → 8 tmp DISTINTOS (nada de tmp fijo)
    for tp in tmps:                                      # cada tmp es JSON COMPLETO: nadie truncó a nadie
        loaded = json.loads(Path(tp).read_text(encoding="utf-8"))
        assert loaded["key"] == "recipe|123"


# --- track ------------------------------------------------------------------------------------------
def test_track_new_then_same_then_changed(tmp_path):
    s = SnapshotStore(tmp_path)
    cs1 = track(RunResult("r", "1", ok=True, data={"estado": "vigente", "plazo": "12"}), s)
    assert cs1.status == "new" and cs1.changes == []

    cs2 = track(RunResult("r", "1", ok=True, data={"estado": "VIGENTE ", "plazo": "12"}), s)
    assert cs2.status == "same"                          # normalizado → sin cambio

    cs3 = track(RunResult("r", "1", ok=True, data={"estado": "liquidado", "plazo": "12"}), s)
    assert cs3.status == "changed"
    assert cs3.changes == [{"field": "estado", "before": "vigente", "after": "liquidado"}]
    assert cs3.patch == [{"op": "replace", "path": "/estado", "value": "liquidado"}]
    assert cs3.before_hash and cs3.after_hash and cs3.before_hash != cs3.after_hash


def test_track_detects_removal(tmp_path):
    s = SnapshotStore(tmp_path)
    track(RunResult("r", "1", ok=True, data={"sancion": "si", "estado": "x"}), s)
    cs = track(RunResult("r", "1", ok=True, data={"estado": "x"}), s)     # 'sancion' desaparece
    assert cs.status == "changed"
    assert {"field": "sancion", "before": "si", "after": None} in cs.changes   # BUG-C: baja detectada


def test_track_ignore_only_change_is_same(tmp_path):
    s = SnapshotStore(tmp_path)
    track(RunResult("r", "1", ok=True, data={"estado": "x", "nro_cert": "A1"}), s)
    cs = track(RunResult("r", "1", ok=True, data={"estado": "x", "nro_cert": "B2"}), s, ignore=("nro_cert",))
    assert cs.status == "same"                           # solo cambió un campo ignorado → sin veredicto de cambio


def test_track_health_gate_blocked_no_verdict_baseline_intact(tmp_path):
    s = SnapshotStore(tmp_path)
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)   # base sana
    blocked = RunResult("r", "1", ok=False, data={"estado": ""}, meta={"contract": {"blocked": True}})
    assert track(blocked, s) is None                    # página BLOCKED → sin veredicto (RN-02)
    assert s.get("r|1")["data"] == {"estado": "vigente"}   # base INTACTA (no envenenada por el throttle)


def test_track_empty_data_no_verdict(tmp_path):
    assert track(RunResult("r", "1", ok=True, data={}), SnapshotStore(tmp_path)) is None


def test_track_require_evidence_flags_missing(tmp_path):
    s = SnapshotStore(tmp_path)
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)
    cs = track(RunResult("r", "1", ok=True, data={"estado": "liquidado"}), s, require_evidence=True)
    assert cs.status == "changed" and cs.meta.get("evidence_missing") is True   # cambio sin evidencia → revisar


# --- integración en run() (_emit_change) -----------------------------------------------------------
def test_emit_change_stashes_meta_and_notifies_and_logs(tmp_path):
    s = SnapshotStore(tmp_path / "snap")
    clog = tmp_path / "clog"
    track(RunResult("r", "1", ok=True, data={"estado": "vigente"}), s)   # base
    rr = RunResult("r", "1", ok=True, data={"estado": "liquidado"})
    seen = []
    RecipeRunner._emit_change(rr, s, (), str(clog), lambda oc, r: seen.append(oc))
    assert rr.meta["change"]["status"] == "changed" and "estado" in rr.meta["change"]["fields"]
    assert seen == ["changed"]                          # notifica SOLO en cambio real
    assert len(ChangeLog(clog).items()) == 1            # y lo registra en la bitácora


def test_emit_change_same_no_notify(tmp_path):
    s = SnapshotStore(tmp_path / "snap")
    track(RunResult("r", "1", ok=True, data={"estado": "x"}), s)
    rr = RunResult("r", "1", ok=True, data={"estado": "x"})
    seen = []
    RecipeRunner._emit_change(rr, s, (), None, lambda oc, r: seen.append(oc))
    assert rr.meta["change"]["status"] == "same" and seen == []   # 'same' no molesta con alertas
