# Lo configurable de Talos (lista viva)

Lista de todo lo que se puede configurar en Talos, para no pasar nada por alto al redactar la guía. Arriba van las
notas a mano: decisiones, combinaciones que hay que explicar y lo que falta decidir. Abajo, las tablas que se generan
desde el código con `python docs/generar_configurables.py`: campos de `Config`, variables de entorno, CLI y opciones
de la API pública, cada una con «¿lo nombra la guía?». `tests/test_configurables_doc.py` falla si las tablas no
están al día. Cuando se agrega una opción nueva: regenerar y, si hace falta, sumar una nota aquí.

## Notas a mano

### Encendido por defecto

Casi todo es opt-in: el flag apagado deja el comportamiento idéntico. Lo que actúa por defecto:

| Qué | Desde | Por qué |
|---|---|---|
| `learn_transport=True` | antes de 0.2.0 | Aprende el XHR que trae el dato; no cambia la ruta si no hay `prefer_http` |
| `ground_llm=True` | antes de 0.2.0 | RN-02: un valor del LLM solo vale si aparece en el texto |
| `clean_browser_metrics=True` | 2026-10-21 | Los `BrowserMetrics/*.pma` (4 MiB por lanzamiento con ventana) no son datos de la sesión |
| `profile_cache_max_mb=64` | 2026-10-21 | La caché nativa sirve, pero con tope: al cerrar, si pasa de 64 MiB, se borra entera |
| `browser_env_scrub` (clave de sellado y API keys) | 2026-10-21, t21 (arreglo de seguridad) | Sin él, cada proceso de Chromium llevaba `TALOS_SEAL_KEY` en su memoria (medido en Linux); `()` lo apaga |
| `TALOS_XVFB_AUTH` (imagen de Docker) | 2026-10-21, t21 (arreglo de seguridad) | El Xvfb del entrypoint pide cookie: otro contenedor con la red compartida se conectaba sin ella; `0` lo apaga |
| `resource_cache=True` (alcance `identity`) | 2026-10-21 | Prefiere inyectar la información aunque cueste milisegundos (73 ms nativa frente a 249 ms inyectada con un navegador); por identidad para que varias cuentas del mismo sitio no se vean entre sí. `resource_cache=None` la apaga. Modo por defecto `"auto"` desde 2026-10-22: se inyecta solo donde Talos ya pone otra ruta o con patchright; `resource_cache_mode="always"` la inyecta en todo contexto |
| `heal_fingerprint=True` | 2026-10-22 | Autorreparación sin LLM: huella de pasos y campos escalares; textos cambiados 62 % → 100 % y estructura 100 % en el banco del agente; `False` = como antes |
| `heal_fingerprint_lists=True` | 2026-10-23 | Huella de los campos `many` y los grupos: portal `paginada`, `ids` 0/30 → 30/30, los otros 6 portales idénticos; sin costo mientras el selector dé filas. Necesita `heal_fingerprint`; `False` = como antes |
| `heal_frame=True` | 2026-10-23 | Cura el `<iframe>` que cambia de id: portal `iframe`, `ids` 0/60 → 60/60 (agente) y 0/10 → 10/10 (grabada); sin iframes, nada cambia. Cuesta una comprobación del iframe por paso o grupo de campos con `frame`; `False` = como antes |
| `explore_observation="indexed"` | 2026-10-23 | En los 9 portales del banco, 27 de 27 recetas buenas con qwen y con mimo (100 % [88-100]); la clásica, medida antes con 8 portales, 38 % [21-57]. `"classic"` vuelve a la de antes; `explore(observation=...)` manda sobre el `Config` |

### Combinaciones que la guía tiene que explicar

- **Caché: tres mecanismos.**
  - `clean_profile_cache=True` borra siempre la caché nativa y manda sobre el tope.
  - Si no, `profile_cache_max_mb` la borra solo al pasar el tope.
  - `resource_cache` es otra caché, la de Talos. Viene encendida en modo `"auto"`: solo se inyecta donde Talos ya pone una
    ruta en el contexto (`block_resources`, la guarda de red) o con patchright. Mientras hay una ruta, Chromium no usa la suya.
  - Hoy la guía lo cuenta en las filas de cada flag y en «Caché de recursos».
- **Datos por navegador o generales.**
  - Cada identidad tiene su perfil: cookies, storage y caché nativa separadas. Eso es siempre así.
  - La caché inyectada es por identidad por defecto (`resource_cache_scope="identity"`); es general con `"shared"`.
  - Con `"identity"` va dentro del perfil y es privada, como las cookies. `profile_cache_max_mb` no la cuenta.
  - La RAM caliente (`resource_cache_ram_mb`) es una sola por proceso en los dos casos, con claves separadas por
    carpeta: nada se cruza entre identidades con `identity`.
- **Sesión persistente.** `persist_session_cookies` + `session_cookies_max_age_s`.
- **Relevo humano.** `human_handoff` (`"remote"`/`"window"`) + `human_handoff_timeout_s`, `human_handoff_host`,
  `human_handoff_port`, `human_handoff_allowed_hosts` y `on_handoff`. Apagado, nada cambia. En Docker: host `0.0.0.0`,
  puerto fijo y publicado solo en `127.0.0.1`; si el puerto del host es otro, va en `human_handoff_allowed_hosts`
  (`docs/docker-multicuenta.md`, «Resolver un desafío a mano»).
- **Recursos.** `Config.lean()` (headless-shell) ignora `--disk-cache-size`. El tope de Talos (`profile_cache_max_mb`)
  sí vale ahí, porque mide la carpeta al cerrar.

### Del entorno que Talos respeta (no son `TALOS_*`)

- `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` y `NO_PROXY`: el cliente httpx los sigue respetando con la guarda SSRF
  puesta (`talos/http.py`, `_mounts_entorno`).
- `LOCALAPPDATA` (Windows) y `XDG_CACHE_HOME` (Linux): dónde van los pesos del detector si la carpeta del paquete es de
  solo lectura.

### De las pruebas y evaluaciones (no de la librería)

- `RUN_DETECTOR_EVAL=1`: evalúa el detector ONNX en local, sin gastar tokens.
- `RUN_COCO_FETCH=1`: descarga imágenes de COCO para esa evaluación.
- `RUN_VISION_EVAL=1`: evalúa el modelo de visión. **Gasta tokens.** Lo acompañan `TALOS_VISION_MODEL`,
  `TALOS_VISION_BASE`, `TALOS_EVAL_CACHE` y `FIREWORKS_API_KEY`.

## Tablas generadas

No editar a mano entre las marcas: `python docs/generar_configurables.py` las reescribe.

<!-- generado:inicio -->
### `Config` (105 campos)

| Campo | Default | Sección de la guía | Qué hace (comentario de `talos/config.py`) |
|---|---|---|---|
| `headless` | `Headless.INVISIBLE` | Sigilo: qué hay y sus límites medidos |  |
| `storage_dir` | `'.talos/profiles'` | Sesión e identidad | sesiones persistentes por identidad |
| `evidence_dir` | `'.talos/evidence'` | Evidencia y provenance | screenshots + hash (prueba legal) |
| `locale` | `'en-US'` | Sigilo: qué hay y sus límites medidos | neutral por defecto (librería general); fíjalo a la geo de tu proxy |
| `timezone` | `'UTC'` | Sigilo: qué hay y sus límites medidos | coherencia de fingerprint: locale + timezone deben casar con el egreso |
| `viewport` | `(1920, 1080)` | Navegador |  |
| `nav_timeout_ms` | `30000` | Navegador |  |
| `wait_frame_navigation` | `True` | Navegador | un click/press DENTRO de un iframe que lo hace navegar espera a que el documento nuevo del iframe cargue (click() de Playwright no espera la navegación de un iframe; sin esto la escalera leía el documento viejo). |
| `wait_click_xhr` | `True` | Navegador | un click/press que dispara XHR/fetch (SPA) espera a que esas respuestas terminen antes del paso siguiente y de la extracción (click() no las espera: el dato salía None). |
| `proxy` | `None` | Sigilo: qué hay y sus límites medidos | "http://user:pass@host:port" (credenciales con %-escape; Chromium las recibe aparte). |
| `require_proxy` | `False` | Sigilo: qué hay y sus límites medidos | egreso HTTP sin proxy → fail-closed (no IP directa). |
| `min_delay_ms` | `400` | Navegador | throttling cortés (anti-burst) |
| `max_delay_ms` | `1500` | Navegador |  |
| `extra_args` | `[]` | Navegador |  |
| `merge_disable_features` | `True` | Navegador | por defecto: UN solo ``--disable-features=`` (y ``--enable-features=`` si hay) con la unión de la lista de Playwright + la de Talos + las de ``extra_args``. |
| `trace` | `False` | Evidencia y provenance | Playwright tracing → .zip abrible en el trace viewer (`playwright show-trace <archivo>`); depuración de recetas |
| `learn_transport` | `True` | Velocidad | velocidad: en un run de navegador OK, aprende el XHR que trae el dato y lo cachea (recipe.transport) para reejecutarlo SIN navegador después. |
| `embedded_json` | `False` | Navegador | velocidad (opt-in): si la página trae el dato en JSON dentro del HTML (JSON-LD, __NEXT_DATA__, window.__X__ = {...}), la corrida de navegador aprende la ruta (recipe.embedded) y con ``prefer_http`` un GET la reutiliza si… |
| `learn_structural_selectors` | `False` | Velocidad | escalera (opt-in): si el LLM halló un valor sin ancla de texto ni id estable, aprender una ruta tag:nth-of-type para no re-pagar el LLM. |
| `ground_llm` | `True` | Navegador | RN-02: un valor del peldaño LLM solo se acepta si aparece en el texto visible de la página (normalizado). |
| `prefer_http` | `False` | CORRER la receta | velocidad (opt-in): ``run()`` intenta primero la vía HTTP (el transporte aprendido y el fast-path) y solo lanza Chromium si no aplica. |
| `adaptive_throttle` | `False` | Velocidad | velocidad L2 (opt-in): el retardo humano se paga por dominio SOLO según el riesgo observado (bloqueo/captcha lo suben; cada petición limpia lo baja). |
| `throttle_floor_ms` | `0` | Velocidad | piso rápido cuando el riesgo del dominio es 0 (adaptativo) |
| `throttle_initial_risk` | `1.0` | Velocidad | riesgo inicial por dominio: 1.0 = arranca cortés y gana velocidad con historial limpio; bájalo para ser más agresivo |
| `block_resources` | `()` | Velocidad | velocidad L3: tipos de recurso a NO descargar cuando solo se quiere el dato, p.ej. |
| `identity_wait_s` | `0.0` | Sesión e identidad | candado de perfil: si OTRO navegador (hilo o proceso) tiene la identidad abierta, cuánto esperar antes de ProfileInUseError. |
| `identity_fair_wait` | `False` | Sesión e identidad | opt-in: con identity_wait_s, el perfil se reparte por turno FIFO entre hilos y procesos (ProfileLock.acquire(fair=True)): el que suelta y vuelve a pedir no se cuela. |
| `strict_locators` | `False` | Sesión e identidad | opt-in (RN-02): si tras preferir la coincidencia exacta y la firma cacheada del paso siguen VARIOS elementos candidatos, el paso se abstiene (error que nombra las candidatas) en vez de actuar sobre .first; y la firma cac… |
| `heal_fingerprint` | `True` | Sesión e identidad | ENCENDIDO por defecto desde 2026-10-22 (False = como antes). |
| `heal_fingerprint_lists` | `True` | Sesión e identidad | ENCENDIDO por defecto desde 2026-10-23 (False = como antes). |
| `heal_label_strict` | `True` | Sesión e identidad | ENCENDIDO por defecto (2026-10-24; False = como antes). |
| `heal_fingerprint_text` | `'plain'` | Sesión e identidad | qué se guarda del TEXTO visible en la huella (hasta 40 caracteres de enlaces y botones, p. |
| `learned_state` | `'identity'` | Sesión e identidad | DÓNDE se guarda lo que aprende una receta al correr (selector cacheado, huella, frame hallado, paginación, transporte): el runner nunca escribe la receta. |
| `heal_deep_enum` | `False` | Sesión e identidad | opt-in: la lista de elementos que ve el LLM al autorrepararse atraviesa Shadow DOM abierto, sirve con iframes y lista también los que no tienen id/name/testid/aria-label (rol+nombre o nth). |
| `strict_guards` | `True` | Navegador | ENCENDIDO por defecto (2026-10-24; False = como antes). |
| `kv_ambiguous_none` | `True` | Navegador | ENCENDIDO por defecto (2026-10-24; False = como antes). |
| `kv_short_keys_none` | `True` | Navegador | ENCENDIDO por defecto (2026-10-24; False = como antes). |
| `heal_frame` | `True` | Sesión e identidad | ENCENDIDO por defecto desde 2026-10-23 (False = como antes). |
| `verify_llm_heal` | `False` | Sesión e identidad | opt-in (RN-02): un selector que propuso el LLM al autorrepararse (source 'healed') solo se acepta si pasa una verificación barata y determinista: tipo compatible con la acción (fill->texto, select->select/combobox, click… |
| `ground_llm_evidence` | `False` | Sesión e identidad | opt-in (RN-02): el peldaño LLM de la extracción pide por campo {"value","evidence"} y solo acepta el valor si la cita existe en el texto visible, contiene el valor y, en ella o en su línea/bloque, aparece la etiqueta o u… |
| `llm_compact_schema` | `True` | Sesión e identidad | por defecto: el peldaño LLM de la extracción manda el schema al modelo en forma COMPACTA (menos tokens de entrada; ver docs/DISENO.md §3.3). |
| `persist_session_cookies` | `False` | Sesión e identidad | opt-in: guarda al cerrar (y en TalosBrowser.save_session) las cookies de SESIÓN completas en el perfil (DPAPI en Windows, 0600 en POSIX) y las repone al reabrir, antes de navegar. |
| `session_cookies_max_age_s` | `43200` | Sesión e identidad | no reponer una cookie de sesión cuyo valor lleva más que esto (una sesión SSO típica dura 8-10 h; más vieja casi seguro murió en el servidor). |
| `site_cookies` | `[]` | Sesión e identidad | opt-in: cookies de TU sitio ({"name", "value", "url"} o "domain") que Talos manda solo a ese sitio, en el navegador y por HTTP, para que una regla del WAF o el backend lo dejen pasar sin captcha (talos.sitecookies). |
| `seal_key` | `None` | Sesión e identidad | clave de sellado sin DPAPI (base64 de 32 bytes, o los 32 bytes): AES-256-GCM para .talos_session, .talos_account y http_cache (talos.seal). |
| `seal_profile` | `False` | Sesión e identidad | opt-in, fuera de Windows: el perfil de Chromium queda en disco solo como <perfil>/.talos_profile, sellado con la clave de sellado (sin clave → SealKeyError), y en claro solo en RAM (tmpfs) mientras el navegador está abie… |
| `seal_profile_dir` | `None` | Sesión e identidad | carpeta en RAM del perfil abierto con seal_profile. |
| `hide_identity` | `False` | Sesión e identidad | opt-in: la carpeta del perfil de cada identidad se llama h_<HMAC de la identidad> (sal en <storage_dir>/.talos_names, sellada si hay clave) y los logs de Talos muestran ese alias, no la identidad (talos.identityalias). |
| `graceful_signals` | `True` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | True: con el navegador arrancado en el hilo principal, Ctrl+C y SIGTERM (docker stop) cierran en orden: se guardan las cookies, se sella el perfil, se cierra Chromium y se sale (KeyboardInterrupt; SIGTERM → código 143). |
| `reuse_driver` | `False` | Velocidad | velocidad (opt-in): el driver de Playwright (proceso node, ≈0,6 s) se lanza una vez POR HILO y los TalosBrowser.start() siguientes lo reusan; stop() lo suelta sin detenerlo. |
| `browser_model` | `'persistent'` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | recursos (opt-in): "persistent" (defecto) = un driver de Playwright (node) por TalosBrowser/hilo, como siempre. |
| `shared_contexts_per_browser` | `4` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | browser_model="shared": contextos abiertos a la vez por Chromium; al llenarse todos se lanza otro. |
| `chromium_sandbox` | `False` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | seguridad (opt-in): el sandbox de Chromium. |
| `browser_env_scrub` | `('TALOS_SEAL_KEY', 'TALOS_SEAL_KEY_FILE', 'TALOS_API_KEY', 'FIREWORKS_API_KEY')` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | seguridad (por defecto): variables de entorno (nombre exacto o patrón fnmatch, p. |
| `low_end_device_mode` | `False` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | recursos (opt-in): añade ``--enable-low-end-device-mode`` (−11 % de USS medido: menos cachés/decodificación). |
| `kill_on_close` | `False` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | recursos (opt-in): si Python muere a la fuerza, el árbol del navegador muere. |
| `memory_limit_mb` | `None` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | recursos (opt-in): tope de memoria del árbol del navegador (driver + Chromium, no Python) en MB; implica ``kill_on_close``. |
| `cdp_url` | `None` | Navegador | conexión a un Chrome YA ABIERTO (opt-in), p.ej. |
| `cdp_allow_remote` | `False` | Navegador | sin esto ``cdp_url`` solo admite 127.0.0.1/localhost/::1 (CDP da control total del navegador: un host remoto es otro dueño). |
| `block_private_networks` | `False` | Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico) | guarda SSRF (opt-in; ver talos.netguard): read, fast-path y navegador no salen a loopback/privadas/link-local/CGNAT/ULA/ reservadas (todas las IP del DNS, cada salto). |
| `block_private_proxy_dns` | `False` | Navegador | con la guarda y un proxy de salida, que el PROXY resuelva el nombre (para uno que niega CONNECT a una IP); el rebinding en su DNS queda abierto. |
| `private_network_allow` | `()` | Navegador | hosts exentos de esa guarda (nombre exacto; p.ej. |
| `upload_any_path` | `False` | Navegador | True: un ``upload`` acepta cualquier ruta que escriba la receta (absoluta, con '..', oculta, dentro de los perfiles), como antes. |
| `goto_any_scheme` | `False` | Navegador | True: un ``goto`` de receta o del LLM de ``explore`` navega a cualquier esquema (``file:``, ``view-source:``, ``chrome:``…), como antes. |
| `fail_on_http_error` | `True` | Navegador | True: un ``goto`` de receta que recibe 5xx o 401/403/407/429 falla el paso (RN-02: la página de error no es el dato; antes un selector que casaba con su <h1> daba ok=True). |
| `http_cache` | `None` | Sesión e identidad | opt-in: GET condicional (ETag/Last-Modified) en la vía HTTP (read, fast-path, make_fetcher). |
| `http_max_body_mb` | `64` | Sesión e identidad | por defecto desde 2026-10-24: tope del cuerpo YA descomprimido de cada salto en la vía HTTP sin navegador (fast-path, JSON embebido, read). |
| `http_strict_decoding` | `True` | Sesión e identidad | por defecto desde 2026-10-24: un Content-Encoding desconocido o un gzip/deflate truncado dan ContentDecodingError con los dos clientes (httpx entregaba los bytes crudos o el cuerpo a medias; con curl_cffi descomprime Pyt… |
| `read_denoise` | `False` | Sesión e identidad | opt-in: read()/to_markdown hacen una segunda pasada sin los bloques de comentarios/«relacionados» de dentro de <main>; se adopta solo si no se pierde contenido. |
| `render_predictor` | `False` | Sesión e identidad | opt-in: recuerda por (host, patrón de ruta) si el intento HTTP de read()/fast-path falló y, con historia, salta directo al navegador (muestreo 10 % para re-verificar). |
| `cdp_default_context` | `False` | Navegador | False (defecto) = contexto NUEVO aislado (no ve las cookies del navegador ajeno; se cierra al terminar). |
| `account_browser_mark` | `False` | Navegador | opt-in: la cuenta (TalosBrowser.account) deja su marca también en el navegador (cookie en talos-cuenta.invalid, que no sale a la red) y la lee al comprobar: otra conexión CDP al mismo navegador ve su contexto como ajeno.… |
| `clean_browser_metrics` | `True` | Sesión e identidad | higiene (por defecto desde 2026-10-21): Chrome con ventana (INVISIBLE/VISIBLE) deja en el perfil un ``BrowserMetrics/BrowserMetrics-<pid>.pma`` de 4 MiB por lanzamiento que nunca borra (medido: 50 lanzamientos = 50 archi… |
| `clean_profile_cache` | `False` | Sesión e identidad | higiene (opt-in): borra la caché HTTP/código/GPU del perfil (``Default/Cache``, ``Code Cache``, ``GPUCache``) al cerrar el contexto. |
| `profile_cache_max_mb` | `64` | Sesión e identidad | tope de esa misma caché (por defecto desde 2026-10-21): al cerrar el contexto, si pasa de este tamaño se borra entera (la sesión no se toca); por debajo se conserva y la próxima visita la usa. |
| `resource_cache` | `True` | Caché de recursos (`resource_cache`, encendida por defecto) | caché de subrecursos INYECTADA por Talos (talos.resourcecache), ENCENDIDA por defecto desde 2026-10-21: script/css/imagen/ fuente se sirven con route.fulfill desde RAM caliente o disco, con tope LRU. |
| `resource_cache_scope` | `'identity'` | Caché de recursos (`resource_cache`, encendida por defecto) | "identity" (por defecto): una por identidad dentro de su perfil (como sus cookies), tope por identidad; con varias cuentas en el mismo sitio, lo de A no se sirve a B. |
| `resource_cache_mode` | `'auto'` | Caché de recursos (`resource_cache`, encendida por defecto) | cuándo se inyecta (con la caché encendida): "auto" (defecto desde 2026-10-22) = solo donde Talos ya pone otra ruta (block_resources, block_private_networks) o con patchright, porque con una ruta Playwright deja a Chromiu… |
| `resource_cache_max_mb` | `64` | Caché de recursos (`resource_cache`, encendida por defecto) | tope del disco (global con shared, por identidad con identity) |
| `resource_cache_ram_mb` | `16` | Caché de recursos (`resource_cache`, encendida por defecto) | tope de la RAM caliente: UNO por proceso para todas las cachés y navegadores. |
| `provenance_ledger` | `None` | Evidencia y provenance | provenance grado-tribunal: registro JSONL ENCADENADO de evidencia (append-only, verificable por un tercero). |
| `provenance_key` | `None` | Evidencia y provenance | clave privada Ed25519 (PEM) para FIRMAR la evidencia; None = cadena sin firma (igual detecta manipulación, pero no autoría). |
| `provenance_tsa_url` | `None` | Evidencia y provenance | sello de tiempo RFC 3161 (opt-in, extra [tsa]): URL de la TSA; fuera del repr (puede llevar usuario:clave@). |
| `provenance_tsa_every` | `0` | Evidencia y provenance | sellar solo cada N entradas de evidencia (0 = solo a pedido, talos.provenance.seal_timestamp). |
| `evidence_warc` | `False` | Evidencia y provenance | vía HTTP (fast-path): además del cuerpo, un WARC/1.1 con la petición y la respuesta (cabeceras y cuerpo) cuyo sha256 se sella en la cadena (extra [warc]). |
| `evidence_warc_secrets` | `False` | Evidencia y provenance | en ese WARC, conservar los VALORES de Cookie/Set-Cookie/ Authorization/Proxy-Authorization. |
| `evidence_warc_xhr` | `False` | Navegador | con evidence_warc y la vía del navegador: además los XHR/fetch de la página (reconstruidos, mismas censuras; topes de número y tamaño en talos.warc; sin cuerpo y con aviso si no caben). |
| `evidence_warc_raw` | `False` | Navegador | con evidence_warc y la vía del navegador: el navegador sale por un proxy MITM local (talos.mitm; CA efímera aceptada solo por ESE Chromium; valida el certificado del servidor) y el WARC lleva los bytes CRUDOS de cada int… |
| `secret_params` | `()` | Evidencia y provenance | opt-in: nombres de parámetros de receta cuyo valor es secreto (p.ej. |
| `host_gate` | `False` | Sesión e identidad | opt-in (caso 07): alto compartido por grupo de hosts ante un freno del servidor (403/429/503, Retry-After): el runner, la vía HTTP y el navegador esperan y reanudan con UNA petición de prueba. |
| `otel` | `False` | Evidencia y provenance | opt-in: spans OpenTelemetry run_recipe → paso → fetch (extra [otel]; sin datos sensibles, ver talos.otel). |
| `spoof_fingerprint` | `False` | Sigilo: qué hay y sus límites medidos | sigilo (opt-in): genera un fingerprint COHERENTE por identidad (talos.fingerprint.generate) y sincroniza las señales del runtime (navigator.platform/hardwareConcurrency/ deviceMemory/languages + GPU WebGL) con el UA vía… |
| `humanize` | `False` | Sigilo: qué hay y sus límites medidos | sigilo conductual (opt-in, en el runner): trayectoria de ratón de talos.human (Bézier + jitter) antes de cada clic, y cadencia humana al teclear SOLO en pasos mode='type' (un FILL normal sigue siendo fill). |
| `humanize_seed` | `None` | Sigilo: qué hay y sus límites medidos | semilla de la humanización: fija = misma trayectoria siempre; None = identidad + un salt aleatorio por corrida. |
| `parallel_workers` | `0` | Velocidad | 0 = lote SERIAL (comportamiento actual); >0 activa el ejecutor por hilos talos.concurrent.ParallelBatch (un Chromium por hilo). |
| `corpus_dir` | `None` | Autoría de recetas | None = off. Directorio del CORPUS de recetas resueltas (talos.corpus.RecipeCorpus): prior/few-shot para autorar un portal nuevo casi sin ejemplos. |
| `explore_observation` | `'indexed'` | Autoría de recetas | ENCENDIDO por defecto desde 2026-10-23: cómo ve la página el agente de explore() si la llamada no pasa ``observation``. |
| `human_handoff` | `None` | Sesión e identidad | opt-in: relevo humano (talos.handoff). None = apagado (la corrida falla como siempre ante un captcha sin resolver). |
| `human_handoff_on_blocked` | `False` | Sesión e identidad | opt-in (con human_handoff): si blocked_when está visible, se pide el relevo (hasta que deje de verse) en vez de fallar de una. |
| `human_handoff_timeout_s` | `600.0` | Sesión e identidad | cuánto espera al humano; vencido = ok=False (RN-02) |
| `human_handoff_host` | `'127.0.0.1'` | Sesión e identidad | dónde escucha el modo remoto. Dentro de Docker "0.0.0.0" (y se publica -p 127.0.0.1:P:P); si no es loopback avisa en el log |
| `human_handoff_port` | `0` | Sesión e identidad | 0 = puerto libre; fíjelo para publicarlo desde Docker |
| `human_handoff_allowed_hosts` | `[]` | Sesión e identidad | "host:puerto" que también se aceptan en Host, tal cual (contra DNS rebinding): el puerto que Docker publica en el host (-p 127.0.0.1:9000:8765 → ["127.0.0.1:9000"]); el primero es el de la URL del aviso |
| `on_handoff` | `None` | Sesión e identidad | callable(HandoffNotice): se llama al pedir un relevo con la URL (lleva el token), la identidad, el motivo y el vencimiento |
| `strict_config` | `False` | Navegador | False = un valor sin sentido (min_delay_ms=-1, proxy=5, min > max…) construye y avisa con ConfigWarning; True = ValueError con todos. |

### Variables de entorno (19)

| Variable | Dónde se lee | En la guía | Qué hace |
|---|---|---|---|
| `TALOS_API_KEY` | `talos/cli.py`, `talos/config.py` | sí | API key del LLM del CLI (`explore`); si falta, `FIREWORKS_API_KEY` |
| `TALOS_BASE_URL` | `talos/cli.py` | sí | URL OpenAI-compatible del LLM del CLI (por defecto, Fireworks) |
| `TALOS_BROWSER_CHANNEL` | `talos/browser.py` | sí | Canal de Playwright (`chrome`, `msedge`…): usa ese navegador instalado en vez del Chromium de Playwright. Vacío = el de Playwright |
| `TALOS_DEBUG` | `talos/cli.py` | **no** | con `1` (también `true`, `yes`, `on`; `0` no lo activa), el CLI muestra el traceback completo en vez del error de una línea `talos: error:` |
| `TALOS_DETECTOR_MODEL` | `talos/captcha/objectdet.py` | **no** | Modelo YOLOX del Tier-1 del grid reCAPTCHA (por defecto `yolox_s`); uno desconocido vuelve al de por defecto |
| `TALOS_DETECTOR_WEIGHTS` | `talos/captcha/objectdet.py` | **no** | Ruta a un `.onnx` propio para el detector; si no existe, no hay detector |
| `TALOS_DPAPI_REJECT_V1` | `talos/session_cookies.py` | sí | Windows: un `.talos_session`, `.talos_account` o una entrada de `http_cache` con el DPAPI de antes de g3 (`TSC1D`, sin atar) no se abre por defecto, como uno de otra identidad. `0`/`false`/`no`/`off` lo admite y esa lectura lo reescribe atado (migración consciente: acepta la copia de otra cuenta que haya en la carpeta); alternativa: `talos migrate-dpapi` |
| `TALOS_DRIVER` | `talos/_driver.py` | sí | Paquete del driver: `playwright` lo usa aunque patchright esté instalado, `patchright` lo exige; vacío o `auto` = patchright si se puede importar, si no Playwright. Otro valor: `ValueError` |
| `TALOS_HTTP_CLIENT` | `talos/http.py` | sí | Fuerza el cliente HTTP: `httpx` o `curl_cffi`. Vacío = curl_cffi si está, si no httpx |
| `TALOS_MCP_RECIPES` | `talos/mcp/__init__.py` | **no** | Carpeta de recetas del servidor MCP (por defecto `recipes`) |
| `TALOS_MODEL` | `talos/cli.py` | sí | Modelo del LLM del CLI (por defecto `accounts/fireworks/models/qwen3-235b-a22b`; con `TALOS_PROVIDER=anthropic`, `claude-opus-5-5`). Un modelo por tarea: `TALOS_EXPLORE_MODEL` y `TALOS_DESCRIBE_MODEL` (igual con `_BASE_URL`, `_API_KEY`, `_PROVIDER` y `_REASONING_EFFORT`); sin el prefijo de la tarea cae en la variable general |
| `TALOS_NETGUARD_PROXY_DNS` | `talos/netguard.py` | sí | `1`/`true`/`on`: con la guarda SSRF y un proxy de salida, el proxy recibe el nombre y lo resuelve él (para uno que no admite `CONNECT` a una IP); reabre el rebinding en su DNS. Vacío = túnel a la IP revisada |
| `TALOS_PROVIDER` | `talos/cli.py` | sí | Proveedor del LLM del CLI: `openai` (defecto; cualquier endpoint OpenAI-compatible) o `anthropic` (`AnthropicModel`, API de Claude). Sin la variable, `anthropic` si el modelo empieza por `claude-` y no hay `TALOS_BASE_URL`. Con anthropic la clave sale de `TALOS_API_KEY`, `ANTHROPIC_API_KEY` o del entorno del SDK |
| `TALOS_REASONING_EFFORT` | `talos/cli.py` | sí | Razonamiento del LLM del CLI: sin la variable va apagado (`none`); `provider` no manda el parámetro y otro valor (`low`…) va tal cual. Con `anthropic`, `none` pasa a `low` (Opus 5.5 no deja apagar el razonamiento) |
| `TALOS_REGEX_TIMEOUT_S` | `talos/_regex.py` | sí | Plazo en s para aplicar un `Field.pattern` o un `param_patterns` costoso en un proceso aparte (2 por defecto); si vence, el valor no se da por verificado. `0` = en el proceso y sin plazo, como antes |
| `TALOS_SEAL_KEY` | `talos/config.py`, `talos/seal.py` | sí | Clave de sellado sin DPAPI (base64 de 32 bytes): AES-256-GCM para la sesión, la cuenta, la caché HTTP y `TalosSession.save` (`talos.seal`). `Config.seal_key` manda sobre ella |
| `TALOS_SEAL_KEY_FILE` | `talos/config.py`, `talos/seal.py` | sí | Archivo con esa clave (32 bytes o su base64), p. ej. un secreto de Docker en `/run/secrets/...`. Si falta el archivo es un error, no se cae al claro |
| `TALOS_USE_DETECTOR` | `talos/captcha/recaptcha.py` | **no** | `0`/`false`/`no`/`off` apaga el detector del grid sin tocar código (cae a Qwen) |
| `TALOS_WEIGHTS_DIR` | `talos/captcha/objectdet.py` | sí | Carpeta de los pesos del detector (por defecto, junto al paquete o la caché del usuario) |

### CLI (`talos <subcomando>`)

| Subcomando | Opciones (default) | En la guía |
|---|---|---|
| `inspect` | — | sí |
| `draft` | `--out` | sí |
| `run` | `--query=''` `--param` `--identity` `--storage-dir` `--handoff` `--handoff-host='127.0.0.1'` `--handoff-port` `--handoff-allow-host` `--handoff-timeout=600.0` `--save` | sí |
| `sources` | — | sí |
| `login` | `--url='https://accounts.google.com'` `--storage-dir` | sí |
| `export-profile` | `--storage-dir` `--include-session` | sí |
| `import-profile` | `--overwrite` `--storage-dir` | sí |
| `migrate-dpapi` | `--identity` `--hide-identity` | sí |
| `record` | `--out` `--wait-fields` `--description` | sí |
| `describe` | `--write` `--overwrite` | sí |
| `survey` | `--max-pages=30` `--max-depth=2` `--identity='default'` `--param` `--submit-search` `--describe` `--prompt-chars=4000` `--out` | sí |
| `explore` | `--name` `--param` `--allow-mutation` `--max-steps=12` `--corpus` `--manual` `--manual-use='prompt'` `--observation` `--out` | sí |
| `verify-evidence` | `--pubkey` `--expected-count` `--expected-head` `--allow-unsigned` `--tsa-roots` `--tsa-intermediates` `--tsa-skew=1.0` | sí |
| `provenance-key` | `--out='talos_provenance_key.pem'` | sí |
| `mcp` | `--recipes-dir='recipes'` `--allow-write` `--tool-per-recipe` `--state-dir` `--allow-private` `--allow-host=[]` `--cdp-url` `--cdp-allow-remote` | sí |

### Opciones de la API pública (`talos.__all__`)

Parámetros con valor por defecto de cada clase (`__init__`) o función exportada. En **negrita**, los que el la guía no nombra en ninguna parte. Es una búsqueda de la palabra: un nombre común (`model`, `proxy`) puede salir como nombrado por otra cosa.

| Símbolo | Opciones |
|---|---|
| `Talos` | `model=None` · `sources=None` · `config=None` · `solvers=None` · **`recaptcha_solver=None`** · **`capture_evidence=True`** · **`extract_model=None`** · **`captcha_model=None`** · `ocr=None` |
| `Result` | `data=None` · `evidence=None` · **`captcha_attempts=0`** · `error=None` · `meta=<factory>` |
| `Evidence` | **`screenshot_path=None`** · **`html_path=None`** · `sha256=None` · `url=None` · **`captured_at=None`** · **`warc_path=None`** · **`warc_sha256=None`** |
| `RateLimiter` | **`per_domain=True`** |
| `page_to_markdown` | `max_chars=0` |
| `extract_to` | **`instruction=None`** |
| `heal_fill` | `model=None` |
| `heal_click` | `model=None` |
| `resolve_selector` | `kind='campo'` · `model=None` · **`cached=None`** · **`cached_sig=None`** · `strict=False` · `fingerprint=None` · **`deep=False`** · **`verify_heal=False`** · **`action=None`** · `trace=None` · **`verify_fp=None`** |
| `Recipe` | `start_url=''` · `identity='default'` · `requires_captcha=False` · `params=<factory>` · `logged_in_when=None` · `login_steps=<factory>` · `session_check='page'` · `login_when=None` · `blocked_when=None` · `confirm_field=None` · **`result_is_pdf=False`** · `require_data=False` · **`steps=<factory>`** · `fields=<factory>` · `pagination=None` · `transport=None` · `embedded=None` · `submit_gate=None` · `param_patterns=None` · `meta=<factory>` · `description=''` · `param_docs=<factory>` · **`format_version=1`** · `revision=0` |
| `Step` | `target=None` · `selector=None` · `value=None` · `url=None` · **`wait_for=None`** · `optional=False` · **`note=None`** · **`signature=None`** · `when=None` · **`skip_when=None`** · `on_fail=None` · `repeat=None` · `submit=False` · `mode=None` · `expect=None` · **`option=None`** · **`min_chars=None`** · `via=None` · **`date_format=None`** · `frame=None` · `nav=False` · `selector_origin=None` · `fingerprint=None` · `frame_origin=None` · `frame_healed=None` · `frame_fp=None` · `spec=None` |
| `Field` | `description=''` · `selector=None` · `optional=True` · `many=False` · **`attr=None`** · `pattern=None` · **`row_selector=None`** · **`item_fields=<factory>`** · `derived=False` · `frame=None` · `fingerprint=None` · `frame_healed=None` · `frame_fp=None` |
| `Journal` | `query=''` · **`recipe_hash=None`** · **`records=<factory>`** · `meta=<factory>` · `sealed=False` · `seal_key=None` · `secretos=<factory>` |
| `RunResult` | `data=None` · `evidence=None` · `journal=None` · `error=None` · **`captcha_attempts=0`** · `updated_recipe=None` · `meta=<factory>` · **`quarantined=False`** · **`ambiguous=False`** · `downloads=<factory>` · `blocked=None` · `retry_after_s=None` |
| `extract_fields` | `model=None` · **`learn_structural=False`** · `ground_llm=True` · `ground_llm_evidence=False` · `llm_compact_schema=True` · **`heal_fp=False`** · **`fp_text='plain'`** · **`fp_out=None`** · `heal_frame=False` · **`frame_out=None`** · **`frame_text='plain'`** · **`fp_lists=False`** · **`fp_events=None`** · `kv_ambiguous_none=True` · **`label_strict=True`** · `kv_short_keys_none=True` |
| `export_profile` | `include_session=False` · `hide_identity=False` · `seal_key=None` |
| `import_profile` | `overwrite=False` · `seal_key=None` · `hide_identity=False` |
| `is_logged_in` | `timeout_ms=3000` |
| `check_http` | `timeout=15.0` · `proxy=None` · **`user_agent=None`** · **`lang='es-CO,es;q=0.9,en;q=0.8'`** · `follow_autopost=False` · `autopost_hosts=()` · **`waf_signatures=None`** · `detail=None` · `require_proxy=False` |
| `keepalive` | **`is_busy=None`** · **`on_renew=None`** |
| `Heartbeat` | **`is_busy=None`** · **`guard=None`** · `gate=None` · **`on_exit=None`** · `name='talos-latido'` · **`history=64`** |
| `SessionHost` | `login=None` · **`confirm=None`** · `logged_in_when=None` · `max_concurrent=4` · `login_timeout_s=180.0` · **`lease_timeout_s=None`** · **`http_check=True`** · **`heartbeat_s=None`** · `proxy=None` · **`http_timeout_s=15.0`** · `follow_autopost=False` · `autopost_hosts=()` · **`accounts_dir=None`** · `machine_wide=False` · `require_proxy=False` · `confirm_wait='networkidle'` · `fair_wait=False` · `beat_while_busy=False` · `seal_key=None` · `folder_name=None` · `reject_foreign_context=True` · `browser_mark=False` |
| `record` | `config=None` · **`on_ready=None`** · **`wait_fields=False`** |
| `assemble_recipe` | **`wait_fields=False`** |
| `explore` | `config=None` · `identity='default'` · `params=None` · `allow_mutation=False` · **`max_steps=12`** · `name=None` · `rich_observation=False` · `observation=None` · `max_scrolls=6` · `site_manual=None` · `manual_use='prompt'` |
| `repair` | `config=None` · `params=None` · `allow_mutation=False` · **`max_attempts=3`** |
| `ExploreResult` | **`note=''`** · `transcript=<factory>` · `answer=None` · **`answer_quote=None`** |
| `RepairResult` | **`proposal=None`** · **`note=''`** |
| `to_markdown` | `base_url=''` · **`main_content=True`** · **`include_links=True`** · **`include_images=False`** · **`include_tags=None`** · **`exclude_tags=None`** · `max_chars=0` · `denoise=False` |
| `harvest_links` | `base_url=''` |
| `MarkdownDoc` | `title=None` · `metadata=<factory>` · **`engine=''`** · **`engine_version=''`** |
| `ReadResult` | `markdown=None` · **`links=None`** · **`raw_html=None`** · **`screenshot_path=None`** · `metadata=<factory>` · `evidence=None` · `meta=<factory>` · `error=None` · `empty=False` |
| `http_capture` | `url=''` · **`suffix='.html'`** · `exchange=None` · **`warc_secrets=False`** |
| `make_fetcher` | **`user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x6`** · `proxy=None` · `cookies=None` · `session=None` · `follow_autopost=False` · `autopost_hosts=()` · **`max_redirects=10`** · `require_proxy=False` · `block_private=False` · `allow_hosts=()` · **`proxy_dns=None`** · `http_cache=None` · **`http_cache_max_bytes=None`** · **`http_cache_max_entry_bytes=None`** · `any_scheme=False` · `max_body_bytes=67108864` · `strict_decoding=True` |
| `resolve_egress` | `require_proxy=False` |
| `ChangeSet` | `changes=<factory>` · **`patch=<factory>`** · **`before_hash=None`** · **`after_hash=None`** · **`before_evidence=None`** · **`after_evidence=None`** · **`detected_at=''`** · `meta=<factory>` |
| `track` | `key=None` · `ignore=()` · **`detected_at=None`** · **`require_evidence=False`** |
| `symmetric_diff` | `ignore=()` |
| `LegereOcr` | `perfil=None` · **`modelos_dir=None`** · `markdown=False` |
| `ProxyPool` | **`cooldown_s=300.0`** · **`breaker_threshold=3`** · **`allow_residential=False`** · `pins_path=None` · **`clock=None`** · `repin_missing=False` · `spread_identities=True` · `hide_identities=False` · `seal_key=None` |
| `ProxyEndpoint` | `label=''` · `geo=''` · **`trusted=False`** · **`residential=False`** |
| `map_site` | **`limit=1000`** · `include=None` · **`exclude=None`** · **`follow_links=False`** · **`max_depth=1`** · `proxy=None` · `require_proxy=False` · `robots=None` · **`strict_robots=True`** · **`rate=None`** · **`same_host=True`** · `timeout=15.0` · **`user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x6`** · `exclude_disallowed=False` · `block_private=False` · `allow_hosts=()` · **`proxy_dns=None`** |
| `MapEntry` | **`lastmod=None`** · `source=''` · **`disallowed=False`** |
| `SiteMapResult` | **`entries=<factory>`** · `truncated=False` · `errors=<factory>` |
| `SiteManual` | `origin=''` · `start_url=''` · `pages=<factory>` · `endpoints=<factory>` · **`skipped=<factory>`** · `truncated=False` · **`summary=None`** · `usage=None` · `version=1` |
| `crawl` | **`limit=1000`** · `include=None` · **`exclude=None`** · **`follow_links=False`** · **`max_depth=1`** · **`change_store=None`** · **`change_log=None`** · **`change_ignore=()`** · `dlq=None` · `portal=None` · **`breaker_threshold=3`** · `item_budget_s=180` · `prefer_http=True` · `throttle=True` · `respect_robots=True` · **`strict_robots=True`** · **`make_talos=None`** · **`uniform_results=True`** |
| `CrawlResult` | **`results=<factory>`** · **`changed=<factory>`** |
| `Fingerprint` | **`color_depth=24`** · **`profile_key=''`** |
| `generate` | `locale='en-US'` · `timezone=None` · **`profile_key=None`** |
| `mouse_path` | **`seed=0`** · **`steps=None`** |
| `type_delays` | **`wpm=200`** · **`seed=0`** |
| `scroll_steps` | **`seed=0`** |
| `ParallelBatch` | `max_workers=4` |
| `with_retry` | `attempts=3` · `backoff_ms=100` · `factor=2.0` · **`sleeper=<function sleep_ms>`** · **`retry_on=<class 'Exception'>`** · **`on_give_up=None`** |
<!-- generado:fin -->
