# Opciones de Talos: qué se enciende, qué se apaga y para qué

Este documento reúne todo lo que se puede encender, apagar o ajustar en Talos. Para cada opción dice qué hace, para
qué sirve, qué valores admite, cuál trae por defecto y cómo se cambia, con un ejemplo. Está ordenado por tarea, no
alfabéticamente.

Se configura en cuatro lugares:

1. **`Config`**, un objeto que se le pasa a `Talos` (105 campos). Casi todo está aquí.
2. **Variables de entorno `TALOS_*`**, para lo que conviene fijar fuera del código: claves, el driver, el modelo de
   la CLI.
3. **La CLI** (`talos <subcomando> --opción`).
4. **Opciones de cada llamada** (`run_recipe(...)`, `read(...)`, `explore(...)`) y **de los modelos**
   (`OpenAICompatModel`, `AnthropicModel`).

`tests/test_opciones_doc.py` comprueba cuatro cosas: que cada campo de `Config`, cada variable de entorno y cada
subcomando de la CLI esté aquí; que el valor por defecto escrito coincida con el del código; que la tabla «Encendido por
defecto» nombre todo lo que viene encendido; y que cada ejemplo `Config(...)` de este archivo construya sin avisos.

## Índice

- [Cómo se cambia una opción](#cómo-se-cambia-una-opción)
- [Encendido por defecto](#encendido-por-defecto)
- [Combinaciones que conviene conocer](#combinaciones-que-conviene-conocer)
- `Config`:
  [1. Navegador](#1-navegador) ·
  [2. Muchas cuentas a la vez y memoria](#2-muchas-cuentas-a-la-vez-y-memoria) ·
  [3. Perfiles, cuentas y sesión](#3-perfiles-cuentas-y-sesión) ·
  [4. Secretos y cifrado en reposo](#4-secretos-y-cifrado-en-reposo) ·
  [5. Red, proxy y redes internas](#5-red-proxy-y-redes-internas) ·
  [6. Velocidad: sin navegador cuando se puede](#6-velocidad-sin-navegador-cuando-se-puede) ·
  [7. Caché y disco del perfil](#7-caché-y-disco-del-perfil) ·
  [8. Autorreparación de recetas](#8-autorreparación-de-recetas) ·
  [9. Extracción con LLM y lectura](#9-extracción-con-llm-y-lectura) ·
  [10. El agente que arma recetas](#10-el-agente-que-arma-recetas) ·
  [11. Relevo humano](#11-relevo-humano) ·
  [12. Evidencia y trazabilidad](#12-evidencia-y-trazabilidad) ·
  [13. Sigilo](#13-sigilo) ·
  [14. La propia `Config`](#14-la-propia-config)
- [Modelos (LLM)](#modelos-llm)
- [Opciones de cada llamada](#opciones-de-cada-llamada)
- [Variables de entorno](#variables-de-entorno)
- [CLI](#cli)

## Cómo se cambia una opción

```python
from talos import Config, Talos
from talos.config import Headless

t = Talos(config=Config(
    locale="es-CO", timezone="America/Bogota",     # idioma y zona del navegador
    heal_frame=False,                              # apaga algo que viene encendido
    block_resources=("image", "media", "font"),    # enciende algo que viene apagado
    headless=Headless.NEW,                         # sin ventana
))
```

- Lo que no se pasa queda con su valor por defecto.
- Un nombre mal escrito falla y sugiere el correcto: `Config(heal_frme=False)` da
  `TypeError: Config no tiene el campo 'heal_frme'. ¿Quiso decir 'heal_frame'?`.
- Un valor sin sentido (`min_delay_ms=-1`, `proxy=5`, `min_delay_ms` mayor que `max_delay_ms`) construye igual y avisa
  con `ConfigWarning`. Con `Config(strict_config=True)` es un `ValueError` que los lista todos.
- Un valor fuera de su lista (`learned_state="otro"`, `human_handoff="x"`) es siempre `ValueError`.

**Presets.** Encienden en una línea un grupo de opciones que van juntas, y se combinan con cualquier otra:

```python
Config.fast()      # prefer_http + adaptive_throttle: lectura en sitios que no se defienden
Config.stealth()   # spoof_fingerprint + humanize + adaptive_throttle (ver «Sigilo»: tiene límites medidos)
Config.lean()      # headless=Headless.OLD + low_end_device_mode + reuse_driver: la menor memoria
Config.stealth(locale="es-CO", timezone="America/Bogota")   # preset + ajustes
```

## Encendido por defecto

Casi todo viene apagado: con la opción apagada, Talos se comporta igual que antes de que existiera. Lo que sigue viene
**encendido** (o con un valor que actúa) y cada fila dice cómo apagarlo.

| Opción | Qué hace | Para apagarla |
|---|---|---|
| `wait_frame_navigation=True` | Un clic dentro de un iframe que lo hace navegar espera a que cargue el documento nuevo | `wait_frame_navigation=False` |
| `wait_click_xhr=True` | Un clic que dispara peticiones (SPA) espera sus respuestas antes de seguir | `wait_click_xhr=False` |
| `merge_disable_features=True` | Une los `--disable-features` de Playwright, Talos y los tuyos en uno solo | `merge_disable_features=False` |
| `learn_transport=True` | Aprende la petición que trae el dato, para repetirla sin navegador (solo se usa con `prefer_http`) | `learn_transport=False` |
| `ground_llm=True` | Un valor que da el LLM solo vale si aparece en el texto de la página | `ground_llm=False` |
| `llm_compact_schema=True` | Manda al LLM el esquema de los campos en forma compacta (−44 % de tokens) | `llm_compact_schema=False` |
| `heal_fingerprint=True` | Autorreparación sin LLM: huella de cada paso y campo, para hallarlos si cambian | `heal_fingerprint=False` |
| `heal_fingerprint_lists=True` | La misma huella para las listas (`many`) y los grupos de filas | `heal_fingerprint_lists=False` |
| `heal_frame=True` | Vuelve a hallar el `<iframe>` de un paso o campo si el sitio le cambia el id | `heal_frame=False` |
| `learned_state="identity"` | Guarda lo aprendido (selectores, huellas) en el perfil de cada cuenta, sin tocar la receta | `learned_state=None` |
| `explore_observation="indexed"` | El agente de `explore` ve los controles y campos numerados, también en iframes | `explore_observation="classic"` |
| `resource_cache=True` | Caché de scripts, estilos, imágenes y fuentes de Talos (en modo `"auto"`, ver abajo) | `resource_cache=None` |
| `clean_browser_metrics=True` | Borra al cerrar los `BrowserMetrics/*.pma` que Chrome deja (4 MiB por lanzamiento) | `clean_browser_metrics=False` |
| `profile_cache_max_mb=64` | Borra la caché del perfil al cerrar si pasa de 64 MiB | `profile_cache_max_mb=None` |
| `http_max_body_mb=64` | La vía HTTP sin navegador (también el transporte aprendido y `make_async_fetcher`) corta al leer un cuerpo (ya descomprimido) de más de 64 MiB: `BodyTooLargeError`, nunca un cuerpo cortado; una bomba gzip ya no se infla en memoria | `http_max_body_mb=None` (o `max_body_bytes=None` en `make_fetcher`/`make_requester`/`make_async_fetcher`) |
| `http_strict_decoding=True` | Un `Content-Encoding` desconocido (los dos clientes) o un cuerpo gzip/deflate/br/zstd truncado o corrupto (los dos clientes) dan `ContentDecodingError` en vez de los bytes crudos o el cuerpo a medias | `http_strict_decoding=False` (o `make_fetcher(strict_decoding=False)`) |
| `upload_any_path=False` | La ruta de un `upload` que escribe la receta es relativa, sin `..` ni ocultos, y fuera de los perfiles y la evidencia | `upload_any_path=True` |
| `goto_any_scheme=False` | Un `goto` de receta o de `explore` solo va a `http`, `https`, `data:` y `about:blank` (nada de `file:` ni `view-source:`) | `goto_any_scheme=True` |
| `strict_guards=True` | Una guarda de receta de forma desconocida (`when`, `until`, `expect_before`) falla el paso o cuarentena el envío en vez de contar como verdadera; un `param_patterns` que no compila no deja pasar el parámetro | `strict_guards=False` |
| `heal_label_strict=True` | La huella de un campo no toma otra etiqueta que difiere en una palabra distintiva («Fecha de fin» por «Fecha de inicio») | `heal_label_strict=False` |
| `kv_ambiguous_none=True` | Una etiqueta clave-valor repetida con valores distintos da `None` (sigue la escalera) en vez de la primera fila | `kv_ambiguous_none=False` |
| `kv_short_keys_none=True` | Una clave de una sola palabra («Estado: Vigente») no la toma un campo más largo («Estado civil»): `None` y sigue la escalera | `kv_short_keys_none=False` |
| `fail_on_http_error=True` | Un `goto` de receta que recibe una página de error del servidor (5xx, 401, 403, 407, 429) falla el paso en vez de leerla como dato; con login, freno, captcha o relevo declarados sigue y decide el documento final. En `read()` por el navegador, un >= 400 da `ok=False`; en una fuente (`Source`), un documento final de error también | `fail_on_http_error=False` |
| `browser_env_scrub=(...)` | Chromium no hereda la clave de sellado ni las claves de API del entorno | `browser_env_scrub=()` |
| `min_delay_ms=400`, `max_delay_ms=1500` | Pausa cortés al azar entre consultas al mismo sitio, cuando el ritmo está activo | `min_delay_ms=0, max_delay_ms=0` |
| `extract_reasoning_effort="none"` (modelo) | El LLM no «piensa» al extraer ni al armar recetas (más rápido, más preciso en herramientas) | `OpenAICompatModel(..., extract_reasoning_effort="low")` |
| `TALOS_XVFB_AUTH` (imagen Docker) | El Xvfb del contenedor exige cookie | `TALOS_XVFB_AUTH=0` |
| `TALOS_REGEX_TIMEOUT_S=2` | Un `Field.pattern` o un `param_patterns` que en el peor caso tardaría (backtracking catastrófico, como `^(\w+\s?)*$`, sobre un valor largo) se aplica en un proceso aparte con plazo de 2 s; si vence, el valor no se da por verificado (el campo queda en `None`, el parámetro no pasa). Antes colgaba el proceso. Los patrones de siempre siguen en el proceso | `TALOS_REGEX_TIMEOUT_S=0` |
| `repin_missing=False` (`ProxyPool`) | Una identidad fijada a un endpoint que el pool no tiene falla cerrado (`EgressError`) en vez de cambiar de IP; `rotate(identidad)` la mueve | `ProxyPool(..., repin_missing=True)` (la reasigna con un aviso) |
| Solo `http`/`https` en `make_fetcher`, `make_requester`, `make_async_fetcher` y `download` | Con curl_cffi, otro esquema (`file:`, `gopher:`, `dict:`, `telnet:`…) da `SchemeNotAllowedError` sin abrir nada; antes `file:///…` leía el disco local y `download` lo copiaba con `ok=True` (httpx ya los rechazaba) | `make_fetcher(..., any_scheme=True)` (igual en `make_requester` y `make_async_fetcher`) |
| `graceful_signals=True` | Ctrl+C y SIGTERM (`docker stop`) con el navegador abierto cierran en orden: guardan las cookies, sellan el perfil, cierran Chromium y salen (antes Ctrl+C se colgaba y SIGTERM mataba sin guardar) | `graceful_signals=False` |
| `browser_cookie_rules=True` (`TalosSession`) | Reglas de cookies del navegador que la stdlib no aplica: una respuesta por `http://` fuera de loopback no fija una cookie `Secure` (ni `__Secure-`/`__Host-`) ni pisa o borra una `Secure` que ya está (RFC 6265bis §5.7), y un `Domain=` que es un sufijo público (`gob.mx` desde `x.gob.mx`, o `github.io` desde `x.github.io`, por la lista pública de sufijos de Mozilla, `talos/psl.py`) no se acepta | `TalosSession(..., browser_cookie_rules=False)` |
| `reject_foreign_context=True` (`SessionHost`) | `lease(ctx)`, `ensure_login(ctx)` y `adopt_session(ctx)` con un contexto que `TalosBrowser` abrió para otra identidad (`ctx.talos_identity`) dan `ForeignContextError` en vez de dejarle (o leerle) la sesión de la cuenta; un contexto sin marca lo marca la primera cuenta que lo usa, justo antes de tocarlo (un préstamo que vence esperando no lo marca), y otra después da `ForeignContextError`; un contexto que no admite la marca ni una referencia débil también da `ForeignContextError` (antes pasaba sin protección) | `SessionHost(..., reject_foreign_context=False)` (o `tb.account(nombre, reject_foreign_context=False)`) |
| `spread_identities=True` (`ProxyPool`) | Una identidad nueva va al endpoint sano con menos identidades fijadas (cuenta también las de otros procesos con el mismo `pins_path`): cuentas distintas no salen por la misma IP mientras haya endpoints | `ProxyPool(..., spread_identities=False)` (el primero de la lista entre pares, como antes) |

## Combinaciones que conviene conocer

- `heal_fingerprint_lists` y la huella de campos necesitan `heal_fingerprint`: con `heal_fingerprint=False` no hay
  huella de pasos, campos ni listas. La del `<iframe>` (`heal_frame`) no depende de ella.
- `memory_limit_mb` implica `kill_on_close`. Con `browser_model="driver"` o `"shared"` no hay Job Object, así que
  ninguno de los dos aplica.
- Con `cdp_url` (conectarse a un Chrome ya abierto) no aplican `headless`, `extra_args`, `low_end_device_mode`,
  `chromium_sandbox`, `kill_on_close`, `memory_limit_mb` ni el perfil por identidad, y `learned_state="identity"` no
  guarda (el perfil no es de Talos).
- **Tres cachés distintas:** la nativa de Chromium (en el perfil), con el tope `profile_cache_max_mb` o el borrado
  total `clean_profile_cache` (este manda); la de Talos (`resource_cache`); y la de la vía HTTP (`http_cache`). Mientras
  Talos pone una ruta en el contexto (`block_resources`, `block_private_networks` o la caché de Talos inyectada),
  Chromium no usa su caché nativa.
- `prefer_http` nunca se aplica a una receta de escritura (con paso `submit`): esa siempre va por el navegador, con su
  libro de envíos.
- `seal_profile` exige una clave (`seal_key`, `TALOS_SEAL_KEY` o `TALOS_SEAL_KEY_FILE`); sin ella falla con
  `SealKeyError`, nunca cae a guardar en claro.

## `Config`

Cada entrada dice el valor por defecto, qué hace, para qué sirve, los valores que admite y un ejemplo. «Como antes»
significa idéntico al comportamiento de cuando la opción no existía.

### 1. Navegador

### `headless`
**Por defecto:** `Headless.INVISIBLE` · **Valores:** `Headless.INVISIBLE`, `Headless.NEW`, `Headless.OLD`, `Headless.VISIBLE`, `True`, `False`

Cómo se abre Chromium. `INVISIBLE` es el Chrome completo con una ventana real puesta fuera de la pantalla: agente de
usuario normal y sin el freno que Chrome aplica a las pestañas en segundo plano. `NEW` es `--headless=new`, sin ventana.
`OLD` es el headless clásico, que con Playwright 1.61 lanza `chrome-headless-shell` (otro binario): −27 % de memoria
medido, a cambio de menos señales de «Chrome de verdad». `NEW` y `OLD` ponen «HeadlessChrome» en el agente de usuario.
`VISIBLE` muestra la ventana, para depurar. `True` equivale a `NEW` y `False` a `VISIBLE`, como en Playwright.
**Para qué:** `INVISIBLE` para el uso normal; `NEW` u `OLD` donde no hay pantalla ni Xvfb; `VISIBLE` para ver qué pasa.
En Docker, la imagen del repo levanta Xvfb para `INVISIBLE` (`docs/docker-multicuenta.md`).
**Ejemplo:** `Config(headless=Headless.VISIBLE)`

### `viewport`
**Por defecto:** `(1920, 1080)` · **Valores:** `(ancho, alto)` en píxeles

Tamaño de la página en el navegador. **Para qué:** sitios que cambian de maquetación según el ancho.
**Ejemplo:** `Config(viewport=(1366, 768))`

### `nav_timeout_ms`
**Por defecto:** `30000` · **Valores:** milisegundos, `>= 0`

Cuánto espera una navegación antes de darla por fallida. **Para qué:** súbalo para portales lentos; bájelo para
fallar rápido. **Ejemplo:** `Config(nav_timeout_ms=60000)`

### `wait_frame_navigation`
**Por defecto:** `True` · **Valores:** `True`, `False`

Un clic o una tecla dentro de un iframe que lo hace navegar espera a que cargue el documento nuevo del iframe.
Playwright no espera esa navegación; sin esto, la extracción leía el documento viejo. Vale para la reproducción de
recetas y para el agente de `explore(observation="indexed")`, cuya observación siguiente también leía el iframe
viejo. **Para qué:** formularios que viven en un iframe. **Ejemplo:** `Config(wait_frame_navigation=False)` (como antes).

### `wait_click_xhr`
**Por defecto:** `True` · **Valores:** `True`, `False`

Un clic que dispara peticiones XHR o `fetch` (páginas de una sola aplicación) espera a que esas respuestas terminen
antes del paso siguiente y de leer los datos. Si el clic no dispara ninguna, solo espera 0,5 s. Sin esto el dato salía
`None` en una SPA. **Ejemplo:** `Config(wait_click_xhr=False)` (como antes).

### `min_delay_ms`
**Por defecto:** `400` · **Valores:** milisegundos, `>= 0` y `<= max_delay_ms`

Límite inferior de la pausa cortés al azar entre consultas al mismo dominio. La usan el gobernador de ritmo (cuando se
llama con `throttle=True` o con `adaptive_throttle`), `survey` y el lote de fuentes. **Para qué:** no disparar ráfagas
que hagan bloquear la cuenta o la IP. **Ejemplo:** `Config(min_delay_ms=0, max_delay_ms=0)` (sin pausa; pruebas
locales).

### `max_delay_ms`
**Por defecto:** `1500` · **Valores:** milisegundos, `>= min_delay_ms`

Límite superior de esa pausa. **Ejemplo:** `Config(min_delay_ms=1000, max_delay_ms=4000)`

### `extra_args`
**Por defecto:** `[]` · **Valores:** lista de textos

Argumentos de línea de comandos extra para Chromium. Sus `--disable-features=` y `--enable-features=` se unen a los de
Playwright (ver `merge_disable_features`). **Ejemplo:** `Config(extra_args=["--lang=es-CO"])`

### `merge_disable_features`
**Por defecto:** `True` · **Valores:** `True`, `False`

Deja un solo `--disable-features=` (y un solo `--enable-features=`) con la unión de los de Playwright, Talos y
`extra_args`. Chromium solo hace caso al último, así que antes la lista de Talos anulaba la de Playwright y volvían a
encenderse funciones que Playwright apaga. No aplica con `cdp_url`. **Ejemplo:** `Config(merge_disable_features=False)`
(los argumentos como antes).

### `low_end_device_mode`
**Por defecto:** `False` · **Valores:** `True`, `False`

Añade `--enable-low-end-device-mode`: menos cachés y decodificación, −11 % de memoria medido. La página lo nota
(`navigator.deviceMemory` baja) y el render es algo más lento. **Para qué:** muchas cuentas en una máquina chica, en
sitios que no se defienden. **Ejemplo:** `Config(low_end_device_mode=True)`

### `chromium_sandbox`
**Por defecto:** `False` · **Valores:** `True`, `False`

Enciende el sandbox de Chromium; Playwright lo apaga con `--no-sandbox` por defecto. Con él, un renderer comprometido
ya no corre con los permisos del usuario. En Windows no cambia la memoria (+0,5 MB medidos). En Linux y Docker necesita
permisos: la guía de Docker trae un perfil seccomp con el que arranca sin `--privileged` ni `SYS_ADMIN`
(`docs/docker-multicuenta.md`). **Ejemplo:** `Config(chromium_sandbox=True)`

### `cdp_url`
**Por defecto:** `None` · **Valores:** `None` o una URL de CDP, p. ej. `"http://127.0.0.1:9222"`

Se conecta a un Chrome ya abierto en vez de lanzar uno. Talos no toma el candado del perfil, no lo limpia y al terminar
solo cierra lo que abrió. La clave, la ruta (`/devtools/browser/<id>`) y la query (`?token=`) no salen en el `repr`,
el log ni el error de conexión. **Para qué:** usar un navegador que ya tiene la sesión. Ver «Combinaciones».
**Ejemplo:** `Config(cdp_url="http://127.0.0.1:9222")`

### `cdp_allow_remote`
**Por defecto:** `False` · **Valores:** `True`, `False`

Sin esto, `cdp_url` solo acepta `127.0.0.1`, `localhost` o `::1`: CDP da control total del navegador, y un host remoto
es otro dueño. **Ejemplo:** `Config(cdp_url="http://10.0.0.5:9222", cdp_allow_remote=True)`

### `cdp_default_context`
**Por defecto:** `False` · **Valores:** `True`, `False`

Con `cdp_url`: `False` abre un contexto nuevo y aislado, que no ve las cookies del navegador ajeno y se cierra al
terminar; `True` usa el contexto por defecto de ese navegador (su sesión real), que no se cierra. Las opciones de
contexto (idioma, proxy, tamaño) solo valen para el contexto nuevo. **Ejemplo:**
`Config(cdp_url="http://127.0.0.1:9222", cdp_default_context=True)`

### `account_browser_mark`
**Por defecto:** `False` · **Valores:** `True`, `False`

`TalosBrowser.account(...)` (`SessionHost(browser_mark=True)`) deja la marca de la cuenta también en el navegador, como
una cookie de sesión en `talos-cuenta.invalid` (un host que no resuelve) con `Secure`, `HttpOnly` y `SameSite=Strict`,
y la lee al comprobar. **Para qué:** con `cdp_url` y `cdp_default_context=True`, otra conexión al mismo navegador (otro
proceso, otro `TalosBrowser`) ve el contexto como de esa cuenta y otra cuenta recibe `ForeignContextError` en vez de
ponerle su sesión; sin la opción, la marca vive solo en el objeto de Python y la otra conexión no la ve. Talos la deja
fuera de todo lo que lee o guarda de cookies, y no sale en ninguna petición (medido con Chromium, un servidor y un
proxy locales). La cuenta que pasó con su marca no la quita nunca. Si dos cuentas la ponen a la vez pasa una: la de
mayor ficha quita la suya y falla, y la de menor espera hasta 0,5 s a que se vaya y pasa (si el contexto no deja quitar
una cookie concreta, o tras un jar vaciado si las dos ya habían pasado por esa conexión, fallan las dos y queda de nadie,
como antes). Un jar vaciado entero (`clear_cookies()`, un `login=` que empieza limpio) se la lleva: el inicio de sesión,
su confirmación, `adopt_session` y `Lease.sync` la vuelven a poner antes de guardar el jar y la miran en la misma lectura
que el jar que guardan; si ya está la de otra cuenta dan `ForeignContextError` sin guardar su sesión como de esta. Con
Playwright 1.50–1.60, `clear_cookies(name=...)` vacía el jar entero un momento y vuelve a poner lo que tenía, y en ese
hueco otra cuenta puede entrar con la primera dentro (medido; ver el README). Talos ya no lo llama para borrar una
cookie (usa la misma cookie vencida), pero el hueco sigue si lo llama tu código u otro proceso con ese driver. Un
contexto nuevo de una conexión CDP no lo ve otra, así que sin `cdp_default_context` no cambia nada.
**Ejemplo:** `Config(cdp_url="http://127.0.0.1:9222", cdp_default_context=True, account_browser_mark=True)`

### 2. Muchas cuentas a la vez y memoria

### `browser_model`
**Por defecto:** `'persistent'` · **Valores:** `"persistent"`, `"driver"`, `"shared"`

Cómo se reparten los procesos entre cuentas e hilos.
- `"persistent"`: un driver de Playwright (proceso `node`) por navegador y por hilo, como siempre.
- `"driver"`: un solo driver por proceso para todos los hilos, y cada identidad con su Chromium y su perfil persistente
  reales. −40 % de RAM con 8 hilos, al mismo ritmo. Si ese `node` muere, caen las llamadas en vuelo de todos los hilos
  (`DriverDiedError`) y el siguiente `start()` lanza otro.
- `"shared"`: además, un Chromium cada `shared_contexts_per_browser` identidades, cada una en su propio contexto, con
  su estado sellado (cookies, `localStorage`, IndexedDB). Medido con 8 identidades: 679 MB, frente a 985 con
  `"driver"` y 1635 con `"persistent"`. A cambio, no conserva el historial, la caché ni los service workers del perfil.

**Para qué:** muchas cuentas en una sola máquina. **Ejemplo:** `Config(browser_model="driver")`

### `shared_contexts_per_browser`
**Por defecto:** `4` · **Valores:** entero `>= 1`

Con `browser_model="shared"`, cuántas identidades comparten un Chromium; al llenarse se lanza otro. Más contextos por
Chromium gastan menos RAM, pero el lote con páginas largas va más lento (un Chromium hace las capturas de página completa
en un solo hilo). **Ejemplo:** `Config(browser_model="shared", shared_contexts_per_browser=2)`

### `reuse_driver`
**Por defecto:** `False` · **Valores:** `True`, `False`

El driver de Playwright (≈0,6 s de arranque) se lanza una vez por hilo y los `start()` siguientes lo reusan.
`browser_model="driver"` manda sobre esto. **Ejemplo:** `Config(reuse_driver=True)`

### `parallel_workers`
**Por defecto:** `0` · **Valores:** entero `>= 0`

`0` corre el lote en serie. Un número mayor corre el lote por hilos (`talos.concurrent.ParallelBatch`, un navegador por
hilo, cada uno con su copia del perfil); `crawl` lo usa igual. El lote en serie corta un portal que falla seguido; el
paralelo prioriza el rendimiento. **Ejemplo:** `Config(parallel_workers=4)`

### `kill_on_close`
**Por defecto:** `False` · **Valores:** `True`, `False`

Si Python muere a la fuerza, muere también el árbol del navegador (driver y Chromium). En Windows, con un Job Object;
en Linux, con un proceso vigía (`talos/_vigia.py`). En macOS no está probado. Si no se puede poner, no hace nada y lo
avisa una vez en el log. **Para qué:** servidores donde un Chromium huérfano se come la RAM.
**Ejemplo:** `Config(kill_on_close=True)`

### `graceful_signals`
**Por defecto:** `True` · **Valores:** `True`, `False`

Con el navegador arrancado en el hilo principal, Ctrl+C (SIGINT) y SIGTERM (`docker stop`) cierran en orden: se guardan
las cookies de sesión, se sella el perfil, se cierra Chromium y el programa sale (`KeyboardInterrupt`; SIGTERM con
código 143). Antes, Ctrl+C a mitad de una espera dejaba el proceso girando con la CPU al 100 % y SIGTERM lo mataba sin
guardar nada. Solo reemplaza el manejador por defecto: si tu programa pone el suyo, no se toca. `False` deja las
señales como antes. **Para qué:** apagarlo si tu programa maneja las señales a su manera.
**Ejemplo:** `Config(graceful_signals=False)`

### `memory_limit_mb`
**Por defecto:** `None` · **Valores:** `None` o megabytes

Tope de memoria del árbol del navegador (driver más Chromium, no Python); implica `kill_on_close`. En Windows es un
tope de memoria comprometida: al superarlo, la reserva falla dentro de la página (`RangeError`) y el navegador sigue
vivo. En Linux el vigía mide la memoria cada 0,2 s y mata el proceso más grande (la pestaña cae con el evento `crash`).
Deje holgura: en Windows Chromium reserva de sobra (1,5–2 GB para un navegador). **Ejemplo:**
`Config(memory_limit_mb=3000)`

### 3. Perfiles, cuentas y sesión

### `storage_dir`
**Por defecto:** `'.talos/profiles'` · **Valores:** una ruta

Carpeta de los perfiles persistentes. Cada identidad (cada cuenta) tiene ahí su subcarpeta, con sus cookies,
historial, `localStorage` y caché: nada se mezcla entre identidades. **Ejemplo:** `Config(storage_dir="/datos/perfiles")`

### `identity_wait_s`
**Por defecto:** `0.0` · **Valores:** segundos, `>= 0`

Si otro navegador (de otro hilo o proceso) tiene abierta la misma identidad, cuánto esperar antes de
`ProfileInUseError`. `0` falla de inmediato, a propósito: dos dueños del mismo perfil son un error de diseño, y una
espera escondida lo convierte en cola. **Ejemplo:** `Config(identity_wait_s=30)`

### `identity_fair_wait`
**Por defecto:** `False` · **Valores:** `True`, `False`

Con `identity_wait_s`, el perfil se reparte por turno (primero en pedir, primero en usar) entre hilos y procesos: el
que lo suelta y lo vuelve a pedir no se cuela. **Ejemplo:** `Config(identity_wait_s=30, identity_fair_wait=True)`

### `persist_session_cookies`
**Por defecto:** `False` · **Valores:** `True`, `False`

Guarda en el perfil, al cerrar, las cookies de sesión (las que Chromium borra al cerrarse) y las repone al reabrir,
antes de navegar. En Windows van cifradas con DPAPI; fuera de Windows, selladas si hay clave de sellado o, si no, con
permisos `0600`. **Para qué:** sitios cuya sesión es una cookie de sesión y se pierde al reiniciar (caso 01 del
escritorio). **Ejemplo:** `Config(persist_session_cookies=True)`

### `session_cookies_max_age_s`
**Por defecto:** `43200` · **Valores:** segundos o `None` (sin tope)

Con `persist_session_cookies`, no repone una cookie de sesión guardada hace más de esto (12 h): una sesión SSO dura
típicamente 8 a 10 h, y una más vieja casi seguro ya murió en el servidor. **Ejemplo:**
`Config(persist_session_cookies=True, session_cookies_max_age_s=8 * 3600)`

### `site_cookies`
**Por defecto:** `[]` · **Valores:** una lista de cookies, cada una con `name`, `value` y `url` o `domain` (además `path`, `httpOnly`, `secure`, `sameSite`)

Cookies de **tu** sitio que Talos manda solo a ese sitio. En el navegador van en navegaciones, iframes, imágenes y XHR.
En HTTP las llevan el fast-path, el JSON embebido, el transporte aprendido y `read`. El navegador y `TalosSession` las
acotan por dominio y ruta, también tras una redirección a otro host.

Siempre son cookies de sesión: se ponen al abrir el contexto y se quitan al cerrarlo. No las guardan el perfil,
`persist_session_cookies`, `browser_model="shared"`, la cuenta (`SessionHost`) ni `TalosSession.save`.

`url` toma su host (sin subdominios), la ruta `/` y `secure` si es https. `domain` con punto delante
(`".mi-sitio.com"`) incluye los subdominios; con un sufijo público o una sola etiqueta (`".com"`, `".co.uk"`,
`".web"`) da `ValueError`, porque iría a todos los sitios bajo él. Por defecto `httpOnly=True` y `sameSite="Lax"`.

Una cookie mal formada da `ValueError`, sin mostrar el valor. Por http fuera de loopback avisa con `ConfigWarning`. El
valor no aparece en el `repr`.

**Para qué:** que tu WAF o tu backend dejen pasar a Talos sin captcha. La guía está en
[`docker-multicuenta.md`](docker-multicuenta.md#tu-propio-sitio-detrás-de-cloudflare-o-con-captcha). `map_site` no la
manda. La evidencia WARC con `evidence_warc_secrets=True` y la traza (`trace`) guardan la cabecera tal como viajó.
**Ejemplo:** `Config(site_cookies=[{"name": "talos_paso", "value": os.environ["PASO_SITIO"], "url": "https://mi-sitio.com/"}])`

### `hide_identity`
**Por defecto:** `False` · **Valores:** `True`, `False`

La carpeta del perfil de cada identidad se llama `h_<HMAC de la identidad>` y los logs de Talos muestran ese alias, no el
nombre de la cuenta. La sal está en `<storage_dir>/.talos_names` (sellada si hay clave). No renombra perfiles ya
creados. Los pins de `ProxyPool` no lo siguen solos: `ProxyPool(..., hide_identities=True)` (ver [Opciones de cada
llamada](#opciones-de-cada-llamada)). **Para qué:** que el nombre de la cuenta no quede en el disco ni en los logs.
**Ejemplo:** `Config(hide_identity=True)`

### `host_gate`
**Por defecto:** `False` · **Valores:** `False`, `True`, una ruta o un `talos.hostgate.HostGate`

Alto compartido por grupo de hosts cuando el servidor frena (403, 429 o 503 con `Retry-After`): el runner, la vía HTTP
y el navegador esperan juntos y reanudan con una sola petición de prueba. `True` lo comparte dentro del proceso; una
ruta, entre procesos. Obedece el freno: no rota IP, proxy ni cuenta. **Para qué:** varias cuentas o hilos contra el
mismo sitio (caso 07 del escritorio). **Ejemplo:** `Config(host_gate=True)`

### 4. Secretos y cifrado en reposo

### `seal_key`
**Por defecto:** `None` · **Valores:** `None`, la clave en base64 (32 bytes) o los 32 bytes

Clave para sellar en reposo, con AES-256-GCM, las cookies de sesión guardadas, el registro de la cuenta, la caché HTTP y
`TalosSession.save`. Con `None` se usa `TALOS_SEAL_KEY` o `TALOS_SEAL_KEY_FILE`; sin ninguna, esos archivos quedan en
claro con permisos `0600`, como antes. En Windows se usa DPAPI. No aparece en el `repr` de `Config`. Para generar una:
`python -c "import base64,os;print(base64.b64encode(os.urandom(32)).decode())"`.
**Ejemplo:** `Config(seal_key=os.environ["MI_CLAVE_TALOS"])`

### `seal_profile`
**Por defecto:** `False` · **Valores:** `True`, `False`

Fuera de Windows, el perfil de Chromium queda en disco solo como un archivo sellado (`<perfil>/.talos_profile`) y en
claro solo en RAM (tmpfs) mientras el navegador está abierto. Sin clave falla con `SealKeyError`. En Windows no cambia
nada (DPAPI ya protege las cookies). Medido con un perfil de 3,1 MB: sellar 0,13 s, abrir 0,07 s. Límites: el perfil
está en claro en la RAM mientras corre, y las cachés del navegador se pierden al cerrar. **Para qué:** Docker y
servidores Linux donde el volumen no debe guardar sesiones legibles. **Ejemplo:**
`Config(seal_profile=True, seal_key=os.environ["MI_CLAVE_TALOS"])`

### `seal_profile_dir`
**Por defecto:** `None` · **Valores:** `None` o una carpeta en RAM

Dónde se abre el perfil con `seal_profile`. `None` usa `/dev/shm` o `$XDG_RUNTIME_DIR`, solo si son tmpfs (si no, da
error). **Ejemplo:** `Config(seal_profile=True, seal_profile_dir="/run/talos")`

### `browser_env_scrub`
**Por defecto:** `('TALOS_SEAL_KEY', 'TALOS_SEAL_KEY_FILE', 'TALOS_API_KEY', 'FIREWORKS_API_KEY')` · **Valores:** tupla de nombres o patrones (`"*_TOKEN"`)

Variables de entorno que Chromium no hereda. Sin esto, cada proceso de Chromium, renderers incluidos, llevaba la clave
de sellado en su memoria (medido en Linux). Solo cambia el entorno de Chromium, no el de Python. `()` hereda todo.
**Ejemplo:** `Config(browser_env_scrub=("TALOS_SEAL_KEY", "TALOS_SEAL_KEY_FILE", "*_API_KEY", "*_TOKEN"))`

### `secret_params`
**Por defecto:** `()` · **Valores:** tupla de nombres de parámetros de receta

Los valores de esos parámetros se tapan en `RunResult.meta` (el rastro de lo tecleado), en `RunResult.error`, en el
diario (`RunResult.journal` y su checkpoint) y en los WARC; `Talos.do` no guarda en su caché de decisiones la que lo
lleva, y en `explore` el modelo ve `{nombre}` en lugar del valor (en los parámetros y en la página) y el valor no queda
en el transcript, la nota ni la receta. Se tapan también sus formas codificadas (URL, JSON y el formulario de una
página windows-1252). Un valor de menos de 4 caracteres no se tapa. Los datos extraídos (`data`) no se tocan. **Para qué:** recetas que escriben una contraseña.
**Ejemplo:** `Config(secret_params=("password", "pin"))`

### 5. Red, proxy y redes internas

### `proxy`
**Por defecto:** `None` · **Valores:** `None` o `"http://usuario:clave@host:puerto"` (también `socks5://`)

Proxy de salida para el navegador y para la vía HTTP. Las credenciales van con escape `%` y Chromium las recibe aparte;
no aparecen en el `repr`. Fije `locale` y `timezone` acordes al país del proxy. **Ejemplo:**
`Config(proxy="http://usuario:clave@proxy.ejemplo:8080")`

### `require_proxy`
**Por defecto:** `False` · **Valores:** `True`, `False`

Sin proxy no sale nada: toda vía (navegador, HTTP, descargas) falla cerrada en vez de usar la IP directa. **Para qué:**
cuando todo debe salir por una IP institucional o un pool. **Ejemplo:**
`Config(proxy="http://proxy.ejemplo:8080", require_proxy=True)`

### `block_private_networks`
**Por defecto:** `False` · **Valores:** `True`, `False`

Guarda contra SSRF: `read`, la vía HTTP y el navegador no salen a loopback, redes privadas, link-local, CGNAT, ULA ni
rangos reservados, mirando todas las IP del DNS en cada salto. También `crawl` (la semilla, `robots.txt`, los
sitemaps y los enlaces) y el `robots.txt` de `respect_robots`. Un bloqueo da `ok=False`. El servidor MCP la trae
encendida (`talos mcp --allow-private` la apaga). **Para qué:** cuando la URL la da otra persona o un agente.
**Ejemplo:** `Config(block_private_networks=True)`

### `block_private_proxy_dns`
**Por defecto:** `False` · **Valores:** `True`, `False`

Con la guarda y un proxy de salida, deja que el proxy resuelva el nombre (para un proxy que no acepta `CONNECT` a una
IP). El rebinding de DNS en el lado del proxy queda abierto. `False` deja decidir a `TALOS_NETGUARD_PROXY_DNS`.
**Ejemplo:** `Config(block_private_networks=True, block_private_proxy_dns=True)`

### `private_network_allow`
**Por defecto:** `()` · **Valores:** tupla de nombres de host exactos, o `host:puerto`

Hosts exentos de la guarda, p. ej. la intranet que el operador escribió en una receta. Un `host` solo exime todos sus
puertos; `host:puerto` (`127.0.0.1:8080`, `[::1]:8080`) exime solo ese puerto. **Ejemplo:**
`Config(block_private_networks=True, private_network_allow=("intranet.empresa.local",))`

### `upload_any_path`
**Por defecto:** `False` · **Valores:** `True`, `False`

Con `False`, la ruta de un `upload` que escribe la receta debe ser relativa, sin `..`, sin archivos ni carpetas ocultas
y fuera de `storage_dir` y `evidence_dir`; un archivo de otro lado se pasa como parámetro (`"value": "{archivo}"`).
`True` acepta cualquier ruta de la receta, como antes. La ruta que sale de la página se rechaza siempre. **Para qué:**
recetas tuyas con rutas absolutas escritas a mano. **Ejemplo:** `Config(upload_any_path=True)`

### `goto_any_scheme`
**Por defecto:** `False` · **Valores:** `True`, `False`

Con `False`, un `goto` de una receta (o del LLM de `explore`) solo navega a `http`, `https`, `data:` y `about:blank`;
uno a `file:`, `view-source:`, `chrome:`, `devtools:` o `javascript:` hace fallar el paso (en `explore`, se rehúsa; `repair` lo omite al reconstruir el estado y no da por bueno un parche que lo deje).
Así una receta ajena o una inyección en la página que lee el agente no abren un archivo local. `True` navega a
cualquier esquema, como antes. **Para qué:** recetas tuyas que leen páginas guardadas en disco.
**Ejemplo:** `Config(goto_any_scheme=True)`

### `fail_on_http_error`
**Por defecto:** `True` · **Valores:** `True`, `False`

Con `True`, un `goto` de la receta cuya respuesta es un error del servidor (5xx) o un freno (401, 403, 407, 429) falla el
paso, con `meta["http_status"]`; antes un selector como `h1` leía el título de la página de error y la corrida daba
`ok=True`. Un 404 o 410 no cuenta: puede ser el «no existe» del portal y entonces los campos quedan en `None`.
Si la receta declara cómo pasar esa página (`login_when`, `logged_in_when`, `login_steps`, `blocked_when`, un paso
`captcha`, `requires_captcha`) o hay `human_handoff`, el `goto` no se corta, porque el desafío de un WAF o un login
llegan a veces con 403 o 503: la receta sigue, y la corrida solo es `ok` si el documento final ya no es de error.
En `read()` por el navegador, cualquier respuesta >= 400 (también el 404) da `ok=False` con el contenido en `markdown`,
como la vía HTTP. En `Talos.run` con una fuente propia (`Source`), si el documento final es 5xx o 401/403/407/429 la
corrida da `ok=False`, `data=None` y `meta["http_status"]`. `False` extrae de la página aunque sea de error, como antes,
también en `read()` y en las fuentes. **Para qué:** un sitio que sirve contenido real con un 403 o un 500. **Ejemplo:** `Config(fail_on_http_error=False)`

### `strict_guards`
**Por defecto:** `True` · **Valores:** `True`, `False`

Las guardas de una receta (`when`, el `until` de `repeat`, el `expect_before` del gate de envío) solo entienden
`visible:<selector>`, `absent:<selector>`, `url:<texto>` y `captcha`. Con `True`, una forma que no es ninguna de esas (una
errata como `visibel:#x`) hace fallar el paso con «guarda desconocida» en vez de contar como verdadera: antes el `when`
corría un paso que no debía y el `until` daba el bucle por cumplido; un `expect_before` así manda el envío a cuarentena.
Un `param_patterns` que no compila marca el parámetro como malformado y la corrida va a cuarentena sin navegador. Con
`False`, la forma desconocida es verdadera y el patrón que no compila se ignora, como antes. Aparte, y sin campo (solo
anota): un `repeat` con `until` que agota `max` sin cumplirlo deja `meta['repeat'][paso]` con `until_met=False` y avisa
en el log. **Para qué:** recetas viejas con guardas escritas a mano que dependían de que una forma rara no bloqueara.
**Ejemplo:** `Config(strict_guards=False)`

### 6. Velocidad: sin navegador cuando se puede

### `prefer_http`
**Por defecto:** `False` · **Valores:** `True`, `False`

`run_recipe` intenta primero la vía HTTP (la petición aprendida o el fast-path de HTML estático) y solo lanza Chromium
si no aplica. Nunca para una receta de escritura. Es el valor por defecto del argumento `prefer_http` de la llamada.
**Para qué:** lectura repetida del mismo sitio; es lo que más tiempo ahorra. **Ejemplo:** `Config(prefer_http=True)`

### `learn_transport`
**Por defecto:** `True` · **Valores:** `True`, `False`

En una corrida por navegador que sale bien, aprende la petición XHR que trae el dato y la guarda, para repetirla sin
navegador después (con `prefer_http`). No cambia la ruta por sí solo. **Ejemplo:** `Config(learn_transport=False)`

### `embedded_json`
**Por defecto:** `False` · **Valores:** `True`, `False`

Si la página trae el dato en JSON dentro del HTML (JSON-LD, `__NEXT_DATA__`, `window.__X__ = {...}`), la corrida por
navegador aprende dónde está y, con `prefer_http`, un GET lo lee sin Chromium. **Ejemplo:**
`Config(embedded_json=True, prefer_http=True)`

### `http_cache`
**Por defecto:** `None` · **Valores:** `None`, `True` (`<storage_dir>/http_cache`) o una carpeta

GET condicional (`ETag`, `Last-Modified`) en la vía HTTP (`read`, fast-path, `make_fetcher`): un 304 reusa el cuerpo
guardado y lo marca `revalidated`. La clave es por identidad (cookies) y se sella como las cookies de sesión.
**Ejemplo:** `Config(http_cache=True)`

### `http_max_body_mb`
**Por defecto:** `64` · **Valores:** un número > 0 (MiB) o `None` (sin tope, lo de antes) · encendido desde 2026-10-24

Tope del cuerpo de cada salto, ya descomprimido, en la vía HTTP sin navegador (fast-path, JSON embebido, `read`;
`make_fetcher(max_body_bytes=...)`), en el transporte directo aprendido (`make_requester` sin `stream`, también la alerta
del pool) y en `talos.aio.make_async_fetcher` (los dos con `max_body_bytes=`). Se corta al leer: una bomba gzip de 509 KB que se inflaba a 512 MiB subía la
memoria del proceso +1025 MiB con curl_cffi y +1537 MiB con httpx; con el tope, +66 MiB y `BodyTooLargeError`. Nunca
se entrega un cuerpo cortado. Las descargas (`talos.download`) tienen su propio tope. **Ejemplo:**
`Config(http_max_body_mb=256)`

### `http_strict_decoding`
**Por defecto:** `True` · **Valores:** `True`, `False` (lo de antes) · encendido desde 2026-10-24

En las mismas vías (también el transporte directo aprendido y `make_async_fetcher`, con `strict_decoding=`), un `Content-Encoding` que el cliente no conoce da `ContentDecodingError` con los dos clientes (httpx
entregaba los bytes crudos como texto), y un cuerpo gzip, deflate, br o zstd truncado también (con httpx antes daba un
200 con el cuerpo a medias; un gzip de varios miembros se lee entero en vez de quedarse con el primero). Con curl_cffi
(desde la tanda h) libcurl ya **no** descomprime: Talos apaga `HTTP_CONTENT_DECODING` (el `Accept-Encoding` que manda
el impersonate no cambia) y descomprime en Python con la misma cadena que httpx, por trozos y con el tope
(`http_max_body_mb`) sobre lo descomprimido; también en las respuestas en streaming (`make_requester(stream=True)`,
`iter_body`: descargas, `robots.txt`, sitemaps). br necesita `brotli` o `brotlicffi` y zstd `compression.zstd`
(Python 3.14+) o `zstandard`, los dos en el extra `[fast]`; si falta alguno (o el `brotli` es < 1.2, sin
`output_buffer_limit`), curl_cffi sigue como antes (libcurl
descomprime, el truncado no se detecta) y el log lo avisa una vez. Con httpx y ese `brotli` < 1.2, Talos no anuncia `br` (con tope, estricto o en streaming) y, si el servidor lo manda igual, lo lee de a un byte (como máximo 16 MiB por paso, medido). Con httpx, `iter_body` también descomprime con la cadena de Talos, por trozos (antes httpx inflaba cada trozo de red de una vez: una bomba br de ~120 bytes llegaba entera a la memoria), y en estricto un cuerpo truncado da `ContentDecodingError` también en streaming. `x-gzip` se descomprime como `gzip` (RFC 9110 §8.4.1.3); con `False`, httpx entrega sus bytes crudos y curl_cffi los descomprime solo, como antes. **Ejemplo:** `Config(http_strict_decoding=False)`

### `render_predictor`
**Por defecto:** `False` · **Valores:** `False`, `True` (`<storage_dir>/render_predictor.json`) o una ruta

Recuerda por host y patrón de ruta si el intento por HTTP de `read()` o del fast-path falló y, con historia, salta
directo al navegador (con un 10 % de muestreo para volver a comprobar). Solo elige la vía. **Ejemplo:**
`Config(render_predictor=True)`

### `block_resources`
**Por defecto:** `()` · **Valores:** tupla de tipos de recurso: `"image"`, `"media"`, `"font"`…

Tipos de recurso que el navegador no descarga. No incluya `script`, `stylesheet` ni `document`: cambian lo que la
página muestra. Medido: ayuda en páginas con recursos pesados por red; en las ligeras empeora, porque con la ruta puesta
Chromium no usa su caché HTTP. **Ejemplo:** `Config(block_resources=("image", "media", "font"))`

### `adaptive_throttle`
**Por defecto:** `False` · **Valores:** `True`, `False`

La pausa cortés por dominio se paga según el riesgo observado: un bloqueo o un captcha lo suben y cada petición limpia
lo baja. **Para qué:** ir rápido en sitios que no frenan sin dejar de ser cortés en los que sí.
**Ejemplo:** `Config(adaptive_throttle=True)`

### `throttle_floor_ms`
**Por defecto:** `0` · **Valores:** milisegundos, `>= 0`

Con `adaptive_throttle`, la pausa mínima cuando el riesgo del dominio llega a 0. **Ejemplo:**
`Config(adaptive_throttle=True, throttle_floor_ms=200)`

### `throttle_initial_risk`
**Por defecto:** `1.0` · **Valores:** número entre `0` y `1`

Con `adaptive_throttle`, el riesgo inicial de cada dominio. `1.0` arranca cortés y gana velocidad con historial
limpio; un valor menor arranca más rápido. **Ejemplo:** `Config(adaptive_throttle=True, throttle_initial_risk=0.3)`

### 7. Caché y disco del perfil

### `resource_cache`
**Por defecto:** `True` · **Valores:** `True` (carpeta por defecto), una carpeta (compartida), `None` o `False` (apagada)

Caché de subrecursos de Talos: scripts, estilos, imágenes y fuentes se sirven desde RAM o disco, con tope LRU. Cuándo se
usa lo decide `resource_cache_mode`. Con `cdp_url` solo se pone si se pide con una ruta. **Ejemplo:**
`Config(resource_cache=None)` (apagada: Chromium usa la suya).

### `resource_cache_scope`
**Por defecto:** `'identity'` · **Valores:** `"identity"`, `"shared"`

`"identity"`: una caché por identidad dentro de su perfil, como sus cookies; con varias cuentas en el mismo sitio, lo
que bajó la cuenta A no se le sirve a la B (si no, el sitio podría relacionarlas sondeando la caché). `"shared"`: una
sola para todos los navegadores, en `<storage_dir>/resource_cache`. **Ejemplo:** `Config(resource_cache_scope="shared")`

### `resource_cache_mode`
**Por defecto:** `'auto'` · **Valores:** `"auto"`, `"always"`

`"auto"` inyecta la caché de Talos solo donde Talos ya pone otra ruta (`block_resources`, `block_private_networks`) o con
patchright, porque con una ruta puesta Chromium se queda sin su caché HTTP; en el resto usa la caché nativa, que es más
rápida. `"always"` la inyecta en todo contexto. **Ejemplo:** `Config(resource_cache_mode="always")`

### `resource_cache_max_mb`
**Por defecto:** `64` · **Valores:** megabytes, `>= 0`

Tope en disco de la caché de Talos: global con `"shared"`, por identidad con `"identity"`. **Ejemplo:**
`Config(resource_cache_max_mb=256)`

### `resource_cache_ram_mb`
**Por defecto:** `16` · **Valores:** megabytes, `>= 0` (`0` = sin RAM, solo disco)

Tope de la parte en RAM: una sola por proceso para todas las cachés, con claves separadas por carpeta (nada se cruza
entre identidades). **Ejemplo:** `Config(resource_cache_ram_mb=0)`

### `clean_browser_metrics`
**Por defecto:** `True` · **Valores:** `True`, `False`

Chrome con ventana (`INVISIBLE`, `VISIBLE`) deja en el perfil un `BrowserMetrics/*.pma` de 4 MiB por lanzamiento y
nunca lo borra (medido: 50 lanzamientos, 206 MB). Talos los borra al cerrar; son métricas internas de Chrome, no datos
de la sesión. **Ejemplo:** `Config(clean_browser_metrics=False)` (no se tocan).

### `clean_profile_cache`
**Por defecto:** `False` · **Valores:** `True`, `False`

Al cerrar, borra la caché HTTP, de código y de GPU del perfil (`Cache`, `Code Cache`, `GPUCache`); no toca cookies ni
storage. Medido en WSL2: el perfil queda plano (16,7 MB frente a 193 MB tras 40 lanzamientos). Costo: cada visita
vuelve a bajar los recursos. Manda sobre `profile_cache_max_mb`. **Ejemplo:** `Config(clean_profile_cache=True)`

### `profile_cache_max_mb`
**Por defecto:** `64` · **Valores:** megabytes, `None` o `0` (sin tope)

Tope de esa misma caché: al cerrar, si pasa de este tamaño se borra entera; por debajo se conserva y la próxima visita
la usa. Chromium no trae un tope que sirva (`--disk-cache-size` no acota el total). Se mira al cerrar, así que durante
una sesión puede pasarse. **Ejemplo:** `Config(profile_cache_max_mb=256)`

### 8. Autorreparación de recetas

Una receta guarda el selector de cada paso y de cada campo. Cuando el sitio cambia, Talos intenta, en orden: el selector
guardado, el localizador semántico (por etiqueta y texto), la huella (sin LLM) y, si hay modelo, el LLM. Lo que encuentra
nunca se escribe en la receta: va a `RunResult.updated_recipe` y al almacén `learned_state`. Si no hay un ganador claro,
se abstiene (el campo queda en `None`; nunca se inventa un dato).

### `heal_fingerprint`
**Por defecto:** `True` · **Valores:** `True`, `False`

Al acertar un paso o un campo, guarda una huella pequeña del elemento: tag, tipo, `name`, clases, etiqueta o texto,
ancestros y posición; nunca el valor escrito ni el dato leído. Si el selector y el localizador fallan a la vez, puntúa los
elementos de la página con un umbral (0,62) y un margen sobre el segundo (0,06) antes de llamar al LLM, y se abstiene sin
ganador claro. Un paso sin `frame` que no aparece se busca en los iframes hijos si hay una sola coincidencia. Medido en el
banco del agente (9 portales, recetas de qwen y mimo, sin LLM al repetir): textos cambiados y estructura cambiada,
100 %; ids renombrados, 89 % con `heal_frame` y las listas apagados; las tres cosas a la vez, 0 % (se abstiene); «otro
dato», 0. **Ejemplo:** `Config(heal_fingerprint=False)` (como antes: solo selector y localizador).

### `heal_fingerprint_lists`
**Por defecto:** `True` · **Valores:** `True`, `False`

La huella cubre también los campos de lista (`many`) y los grupos de filas: guarda la del contenedor común (la tabla, la
lista), la ruta de tags hasta los ítems y la columna con el texto de su encabezado `<th>`. Si el selector no da nada,
elige el contenedor por la huella y lee los ítems por la ruta y por la columna que hoy tiene ese encabezado (sirve con
columnas permutadas). Se abstiene con dos tablas parecidas sin margen, si el encabezado ya no está, si la lista está
vacía de verdad o si un ítem ya lo lee otro campo. Necesita `heal_fingerprint`. Se aprende una sola vez; luego no
cuesta nada mientras el selector dé filas (medido: tabla de 40 filas, diferencia dentro del ruido). Límite: un selector
que sigue vivo pero lee otra columna no se corrige. Medido en el portal `paginada`: ids renombrados de 0/30 a 30/30; en
los otros 6 portales, idéntico. **Ejemplo:** `Config(heal_fingerprint_lists=False)` (como antes).

### `heal_label_strict`
**Por defecto:** `True` · **Valores:** `True`, `False`

Necesita `heal_fingerprint`. Al curar un campo por su huella, una candidata cuya etiqueta difiere de la guardada en una
palabra que las distingue («Fecha de fin» contra «Fecha de inicio», 0,89 de parecido de cadenas) no puede ser el campo:
si no hay otra, queda en `None` en vez de entregar el dato del vecino. Un plural, las tildes, los signos o una palabra de
más no las distinguen, y el id o las clases cambiados siguen curando. **Para qué:** `False` si el sitio cambia de verdad
la palabra de la etiqueta y el campo debe seguir a su posición. **Ejemplo:** `Config(heal_label_strict=False)`

### `heal_fingerprint_text`
**Por defecto:** `'plain'` · **Valores:** `"plain"`, `"hashed"`, `"none"`

Qué se guarda del texto visible en la huella (hasta 40 caracteres, p. ej. «Cuenta 4471»). `"plain"`: el texto.
`"hashed"`: solo hashes de las palabras, comparados por Jaccard; el texto no queda legible en la receta (medido: mismo
resultado que `"plain"`). `"none"`: nada de texto. **Para qué:** `"hashed"` si las recetas se comparten entre cuentas o se
publican. **Ejemplo:** `Config(heal_fingerprint_text="hashed")`

### `heal_frame`
**Por defecto:** `True` · **Valores:** `True`, `False`

Cuando el sitio cambia el id o las clases del propio `<iframe>` donde vive un paso o un campo, lo vuelve a hallar. Guarda
una huella del `<iframe>` (ancestros, `name`, `title`, la ruta de `src` sin la query, su posición y el encabezado que lo
precede) y, si el selector declarado no aparece, elige entre los iframes del mismo origen: por la huella; si no hay
huella, el único donde el paso o el campo resuelve; o el único iframe que hay. En otro caso se abstiene. Un iframe de
otro origen nunca es candidato. Lo curado va en `meta['healings']` con `source='frame'`. Medido en el portal `iframe` del
banco: ids renombrados de 0/60 a 60/60 en las recetas del agente y de 0/10 a 10/10 en la grabada; en los portales sin
iframes no cambia nada. Costo: una comprobación del iframe por paso o grupo de campos con `frame` (medido: +0,10 s de
mediana en una corrida de unos 3 s con tres comprobaciones); una receta sin `frame` no paga nada. **Ejemplo:**
`Config(heal_frame=False)` (como antes: solo el iframe declarado).

### `learned_state`
**Por defecto:** `'identity'` · **Valores:** `"identity"`, `"shared"`, `None`

Dónde se guarda lo que la receta aprende al correr (selectores, huellas, el `frame` hallado, la paginación, la petición
aprendida); el runner nunca escribe el archivo de la receta. `"identity"`: en el perfil de cada cuenta
(`<perfil>/.talos_learned/<hash>.json`), así sirve con recetas de solo lectura y lo de una cuenta no llega a otra.
`"shared"`: un almacén para todas en `<storage_dir>/.talos_learned`. `None`: solo en `RunResult.updated_recipe`, como
antes. Si el autor edita un paso o un campo en el archivo, gana el archivo. `talos run --save` escribe lo aprendido en la
receta. **Ejemplo:** `Config(learned_state="shared")`

### `strict_locators`
**Por defecto:** `False` · **Valores:** `True`, `False`

Si, después de preferir el nombre exacto y la firma guardada, siguen quedando varios elementos candidatos, el paso se
aborta (`AmbiguousLocator`, que nombra las candidatas) en vez de actuar sobre el primero. Medido con 29 mutaciones: 0 %
de pasos sobre el elemento equivocado (1 % sin esto), a cambio de 25 % de abstenciones. **Para qué:** recetas que
escriben, donde un clic equivocado cuesta. **Ejemplo:** `Config(strict_locators=True)`

### `verify_llm_heal`
**Por defecto:** `False` · **Valores:** `True`, `False`

Un selector que propuso el LLM al autorrepararse solo se acepta si pasa una verificación barata: tipo compatible con la
acción (escribir en un campo de texto, hacer clic en algo clicable…), el mismo tag que la firma guardada y, con huella,
que no haya otro elemento que encaje claramente mejor. Si el `expect` del paso falla después, lo curado no se guarda.
**Ejemplo:** `Config(verify_llm_heal=True)`

### `heal_deep_enum`
**Por defecto:** `False` · **Valores:** `True`, `False`

La lista de elementos que ve el LLM al autorrepararse atraviesa el Shadow DOM abierto, sirve dentro de iframes e
incluye elementos sin id, `name`, `data-testid` ni `aria-label` (por rol y nombre, o por posición). **Ejemplo:**
`Config(heal_deep_enum=True)`

### 9. Extracción con LLM y lectura

### `kv_ambiguous_none`
**Por defecto:** `True` · **Valores:** `True`, `False`

El peldaño de pares clave-valor (tabla, `dl` o rejilla de `div`) casa la etiqueta del campo. Si esa etiqueta se repite con
valores distintos, como en una lista de registros con «Estado» en cada fila, no se sabe cuál es la pedida: con `True` da
`None` y el campo sigue la escalera (huella, LLM), y si nadie lo halla queda en `None`. La misma etiqueta repetida con el
mismo valor se entrega igual. Con `False` toma la primera fila, como antes. **Para qué:** una página cuyo primer registro
es siempre el pedido (la ficha principal arriba y los relacionados abajo). **Ejemplo:** `Config(kv_ambiguous_none=False)`

### `kv_short_keys_none`
**Por defecto:** `True` · **Valores:** `True`, `False`

En el mismo peldaño, un campo de varias palabras casa también con una clave que está dentro de su etiqueta («Estado civil»
dentro de «Estado civil del titular»). Con `True` eso no vale para una clave de UNA palabra: con «Estado: Vigente» en la
página, el campo «Estado civil» da `None` (le falta justo la palabra que distingue) y sigue la escalera. Con `False` la
toma, como antes. **Para qué:** un sitio que abrevia sus etiquetas («Estado» por «Estado del trámite») y del que ya
sabes que la palabra suelta es la pedida. **Ejemplo:** `Config(kv_short_keys_none=False)`

### `ground_llm`
**Por defecto:** `True` · **Valores:** `True`, `False`

Un valor que da el LLM solo se acepta si aparece en el texto visible de la página (normalizado). Un campo marcado
`Field(derived=True)` queda exento (p. ej. un total que el LLM calcula). **Ejemplo:** `Config(ground_llm=False)`
(acepta lo que diga el LLM, como antes).

### `ground_llm_evidence`
**Por defecto:** `False` · **Valores:** `True`, `False`

El LLM devuelve por campo el valor y una cita; el valor solo entra si la cita está en el texto visible, contiene el valor
y trae (ella o su línea) la etiqueta o un término de la descripción del campo. Medido: con modelos de 4B y 7B rechaza
algunos valores correctos. **Ejemplo:** `Config(ground_llm_evidence=True)`

### `llm_compact_schema`
**Por defecto:** `True` · **Valores:** `True`, `False`

El esquema de los campos va al LLM en forma compacta (`{"campo": "descripción (texto o null)"}`): −44 % de tokens de
entrada. Medido: −3 puntos de exactitud con un modelo de 1,5B y sin pérdida con uno de 4B. **Ejemplo:**
`Config(llm_compact_schema=False)` (el JSON-schema completo, como antes).

### `learn_structural_selectors`
**Por defecto:** `False` · **Valores:** `True`, `False`

Si el LLM halló un valor sin texto que lo ancle ni id estable, aprende una ruta `tag:nth-of-type` para no volver a pagar
el LLM. Es frágil si cambia la maquetación: úselo con `Field(pattern=...)`. **Ejemplo:**
`Config(learn_structural_selectors=True)`

### `read_denoise`
**Por defecto:** `False` · **Valores:** `True`, `False`

`read()` y `to_markdown` hacen una segunda pasada que quita los bloques de comentarios y de «relacionados» de dentro del
contenido principal, y solo la adoptan si no se pierde contenido. Medido: el ruido que se cuela baja de 0,153 a 0,021,
con el mismo recall. **Ejemplo:** `Config(read_denoise=True)`

### 10. El agente que arma recetas

### `explore_observation`
**Por defecto:** `'indexed'` · **Valores:** `"indexed"`, `"classic"`, `"indexed_ctx"`, `"indexed_basic"`

Cómo ve cada página el agente de `explore()` si la llamada no pasa `observation`. `"indexed"`: los controles y los campos
numerados, con su ubicación sacada del DOM, también dentro de iframes y Shadow DOM; en los 9 portales del banco, 27 de 27
recetas buenas con qwen y con mimo. `"classic"`: la de antes, solo los controles de un `<form>` (38 % de recetas buenas
en 8 portales). `"indexed_ctx"` e `"indexed_basic"` existen para medir el aporte de cada parte. **Ejemplo:**
`Config(explore_observation="classic")`

### `corpus_dir`
**Por defecto:** `None` · **Valores:** `None` o una carpeta

Carpeta de un corpus de recetas ya resueltas: `explore` toma de ahí ejemplos para un portal nuevo y, si llega, agrega la
suya. **Ejemplo:** `Config(corpus_dir="recetas/corpus")`

### 11. Relevo humano

Ante un desafío que Talos no resuelve (un captcha, una verificación), la corrida puede pausar y dejar que una persona lo
resuelva sobre el mismo navegador de la cuenta. Apagado, la corrida falla como siempre.

### `human_handoff`
**Por defecto:** `None` · **Valores:** `None`, `"remote"`, `"window"`

`"remote"`: una página en `127.0.0.1` muestra el navegador de la cuenta y deja usarlo con ratón y teclado; sirve sin
ventana y en Docker. `"window"`: trae al frente la ventana del navegador (necesita `headless=Headless.VISIBLE`).
**Ejemplo:** `Config(human_handoff="remote")`

### `human_handoff_on_blocked`
**Por defecto:** `False` · **Valores:** `True`, `False`

Con `human_handoff`, si el `blocked_when` de la receta está visible, pide el relevo hasta que deje de verse en vez de
fallar de una vez. Viene apagado porque un freno por ráfaga no lo despeja una persona. **Ejemplo:**
`Config(human_handoff="remote", human_handoff_on_blocked=True)`

### `human_handoff_timeout_s`
**Por defecto:** `600.0` · **Valores:** segundos

Cuánto espera a la persona; vencido, la corrida da `ok=False`. **Ejemplo:**
`Config(human_handoff="remote", human_handoff_timeout_s=1800)`

### `human_handoff_host`
**Por defecto:** `'127.0.0.1'` · **Valores:** una IP o nombre

Dónde escucha la página del modo remoto. Dentro de Docker, `"0.0.0.0"`, publicando el puerto solo en `127.0.0.1` del
anfitrión; si no es loopback, avisa en el log. **Ejemplo:** `Config(human_handoff="remote", human_handoff_host="0.0.0.0")`

### `human_handoff_port`
**Por defecto:** `0` · **Valores:** puerto de `0` a `65535` (`0` = uno libre)

Puerto de esa página. Fíjelo para publicarlo desde Docker. **Ejemplo:**
`Config(human_handoff="remote", human_handoff_port=8765)`

### `human_handoff_allowed_hosts`
**Por defecto:** `[]` · **Valores:** lista de `"host:puerto"`

Valores de la cabecera `Host` que también se aceptan (contra DNS rebinding): el puerto que Docker publica en el
anfitrión. El primero es el de la URL del aviso. **Ejemplo:**
`Config(human_handoff="remote", human_handoff_port=8765, human_handoff_allowed_hosts=["127.0.0.1:9000"])`

### `on_handoff`
**Por defecto:** `None` · **Valores:** `None` o una función `f(aviso)`

Se llama al pedir un relevo con la URL (lleva el token), la identidad, el motivo y el vencimiento: para mandar el aviso
por correo o chat. **Ejemplo:** `Config(human_handoff="remote", on_handoff=lambda aviso: print(aviso.url))`

### 12. Evidencia y trazabilidad

### `evidence_dir`
**Por defecto:** `'.talos/evidence'` · **Valores:** una ruta

Carpeta de la evidencia de cada corrida: captura de pantalla, HTML y su `sha256` (y el WARC si se pide).
**Ejemplo:** `Config(evidence_dir="/datos/evidencia")`

### `trace`
**Por defecto:** `False` · **Valores:** `True`, `False`

Graba un trace de Playwright (capturas, DOM y fuentes) que se abre con `playwright show-trace <archivo>`. **Para qué:**
depurar una receta. **Ejemplo:** `Config(trace=True)`

### `provenance_ledger`
**Por defecto:** `None` · **Valores:** `None` o un archivo `.jsonl`

Registro encadenado de la evidencia, de solo agregar y verificable por un tercero (`talos verify-evidence`): borrar o
cambiar una entrada rompe la cadena. **Ejemplo:** `Config(provenance_ledger="evidencia/registro.jsonl")`

### `provenance_key`
**Por defecto:** `None` · **Valores:** `None` o una clave privada Ed25519 en PEM

Firma cada entrada del registro; sin clave la cadena igual detecta manipulación, pero no prueba quién la escribió. Se
genera con `talos provenance-key`. **Ejemplo:**
`Config(provenance_ledger="evidencia/registro.jsonl", provenance_key="talos_provenance_key.pem")`

### `provenance_tsa_url`
**Por defecto:** `None` · **Valores:** `None` o la URL de una TSA RFC 3161

Sello de tiempo de un tercero sobre la cabeza de la cadena, que ancla toda la evidencia anterior a una fecha
verificable. Sale por el proxy de la `Config`. Necesita el extra `[tsa]`. **Ejemplo:**
`Config(provenance_ledger="evidencia/registro.jsonl", provenance_tsa_url="https://freetsa.org/tsr")`

### `provenance_tsa_every`
**Por defecto:** `0` · **Valores:** entero `>= 0`

Sella solo cada N entradas; `0` sella solo cuando se pide (`talos.provenance.seal_timestamp`). Un fallo de la TSA no
tumba la corrida. **Ejemplo:** `Config(provenance_ledger="evidencia/registro.jsonl", provenance_tsa_url="https://freetsa.org/tsr", provenance_tsa_every=50)`

### `evidence_warc`
**Por defecto:** `False` · **Valores:** `True`, `False`

Además del cuerpo, guarda un WARC/1.1 con la petición y la respuesta (cabeceras y cuerpo), cuyo `sha256` entra en la
cadena. Necesita el extra `[warc]`. **Ejemplo:** `Config(evidence_warc=True)`

### `evidence_warc_secrets`
**Por defecto:** `False` · **Valores:** `True`, `False`

En ese WARC conserva los valores de `Cookie`, `Set-Cookie`, `Authorization` y `Proxy-Authorization`; si no, van
censurados. **Ejemplo:** `Config(evidence_warc=True, evidence_warc_secrets=True)`

### `evidence_warc_xhr`
**Por defecto:** `False` · **Valores:** `True`, `False`

Por la vía del navegador, el WARC lleva además las peticiones XHR y `fetch` de la página (reconstruidas, con las mismas
censuras y con topes de número y tamaño). **Ejemplo:** `Config(evidence_warc=True, evidence_warc_xhr=True)`

### `evidence_warc_raw`
**Por defecto:** `False` · **Valores:** `True`, `False`

Por la vía del navegador, Chromium sale por un proxy local que guarda los bytes crudos de cada intercambio HTTP/1.1 (con
la IP del servidor). La CA es efímera y solo la acepta ese Chromium; el proxy valida el certificado del servidor. Sin
HTTP/2. **Ejemplo:** `Config(evidence_warc=True, evidence_warc_raw=True)`

### `otel`
**Por defecto:** `False` · **Valores:** `True`, `False`

Trazas OpenTelemetry de `run_recipe`, cada paso y cada petición, sin datos sensibles. Necesita el extra `[otel]`;
apagado no importa nada ni cuesta nada. **Ejemplo:** `Config(otel=True)`

### 13. Sigilo

Talos usa Chromium estándar. Las opciones de sigilo son opcionales y reducen señales de automatización en sitios propios
o con permiso (véase `docs/DISENO.md`, sección 10). No resuelven desafíos antibots de servicio ni sirven para romper
protecciones de seguridad, y no prometen invisibilidad.

### `locale`
**Por defecto:** `'en-US'` · **Valores:** etiqueta BCP 47, p. ej. `"es-CO"` (`"es_CO"` no vale)

Idioma del navegador (`navigator.language` y `Accept-Language`). Fíjelo acorde a la geo del proxy. **Ejemplo:**
`Config(locale="es-CO")`

### `timezone`
**Por defecto:** `'UTC'` · **Valores:** zona IANA, p. ej. `"America/Bogota"`

Zona horaria del navegador; debe casar con el país del egreso. **Ejemplo:** `Config(timezone="America/Bogota")`

### `spoof_fingerprint`
**Por defecto:** `False` · **Valores:** `True`, `False`

Genera una huella de navegador coherente por identidad (plataforma, núcleos, memoria, idiomas, GPU de WebGL) y la alinea
con el agente de usuario, el tamaño y la pantalla. Límites medidos: el agente de usuario frente a `sec-ch-ua`, los
Workers con los valores reales, las señales de CDP sin patchright. **Ejemplo:** `Config(spoof_fingerprint=True)`

### `humanize`
**Por defecto:** `False` · **Valores:** `True`, `False`

Mueve el ratón por una curva antes de cada clic y teclea con cadencia humana en los pasos `mode='type'` (un `fill` normal
sigue siendo `fill`). Agrega latencia a propósito. **Ejemplo:** `Config(humanize=True)`

### `humanize_seed`
**Por defecto:** `None` · **Valores:** `None` o un entero

Semilla de esos movimientos: fija da siempre la misma trayectoria (pruebas); `None` usa la identidad más una sal al azar
por corrida. **Ejemplo:** `Config(humanize=True, humanize_seed=42)`

### 14. La propia `Config`

### `strict_config`
**Por defecto:** `False` · **Valores:** `True`, `False`

`False`: un valor sin sentido construye y avisa con `ConfigWarning`. `True`: es un `ValueError` que los lista todos.
**Para qué:** en producción, fallar al arrancar en vez de correr con un valor mal puesto. **Ejemplo:**
`Config(strict_config=True)`

## Modelos (LLM)

Talos funciona sin LLM; con uno, la extracción, la autorreparación, `explore`, `describe` y el enrutador de recetas van
más lejos. Se le pasa a `Talos`: `Talos(model=...)` para todo, o un modelo por tarea con `extract_model=` y
`captcha_model=`.

**`OpenAICompatModel(model, base_url, api_key="not-needed", ...)`**: cualquier endpoint compatible con OpenAI (Ollama,
vLLM, OpenRouter, DashScope, OpenAI). Necesita el extra `[vision]`.

| Opción | Por defecto | Qué hace |
|---|---|---|
| `temperature` | `0.0` | Temperatura. Si el endpoint la rechaza (p. ej. un modelo de razonamiento de OpenAI), la extracción se repite sin ella y lo recuerda |
| `extract_reasoning_effort` | `"none"` | Razonamiento al extraer, en `explore` y en el enrutador: `"none"` lo apaga (más rápido y, medido, mejor con herramientas); `"low"`, `"medium"`… lo encienden; `None` no manda el parámetro y decide el proveedor. Si el endpoint lo rechaza, se repite sin él |
| `extract_max_tokens` | `None` | Tope de tokens de la respuesta de extracción (`None` = el del proveedor). Si el endpoint pide `max_completion_tokens`, se renombra solo |
| `captcha_reasoning_effort` | `"none"` | Razonamiento al leer un captcha |
| `captcha_max_tokens` | `256` | Tope de tokens al leer un captcha |

```python
from talos.models.openai_compat import OpenAICompatModel
m = OpenAICompatModel("qwen2.5:7b-instruct", "http://localhost:11434/v1")            # Ollama local
m = OpenAICompatModel("gpt-5.6-terra", "https://api.openai.com/v1", api_key="...")   # OpenAI (Terra: sin medir)
m = OpenAICompatModel("qwen3.7-plus", "https://.../compatible-mode/v1", api_key="...", extract_reasoning_effort="low")
```

**`AnthropicModel(model="claude-opus-5-5", ...)`**: la API de Claude con el SDK oficial (extra `[anthropic]`). No acepta
`temperature`, y en Opus 5.5 el razonamiento no se puede apagar: se controla con `effort`.

| Opción | Por defecto | Qué hace |
|---|---|---|
| `effort` | `"low"` | Profundidad del razonamiento: `"low"`, `"medium"`, `"high"`, `"xhigh"`, `"max"`; `None` deja decidir a la API |
| `fallbacks` | `"default"` | Si el pedido se rechaza, la API lo reintenta del lado del servidor con otro modelo; `None` sin respaldo. Es una beta de la API de Claude: va también con `base_url`, así que con una pasarela o un proxy que no la admita pase `fallbacks=None` (la CLI ya lo hace cuando hay `TALOS_BASE_URL`) |
| `extract_max_tokens` | `16000` | Tope de tokens de la extracción |
| `captcha_max_tokens` | `1024` | Tope de tokens al leer un captcha |
| `min_tokens` | `1024` | Todo pedido usa al menos esto (el razonamiento gasta del mismo cupo) |
| `api_key`, `base_url`, `client` | `None` | Credenciales y cliente propio; sin `api_key`, la del entorno del SDK |

Una negativa o una respuesta cortada del modelo es una excepción (`ModelRefusalError`, `ModelTruncatedError`), nunca un
dato a medias.

## Opciones de cada llamada

Lo que se pasa en cada llamada manda sobre la `Config` de esa llamada. Las más usadas:

**`Talos.run_recipe(receta, query="", params=None, ...)`**

| Opción | Por defecto | Qué hace |
|---|---|---|
| `params` | `None` | Valores de los parámetros que declara la receta (`{"cedula": "123"}`) |
| `prefer_http` | `None` | `True` intenta la vía HTTP antes que el navegador; `None` = `Config.prefer_http` |
| `throttle` | `None` | Ritmo cortés por dominio; `None` = `Config.adaptive_throttle` |
| `identity` | `None` | Otra identidad (perfil) en lugar de la de la receta |
| `allow_mutation` | `True` | `False` bloquea escribir, hacer clic y enviar: una vista previa de solo lectura |
| `dry_run` | `False` | Corre sin enviar el paso `submit` |
| `submit_ledger` | `None` | Libro de envíos (una ruta): obligatorio en una receta de escritura; garantiza no enviar dos veces |
| `checkpoint_path`, `resume` | `None`, `False` | Guardar el avance y reanudar desde el último `goto` |
| `respect_robots` | `False` | Mira `robots.txt` antes de entrar |
| `item_budget_s` | `None` | Tiempo máximo por ítem: pasado, se corta el navegador de ese ítem (necesita `psutil`, extra `batch`; la imagen de Docker por defecto instala solo `fast`: sin él avisa en el log al arrancar y no mata nada) |
| `dlq`, `notify`, `require_alerting` | `None`, `None`, `False` | Cuarentena de ítems fallidos, aviso al terminar y exigir alguno de los dos en recetas de escritura |
| `change_store`, `change_ignore`, `change_log` | `None`, `()`, `None` | Detectar cambios en el registro entre corridas |
| `redact_pii` | `False` | Enmascara la consulta en lo que se guarda |

**`Talos.read(url, ...)`**: `formats=("markdown",)`, `main_content=True`, `include_links=True`,
`include_images=False`, `include_tags`/`exclude_tags`, `wait_for`, `scroll=0`, `prefer_http=True` (HTTP primero; si la
página es un shell vacío de JS, abre el navegador), `evidence=False`, `identity="default"`, `max_chars=0`, `timeout`,
`require_content=False`.

**`explore(objetivo, url, modelo, ...)`**: `observation` (`None` = `Config.explore_observation`), `allow_mutation=False`
(solo lectura), `max_steps=12`, `params`, `identity`, `max_scrolls=6`, `site_manual` (el mapa de `survey`),
`manual_use="prompt"`, `name`.

**`survey(url, ...)`**: `max_pages=30`, `max_depth=2`, `submit_search=False` con `params`, `respect_robots=True`,
`ocultar` (textos que no deben quedar en el mapa, p. ej. el nombre de la cuenta), `model` (resumen opcional). Recorre
un solo host: el de la página de inicio tras su redirección; un enlace que redirige a otro host queda en `skipped`
(«otro host») y un formulario que envía a otro host no recibe los `params` (`tests/test_survey_redireccion.py`).

**`SessionHost(nombre, ...)`** (o `tb.account(nombre, ...)`): `reject_foreign_context=True` (encendido) rechaza con
`ForeignContextError` un `lease(ctx)`, `ensure_login(ctx)` o `adopt_session(ctx)` cuyo contexto `TalosBrowser` abrió
para otra identidad: ni el nombre de la cuenta, ni uno de sus puestos `<cuenta>#s<i>`, ni un worker `<cuenta>#w<n>` de
`run_concurrent`; un contexto sin marca (Playwright propio) lo marca la primera cuenta que lo usa, justo antes de
ponerle o leerle la sesión, y otra después da el mismo error (un préstamo o un inicio que vence esperando no marca); y
una cuenta cuyo nombre acaba así (`cuenta-a#w1`) no se crea (`ValueError`). La marca vive en el objeto de Python; con
`Config.account_browser_mark=True` (`browser_mark=True`) va también en el navegador y la ve otra conexión CDP. **Para qué:** que la sesión
de una cuenta no quede en el perfil de otra. Para cambiar de cuenta en el mismo navegador, un contexto nuevo.
**Ejemplo:** `tb.account("cuenta_a", check_url=..., login_when=..., reject_foreign_context=False)` vuelve a lo de antes.

**`ProxyPool(endpoints, pins_path=..., ...)`**: `hide_identities=False` (opt-in) guarda en `pins_path` cada identidad
con su alias (`h_` + HMAC-SHA256 con la sal `.talos_names` de la carpeta del archivo, sellada con `seal_key` o
`TALOS_SEAL_KEY` si hay) en vez de en claro. Un archivo en claro se sigue leyendo y se reescribe al abrirlo, con los
mismos endpoints. Todos los procesos que comparten `pins_path` deben usar el mismo valor. **Para qué:** que una
identidad que es un correo no quede en el disco. **Ejemplo:** `ProxyPool(eps, pins_path="pins.json",
hide_identities=True)`.

La lista completa de opciones de cada símbolo público, generada desde el código, está en `docs/configurables.md`
(«Opciones de la API pública»).

## Variables de entorno

| Variable | Qué hace | Ejemplo |
|---|---|---|
| `TALOS_SEAL_KEY` | Clave de sellado (base64 de 32 bytes) si `Config.seal_key` no la da | `TALOS_SEAL_KEY=$(cat clave.b64)` |
| `TALOS_SEAL_KEY_FILE` | Archivo con esa clave, p. ej. un secreto de Docker. Si falta el archivo es un error, no se cae al claro | `TALOS_SEAL_KEY_FILE=/run/secrets/talos_key` |
| `TALOS_DPAPI_REJECT_V1` | Windows. Por defecto (sin la variable) un `.talos_session`, `.talos_account` o una entrada de `http_cache` cifrados con el DPAPI de antes de g3 (`TSC1D`, sin atar a la identidad) no se abren, como los de otra identidad: hay que volver a iniciar sesión y el siguiente guardado los ata. `0`/`false`/`no`/`off` los lee y los reescribe atados (migración consciente: se acepta la copia de otra cuenta que esté en la carpeta en ese momento). Alternativa de una vez: `talos migrate-dpapi <storage_dir>` | `TALOS_DPAPI_REJECT_V1=0` |
| `TALOS_DEBUG` | La CLI (`talos ...`) muestra el traceback completo en vez de una línea de error (receta mala, archivo que no existe, error de navegación) | `TALOS_DEBUG=1` (también `true`, `yes`, `on`; `0` no lo activa) |
| `TALOS_DRIVER` | `playwright` lo usa aunque patchright esté instalado; `patchright` lo exige; vacío o `auto` = patchright si está | `TALOS_DRIVER=playwright` |
| `TALOS_BROWSER_CHANNEL` | Usa un navegador instalado (`chrome`, `msedge`) en vez del Chromium de Playwright | `TALOS_BROWSER_CHANNEL=chrome` |
| `TALOS_HTTP_CLIENT` | Fuerza el cliente HTTP: `httpx` o `curl_cffi` (por defecto curl_cffi si está) | `TALOS_HTTP_CLIENT=httpx` |
| `TALOS_REGEX_TIMEOUT_S` | Plazo en segundos para aplicar un `Field.pattern` o un `param_patterns` costoso en un proceso aparte (2 por defecto); `0`: sin plazo, en el proceso, como antes | `TALOS_REGEX_TIMEOUT_S=5` |
| `TALOS_NETGUARD_PROXY_DNS` | `1`: con la guarda SSRF y un proxy, el proxy resuelve el nombre (ver `block_private_proxy_dns`) | `TALOS_NETGUARD_PROXY_DNS=1` |
| `TALOS_MODEL` | Modelo del LLM de la CLI. Por tarea: `TALOS_EXPLORE_MODEL`, `TALOS_DESCRIBE_MODEL` (igual con `_BASE_URL`, `_API_KEY`, `_PROVIDER`, `_REASONING_EFFORT`) | `TALOS_MODEL=qwen3.7-plus` |
| `TALOS_BASE_URL` | URL compatible con OpenAI del LLM de la CLI | `TALOS_BASE_URL=http://localhost:11434/v1` |
| `TALOS_API_KEY` | Clave del LLM de la CLI (si falta, `FIREWORKS_API_KEY`) | `TALOS_API_KEY=...` |
| `TALOS_PROVIDER` | `openai` (cualquier endpoint compatible) o `anthropic` (API de Claude) | `TALOS_PROVIDER=anthropic` |
| `TALOS_REASONING_EFFORT` | Razonamiento del LLM de la CLI: sin la variable va apagado (`none`); `provider` no lo manda; `low`… lo enciende | `TALOS_REASONING_EFFORT=low` |
| `TALOS_MCP_RECIPES` | Carpeta de recetas del servidor MCP (por defecto `recipes`) | `TALOS_MCP_RECIPES=/datos/recetas` |
| `TALOS_USE_DETECTOR` | `0`/`false`/`off` apaga el detector de objetos del grid de reCAPTCHA (cae al modelo de visión) | `TALOS_USE_DETECTOR=0` |
| `TALOS_DETECTOR_MODEL` | Modelo YOLOX del detector (por defecto `yolox_s`) | `TALOS_DETECTOR_MODEL=yolox_m` |
| `TALOS_DETECTOR_WEIGHTS` | Ruta a un `.onnx` propio para el detector | `TALOS_DETECTOR_WEIGHTS=/modelos/det.onnx` |
| `TALOS_WEIGHTS_DIR` | Carpeta de los pesos del detector | `TALOS_WEIGHTS_DIR=/modelos` |

En la imagen de Docker además: `TALOS_XVFB=0` no levanta Xvfb (con `Headless.NEW` u `OLD` no hace falta) y
`TALOS_XVFB_AUTH=0` le quita la cookie (`docs/docker-multicuenta.md`). Del entorno estándar, el cliente httpx respeta
`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` y `NO_PROXY`.

## CLI

`talos <subcomando> --help` muestra todas las opciones. Resumen:

| Subcomando | Qué hace | Ejemplo |
|---|---|---|
| `run` | Corre una receta JSON. `--handoff remote` pide relevo humano ante un desafío; `--save` escribe lo aprendido en la receta | `talos run receta.json --query 123 --param anio=2026` |
| `record` | Graba una consulta hecha a mano (Alt+clic marca un dato) y emite la receta | `talos record https://sitio.ejemplo consulta --out receta.json` |
| `explore` | Un agente con LLM busca el objetivo y emite la receta (solo lectura salvo `--allow-mutation`) | `talos explore https://sitio.ejemplo "estado del trámite {radicado}" --param radicado=1` |
| `survey` | Mapea un sitio (páginas, formularios, peticiones) sin guardar datos; el mapa sirve a `explore --manual` | `talos survey https://sitio.ejemplo --out mapa.json` |
| `describe` | Propone con el LLM la descripción de una receta y de sus parámetros (`--write` la guarda) | `talos describe receta.json --write` |
| `inspect` | Inspecciona una URL | `talos inspect https://sitio.ejemplo` |
| `draft` | Redacta el borrador de un `Source` en Python | `talos draft https://sitio.ejemplo MiFuente --out fuente.py` |
| `sources` | Lista las fuentes incluidas | `talos sources` |
| `login` | Abre un perfil con ventana para iniciar sesión a mano | `talos login cuenta_a --url https://sitio.ejemplo/login` |
| `export-profile` | Empaqueta el perfil de una identidad en un `.zip` (`--include-session` lleva las cookies de sesión: trátelo como una contraseña) | `talos export-profile cuenta_a perfil.zip` |
| `import-profile` | Restaura un perfil desde un `.zip` | `talos import-profile cuenta_a perfil.zip` |
| `migrate-dpapi` | Ata a su carpeta las sesiones guardadas en el formato DPAPI de antes (`TSC1D`, que ya no abre por defecto); solo si esas carpetas son tuyas. Con `Config.hide_identity`, `--identity` y `--hide-identity` | `talos migrate-dpapi ./perfiles --identity cuenta_a` |
| `mcp` | Servidor MCP por stdio (extra `[mcp]`): `read`, `run_recipe`, `list_recipes`; `--tool-per-recipe` da una herramienta por receta; solo lectura salvo `--allow-write`; guarda SSRF encendida salvo `--allow-private` | `talos mcp --recipes-dir recetas --tool-per-recipe` |
| `verify-evidence` | Verifica un registro de evidencia (cadena, firmas y sellos de tiempo) | `talos verify-evidence registro.jsonl --pubkey <b64>` |
| `provenance-key` | Genera un par Ed25519 para firmar la evidencia | `talos provenance-key --out clave.pem` |
