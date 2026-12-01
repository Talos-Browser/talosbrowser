"""Tests del diario/checkpoint (reanudación de la Fase 1, ya construido en la 0)."""
from talos.journal import DONE, FAILED, SKIPPED, Journal


def test_record_is_done_and_resume():
    j = Journal("r", "q")
    j.record(0, "goto", DONE, url="u0")
    j.record(1, "fill", SKIPPED)              # opcional que falló → cuenta como completado
    assert j.is_done(0) and j.is_done(1)
    assert j.resume_from() == 2               # reanuda después de los dos completados


def test_failed_step_resumes_there():
    j = Journal("r", "q")
    j.record(0, "goto", DONE)
    j.record(1, "fill", FAILED, error="boom")  # fallo NO es 'done' → se reanuda AHÍ
    assert not j.is_done(1)
    assert j.resume_from() == 1
    assert j.last_error() == "boom"


def test_record_updates_in_place():
    j = Journal("r", "q")
    j.record(0, "goto", FAILED, error="e1")
    j.record(0, "goto", DONE, url="ok")        # reintento: actualiza el MISMO registro
    assert len([r for r in j.records if r.index == 0]) == 1
    assert j.is_done(0)


def test_roundtrip_json():
    j = Journal("r", "q")
    j.record(0, "goto", DONE, url="u", selector_used="#x", dom_hash="abc")
    j2 = Journal.from_json(j.to_json())
    assert j2.to_dict() == j.to_dict()
    assert j2.records[0].selector_used == "#x"
    assert j2.records[0].dom_hash == "abc"
