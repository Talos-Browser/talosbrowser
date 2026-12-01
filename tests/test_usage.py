"""Tests de la contabilidad de tokens compartida (ruta Source + ruta receta) y del gobernador de Talos.run."""
from talos._usage import distinct_usage_models, merge_usage


class _U:
    def __init__(self, totals):
        self._t = totals

    def usage_totals(self):
        return self._t

    def reset_usage(self):
        return []


def test_distinct_usage_models_dedup_y_filtra():
    a, b = _U({}), _U({})
    assert len(distinct_usage_models(a, b, a)) == 2          # 'a' repetido no se duplica
    assert distinct_usage_models(None, None) == []
    assert distinct_usage_models(object()) == []            # sin usage_totals → ignorado


def test_merge_usage_suma():
    a = _U({"calls": 1, "input_tokens": 10, "output_tokens": 5,
            "by_purpose": {"extract": {"calls": 1, "input_tokens": 10, "output_tokens": 5}}})
    b = _U({"calls": 2, "input_tokens": 20, "output_tokens": 8,
            "by_purpose": {"captcha_grid": {"calls": 2, "input_tokens": 20, "output_tokens": 8}}})
    m = merge_usage([a, b])
    assert m["calls"] == 3 and m["input_tokens"] == 30 and m["output_tokens"] == 13
    assert set(m["by_purpose"]) == {"extract", "captcha_grid"}


def test_talos_run_govern_comparte_limiter(monkeypatch):
    # el gobernador de ritmo también en la ruta Source (Talos.run) — anti-bloqueo de cuenta
    import talos.throttle as thr
    from talos import Config, Talos
    seen: list = []
    monkeypatch.setattr(thr.RateLimiter, "wait", lambda self, url=None: seen.append(url))
    t = Talos(config=Config(min_delay_ms=100, max_delay_ms=200))
    t._govern("https://portal.example")
    t._govern("https://portal.example")
    assert getattr(t, "_rate_limiter", None) is not None     # limiter compartido en la instancia
    assert seen == ["https://portal.example"] * 2
