"""La marca de cuenta en el navegador (``SessionHost(browser_mark=True)`` / ``Config.account_browser_mark``, opt-in).

La marca de :class:`talos.account.SessionHost` vive en el objeto de Python del contexto (``ctx.talos_identity``):
otra conexión al mismo navegador (otro ``TalosBrowser`` con ``cdp_url``) ve ese contexto sin marca. Con la opción, la
cuenta deja además una cookie en un host que nunca resuelve (``.invalid``, RFC 6761), ``Secure``, ``HttpOnly`` y
``SameSite=Strict``, y la lee al comprobar. Medido con Chromium real: la acepta, la ve otra conexión CDP en el
contexto por defecto y no sale en ninguna petición (ni al sitio ni a un proxy).

Talos la deja fuera de todo lo que lee o guarda de cookies (:func:`talos.cookiesession.records_from_context`, y con
él la cuenta, ``Lease.sync``, ``TalosSession.from_context``, el traspaso a HTTP y ``LiveSession``;
``persist_session_cookies`` y ``browser_model="shared"``). Es una cookie de sesión y se va con el navegador.

Cada instancia de la cuenta pone la suya, con su sufijo en el nombre (:func:`nombre`), una por objeto de contexto: quitar
la suya nunca quita la de otro proceso u otra conexión de la misma cuenta. La que pasó con su marca no la quita nunca;
solo la quita quien no pasa (pierde la carrera de entrada contra otra cuenta, o sale a mitad), con la misma cookie
vencida y nunca con ``clear_cookies`` (ver ``SessionHost._marca_navegador``). Una marca
de antes, sin sufijo, cuenta como de su cuenta y nadie la quita. Chromium guarda unas 180 cookies por dominio y
desaloja las más viejas (medido). Este módulo no importa nada de Talos: lo usan los dos lados sin ciclos."""
from __future__ import annotations

from typing import Any, Mapping, Optional

HOST = "talos-cuenta.invalid"          # .invalid: ningún resolvedor lo resuelve (RFC 6761 §6.4)
URL = "https://" + HOST + "/"
PREFIJO = "talos_cuenta_"              # nombre de la cookie: PREFIJO + ficha de la cuenta (+ SEP + sufijo)
SEP = "_"                              # la ficha es hexadecimal: no lleva SEP


def nombre(ficha: str, sufijo: str) -> str:
    """Nombre de la cookie de la marca de ``ficha`` que pone una instancia (``sufijo``, propio de ella)."""
    return PREFIJO + ficha + SEP + sufijo


def ficha_de(nombre_cookie: Any) -> Optional[str]:
    """La ficha de una marca por el nombre de su cookie, con sufijo o sin él (las de antes); ``None`` si el nombre no
    es de una marca."""
    n = str(nombre_cookie or "")
    if not n.startswith(PREFIJO):
        return None
    return n[len(PREFIJO):].split(SEP, 1)[0]


def es_marca(c: Mapping[str, Any]) -> bool:
    """¿El registro ``c`` (de ``ctx.cookies()`` o ``storage_state``) es una marca de cuenta? Cuenta el host: nada de un
    sitio real puede vivir en ``.invalid``."""
    try:
        return str(c.get("domain") or "").lower().lstrip(".") == HOST
    except Exception:  # noqa: BLE001 — un registro raro no es una marca
        return False
