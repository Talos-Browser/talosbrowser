"""Hypothesis: datos en disco (diario, ledgers, cuarentena). Escribir -> leer es exacto y un archivo
cortado en un byte cualquiera no inventa nada (RN-02, at-most-once)."""
import json
import tempfile
from pathlib import Path

import os

import pytest

pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st  # noqa: E402


def _N(n):
    """Con el perfil «hondo» manda el perfil (3000 ejemplos); con el de la suite, ``n`` para que el archivo tarde poco."""
    return {} if os.environ.get("TALOS_HYPOTHESIS") == "hondo" else {"max_examples": n}

from talos import dlq, durable, journal, submitledger  # noqa: E402

# texto con de todo: separadores de línea raros de Unicode, controles, sustitutos, no-BMP
_TXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",)) | st.sampled_from([" ", " ", "\x85",
                                                                                     "\x0b", "\x0c", "\x1c", "\r",
                                                                                     "\n", "\U0001F600"]),
               max_size=20)
_CLAVE = _TXT.filter(lambda s: True)


def _dir():
    return tempfile.TemporaryDirectory(ignore_cleanup_errors=True)


# ---- IdempotencyLedger ---------------------------------------------------------------------------------------
@given(st.lists(_CLAVE, max_size=8), st.lists(st.one_of(st.none(), st.dictionaries(st.text(max_size=4), _TXT,
                                                                                  max_size=2)), max_size=8))
def test_idempotency_ledger_escribir_leer_exacto(claves, metas):
    """Docstring de ``IdempotencyLedger``: tras reiniciar (instancia nueva) ``seen`` es True para TODA clave marcada,
    cualesquiera sus caracteres (incluidos U+2028/U+0085/controles), y para ninguna otra."""
    with _dir() as d:
        led = durable.IdempotencyLedger(Path(d) / "i.jsonl")
        for i, k in enumerate(claves):
            led.mark(k, meta=metas[i % len(metas)] if metas else None)
        otra = durable.IdempotencyLedger(Path(d) / "i.jsonl")
        assert otra.keys() == set(claves)
        assert all(otra.seen(k) for k in claves)


@settings(**_N(60))
@given(st.lists(_CLAVE, min_size=1, max_size=6), st.data(), _CLAVE)
def test_idempotency_ledger_cortado_en_cualquier_byte(claves, data, nueva):
    """Un corte en CUALQUIER byte del archivo (docstring: lectura tolerante, «radio de daño = esa única clave»):
    todo lo recuperado fue marcado (no inventa); toda clave cuya línea completa quedó antes del corte se recupera; y
    una marca nueva tras el corte sobrevive a un reinicio sin fusionarse con el fragmento."""
    with _dir() as d:
        p = Path(d) / "i.jsonl"
        led = durable.IdempotencyLedger(p)
        for k in claves:
            led.mark(k)
        raw = p.read_bytes()
        corte = data.draw(st.integers(0, len(raw)))
        p.write_bytes(raw[:corte])
        rec = durable.IdempotencyLedger(p)
        assert rec.keys() <= set(claves)
        completas, pos = set(), 0
        for linea in raw.split(b"\n")[:-1]:
            pos += len(linea) + 1
            if pos <= corte:
                completas.add(json.loads(linea)["key"])
        assert completas <= rec.keys()
        rec.mark(nueva)
        assert nueva in durable.IdempotencyLedger(p).keys()


# ---- Journal -------------------------------------------------------------------------------------------------
_REG = st.tuples(st.integers(0, 6), _TXT, st.sampled_from([journal.PENDING, journal.DONE, journal.FAILED,
                                                          journal.SKIPPED, journal.DRY_RUN_SKIP]),
                 st.one_of(st.none(), _TXT), st.one_of(st.none(), _TXT))


def _diario(regs, query, meta):
    j = journal.Journal(recipe_name="r", query=query, recipe_hash="h", meta=meta)
    for i, a, s, e, u in regs:
        j.record(i, a, s, error=e, url=u)
    return j


@given(st.lists(_REG, max_size=6), _TXT, st.dictionaries(st.text(max_size=5), st.integers() | _TXT, max_size=3))
def test_journal_json_y_archivo_exactos(regs, query, meta):
    """``Journal.to_json -> from_json`` y ``save -> load`` devuelven el mismo diario (docstring de ``save``)."""
    j = _diario(regs, query, meta)
    assert journal.Journal.from_json(j.to_json()) == j
    with _dir() as d:
        j.save(Path(d) / "c.json")
        assert journal.Journal.load(Path(d) / "c.json") == j
        assert not list(Path(d).glob("*.tmp"))


@settings(**_N(60))
@given(st.lists(_REG, min_size=1, max_size=5), st.data())
def test_journal_cortado_empieza_limpio_sin_inventar(regs, data):
    """Un checkpoint cortado en cualquier byte (docstring de ``load_or_new``: «checkpoint corrupto: se empieza
    limpio») da el diario completo (corte al final) o uno NUEVO sin registros: nunca uno a medias."""
    j = _diario(regs, "q", {})
    with _dir() as d:
        p = Path(d) / "c.json"
        j.save(p)
        raw = p.read_bytes()
        corte = data.draw(st.integers(0, len(raw)))
        p.write_bytes(raw[:corte])
        got = journal.Journal.load_or_new(p, "r", "q", "h")
        assert got == j or (got.records == [] and got.query == "q")


# ---- Quarantine (DLQ) ----------------------------------------------------------------------------------------
@given(_TXT, _TXT, _TXT, _TXT, st.one_of(st.none(), _TXT), st.one_of(st.none(), _TXT))
def test_quarantine_escribir_leer_exacto(recipe, query, reason, outcome, evidence, idem):
    """Sin ``redact_pii`` lo guardado es lo recibido (``reason`` recortado a 300), un registro por llamada."""
    with _dir() as d:
        q = dlq.Quarantine(Path(d) / "q")
        q.record(recipe, query, reason, outcome, evidence=evidence, idem_key=idem)
        (item,) = q.items()
        assert item["recipe"] == str(recipe) and item["query"] == str(query or "")
        assert item["reason"] == str(reason or "")[:300] and item["outcome"] == str(outcome or "")
        assert item.get("evidence") == (str(evidence) if evidence else None)
        assert item.get("idem_key") == (str(idem) if idem else None)


@given(st.text(alphabet="0123456789", min_size=6, max_size=12), st.text(alphabet="abc xyz.:", max_size=15),
       st.text(alphabet="abc xyz.:", max_size=15))
def test_quarantine_redact_pii_no_deja_la_consulta_en_claro(cedula, antes, despues):
    """Con ``redact_pii`` la consulta (p. ej. una cédula) no queda en claro ni en ``query``, ni en ``reason`` (el
    portal la ecoa), ni en la clave de idempotencia por defecto (``json.dumps([receta, consulta])``)."""
    with _dir() as d:
        q = dlq.Quarantine(Path(d) / "q", redact_pii=True)
        p = q.record("rec", cedula, f"{antes}{cedula}{despues}", "x", idem_key=json.dumps(["rec", cedula]))
        assert cedula not in p.read_text(encoding="utf-8")


@settings(**_N(40))
@given(st.lists(_TXT, min_size=1, max_size=4), st.data())
def test_quarantine_archivo_cortado_no_rompe_la_cola(motivos, data):
    """Un archivo de la cola cortado en un byte cualquiera se salta; los demás se leen (docstring de ``items``)."""
    with _dir() as d:
        q = dlq.Quarantine(Path(d) / "q")
        rutas = [q.record("r", "q", m, "o") for m in motivos]
        rota = data.draw(st.sampled_from(rutas))
        raw = rota.read_bytes()
        rota.write_bytes(raw[:data.draw(st.integers(0, len(raw) - 1))])
        assert len(q.items()) == len(rutas) - 1


# ---- SubmitLedger --------------------------------------------------------------------------------------------
_OPS = st.lists(st.tuples(st.sampled_from(["claim", "inflight", "committed", "ambiguous", "not_sent"]),
                          st.sampled_from(["k1", "k2", "k "])), max_size=10)


def _aplicar(led, modelo, op, k):
    cur = modelo.get(k, submitledger.NONE)
    if op == "claim":
        got = led.claim(k)
        assert got == (cur, cur == submitledger.NONE)
        if cur == submitledger.NONE:
            modelo[k] = submitledger.INFLIGHT
    elif op == "inflight":
        led.mark_inflight(k)
        modelo[k] = submitledger.INFLIGHT
    elif op == "committed":
        led.mark_committed(k, receipt="r")
        modelo[k] = submitledger.COMMITTED
    elif op == "ambiguous":
        led.mark_ambiguous(k, reason="x")
        modelo[k] = submitledger.AMBIGUOUS
    else:
        led.mark_not_sent(k)
        if cur not in (submitledger.COMMITTED, submitledger.AMBIGUOUS):
            modelo[k] = submitledger.NONE


@settings(**_N(40))
@given(_OPS)
def test_submit_ledger_coincide_con_su_modelo_y_persiste(ops):
    """Máquina de estados del ledger: ``claim`` solo desde ``none``, y ``mark_not_sent`` nunca baja un ``committed`` o
    ``ambiguous`` (docstrings): el estado leído de una instancia NUEVA es el del modelo."""
    with _dir() as d:
        p = Path(d) / "s.json"
        led, modelo = submitledger.SubmitLedger(p), {}
        for op, k in ops:
            _aplicar(led, modelo, op, k)
        otra = submitledger.SubmitLedger(p)
        for k in {"k1", "k2", "k "}:
            assert otra.state(k) == modelo.get(k, submitledger.NONE)


@settings(**_N(40))
@given(st.lists(st.sampled_from(["claim", "committed", "ambiguous"]), min_size=1, max_size=4), st.data())
def test_submit_ledger_cortado_falla_cerrado(ops, data):
    """Un ledger cortado en cualquier byte NO se lee como «fresco»: lanza ``LedgerCorrupt`` (fail-closed, el runner no
    envía) o devuelve el estado real; nunca ``none`` para una clave que estaba marcada."""
    with _dir() as d:
        p = Path(d) / "s.json"
        led, modelo = submitledger.SubmitLedger(p), {}
        for op in ops:
            _aplicar(led, modelo, op, "k1")
        raw = p.read_bytes()
        p.write_bytes(raw[:data.draw(st.integers(0, len(raw)))])
        try:
            got = submitledger.SubmitLedger(p).state("k1")
        except submitledger.LedgerCorrupt:
            return
        assert got == modelo["k1"]
