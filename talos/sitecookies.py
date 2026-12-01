"""Cookies propias del sitio (``Config.site_cookies``, opt-in): para que TU sitio reconozca a Talos.

Caso de uso: administras un sitio detrás de Cloudflare o con un captcha (Turnstile, hCaptcha) y quieres que Talos
pase sin resolver nada. El sitio deja entrar a quien trae una cookie que solo tú conoces (una regla del WAF o tu
backend la revisan; guía en ``docs/docker-multicuenta.md``) y Talos la manda en cada petición a ese sitio.

Es una cookie y no una cabecera a propósito: medido con Playwright 1.61, una cabecera puesta con
``route.continue_(headers=...)`` sigue viajando en una redirección a OTRO host (la ruta no ve ese salto), así que se
filtraría a terceros. La cookie la acota el propio navegador por dominio y ruta, también en redirecciones, iframes,
imágenes y XHR, y en HTTP la acota :class:`talos.cookiesession.TalosSession` salto por salto.

Lo que garantiza Talos:

- Se pone en el contexto antes de la primera navegación y se quita al cerrarlo. Es siempre una cookie de sesión
  (sin ``expires``), nunca se escribe en el perfil y tampoco la guardan ``persist_session_cookies``,
  ``browser_model="shared"``, la cuenta (:class:`talos.account.SessionHost`) ni ``TalosSession.save``: al reabrir el
  perfil sin la opción, no está. El contexto lleva sus claves en ``ctx.talos_site_cookies``.
- Las vías HTTP sin navegador (fast-path, JSON embebido, transporte aprendido y ``read``) la mandan solo al host al
  que aplica, salto por salto.
- El valor no sale en el ``repr`` de ``Config`` ni en los mensajes de error.

Lo que no cubre: ``map_site`` (descubre URLs sin ``Config``), la evidencia WARC con ``evidence_warc_secrets=True``
y la traza de Playwright (``Config.trace``), que guardan las cabeceras tal como viajaron.
"""
from __future__ import annotations

import ipaddress
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlsplit

# Lo que se acepta en cada cookie: la forma de ``BrowserContext.add_cookies`` sin ``expires`` (nunca se persiste).
_CLAVES = frozenset({"name", "value", "url", "domain", "path", "httpOnly", "secure", "sameSite"})
_SAME_SITE = ("Strict", "Lax", "None")
_NO_EN_NOMBRE = frozenset('()<>@,;:\\"/[]?={} \t')       # separadores de RFC 6265 (token)


def _control(s: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in s)


def _host_ascii(host: str, donde: str) -> str:
    punto, nombre = ("." if host.startswith(".") else ""), host.lstrip(".")
    if ":" in nombre or "[" in nombre:
        raise ValueError(f"{donde}: un host IPv6 no está admitido (es {host!r})")
    try:
        return punto + (nombre.encode("idna").decode("ascii") if not nombre.isascii() else nombre)
    except UnicodeError:
        raise ValueError(f"{donde}: el dominio {host!r} no es válido") from None


def normalize(cookies: Any) -> list[dict]:
    """Valida ``Config.site_cookies`` y devuelve cada cookie en la forma ``{name, value, domain, path, httpOnly,
    secure, sameSite}`` (la que aceptan ``add_cookies`` y :func:`talos.cookiesession.cookie_from_record`).

    ``url`` es un atajo: toma su host como dominio (cookie de HOST, sin subdominios), ruta ``/`` y ``secure`` si es
    https. ``domain`` con punto delante (``".mi-sitio.com"``) aplica también a los subdominios (no se admite un sufijo
    público ni una sola etiqueta: ``".com"`` iría a todos los sitios .com); sin punto, solo a ese host. Por defecto ``httpOnly=True``, ``sameSite="Lax"``, ``path="/"`` y, con ``domain``, ``secure=True``.

    Lanza ``ValueError`` si algo está mal formado; el mensaje nunca incluye el valor."""
    if cookies is None:
        return []
    if isinstance(cookies, (str, bytes, Mapping)) or not isinstance(cookies, (list, tuple)):
        raise ValueError("site_cookies: se esperaba una lista de cookies (dict con name, value y url o domain)")
    out: list[dict] = []
    vistas: set = set()
    for i, c in enumerate(cookies):
        donde = f"site_cookies[{i}]"
        if not isinstance(c, Mapping):
            raise ValueError(f"{donde}: se esperaba un dict con name, value y url o domain")
        sobran = sorted(str(k) for k in c if k not in _CLAVES)
        if sobran:
            extra = (" (es siempre una cookie de sesión: no se guarda en el perfil)"
                     if "expires" in sobran else "")
            raise ValueError(f"{donde}: claves no admitidas {sobran}{extra}; se admiten {sorted(_CLAVES)}")
        nombre = c.get("name")
        if not isinstance(nombre, str) or not nombre or _control(nombre) or set(nombre) & _NO_EN_NOMBRE:
            raise ValueError(f"{donde}: name debe ser un texto no vacío sin espacios ni separadores (es {nombre!r})")
        donde = f"site_cookies[{i}] ({nombre})"
        valor = c.get("value")
        if not isinstance(valor, str) or not valor or _control(valor) or ";" in valor or valor != valor.strip():
            raise ValueError(f"{donde}: value debe ser un texto no vacío, sin ';', sin espacios en los bordes y sin "
                             "caracteres de control")
        url, dom = c.get("url"), c.get("domain")
        if (url is None) == (dom is None):
            raise ValueError(f"{donde}: se necesita url o domain, uno de los dos")
        if url is not None:
            partes = urlsplit(url) if isinstance(url, str) else None
            if partes is None or partes.scheme not in ("http", "https") or not partes.hostname:
                raise ValueError(f"{donde}: url debe ser http:// o https:// con host (es {url!r})")
            dominio = _host_ascii(partes.hostname, donde).lower()
            secure_def = partes.scheme == "https"
        else:
            if not isinstance(dom, str) or not dom.strip(" .") or _control(dom) or any(
                    ch in dom for ch in "/:@ \t"):
                raise ValueError(f"{donde}: domain debe ser un nombre de host como 'mi-sitio.com' o '.mi-sitio.com', "
                                 f"sin esquema, puerto ni ruta (es {dom!r})")
            dominio = _host_ascii(dom.strip(), donde).lower()
            secure_def = True
            if dominio.startswith("."):
                from .psl import is_public_suffix
                d = dominio.lstrip(".")
                if not _loopback(d) and is_public_suffix(d):
                    # «.com», «.co.uk» o una sola etiqueta («.web»): la cookie iría a TODOS los sitios bajo él, no
                    # a «ese host» (el mismo criterio que TalosSession usa con un Domain= de la red).
                    raise ValueError(f"{donde}: domain {dominio!r} es un sufijo público o de una sola etiqueta y la "
                                     f"cookie iría a todos los sitios bajo él; use el host de su sitio "
                                     f"('mi-sitio.com' o '.mi-sitio.com')")
        path = c.get("path", "/")
        if not isinstance(path, str) or not path.startswith("/") or _control(path) or ";" in path:
            raise ValueError(f"{donde}: path debe empezar con '/' (es {path!r})")
        secure = c.get("secure", secure_def)
        http_only = c.get("httpOnly", True)
        for k, v in (("secure", secure), ("httpOnly", http_only)):
            if not isinstance(v, bool):
                raise ValueError(f"{donde}: {k} debe ser True o False (es {v!r})")
        same = c.get("sameSite", "Lax")
        if same not in _SAME_SITE:
            raise ValueError(f"{donde}: sameSite debe ser uno de {_SAME_SITE} (es {same!r})")
        if same == "None" and not secure:
            raise ValueError(f"{donde}: sameSite='None' exige secure=True (Chromium la descarta si no)")
        clave = (nombre, dominio, path)
        if clave in vistas:
            raise ValueError(f"{donde}: repetida (mismo name, dominio y path)")
        vistas.add(clave)
        out.append({"name": nombre, "value": valor, "domain": dominio, "path": path, "httpOnly": http_only,
                    "secure": secure, "sameSite": same})
    return out


def _loopback(host: str) -> bool:
    h = host.lstrip(".")
    if h == "localhost" or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def problems(cookies: Any) -> list[str]:
    """Avisos de :class:`talos.config.ConfigWarning` (no errores): una cookie que viajaría en claro fuera de loopback."""
    try:
        normales = normalize(cookies)
    except ValueError:
        return []                                         # el error ya lo levantó Config.__post_init__
    return [f"site_cookies: {c['name']} para {c['domain']} va sin secure: viaja en claro por http y la puede leer "
            "cualquiera en el camino; use https" for c in normales if not c["secure"] and not _loopback(c["domain"])]


def keys(cookies: Iterable[Mapping]) -> frozenset:
    """``(name, domain, path)`` de cada cookie normalizada: lo que ``ctx.cookies()`` informa de ellas en Chromium."""
    return frozenset((c["name"], c["domain"], c["path"]) for c in cookies)


def _mismo_sitio(a: str, b: str) -> bool:
    """¿Los dominios ``a`` y ``b`` (sin el punto delante) son el mismo host o uno es subdominio del otro?"""
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def is_site_cookie(c: Mapping, claves: frozenset) -> bool:
    """¿El registro ``c`` de ``ctx.cookies()`` es una de las cookies del sitio? (para no guardarla en el perfil).

    Cuenta el nombre y el sitio, no la clave exacta: si el sitio la renueva con otro ``Path`` o con ``Domain=`` (que
    la vuelve cookie de dominio, ``.mi-sitio.com``), sigue siendo la del sitio y tampoco se guarda."""
    if not claves:
        return False
    nombre, dominio = c.get("name"), str(c.get("domain") or "").lower().lstrip(".")
    return any(nombre == n and _mismo_sitio(dominio, d.lstrip(".")) for n, d, _p in claves)


def configured(cfg: Any) -> list[dict]:
    """``Config.site_cookies`` de ``cfg`` normalizadas; ``[]`` si está apagado o ``cfg`` no es una ``Config`` (un doble
    de pruebas sin el campo)."""
    v = getattr(cfg, "site_cookies", None)
    return normalize(v) if isinstance(v, (list, tuple)) and v else []


def records(cfg: Any) -> Optional[list[dict]]:
    """Las cookies del sitio de ``cfg`` para ``make_fetcher(cookies=...)``, o ``None`` si no hay (así la llamada queda
    idéntica a la de siempre)."""
    return configured(cfg) or None


def install(ctx: Any, cfg: Any) -> frozenset:
    """Pone las cookies del sitio de ``cfg`` en ``ctx`` (antes de la primera navegación). Devuelve sus claves
    (vacías si la opción está apagada: no se toca el contexto)."""
    normales = configured(cfg)
    if not normales:
        return frozenset()
    ctx.add_cookies([dict(c) for c in normales])
    return keys(normales)


_PARA_ADD = ("name", "value", "domain", "path", "expires", "httpOnly", "secure", "sameSite", "partitionKey")


def previous(ctx: Any, claves: frozenset) -> list[dict]:
    """Las cookies que ``ctx`` ya tenía con esas claves (un contexto ajeno, ``cdp_default_context``), para devolverlas
    tal cual al soltarlo."""
    if not claves:
        return []
    return [{k: c[k] for k in _PARA_ADD if k in c} for c in ctx.cookies() if is_site_cookie(c, claves)]


def remove(ctx: Any, claves: frozenset) -> None:
    """Quita del contexto las cookies del sitio (``claves`` de :func:`install`), también si el sitio las renovó (con
    la misma clave o con otra ruta o dominio: :func:`is_site_cookie`). Cada una se pone vencida, con su misma clave
    (:func:`talos.cookiesession.vencer_en_contexto`), y nunca con ``clear_cookies``: en Playwright 1.50–1.60 vacía el
    jar entero un momento."""
    if not claves:
        return
    from .cookiesession import vencer_en_contexto
    vencer_en_contexto(ctx, [c for c in ctx.cookies() or [] if is_site_cookie(c, claves)])
