"""Hypothesis: recetas (ida y vuelta, errores propios) y ``Config`` (nunca lanza raro, nunca muestra
secretos)."""
import base64
import dataclasses
import json
import os
import tempfile
import warnings
from pathlib import Path

import pytest

pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st  # noqa: E402

from talos.config import Config, ConfigWarning  # noqa: E402
from talos.errors import TalosError  # noqa: E402
from talos.recipe import ACTIONS, Field, Recipe, Step  # noqa: E402


def _N(n):
    """Con el perfil «hondo» manda el perfil (3000 ejemplos); con el de la suite, ``n`` para que el archivo tarde poco."""
    return {} if os.environ.get("TALOS_HYPOTHESIS") == "hondo" else {"max_examples": n}


# ---- Recipe: ida y vuelta ------------------------------------------------------------------------------------
_TXT = st.text(max_size=12)
_SENCILLAS = sorted(a for a in ACTIONS if a in {"goto", "fill", "click", "select", "press", "wait", "check", "extract"})


def _paso():
    return st.builds(lambda a, t, s, v, u, o: Step(action=a, target=t, selector=s, value=v, url=u, optional=o),
                     st.sampled_from(_SENCILLAS), st.none() | _TXT, st.none() | _TXT, st.none() | _TXT,
                     st.none() | _TXT, st.booleans())


def _campo(profundo=True):
    base = st.builds(lambda n, d, s, o, m, a, p: Field(name=n, description=d, selector=s, optional=o, many=m, attr=a,
                                                      pattern=p),
                     _TXT.filter(bool), _TXT, st.none() | _TXT, st.booleans(), st.booleans(), st.none() | _TXT,
                     st.none() | _TXT)
    if not profundo:
        return base
    grupo = st.builds(lambda n, r, hijos: Field(name=n, row_selector=r, item_fields=hijos),
                      _TXT.filter(bool), _TXT.filter(bool), st.lists(_campo(False), max_size=3))
    return base | grupo


_RECETA = st.builds(
    lambda n, u, pasos, campos, params, meta, rev: Recipe(name=n, start_url=u, steps=pasos, fields=campos,
                                                          params=params, meta=meta, revision=rev),
    _TXT, _TXT, st.lists(_paso(), max_size=5), st.lists(_campo(), max_size=4), st.lists(_TXT, max_size=3),
    st.dictionaries(_TXT, st.integers() | _TXT, max_size=3), st.integers(0, 10 ** 6))


@settings(**_N(60))
@given(_RECETA)
def test_receta_cargar_guardar_cargar_es_identico(r):
    """docs/GUIA.md/docstring de ``Recipe``: «serializable a JSON (fuente de verdad)». ``to_json -> from_json`` y
    ``save -> load`` dan una receta con el mismo dict y el mismo ``structural_hash``; ``copy`` también."""
    d = r.to_dict()
    r2 = Recipe.from_json(r.to_json())
    assert r2.to_dict() == d and r2.structural_hash() == r.structural_hash()
    assert Recipe.from_json(r2.to_json()).to_dict() == d          # punto fijo
    assert r.copy().to_dict() == d
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
        p = Path(t) / "r.json"
        r.save(p)
        assert Recipe.load(p).to_dict() == d
        assert [x.name for x in Path(t).iterdir()] == ["r.json"]       # sin temporales


# ---- Recipe: lo inválido da un error propio ------------------------------------------------------------------
_JSON = st.recursive(st.none() | st.booleans() | st.integers(-5, 5) | st.floats(allow_nan=False) | _TXT,
                     lambda h: st.lists(h, max_size=3) | st.dictionaries(_TXT, h, max_size=3), max_leaves=8)
_CLAVES = ["name", "start_url", "identity", "requires_captcha", "params", "logged_in_when", "login_steps", "steps",
           "fields", "pagination", "transport", "embedded", "submit_gate", "param_patterns", "meta", "param_docs",
           "format_version", "revision", "session_check", "login_when", "description", "require_data"]


def _carga(dato):
    try:
        return Recipe.from_json(json.dumps(dato))
    except TalosError as e:
        assert isinstance(e, ValueError)               # compat: siempre fue ValueError
        return None


@settings(**_N(150))
@given(_JSON)
def test_receta_json_cualquiera_da_receta_o_error_propio(dato):
    """Una receta inválida da ``TalosError`` (``RecipeError``), nunca ``KeyError``/``TypeError``/``AttributeError``."""
    _carga(dato)


@settings(**_N(200))
@given(_RECETA, st.sampled_from(_CLAVES), _JSON, st.booleans())
def test_receta_con_un_campo_corrompido_da_receta_o_error_propio(r, clave, valor, borrar):
    """Lo mismo partiendo de una receta válida a la que se le cambia (o quita) una clave del primer nivel."""
    d = r.to_dict()
    if borrar:
        d.pop(clave, None)
    else:
        d[clave] = valor
    got = _carga(d)
    if got is not None:                      # si se aceptó, debe poder usarse sin errores crudos
        got.copy()


@settings(**_N(100))
@given(_RECETA, st.sampled_from(["steps", "fields", "login_steps"]), _JSON, st.integers(0, 3))
def test_receta_con_un_elemento_corrompido_da_receta_o_error_propio(r, lista, valor, i):
    """Un paso o campo con forma rara (lista, número, dict sin ``action``/``name``) tampoco da error crudo."""
    d = r.to_dict()
    d[lista] = (d.get(lista) or [])[:i] + [valor] + (d.get(lista) or [])[i:]
    _carga(d)


@given(st.text(max_size=40))
def test_receta_texto_cualquiera_da_error_propio(texto):
    """Un archivo que ni es JSON (cortado, basura) también da ``RecipeError``."""
    try:
        Recipe.from_json(texto)
    except TalosError:
        pass


# ---- Config --------------------------------------------------------------------------------------------------
_CAMPOS = {f.name: f for f in dataclasses.fields(Config)}
_TIPADOS = {}
for _n, _f in _CAMPOS.items():
    if _n == "strict_config":
        continue
    _d = _f.default
    if isinstance(_d, bool):
        _TIPADOS[_n] = st.booleans()
    elif isinstance(_d, int):
        _TIPADOS[_n] = st.integers(-5, 10 ** 6)
    elif isinstance(_d, float):
        _TIPADOS[_n] = st.floats(-5, 1e6, allow_nan=False)
    elif isinstance(_d, str) and _n not in ("browser_model", "resource_cache_scope", "heal_fingerprint_text",
                                           "explore_observation", "resource_cache_mode"):
        _TIPADOS[_n] = st.text(max_size=12)


@settings(**_N(60))
@given(st.data())
def test_config_valores_del_tipo_correcto_no_lanzan_salvo_aviso_o_valueerror(data):
    """Docstring de ``Config``: un valor sin sentido avisa con ``ConfigWarning`` (``strict_config=True`` lo vuelve
    ``ValueError``); con el tipo correcto no sale ninguna otra excepción ni otro tipo de aviso."""
    nombres = data.draw(st.lists(st.sampled_from(sorted(_TIPADOS)), max_size=6, unique=True))
    kw = {n: data.draw(_TIPADOS[n]) for n in nombres}
    strict = data.draw(st.booleans())
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        try:
            Config(strict_config=strict, **kw)
        except ValueError:
            pass
    assert all(issubclass(x.category, ConfigWarning) for x in w), [str(x.message) for x in w]
    if strict:
        assert not w                                   # con strict_config los avisos son ValueError, no avisos


# ---- Config: el repr y los mensajes no muestran secretos -----------------------------------------------------
_MARCA = st.text(alphabet="0123456789abcdef", min_size=16, max_size=24).map(lambda s: "Zq" + s)


def _todo_texto(cfg_kw, marca):
    """repr + avisos + mensaje de error de construir ``Config`` con ``cfg_kw``; todo debe carecer de ``marca``."""
    textos = []
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        try:
            cfg = Config(**cfg_kw)
            textos += [repr(cfg), str(cfg)]
        except Exception as e:  # noqa: BLE001
            textos.append(f"{type(e).__name__}: {e}")
    textos += [str(x.message) for x in w]
    return [t for t in textos if marca in t]


@settings(**_N(60))
@given(_MARCA, st.sampled_from(["sellado", "cdp", "tsa", "proxy", "proxy_dict", "cookie"]), st.booleans())
def test_config_no_muestra_secretos_en_repr_avisos_ni_errores(marca, cual, mal_tipo):
    """docs/GUIA.md/``Config``: «fuera del repr (y del log y del error)»: ni ``seal_key``, ``proxy``, ``cdp_url``,
    ``provenance_tsa_url`` ni el valor de ``site_cookies`` salen en el ``repr``, los ``ConfigWarning`` ni los errores,
    ni con un valor bien formado ni con uno mal formado."""
    b64 = base64.b64encode(marca.encode().ljust(32, b"x")[:32]).decode()
    if cual == "sellado":
        kw = {"seal_key": (marca if mal_tipo else b64)}
        marca = marca if mal_tipo else b64
    elif cual == "cdp":
        kw = {"cdp_url": (123 if mal_tipo else f"http://u:{marca}@127.0.0.1:9222")}
    elif cual == "tsa":
        kw = {"provenance_tsa_url": ([marca] if mal_tipo else f"http://u:{marca}@127.0.0.1/tsa")}
    elif cual == "proxy":
        kw = {"proxy": (7 if mal_tipo else f"http://u:{marca}@127.0.0.1:8080")}
    elif cual == "proxy_dict":
        kw = {"proxy": {"server": "http://127.0.0.1:8080", "username": "u", "password": marca}}
    else:
        c = {"name": "sid", "value": marca, "domain": "example.test"}
        if mal_tipo:
            c["sameSite"] = "Nunca"
        kw = {"site_cookies": [c]}
    assert _todo_texto(kw, marca) == []
