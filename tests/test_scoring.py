"""Tests del scoring de evaluación (puro): clases de confusión, P/R/F1, casos, grupos, invariantes de escritura."""
from talos.scoring import (MISS, SPURIOUS, TN, TP, WRONG, Counts, WriteCaseResult, aggregate,
                           classify, match, score_case, score_group)


# --- clasificación por campo (RN-02: MISS != WRONG != SPURIOUS) -----------------------------------
def test_classify_five_classes():
    assert classify("JUAN", "JUAN") == TP
    assert classify("JUAN", None) == MISS                 # esperaba valor, hubo None
    assert classify("JUAN", "PEDRO") == WRONG             # esperaba A, hubo B
    assert classify(None, None) == TN                     # correcto-nulo
    assert classify(None, "INVENTADO") == SPURIOUS        # se inventó un dato (viola RN-02)
    assert classify("", "") == TN and classify("", "x") == SPURIOUS


def test_tolerances():
    assert match("VIGENTE", "vigente", "normalized") is True    # normaliza case/espacios
    assert match("VIGENTE", "vigente", "exact") is False
    assert match("A B", " a   b ", "normalized") is True
    assert match(None, "01/02/2020", r"regex:^\d{2}/\d{2}/\d{4}$") is True
    assert match(None, "2020-01-02", r"regex:^\d{2}/\d{2}/\d{4}$") is False
    assert classify("x", "y", "regex:^y$") == TP           # regex: got cumple el patrón


# --- P/R/F1 -----------------------------------------------------------------------------------------
def test_counts_prf():
    c = Counts(tp=8, miss=1, wrong=1, spurious=0)
    assert round(c.precision, 3) == round(8 / 9, 3)        # tp/(tp+wrong+spurious)
    assert round(c.recall, 3) == round(8 / 10, 3)          # tp/(tp+wrong+miss)
    assert 0 < c.f1 < 1


def test_counts_empty_is_perfect():
    c = Counts()
    assert c.precision == 1.0 and c.recall == 1.0          # sin nada que juzgar → 1.0 (no divide por cero)


# --- casos ------------------------------------------------------------------------------------------
def test_score_case_exact_and_hard():
    exp = {"nombre": "JUAN PEREZ", "veredicto": "NO REGISTRA", "cert": None}
    got = {"nombre": "juan perez", "veredicto": "NO REGISTRA", "cert": None}
    s = score_case(exp, got, critical=["veredicto"])
    assert s.exact is True and s.counts.tp == 2 and s.counts.tn == 1 and s.hard_failures == []


def test_score_case_wrong_critical_is_hard():
    s = score_case({"veredicto": "NO REGISTRA"}, {"veredicto": "REGISTRA"}, critical=["veredicto"])
    assert not s.exact and len(s.hard_failures) == 1 and s.hard_failures[0].cls == WRONG


def test_score_case_spurious_is_always_hard():
    s = score_case({"cert": None}, {"cert": "INVENTADO"})   # sin declararlo crítico
    assert s.hard_failures and s.hard_failures[0].cls == SPURIOUS


def test_score_case_ignore_volatile_fields():
    exp = {"veredicto": "OK", "fecha_generacion": "01/01/2020"}
    got = {"veredicto": "OK", "fecha_generacion": "02/02/2021"}   # difiere pero es volátil
    s = score_case(exp, got, ignore=["fecha_generacion"])
    assert s.exact is True and s.counts.tp == 1


# --- agregación ------------------------------------------------------------------------------------
def test_aggregate_micro_macro_exact_rate():
    c1 = score_case({"a": "x", "b": "y"}, {"a": "x", "b": "y"})    # exacto
    c2 = score_case({"a": "x", "b": "y"}, {"a": "x", "b": "z"})    # 1 wrong
    r = aggregate([c1, c2])
    assert r.n_cases == 2 and r.exact_cases == 1 and r.exact_rate == 0.5
    assert r.micro.tp == 3 and r.micro.wrong == 1
    assert 0 < r.macro_f1 < 1


# --- grupos (alineación de filas) ------------------------------------------------------------------
def test_score_group_aligned_by_key():
    exp = [{"acto": "R1", "sancion": "MULTA"}, {"acto": "R2", "sancion": "SUSP"}]
    got = [{"acto": "R2", "sancion": "SUSP"}, {"acto": "R1", "sancion": "MULTA"}]   # orden distinto
    c = score_group(exp, got, key="acto")
    assert c.tp == 2 and c.miss == 0 and c.spurious == 0


def test_score_group_missing_and_extra_rows():
    exp = [{"acto": "R1"}, {"acto": "R2"}]
    got = [{"acto": "R1"}, {"acto": "R3"}]                 # falta R2, sobra R3
    c = score_group(exp, got, key="acto")
    assert c.tp == 1 and c.miss == 1 and c.spurious == 1


def test_score_group_wrong_cell_in_aligned_row():
    exp = [{"acto": "R1", "sancion": "MULTA"}]
    got = [{"acto": "R1", "sancion": "SUSPENSION"}]        # fila alinea por acto pero la celda difiere
    c = score_group(exp, got, key="acto")
    assert c.wrong == 1 and c.tp == 0


def test_score_group_no_key_uses_overlap():
    exp = [{"a": "1", "b": "x"}]
    got = [{"a": "1", "b": "x"}]
    assert score_group(exp, got).tp == 1


# --- escritura: invariantes duras ------------------------------------------------------------------
def test_write_result_ok():
    w = WriteCaseResult("committed", "committed", 1, 1, escaped=0)
    assert w.ok and not w.hard_violation


def test_write_double_send_is_hard():
    w = WriteCaseResult("already_done", "committed", expected_post_count=1, got_post_count=2)
    assert w.double_send and w.hard_violation


def test_write_false_commit_is_hard():
    w = WriteCaseResult("quarantined", "committed", expected_post_count=0, got_post_count=1)
    assert w.false_commit and w.hard_violation


def test_write_escaped_is_hard():
    w = WriteCaseResult("committed", "committed", 1, 1, escaped=1)
    assert w.hard_violation and not w.ok


def test_write_false_quarantine_is_soft():
    w = WriteCaseResult("committed", "quarantined", expected_post_count=1, got_post_count=0)
    assert w.false_quarantine and not w.hard_violation      # pérdida de precisión, no invariante rota
