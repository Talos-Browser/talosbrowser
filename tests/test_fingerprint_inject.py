"""Inyección de coherencia por JS (sigilo F7): el ``add_init_script`` que sincroniza las señales del runtime
con el fingerprint. Es JS-como-string → se testea su CONTENIDO (no se ejecuta: sin red ni navegador)."""
import json
from dataclasses import replace

import pytest

from talos import fingerprint as F
from talos import fingerprint_inject as FI


# ---- valores EXACTOS del fingerprint dentro del JS --------------------------------------------------------
def test_contiene_los_valores_exactos_del_fp():
    fp = F.generate("acme", locale="es-CO", profile_key="win10-chrome")
    js = FI.build_init_script(fp)
    # crudos (los strings del fp son ASCII → json.dumps solo los encomilla, aparecen verbatim)
    assert fp.platform in js
    assert fp.webgl_vendor in js
    assert fp.webgl_renderer in js
    for lang in fp.languages:
        assert lang in js
    # y como literales JS EXACTOS (no basta que el substring exista por casualidad)
    assert json.dumps(fp.platform) in js
    assert json.dumps(fp.webgl_vendor) in js
    assert json.dumps(fp.webgl_renderer) in js
    assert json.dumps(list(fp.languages)) in js
    assert ("const HARDWARE_CONCURRENCY = %d;" % fp.hardware_concurrency) in js
    assert ("const DEVICE_MEMORY = %d;" % fp.device_memory) in js


# ---- WebGL: parche de getParameter en 37445/37446 --------------------------------------------------------
def test_parchea_37445_y_37446():
    js = FI.build_init_script(F.generate("x"))
    assert "37445" in js and "37446" in js                       # los enums UNMASKED_VENDOR/RENDERER_WEBGL
    assert FI.UNMASKED_VENDOR_WEBGL == 37445 and FI.UNMASKED_RENDERER_WEBGL == 37446
    assert "getParameter" in js
    assert "UNMASKED_VENDOR_WEBGL" in js and "UNMASKED_RENDERER_WEBGL" in js


def test_parchea_ambos_contextos_webgl():
    js = FI.build_init_script(F.generate("x"))
    assert "WebGLRenderingContext.prototype" in js               # WebGL1
    assert "WebGL2RenderingContext.prototype" in js              # WebGL2
    # delega el resto de parámetros al original (no toca nada más que el GPU)
    assert "original.apply(this, arguments)" in js


def test_getparameter_respeta_el_null_nativo():
    # Hallazgo media: sin la extensión WEBGL_debug_renderer_info activa, Chrome devuelve null para 37445/37446.
    # El parche debe delegar PRIMERO al original y sólo sustituir cuando NO es null (extensión activa).
    js = FI.build_init_script(F.generate("x"))
    assert "const orig = original.apply(this, arguments);" in js  # delega antes de decidir
    assert "orig === null ? null : WEBGL_VENDOR" in js            # null nativo → null (no un string inventado)
    assert "orig === null ? null : WEBGL_RENDERER" in js


def test_no_rompe_si_no_hay_webgl():
    # el parche se aplica bajo typeof-guards → si WebGL no existe, no se llama a nada indefinido
    js = FI.build_init_script(F.generate("x"))
    assert "typeof WebGLRenderingContext !== 'undefined'" in js
    assert "typeof WebGL2RenderingContext !== 'undefined'" in js
    assert "typeof proto.getParameter !== 'function'" in js      # ni siquiera si el prototipo viniera pelado


# ---- overrides de navigator ------------------------------------------------------------------------------
def test_override_de_los_cuatro_signals_de_navigator():
    js = FI.build_init_script(F.generate("x"))
    assert "Object.defineProperty" in js
    for prop in ("'platform'", "'hardwareConcurrency'", "'deviceMemory'", "'languages'"):
        assert prop in js
    # se redefine en el PROTOTIPO que la posee (no en la instancia) y se preserva el descriptor nativo
    assert "Object.getPrototypeOf" in js
    assert "enumerable: desc.enumerable" in js and "configurable: desc.configurable" in js


def test_sincroniza_useragentdata_platform():
    # Hallazgo media: con perfil mac/linux, navigator.userAgentData.platform seguiría diciendo el SO real del host
    # (Playwright no lo reescribe). El script debe sincronizar .platform y envolver getHighEntropyValues.
    fp = F.generate("z", profile_key="mac-chrome")
    js = FI.build_init_script(fp)
    assert "const UA_PLATFORM = %s;" % json.dumps(fp.ua_platform) in js   # el UA-CH platform del perfil (macOS)
    assert "navigator.userAgentData" in js
    assert "overrideGetter(uaData, 'platform', UA_PLATFORM)" in js        # .platform sincronizado
    assert "getHighEntropyValues" in js                                  # y la vía de alta entropía envuelta
    assert "values.platform = UA_PLATFORM" in js


def test_useragentdata_es_best_effort_si_no_existe():
    # best-effort: si navigator.userAgentData no existe (Firefox/Safari) no se inventa ni rompe.
    js = FI.build_init_script(F.generate("x"))
    assert "if (uaData) {" in js                                         # sólo actúa si existe


# ---- ANTI-DETECCIÓN: spoof de toString -------------------------------------------------------------------
def test_incluye_spoof_de_tostring_native_code():
    js = FI.build_init_script(F.generate("x"))
    assert "native code" in js                                   # las funciones tocadas fingen "[native code]"
    assert "[native code]" in js
    assert "Function.prototype.toString = patchedToString" in js  # el parche real está presente
    assert "registry.has(this)" in js                            # y consulta el registro de funciones tocadas


# ---- ANTI-DETECCIÓN: idempotencia (guard) ----------------------------------------------------------------
def test_es_idempotente_con_guard():
    js = FI.build_init_script(F.generate("x"))
    # El guard es una clave Symbol registrada con un token ALEATORIO por-corrida (no una own-property NOMBRADA ni
    # la cadena vacía pública): estable dentro del realm pero SIN nombre-string escaneable y NO adivinable.
    assert "const GUARD = Symbol.for(GUARD_KEY);" in js
    assert "if (g[GUARD]) return;" in js                         # sale temprano si ya se inyectó en el realm
    assert js.count("const GUARD =") == 1                        # el guard se declara UNA sola vez
    assert "Symbol.for('')" not in js                            # la clave fija/pública, sondeable, YA no existe


def test_guard_key_es_aleatorio_y_no_publico():
    # REGRESIÓN (hallazgo stealth-tell): la clave del registro global NO puede ser fija/adivinable ('' era
    # sondeable con `window[Symbol.for('')]`). Debe ser un token aleatorio distinto en cada build.
    import re
    js1 = FI.build_init_script(F.generate("x"))
    js2 = FI.build_init_script(F.generate("x"))
    k1 = re.search(r'const GUARD_KEY = "([0-9a-f]+)";', js1)
    k2 = re.search(r'const GUARD_KEY = "([0-9a-f]+)";', js2)
    assert k1 and k2 and len(k1.group(1)) >= 32                  # >=128 bits en hex
    assert k1.group(1) != k2.group(1)                            # aleatorio por-corrida


def test_guard_no_deja_nombre_string_delator_en_el_global():
    # REGRESIÓN (hallazgo alta): ningún nombre-string tipo '__talos…/inject' debe quedar como clave del global.
    js = FI.build_init_script(F.generate("x"))
    assert "__talosFpInjected" not in js                         # el nombre viejo, escaneable, YA no existe
    assert "GUARD_FLAG" not in js                                # ni la constante-string que lo definía
    assert not hasattr(FI, "_GUARD_FLAG")                        # ni se expone como constante del módulo


# ---- robustez de generación ------------------------------------------------------------------------------
def test_no_lanza_para_muchos_fingerprints():
    for i in range(40):
        for loc in ("en-US", "es-CO", "pt-BR"):
            js = FI.build_init_script(F.generate(f"id-{i}", locale=loc))
            assert isinstance(js, str) and js.strip().startswith("(() =>")
            assert js.strip().endswith("})();")


def test_todos_los_perfiles_generan_script():
    for prof in F.DEVICE_PROFILES:
        fp = F.generate("z", profile_key=prof.key)
        js = FI.build_init_script(fp)
        assert fp.webgl_vendor in js and fp.webgl_renderer in js


# ---- seguridad: interpolación escapada (nunca se concatena el fp crudo) -----------------------------------
def test_valores_se_interpolan_escapados():
    fp = F.generate("x")
    # valor hostil: comillas + salto de línea (rompería un literal JS si se concatenara crudo)
    danger = 'ANGLE ("evil"\n vendor)'
    js = FI.build_init_script(replace(fp, webgl_vendor=danger))
    assert json.dumps(danger) in js                             # entra como literal JS válido (escapado)
    assert danger not in js                                     # el crudo (comilla/newline sin escapar) NO aparece


def test_numericos_van_como_numero_no_string():
    fp = replace(F.generate("x"), hardware_concurrency=12, device_memory=8)
    js = FI.build_init_script(fp)
    assert "const HARDWARE_CONCURRENCY = 12;" in js             # sin comillas → número JS
    assert "const DEVICE_MEMORY = 8;" in js
