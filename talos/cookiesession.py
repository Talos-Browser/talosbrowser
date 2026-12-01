"""Sesión HTTP de quien llama (:class:`TalosSession`): cookies con ÁMBITO sobre un ``http.cookiejar.CookieJar``.

Por qué existe (casos 03, 04 y 06 de las mejoras 2026-10-06). Antes el cliente HTTP recibía la sesión como cookies
POR PETICIÓN sobre un jar compartido por hilo que se limpiaba en cada ``make_fetcher``, y cada cliente lo resolvía a
su manera: httpx perdía la sesión tras una redirección y duplicaba el nombre tras una renovación; curl_cffi ignoraba
la renovación y reventaba con un ``httpx.Cookies``. Lo que el servidor renovaba no volvía ni a quien llama ni al
navegador. Ahora la sesión es UN objeto de quien llama y Talos hace él mismo lo que antes delegaba en el cliente:

  - :meth:`TalosSession.cookie_header` arma la cabecera ``Cookie`` de una URL con SOLO las cookies que aplican a ese
    host, ruta y esquema (política endurecida a lo que hace un navegador, ver :class:`_Politica`);
  - :meth:`TalosSession.extract` procesa los ``Set-Cookie`` de una respuesta (también los de una redirección) y anota
    lo que cambió, incluidos los BORRADOS (``Max-Age=0``), para devolverlo al navegador con :meth:`to_context`.

Un ``dict`` plano no tiene ámbito: sus cookies se fijan como cookies de HOST para cada host que quien llama pide
explícitamente (nunca para el destino de una redirección a otro host) y, si el servidor fija luego una cookie del
mismo nombre, gana la del servidor. Formato de los registros = el de Playwright (``context.cookies()``):
``name, value, domain, path, expires, httpOnly, secure, sameSite`` y ``partitionKey`` si viene; el dominio con
punto inicial es una cookie de DOMINIO y sin punto, una cookie de HOST. Módulo puro (sin red), seguro entre hilos.
"""
from __future__ import annotations

import calendar
import copy
import ipaddress
import json
import re
import threading
import time
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy, eff_request_host
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

from ._marca_cuenta import es_marca as _es_marca_cuenta

# Marcas internas en ``Cookie._rest`` (no son atributos del cable: nunca se mandan al servidor).
_LOCAL = "X-Talos-Host"            # host SIN punto ('localhost'): CookieJar lo guarda como 'localhost.local'
_SIN_AMBITO = "X-Talos-SinAmbito"  # cookie que vino de un dict plano, fijada para un host pedido
_PARTICION = "X-Talos-PartitionKey"
_ANCESTRO = "X-Talos-CrossSiteAncestor"  # ``_crHasCrossSiteAncestor`` de Playwright: sin él, add_cookies pone True

_CLAVES_REGISTRO = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite", "partitionKey")


def egress_tag(x: Any) -> Optional[Tuple[Optional[str], bool]]:
    """Marca de egreso normalizada: ``(proxy, require_proxy)`` o ``None`` si no hay ninguna política (sin proxy y
    sin exigirlo) o ``x`` no es una marca (un doble de prueba, un ``MagicMock``…: nunca se adivina un egreso)."""
    if not isinstance(x, tuple) or len(x) != 2:
        return None
    proxy, req = x
    proxy = proxy if isinstance(proxy, str) and proxy else None
    req = req is True
    return (proxy, req) if (proxy or req) else None


# ---- política ----------------------------------------------------------------------------------------------
def _host_es_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(str(host).strip("[]"))
        return True
    except ValueError:
        return False


def _origen_seguro(url: str) -> bool:
    """¿La respuesta llegó de un origen seguro? ``https``/``wss`` o loopback (``localhost``, ``*.localhost``, 127/8,
    ``::1``): Chromium trata loopback como seguro también por ``http``."""
    try:
        p = urlsplit(str(url))
        esquema, host = (p.scheme or "").lower(), (p.hostname or "").lower()
    except ValueError:
        return False
    if esquema in ("https", "wss") or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _es_sufijo_publico(dominio: str, host: str) -> bool:
    """¿``Domain=dominio`` es un sufijo público y no el propio host (``gob.mx`` fijado por ``x.gob.mx``)? Por la
    lista pública de sufijos de :mod:`talos.psl` (la de Chromium: ICANN y privados, ``github.io``, ``blogspot.com``)."""
    from .psl import is_public_suffix
    d = str(dominio).lstrip(".").lower()
    if not d or d == str(host).lower() or _host_es_ip(d):
        return False
    # Sufijo público: lo que cuelga directamente de él ya es registrable («x.gob.mx»). Un subdominio de un sitio
    # («accounts.example.com») no lo es.
    return is_public_suffix(d)


def _sufijo_del_propio_host(dominio: str, host: str) -> bool:
    """¿``Domain=dominio`` es el propio ``host`` y además un sufijo público (``intranet``, ``localhost``, ``gob.mx``)?
    El navegador la vuelve cookie de HOST (RFC 6265bis §5.6); no lo es una IP (la cubre :func:`_casa_host_real`)."""
    from .psl import is_public_suffix
    d = str(dominio).lstrip(".").lower()
    return bool(d) and d == str(host).lower() and not _host_es_ip(d) and is_public_suffix(d)


class _Politica(DefaultCookiePolicy):
    """La política de la stdlib, endurecida a lo que hace un navegador:

      - ``DomainStrictNonDomain``: una cookie de HOST (sin atributo ``Domain``) vuelve SOLO a ese host. El modo
        liberal por defecto de la stdlib la mandaba también a ``sub.host`` (fuga de sesión a otro host).
      - ``strict_domain``: rechaza ``Domain=.co.uk`` y similares (heurística de la stdlib; no es la PSL completa).
      - prefijos ``__Secure-``/``__Host-`` (RFC 6265bis): la cookie se rechaza si no cumple sus condiciones.
      - ``Secure`` (y con ella los prefijos) solo desde un origen seguro (:func:`_origen_seguro`; RFC 6265bis §5.7):
        cualquiera en el camino de un ``http://`` podía plantar una que luego viaja por https.
      - ``Domain=`` que es un sufijo público (``gob.mx`` desde ``x.gob.mx``; :func:`_es_sufijo_publico`): iría a todos
        los sitios del sufijo. Se decide con la lista pública de sufijos (:mod:`talos.psl`, con los privados como
        ``github.io``). Con ``browser_rules=False`` (``TalosSession(browser_cookie_rules=False)``), como antes.
      - particiones (CHIPS): una cookie particionada solo vuelve si su partición es la del nivel superior de la
        petición (:func:`_particion_aplica`)."""

    def __init__(self, browser_rules: bool = True) -> None:
        super().__init__(strict_domain=True, strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
        self.browser_rules = bool(browser_rules)

    def set_ok(self, cookie, request):
        if not super().set_ok(cookie, request):
            return False
        if cookie.domain_specified and not _casa_host_real(cookie, eff_request_host(request)[0]):
            return False        # ``web`` no fija ``Domain=web.local``: la stdlib lo dejaba (casa contra «web.local»)
        if self.browser_rules and cookie.secure and not _origen_seguro(request.get_full_url()):
            return False
        if self.browser_rules and cookie.domain_specified and _es_sufijo_publico(cookie.domain,
                                                                                 eff_request_host(request)[0]):
            return False
        if cookie.domain_specified and _host_es_ip(eff_request_host(request)[1]) \
                and cookie.domain.lstrip(".").lower() != eff_request_host(request)[1].lower():
            return False        # ``Domain=`` en un host IP solo vale con la IP entera (RFC 6265 §5.1.3), no ``0.0.1``
        nombre = (cookie.name or "").lower()
        if nombre.startswith("__secure-") and not cookie.secure:
            return False
        if nombre.startswith("__host-") and (not cookie.secure or cookie.domain_specified or cookie.path != "/"):
            return False
        return True

    def return_ok(self, cookie, request):
        if not super().return_ok(cookie, request):
            return False
        if not _casa_host_real(cookie, eff_request_host(request)[0]):
            return False                                       # la de «web» no va a «web.local», ni al revés
        r = _rest(cookie)
        if _PARTICION in r and not _particion_aplica(r[_PARTICION], r.get(_ANCESTRO), request.get_full_url()):
            return False                                       # CHIPS: partición de otro nivel superior
        return True


class _SinCookies(DefaultCookiePolicy):
    """Política que no guarda ni devuelve nada: el jar PROPIO del cliente (httpx) queda inerte, así el cliente
    jamás manda una cookie que Talos no puso ni guarda una que llegó (la sesión es solo :class:`TalosSession`)."""

    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        return False

    def domain_return_ok(self, domain, request):
        return False

    def path_return_ok(self, path, request):
        return False


def inert_cookiejar() -> CookieJar:
    """``CookieJar`` que no acepta ni devuelve cookies (para el cliente pooled; ver :class:`_SinCookies`)."""
    return CookieJar(policy=_SinCookies())


# ---- adaptadores mínimos para la maquinaria de la stdlib ---------------------------------------------------
def _url_canonica(url: str) -> str:
    """``url`` como la ve la política de cookies: SIN ``usuario:clave@`` (``Request.host`` de la stdlib los deja pegados al
    host: la cookie quedaba con el dominio ``usuario:clave@host``, con la clave dentro de los registros, y no volvía a
    ``host``), con el host en minúsculas y en ASCII (IDNA, como lo guarda un navegador: ``ñandú.test`` →
    ``xn--and-6ma2c.test``) y sin ``:`` de puerto vacío. Solo para casar cookies: nunca va a la red. Una URL que no se
    deja partir se devuelve tal cual."""
    try:
        p = urlsplit(url)
        host = p.hostname
        puerto = p.port
    except ValueError:
        return url
    if not host or p.scheme not in ("http", "https", "ws", "wss"):
        return url
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
    if ":" in host:
        host = f"[{host}]"
    cola = p.path + (f"?{p.query}" if p.query else "")
    return f"{p.scheme}://{host}{'' if puerto is None else ':' + str(puerto)}{cola}"


def _peticion(url: str) -> urllib.request.Request:
    return urllib.request.Request(_url_canonica(url))


class _Cabeceras:
    def __init__(self, set_cookies: List[str]):
        self._v = list(set_cookies)

    def get_all(self, name, failobj=None):
        if str(name).lower() == "set-cookie":
            return list(self._v)
        return [] if failobj is None else failobj


class _Respuesta:
    """Lo único que ``CookieJar.make_cookies`` lee de una respuesta: ``info().get_all('Set-Cookie')``."""

    def __init__(self, set_cookies: List[str]):
        self._h = _Cabeceras(set_cookies)

    def info(self):
        return self._h


class _Recolector(CookieJar):
    """Jar de paso para PARSEAR ``Set-Cookie`` con la stdlib sin sus efectos. ``make_cookies`` borra la cookie que
    un ``Max-Age=0``/``Expires`` pasado nombra llamando a ``clear`` SIN consultar la política: sobre el jar real eso
    dejaría que cualquier host borrara cookies de OTRO dominio. Aquí solo se anota el borrado pedido; la sesión lo
    valida con su política antes de aplicarlo."""

    def __init__(self, policy):
        super().__init__(policy)
        self.borrados: List[Tuple[str, str, str]] = []

    def clear(self, domain=None, path=None, name=None):  # noqa: D401 — firma de CookieJar.clear
        if name is not None:
            self.borrados.append((domain, path, name))


# ---- conversión registro (Playwright) <-> Cookie -----------------------------------------------------------
def _rest(c: Cookie) -> dict:
    return getattr(c, "_rest", None) or {}


def _attr(c: Cookie, nombre: str) -> Tuple[bool, Any]:
    """(presente, valor) de un atributo no estándar, sin distinguir mayúsculas (``HttpOnly``/``httponly``)."""
    n = nombre.lower()
    for k, v in _rest(c).items():
        if str(k).lower() == n:
            return True, v
    return False, None


def _samesite(v: Any) -> Optional[str]:
    s = str(v or "").strip().lower()
    return {"strict": "Strict", "lax": "Lax", "none": "None"}.get(s)


def _host_jar(host: str) -> Tuple[str, Optional[str]]:
    """Dominio con el que CookieJar guarda una cookie de HOST: el host tal cual, o ``host + '.local'`` si no tiene
    punto (así lo calcula ``eff_request_host``). Devuelve también el host original cuando hubo que añadir '.local'."""
    h = host.lower()
    if "." not in h:
        return h + ".local", h
    return h, None


def cookie_from_record(r: Mapping) -> Optional[Cookie]:
    """``Cookie`` de la stdlib desde un registro de Playwright, o ``None`` si el registro no sirve (sin nombre, sin
    valor o sin dominio/url). Dominio con punto → cookie de DOMINIO; sin punto → cookie de HOST. ``expires=-1`` (o
    ausente) → cookie de sesión. ``httpOnly``/``sameSite``/``partitionKey`` viajan en los atributos no estándar."""
    try:
        nombre, valor = r.get("name"), r.get("value")
    except Exception:  # noqa: BLE001 — no es un registro
        return None
    if not nombre or valor is None:
        return None
    dom = str(r.get("domain") or "").strip().lower()
    path = str(r.get("path") or "")
    secure = bool(r.get("secure"))
    if not dom and r.get("url"):
        # Forma ``{name, value, url}`` de ``add_cookies``: mismo cálculo que Playwright (host de la URL, ruta hasta la
        # última '/', secure si es https).
        try:
            partes = urlsplit(str(r.get("url")))
            dom = (partes.hostname or "").lower()
            if not path:
                p = partes.path or "/"
                path = p[:p.rfind("/") + 1] or "/"
            secure = secure or partes.scheme == "https"
        except Exception:  # noqa: BLE001
            return None
    if not dom:
        return None
    path = path or "/"
    rest: Dict[str, Any] = {}
    if dom.startswith("."):
        domain, especificado = dom, True
    else:
        domain, original = _host_jar(dom)
        especificado = False
        if original:
            rest[_LOCAL] = original
    if r.get("httpOnly"):
        rest["HttpOnly"] = None
    ss = _samesite(r.get("sameSite"))
    if ss:
        rest["SameSite"] = ss
    if r.get("partitionKey") is not None:
        rest[_PARTICION] = r.get("partitionKey")
        if r.get("_crHasCrossSiteAncestor") is not None:
            rest[_ANCESTRO] = bool(r.get("_crHasCrossSiteAncestor"))
    exp = r.get("expires")
    try:
        exp = float(exp) if exp is not None else None
    except (TypeError, ValueError):
        exp = None
    if exp is None or exp < 0:
        expires, discard = None, True
    else:
        expires, discard = exp, False
    return Cookie(0, str(nombre), str(valor), None, False, domain, especificado, especificado, path, True, secure,
                  expires, discard, None, None, rest)


def record_from_cookie(c: Cookie) -> dict:
    """Registro con el formato de Playwright desde una ``Cookie`` (inverso de :func:`cookie_from_record`)."""
    rest = _rest(c)
    if c.domain_specified:
        dominio = "." + (c.domain or "").lstrip(".")
    else:
        dominio = rest.get(_LOCAL) or c.domain
    http_only, _ = _attr(c, "httponly")
    out = {"name": c.name, "value": c.value if c.value is not None else "", "domain": dominio,
           "path": c.path or "/", "expires": c.expires if c.expires is not None else -1,
           "httpOnly": bool(http_only), "secure": bool(c.secure)}
    _, ss = _attr(c, "samesite")
    ss = _samesite(ss)
    if ss:
        out["sameSite"] = ss
    if _PARTICION in rest:
        out["partitionKey"] = rest[_PARTICION]
        if rest.get(_ANCESTRO) is not None:
            out["_crHasCrossSiteAncestor"] = bool(rest[_ANCESTRO])
    return out


def records_from_context(ctx: Any, *, url: Optional[str] = None) -> list:
    """Registros de ``ctx.cookies()`` con TODO lo que da Playwright y el dominio tal cual (con su punto). ``url``
    filtra por host (y sus dominios padre). ``[]`` ante cualquier problema (contexto muerto/incompatible). Nunca trae
    la marca de cuenta (:mod:`talos._marca_cuenta`): no es sesión de ningún sitio."""
    try:
        crudas = ctx.cookies() or []
    except Exception:  # noqa: BLE001 — contexto muerto/incompatible → sin sesión que traspasar
        return []
    host = ""
    if url:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except Exception:  # noqa: BLE001
            host = ""
    out: list = []
    for c in crudas:
        try:
            nombre, valor = c.get("name"), c.get("value")
            if not nombre or valor is None or _es_marca_cuenta(c):
                continue
            dom = str(c.get("domain") or "")
            base = dom.lstrip(".").lower()
            if host and base and not (host == base or host.endswith("." + base)):
                continue
            reg = dict(c)                                    # conserva expires/httpOnly/secure/sameSite/partitionKey…
            reg["name"], reg["value"], reg["domain"] = nombre, valor, dom
            reg["path"] = c.get("path") or "/"
            out.append(reg)
        except Exception:  # noqa: BLE001 — una cookie rara no invalida el resto
            continue
    return out


def _firma(c: Cookie) -> tuple:
    """Lo que, si cambia, cuenta como RENOVACIÓN (valor, vencimiento y marcas)."""
    return (c.value, c.expires, bool(c.secure), _attr(c, "httponly")[0], _samesite(_attr(c, "samesite")[1]))


def _host_real(c: Cookie) -> str:
    """Host de una cookie de HOST tal como lo pidió la red: la stdlib guarda la de ``web`` como ``web.local`` (lo que
    sería OTRO host, ``web.local`` de mDNS) y el original va en ``_LOCAL``."""
    return _rest(c).get(_LOCAL) or c.domain


def _casa_host_real(c: Cookie, host: str) -> bool:
    """¿La cookie aplica al host REAL ``host`` (RFC 6265 §5.1.3)? La stdlib casa contra ``host + '.local'`` cuando el
    host no tiene punto, así que la de ``web`` iba a ``web.local`` y la de ``web.local`` a ``web``. Un ``Domain=`` que
    es una IP solo vale para esa IP, no para el nombre ``a.127.0.0.1``."""
    if not c.domain_specified:
        return _host_real(c) == host
    d = (c.domain or "").lstrip(".")
    return host == d or (host.endswith("." + d) and not _host_es_ip(d) and not _host_es_ip(host))


def _aplica_a_host(dominio: str, especificado: bool, erhn: str) -> bool:
    """¿Una cookie con ese dominio aplica al host (forma ``erhn`` de CookieJar)?"""
    if especificado:
        d = dominio if dominio.startswith(".") else "." + dominio
        return ("." + erhn).endswith(d)
    return dominio == erhn


# ---- particiones (CHIPS) -------------------------------------------------------------------------------------
# Chromium guarda una cookie ``Partitioned`` bajo el sitio de nivel superior donde se fijó (``partitionKey``, p. ej.
# ``https://a.test``) más ``_crHasCrossSiteAncestor`` (fijada en un iframe de terceros); solo la manda en ESA
# partición. El HTTP de Talos pide como quien abre la URL arriba: su nivel superior es el sitio de la propia URL.
def _particion_aplica(pk: Any, ancestro: Any, url: str) -> bool:
    """¿Viaja una cookie particionada bajo ``pk`` en una petición DIRECTA a ``url``? Solo la de la partición del
    sitio de ``url`` (``pk`` es un sitio, esquema y dominio registrable, como lo da Chromium) y sin ancestro de otro
    sitio. La fijada por un iframe dentro de OTRO sitio se guarda (y vuelve al navegador), pero no se manda."""
    if ancestro is True:
        return False
    try:
        p, u = urlsplit(str(pk)), urlsplit(str(url))
        sitio, host = (p.hostname or "").lower(), (u.hostname or "").lower()
    except ValueError:
        return False
    if not sitio or not host or (p.scheme or "").lower() != (u.scheme or "").lower():
        return False
    return host == sitio or host.endswith("." + sitio)


def _clave_cookie(c: Cookie) -> tuple:
    """Identidad de una cookie en la sesión: ``(nombre, dominio del jar, ruta, partición)``."""
    return (c.name, c.domain, c.path, _rest(c).get(_PARTICION), _rest(c).get(_LOCAL))


def _nombre_en_jar(c: Cookie) -> str:
    """Clave del nombre dentro del ``CookieJar``: la stdlib guarda UNA cookie por (dominio, ruta, nombre) y la
    misma cookie en dos particiones son dos cookies, así que una particionada lleva la partición en la clave."""
    pk = _rest(c).get(_PARTICION)
    nombre = c.name if pk is None else f"{c.name}\x00{pk}"
    local = _rest(c).get(_LOCAL)              # la de «web» y la de «web.local» comparten dominio en el jar
    return nombre if local is None else f"{nombre}\x00@{local}"


class _Jar(CookieJar):
    """``CookieJar`` con la partición en la identidad de cada cookie (ver :func:`_nombre_en_jar`). Sin cookies
    particionadas guarda exactamente lo mismo que el de la stdlib."""

    def set_cookie(self, cookie):
        with self._cookies_lock:
            self._cookies.setdefault(cookie.domain, {}).setdefault(cookie.path, {})[_nombre_en_jar(cookie)] = cookie

    def clear_expired_cookies(self):
        with self._cookies_lock:
            ahora = time.time()
            for c in list(self):
                if c.is_expired(ahora):
                    try:
                        self.clear(c.domain, c.path, _nombre_en_jar(c))
                    except KeyError:
                        pass


def _atributos(set_cookie: str) -> set:
    """Nombres (en minúsculas) de los atributos de un ``Set-Cookie``."""
    return {p.split("=", 1)[0].strip().lower() for p in str(set_cookie).split(";")[1:]}


_MESES_EXP = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DIAS_EXP = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_SEP_FECHA = re.compile(r"[\x09\x20-\x2f\x3b-\x40\x5b-\x60\x7b-\x7e]+")      # delimitadores de RFC 6265 §5.1.1


def _fecha_rfc6265(valor: str) -> Optional[Tuple[int, bool]]:
    """``(época, año_de_2_cifras)`` de una fecha de ``Expires`` leída como un navegador (RFC 6265 §5.1.1), o ``None`` si
    no se entiende (año < 1601 incluido: el navegador ignora el atributo). La stdlib (``http2time``) tropieza en dos:
    una fecha ANTERIOR a 1970 no la entiende (la cookie quedaba como de sesión en vez de borrarse) y un año de dos
    cifras lo pone en el siglo más cercano al actual (``01-Jan-70`` era 2070; el estándar dice 70-99 → 19xx)."""
    hora = dia = mes = anio = None
    for tok in _SEP_FECHA.split(str(valor)):
        if not tok:
            continue
        m = re.match(r"(\d{1,2}):(\d{1,2}):(\d{1,2})(?!\d)", tok)
        if hora is None and m:
            hora = tuple(int(x) for x in m.groups())
            continue
        m = re.match(r"(\d{1,2})(?!\d)", tok)
        if dia is None and m:
            dia = int(m.group(1))
            continue
        m = re.match(r"(?i)(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", tok)
        if mes is None and m:
            mes = _MESES_EXP.index(m.group(1).lower()) + 1
            continue
        m = re.match(r"(\d{2,4})(?!\d)", tok)
        if anio is None and m:
            anio = (m.group(1), int(m.group(1)))
    if hora is None or dia is None or mes is None or anio is None:
        return None
    dos_cifras = len(anio[0]) == 2
    a = anio[1] + (1900 if dos_cifras and anio[1] >= 70 else 2000 if dos_cifras else 0)
    h, mi, s = hora
    if not (1 <= dia <= 31) or a < 1601 or h > 23 or mi > 59 or s > 59:
        return None
    try:
        return calendar.timegm((a, mes, dia, h, mi, s)), dos_cifras
    except (ValueError, OverflowError):
        return None


def _expires_rfc6265(set_cookie: str) -> str:
    """El ``Set-Cookie`` con su ``Expires`` reescrito a una fecha que la stdlib lee igual que un navegador, SOLO si hace
    falta: anterior a 1970 (borra: se pone la época) o con año de dos cifras. Con ``Max-Age`` no se toca (manda él)."""
    partes = str(set_cookie).split(";")
    if len(partes) < 2 or any(p.split("=", 1)[0].strip().lower() == "max-age" for p in partes[1:]):
        return set_cookie
    for i, p in enumerate(partes[1:], 1):
        nombre, sep, valor = p.partition("=")
        if not sep or nombre.strip().lower() != "expires":
            continue
        f = _fecha_rfc6265(valor.strip().strip('"'))
        if f is None:
            return set_cookie
        ts, dos_cifras = f
        if ts > 0 and not dos_cifras:
            return set_cookie                                  # 4 cifras y desde 1970: la stdlib la entiende igual
        d = datetime.fromtimestamp(0, timezone.utc) + timedelta(seconds=max(ts, 0))
        partes[i] = (f" Expires={_DIAS_EXP[d.weekday()]}, {d.day:02d} {_MESES_EXP[d.month - 1].capitalize()} "
                     f"{d.year:04d} {d.hour:02d}:{d.minute:02d}:{d.second:02d} GMT")
        return ";".join(partes)
    return set_cookie


_ATRIBUTOS_UNICOS = frozenset(("domain", "path", "expires", "max-age", "samesite"))


def _ultimos_rfc6265(set_cookie: str) -> str:
    """El ``Set-Cookie`` con UNA aparición de cada atributo de valor, la ÚLTIMA (RFC 6265 §5.3, como el navegador). La
    stdlib se quedaba con la primera: ``Domain=a.ejemplo.com; Domain=ejemplo.com`` era una cookie de ``a.ejemplo.com``
    para Talos y otra cosa para el navegador. Sin repetidos, el texto no cambia."""
    partes = str(set_cookie).split(";")
    vistos: set = set()
    quedan: list = []
    for p in reversed(partes[1:]):
        k = p.split("=", 1)[0].strip().lower()
        if k in _ATRIBUTOS_UNICOS and k in vistos:
            continue
        vistos.add(k)
        quedan.append(p)
    if len(quedan) == len(partes) - 1:
        return set_cookie
    return ";".join([partes[0]] + quedan[::-1])


def _path_rfc6265(set_cookie: str) -> str:
    """El ``Set-Cookie`` sin su ``Path=`` si no empieza por ``/`` (RFC 6265 §5.2.4: se usa la ruta por defecto, la de la
    petición). La stdlib guardaba ``dir`` tal cual: la cookie no volvía a ninguna ruta y ``add_cookies`` la rechaza."""
    partes = str(set_cookie).split(";")
    for i, p in enumerate(partes[1:], 1):
        nombre, sep, valor = p.partition("=")
        if sep and nombre.strip().lower() == "path" and valor.strip() and not valor.strip().startswith("/"):
            return ";".join(partes[:i] + partes[i + 1:])
    return set_cookie


def _es_registro_borrado(r: Mapping, ahora: float) -> bool:
    if r.get("deleted"):
        return True
    exp = r.get("expires")
    try:
        return exp is not None and 0 <= float(exp) <= ahora
    except (TypeError, ValueError):
        return False


# ---- la sesión ---------------------------------------------------------------------------------------------
class TalosSession:
    """Sesión HTTP de UN llamador: jar propio (``http.cookiejar.CookieJar``), no compartido con nadie.

    ``cookies`` acepta lo mismo que :meth:`update`. Uso típico (traspaso navegador → HTTP → navegador)::

        sess = TalosSession.from_context(ctx)          # copia fiel de context.cookies()
        name, get = make_fetcher(session=sess)         # cada salto lleva SOLO las cookies que le aplican
        get(url, "es-CO", 15)                          # lo que el servidor renueva queda en sess
        sess.to_context(ctx)                           # devuelve al navegador lo renovado (y lo borrado)

    Seguro entre hilos (cada operación es atómica bajo un candado): dos respuestas que fijan la misma cookie quedan
    como en un navegador con dos pestañas, gana la última en procesarse.

    ``browser_cookie_rules`` (encendido): reglas del navegador que la stdlib no aplica. Una respuesta por ``http://``
    fuera de loopback no fija una cookie ``Secure`` (ni ``__Secure-``/``__Host-``) ni reemplaza o borra una ``Secure``
    que ya está (RFC 6265bis §5.7), y un ``Domain=`` que es un sufijo público (``gob.mx`` desde ``x.gob.mx``) no se
    acepta. ``False`` = como antes."""

    def __init__(self, cookies: Any = None, *, browser_cookie_rules: bool = True):
        self._policy = _Politica(browser_rules=browser_cookie_rules)
        self.jar = _Jar(policy=self._policy)
        self._lock = threading.RLock()
        self._sin_ambito: Dict[str, str] = {}
        self._materializadas: set = set()                     # (erhn, nombre) ya fijados desde el dict plano
        self._cambios: Dict[tuple, Tuple[str, Cookie]] = {}   # lo que el SERVIDOR cambió: ('set'|'del', cookie)
        self._web: Any = None                                 # almacenamiento web (opt-in, :mod:`talos.webstorage`)
        if cookies is not None:
            self.update(cookies)

    # -- construcción ----------------------------------------------------------------------------------------
    # Egreso de la sesión: ``(proxy, require_proxy)`` del contexto o la cuenta de donde nació (``None`` = ninguno,
    # egreso directo como siempre). :func:`talos.http.make_fetcher`/``make_requester`` lo usan si quien llama no
    # da ``proxy=``. Lleva el proxy (quizá con ``user:pass``): nunca se registra ni va en mensajes.
    talos_egress: Optional[Tuple[Optional[str], bool]] = None
    # Guarda SSRF del contexto de donde nació (``ctx.talos_netguard``, ``Config.block_private_networks``): el HTTP que
    # sale de esta sesión (``make_fetcher``/``make_requester``/``download``) la hereda; heredar solo la enciende.
    talos_netguard: Any = None
    # Claves de ``Config.site_cookies`` del contexto de donde nació (``ctx.talos_site_cookies``): viajan en memoria,
    # pero :meth:`save` no las escribe.
    talos_site_cookies: frozenset = frozenset()

    @classmethod
    def from_context(cls, ctx: Any, *, url: Optional[str] = None, web_storage: bool = False,
                     indexed_db: bool = False) -> "TalosSession":
        """Sesión con las cookies de un contexto de navegador (todas, salvo que ``url`` filtre por host). Hereda el
        egreso del contexto si lo abrió un :class:`~talos.browser.TalosBrowser` con ``Config.proxy`` o
        ``require_proxy`` (``ctx.talos_egress``), y su guarda SSRF (``ctx.talos_netguard``).

        ``web_storage`` (apagado = idéntico a antes): captura además ``localStorage``/``sessionStorage`` por origen
        (:meth:`capture_storage`). Capturar no manda nada: hace falta una regla :meth:`bind_storage_header`.
        ``indexed_db`` (apagado = idéntico; exige ``web_storage=True``) captura además IndexedDB por origen
        (:meth:`bind_indexeddb_header`); lo que no viaja, en :mod:`talos.webstorage`."""
        if indexed_db and not web_storage:
            raise ValueError("indexed_db=True exige web_storage=True")
        s = cls(records_from_context(ctx, url=url))
        s.talos_egress = egress_tag(getattr(ctx, "talos_egress", None))
        s.talos_netguard = getattr(ctx, "talos_netguard", None)
        s.talos_site_cookies = getattr(ctx, "talos_site_cookies", None) or frozenset()
        if web_storage:
            s.capture_storage(ctx, url=url, indexed_db=indexed_db)
        return s

    @classmethod
    def coerce(cls, cookies: Any) -> "TalosSession":
        """La MISMA sesión si ya lo es (compartida a propósito); si no, una sesión NUEVA con copia de ``cookies``
        (el objeto de quien llama no se toca)."""
        if isinstance(cookies, TalosSession):
            return cookies
        return cls(cookies)

    def update(self, cookies: Any) -> None:
        """Agrega cookies. Acepta: ``dict`` plano ``{nombre: valor}`` (sin ámbito), ``httpx.Cookies``,
        ``http.cookiejar.CookieJar``, otra :class:`TalosSession`, registros de :func:`records_from_context`
        (lista de dicts con ``name``) o una lista de ``http.cookiejar.Cookie``. Copia: no comparte objetos."""
        if cookies is None:
            return
        with self._lock:
            if isinstance(cookies, TalosSession):
                with cookies._lock:
                    otras = [c for c in cookies.jar]
                    planas = dict(cookies._sin_ambito)
                for c in otras:
                    if _SIN_AMBITO not in _rest(c):                # lo del dict plano viaja como dict plano
                        self._poner_copia(c)
                if planas:
                    self._poner_planas(planas)
                return
            jar = getattr(cookies, "jar", None)       # httpx.Cookies (y el de curl_cffi) envuelven un CookieJar;
            if isinstance(jar, CookieJar):             # se mira ANTES que Mapping: httpx.Cookies también lo es
                cookies = jar
            elif isinstance(cookies, Mapping):
                self._poner_planas(cookies)
                return
            if isinstance(cookies, CookieJar):
                for c in list(cookies):
                    self._poner_copia(c)
                return
            if isinstance(cookies, (list, tuple)):
                for item in cookies:
                    if isinstance(item, Cookie):
                        self._poner_copia(item)
                    elif isinstance(item, Mapping):
                        c = cookie_from_record(item)
                        if c is not None:
                            self.jar.set_cookie(c)
                return
            raise TypeError(f"cookies de tipo no soportado: {type(cookies).__name__}")

    def _poner_copia(self, c: Cookie) -> None:
        c2 = copy.copy(c)
        c2._rest = dict(_rest(c))
        self.jar.set_cookie(c2)

    def _poner_planas(self, planas: Mapping) -> None:
        nombres = set()
        for k, v in planas.items():
            if k is None or v is None:
                continue
            self._sin_ambito[str(k)] = str(v)
            nombres.add(str(k))
        # Un valor nuevo para un nombre ya fijado reemplaza al anterior en la próxima petición.
        self._materializadas = {m for m in self._materializadas if m[1] not in nombres}
        for c in list(self.jar):
            if _SIN_AMBITO in _rest(c) and c.name in nombres:
                self._quitar(c)

    def _quitar(self, c: Cookie) -> None:
        try:
            self.jar.clear(c.domain, c.path, _nombre_en_jar(c))
        except KeyError:
            pass

    # -- envío -----------------------------------------------------------------------------------------------
    def _aplicables(self, req) -> List[Cookie]:
        pol = self._policy
        pol._now = int(time.time())
        out = []
        for c in self.jar:
            if pol.domain_return_ok(c.domain, req) and pol.path_return_ok(c.path, req) and pol.return_ok(c, req):
                out.append(c)
        return out

    def _materializar(self, req) -> None:
        """Fija las cookies del dict plano como cookies de HOST para el host de ``req`` (una vez por host y
        nombre), salvo que ya haya una cookie con ámbito de ese nombre que aplique: la del servidor gana."""
        if not self._sin_ambito:
            return
        req_host, erhn = eff_request_host(req)
        presentes = {c.name for c in self._aplicables(req)}
        for nombre, valor in self._sin_ambito.items():
            marca = (req_host, nombre)                      # no erhn: «web» y «web.local» son dos hosts
            if marca in self._materializadas:
                continue
            self._materializadas.add(marca)
            if nombre in presentes:
                continue
            rest: Dict[str, Any] = {_SIN_AMBITO: None}
            if erhn != req_host:
                rest[_LOCAL] = req_host
            self.jar.set_cookie(Cookie(0, nombre, valor, None, False, erhn, False, False, "/", True, False,
                                       None, True, None, None, rest))

    def cookie_header(self, url: str, *, explicit: bool = True) -> Optional[str]:
        """Valor de la cabecera ``Cookie`` para ``url`` (``None`` si no aplica ninguna). ``explicit=True`` = es una
        URL que quien llama pidió (no el destino de una redirección): solo ahí se fijan las cookies del dict
        plano."""
        with self._lock:
            req = _peticion(url)
            if explicit:
                self._materializar(req)
            self.jar.add_cookie_header(req)
            return req.get_header("Cookie")

    # -- recepción -------------------------------------------------------------------------------------------
    def _foto(self) -> Dict[tuple, Cookie]:
        return {_clave_cookie(c): c for c in self.jar}

    def extract(self, url: str, set_cookies: Iterable[str]) -> bool:
        """Procesa los ``Set-Cookie`` de la respuesta a ``url``, EN ORDEN (borrar y volver a fijar no es lo mismo
        que fijar y borrar). ``True`` si la sesión cambió (renovación, cookie nueva o borrado). Solo se aceptan
        cookies (y borrados) que la política admite para ESE host: un host no fija ni borra cookies de otro."""
        valores = [str(v) for v in (set_cookies or []) if v]
        if not valores:
            return False
        with self._lock:
            url = _url_canonica(url)
            req = _peticion(url)
            req_host, erhn = eff_request_host(req)
            inseguro = self._policy.browser_rules and not _origen_seguro(url)   # no pisa ni borra una Secure
            antes = self._foto()
            borrados: Dict[tuple, Cookie] = {}
            for v in valores:
                v = _path_rfc6265(_expires_rfc6265(_ultimos_rfc6265(v)))
                tmp = _Recolector(self._policy)
                nuevas = tmp.make_cookies(_Respuesta([v]), req)
                attrs = _atributos(v)
                partitioned = "partitioned" in attrs and "secure" in attrs    # CHIPS exige Secure
                for dom, path, nombre in tmp.borrados:
                    esp = str(dom).startswith(".")
                    if esp and self._policy.browser_rules and _sufijo_del_propio_host(dom, req_host):
                        dom, esp = erhn, False                     # borra la cookie de HOST que fijó (abajo)
                    sonda = Cookie(0, nombre, "", None, False, dom, esp, esp, path, True, False, None, True, None,
                                   None, {})
                    if not DefaultCookiePolicy.set_ok(self._policy, sonda, req):   # dominio/ruta ajenos
                        continue
                    if esp and (not _casa_host_real(sonda, req_host) or (
                            self._policy.browser_rules and _es_sufijo_publico(dom, req_host))):
                        continue                                   # ni de otro host ni de un sufijo público (.local)
                    if inseguro and self._pisa_segura(nombre, dom, path):
                        continue
                    if not esp and erhn != req_host:
                        sonda.set_nonstandard_attr(_LOCAL, req_host)
                    self._ceder_sin_ambito(sonda)                  # el borrado del servidor gana al dict plano
                    previa = self._reemplazada(nombre, dom, path, url, partitioned, _rest(sonda).get(_LOCAL))
                    if previa is None and partitioned:
                        self._particionar(sonda, url)
                    tumba = previa if previa is not None else sonda
                    borrados[_clave_cookie(tumba)] = tumba
                    self._quitar(tumba)
                for c in nuevas:
                    if c.domain_specified and self._policy.browser_rules and _sufijo_del_propio_host(c.domain,
                                                                                                     req_host):
                        # RFC 6265bis §5.6: ``Domain=`` sufijo público e igual al host → cookie de HOST. Sin esto,
                        # ``Domain=intranet`` desde ``intranet`` iba también a ``x.intranet``.
                        c.domain, c.domain_specified, c.domain_initial_dot = erhn, False, False
                    if not self._policy.set_ok(c, req):
                        continue
                    if inseguro and self._pisa_segura(c.name, c.domain, c.path):
                        continue
                    if not c.domain_specified and erhn != req_host:
                        c.set_nonstandard_attr(_LOCAL, req_host)
                    self._ceder_sin_ambito(c)                      # la cookie del servidor gana al dict plano
                    previa = self._reemplazada(c.name, c.domain, c.path, url, partitioned, _rest(c).get(_LOCAL))
                    if previa is not None:
                        # Vuelve a la partición de la que REEMPLAZA (también si la renovación olvidó el atributo).
                        for marca in (_PARTICION, _ANCESTRO):
                            if marca in _rest(previa):
                                c.set_nonstandard_attr(marca, _rest(previa)[marca])
                    elif partitioned:
                        self._particionar(c, url)
                    self.jar.set_cookie(c)
            despues = self._foto()
            cambio = self._anotar(antes, despues)
            for clave, tumba in borrados.items():
                if clave not in despues:                           # fijada DESPUÉS del borrado: vale la fijación
                    # Se anota aunque la sesión no la tuviera: el navegador sí puede tenerla y el servidor pidió
                    # borrarla para este host.
                    self._cambios[clave] = ("del", tumba)
                    cambio = True
            return cambio

    def _pisa_segura(self, nombre: str, dominio: str, ruta: str) -> bool:
        """¿Hay una cookie ``Secure`` que un ``Set-Cookie`` llegado por un origen NO seguro reemplazaría o borraría?
        RFC 6265bis §5.7 («leave secure cookies alone»): mismo nombre, dominios que casan en un sentido u otro y la
        ruta nueva dentro de la suya."""
        d = str(dominio).lstrip(".")
        for o in self.jar:
            if o.name != nombre or not o.secure:
                continue
            od = str(o.domain).lstrip(".")
            if d != od and not d.endswith("." + od) and not od.endswith("." + d):
                continue
            p = o.path or "/"
            if ruta == p or (ruta.startswith(p) and (p.endswith("/") or ruta[len(p):].startswith("/"))):
                return True
        return False

    def _buscar(self, clave: tuple) -> Optional[Cookie]:
        return next((c for c in self.jar if _clave_cookie(c) == clave), None)

    def _reemplazada(self, nombre: str, dominio: str, ruta: str, url: str, partitioned: bool,
                     local: Optional[str] = None) -> Optional[Cookie]:
        """La cookie de la sesión que un ``Set-Cookie`` de la respuesta a ``url`` reemplaza o borra. Sin
        ``Partitioned``: la que no tiene partición o, si no hay, la particionada que viajó en ESTA petición (una
        renovación que olvidó el atributo vuelve a su partición). Con ``Partitioned``: la de la partición del sitio
        de ``url``. Nunca la de la partición de otro sitio de nivel superior: esa respuesta no la ve."""
        mismas = [c for c in self.jar if (c.name, c.domain, c.path, _rest(c).get(_LOCAL)) == (nombre, dominio, ruta,
                                                                                               local)]
        if not partitioned:
            sin = next((c for c in mismas if _PARTICION not in _rest(c)), None)
            if sin is not None:
                return sin
        return next((c for c in mismas if _PARTICION in _rest(c)
                     and _particion_aplica(_rest(c)[_PARTICION], _rest(c).get(_ANCESTRO), url)), None)

    def _particionar(self, c: Cookie, url: str) -> None:
        """Pone a ``c`` en la partición de una petición directa a ``url``: el sitio de ``url`` (``esquema://dominio
        registrable``, como la ``partitionKey`` de Chromium), sin ancestro de otro sitio. El sitio sale de una
        partición que la sesión ya tiene y le aplica (la calculó Chromium con la lista pública de sufijos) o, si no
        hay, de :func:`talos.hostgate.registrable_domain` (la lista pública de sufijos); Chromium la reduce a su sitio al recibirla (medido)."""
        conocidas = [str(_rest(o)[_PARTICION]) for o in self.jar
                     if _PARTICION in _rest(o) and _particion_aplica(_rest(o)[_PARTICION], None, url)]
        if conocidas:
            pk = max(conocidas, key=len)
        else:
            from .hostgate import registrable_domain
            u = urlsplit(url)
            pk = f"{(u.scheme or 'https').lower()}://{registrable_domain(u.hostname or '')}"
        c.set_nonstandard_attr(_PARTICION, pk)
        c.set_nonstandard_attr(_ANCESTRO, False)

    def _ceder_sin_ambito(self, c: Cookie) -> None:
        for vieja in list(self.jar):
            if (_SIN_AMBITO in _rest(vieja) and vieja.name == c.name
                    and _aplica_a_host(c.domain, c.domain_specified, vieja.domain)
                    and _casa_host_real(c, _host_real(vieja))):
                self._quitar(vieja)

    def _anotar(self, antes: Dict[tuple, Cookie], despues: Dict[tuple, Cookie]) -> bool:
        cambio = False
        for k, c in despues.items():
            a = antes.get(k)
            if (a is None or _firma(a) != _firma(c)) and _SIN_AMBITO not in _rest(c):
                self._cambios[k] = ("set", c)
                cambio = True
        for k, a in antes.items():
            if k not in despues:
                if _SIN_AMBITO not in _rest(a):
                    self._cambios[k] = ("del", a)
                cambio = True
        return cambio

    # -- salida ----------------------------------------------------------------------------------------------
    def __iter__(self) -> Iterator[Cookie]:
        with self._lock:
            return iter([c for c in self.jar if _SIN_AMBITO not in _rest(c)])

    def __len__(self) -> int:
        return len(list(iter(self)))

    def get(self, name: str, domain: Optional[str] = None) -> Optional[str]:
        """Valor de la cookie ``name`` (de ``domain`` si se da, con o sin punto), o ``None``."""
        base = (domain or "").lstrip(".").lower()
        for r in self.to_records():
            if r["name"] == name and (not domain or r["domain"].lstrip(".").lower() == base):
                return r["value"]
        return None

    def to_records(self) -> list:
        """Todas las cookies con ámbito, como registros de Playwright (las del dict plano no: no tienen ámbito)."""
        return [record_from_cookie(c) for c in self]

    def to_cookiejar(self) -> CookieJar:
        """Copia en un ``http.cookiejar.CookieJar`` (con la misma política), por si quien llama usa su cliente."""
        jar = _Jar(policy=_Politica())
        for c in self:
            c2 = copy.copy(c)
            c2._rest = dict(_rest(c))
            jar.set_cookie(c2)
        return jar

    def changes(self) -> list:
        """Lo que el SERVIDOR cambió desde que se creó la sesión (o desde el último :meth:`to_context`), como
        registros; un borrado lleva ``deleted=True``."""
        with self._lock:
            out = []
            for tipo, c in self._cambios.values():
                reg = record_from_cookie(c)
                if tipo == "del":
                    reg["value"], reg["deleted"] = "", True
                out.append(reg)
            return out

    @property
    def renewed(self) -> bool:
        """¿Hay cambios del servidor pendientes de devolver al navegador?"""
        with self._lock:
            return bool(self._cambios)

    def to_context(self, ctx: Any, *, reset: bool = True) -> dict:
        """Devuelve al navegador SOLO lo que el servidor cambió (ver :func:`apply_records_to_context`). Con
        ``reset`` (por defecto) los cambios aplicados se dan por entregados."""
        with self._lock:
            entregados = dict(self._cambios)
            regs = self.changes()
        resumen = apply_records_to_context(ctx, regs)
        if reset:
            with self._lock:
                for k, v in entregados.items():
                    if self._cambios.get(k) is v:            # un cambio llegado DURANTE la entrega no se pierde
                        del self._cambios[k]
        return resumen

    # -- almacenamiento web (opt-in; ver :mod:`talos.webstorage`) --------------------------------------------
    # Nada de esto corre si quien llama no lo pide: sin captura ni reglas, ``storage_headers`` devuelve ``{}`` y el
    # bucle de saltos manda exactamente lo de siempre. Los valores nunca van a ``repr``, logs ni mensajes.
    def _estado_web(self) -> Any:
        if self._web is None:
            from .webstorage import WebStorageState
            self._web = WebStorageState()
        return self._web

    def capture_storage(self, ctx: Any, *, url: Optional[str] = None, session_storage: bool = True,
                        indexed_db: bool = False) -> int:
        """Captura el almacenamiento web por origen del contexto (``localStorage`` con ``storage_state()``;
        ``sessionStorage`` de las páginas abiertas; con ``indexed_db=True``, también IndexedDB). Reemplaza lo
        capturado antes de esos orígenes, conservando lo renovado por HTTP que aún no volvió al navegador. Devuelve
        cuántas claves capturó (solo el conteo)."""
        from .webstorage import capture_all
        capturado, crudo = capture_all(ctx, url=url, session_storage=session_storage,
                                       indexed_db=indexed_db)                # E/S fuera del candado
        with self._lock:
            return self._estado_web().replace_captured(capturado, crudo)

    def bind_indexeddb_header(self, origin: str, database: str, store: str, key: Any, *,
                              header: str = "Authorization", scheme: Optional[str] = "Bearer",
                              json_path: Any = None, scope: Optional[Iterable[str]] = None) -> Any:
        """Como :meth:`bind_storage_header`, con el valor de UN registro de IndexedDB (``database``, ``store``,
        ``key``; con ``json_path`` dentro del valor). Sin ``json_path`` el registro debe ser una cadena. Mismo ámbito
        de origen que ``localStorage``. Requiere haber capturado con ``indexed_db=True``."""
        from .webstorage import AREA_IDB, idb_key
        return self.bind_storage_header(origin, idb_key(database, store, key), header=header, scheme=scheme,
                                        json_path=json_path, area=AREA_IDB, scope=scope)

    def get_indexeddb(self, origin: str, database: str, store: str, key: Any, *,
                      json_path: Any = None) -> Optional[str]:
        """Valor capturado de un registro de IndexedDB (la cadena en ``json_path``, o el registro si es una
        cadena), o ``None``."""
        from .webstorage import AREA_IDB, idb_key
        return self.get_storage(origin, idb_key(database, store, key), area=AREA_IDB, json_path=json_path)

    def set_indexeddb(self, origin: str, database: str, store: str, key: Any, value: Optional[str], *,
                      json_path: Any = None) -> None:
        """Como :meth:`set_storage` para un registro de IndexedDB. Sin ``json_path``, ``value`` es el JSON de todo el
        registro. Vuelve al navegador con :meth:`storage_to_context` solo si el registro YA existe allí."""
        from .webstorage import AREA_IDB, idb_key
        self.set_storage(origin, idb_key(database, store, key), value, area=AREA_IDB, json_path=json_path)

    def storage_state(self) -> dict:
        """Estado para ``browser.new_context(storage_state=...)``: ``localStorage`` e IndexedDB capturados por origen
        (con lo renovado por HTTP aplicado). Sin cookies (``to_context``). Playwright, al reponer, reemplaza las bases
        del origen en el contexto NUEVO."""
        with self._lock:
            return self._web.playwright_state() if self._web is not None else {"cookies": [], "origins": []}

    def bind_storage_header(self, origin: str, key: str, *, header: str = "Authorization",
                            scheme: Optional[str] = "Bearer", json_path: Any = None, area: Optional[str] = None,
                            scope: Optional[Iterable[str]] = None) -> Any:
        """Regla EXPLÍCITA: el valor de ``key`` del almacenamiento de ``origin`` (o el de ``json_path`` dentro de
        ese valor JSON: ``"auth.access_token"``) va como ``header: <scheme> <token>`` (``scheme=None`` = valor
        crudo). Viaja SOLO a peticiones cuyo origen es ``origin`` o uno de ``scope`` (orígenes explícitos de quien
        llama, p. ej. el de la API), y NUNCA tras una redirección o un autoenvío que salga del origen de la
        petición. Sin valor (clave ausente, JSON sin esa ruta, caracteres de control) no se manda nada (RN-02).
        Una regla con el mismo ``origin``, ``key`` y ``header`` reemplaza a la anterior; otra regla para la misma
        cabecera con ámbito solapado → ``ValueError``. Devuelve la :class:`~talos.webstorage.StorageBinding`."""
        from .webstorage import StorageBinding
        regla = StorageBinding.make(origin, key, header=header, scheme=scheme, json_path=json_path, area=area,
                                    scope=scope)
        with self._lock:
            web = self._estado_web()
            otras = []
            for r in web.reglas:
                if (r.origin, r.key, r.header.lower()) == (regla.origin, regla.key, regla.header.lower()):
                    continue                                      # la reemplaza
                if r.header.lower() == regla.header.lower() and set(r.scope) & set(regla.scope):
                    raise ValueError(f"ya hay una regla para {regla.header} con un ámbito que se solapa")
                otras.append(r)
            web.reglas = otras + [regla]
        return regla

    def unbind_storage_header(self, origin: str, key: Optional[str] = None, *, header: Optional[str] = None) -> int:
        """Quita las reglas de ``origin`` (de esa ``key``/``header`` si se dan). Devuelve cuántas quitó."""
        from .webstorage import parse_origin
        o = parse_origin(origin)
        with self._lock:
            if self._web is None:
                return 0
            antes = len(self._web.reglas)
            self._web.reglas = [r for r in self._web.reglas
                                if not (r.origin == o and (key is None or r.key == key)
                                        and (header is None or r.header.lower() == str(header).lower()))]
            return antes - len(self._web.reglas)

    @property
    def storage_bindings(self) -> tuple:
        """Las reglas vigentes (sin valores)."""
        with self._lock:
            return tuple(self._web.reglas) if self._web is not None else ()

    def storage_headers(self, url: str) -> Dict[str, str]:
        """Cabeceras de las reglas que aplican al ORIGEN de ``url`` (``{}`` sin reglas). El bucle de saltos
        (:func:`talos.httpflow.send`) la consulta solo mientras la cadena no salió del origen de la petición."""
        with self._lock:
            if self._web is None:
                return {}
            return self._web.headers_for(url)

    def storage_candidates(self) -> list:
        """Claves capturadas que PARECEN tokens (JWT, ``access_token``…), sin valores y sin mandar nada: sirve
        para elegir la regla. No hay detección automática (ver :func:`talos.webstorage.candidates`)."""
        from .webstorage import candidates
        with self._lock:
            return candidates(self._web.datos) if self._web is not None else []

    def get_storage(self, origin: str, key: str, *, area: Optional[str] = None,
                    json_path: Any = None) -> Optional[str]:
        """Valor capturado de ``key`` en ``origin`` (o el de ``json_path`` dentro de él), o ``None``."""
        from .webstorage import _ruta_json, extract_json, parse_origin
        o, ruta = parse_origin(origin), _ruta_json(json_path)
        with self._lock:
            if self._web is None:
                return None
            return extract_json(self._web.get(o, key, area), ruta, area == "indexedDB")

    def set_storage(self, origin: str, key: str, value: Optional[str], *, area: str = "localStorage",
                    json_path: Any = None) -> None:
        """Fija el valor RENOVADO por HTTP (p. ej. el ``access_token`` de un ``/refresh``); ``None`` lo borra.
        Con ``json_path`` reemplaza solo esa ruta dentro del JSON guardado. Las reglas lo usan desde la próxima
        petición y queda pendiente de volver al navegador con :meth:`storage_to_context`."""
        from .webstorage import AREA_IDB, AREAS_TODAS, _parse_idb_key, _poner_json, _ruta_json, parse_origin
        o, ruta = parse_origin(origin), _ruta_json(json_path)
        if area not in AREAS_TODAS:
            raise ValueError(f"area: una de {AREAS_TODAS}")
        if area == AREA_IDB:
            if _parse_idb_key(key) is None:
                raise ValueError("key de indexedDB: usa idb_key(base, almacén, clave)")
            if ruta is None and value is not None:
                try:
                    json.loads(value)
                except (ValueError, TypeError):
                    raise ValueError("value de indexedDB sin json_path: el JSON de todo el registro") from None
        if not isinstance(key, str) or not key:
            raise ValueError("key: cadena no vacía")
        if value is not None and not isinstance(value, str):
            raise TypeError("value: cadena o None")
        if ruta is not None and value is None:
            raise ValueError("json_path con value=None: para borrar la clave entera no pases json_path")
        with self._lock:
            web = self._estado_web()
            if ruta is None:
                nuevo = value
            else:
                nuevo = _poner_json((web.datos.get(o) or {}).get(area, {}).get(key), ruta, value)  # type: ignore[arg-type]
            web.set(o, area, key, nuevo)

    @property
    def storage_renewed(self) -> bool:
        """¿Hay valores del almacenamiento renovados por HTTP pendientes de devolver al navegador?"""
        with self._lock:
            return bool(self._web is not None and self._web.pendientes)

    def storage_to_context(self, ctx: Any) -> dict:
        """Devuelve al navegador lo renovado con :meth:`set_storage` (ver :func:`talos.webstorage.write_to_context`):
        compare-and-set, así un valor que el navegador renovó entretanto NO se pisa (``conflict``: gana el
        navegador). Lo escrito, lo que ya estaba y los conflictos se dan por entregados; lo ``skipped`` (sin página
        del origen para ``sessionStorage``) queda pendiente. Devuelve ``{"updated", "unchanged", "conflict",
        "skipped"}``."""
        from .webstorage import write_to_context
        with self._lock:
            if self._web is None or not self._web.pendientes:
                return {"updated": 0, "unchanged": 0, "conflict": 0, "skipped": 0}
            entregar = dict(self._web.pendientes)
        resumen, estado = write_to_context(ctx, entregar)                 # E/S con el navegador fuera del candado
        with self._lock:
            for k, v in estado.items():
                if v == "skipped":
                    continue
                actual = self._web.pendientes.get(k)
                if actual is entregar.get(k):
                    del self._web.pendientes[k]
                elif actual is not None and v in ("updated", "unchanged"):
                    # Llegó otro valor DURANTE la entrega: se queda pendiente, pero el navegador ya tiene lo
                    # entregado, que pasa a ser su ``previo`` (si no, la próxima entrega daría un conflicto falso).
                    previo = entregar[k][1]
                    if previo == actual[1]:
                        del self._web.pendientes[k]
                    else:
                        self._web.pendientes[k] = (previo, actual[1])
        return resumen

    # -- persistencia (opt-in) -------------------------------------------------------------------------------
    def save(self, path: "str | Path", *, allow_plaintext: bool = False, seal_key: Any = None) -> Path:
        """Guarda la sesión (cookies con ámbito, el dict plano, el almacenamiento web, sus reglas y lo pendiente)
        CIFRADA con DPAPI del usuario (Windows), escritura atómica. Sin DPAPI (Linux/macOS), con AES-256-GCM si hay
        clave de sellado (``seal_key``, ``TALOS_SEAL_KEY`` o ``TALOS_SEAL_KEY_FILE``; ver :mod:`talos.seal`); sin
        clave lanza :class:`~talos.session_cookies.SessionFileError` salvo ``allow_plaintext=True``: entonces va en
        claro con permiso 0600 y se avisa. El proxy NO se guarda (puede llevar credenciales): si la sesión tenía egreso, la
        cargada EXIGE proxy (``require_proxy``, fail-closed) y quien llama lo pasa con ``proxy=``. Las cookies de
        ``Config.site_cookies`` del contexto de donde nació no se guardan."""
        from . import webstorage as W
        from .sitecookies import is_site_cookie
        with self._lock:
            regs = [record_from_cookie(c) for c in self.jar if _SIN_AMBITO not in _rest(c)]
            doc = {"version": 1, "kind": "talos-session",
                   "cookies": [r for r in regs if not is_site_cookie(r, self.talos_site_cookies)],
                   "plain": dict(self._sin_ambito),
                   "egress_required": egress_tag(self.talos_egress) is not None,
                   "storage": self._web.to_doc() if self._web is not None else None}
            if self.talos_netguard is not None:              # la guarda SSRF heredada también sobrevive (con exentos)
                doc["netguard_allow"] = sorted(getattr(self.talos_netguard, "allow_hosts", ()) or ())
        payload = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        W.write_atomic(path, W.seal(payload, allow_plaintext=allow_plaintext, key=seal_key))
        return Path(path)

    @classmethod
    def load(cls, path: "str | Path", *, allow_plaintext: bool = False, seal_key: Any = None) -> "TalosSession":
        """Sesión guardada con :meth:`save`. :class:`~talos.session_cookies.SessionFileError` (sin contenido en el
        mensaje) si no se puede leer, descifrar o validar: otro usuario, otro equipo, otra clave de sellado (o
        ninguna), archivo alterado o en claro sin ``allow_plaintext``."""
        from . import webstorage as W
        from .session_cookies import SessionFileError
        raw = W.read_file(path)
        try:
            doc = json.loads(W.unseal(raw, allow_plaintext=allow_plaintext, key=seal_key).decode("utf-8"))
            if not isinstance(doc, dict) or doc.get("version") != 1 or doc.get("kind") != "talos-session":
                raise SessionFileError("versión o estructura no reconocida")
            s = cls([r for r in (doc.get("cookies") or []) if isinstance(r, dict)])
            if isinstance(doc.get("plain"), dict) and doc["plain"]:
                s.update(doc["plain"])
            if doc.get("egress_required"):
                s.talos_egress = (None, True)
            if isinstance(doc.get("netguard_allow"), list):
                from .netguard import NetGuard
                s.talos_netguard = NetGuard([str(h) for h in doc["netguard_allow"]])
            if isinstance(doc.get("storage"), dict):
                s._web = W.WebStorageState.from_doc(doc["storage"])
            return s
        except SessionFileError:
            raise
        except Exception as exc:  # noqa: BLE001 — sin el contenido en el mensaje (es material de sesión)
            raise SessionFileError(f"contenido ilegible ({type(exc).__name__})") from None


# ---- vuelta al navegador -----------------------------------------------------------------------------------
def _clave_nav(r: Mapping) -> tuple:
    return (r.get("name"), str(r.get("domain") or "").lower(), r.get("path") or "/", r.get("partitionKey"))


def _vence_igual(a: Any, b: Any) -> bool:
    def _n(x):
        try:
            x = float(x)
        except (TypeError, ValueError):
            return -1.0
        return -1.0 if x < 0 else round(x)
    return _n(a) == _n(b)


_EXPIRES_MAX = 253402300799.0     # 9999-12-31T23:59:59Z: el tope que acepta ``add_cookies`` (medido en Chromium)


def _para_add_cookies(r: Mapping, actual: Optional[Mapping]) -> dict:
    """Cookie para ``context.add_cookies``. Conserva las marcas de la cookie que REEMPLAZA (``httpOnly``,
    ``secure``, ``sameSite``, ``partitionKey``); el registro solo puede AÑADIR marcas, no quitarlas."""
    nombre = str(r.get("name"))
    dominio = str(r.get("domain") or "")
    out: dict = {"name": nombre, "value": str(r.get("value") or "")}
    if nombre.lower().startswith("__host-"):
        out["url"] = "https://" + dominio.lstrip(".") + "/"     # __Host-: sin Domain, ruta '/', solo https
    else:
        out["domain"] = (actual or {}).get("domain") or dominio
        out["path"] = r.get("path") or "/"
    try:
        exp = float(r.get("expires")) if r.get("expires") is not None else -1.0
    except (TypeError, ValueError):
        exp = -1.0
    if exp >= 0:
        out["expires"] = min(exp, _EXPIRES_MAX)     # Chromium rechaza más allá del año 9999 (un Max-Age absurdo)
    act = actual or {}
    out["httpOnly"] = bool(act.get("httpOnly")) or bool(r.get("httpOnly"))
    out["secure"] = bool(act.get("secure")) or bool(r.get("secure"))
    ss = _samesite(act.get("sameSite")) or _samesite(r.get("sameSite"))
    if ss:
        out["sameSite"] = ss
    pk = act.get("partitionKey", r.get("partitionKey"))
    if pk is not None:
        out["partitionKey"] = pk
        ancestro = r.get("_crHasCrossSiteAncestor", act.get("_crHasCrossSiteAncestor"))
        if ancestro is not None:                    # sin él, Playwright pone True: la partición de un iframe ajeno
            out["_crHasCrossSiteAncestor"] = bool(ancestro)
    return out


def _otra_particion(claves: Iterable[tuple], bk: tuple) -> bool:
    """¿El navegador tiene la cookie ``bk`` (clave de :func:`_clave_nav`) también en OTRA partición?"""
    return any(k[:3] == bk[:3] and k[3] != bk[3] for k in claves)


def vencer_en_contexto(ctx: Any, cookies: Iterable[Mapping]) -> None:
    """Borra del navegador esas cookies (como las devuelve ``ctx.cookies()``) poniendo cada una vencida, con su misma
    clave: nombre, dominio, ruta y partición (CHIPS). Es lo que hace Playwright 1.61 por dentro de
    ``clear_cookies(name=...)``, y Chromium lo aplica de una vez. Nunca con ``clear_cookies``: en Playwright 1.50–1.60
    (y patchright de esas versiones) ``clear_cookies(name=...)`` lee el jar, lo vacía ENTERO y vuelve a poner lo leído.
    En ese hueco se pierde la cookie que el sitio ponga, las peticiones salen sin sesión y otra conexión ve el jar
    vacío, sin la marca de ``Config.account_browser_mark`` (medido en r8)."""
    poner = [_para_add_cookies(dict(c, value="", expires=1), c) for c in cookies]
    if poner:
        ctx.add_cookies(poner)


def _borrar_en_contexto(ctx: Any, r: Mapping, *, exacta: bool = False) -> None:
    """Borra ``r`` del navegador, solo en su partición (:func:`vencer_en_contexto`). ``exacta`` (la hay en otra
    partición) queda por compatibilidad: con la cookie vencida nunca se borra la de otra partición, y sin otra
    partición la suya es la única que hay."""
    vencer_en_contexto(ctx, [r])


def apply_records_to_context(ctx: Any, registros: Iterable[Mapping], *, now: Optional[float] = None) -> dict:
    """Aplica registros a un contexto de navegador: añade o actualiza SOLO los que difieren de lo que el navegador
    ya tiene (valor o vencimiento, por clave ``(name, domain, path, partitionKey)``), conservando las marcas de la
    cookie reemplazada, y BORRA los marcados como borrados (``deleted=True`` o vencimiento pasado). Devuelve
    ``{"added", "updated", "deleted", "unchanged"}``."""
    ahora = time.time() if now is None else now
    actuales: Dict[tuple, Mapping] = {}
    try:
        for c in ctx.cookies() or []:
            actuales[_clave_nav(c)] = c
    except Exception:  # noqa: BLE001 — sin lectura del navegador: se aplica todo lo pedido
        actuales = {}
    resumen = {"added": 0, "updated": 0, "deleted": 0, "unchanged": 0}
    poner: list = []
    for r in registros or []:
        try:
            if not r.get("name"):
                continue
            actual = actuales.get(_clave_nav(r))
            if _es_registro_borrado(r, ahora):
                _borrar_en_contexto(ctx, actual or r, exacta=_otra_particion(actuales, _clave_nav(r)))
                resumen["deleted" if actual is not None else "unchanged"] += 1
                continue
            if actual is not None and actual.get("value") == r.get("value") \
                    and _vence_igual(actual.get("expires"), r.get("expires")):
                resumen["unchanged"] += 1
                continue
            poner.append(_para_add_cookies(r, actual))
            resumen["updated" if actual is not None else "added"] += 1
        except Exception:  # noqa: BLE001 — un registro raro no invalida el resto
            continue
    if poner:
        try:
            ctx.add_cookies(poner)
        except Exception as exc:  # noqa: BLE001
            if len(poner) == 1 or _contexto_cerrado(exc):
                raise
            # Una cookie que el navegador rechaza (ruta o vencimiento inválidos) no puede frenar a las demás ni dejar
            # TODA la entrega pendiente para siempre: se reintenta de a una y se cuentan las rechazadas.
            rechazadas, primera = 0, None
            for una in poner:
                try:
                    ctx.add_cookies([una])
                except Exception as exc2:  # noqa: BLE001
                    if _contexto_cerrado(exc2):
                        raise
                    rechazadas += 1
                    primera = primera or exc2
            if rechazadas == len(poner):
                raise primera
            resumen["rejected"] = rechazadas
    return resumen


def _contexto_cerrado(exc: BaseException) -> bool:
    """¿La excepción dice que el contexto (o el navegador) ya no existe? (no es una cookie inválida)."""
    t, m = type(exc).__name__.lower(), str(exc).lower()
    return "closed" in t or "has been closed" in m or "greenlet" in t
