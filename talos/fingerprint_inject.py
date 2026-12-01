"""Inyección de COHERENCIA por JS: hace que las señales del runtime casen con el UA del fingerprint.

``talos.fingerprint`` genera identidades coherentes y las aplica con opciones NATIVAS de Playwright (user_agent,
locale, timezone, viewport…) — la capa que NO delata. Pero quedan señales que Playwright no fija y que un
detector cruza contra el UA: ``navigator.platform``, ``navigator.hardwareConcurrency``, ``navigator.deviceMemory``,
``navigator.languages`` y, sobre todo, el **GPU real** (``WebGLRenderingContext.getParameter`` tras la extensión
``WEBGL_debug_renderer_info``). Un UA de Windows con ``platform="MacIntel"`` o una GPU de Mac es justo la
INCOHERENCIA que buscan. Este módulo construye el ``add_init_script`` que sincroniza esas señales con el
fingerprint.

El override en sí es un arma de doble filo: mal hecho, es un delator MÁS fuerte que el campo que arregla (un
detector no compara el valor, compara si la FUNCIÓN que lo entrega fue tocada — la interroga con
``fn.toString()``). Por eso este script:

- **Redefine en el PROTOTIPO** que posee la propiedad (``Navigator.prototype``), no en la instancia
  ``navigator`` — así la propiedad no aparece como *own-property* delatora — preservando ``enumerable`` /
  ``configurable`` del descriptor nativo y el ``.name`` del getter (``"get platform"``).
- **Spoofea ``Function.prototype.toString`` (POR REALM)**: las funciones tocadas devuelven su firma nativa
  fingida (``"function getParameter() { [native code] }"``); todo lo demás delega al ``toString`` original.
  LÍMITE conocido y NO cerrado: el registro es por-realm (un ``WeakMap`` local). Un ``Function.prototype.toString``
  tomado de OTRO realm (p.ej. ``iframe.contentWindow.Function.prototype.toString`` de un iframe same-origin) y
  aplicado a un getter/``getParameter`` parcheado de ESTE realm NO consulta ese registro → devuelve el cuerpo JS
  real de la función (delator). Los realms no comparten objetos, así que un ``add_init_script`` no puede
  compartir el registro entre ellos; se DOCUMENTA en vez de prometer cobertura total de ``fn.toString()``.
- Es **idempotente** (un guard por realm): re-parchear anidaría el spoof y sería un delator.
- **No inventa**: si una propiedad no existe en este navegador, se abstiene (fabricarla sería otra
  incoherencia); si WebGL no existe, no rompe nada. Es best-effort: jamás tumba la página.

Es JS-como-string. La integración (opt-in) la hace ``browser.py``: ``ctx.add_init_script(build_init_script(fp))``.
"""
from __future__ import annotations

import json
import secrets

from .fingerprint import Fingerprint

# Enums de ``gl.getParameter`` para el GPU REAL (viven tras la extensión WEBGL_debug_renderer_info):
UNMASKED_VENDOR_WEBGL = 37445    # 0x9245 — vendor real (p.ej. "Google Inc. (NVIDIA)")
UNMASKED_RENDERER_WEBGL = 37446  # 0x9246 — renderer real (la tarjeta concreta: "ANGLE (NVIDIA, ...)")

# La idempotencia dentro de un mismo realm YA NO usa una own-property NOMBRADA en el global: un nombre-string
# ('__talosFpInjected' y similares) aparecía en Object.getOwnPropertyNames(window) / Reflect.ownKeys(window) y era
# un delator directo (la misma técnica con que se cazan __nightmare/_phantom). Ahora el guard es una clave Symbol
# registrada (``Symbol.for('')``, ver _JS_BODY): estable entre ejecuciones del realm PERO invisible a
# getOwnPropertyNames y sin nombre escaneable. No hay constante Python que interpolar (la clave se deriva en JS).


# Apertura estática del IIFE + resolución del global. El header de constantes (dependiente del fingerprint) y el
# cuerpo estático se concatenan después. Se separa así para no plantillar el cuerpo (que va lleno de llaves).
_JS_OPEN = (
    "(() => {\n"
    "  'use strict';\n"
    "  const g = (typeof globalThis !== 'undefined') ? globalThis : window;\n"
)

# Cuerpo estático: usa las constantes que el header (PLATFORM, UA_PLATFORM, WEBGL_VENDOR, …) declara arriba.
_JS_BODY = r"""
  // --- Guard idempotente ---------------------------------------------------------------------------------
  // add_init_script corre 1 vez por realm NUEVO; este guard cubre la doble inyección en el MISMO realm.
  // Re-parchear sería un delator: al recapturar "el original" tomaríamos una toString YA falsa (spoof anidado).
  // CLAVE NO-STRING y NO ADIVINABLE: un Symbol registrado (Symbol.for) es ESTABLE entre ejecuciones del mismo realm
  // (idempotencia cross-ejecución) pero NO aparece en Object.getOwnPropertyNames(window) ni como string en
  // Reflect.ownKeys. La clave del registro es un token ALEATORIO por-corrida (GUARD_KEY, 128 bits inyectado desde
  // Python), NO una cadena fija/pública: una clave conocida (p.ej. la vacía) dejaba detectar a Talos con una sola
  // línea que reconstruye el mismo símbolo y lee el flag. El registro global NO es enumerable desde JS, así que
  // sin conocer el token aleatorio el guard es INDETECTABLE (deja solo un símbolo anónimo en
  // getOwnPropertySymbols, sin nombre delator).
  const GUARD = Symbol.for(GUARD_KEY);
  if (g[GUARD]) return;
  try {
    Object.defineProperty(g, GUARD, {value: true, enumerable: false, configurable: false, writable: false});
  } catch (e) { try { g[GUARD] = true; } catch (e2) {} }

  // --- Spoof de Function.prototype.toString --------------------------------------------------------------
  // El detector no mira el VALOR: interroga la función que lo entrega con fn.toString() (una función parcheada
  // delata su cuerpo JS). Registro fn -> firma nativa fingida + UN solo parche de toString que lo consulta;
  // el resto delega al toString original (capturado ANTES de parchear — de ahí que el guard sea vital).
  const nativeToString = Function.prototype.toString;
  const registry = new WeakMap();
  function markNative(fn, label) {
    try { registry.set(fn, 'function ' + label + '() { [native code] }'); } catch (e) {}
    return fn;
  }
  const patchedToString = function toString() {
    if (registry.has(this)) return registry.get(this);
    if (this === patchedToString) return 'function toString() { [native code] }';
    return nativeToString.call(this);
  };
  try { Function.prototype.toString = patchedToString; } catch (e) { /* sin spoof: menos sigiloso, funciona */ }

  // --- Override de getters de navigator en el PROTOTIPO que los posee ------------------------------------
  // Redefinir en Navigator.prototype (no en la instancia) evita que la propiedad se vea como own-property de
  // `navigator` (nativamente vive en el prototipo). Se preservan enumerable/configurable del descriptor nativo,
  // se fija .name del getter ("get <prop>") y se marca nativo su toString.
  function overrideGetter(obj, prop, value) {
    try {
      let target = obj;
      while (target && !Object.getOwnPropertyDescriptor(target, prop)) {
        target = Object.getPrototypeOf(target);
      }
      if (!target) return;   // no existe aquí: NO se inventa (fabricarla sería a su vez una incoherencia)
      const desc = Object.getOwnPropertyDescriptor(target, prop);
      const getter = function () { return value; };
      try { Object.defineProperty(getter, 'name', {value: 'get ' + prop, configurable: true}); } catch (e) {}
      markNative(getter, 'get ' + prop);
      Object.defineProperty(target, prop, {
        get: getter,
        set: desc.set,                    // preserva el setter nativo si lo hubiera (normalmente undefined)
        enumerable: desc.enumerable,      // "como el nativo"
        configurable: desc.configurable,  // idem
      });
    } catch (e) { /* best-effort por-propiedad: una que falle no bloquea a las demás */ }
  }

  // navigator.languages nativa es un array congelado; se devuelve SIEMPRE la misma referencia congelada.
  const FROZEN_LANGUAGES = Object.freeze(LANGUAGES.slice());
  overrideGetter(navigator, 'platform', PLATFORM);
  overrideGetter(navigator, 'hardwareConcurrency', HARDWARE_CONCURRENCY);
  overrideGetter(navigator, 'deviceMemory', DEVICE_MEMORY);
  overrideGetter(navigator, 'languages', FROZEN_LANGUAGES);

  // --- navigator.userAgentData (Client Hints): platform coherente con el UA -----------------------------
  // Playwright fija user_agent pero NO reescribe userAgentData (deriva los Client Hints del SO REAL del host).
  // Con un perfil mac/linux corriendo en Windows, userAgentData.platform seguiría diciendo 'Windows' mientras el
  // UA y navigator.platform dicen Mac/Linux — justo la incoherencia UA↔plataforma que este módulo cierra. Se
  // sincroniza la señal de PLATAFORMA (la más consultada, también la de baja entropía siempre disponible).
  // platformVersion/architecture (alta entropía) se DEJAN como están: sin datos del perfil no se fabrican
  // (correcto-o-se-abstiene). Best-effort: si userAgentData no existe (Firefox/Safari), no se inventa ni rompe.
  try {
    const uaData = navigator.userAgentData;
    if (uaData) {
      overrideGetter(uaData, 'platform', UA_PLATFORM);      // .platform vive en NavigatorUAData.prototype
      const origGHEV = uaData.getHighEntropyValues;
      if (typeof origGHEV === 'function') {
        const patchedGHEV = function getHighEntropyValues(hints) {
          // getHighEntropyValues es ASÍNCRONA (Promise): reescribimos .platform en el objeto resuelto para que
          // case con el UA. No tocamos las demás claves (no inventamos versión/arquitectura).
          return origGHEV.call(this, hints).then(function (values) {
            try {
              if (values && typeof values === 'object' && 'platform' in values) values.platform = UA_PLATFORM;
            } catch (e) {}
            return values;
          });
        };
        markNative(patchedGHEV, 'getHighEntropyValues');
        const uaProto = Object.getPrototypeOf(uaData) || uaData;
        try {
          Object.defineProperty(uaProto, 'getHighEntropyValues',
            {value: patchedGHEV, writable: true, enumerable: false, configurable: true});
        } catch (e) { try { uaData.getHighEntropyValues = patchedGHEV; } catch (e2) {} }
      }
    }
  } catch (e) { /* best-effort: userAgentData ausente o no configurable → sin sincronizar (no rompe) */ }

  // --- WebGL: getParameter devuelve el vendor/renderer del fingerprint ----------------------------------
  // Se parchea en ambos prototipos (WebGL1 y WebGL2). SOLO 37445/37446 se sustituyen; cualquier otro parámetro
  // delega al original (no se toca nada más → el resto del fingerprint WebGL sigue siendo el real del equipo).
  function patchGetParameter(proto) {
    try {
      if (!proto || typeof proto.getParameter !== 'function') return;   // no romper si WebGL no existe
      const original = proto.getParameter;
      const patched = function getParameter(parameter) {
        // Delegar SIEMPRE primero al original: los enums 37445/37446 sólo son válidos tras habilitar la extensión
        // WEBGL_debug_renderer_info en ESTE contexto; sin ella Chrome retorna null (INVALID_ENUM). Respetamos ese
        // null (devolver un string donde el navegador real da null es una incoherencia que ningún Chrome produce);
        // el spoof sólo sustituye cuando el original entrega un valor no-null (extensión activa en este contexto).
        const orig = original.apply(this, arguments);
        if (parameter === UNMASKED_VENDOR_WEBGL) return orig === null ? null : WEBGL_VENDOR;
        if (parameter === UNMASKED_RENDERER_WEBGL) return orig === null ? null : WEBGL_RENDERER;
        return orig;
      };
      markNative(patched, 'getParameter');
      // Asignación directa: preserva {writable:true, enumerable:false, configurable:true} del método nativo.
      proto.getParameter = patched;
    } catch (e) { /* best-effort */ }
  }
  try { if (typeof WebGLRenderingContext !== 'undefined') patchGetParameter(WebGLRenderingContext.prototype); } catch (e) {}
  try { if (typeof WebGL2RenderingContext !== 'undefined') patchGetParameter(WebGL2RenderingContext.prototype); } catch (e) {}
})();
"""


def build_init_script(fp: Fingerprint) -> str:
    """Devuelve el JS (para ``page.add_init_script`` / ``context.add_init_script``) que sincroniza las señales
    del runtime con ``fp``: ``navigator.{platform,hardwareConcurrency,deviceMemory,languages}`` y el GPU vía
    ``WebGL(2)RenderingContext.getParameter`` (37445/37446). Con spoof de ``toString``, guard idempotente y
    degradación limpia (no inventa señales ausentes ni rompe si WebGL no existe). Ver el docstring del módulo.

    Los valores se interpolan con ``json.dumps`` (escapado seguro) — el fingerprint jamás se concatena crudo."""
    # Header de constantes: única parte dependiente del fingerprint. json.dumps escapa comillas/unicode → el
    # valor entra como literal JS válido y no puede romper el script (ni inyectar) por más raro que sea.
    header = "\n".join((
        "  const PLATFORM = %s;" % json.dumps(fp.platform),
        "  const UA_PLATFORM = %s;" % json.dumps(fp.ua_platform),
        "  const HARDWARE_CONCURRENCY = %s;" % json.dumps(int(fp.hardware_concurrency)),
        "  const DEVICE_MEMORY = %s;" % json.dumps(int(fp.device_memory)),
        "  const LANGUAGES = %s;" % json.dumps(list(fp.languages)),
        "  const WEBGL_VENDOR = %s;" % json.dumps(fp.webgl_vendor),
        "  const WEBGL_RENDERER = %s;" % json.dumps(fp.webgl_renderer),
        "  const UNMASKED_VENDOR_WEBGL = %d;" % UNMASKED_VENDOR_WEBGL,
        "  const UNMASKED_RENDERER_WEBGL = %d;" % UNMASKED_RENDERER_WEBGL,
        # Clave del guard idempotente: token aleatorio de 128 bits por-corrida (NO una constante fija/pública) →
        # el registro global de símbolos no es enumerable, así que sin este token nadie puede sondear el guard.
        "  const GUARD_KEY = %s;" % json.dumps(secrets.token_hex(16)),
    ))
    return _JS_OPEN + header + "\n" + _JS_BODY
