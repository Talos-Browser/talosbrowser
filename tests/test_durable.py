"""Tests de las primitivas de ejecución DURABLE (talos/durable.py).

Sin red ni navegador: el ``sleeper`` de :func:`with_retry` se INYECTA (un fake que registra las esperas en vez de
dormir) y el :class:`IdempotencyLedger` trabaja sobre ``tmp_path``. Cubren: idempotencia (mark+seen, round-trip de
persistencia, la 2ª ejecución se salta), reintento (N intentos + backoff exponencial 100/200/400, retry_on
selectivo, éxito eventual, on_give_up) y compensación (undos en orden INVERSO, best-effort ante un undo que falla).
"""
import json

import pytest

from talos.durable import (IdempotencyLedger, SagaError, run_with_compensation, sleep_ms, with_retry)


# =====================================================================================================
# 1) IdempotencyLedger — at-most-once
# =====================================================================================================
def test_mark_then_seen(tmp_path):
    led = IdempotencyLedger(tmp_path / "idem.jsonl")
    assert led.seen("k1") is False
    assert led.mark("k1") is True                 # 1ª vez: la registra
    assert led.seen("k1") is True


def test_mark_second_time_is_noop_and_not_duplicated(tmp_path):
    p = tmp_path / "idem.jsonl"
    led = IdempotencyLedger(p)
    assert led.mark("k") is True
    assert led.mark("k") is False                 # 2ª vez: ya estaba → no re-marca (at-most-once)
    lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1                        # y NO duplicó la línea en disco


def test_persists_round_trip_new_instance(tmp_path):
    p = tmp_path / "idem.jsonl"
    IdempotencyLedger(p).mark("k", meta={"receipt": "R-9"})
    led2 = IdempotencyLedger(p)                    # instancia NUEVA reconstruye del disco (re-leíble)
    assert led2.seen("k") is True
    rec = json.loads(p.read_text(encoding="utf-8").splitlines()[0])
    assert rec["key"] == "k" and rec["meta"] == {"receipt": "R-9"} and "at" in rec


def test_at_most_once_skips_second_execution(tmp_path):
    # Patrón real: la acción irreversible corre UNA sola vez aunque el 'run' pase dos veces (procesos distintos).
    led_path = tmp_path / "idem.jsonl"
    calls = []

    def run_once():
        led = IdempotencyLedger(led_path)         # cada corrida abre el ledger desde disco
        key = "pago-42"
        if led.seen(key):
            return "skipped"
        calls.append(key)                         # <- efecto IRREVERSIBLE (se debe dar UNA vez)
        led.mark(key)
        return "done"

    assert run_once() == "done"
    assert run_once() == "skipped"                # 2ª corrida ve la marca → se salta
    assert calls == ["pago-42"]                   # ocurrió EXACTAMENTE una vez


def test_tolerates_corrupt_last_line(tmp_path):
    p = tmp_path / "idem.jsonl"
    IdempotencyLedger(p).mark("good")
    with p.open("a", encoding="utf-8") as fh:
        fh.write('{"key": "torn"')                # línea truncada (simula corte a mitad de un append)
    led2 = IdempotencyLedger(p)
    assert led2.seen("good") is True              # la clave buena SOBREVIVE
    assert led2.seen("torn") is False             # la truncada se ignora (radio de daño = esa única clave)


def test_torn_last_line_no_fusiona_con_el_siguiente_append(tmp_path):
    # Hallazgo media (fail-OPEN): un append TORN (fragmento sin '\n' final) NO debe fusionarse con el siguiente
    # append en una sola línea inválida (perdería AMBAS claves y re-ejecutaría lo irreversible). El '\n' de guarda
    # aísla el fragmento como su propia línea corrupta → la clave buena siguiente sobrevive.
    p = tmp_path / "idem.jsonl"
    IdempotencyLedger(p).mark("a")
    with p.open("a", encoding="utf-8") as fh:
        fh.write('{"key": "a2", "at": "')             # append TORN: se cortó a mitad, sin '\n'
    led = IdempotencyLedger(p)                          # reinicio: 'a2' truncada se salta
    assert led.mark("b") is True                        # marca la irreversible 'b' a continuación del torn
    # segundo reinicio: 'b' DEBE seguir vista (no fusionada con el fragmento torn → no se re-ejecuta)
    led2 = IdempotencyLedger(p)
    assert led2.seen("a") is True                        # la clave buena original sobrevive
    assert led2.seen("b") is True                        # y la nueva NO se perdió por fusión (radio de daño acotado)
    assert led2.seen("a2") is False                      # el fragmento torn sigue siendo la única baja


def test_keys_and_len_and_contains(tmp_path):
    led = IdempotencyLedger(tmp_path / "idem.jsonl")
    led.mark("a"); led.mark("b")
    assert led.keys() == {"a", "b"}
    assert len(led) == 2
    assert ("a" in led) and ("z" not in led)


def test_missing_file_is_empty_not_error(tmp_path):
    led = IdempotencyLedger(tmp_path / "no_existe.jsonl")   # inexistente = fresco (no lanza)
    assert len(led) == 0 and led.seen("x") is False


# =====================================================================================================
# 2) with_retry — reintento + backoff exponencial (sleeper inyectable)
# =====================================================================================================
def test_retry_exhausts_and_records_exponential_backoff():
    waits = []
    calls = {"n": 0}

    def always_fail():
        calls["n"] += 1
        raise ValueError("boom")

    with pytest.raises(ValueError):
        with_retry(always_fail, attempts=4, backoff_ms=100, factor=2.0, sleeper=waits.append)
    assert calls["n"] == 4                         # 4 intentos
    assert waits == [100, 200, 400]               # 3 esperas EXPONENCIALES entre intentos (no duerme tras el último)


def test_retry_returns_on_eventual_success():
    waits = []
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("transitorio")
        return "ok"

    assert with_retry(flaky, attempts=5, backoff_ms=100, factor=2.0, sleeper=waits.append) == "ok"
    assert calls["n"] == 3                         # paró en el primer éxito
    assert waits == [100, 200]                     # sólo durmió entre los dos fallos previos


def test_retry_on_is_selective_reraises_immediately():
    waits = []
    calls = {"n": 0}

    def raises_value():
        calls["n"] += 1
        raise ValueError("no-transitorio")

    with pytest.raises(ValueError):
        with_retry(raises_value, attempts=5, retry_on=KeyError, sleeper=waits.append)
    assert calls["n"] == 1                          # NO reintentó (ValueError no está en retry_on)
    assert waits == []                              # ni durmió


def test_retry_on_accepts_tuple_of_types():
    waits = []
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        raise (KeyError if calls["n"] == 1 else ValueError)("x")

    with pytest.raises(ValueError):
        with_retry(flaky, attempts=5, backoff_ms=100, factor=2.0,
                   retry_on=(KeyError, ValueError), sleeper=waits.append)
    assert calls["n"] == 5                          # ambos tipos son retryables → agota los intentos
    assert waits == [100, 200, 400, 800]


def test_retry_on_give_up_called_with_last_exception():
    seen = {}

    def boom():
        raise RuntimeError("x")

    def giveup(exc):
        seen["exc"] = exc

    with pytest.raises(RuntimeError):
        with_retry(boom, attempts=2, sleeper=lambda _ms: None, on_give_up=giveup)
    assert isinstance(seen["exc"], RuntimeError)    # recibió la ÚLTIMA excepción


def test_retry_single_attempt_does_not_sleep():
    waits = []
    with pytest.raises(ValueError):
        with_retry(lambda: (_ for _ in ()).throw(ValueError("x")), attempts=1, sleeper=waits.append)
    assert waits == []                              # attempts=1 → un intento, cero esperas


def test_sleep_ms_converts_to_seconds(monkeypatch):
    slept = {}
    monkeypatch.setattr("talos.durable.time.sleep", lambda s: slept.__setitem__("s", s))
    sleep_ms(250)
    assert slept["s"] == 0.25                       # el sleeper real convierte ms→s para time.sleep


# =====================================================================================================
# 3) run_with_compensation — saga (undo en orden inverso)
# =====================================================================================================
def test_compensation_runs_undos_in_reverse_on_failure():
    log = []

    def do_a():   log.append("do:A"); return "A"
    def undo_a(): log.append("undo:A")
    def do_b():   log.append("do:B"); return "B"
    def undo_b(): log.append("undo:B")
    def do_c():   log.append("do:C"); raise RuntimeError("C explotó")   # este do FALLA
    def undo_c(): log.append("undo:C")                                  # su do no completó → NO se ejecuta
    def do_d():   log.append("do:D")                                    # nunca corre
    def undo_d(): log.append("undo:D")

    with pytest.raises(SagaError) as ei:
        run_with_compensation([(do_a, undo_a), (do_b, undo_b), (do_c, undo_c), (do_d, undo_d)])
    # A y B se hicieron; C falló; D no corrió. Compensación en orden INVERSO: undo:B, luego undo:A. C sin deshacer.
    assert log == ["do:A", "do:B", "do:C", "undo:B", "undo:A"]
    assert ei.value.step_index == 2
    assert isinstance(ei.value.original, RuntimeError)
    assert ei.value.__cause__ is ei.value.original                     # encadenado (traza a la raíz)
    assert ei.value.compensation_errors == []


def test_compensation_all_success_returns_results_and_no_undo():
    log = []

    def do_a():   log.append("do:A"); return 1
    def do_b():   log.append("do:B"); return 2

    out = run_with_compensation([(do_a, lambda: log.append("undo:A")),
                                 (do_b, lambda: log.append("undo:B"))])
    assert out == [1, 2]                             # devuelve los resultados de cada do, en orden
    assert log == ["do:A", "do:B"]                   # ningún undo: todo salió bien


def test_step_malformado_a_mitad_de_saga_lanza_antes_de_efectos():
    # Hallazgo media: un step malformado en i>0 NO debe escapar tras ejecutar do() previos sin compensar. Al
    # validar la forma de TODOS los pasos ANTES de correr cualquier do(), un step malo aborta SIN causar efectos.
    efectos = []

    def do0():   efectos.append("do0"); return 0
    def undo0(): efectos.append("undo0")

    with pytest.raises(TypeError):
        run_with_compensation([(do0, undo0), (lambda: None,)])   # 2º paso con 1 sola posición (bug del caller)
    assert efectos == []                                          # do0 NUNCA corrió → nada que compensar


def test_step_con_no_callables_lanza_antes_de_efectos():
    efectos = []

    def do0():   efectos.append("do0")
    def undo0(): efectos.append("undo0")

    with pytest.raises(TypeError):
        run_with_compensation([(do0, undo0), ("no-callable", "tampoco")])
    assert efectos == []                                          # validado antes de ejecutar: sin efectos


def test_compensation_is_best_effort_when_an_undo_raises():
    log = []

    def do_a():   log.append("do:A")
    def undo_a(): log.append("undo:A")
    def do_b():   log.append("do:B")
    def undo_b(): log.append("undo:B"); raise RuntimeError("undo B falló")   # un undo revienta
    def do_c():   log.append("do:C"); raise ValueError("C explotó")

    with pytest.raises(SagaError) as ei:
        run_with_compensation([(do_a, undo_a), (do_b, undo_b), (do_c, lambda: log.append("undo:C"))])
    # undo:B lanza, pero undo:A IGUAL corre (best-effort, reverso). El fallo del undo queda anotado.
    assert log == ["do:A", "do:B", "do:C", "undo:B", "undo:A"]
    assert [idx for idx, _ in ei.value.compensation_errors] == [1]          # el undo del paso 1 (B) falló
    assert isinstance(ei.value.compensation_errors[0][1], RuntimeError)
