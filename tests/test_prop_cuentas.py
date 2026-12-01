"""Propiedades (hypothesis) del aislamiento entre cuentas (hypothesis): identidad → carpeta del perfil, nombres
derivados (``hide_identity``), el contexto de otra cuenta en :class:`talos.account.SessionHost` y el sellado.

Lo que guarda una cuenta (perfil, sesión, almacén) no debe llegar a otra: cada propiedad busca dos nombres distintos que
acaben en la misma carpeta, un contexto ajeno que la cuenta acepte o un sellado que se abra donde no debe.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("hypothesis")

from hypothesis import assume, example, given, strategies as st  # noqa: E402

from talos._hilo import proceso_id  # noqa: E402
from talos._rutas import resolver  # noqa: E402
from talos.browser import _safe_identity, profile_path, profile_path_for  # noqa: E402
from talos.config import Config  # noqa: E402

# ---- identidades -------------------------------------------------------------------------------------------------
_RESERVADOS = ("CON", "nul", "Com1", "LPT9", "AUX", "PRN", "CON.txt", "nul.tar.gz", "COM0", "clock$", "CONIN$")
_INTERNOS = ("http_cache", "HTTP_CACHE", "resource_cache", ".talos_accounts", ".talos_names", ".TALOS_learned")
base_ids = st.one_of(
    st.text(alphabet="aAbB09._#-", min_size=1, max_size=10),
    st.text(min_size=0, max_size=8),
    st.text(alphabet="aé́ñ /\\.:", min_size=1, max_size=6),
    st.sampled_from(_RESERVADOS + _INTERNOS + ("", ".", "..", "...", "a.", "a ", " a", "../a", "a/..", "default")),
)


def _hash(s: str) -> str:
    return "id_" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


@st.composite
def pares(draw):
    """Dos identidades DISTINTAS; la segunda a menudo derivada de la primera (mayúsculas, NFC/NFD, punto o espacio
    final, su carpeta hasheada, el temporal con el que se siembra un worker)."""
    a = draw(base_ids)
    deriva = draw(st.sampled_from(("libre", "mayus", "nfd", "nfc", "punto", "espacio", "carpeta", "hash",
                                   "temporal", "worker")))
    if deriva == "libre":
        b = draw(base_ids)
    elif deriva == "mayus":
        b = a.swapcase()
    elif deriva in ("nfd", "nfc"):
        b = unicodedata.normalize(deriva.upper(), a)
    elif deriva == "punto":
        b = a + "."
    elif deriva == "espacio":
        b = a + " "
    elif deriva == "carpeta":
        b = _safe_identity(a)
    elif deriva == "hash":
        b = _hash(a)
    elif deriva == "temporal":              # concurrent._seed_worker_profile: <carpeta>.tmp-<pid>[.<16 hex>]
        cola = draw(st.sampled_from(["", "." + "0" * 16, "." + "ab" * 8, "." + "ab" * 8 + ".lock"]))
        b = f"{_safe_identity(a + '#w1')}.tmp-{draw(st.integers(1, 99999))}{cola}"
        a = a + "#w1"
    else:
        b = a + "#w" + str(draw(st.integers(1, 9)))
    assume(a != b)
    return a, b


@given(par=pares())
@example(par=("../x", _hash("../x")))
@example(par=("cuenta a", _safe_identity("cuenta a")))
@example(par=("a#w1", f"a#w1.tmp-{os.getpid()}"))
@example(par=("a#w1", f"a#w1.tmp-{proceso_id()}"))
def test_dos_identidades_distintas_nunca_comparten_nombre_de_carpeta(par):
    """Garantía (docstring de ``TalosBrowser.profile_dir`` y de ``_safe_identity``): cada identidad tiene SU carpeta
    bajo ``storage_dir``. El nombre que sale de ``_safe_identity`` es inyectivo: tampoco lo comparte con el nombre
    hasheado de otra identidad ni con el temporal ``<carpeta>.tmp-<pid>`` con el que ``run_concurrent`` siembra un
    worker (ese temporal se borra con ``rmtree``)."""
    a, b = par
    assert _safe_identity(a) != _safe_identity(b)
    assert (not re.search(r"\.tmp-\d+(?:\.[0-9a-f]{16}(?:\.lock)?)?$", _safe_identity(b))
            or _safe_identity(b).startswith("id_"))


@given(ident=st.one_of(base_ids, st.text(max_size=30)))
def test_la_carpeta_queda_dentro_de_la_base_y_es_estable(tmp_path_factory, ident):
    """Garantía (docstring de ``profile_path``): la carpeta es hija DIRECTA de ``storage_dir`` (nunca escapa con
    separadores, ``..``, unidades o nombres reservados), no es una carpeta interna de Talos y es la misma en cada
    llamada. En Windows un nombre reservado (``CON``, ``nul.txt``) se rechaza con ``ValueError`` (no tiene carpeta
    propia): rechazar también cumple."""
    base = tmp_path_factory.mktemp("st")
    try:
        d = profile_path(base, ident)
    except ValueError:
        assert os.name == "nt" and os.path.lexists(os.path.join(base, _safe_identity(ident)))
        return
    assert d.parent == resolver(base)
    assert d == profile_path(base, ident)
    nombre = d.name
    assert nombre not in ("", ".", "..") and "/" not in nombre and "\\" not in nombre
    assert nombre.casefold() not in ("http_cache", "resource_cache") and not nombre.casefold().startswith(".talos")


@given(par=pares())
@example(par=("Cuenta", "cuenta"))
@example(par=("cuenta.", "cuenta"))
@example(par=("NUL", "nul.txt"))
def test_en_el_disco_dos_identidades_no_abren_la_misma_carpeta(par):
    """Garantía: «las dos identidades compartirían perfil, cookies y sesión» nunca pasa (``rechazar_carpeta_confundida``).
    Se abren las dos con ``TalosBrowser.profile_dir`` en el MISMO ``storage_dir`` real de este sistema (Windows no
    distingue mayúsculas ni el punto final y tiene nombres reservados): o una se rechaza con un error, o son dos
    carpetas distintas del disco, las dos dentro de la base."""
    from talos.browser import TalosBrowser
    a, b = par
    with tempfile.TemporaryDirectory(prefix="h1p_") as tmp:
        br = TalosBrowser(Config(storage_dir=tmp))
        abiertas = []
        for ident in (a, b):
            try:
                abiertas.append(br.profile_dir(ident))
            except (ValueError, OSError):
                pass
        for d in abiertas:
            assert resolver(d).parent == resolver(tmp)
        if len(abiertas) == 2:
            assert not os.path.samefile(abiertas[0], abiertas[1]), par


# ---- nombres derivados (Config.hide_identity) ------------------------------------------------------------------
@given(ids=st.lists(base_ids, min_size=2, max_size=6, unique=True))
@example(ids=["../x", _hash("../x")])
def test_el_alias_es_determinista_inyectivo_y_no_lleva_el_nombre(ids):
    """Garantía (docstring de :mod:`talos.identityalias`): con ``hide_identity`` la carpeta es ``h_`` + 32 hex de un
    HMAC con la sal del ``storage_dir``: la misma identidad da siempre el mismo nombre, dos identidades distintas dan
    dos nombres, el nombre no lleva la identidad en claro y otro ``storage_dir`` (otra sal) da otros nombres."""
    with tempfile.TemporaryDirectory(prefix="h1a_") as t1, tempfile.TemporaryDirectory(prefix="h1b_") as t2:
        c1, c2 = Config(storage_dir=t1, hide_identity=True), Config(storage_dir=t2, hide_identity=True)
        n1 = [profile_path_for(c1, i).name for i in ids]
        assert n1 == [profile_path_for(c1, i).name for i in ids]
        assert len(set(n1)) == len(ids)
        for i, n in zip(ids, n1):
            assert re.fullmatch(r"h_[0-9a-f]{32}", n)
            if len(i) >= 3 and re.search(r"[^0-9a-f]", i):
                assert i not in n
        n2 = [profile_path_for(c2, i).name for i in ids]
        assert not set(n1) & set(n2)


# ---- el contexto de otra cuenta (SessionHost.reject_foreign_context) -------------------------------------------
nombres_cuenta = st.text(alphabet="ab#ws01 ", min_size=1, max_size=7)


@st.composite
def pares_cuenta(draw):
    a = draw(nombres_cuenta)
    deriva = draw(st.sampled_from(("libre", "worker", "puesto", "carpeta", "carpeta_puesto")))
    n = str(draw(st.integers(0, 3)))
    b = {"libre": draw(nombres_cuenta), "worker": a + "#w" + n, "puesto": a + "#s" + n,
         "carpeta": _safe_identity(a), "carpeta_puesto": _safe_identity(a) + "#s" + n}[deriva]
    assume(a != b)
    return a, b


def _host(nombre: str, base: str):
    from talos.account import SessionHost
    return SessionHost(nombre, storage_dir=base, check_url="http://127.0.0.1:9/", login_when="/login")


def _propias(h) -> set:
    """Identidades de los contextos que son de la cuenta ``h``: su nombre, sus puestos y los workers de un lote."""
    return {h.name} | {h.slot_identity(i) for i in range(4)} | {f"{h.name}#w{n}" for n in range(1, 4)}


@given(par=pares_cuenta())
@example(par=("cuenta-a", "cuenta-a#w1"))
@example(par=("a", "a#s0"))
@example(par=("cuenta a", _safe_identity("cuenta a")))
def test_una_cuenta_no_acepta_el_contexto_de_otra(par):
    """Garantía (docstring de ``SessionHost``, ``reject_foreign_context`` encendido): ``lease``/``ensure_login`` con
    un contexto que ``TalosBrowser`` abrió para otra identidad → ``ForeignContextError``. Ninguna identidad propia de
    la cuenta ``b`` (su nombre, un puesto ``<carpeta>#s<i>`` o un worker ``<b>#w<n>``) la acepta la cuenta ``a``; si
    ``b`` no se puede crear (nombre ambiguo), no hay nada que filtrar."""
    from talos.account import ForeignContextError
    a, b = par
    with tempfile.TemporaryDirectory(prefix="h1c_") as tmp:
        try:
            ha, hb = _host(a, tmp), _host(b, tmp)
        except ValueError:
            return
        assert ha.folder != hb.folder, par
        for ident in _propias(hb):
            with pytest.raises(ForeignContextError):
                ha._check_ctx(SimpleNamespace(talos_identity=ident))
        for ident in _propias(ha):
            ha._check_ctx(SimpleNamespace(talos_identity=ident))      # las suyas sí


# ---- sellado ------------------------------------------------------------------------------------------------------
_PROPOSITOS = ("session-cookies", "account-store", "identity-names", "talos-session")
contextos = st.one_of(st.text(max_size=12), st.sampled_from(("", "cuenta", "cuenta#w1", "\ud800", "a\x00b")))


@given(datos=st.binary(max_size=200), proposito=st.sampled_from(_PROPOSITOS), contexto=contextos,
       otro_ctx=contextos, otro_prop=st.sampled_from(_PROPOSITOS), byte=st.integers(min_value=0),
       mascara=st.integers(1, 255), corte=st.integers(min_value=0))
@example(datos=b"x", proposito="session-cookies", contexto="a", otro_ctx="a\x00", otro_prop="session-cookies",
         byte=0, mascara=1, corte=0)
def test_sellado_ida_y_vuelta_y_nunca_datos_con_otra_clave_o_alterado(datos, proposito, contexto, otro_ctx, otro_prop,
                                                                      byte, mascara, corte):
    """Garantía (docstring de :mod:`talos.seal`, ``open_aes``): lo sellado se abre EXACTO con la misma clave, propósito
    y contexto (la identidad); con otra clave, otro contexto u otro propósito, un byte alterado, truncado o con bytes
    de más → ``SessionFileError``, nunca datos."""
    from talos import seal as S
    from talos.session_cookies import SessionFileError
    k, otra = S.SealKey(b"\x07" * 32), S.SealKey(b"\x08" * 32)
    blob = S.seal_aes(datos, k, purpose=proposito, context=contexto)
    assert S.open_aes(blob, k, purpose=proposito, context=contexto) == datos
    malos = [(blob, otra, proposito, contexto), (blob[:corte % len(blob)], k, proposito, contexto),
             (blob + b"\x00", k, proposito, contexto)]
    i = byte % len(blob)
    malos.append((blob[:i] + bytes([blob[i] ^ mascara]) + blob[i + 1:], k, proposito, contexto))
    if (otro_prop, otro_ctx) != (proposito, contexto):
        malos.append((blob, k, otro_prop, otro_ctx))
    for raw, clave, p, c in malos:
        with pytest.raises(SessionFileError):
            S.open_aes(raw, clave, purpose=p, context=c)


@given(regs=st.lists(st.fixed_dictionaries({"name": st.sampled_from(("sid", "tok")), "value": st.text(max_size=8),
                                             "domain": st.sampled_from(("a.test", ".a.test", "web")),
                                             "path": st.just("/"), "expires": st.just(-1)}),
                     max_size=3, unique_by=lambda r: (r["name"], r["domain"])),
       byte=st.integers(min_value=0))
def test_cookies_de_sesion_selladas_atadas_a_la_carpeta(regs, byte):
    """Garantía (docstring de ``session_cookies.read_records``): sin DPAPI (Linux/Docker) la foto de cookies de sesión va
    sellada con AES y atada a la carpeta del perfil: se lee exacta en su carpeta; copiada a la carpeta de OTRA
    identidad o con un byte alterado → ``SessionFileError``, nunca las cookies de la otra cuenta."""
    from talos import seal as S
    from talos import session_cookies as SC
    k = S.SealKey(b"\x09" * 32)
    with mock.patch.object(S, "has_dpapi", lambda: False), tempfile.TemporaryDirectory(prefix="h1s_") as tmp:
        pa, pb = Path(tmp) / "cuenta_a", Path(tmp) / "cuenta_a#w1"
        pa.mkdir()
        pb.mkdir()
        SC.write_records(pa, [{"cookie": r, "seen_at": 1.0} for r in regs], key=k)
        leidas = SC.read_records(pa, key=k)
        assert [r["cookie"]["value"] for r in leidas] == [r["value"] for r in regs]
        raw = SC.session_path(pa).read_bytes()
        SC.session_path(pb).write_bytes(raw)
        with pytest.raises(SC.SessionFileError):
            SC.read_records(pb, key=k)
        i = byte % len(raw)
        SC.session_path(pa).write_bytes(raw[:i] + bytes([raw[i] ^ 0x5A]) + raw[i + 1:])
        with pytest.raises(SC.SessionFileError):
            SC.read_records(pa, key=k)
