# Diseño de TalosBrowser

Este documento describe cómo está construido Talos y por qué: las piezas, sus contratos y los límites que se mantienen
a propósito. Describe lo que el código hace hoy; para uso práctico véase el README y `docs/GUIA.md`, y para cada opción
`docs/opciones.md`. Los nombres entre comillas invertidas son módulos de `talos/` o campos de `Config`.

## 1. Idea central

Talos automatiza sitios con un navegador real (Chromium vía Playwright) y se apoya en dos separaciones:

1. **Autoría frente a ejecución.** Una *receta* es un dato (JSON), no código. La produce una persona grabando
   (`talos record`) o un agente con un modelo de lenguaje (`talos explore`). La ejecuta un *runner determinista* que no
   llama al modelo en el camino normal. El modelo se paga una vez, al crear o reparar la receta; las corridas siguientes
   son baratas y reproducibles.
2. **Correcto o se abstiene.** Ante un dato que no aparece, Talos devuelve `None`, nunca un valor inventado. Un atajo
   (HTTP directo, selector aprendido, caché) solo se acepta si reproduce todo lo que dio el camino completo; si no, la
   corrida degrada al camino más robusto. Todo resultado lleva `ok` y la causa del fallo.

Lo opcional (modelo de lenguaje, visión, sigilo, relevo humano, sellado, evidencia firmada) está apagado por defecto: con
`Config()` sin tocar nada, el comportamiento es el mínimo y no importa dependencias extra.

## 2. Mapa de módulos

| Capa | Módulos | Papel |
|---|---|---|
| Fachada | `talos.py`, `config.py`, `result.py`, `errors.py` | `Talos.run`, `run_recipe`, `read`, `do`; `Config` con todas las opciones |
| Recetas | `recipe.py`, `runner.py`, `journal.py`, `learned.py` | formato, ejecución, reanudación, estado aprendido |
| Extracción | `ladder.py`, `fastpath.py`, `transport.py`, `readable.py`, `reader.py`, `pdf.py` | escalera de peldaños y vías sin navegador |
| Autorreparación | `healing.py`, `structfp.py`, `listfp.py`, `framefp.py`, `drift.py`, `agent.py` | cuando la página cambia |
| Autoría | `record.py`, `agent.py`, `agent_indexed.py`, `survey.py`, `corpus.py`, `library.py`, `draft.py` | crear y enrutar recetas |
| Sesión y cuentas | `account.py`, `sessioncheck.py`, `cookiesession.py`, `livesession.py`, `session_cookies.py`, `session.py` | una cuenta, una sesión |
| Red | `http.py`, `httpflow.py`, `httpcache.py`, `hostgate.py`, `throttle.py`, `robots.py`, `netguard.py`, `proxypool.py` | egreso HTTP, cortesía, protección |
| Concurrencia y recursos | `concurrent.py`, `pool.py`, `puente.py`, `profilelock.py`, `jobobject.py`, `resourcecache.py` | lotes en paralelo con memoria acotada |
| Evidencia | `evidence.py`, `provenance.py`, `tsa.py`, `warc.py`, `seal.py`, `sealedprofile.py` | prueba verificable y datos en reposo |
| Intervención humana | `handoff.py`, `captcha/` | relevo y captchas |
| Escritura segura | `submitledger.py`, `durable.py`, `dlq.py`, `breaker.py` | at-most-once, cuarentena, aislamiento |
| Interfaces | `cli.py`, `mcp/`, `aio.py`, `embedded.py` | línea de comandos, servidor MCP, API asíncrona |

## 3. Recetas y runtime

### 3.1 Formato

`Recipe` contiene: `params` declarados, una lista de `Step` de navegación (ir, llenar, pulsar, esperar, resolver
captcha en medio del flujo…) y un esquema de extracción de `Field` (escalares, listas `many`, y grupos de filas con
`row_selector` + `item_fields`). Los campos son opcionales por defecto. La receta se serializa, tiene `format_version` y
`revision`, y `structural_hash()` resume su estructura sin los selectores cacheados, para que el diario sepa si cambió.

Campos de control que se declaran en la receta: `login_when` / `session_check` (cómo saber si la sesión sirve),
`blocked_when` (selector que indica bloqueo o límite del sitio), `confirm_field` (campo que debe repetir la consulta,
para comprobar que la respuesta corresponde a lo pedido) y `require_data` (exige al menos un campo hallado).

### 3.2 Runner

`RecipeRunner` ejecuta paso a paso con selectores cacheados. Orden de intentos por corrida:

1. **Vía sin navegador, solo en recetas de lectura**: el transporte directo aprendido (sección 5) y el fast-path HTTP
   (`fastpath.py`, con selectores CSS ya cacheados sobre HTML estático). Ambos devuelven `None` si algo falta y el
   runner sigue con el navegador.
2. **Navegador**: pasos con autorreparación (sección 4), captcha donde la receta lo indique, extracción por la escalera.

Cada paso queda en un `Journal` (hecho / fallido / saltado, con URL y hash del DOM). Reanudar salta lo hecho. El diario
guarda `recipe_hash` y la consulta: si cualquiera cambió, no reanuda con un checkpoint ajeno.

**Lo aprendido no ensucia la receta.** El runner no escribe la receta; lo que aprende (selector cacheado, huellas,
`frame`, paginación, transporte) viaja en `RunResult.updated_recipe` y, con `Config.learned_state="identity"`, se guarda
por identidad fuera del archivo de la receta (`learned.py`). La CLI, el MCP y `Talos.do` no sobrescriben la receta.

### 3.3 Escalera de extracción

`ladder.py` extrae cada campo subiendo de lo barato y determinista a lo robusto y caro, solo hasta donde hace falta:

1. selector cacheado, leído solo de elementos **visibles**;
2. estructura: tablas, pares clave-valor y listas;
3. modelo de lenguaje con esquema (la página pasa a markdown compacto y el modelo devuelve el esquema Pydantic); del valor
   devuelto se **aprende un selector** para no volver a pagar el modelo;
4. visión: captura de pantalla y modelo de visión, para canvas e imágenes.

Cuando el modelo contesta, sus valores se **anclan** en la página: un valor que no aparece en el texto visible se
descarta, y con extracción con evidencia el modelo debe citar el fragmento y la cita se comprueba contra el DOM. Si no hay
anclaje, el campo queda en `None`. Un prompt compacto (menos tokens de entrada) y un esquema anidado correcto importan en
modelos chicos: el esquema anidado mal enviado hacía que respondieran valores sueltos inválidos.

### 3.4 Escritura

Una receta que **escribe** (tiene paso `submit`) exige un `SubmitLedger`: registro durable de envíos irreversibles que da
*at-most-once*. No se usa el `Journal` para esto porque es opcional, se descarta ante cualquier cambio de identidad y no
es atómico. Las recetas de escritura no usan el atajo HTTP. Si la corrida se cae después de enviar, no vuelve a enviar y
verifica si el sitio lo aceptó. `durable.py` ofrece lo mismo genérico (`IdempotencyLedger`, `with_retry` con backoff),
`dlq.py` deja una cola consultable de ítems en cuarentena (con redacción de datos personales) y `breaker.py` abre un
circuito por portal tras N fallos sistémicos consecutivos (los fallos de dato no cuentan).

## 4. Autorreparación

Cuando algo cambia en el sitio, las defensas actúan de menor a mayor costo y siempre sin inventar datos:

1. **Localizadores semánticos** (`locators.py`): se busca por rol, etiqueta o texto, no por id frágil.
2. **Huella estructural** (`Config.heal_fingerprint`, encendida): al acertar un paso se guarda un JSON pequeño con lo que
   describe al elemento sin depender de su id (tag, tipo, nombre, clases, texto, ancestros cercanos, posición). Si el
   selector muere, se busca el elemento más parecido. `heal_label_strict` evita aceptar por parecido flojo.
3. **Huella de listas y grupos** (`listfp.py`, `heal_fingerprint_lists`): para listas y filas se guarda el contenedor y la
   forma en que cuelgan los ítems.
4. **Curar el `frame`** (`framefp.py`, `heal_frame`): si el `<iframe>` cambia de id o de clases, se reencuentra por su
   huella.
5. **Autorreparación con modelo** (`healing.py`, opt-in): si lo anterior falla, se inspecciona la página y un modelo
   propone el selector. Solo se re-cachea **después** de que la acción funcione.
6. **Reparación por agente** (`repair`, `agent.py`): con el fallo concreto, un agente mira la página viva y parchea la receta
   (selector nuevo, reemplazo o inserción de paso). Es autoría, no ejecución.

**Detección de deriva** (`drift.py`). El selector puede seguir vivo y devolver el dato equivocado (se reordenó la tabla).
En una fracción de las corridas se re-extrae por un camino independiente (tabla o modelo, ignorando el selector) y se
comparan los campos con un comparador determinista y estrecho. El desacuerdo es una señal de calidad medible; corre en
sombra y no cambia el resultado entregado.

**Guardia de solo lectura** del agente (`allow_mutation=False`): explorando un sitio ajeno, el agente rehúsa acciones
destructivas (borrar, pagar, publicar, enviar). Hay dos redes: el modelo declara si una acción muta y una lista de textos
destructivos. Límite conocido: pulsar Enter en un input puede enviar un formulario sin texto de botón; ese caso depende de
la autodeclaración del modelo, y por eso no se prohíbe `PRESS` en bloque.

**Autoría.** `record` graba una consulta manual y emite la receta (Alt+clic marca un dato). `explore` navega hacia un objetivo
y emite la receta; `survey` recorre un sitio una vez sin modelo y deja un manual de estructura (formularios, tablas,
endpoints XHR) que `explore` consulta; `RecipeCorpus` (`corpus.py`) recupera por similitud (vocabulario de campos, mismo
portal; sin embeddings) las recetas resueltas más parecidas como ejemplos. `RecipeLibrary` y `Talos.do` enrutan un pedido
en lenguaje natural: **una** llamada al modelo elige la receta y extrae sus parámetros, y la ejecución sigue siendo
determinista. Con `talos mcp --tool-per-recipe` cada receta es una herramienta MCP.

## 5. Vía HTTP aprendida y traspaso navegador/HTTP

**Transporte directo** (`transport.py`). La búsqueda de un portal suele disparar un XHR cuyo JSON trae el dato. El
navegador corre una vez para autorar; ahí se observa el llamado y `learn_transport` lo guarda como `recipe.transport`.
Después `replay_transport` lo ejecuta sin navegador por `talos.http`: de segundos a un GET. Aplica el principio de la
sección 1 en las dos puntas:

- se aprende solo si el transporte reproduce **todos** los campos escalares que sacó el navegador (si falta alguno, o hay
  listas o grupos, no se aprende);
- se acepta un resultado solo si valida los obligatorios y el `confirm_field`; si no, devuelve `ok=False` y el runner
  degrada al navegador.

**Cliente HTTP** (`http.py`, `httpflow.py`). El cliente (curl_cffi con respaldo httpx) solo hace *un* salto, sin
redirecciones ni cookies; el bucle de saltos es propio de Talos y por tanto igual para los dos clientes: redirecciones,
cabecera `Cookie` tomada de la `TalosSession`, autoenvío de formularios SSO (opt-in) y lectura de `Retry-After`. Todo el
egreso pasa por un solo lugar (`resolve_egress`), de modo que el proxy configurado se aplica a la vía HTTP y no queda una
salida directa. curl_cffi usa la huella TLS de un Chrome real; es una elección de compatibilidad con sitios que sirven
distinto a clientes no navegador (véase sección 10).

**`TalosSession`** (`cookiesession.py`) conserva dominio, ruta, `secure`, `httpOnly`, `sameSite`, `partitionKey` y los
prefijos `__Host-`/`__Secure-`, y se traspasa entre contexto de Playwright y HTTP. `LiveSession` mantiene la sesión
ligada a un contexto abierto: lo que el navegador renueva llega al HTTP y al revés. No traspasa `localStorage`.

**Lectura de páginas** (`read`). `read(url)` devuelve markdown limpio (trafilatura, markdownify), enlaces y metadatos, con
mismo HTML → mismo markdown (sin modelos). `prefer_http=True` intenta HTTP antes que el navegador; con
`render_predictor` se recuerda por (host, patrón de ruta) qué rutas siempre necesitan navegador y se salta el intento
fallido. `map_site` descubre URLs (sitemap con índice recursivo y, opt-in, grafo de enlaces) y `crawl` encadena
descubrir, extraer y detectar cambios (`changes.py`: diff por registro, determinista). `http_cache` hace GET condicional
(ETag/Last-Modified) con clave que incluye la identidad.

## 6. Sesiones y cuentas

Un portal con una sesión por usuario se rompe si dos hilos o procesos inician sesión con la misma cuenta a la vez (el
último tumba a los demás). `SessionHost` (`account.py`) es el dueño de la sesión de **una cuenta** en la máquina:

- **Inicio de sesión de un solo vuelo**, entre hilos (en memoria) y entre procesos (candado del SO en `<cuenta>/login`).
  Quien llega con un inicio en curso espera su resultado; si falló recibe `LoginError` en lugar de lanzar otro intento,
  porque con una contraseña mala N reintentos bloquean la cuenta. Quien obtiene el candado tras esperar vuelve a
  comprobar antes de iniciar.
- **«Lo dudoso no inicia sesión».** `check_http` (`sessioncheck.py`) hace una sola petición por el egreso de Talos y
  responde sí / no / no se sabe. Solo el «sí» ahorra el navegador. Un «no» o «no se sabe» se confirma en la página y solo
  un «no» del navegador lleva al inicio de sesión. Sin navegador nunca se inicia sesión (`LoginRequiredError`).
- **`lease()`** entrega contexto y pestaña con la sesión y un tope de tareas simultáneas; con navegador abre un perfil del
  grupo de la cuenta (`<cuenta>#s0`, `#s1`…), cada uno usado por un navegador a la vez, también entre procesos.
- **Reparto de la sesión renovada**: un almacén por cuenta (`.talos_account`) sellado, y un **latido** (`keepalive`,
  `Heartbeat`) que mantiene viva una sesión ociosa.
- **Cookies de sesión que sobreviven al cierre** (`persist_session_cookies`, opt-in): Chromium descarta las de sesión al
  cerrar; `session_cookies.py` las guarda completas en el perfil y las repone.
- **`ForeignContextError`**: un contexto que no es de la cuenta del `lease` se rechaza.

`export-profile` / `import-profile` empaquetan el perfil de una identidad en un .zip para sembrarlo en otra máquina.

## 7. Concurrencia y recursos

**Un navegador por perfil.** `ProfileLock` (`profilelock.py`) usa un bloqueo del sistema operativo (`msvcrt.locking` en
Windows, `fcntl.flock` en POSIX), no un archivo con PID: el SO lo libera si el proceso muere. Solo el dueño del candado
puede borrar los candados rancios de Chromium; si dos abren la misma identidad, el segundo recibe `ProfileInUseError` o,
con `identity_wait_s`, espera (`identity_fair_wait` reparte por turno). Un registro en proceso excluye también a hilos.

**Lotes.** `BatchRunner` (`pool.py`) reutiliza un solo navegador para muchas consultas en serie, con *circuit breaker* y
watchdog. `ParallelBatch` (`concurrent.py`) corre N ítems a la vez con **un `Talos` por hilo** creado por una fábrica:
Playwright síncrono no es thread-safe y un `Talos` acumula estado mutable. El orden de entrada se preserva y un ítem que
revienta no tumba el lote. Todos los ítems de una receta comparten `identity`, y dos Chromium sobre el mismo perfil lo
corromperían; por eso el worker 0 usa la identidad base y los workers 1..N un **clon aislado** (`<identity>#w<n>`),
sembrado una vez desde la base (caliente, mismo fingerprint anclado, sin locks ni cachés volátiles). La sesión que un worker
aprende queda en su clon y no se fusiona de vuelta. Es sync por hilo, no async: cada hilo paga su propio arranque de
Chromium, así que conviene con lotes grandes y `max_workers` moderado (más workers aumentan RAM y presión sobre el portal).

**Modelos de navegador** (`Config.browser_model`):

| Valor | Qué hace |
|---|---|
| `persistent` (defecto) | un driver de Playwright (`node`) por `TalosBrowser`/hilo |
| `driver` | un driver por **proceso** para N hilos (`puente.py`); cada identidad conserva su Chromium persistente real, mismo perfil y candado. Con 8 hilos y 8 identidades, −40 % de RAM con el mismo ritmo |
| `shared` | además un Chromium por cada `shared_contexts_per_browser` identidades, un contexto por identidad con su `storage_state` sellado; menos RAM, sin historial, caché ni service workers del perfil |

`puente.py` es un puente síncrono sobre `playwright.async_api`: un hilo dueño corre el event loop y los hilos de Talos usan
proxies síncronos; un objeto da siempre el mismo proxy y las excepciones son las de la API síncrona. Los *handlers* corren
en el hilo que los registró, mientras espera una llamada del puente, igual que en la API síncrona. Si el `node` muere, las
llamadas en vuelo fallan con `DriverDiedError` y el siguiente `start()` lanza otro.

**Recursos.** `kill_on_close` y `memory_limit_mb` (Windows, `jobobject.py`) meten el árbol del navegador en un Job Object:
muere si Python muere a la fuerza y el tope es de *commit* del job, no de RAM física. `resource_cache` es una caché de
subrecursos inyectada, compartida o por identidad, en RAM y disco, con tope: la caché de Chromium no se acota por
`--disk-cache-size`, así que con N navegadores serían N cachés que crecen. Para ejecución asíncrona, `talos.aio` ofrece
una API `async` aparte.

**Cortesía y protección de la red.** `RateLimiter` impone intervalo mínimo por dominio con *jitter*. `robots.txt` se
respeta de forma opt-in (`strict` para lectura masiva: un 5xx o un error de red cierra, no abre). `HostGate`
(`Config.host_gate`) convierte un 403/429/503 de un WAF en un **alto** compartido por grupo de hosts (entre hilos y,
con archivo compartido, entre procesos) y espera a que pase; no rota IP, proxy, cuenta ni huella, y respeta `Retry-After`.
`netguard` (`block_private_networks`, opt-in) impide que un agente engañado por una página (*prompt injection*) pida
`127.0.0.1`, la red interna o los metadatos de la nube.

## 8. Evidencia y datos en reposo

**Evidencia** (`evidence.py`): captura de pantalla, HTML, sha256 y marca de tiempo; en la vía HTTP el cuerpo exacto de la
respuesta (sha256 + volcado), y con `evidence_warc` un `.warc.gz` WARC/1.1 con petición y respuesta enlazadas.

**Cadena de custodia** (`provenance.py`): cada evidencia se registra en un JSONL **encadenado por hash** (cada entrada
incluye el hash de la anterior) y **firmado con Ed25519**. Un tercero verifica con la clave pública y sin red
(`talos verify-evidence`); la clave privada no sale del operador (`talos provenance-key` genera el par). Alterar, quitar
del medio o reordenar rompe los enlaces siguientes. Salvedad: como los enlaces apuntan hacia atrás, **borrar las últimas
N entradas no rompe ninguna**; se detecta con un ancla externa (`expected_count` / `expected_head`). El **sello de
tiempo RFC 3161** (`tsa.py`, extra `[tsa]`) sobre el hash de la cabeza demuestra a un tercero que confía en esa
autoridad que la entrada, y por los enlaces todas las anteriores, existía en esa fecha, sin depender del reloj local.

**Sellado en reposo** (`seal.py`, `sealedprofile.py`). Cookies de sesión, almacén de cuenta, caché HTTP y
`TalosSession.save` se guardan así: DPAPI en Windows; en los demás sistemas, con clave, AES-256-GCM con formato versionado
y datos asociados (propósito + contexto: carpeta del perfil, cuenta, entrada de caché). El archivo de otra identidad o de
otro uso no se abre aunque la clave sea la misma. La clave sale de `Config.seal_key`, `TALOS_SEAL_KEY` (base64) o
`TALOS_SEAL_KEY_FILE` (como monta Docker un secreto); una clave mal formada es un error claro, nunca una caída
silenciosa al claro, y un archivo ya sellado no se reescribe en claro (`refuse_downgrade`). Sin clave y sin DPAPI se
avisa una vez y se usa permiso 0600. En Linux, la base `Cookies` de Chromium va cifrada con una clave fija y el resto
del perfil va en claro; `seal_profile` (opt-in, fuera de Windows) sella el perfil entero en reposo. `hide_identity`
nombra las carpetas de identidad con un derivado. `Config.secret_params` (`secretos.py`) enmascara los parámetros declarados como secretos en `RunResult.meta`,
`error` y los WARC; `dlq.redact` enmascara datos personales en la cola de cuarentena.

**Aislamiento entre cuentas.** Cada identidad tiene su perfil, su candado y su estado aprendido; el relevo humano usa un
servidor, token y clave distintos por cuenta.

## 9. Relevo humano y captchas

**Relevo humano** (`handoff.py`, `Config.human_handoff`). Cuando el sitio pide algo que Talos no debe resolver (un captcha,
un código 2FA, un «¿eres tú?»), la corrida avisa, espera, y **una persona** lo resuelve con el ratón y el teclado en el
navegador de esa cuenta; luego la corrida sigue. Es el camino recomendado para lo que no es automatizable. Apagado por
defecto (la corrida falla como siempre ante un captcha sin resolver).

- `"window"`: ventana visible (`Headless.VISIBLE`) que se trae al frente.
- `"remote"`: se sirve en `127.0.0.1` (o `human_handoff_host`) una página que muestra la pestaña por CDP
  (`Page.startScreencast`) y devuelve ratón, rueda y teclado (`Input.dispatch*`). Sirve sin ventana y dentro de Docker,
  sin X ni noVNC, solo con la biblioteca estándar.

Esa página controla un navegador con la sesión iniciada, por lo que se endurece: token aleatorio de 192 bits en la URL de
**un solo uso** que entrega una clave de sesión guardada en `sessionStorage` de esa pestaña; comparación de tiempo
constante; un servidor, puerto, token y clave por relevo; `Host` loopback con puerto (contra DNS *rebinding*) u
`human_handoff_allowed_hosts`; `Origin` del mismo origen en cada `POST` (contra CSRF); solo JSON con tope de tamaño; CSP
estricta, sin cookies y `no-store`; y solo se aceptan cuatro tipos de entrada. Si el host no es loopback se avisa en el
log. `human_handoff_timeout_s` acota la espera: vencida, `ok=False`. Con `human_handoff_on_blocked`, un selector
`blocked_when` visible también pide relevo.

**Captchas** (`captcha/`). Hay un detector y un motor que, ante un captcha de texto, prueba solvers en orden (OCR local,
modelo de visión) con voto y comprobación de que la consulta no cambió entre recarga y envío (si cambió, no envía y
devuelve `consulta_perdida`); para captchas de rejilla hay un detector de objetos opcional (extra `[detector]`). La
resolución es opt-in y está pensada para captchas propios o de prueba y para sitios donde se tiene autorización. Los
captchas de servicio (hCaptcha, Turnstile) no se resuelven: la ruta es el relevo humano o una cookie propia del sitio
(`site_cookies`, para quien administra el sitio y deja pasar a Talos con una regla suya).

## 10. Opciones de sigilo (opt-in)

Hay opciones que reducen señales de automatización del navegador: `Config.stealth()`, `spoof_fingerprint` (huella coherente
por identidad, anclada al perfil), `humanize` (trayectorias y ritmos de ratón y teclado) y la huella TLS de Chrome en la
vía HTTP (curl_cffi). Existen porque algunos portales sirven contenido distinto, o bloquean, a navegadores automatizados
aun cuando el uso es legítimo. **No** son para romper protecciones de seguridad ni para acceder a lo que no se debería ver:
úsense solo en sitios propios o con permiso, respetando términos de uso y `robots.txt`. Talos no resuelve desafíos
antibots de servicio y, cuando se tropieza con un freno, espera y obedece (`HostGate`, `Retry-After`) en lugar de
esquivarlo. No se promete invisibilidad: el README resume los límites.

## 11. Modelos de lenguaje

El modelo entra por un protocolo (`ExtractionModel.extract(contenido, schema)`) que usan la escalera, la autorreparación y
el agente; no hay un protocolo por función. Adaptadores: compatible con OpenAI (`openai_compat.py`, extra `[vision]`) y
Anthropic (`anthropic_model.py`, extra `[anthropic]`). El contenido que se manda al modelo es compacto (la página en
markdown, no el DOM), con un tope de caracteres. Los costes recurrentes de modelo están en el captcha de texto y en el
peldaño 3 hasta que se aprende un selector; el runtime en sí no llama al modelo. Para medir calidad sin red, `evalrunner.py`
y `scoring.py` calculan precisión, recobrado y F1 por campos y por filas, y con `model=None` es determinista, de modo que
sirve como compuerta de integración continua.

## 12. Interfaces y observabilidad

- **CLI** (`talos`): `run`, `record`, `explore`, `survey`, `describe`, `inspect`, `draft`, `login`, `export-profile`,
  `import-profile`, `migrate-dpapi`, `verify-evidence`, `provenance-key`, `mcp`.
- **Servidor MCP** (`talos mcp`, extra `[mcp]`): `read`, `run_recipe`, `list_recipes` y, con `--tool-per-recipe`, una
  herramienta por receta. Solo lee recetas de su carpeta.
- **Métricas y trazas**: logging `clave=valor`, `Metrics` en memoria y, con `otel=True`, spans OpenTelemetry
  (`run_recipe` → paso → fetch; solo la API, el SDK lo elige quien integra).
- **Pruebas**: `talos.testing` ofrece `WriteGuard`, que intercepta toda petición de escritura (POST/PUT/PATCH/DELETE) con respuesta simulada o la aborta, para probar recetas de escritura sin radicar nada real.

## 13. Límites conocidos

- No traspasa `localStorage` entre navegador y HTTP.
- El transporte directo no se aprende para listas ni grupos.
- El fast-path y el transporte son solo para recetas de lectura.
- La guardia de solo lectura del agente tiene el hueco de `PRESS` Enter descrito en la sección 4.
- El sellado en reposo de un perfil entero (`seal_profile`) no existe en Windows, donde se usa DPAPI por archivo.
- Una cadena de evidencia truncada por la cola solo se detecta con un ancla externa.
- Talos no es un navegador para esquivar protecciones; los desafíos que piden una persona se resuelven con el relevo.
