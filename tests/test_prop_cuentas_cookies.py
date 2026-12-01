"""Propiedades (hypothesis) del ámbito de las cookies de :class:`talos.cookiesession.TalosSession`.

Lo que una cuenta guarda en su sesión HTTP no debe llegar a otro host: cada propiedad compara a Talos con un modelo de
referencia chico de RFC 6265bis escrito aquí (``_Modelo``) y busca la entrada en la que Talos manda una cookie que el
modelo no mandaría, acepta una que el modelo rechaza o deja que un host toque las cookies de otro.
"""
from __future__ import annotations

import ipaddress
import json

import pytest

pytest.importorskip("hypothesis")

from hypothesis import assume, example, given, strategies as st  # noqa: E402

from talos.cookiesession import TalosSession, cookie_from_record, record_from_cookie  # noqa: E402
from talos.errors import TalosError  # noqa: E402

# ---- universo de hosts -------------------------------------------------------------------------------------------
# Pocas etiquetas, para que hypothesis choque hosts parecidos: uno de una sola etiqueta y el mismo con «.local» (la
# stdlib guarda la cookie de HOST de «web» como «web.local»), sufijos públicos, loopback e IPs.
_ETIQUETAS = ("a", "b", "web", "local", "localhost", "example", "com", "co", "uk", "gob", "mx")
# Sufijos públicos del modelo: toda etiqueta suelta (la heurística de Talos no deja ``Domain=`` de una sola etiqueta)
# y los de dos niveles de ``talos.hostgate`` que este universo puede formar.
_SUFIJOS_2 = frozenset({"co.uk", "gob.mx", "com.co", "com.mx"})
_IPS = ("127.0.0.1", "10.0.0.1", "[::1]")

hosts = st.one_of(
    st.lists(st.sampled_from(_ETIQUETAS), min_size=1, max_size=3).map(".".join),
    st.sampled_from(_IPS + ("a.127.0.0.1",)),
)
rutas = st.lists(st.sampled_from(("a", "b", "")), max_size=3).map(lambda p: "/" + "/".join(p))
nombres = st.sampled_from(("sid", "SID", "tok", "__Secure-x", "__Host-x", "__host-y", "__SECURE-z"))
valores = st.text(alphabet="abcXYZ019-_", min_size=1, max_size=6)


def _es_ip(h: str) -> bool:
    try:
        ipaddress.ip_address(h.strip("[]"))
        return True
    except ValueError:
        return False


def _sufijo_publico(d: str) -> bool:
    return "." not in d or d in _SUFIJOS_2


def _origen_seguro(esquema: str, host: str) -> bool:
    if esquema == "https" or host == "localhost" or host.endswith(".localhost"):
        return True
    return _es_ip(host) and ipaddress.ip_address(host.strip("[]")).is_loopback


def _casa_dominio(host: str, dominio: str) -> bool:
    """RFC 6265 §5.1.3: idénticos, o ``dominio`` es sufijo tras un punto y ``host`` no es una IP."""
    return host == dominio or (host.endswith("." + dominio) and not _es_ip(host))


def _casa_ruta(ruta: str, cpath: str) -> bool:
    """RFC 6265 §5.1.4."""
    return ruta == cpath or (ruta.startswith(cpath) and (cpath.endswith("/") or ruta[len(cpath):].startswith("/")))


def _ruta_defecto(ruta: str) -> str:
    if not ruta.startswith("/") or ruta.count("/") <= 1:
        return "/"
    return ruta[:ruta.rfind("/")]


class _Modelo:
    """Almacén de RFC 6265bis para el universo de arriba: ``(nombre, dominio, solo_host, ruta) → (valor, secure)``.
    Solo lo que importa al ámbito: ``Domain``, ``Path``, ``Secure``, prefijos y ``Max-Age=0`` (borrar)."""

    def __init__(self):
        self.c: dict = {}

    @staticmethod
    def parsear(esquema: str, host: str, ruta: str, linea: str):
        """La cookie que el modelo acepta de ``linea`` (o ``None``) y si es un borrado."""
        partes = linea.split(";")
        nombre, _, valor = partes[0].partition("=")
        nombre, valor = nombre.strip(), valor.strip()
        dom = cpath = None
        secure = borrar = False
        for p in partes[1:]:
            k, _, v = p.partition("=")
            k, v = k.strip().lower(), v.strip()
            if k == "domain":
                dom = v.lstrip(".").lower()
            elif k == "path":
                cpath = v if v.startswith("/") else None
            elif k == "secure":
                secure = True
            elif k == "max-age" and v == "0":
                borrar = True
        if dom == "":
            dom = None                                     # ``Domain=`` vacío: se ignora el atributo
        solo_host = dom is None
        if dom is not None:
            if _es_ip(host) or _sufijo_publico(dom):
                if dom != host:
                    return None, borrar                    # IP o sufijo público ajeno: se ignora la cookie
                solo_host, dom = True, None
            elif not _casa_dominio(host, dom):
                return None, borrar
        dominio = host if solo_host else dom
        cpath = cpath or _ruta_defecto(ruta)
        if secure and not _origen_seguro(esquema, host):
            return None, borrar                            # 6265bis §5.7: Secure solo desde un origen seguro
        n = nombre.lower()
        if n.startswith("__secure-") and not secure:
            return None, borrar
        if n.startswith("__host-") and not (secure and solo_host and cpath == "/"):
            return None, borrar
        return (nombre, dominio, solo_host, cpath, valor, secure), borrar

    def fijar(self, url_parts, linea: str) -> None:
        esquema, host, ruta = url_parts
        c, borrar = self.parsear(esquema, host, ruta, linea)
        if c is None:
            return
        clave = c[:4]
        if borrar:
            self.c.pop(clave, None)
        else:
            self.c[clave] = (c[4], c[5])

    def permitidas(self, esquema: str, host: str, ruta: str) -> set:
        """``nombre=valor`` que el modelo PODRÍA mandar a esa URL (Secure también a loopback por http)."""
        out = set()
        for (nombre, dominio, solo_host, cpath), (valor, secure) in self.c.items():
            if (host == dominio) if solo_host else _casa_dominio(host, dominio):
                if _casa_ruta(ruta, cpath) and (not secure or _origen_seguro(esquema, host)):
                    out.add(f"{nombre}={valor}")
        return out


def _enviadas(sess: TalosSession, url: str) -> set:
    h = sess.cookie_header(url)
    return set() if not h else {p.strip() for p in h.split(";")}


def _dominios_alcanzables(host: str) -> set:
    """Dominios para los que ``host`` puede fijar o borrar cookies según el modelo: él mismo y sus ancestros que no
    son sufijo público (ninguno si es una IP)."""
    if _es_ip(host):
        return {host}
    etiquetas = host.split(".")
    out = {host}
    for i in range(1, len(etiquetas)):
        d = ".".join(etiquetas[i:])
        if not _sufijo_publico(d):
            out.add(d)
    return out


def _puede_tocar(origen: str, destino: str) -> bool:
    """¿Una respuesta de ``origen`` puede, según el modelo, fijar o borrar algo que viaje a ``destino``?"""
    return any(_casa_dominio(destino, d) for d in _dominios_alcanzables(origen))


atributos = st.lists(st.one_of(
    st.builds(lambda d, punto, mayus: "Domain=" + ("." if punto else "") + (d.upper() if mayus else d),
              st.one_of(hosts, st.just("")), st.booleans(), st.booleans()),
    rutas.map(lambda p: "Path=" + p),
    st.sampled_from(("Secure", "HttpOnly", "SameSite=Lax", "SameSite=None", "Path=", "Path=a", "Partitioned")),
), max_size=4)


@st.composite
def set_cookies(draw, borrar=False):
    a = draw(atributos)
    if borrar and draw(st.booleans()):
        a = a + ["Max-Age=0"]
    return "; ".join([f"{draw(nombres)}={draw(valores)}"] + a)


urls = st.tuples(st.sampled_from(("http", "https")), hosts, rutas)


def _url(p) -> str:
    esquema, host, ruta = p
    return f"{esquema}://{host}{ruta}"


# ---- propiedades -------------------------------------------------------------------------------------------------
@given(origen=urls, linea=set_cookies(), destinos=st.lists(urls, min_size=1, max_size=6))
@example(origen=("http", "web", "/"), linea="sid=abc", destinos=[("http", "web.local", "/")])
@example(origen=("http", "web.local", "/"), linea="sid=abc", destinos=[("http", "web", "/")])
@example(origen=("http", "web", "/"), linea="sid=abc; Domain=web.local", destinos=[("http", "web.local", "/")])
@example(origen=("http", "a.a", "/"), linea="sid=0; Domain=a.a; Domain=a", destinos=[])      # vale el último Domain
@example(origen=("http", "a", "/"), linea="sid=0; Domain=a", destinos=[("http", "a.a", "/")])  # sufijo = host: de HOST
@example(origen=("http", "127.0.0.1", "/"), linea="sid=0; Domain=127.0.0.1", destinos=[("http", "a.127.0.0.1", "/")])
def test_una_cookie_solo_viaja_adonde_el_rfc_la_deja(origen, linea, destinos):
    """Garantía: ``cookie_header`` arma la cabecera «con SOLO las cookies que aplican a ese host, ruta y esquema»
    (docstring de :mod:`talos.cookiesession`; RFC 6265 §5.1.3-§5.4 y 6265bis §5.7 para ``Secure`` y los prefijos).
    Lo que Talos manda tiene que estar dentro de lo que el modelo de referencia permite."""
    sess = TalosSession()
    modelo = _Modelo()
    sess.extract(_url(origen), [linea])
    modelo.fijar(origen, linea)
    for d in [origen] + destinos:
        enviadas = _enviadas(sess, _url(d))
        assert enviadas <= modelo.permitidas(*d), (linea, _url(origen), _url(d), enviadas)


@given(a=urls, lineas_a=st.lists(set_cookies(), min_size=1, max_size=3), b=urls,
       lineas_b=st.lists(set_cookies(borrar=True), min_size=1, max_size=4), destinos=st.lists(rutas, max_size=3))
@example(a=("http", "web", "/"), lineas_a=["sid=abc"], b=("http", "web.local", "/"),
         lineas_b=["sid=x; Max-Age=0"], destinos=[])
@example(a=("http", "127.0.0.1", "/"), lineas_a=["sid=1"], b=("https", "a.local", "/"),
         lineas_b=["sid=0; Domain=local; Max-Age=0"], destinos=[])            # borrar en un sufijo público
@example(a=("http", "web", "/"), lineas_a=["sid=abc"], b=("http", "web.local", "/"), lineas_b=["sid=EVIL"],
         destinos=[])
def test_la_respuesta_de_un_host_no_toca_las_cookies_de_otro(a, lineas_a, b, lineas_b, destinos):
    """Garantía: «un host no fija ni borra cookies de otro» (docstring de ``TalosSession.extract``). Si según el modelo
    ``b`` no puede alcanzar a ``a`` (no es él, ni comparte con él un dominio que no sea sufijo público), procesar
    cualquier respuesta de ``b`` deja idéntico lo que viaja a ``a`` y no anota cambios para devolver al navegador en
    el dominio de ``a``."""
    assume(not _puede_tocar(b[1], a[1]))
    sess = TalosSession()
    sess.extract(_url(a), lineas_a)
    destinos_a = [a] + [(a[0], a[1], r) for r in destinos]
    antes = {_url(d): _enviadas(sess, _url(d)) for d in destinos_a}
    pendientes_antes = json.dumps(sess.changes(), sort_keys=True)
    sess.extract(_url(b), lineas_b)
    despues = {_url(d): _enviadas(sess, _url(d)) for d in destinos_a}
    assert despues == antes, (lineas_a, _url(b), lineas_b)
    nuevos = [r for r in sess.changes() if json.dumps(r, sort_keys=True) not in pendientes_antes]
    for r in nuevos:
        assert _puede_tocar(b[1], r["domain"].lstrip(".")) or r["domain"].lstrip(".") == b[1], (r, _url(b))
        assert not (r["domain"].lstrip(".") == a[1] and not r["domain"].startswith(".")), (r, _url(b))


@given(url=urls, lineas=st.lists(st.text(max_size=80), max_size=4))
@example(url=("https", "a.example", "/"), lineas=["\x00=\x00; Domain=\x00; Path=\x00; Expires=\x00"])
@example(url=("https", "a.example", "/"), lineas=["x=1; Max-Age=99999999999999999999999999; Expires=Mon, 1 Jan 99999"])
@example(url=("https", "a.example", "/"), lineas=["x=1; Partitioned; Secure; Max-Age=-1", "=; Domain=."])
def test_un_set_cookie_cualquiera_no_revienta(url, lineas):
    """Garantía: ``extract`` procesa lo que mande el servidor (dato no confiable). Ante cualquier texto, o lo acepta o
    lo ignora; si algo sube, es un :class:`~talos.errors.TalosError`, nunca un ``ValueError``/``KeyError`` crudo que
    tumbe el traspaso de la cuenta."""
    sess = TalosSession()
    try:
        sess.extract(_url(url), lineas)
        sess.cookie_header(_url(url))
        sess.changes()
        sess.to_records()
    except TalosError:
        pass


registros = st.fixed_dictionaries(
    {"name": nombres, "value": valores,
     "domain": st.builds(lambda h, punto: ("." if punto and not _es_ip(h) else "") + h, hosts, st.booleans()),
     "path": rutas, "expires": st.one_of(st.just(-1), st.integers(min_value=1, max_value=4_102_444_800)),
     "httpOnly": st.booleans(), "secure": st.booleans()},
    optional={"sameSite": st.sampled_from(("Strict", "Lax", "None")),
              "partitionKey": st.sampled_from(("https://example.com", "https://a.co.uk"))})


def _norm(r: dict) -> dict:
    r = dict(r)
    r["expires"] = float(r["expires"])
    return r


@given(regs=st.lists(registros, max_size=5, unique_by=lambda r: (r["name"], r["domain"], r["path"],
                                                                     r.get("partitionKey"))))
def test_registros_ida_y_vuelta_conservan_los_atributos(regs):
    """Garantía: el traspaso navegador → HTTP → navegador es fiel: ``TalosSession(regs).to_records()`` y
    ``record_from_cookie(cookie_from_record(r))`` devuelven los mismos registros con sus marcas (dominio con o sin
    punto, ruta, vencimiento, ``httpOnly``, ``secure``, ``sameSite``, ``partitionKey``; docstring del módulo)."""
    for r in regs:
        assert _norm(record_from_cookie(cookie_from_record(r))) == _norm(r)
    sess = TalosSession(regs)
    clave = lambda r: (r["name"], r["domain"], r["path"], r.get("partitionKey") or "")  # noqa: E731
    assert sorted(map(_norm, sess.to_records()), key=clave) == sorted(map(_norm, regs), key=clave)


@given(regs=st.lists(registros, max_size=4, unique_by=lambda r: (r["name"], r["domain"], r["path"],
                                                                     r.get("partitionKey"))),
       plano=st.dictionaries(st.sampled_from(("p", "q")), valores, max_size=2))
def test_guardar_y_cargar_la_sesion_es_exacto(tmp_path_factory, regs, plano):
    """Garantía: ``TalosSession.save``/``load`` devuelven la misma sesión (cookies con ámbito y dict plano) y con otra
    clave de sellado no se abre (``SessionFileError``, nunca datos)."""
    from talos import seal as S
    from talos.session_cookies import SessionFileError
    d = tmp_path_factory.mktemp("ses")
    clave, otra = S.SealKey(b"\x01" * 32), S.SealKey(b"\x02" * 32)
    sess = TalosSession(regs)
    sess.update(plano)
    p = sess.save(d / "s.bin", seal_key=clave)
    s2 = TalosSession.load(p, seal_key=clave)
    k = lambda r: (r["name"], r["domain"], r["path"], r.get("partitionKey") or "")  # noqa: E731
    assert sorted(map(_norm, s2.to_records()), key=k) == sorted(map(_norm, sess.to_records()), key=k)
    assert s2._sin_ambito == sess._sin_ambito
    if S.is_sealed(p.read_bytes()):                       # sin DPAPI: AES con la clave
        with pytest.raises(SessionFileError):
            TalosSession.load(p, seal_key=otra)


@given(cookie=st.fixed_dictionaries({"name": st.sampled_from(("k", "WAF")), "value": valores}),
       forma=st.one_of(st.tuples(st.just("url"), urls), st.tuples(st.just("domain"), st.tuples(hosts, st.booleans()))),
       destinos=st.lists(urls, min_size=1, max_size=6))
@example(cookie={"name": "k", "value": "v"}, forma=("url", ("http", "web", "/")), destinos=[("http", "web.local", "/")])
def test_la_cookie_del_sitio_solo_va_a_su_sitio(cookie, forma, destinos):
    """Garantía de ``Config.site_cookies`` (docstring de :mod:`talos.sitecookies`): «la mandan solo al host al que
    aplica»: con ``url``, solo a ese host; con ``domain`` sin punto, solo a ese host; con punto, a él y sus
    subdominios. Se mira la vía HTTP (``TalosSession`` con los registros normalizados, como ``make_fetcher``)."""
    from talos.sitecookies import normalize
    c = dict(cookie)
    if forma[0] == "url":
        esquema, host, ruta = forma[1]
        assume(not host.startswith("["))                   # IPv6: normalize lo rechaza a propósito
        c["url"] = f"{esquema}://{host}{ruta}"
        dominio, solo_host = host, True
    else:
        host, punto = forma[1]
        assume(not host.startswith("["))
        c["domain"] = ("." if punto else "") + host
        dominio, solo_host = host, not punto
    try:
        regs = normalize([c])
    except ValueError:
        return
    sess = TalosSession(regs)
    for d in destinos:
        if _enviadas(sess, _url(d)):
            esquema, h, _ = d
            assert (h == dominio) if solo_host else _casa_dominio(h, dominio), (c, _url(d))
            assert not regs[0]["secure"] or esquema == "https", (c, _url(d))
