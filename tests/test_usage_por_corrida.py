"""Uso de tokens POR CORRIDA con UN modelo compartido entre hilos (t35).

Antes, ``RecipeRunner.run``, ``Talos.run`` (ruta Source) y ``RecipeLibrary.decide``/``describe_recipe`` hacían
``reset_usage()`` al empezar y leían ``usage_totals()`` al terminar sobre el log GLOBAL del modelo: con varias corridas
a la vez sobre el mismo modelo, una borraba el conteo de otra y el total sumaba llamadas ajenas. Las pruebas fuerzan el
solapamiento con barreras (todas las corridas reinician antes de que ninguna llame; todas llaman antes de que ninguna
lea), así que sin el ámbito por corrida fallan SIEMPRE, no por azar. Sin red ni Chromium: el modelo es el
``OpenAICompatModel`` real con un cliente falso, y el navegador, un doble."""
from __future__ import annotations

import asyncio
import contextvars
import itertools
import re
import sys
import threading
import types
from contextlib import contextmanager

import pytest

pytest.importorskip("openai")

from _fakes import FakePage  # noqa: E402
from test_cobertura_runner import CPage, _Ctx  # noqa: E402

import talos.talos as T  # noqa: E402
from talos import _usage  # noqa: E402
from talos import runner as R  # noqa: E402
from talos.captcha.recaptcha import RecaptchaV2Solver  # noqa: E402
from talos.config import Config  # noqa: E402
from talos.library import RecipeLibrary, describe_recipe  # noqa: E402
from talos.models.openai_compat import OpenAICompatModel  # noqa: E402
from talos.recipe import Field, Recipe, Step  # noqa: E402

N = 4                                   # corridas a la vez
_MARCA = re.compile(r"corrida-(\d+)")


# ---- dobles ----------------------------------------------------------------------------------------------------
def _resp(content: str, pt: int, ct: int):
    msg = types.SimpleNamespace(content=content, reasoning_content=None)
    usage = types.SimpleNamespace(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct)
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)], usage=usage)


def _tokens(i: int) -> tuple:
    """Tokens que cobra una llamada de la corrida ``i``: distintos por corrida para que no se puedan confundir."""
    return 100 + i, i + 1


def _modelo(cls=OpenAICompatModel, antes=None) -> OpenAICompatModel:
    """Modelo real con un cliente falso: la corrida se lee de la marca ``corrida-<i>`` del prompt."""
    m = cls("m", "http://127.0.0.1:1/v1", api_key="k")

    def create(**kw):
        if antes is not None:
            antes()
        hit = _MARCA.search(str(kw.get("messages")))
        i = int(hit.group(1)) if hit else 0
        pt, ct = _tokens(i)
        return _resp("{}" if "response_format" in kw else "si", pt, ct)

    m._client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    return m


def _esperado(i: int, k: int, proposito: str = "ask_text") -> dict:
    pt, ct = _tokens(i)
    d = {"calls": k, "input_tokens": k * pt, "output_tokens": k * ct}
    return {**d, "by_purpose": ({proposito: dict(d)} if k else {})}


class _NavPorHilo:
    """``TalosBrowser`` falso del runner: cada contexto trae SU página (los hilos no comparten estado)."""

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @contextmanager
    def context(self, **kw):
        yield _Ctx(CPage({"#d": [{"text": "VALOR"}]}))


class _NavSource:
    """``TalosBrowser`` falso de la ruta Source."""
    last_trace = None

    def __init__(self, config=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @contextmanager
    def context(self, identity="default", **kw):
        yield types.SimpleNamespace(new_page=FakePage)


@pytest.fixture
def navegador(monkeypatch):
    monkeypatch.setattr(R, "TalosBrowser", _NavPorHilo)
    monkeypatch.setattr(T, "TalosBrowser", _NavSource)
    monkeypatch.setattr(T, "capture", lambda page, d, label: None)


def _receta() -> Recipe:
    r = Recipe("lec", start_url="https://p/x")
    r.goto("https://p/x")
    r.add_field("dato", "el dato", selector="#d", optional=False)
    return r


def _talos(tmp_path, nombre, modelo, **kw) -> T.Talos:
    cfg = Config(storage_dir=tmp_path / f"s{nombre}", min_delay_ms=0, max_delay_ms=0, learn_transport=False,
                 evidence_dir=tmp_path / f"ev{nombre}")
    t = T.Talos(config=cfg, model=modelo, **kw)
    t.capture_evidence = False
    return t


def _en_hilos(fns) -> list:
    """Corre cada ``fn`` en su hilo (``threading.Thread`` desnudo, como un ThreadPoolExecutor del usuario)."""
    out: list = [None] * len(fns)
    errores: list = []

    def correr(j):
        try:
            out[j] = fns[j]()
        except BaseException as exc:  # noqa: BLE001
            errores.append(exc)

    hilos = [threading.Thread(target=correr, args=(j,)) for j in range(len(fns))]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(timeout=60)
    assert not errores, errores
    assert not any(h.is_alive() for h in hilos)
    return out


def _gancho(modelo, i, k, b1, b2, extra=None):
    """``page_hook``: corre DENTRO de la corrida, después del reinicio del uso. ``b1`` = todas reiniciaron; ``b2`` =
    todas llamaron (nadie lee antes de que todas hayan llamado)."""
    def hook(page):
        if b1 is not None:
            b1.wait()
        for _ in range(k):
            modelo.ask_text(f"corrida-{i}")
        if extra is not None:
            extra()
        if b2 is not None:
            b2.wait()
    return hook


def _barreras(n=N):
    return threading.Barrier(n, timeout=30), threading.Barrier(n, timeout=30)


# ---- el fallo: N corridas a la vez con el mismo modelo -----------------------------------------------------------
def test_runner_n_hilos_mismo_modelo_cada_corrida_cuenta_solo_lo_suyo(tmp_path, navegador):
    m = _modelo()
    b1, b2 = _barreras()
    ks = [i + 1 for i in range(N)]                       # cada corrida, un número de llamadas distinto
    res = _en_hilos([
        (lambda i=i: _talos(tmp_path, i, m).run_recipe(_receta(), f"q{i}", page_hook=_gancho(m, i, ks[i], b1, b2)))
        for i in range(N)])
    assert all(r.ok for r in res), [r.error for r in res]
    assert [r.meta["llm"] for r in res] == [_esperado(i, ks[i]) for i in range(N)]


def test_ruta_source_n_hilos_mismo_modelo(tmp_path, navegador):
    m = _modelo()
    b1, b2 = _barreras()

    class _Src(T.Source):
        name = "s"
        start_url = "https://x.test"
        requires_captcha = False

        def __init__(self, i):
            self.i = i

        def navigate(self, page, query):
            b1.wait()
            for _ in range(self.i + 1):
                self._model.ask_text(f"corrida-{self.i}")
            b2.wait()

        def submit(self, page):
            pass

        def extract(self, page):
            return "dato"

    res = _en_hilos([(lambda i=i: _talos(tmp_path, i, m, sources=[_Src(i)], solvers=[]).run("s", f"q{i}"))
                     for i in range(N)])
    assert all(r.ok for r in res), [r.error for r in res]
    assert [r.meta["llm"] for r in res] == [_esperado(i, i + 1) for i in range(N)]


class _ModeloConBarrera(OpenAICompatModel):
    """Espera a que TODAS las llamadas queden anotadas antes de devolver: nadie lee el uso antes de tiempo."""
    barrera = None

    def _record_usage(self, response, purpose):
        super()._record_usage(response, purpose)
        if self.barrera is not None:
            self.barrera.wait()


def _biblioteca(tmp_path) -> RecipeLibrary:
    d = tmp_path / "lib"
    d.mkdir()
    Recipe(name="precio", description="Precio de un producto", params=["sku"], start_url="http://127.0.0.1:1/",
           steps=[Step(action="goto", url="http://127.0.0.1:1/{sku}")], fields=[Field(name="precio")]
           ).save(d / "precio.json")
    return RecipeLibrary(d)


def test_decide_y_describe_n_hilos_mismo_modelo(tmp_path):
    b1, b2 = _barreras()
    m = _modelo(_ModeloConBarrera, antes=b1.wait)       # b1 en la llamada: todos ya reiniciaron
    m.barrera = b2                                      # b2 tras anotar: todos anotaron antes de leer
    lib = _biblioteca(tmp_path)
    decs = _en_hilos([(lambda i=i: lib.decide(f"precio corrida-{i}", m, use_cache=False)) for i in range(N)])
    assert [d.usage for d in decs] == [{k: v for k, v in _esperado(i, 1).items() if k != "by_purpose"}
                                       for i in range(N)]
    rec = lib.get("precio").recipe
    descs = _en_hilos([(lambda i=i: describe_recipe(Recipe(name=f"corrida-{i}", start_url=rec.start_url,
                                                           steps=rec.steps, fields=rec.fields), m))
                       for i in range(N)])
    assert [d.usage for d in descs] == [{k: v for k, v in _esperado(i, 1).items() if k != "by_purpose"}
                                        for i in range(N)]


def test_async_talos_n_corridas_a_la_vez_mismo_modelo(tmp_path, navegador):
    from talos.aio import AsyncTalos
    m = _modelo()
    b1, b2 = _barreras()
    num = itertools.count()

    async def main():
        async with AsyncTalos(lambda: _talos(tmp_path, f"a{next(num)}", m), max_workers=N) as at:
            return await asyncio.gather(*[
                at.run_recipe(_receta(), f"q{i}", page_hook=_gancho(m, i, i + 1, b1, b2)) for i in range(N)])

    res = asyncio.run(main())
    assert all(r.ok for r in res), [r.error for r in res]
    assert [r.meta["llm"] for r in res] == [_esperado(i, i + 1) for i in range(N)]


def test_parallel_batch_mismo_modelo(tmp_path, navegador):
    """``ParallelBatch`` con una fábrica que comparte el modelo. El gancho no ve la consulta: toma un índice y lo deja
    en la página, y el dato extraído dice de qué corrida es cada resultado."""
    from talos.concurrent import ParallelBatch
    m = _modelo()
    b1, b2 = _barreras()
    mu, idx, num = threading.Lock(), itertools.count(), itertools.count()

    def hook(page):
        with mu:
            i = next(idx)
        page.dom["#d"] = [{"text": str(i)}]
        _gancho(m, i, i + 1, b1, b2)(page)

    def fabrica():
        with mu:
            n = next(num)
        return _talos(tmp_path, f"p{n}", m)

    res = ParallelBatch(fabrica, max_workers=N).run(_receta(), [f"q{i}" for i in range(N)], page_hook=hook)
    assert all(r.ok for r in res), [r.error for r in res]
    assert sorted(int(r.data["dato"]) for r in res) == list(range(N))
    for r in res:
        i = int(r.data["dato"])
        assert r.meta["llm"] == _esperado(i, i + 1)


# ---- llamadas en OTROS hilos dentro de una corrida ----------------------------------------------------------------
def test_pool_interno_de_recaptcha_cuenta_en_su_corrida(tmp_path, navegador):
    """``RecaptchaV2Solver._matches_parallel`` juzga las celdas en un ThreadPoolExecutor de 6 hilos: esas llamadas
    son de la corrida que lo lanzó, aunque haya otras corridas a la vez con el mismo modelo."""
    m = _modelo()
    b1, b2 = _barreras()

    def celdas(i):
        imgs = [(j, b"png") for j in range(2 * i + 3)]
        return lambda: RecaptchaV2Solver(m)._matches_parallel(imgs, f"corrida-{i}")

    res = _en_hilos([(lambda i=i: _talos(tmp_path, i, m).run_recipe(
        _receta(), f"q{i}", page_hook=_gancho(m, i, 0, b1, b2, extra=celdas(i)))) for i in range(N)])
    assert [r.meta["llm"] for r in res] == [_esperado(i, 2 * i + 3, "captcha_tile") for i in range(N)]


def test_hilo_desnudo_dentro_de_una_corrida_solapada(tmp_path, navegador):
    """Un hilo que el código del usuario lanza DENTRO de una corrida sin copiar el contexto: con varias corridas a la
    vez no se puede saber de cuál es, así que no se cuenta en ninguna (sí en el log global). Con
    ``contextvars.copy_context().run`` (o ``sys.flags.thread_inherit_context`` en 3.14) cuenta en la suya."""
    m = _modelo()
    b1, b2 = _barreras()

    def hilos(i):
        def lanzar():
            desnudo = threading.Thread(target=m.ask_text, args=(f"corrida-{i}",))
            copiado = threading.Thread(target=contextvars.copy_context().run, args=(m.ask_text, f"corrida-{i}"))
            for h in (desnudo, copiado):
                h.start()
                h.join(timeout=30)
            asyncio.run(asyncio.to_thread(m.ask_text, f"corrida-{i}"))      # to_thread copia el contexto
        return lanzar

    res = _en_hilos([(lambda i=i: _talos(tmp_path, i, m).run_recipe(
        _receta(), f"q{i}", page_hook=_gancho(m, i, 1, b1, b2, extra=hilos(i)))) for i in range(N)])
    hereda = bool(getattr(sys.flags, "thread_inherit_context", 0))
    assert [r.meta["llm"] for r in res] == [_esperado(i, 4 if hereda else 3) for i in range(N)]
    assert len(m.usage_log) == sum(4 for _ in range(N))                 # el log global tiene TODAS las llamadas


def test_hilo_desnudo_con_una_sola_corrida_cuenta_como_hoy(tmp_path, navegador):
    """Sin solapamiento, una llamada desde un hilo sin contexto va a la ÚNICA corrida abierta sobre ese modelo:
    exactamente lo que contaba el log global antes del arreglo."""
    m = _modelo()

    def desnudo():
        h = threading.Thread(target=m.ask_text, args=("corrida-2",))
        h.start()
        h.join(timeout=30)

    r = _talos(tmp_path, 0, m).run_recipe(_receta(), "q", page_hook=_gancho(m, 2, 2, None, None, extra=desnudo))
    assert r.meta["llm"] == _esperado(2, 3) == m.usage_totals()


# ---- un solo hilo: las mismas cifras que antes ---------------------------------------------------------------------
def test_un_hilo_mismas_cifras_que_el_log_global(tmp_path, navegador):
    m = _modelo()
    t = _talos(tmp_path, 0, m)
    for i, k in enumerate([3, 1, 0, 2]):
        r = t.run_recipe(_receta(), "q", page_hook=_gancho(m, i, k, None, None))
        assert r.meta["llm"] == _esperado(i, k) == m.usage_totals()       # el log global se reinicia como antes
        assert len(m.usage_log) == k


def test_un_hilo_lo_que_va_antes_del_reinicio_no_cuenta_como_antes(tmp_path, navegador, monkeypatch):
    """El atajo HTTP corre ANTES del reinicio del uso: si llama al LLM y se abstiene, esas llamadas no son de la
    corrida (como antes, cuando ``reset_usage()`` las borraba del log)."""
    m = _modelo()
    t = _talos(tmp_path, 0, m)
    rr = R.RecipeRunner(t)
    monkeypatch.setattr(rr, "_try_transport", lambda *a, **k: (m.ask_text("corrida-7"), None)[1])
    monkeypatch.setattr(rr, "_try_embedded", lambda *a, **k: None)
    monkeypatch.setattr(rr, "_try_fast_path", lambda *a, **k: None)
    r = rr.run(_receta(), "q", prefer_http=True, page_hook=_gancho(m, 1, 2, None, None))
    assert r.meta["llm"] == _esperado(1, 2) == m.usage_totals()


def test_ruta_source_un_hilo_mismas_cifras(tmp_path, navegador):
    m = _modelo()

    class _Src(T.Source):
        name = "s"
        start_url = "https://x.test"
        requires_captcha = False

        def navigate(self, page, query):
            self._model.ask_text("corrida-5")
            self._model.ask_text("corrida-5")

        def submit(self, page):
            pass

        def extract(self, page):
            return "dato"

    r = _talos(tmp_path, 0, m, sources=[_Src()], solvers=[]).run("s", "q")
    assert r.meta["llm"] == _esperado(5, 2) == m.usage_totals()


def test_modelo_de_terceros_sin_ambito_sigue_como_hoy(tmp_path, navegador):
    """Un modelo con ``usage_totals``/``reset_usage`` propios (sin el mecanismo de Talos) se lee como siempre."""
    class _Terceros:
        def __init__(self):
            self.n = 0
            self.reinicios = 0

        def ask_text(self, prompt, **kw):
            self.n += 1
            return "ok"

        def reset_usage(self):
            self.reinicios += 1
            self.n = 0

        def usage_totals(self):
            return {"calls": self.n, "input_tokens": 10 * self.n, "output_tokens": self.n, "by_purpose": {}}

    m = _Terceros()
    r = _talos(tmp_path, 0, m).run_recipe(_receta(), "q", page_hook=lambda p: [m.ask_text("x") for _ in range(3)])
    assert r.meta["llm"] == {"calls": 3, "input_tokens": 30, "output_tokens": 3, "by_purpose": {}}
    assert m.reinicios == 1


# ---- el ámbito en sí -------------------------------------------------------------------------------------------
def test_ambito_anidado_suma_tambien_en_el_de_afuera():
    m = _modelo()
    with _usage.run_scope(m):
        m.ask_text("corrida-1")
        with _usage.run_scope(m):
            m.ask_text("corrida-1")
            assert _usage.merge_usage([m])["calls"] == 1
            h = threading.Thread(target=m.ask_text, args=("corrida-1",))   # sin contexto: una sola cadena abierta
            h.start()
            h.join(timeout=30)
            assert _usage.merge_usage([m])["calls"] == 2
        assert _usage.merge_usage([m])["calls"] == 3
    assert _usage.merge_usage([m])["calls"] == 3            # fuera de todo ámbito: el log global, como antes
    assert _usage.current_scope() is None


def test_restart_solo_reinicia_el_ambito_actual():
    m = _modelo()
    with _usage.run_scope(m):
        m.ask_text("corrida-1")
        with _usage.run_scope(m):
            m.ask_text("corrida-1")
            _usage.reset_models([m])
            assert _usage.merge_usage([m])["calls"] == 0 and m.usage_log == []
        assert _usage.merge_usage([m])["calls"] == 2


def test_hilo_que_sobrevive_a_su_corrida_no_escribe_en_un_ambito_cerrado():
    """Con el contexto copiado, un hilo que sigue vivo tras cerrar la corrida ya no le suma nada."""
    m = _modelo()
    seguir, listo = threading.Event(), threading.Event()

    def tarde():
        seguir.wait(10)
        m.ask_text("corrida-1")
        listo.set()

    with _usage.run_scope(m) as amb:
        h = threading.Thread(target=contextvars.copy_context().run, args=(tarde,))
        h.start()
    seguir.set()
    assert listo.wait(10)
    h.join(timeout=10)
    assert amb.totals(m)["calls"] == 0
    assert m.usage_totals()["calls"] == 1                   # el log global sí la tiene


def test_corte_a_mitad_cierra_el_ambito_y_no_deja_nada_registrado(tmp_path, navegador):
    """Una corrida que revienta a mitad (excepción en el gancho, o en un ``with`` propio) cierra su ámbito: el contexto
    vuelve a como estaba, el registro de abiertos queda vacío y una llamada posterior va al log global como siempre."""
    m = _modelo()

    def revienta(page):
        m.ask_text("corrida-1")
        raise RuntimeError("corte")

    with pytest.raises(RuntimeError):                    # el gancho de prueba no está aislado: la excepción sale
        _talos(tmp_path, 0, m).run_recipe(_receta(), "q", page_hook=revienta)
    assert _usage.current_scope() is None and _usage._ABIERTOS == {}
    with pytest.raises(RuntimeError):
        with _usage.run_scope(m):
            m.ask_text("corrida-1")
            raise RuntimeError("corte")
    assert _usage.current_scope() is None and _usage._ABIERTOS == {}
    m.reset_usage()
    m.ask_text("corrida-2")
    assert _usage.merge_usage([m]) == _esperado(2, 1) == m.usage_totals()


def test_thread_pool_executor_propio_y_no_quedan_ambitos_abiertos(tmp_path, navegador):
    """El ``ThreadPoolExecutor`` del usuario (sus hilos se reutilizan entre tareas): cifras exactas, y al terminar no
    queda ningún ámbito registrado ni puesto en el contexto de los hilos del pool."""
    from concurrent.futures import ThreadPoolExecutor
    m = _modelo()
    b1, b2 = _barreras()
    with ThreadPoolExecutor(max_workers=N) as ex:
        futs = [ex.submit(lambda i=i: _talos(tmp_path, i, m).run_recipe(
            _receta(), "q", page_hook=_gancho(m, i, 2 * i + 1, b1, b2))) for i in range(N)]
        res = [f.result(timeout=60) for f in futs]
        sueltos = [f.result(timeout=30) for f in [ex.submit(_usage.current_scope) for _ in range(N)]]
    assert [r.meta["llm"] for r in res] == [_esperado(i, 2 * i + 1) for i in range(N)]
    assert sueltos == [None] * N and _usage._ABIERTOS == {}


def test_apagado_por_clase_vuelve_al_log_global(tmp_path, navegador, monkeypatch):
    """``OpenAICompatModel._talos_usage_scope = False`` apaga el ámbito: la corrida vuelve a leer el log global (con
    corridas solapadas, la cifra mezclada de antes)."""
    monkeypatch.setattr(OpenAICompatModel, "_talos_usage_scope", False)
    m = _modelo()
    b1, b2 = _barreras(2)
    res = _en_hilos([(lambda i=i: _talos(tmp_path, i, m).run_recipe(_receta(), "q", page_hook=_gancho(m, i, 1, b1, b2)))
                     for i in range(2)])
    assert [r.meta["llm"]["calls"] for r in res] == [2, 2]


def test_envoltorio_que_delega_atributos_no_se_confunde_con_el_modelo():
    """Un envoltorio con ``__getattr__`` (como los del bench) no tiene el mecanismo en su CLASE: se lee con su propio
    ``usage_totals``, igual que antes, aunque el modelo de adentro sí lo tenga."""
    m = _modelo()

    class _Env:
        def __init__(self, real):
            self.real = real

        def __getattr__(self, k):
            return getattr(self.real, k)

    env = _Env(m)
    with _usage.run_scope(env):
        m.reset_usage()
        env.ask_text("corrida-3")
        assert _usage.merge_usage([env]) == {k: v for k, v in m.usage_totals().items()}
        assert _usage.merge_usage([env])["calls"] == 1
