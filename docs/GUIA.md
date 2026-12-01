# Guía de uso de TalosBrowser

Referencia de uso: API, recetas, sesiones, relevo humano, Docker, CLI y configuración. Para qué sirve el proyecto y cómo
instalarlo en un minuto, ver el [README](../README.md) ([en español](../README.es.md)). El diseño interno está en
[`DISENO.md`](DISENO.md). Las cifras de esta guía se midieron con las pruebas de `tests/` o los bancos de `bench/`
([`bench/README.md`](../bench/README.md)); donde algo no se pudo medir, se dice.

La idea central es la **receta**: un JSON con los pasos de una consulta. Se arma una vez, a mano o con un agente con LLM,
y después corre sin LLM, se repara sola cuando el sitio cambia y, cuando puede, se salta el navegador y va por HTTP.

**Qué se puede encender y apagar:** casi todo viene apagado, y apagado se comporta como antes de que la opción existiera.
Las 105 opciones de `Config`, las variables de entorno, la CLI y las opciones de cada llamada, con qué hace cada una, para
qué sirve, su valor por defecto y un ejemplo, están en **[`opciones.md`](opciones.md)**. Lo que viene
encendido, y cómo apagarlo, está en [su tabla](opciones.md#encendido-por-defecto).

## Empezar (sin navegador, en un minuto)

```bash
pip install "talosbrowser[fast,read] @ git+https://github.com/talos-browser/talosbrowser"   # otras formas: ver «Instalación»
```

```python
from talos import Talos

r = Talos().read("https://quotes.toscrape.com/")    # HTTP primero; Chromium solo si la página lo exige
print(r.ok, r.meta["path"], r.markdown[:80])         # True http ...  (r.empty marca una lectura sin contenido)
```

Medido (2026-10-21, venv limpio de Python 3.12, red compartida, orden de magnitud): `venv` 20 s, `pip install` de Talos
con sus dependencias obligatorias 29 s, y la lectura anterior 2,0 s por la vía HTTP. Sin los extras `[fast,read]` la
lectura no tiene con qué convertir el HTML: devuelve `empty=True` y `meta["hint"]` con la instalación que falta.
`playwright install chromium` (una sola vez) hace falta solo para las rutas con navegador (`Talos.run`, recetas,
`read` de páginas armadas por JS); con el Chromium ya descargado, el «Uso mínimo» de abajo da su primer resultado en
7,7 s.

### Índice por tarea

- **Instalar y correr:** [Instalación](#instalación) · [Plataformas](#plataformas) · [Docker](#docker) ·
  [Varias cuentas en Docker, paso a paso](docker-multicuenta.md) · [CLI](#cli)
- **Configurar:** [Configuración requerida](#configuración-requerida) ·
  [Todas las opciones, una por una](opciones.md) · [Lo medido de cada una](#configuración-todo-lo-que-puedes-activar) ·
  [tabla generada](configurables.md)
- **Leer y extraer:** [Uso mínimo](#uso-mínimo) · [Recetas](#recetas-autoría--runtime) ·
  [Vía HTTP](#vía-http-sin-navegador) · [asyncio](#desde-asyncio-talosaio) ·
  [Escribir scrapers](#facilita-escribir-scrapers-no-los-hace-solos)
- **Sesiones y cuentas:** [Perfil por identidad](#perfil-por-identidad) ·
  [Navegador a HTTP](#del-navegador-a-http-y-de-vuelta) · [Una cuenta, un inicio de sesión](#una-cuenta-un-inicio-de-sesión) ·
  [Relevo humano](#relevo-humano-opt-in) · [Descargas](#descargas-con-la-sesión)
- **Evidencia y operación:** [Evidencia verificable](#evidencia-verificable) · [Arquitectura](#arquitectura-capas) ·
  [Capacidades](#capacidades--el-catálogo) · [Servidor MCP](#servidor-mcp-extra-mcp) · [Notas](#notas)

Si algo falla, los mensajes de error dicen qué hacer; los de Docker están en
[la guía](docker-multicuenta.md#cuando-algo-falla).

## Instalación

Para usar TalosBrowser **como dependencia en otro proyecto**, cualquiera de estas:

```bash
# 1) Desde el wheel construido (en dist/ tras `python -m build`)
pip install talosbrowser-0.2.0-py3-none-any.whl

# 2) Desde la carpeta del repo
pip install /ruta/a/TalosBrowser

# 3) Desde git (si lo subes a un remoto)
pip install "git+https://tu-remoto/TalosBrowser.git"

# 4) Modo desarrollo (editable, dentro del repo)
pip install -e ".[all]"
```

Extras opcionales: `[vision]` (modelo de visión/extracción), `[ocr]`, `[service]`, `[fast]` (cliente HTTP
`curl_cffi`/`httpx`, `selectolax` y `lxml` para el fast-path), `[read]`, `[dev]`, o `[all]`. Fuera de `[all]`:
`[mcp]` (servidor MCP, ver «Servidor MCP»), `[tsa]` (sello de tiempo RFC 3161, `rfc3161-client>=1.0.6`),
`[warc]` (WARC del intercambio HTTP, `warcio`) y `[otel]` (spans OpenTelemetry, solo `opentelemetry-api`).
Ejemplo: `pip install "talosbrowser-0.2.0-py3-none-any.whl[vision,fast]"`.
Referencia de API (clases y métodos, generada del código): `pip install "talosbrowser[docs] @ git+https://github.com/talos-browser/talosbrowser"` y `python docs/generar_api.py` la escribe en `docs/api/` (ignorada por git; ~8 s, ~5 MB).

En Windows, si `pip install` falla con `OSError: [Errno 2] No such file or directory` sobre un archivo de
`playwright\driver\package\...`, la ruta del venv es demasiado larga (el paquete de Playwright trae rutas hondas; medido
el 2026-10-21 con un venv bajo una carpeta de unos 190 caracteres): crea el venv en una ruta corta, como `C:\envs\talos`, o
activa las rutas largas de Windows.

Después, descarga el navegador una sola vez:

```bash
playwright install chromium
```

> Para regenerar los artefactos distribuibles: `python -m build` → crea `dist/talosbrowser-0.2.0-py3-none-any.whl`
> y el `.tar.gz`. Medido en un venv 3.12 limpio: el wheel se instala, `talos --help` y `talos sources` corren, y cada
> extra instala e importa. El wheel trae los `.py`, `py.typed`, la lista pública de sufijos
> (`talos/data/public_suffix_list.dat`, MPL-2.0), `LICENSE`, `NOTICE` y los metadatos; no trae `tests/` ni `bench/`. Los
> pesos que el detector descarga junto al paquete (`talos/captcha/_weights/`) quedan fuera del wheel y del `.tar.gz`;
> antes se colaban si se construía en una carpeta donde ya se habían bajado (`tests/test_py_typed.py`).
>
> **OCR con LegereOCR.** No es un extra: `legereocr` no está en PyPI, así que se instala desde su repositorio
> (`pip install "git+https://github.com/legere-ocr-full/legereocr"`) y se usa con `Talos(ocr=LegereOcr())`.

### Plataformas

Windows y Linux, Python 3.10 a 3.14 (3.15 se prueba, pero `onnxruntime` aún no publica rueda para él: sin `[detector]`).
La suite completa (`pytest tests`) corre con Chromium real de Playwright en ambos sistemas; algunas pruebas se omiten
por plataforma (DPAPI y Job Object solo en Windows; `/proc`, modos de archivo y Xvfb solo en Linux) o por extras que
no se instalaron. macOS no se midió.

Lo que cambia en Linux, medido:

- **Candados.** El perfil (`ProfileLock`) y `machine_wide` usan `fcntl.flock`: las pruebas con procesos *spawn* (otro
  proceso recibe `ProfileInUseError`, el SO suelta el candado si el dueño muere, tope de préstamos por máquina)
  pasan en el disco ext4 de WSL y también sobre `/mnt/c` (drvfs).
- **Sobre NFS** (medido el 2026-10-21; servidor `nfsd` del kernel en un contenedor con el export en `sync`, clientes en
  otros contenedores del daemon de WSL, NFSv3 con NLM y NFSv4.2). Entre **dos clientes distintos** (dos contenedores,
  cada uno con su cliente NFS del kernel): `fcntl.flock` y `fcntl.lockf` excluyen en las dos versiones (`EAGAIN` al
  segundo, `TOMADO` al soltar), `O_EXCL` deja un solo ganador (300 nombres, 0 dobles) y `os.replace` no entrega
  lecturas truncadas ni que retrocedan. Con el montaje en el mismo cliente, las pruebas de candados (perfil, cuentas,
  `machine_wide`, ledger, journal, hostgate) pasan con `storage_dir` y `--basetemp` en el montaje: 26 archivos de
  prueba, v3 y v4.2. Lo que cambia: (1) **el costo**: crear, escribir y
  reemplazar un archivo pequeño tarda ~200 ms (0,1 ms en disco local) porque el servidor confirma cada operación; un
  `flock` sin disputa, 2 ms en v3 y 0 en v4. (2) **La visibilidad no es inmediata**: un lector en otro cliente ve el
  `os.replace` del escritor con retraso de la caché de atributos (segundos); el dato nunca llega a medias. (3) **El
  tamaño de un archivo en escritura** lo ve en 0 otro proceso durante más de 60 s, aunque el dueño ya haya escrito. (4) En
  NFSv4, dos montajes del MISMO export en el MISMO cliente con opciones distintas (`nosharecache`) no se excluyen entre
  sí con `flock` (el cliente concede el candado en local por la delegación): se midió con dos montajes en un
  contenedor; con un solo montaje por máquina, o con montajes iguales (comparten superficie), no ocurre. Un volumen
  NFS de Docker reutilizado por varios contenedores del mismo anfitrión es un solo montaje. Las pruebas con Chromium
  real y el perfil en el montaje (cuentas, hostgate, caché de recursos, perfil sellado) también pasan en v3 y v4.2.
- **Secretos en reposo sin DPAPI** (`talos/seal.py`). Con una clave de sellado, `.talos_session`, `.talos_account`,
  la caché HTTP (`http_cache`: metadatos y cuerpos con identidad) y `TalosSession.save` van cifrados con
  AES-256-GCM. La cabecera lleva versión e id de la clave, y el AAD ata cada archivo a su uso y a su identidad
  (carpeta del perfil, nombre de la cuenta, entrada de la caché): el archivo de una cuenta puesto en la carpeta de
  otra no se abre aunque la clave sea la misma. La clave (32 bytes) sale de `Config.seal_key` (o del `seal_key=` de
  cada API), de `TALOS_SEAL_KEY` (base64) o de `TALOS_SEAL_KEY_FILE`, en ese orden. Mal formada, o con el archivo
  ausente, es un error claro (`SealKeyError`) y no se escribe nada en claro. No va a logs, `repr`, mensajes ni
  archivos: solo un id de 8 bytes derivado con HMAC.
- **En Docker, como secreto.** Compose monta el archivo en `/run/secrets/<nombre>`; el volumen guarda los datos y el
  secreto queda fuera de él:

```yaml
services:
  talos:
    environment:
      TALOS_SEAL_KEY_FILE: /run/secrets/talos_seal_key
    secrets: [talos_seal_key]
    volumes: [talos-datos:/data]
secrets:
  talos_seal_key:
    file: ./talos_seal_key   # openssl rand -base64 32 > talos_seal_key (o talos.seal.generate_key())
volumes:
  talos-datos:
```

- **Una clave por cuenta.** Con varias cuentas, dale a cada contenedor su secreto (`examples/docker/docker-compose.yml`
  monta `talos_seal_key_a` y `talos_seal_key_b`). La atadura impide abrir el archivo de una cuenta en la carpeta de
  otra, pero con una clave común quien la saque de un contenedor (la memoria de Python, `/run/secrets`) abre también
  el volumen de la otra cuenta.
- **Permisos del archivo de la clave.** Si `TALOS_SEAL_KEY_FILE` es legible o escribible por el grupo u otros, o es
  de otro usuario que no sea root, sale una vez por archivo el aviso `seal_key_file_permissions` (con la ruta, el modo
  y el dueño; nunca la clave), como hace `ssh` con una llave privada; no es un error y la clave se usa igual. Bajo `/run/secrets/` no se avisa: Compose monta
  allí el archivo del host con su modo (medido: un secreto `0644` en el host aparece `0644` dentro), y ese montaje
  solo lo ve el contenedor. En Windows no se mira (allí mandan las ACL). Medido en el contenedor: el secreto de
  Compose con `0400` o `0644`, 0 avisos; la misma clave `0644` montada en otra ruta, 1.
- **La clave en la memoria.** Talos guarda la clave derivada en un `bytearray` y, con `TALOS_SEAL_KEY_FILE`, lee el
  archivo sin búfer intermedio y borra cada paso (bytes leídos, base64, crudo). `TalosBrowser.stop()` con
  `seal_profile=True` borra las claves de la caché (`talos.seal.forget_keys()`, también a mano); una `SealKey`
  borrada da `SealKeyError` en vez de sellar con ceros. Medido en Linux leyendo `/proc/<pid>/mem` de un proceso hijo
  (cryptography 50, Python 3.12): antes, tras `stop()` la clave AES seguía en 3 sitios; ahora, en 0, y el crudo y
  el base64 del archivo en 0 (`tests/test_seguridad_cuentas_sellado_real.py`). Límites: con `TALOS_SEAL_KEY` en el
  entorno su base64 sigue en `os.environ` y en el bloque de entorno del proceso (3 copias medidas), por eso el
  compose usa el archivo; una clave dada como `str` o `bytes` (`Config.seal_key`, `seal_key=`) es del llamador y
  Python no la borra; mientras Talos corre la clave está en claro en su memoria, que puede ir al swap (sin `mlock`
  ni `memfd_secret`).
- **Recrear el contenedor.** Con los mismos volúmenes y el mismo secreto, las sesiones vuelven. Se midió con Docker en
  WSL: tres contenedores seguidos sobre el mismo volumen, y volvieron la sesión del perfil, la cuenta, la
  `TalosSession` y la caché. Sin el secreto, cada archivo sellado queda ausente con un aviso que da la causa
  (`session_restore_unreadable`: «sellado con la clave … y no hay clave de sellado»). Se vuelve a iniciar sesión, y
  lo sellado no se reescribe en claro: queda intacto y volvió al poner otra vez el secreto. Con otra clave pasa lo
  mismo («sellado con otra clave»), pero lo siguiente que se guarda se sella con la clave nueva: así se rota. Perder
  el secreto es perder esas sesiones; guárdalo con tus otros secretos.
- **Sin clave**, como antes: `.talos_session`, `.talos_account` y la caché van en claro con permiso `0600` y se
  ignoran si son de otro usuario. Sale un aviso `seal_plaintext` por proceso y uso, y `TalosSession.save` se niega
  sin `allow_plaintext=True`. Talos no genera una clave por su cuenta. Dentro del mismo volumen solo protegería de
  copiar un archivo suelto, porque quien tiene el volumen tiene la clave. Fuera de él, recrear el contenedor
  perdería todas las sesiones sin aviso.
- **Migración.** Lo que estaba en claro se sigue leyendo y se reescribe sellado al guardar (en la caché, cuando
  vuelve a guardarse cada entrada). Con clave, un archivo en claro se sigue aceptando: quien pueda escribir en el
  volumen podría plantar uno, como antes.
- **Lo que no cubre.** Sin `seal_profile`, el perfil del propio Chromium. Se midió en WSL con Playwright 1.61: las
  cookies persistentes van con prefijo `v10` y se descifran con la clave fija que Chromium usa en Linux sin llavero
  («peanuts»), así que valen lo mismo que en claro, y `Local Storage`, IndexedDB y la caché HTTP del perfil guardan
  el valor tal cual. La caché de subrecursos compartida (`resource_cache`, `shared`) queda en claro, pero solo guarda
  lo que una caché compartida puede guardar. Quien controle el contenedor en marcha lee la clave (`/run/secrets`, la
  memoria de Python y del driver de Playwright). A Chromium no le llega: `Config.browser_env_scrub` (por defecto) le
  quita `TALOS_SEAL_KEY` y las API keys del entorno; sin eso, cada renderer la llevaba en su memoria (medido).
- **Perfil sellado** (`Config(seal_profile=True)`, opt-in, `talos/sealedprofile.py`). Con el navegador cerrado, el
  perfil de Chromium queda en disco solo como `<perfil>/.talos_profile`: un tar comprimido (zlib 1) y sellado con
  AES-256-GCM en trozos de 1 MiB, atado a la carpeta del perfil, con el id del archivo, el número de trozo y una marca
  de último trozo en el AAD (un trozo cambiado, quitado, reordenado o de otro archivo no abre). Al abrir el contexto
  se descifra en una carpeta en RAM (`/dev/shm/talos-<uid>/…`, `0700`, o la de `seal_profile_dir`) y Chromium
  corre allí; al cerrar se sella a un temporal, se publica con `os.replace` y `fsync`, y solo entonces se
  borra la RAM y se suelta el candado del perfil, así que otro proceso que esperaba el candado abre lo último que se
  selló (probado con dos dueños: con el orden al revés, la prueba falla). Sin clave es `SealKeyError` antes de
  lanzar; con otra clave, o el sellado de otra cuenta, es `SealedProfileError` y lo sellado queda intacto; con el
  flag apagado, un perfil sellado da error en vez de abrir uno vacío encima. Un perfil en claro de antes se sella
  la primera vez y se borra del disco (con una marca que deja retomar la migración si se corta).
  - *Medido en WSL* (Chromium real, centinela en una cookie persistente, `localStorage` e IndexedDB): con el
    navegador cerrado, el centinela no aparece en ningún archivo del perfil (ni en UTF-16) y en disco quedan solo
    `.talos.lock`, `.talos_profile` y, si se usa, `.talos_session` (sellado aparte); al reabrir con la clave vuelven
    la cookie, `localStorage` e IndexedDB.
  - *Qué no protege.* Mientras el navegador está abierto el perfil está en claro en la RAM (tmpfs): lo lee el mismo
    usuario, root o quien controle el contenedor, y una máquina con swap puede llevar páginas de tmpfs al disco. El
    tamaño del sellado se ve. Borrar el perfil en claro al migrar no es un borrado seguro (en el disco pueden quedar
    bloques): si estuvo en claro, conviene renovar esas sesiones. Las cachés del navegador (`Cache`, `Code Cache`,
    GPU), los volcados de fallos y `BrowserMetrics` no se sellan: se descartan, y cada sesión empieza con la caché
    HTTP vacía. `resource_cache` con `scope="identity"` (el defecto) sigue encendida: su carpeta `TalosResourceCache` va dentro de la carpeta en RAM de la identidad, sirve dentro de la sesión, se borra al cerrar y no deja nada en el disco (con `browser_model="shared"`, que no abre el perfil sellado, es solo RAM).
  - *Descargas y temporal.* Las descargas van a `<carpeta en RAM>/descargas` (`downloads_path`), no al temporal de
    Playwright, y se borran al cerrar. Antes iban a `/tmp/playwright-artifacts-*`: medido en WSL, con
    `kill_on_close` y un `kill -9` el archivo descargado quedaba allí en claro (el vigía mata al driver sin que
    limpie), en el disco o en la capa del contenedor; ahora no (`tests/test_seguridad_cuentas_real.py`, que falla
    sin el arreglo). Lo que sigue en el temporal: la memoria compartida de Chromium (con `--disable-dev-shm-usage`
    son archivos `/tmp/.org.chromium.Chromium.*` ya borrados pero abiertos, 181 en una sesión medida) y, con
    `browser_model="shared"`, las descargas y los archivos de trabajo de las trazas (por lectura del código). Si
    `/tmp` no es tmpfs sale una vez el aviso `seal_profile_tmp_on_disk`; en Docker, monta `/tmp` como `tmpfs` (lo
    hace el compose de ejemplo).
  - *Trazas y diario.* Con `Config.trace` la traza lleva capturas, el DOM y las cabeceras con `Cookie`. Con el perfil
    sellado Playwright la graba en la RAM (`traces_dir` y el `.zip`), se sella con la clave en
    `<evidence_dir>/<label>_trace.zip.sealed` y el claro se borra; si el sellado falla, no queda traza.
    `talos.sealedprofile.open_trace(ruta)` la abre (sin clave o con otra, error y nada escrito) para
    `playwright show-trace`. Con `browser_model="shared"` o `cdp_url` el `.zip` también se sella, pero los archivos
    de trabajo van al temporal de Playwright. El diario de `checkpoint_path` (lleva la URL entera de cada paso, con
    la query) se guarda sellado (`0600`, `os.replace`); `resume` lo abre con la clave, y sin ella o con otra es un
    error, nunca un diario nuevo encima. Va atado a su uso, no a la identidad. Medido en Linux con Chromium real:
    tras cerrar, ningún archivo del disco tiene la cookie (`tests/test_seguridad_cuentas_sellado_real.py`); antes quedaba
    `<label>_trace.zip` en claro. En Windows (`seal_profile` no aplica) traza y diario siguen en claro.
  - *`kill -9`.* Probado matando el proceso de Python con Chromium abierto y también a mitad del sellado: en el
    disco no queda nada en claro, el `.talos_profile` es idéntico al anterior y abre, y el temporal (cifrado) se
    borra al abrir. Lo hecho en la sesión muerta sigue en la RAM con su marca: la siguiente apertura con la clave lo
    reusa (aviso `profile_seal_recovered`) y lo sella al cerrar. Si la RAM se pierde antes (reinicio, contenedor
    recreado), se pierde lo de esa sesión y queda lo sellado en el último cierre limpio. Si el sellado falla al
    cerrar (p. ej. disco lleno), el cierre no lanza: sale `profile_seal_failed` en el log, lo sellado antes queda
    intacto y lo nuevo, en la RAM con su marca, para la siguiente apertura.
  - *Coste* (`bench/perfil_sellado.py`, WSL, perfil de 30 páginas con cookies, `localStorage`, IndexedDB y un
    service worker; la CPU es compartida): 6,5 MB en disco, de los que 3,1 MB se sellan (el resto son cachés);
    sellado de 1,7 MB con datos al azar (0,04 MB si se repiten). Sellar 0,13 s y abrir 0,07 s (medianas de 5); un
    ciclo abrir+cerrar de `context()` tardó 1,30 s sellado frente a 1,36 s sin sellar (el lanzamiento de Chromium
    domina; la diferencia es ruido). Con 100 MB al azar: sellar 4,6 s, abrir 1,5 s y +8 MB de memoria (va por
    trozos). El nivel 6 de zlib achicó un 2 % más y selló 2,4 veces más lento.
  - *En Docker* (Docker de WSL, Python 3.12, usuario sin root, sin red, Xvfb) pasan las mismas 46 pruebas que en
    WSL, `kill -9` incluido. El `/dev/shm` de fábrica es de 64 MB y lo comparte Chromium: un perfil de 100 MB en
    claro no cupo y dio `SealedProfileError` («sin espacio en la carpeta en RAM»), con la RAM limpia y el sellado
    intacto. Dale `--shm-size=512m` (`shm_size:` en Compose) o un `tmpfs` y apunta `seal_profile_dir` a él. Por
    debajo de 256 MB libres sale el aviso `seal_profile_low_ram`; una `seal_profile_dir` que no es tmpfs se usa con
    el aviso `seal_profile_dir_not_ram`, porque entonces el claro toca el disco.
  - *Workers de `run_concurrent`.* Copiar el sellado de la base no sirve (va atado a su carpeta: el worker daba
    el error de otra identidad), así que cada worker se siembra re-sellando el de la base para su carpeta, trozo a
    trozo y sin descomprimir (`sealedprofile.seed_copy`): el claro solo pasa por la memoria, un trozo de 1 MiB a
    la vez. La siembra no toma candados (el worker 0 abre la base sin espera y nunca la encuentra ocupada, y sin
    candados no hay orden que pueda interbloquear): el sellado del disco siempre está entero porque se publica con
    `os.replace` (probado en Linux con la base re-sellándose en bucle mientras se sembraban 15 workers: todos
    abrieron una versión entera). El worker recibe lo del último cierre de la base, no lo que la base tenga abierto
    en ese momento; las cookies de sesión (`.talos_session`) viajan re-selladas. Una base aún en claro se sella
    directo al worker; si a la vez su dueño empieza a migrarla, lo leído se descarta y se espera su sellado (hasta
    30 s). Con Chromium real (WSL y Windows simulado): un lote de 4 consultas con 2 workers vio la cookie y
    `localStorage` de la base en las 4, el worker también IndexedDB, y el centinela no apareció en ningún archivo
    de `storage_dir`.
  - *Watchdog de `item_budget_s`.* Busca el Chromium del ítem por su `--user-data-dir`, que con el perfil sellado
    es la carpeta en RAM (`sealedprofile.data_dir_for`). Antes buscaba la del disco, no lo hallaba y se abstenía;
    con Chromium real en WSL y un servidor que tarda 40 s en responder, el ítem con presupuesto de 4 s salió bien
    (`ok=True`) a los 41,9 s. Ahora lo mata dentro del presupuesto (`watchdog_kill`), y el sellado queda entero y
    abre.
  - *`talos export-profile`/`import-profile`.* De un perfil sellado se exporta solo `.talos_profile` tal cual (y
    `.talos_session` con `--include-session`) más un manifiesto con la carpeta a la que va atado, nunca un claro,
    aunque quede alguno en la carpeta. Al importar con otro nombre de cuenta o en otro `storage_dir` se re-sella
    para la carpeta de destino con la clave (`seal_key=`, `TALOS_SEAL_KEY` o `TALOS_SEAL_KEY_FILE`); sin clave es
    `SealKeyError`, y con otra clave, `SealedProfileError` («otra clave») antes de crear nada. Importar toma el
    candado del perfil (abierto → `ProfileInUseError`) y rechaza mezclar el sellado con datos en claro. La marca de
    la RAM guarda el id del sellado extraído: si en el disco hay otro (importado encima de la RAM de un dueño
    muerto), manda el disco; antes se reusaba la RAM y lo importado se perdía al cerrar.
  - *Volver a un sellado viejo* (copiar encima un `.talos_profile` anterior de la misma cuenta) no se detecta:
    vuelve ese estado sin aviso (hay una prueba que lo fija). Un contador o una marca en el mismo volumen, sea en
    `.talos.lock`, en otro archivo o dentro del sellado, lo copia igual quien copia el sellado viejo; uno en la RAM
    se pierde al reiniciar el contenedor, que es justo cuando actúa quien tiene el disco. Haría falta un contador
    monótono fuera de su alcance (otro servicio, un TPM), y no se hizo.
  - *Llavero del sistema (descartado).* Con `--password-store=gnome-libsecret`, Chromium cifraría las cookies con
    una clave del llavero, pero pide un servicio Secret Service en D-Bus: en WSL volvió a `v10` sin avisar, y la
    imagen de Playwright trae libsecret y `dbus-daemon` pero ningún servicio. Aunque lo hubiera, `os_crypt` solo
    cifra cookies y contraseñas: `Local Storage`, IndexedDB y la caché quedaron en claro en los tres modos medidos
    (`basic`, `gnome-libsecret` y sin flag).
  - *En Windows* `seal_profile` no cambia nada (un aviso `seal_profile_not_applied` por proceso): DPAPI protege los
    valores de `Cookies`, y el resto del perfil queda bajo los permisos de la carpeta del usuario, como antes.
- **En Windows** manda DPAPI como antes, aunque haya clave; un archivo AES se abre allí si se da la clave. Los
  archivos DPAPI van atados al usuario y al equipo y, desde g3, a lo mismo que su AES: `.talos_session` a la carpeta
  del perfil, `.talos_account` al nombre de la cuenta y cada entrada de `http_cache` a su archivo (formato `TSC2D`;
  copiado al perfil de otra identidad no abre, `tests/test_dpapi_atado_proposito_contexto.py`). `TalosSession.save` sigue atado solo a su
  uso, como su AES. Un archivo `TSC1D` de antes (sin atar) no dice de quién es, así que desde i1 **no se abre por
  defecto** (como uno de otra identidad: sin sesión, se vuelve a iniciar y el siguiente guardado lo pisa con `TSC2D`;
  un aviso por proceso, sin contenido). Para conservarlo: `talos migrate-dpapi <storage_dir>` o
  `talos.session_cookies.migrate_v1` (perfiles), `SessionHost.migrate_dpapi_v1()` (almacén de una cuenta), o
  `TALOS_DPAPI_REJECT_V1=0`; quien lo hace afirma que esas carpetas son suyas y acepta la copia de otra cuenta que
  haya en ellas en ese momento (`tests/test_dpapi_v1_rechazado.py`). La migración no
  ata a través de un enlace o una unión (carpeta o archivo), ni la carpeta de paso de `run_concurrent`
  (`<carpeta>.tmp-<pid>.<16 hex>`), ni el almacén de otra cuenta cuyo nombre Windows confunde con el de esta; una identidad así
  sale como `error:` en el informe y no detiene a las demás (`tests/test_revision_tsc1d_migracion.py`).
- **Chromium.** `playwright install chromium` baja el navegador, pero en una Ubuntu mínima faltó `libasound.so.2`
  (paquete `libasound2t64`): sin ella Chromium muere al lanzarse. Se resuelve con `playwright install-deps` (pide
  `sudo`) o con el paquete del sistema.
- **Identificador de hilo.** Linux reutiliza el de `threading.get_ident()` en cuanto un hilo termina (en Windows no
  pasa), y un hilo nuevo pasaba por el dueño de uno muerto: `ProfileLock` lo tomaba por reentrante y `save_session`
  lo dejaba guardar fuera del hilo dueño. El dueño se anota ahora con un número propio de cada hilo
  (`talos._hilo.hilo_id`), igual en hostgate. Comprobado en WSL y con pruebas que simulan el ident heredado en
  cualquier SO.
- **Zip de perfiles.** `import_profile` rechaza ahora en todos los SO las entradas con `\` o unidad (`C:`); antes en
  Linux pasaban.
- **Pesos del detector.** Si el paquete está en un `site-packages` de solo lectura, los pesos YOLOX se descargan a
  `~/.cache/talosbrowser/weights` (o a `TALOS_WEIGHTS_DIR`) en vez de fallar.
- **macOS** no se probó.

### Docker

`Dockerfile` en la raíz y un ejemplo para varias cuentas en `examples/docker/` (`docker-compose.yml` y `cuenta.py`).
Todo lo de abajo se midió el 2026-10-21 con el Docker de WSL2 (Ubuntu 24.04, Docker 29.6, Chromium de Playwright 1.64), con la CPU compartida con otras cargas: las cifras de tiempo valen como orden de magnitud.

```bash
docker build -t talos .                                   # extras por defecto: fast
docker build -t talos --build-arg TALOS_EXTRAS=fast,read,pdf .
head -c 32 /dev/urandom > clave1 && chmod 0400 clave1   # clave de sellado de la cuenta, fuera del volumen; la lee el uid 1000
docker run --rm --security-opt seccomp=examples/docker/seccomp-chromium.json --shm-size=512m --tmpfs /tmp:size=256m \
  -v talos-cuenta1:/data -v "$PWD/examples/docker:/scripts:ro" -v "$PWD/clave1:/run/secrets/clave:ro" \
  -e TALOS_SEAL_KEY_FILE=/run/secrets/clave -e TALOS_CUENTA=cuenta1 talos python /scripts/cuenta.py
docker compose -f examples/docker/docker-compose.yml run --rm cuenta-a   # varias cuentas, ver el ejemplo
```

- **Imagen.** Base `python:3.12-slim` (179 MB) + Talos con `[fast]` + `playwright install --with-deps chromium` +
  Xvfb y tini: **2,07 GB**, 5 min 20 s de construcción. La alternativa, la imagen oficial de Playwright para Python
  (`mcr.microsoft.com/playwright/python:v1.64.0-noble`, Apache-2.0; `--build-arg BASE_IMAGE=... --build-arg
  PW_PATH=/ms-playwright --build-arg UID=1002`), da 3,92 GB (la base sola, 3,52 GB) con el mismo arranque: se eligió
  la slim. Corre como usuario `talos` (uid 1000), no root; lo único escribible es `/data` y el HOME.
- **Pantalla.** El modo por defecto (`Headless.INVISIBLE`) lanza Chromium con ventana y en Linux sin servidor X muere
  al arrancar (`TargetClosedError`, medido). El entrypoint levanta un Xvfb privado si no hay `DISPLAY`
  (`TALOS_XVFB=0` lo apaga). `NEW` y `OLD` no lo necesitan. Xvfb pide una cookie (`XAUTHORITY`, `0600`): sin ella
  escuchaba también en un socket abstracto, que va con la red y no con `/tmp`, y otro contenedor con la red
  compartida (`network_mode: host` o `service:…`) se conectaba sin autenticarse y podía ver y teclear en el
  navegador de la cuenta (medido; ahora recibe `Failed`). `TALOS_XVFB_AUTH=0` vuelve a lo de antes.
- **`/tmp` en tmpfs.** Chromium pone allí su memoria compartida (con `--disable-dev-shm-usage`) y Playwright sus
  temporales; en la capa del contenedor tocan el disco. El compose monta `tmpfs: /tmp:size=256m` (medido: Chromium
  con ventana y las descargas funcionan con ese `/tmp`, que Docker monta `noexec`).
- **`/dev/shm`.** Sin `seal_profile` no hace falta `--shm-size`: Playwright lanza Chromium con `--disable-dev-shm-usage` (visto en el
  cmdline de los procesos) y, con 20 pestañas de 40 canvas de 2500×2500 cada una, el pico de `/dev/shm` fue 0 MB y
  ninguna se cayó con 64 MB ni con 8 MB. Talos no añade nada. (Un Chrome ajeno por `cdp_url` sí usaría `/dev/shm`:
  ese caso no se midió.)
- **Zombis.** Sin init (Python como PID 1): **40 zombis tras 10 lanzamientos**; con tini (la imagen) o con
  `docker run --init`: **0**. Por eso el `ENTRYPOINT` es `tini -s` (también sirve junto con `--init`).
- **Sandbox de Chromium.** Playwright lanza con `--no-sandbox` mientras `chromium_sandbox=False` (el valor por
  defecto de Talos): entonces la barrera frente a una página hostil es solo el contenedor, y un renderer con
  ejecución corre con el uid de Talos. Con `chromium_sandbox=True` y el seccomp por defecto de Docker, Chromium no
  arranca (`Chromium sandboxing failed!`): ese perfil prohíbe crear espacios de usuarios sin `CAP_SYS_ADMIN`.
  `examples/docker/seccomp-chromium.json` es el perfil por defecto de Docker (moby/profiles, Apache-2.0, ver
  `NOTICE`) con cuatro reglas más, marcadas `TalosBrowser:` y generadas por `docker/seccomp_chromium.py`: `clone` y
  `unshare` pueden crear espacios de usuarios, PID y red (pero no de montajes, cgroups, UTS ni IPC), y `chroot`. El
  compose lo usa con `cap_drop: ALL` y `no-new-privileges`, sin `SYS_ADMIN` ni `--privileged`, y `cuenta.py` lanza con
  `chromium_sandbox=True`. Medido con la imagen y el Docker de WSL (29.6): `cuenta.py` arranca y abre su perfil
  sellado (con el compose y con el `docker run` de arriba, dos veces sobre el mismo volumen), 7 procesos de Chromium corren en otro espacio de usuarios y `test_chromium_sandbox_en_el_cmdline_de_los_procesos`
  pasa con `[True]` y `[False]`; sin el perfil, el mismo `cuenta.py` da `Chromium sandboxing failed!`. Negando también
  el espacio de red, Chromium no arranca. Lo que se cede: el código del contenedor puede crear espacios de usuarios,
  que el perfil por defecto cierra porque exponen más del kernel. En un host con AppArmor que restrinja los espacios
  de usuarios sin privilegios (Ubuntu 24.04 de fábrica, `kernel.apparmor_restrict_unprivileged_userns=1`) puede no
  bastar (HIPÓTESIS: el kernel de WSL no trae esa restricción). Si Chromium no arranca, `chromium_sandbox=False`.
- **Zona horaria, idioma y fuentes.** La variable `TZ` **no** llega a Chromium (con `TZ=America/Bogota` la página vio
  `UTC`): se fijan con `Config(timezone="America/Bogota", locale="es-CO")` (verificado: `Intl` da la zona, el
  desfase y `1.234.567,891`). La imagen trae unas 50 fuentes; latín con ñ, cirílico, árabe, devanágari, CJK y emoji
  se dibujan sin recuadros.
- **Memoria y arranque.** Un contexto (`invisible` o `new`): 12 procesos, RSS sumado ≈1030 MB (cuenta las páginas
  compartidas varias veces) y PSS ≈365 MB; `old` (headless-shell): 7 procesos, RSS ≈480 MB, PSS ≈189 MB. Arranque en
  frío (`start()` + `context()`): 1,4–2,0 s en `invisible`/`new` y 0,9–1,3 s en `old`; primera página local, 0,1–0,25 s.
  El compose pone `mem_limit: 1536m` sin swap por cuenta (un navegador cabe; ajusta si abres más pestañas).
- **Volúmenes y aislamiento.** Un volumen por cuenta o grupo en `/data` (perfiles en `/data/.talos/profiles/`).
  Medido con `--cap-drop ALL`, `--memory 1536m`: la cuenta A guarda una cookie persistente, la segunda corrida la
  recupera desde su volumen, la cuenta B en otro volumen arranca con cero cookies. **Dentro de un mismo volumen las
  identidades comparten disco** (su aislamiento allí es el de `profile_path`): no montes un volumen compartido entre
  cuentas que no deban verse. Un volumen con nombre hereda el dueño `talos`; un montaje de carpeta del host necesita
  `chown 1000`. Las carpetas se llaman como la identidad y los logs dicen `identity=<cuenta>`; con
  `Config(hide_identity=True)` la carpeta es `h_<HMAC>` y los logs de Talos llevan ese alias (la sal va sellada en
  `<storage_dir>/.talos_names`; `tests/test_seguridad_cuentas_sellado.py`), también en la carpeta de la cuenta
  (`.talos_accounts/h_<HMAC>`) cuando se abre con `TalosBrowser.account`. No renombra perfiles ya creados, y un
  `SessionHost` creado a mano (sin `folder_name=`) y los mensajes de error siguen con el nombre: no uses un correo como
  identidad.
- **Clave de sellado y perfil sellado.** En Linux no hay DPAPI. El compose monta a cada cuenta su secreto
  (`/run/secrets/talos_seal_key_a`, `…_b`; 32 bytes o su base64) y fija `TALOS_SEAL_KEY_FILE`: con él, las cookies de sesión, el
  estado de la cuenta y la caché HTTP van sellados (`talos.seal`, ver «Sesión e identidad»), y `cuenta.py` enciende
  `seal_profile=True`, así que con el contenedor parado el volumen solo guarda `.talos_profile` sellado (cookies,
  historial, `localStorage`, IndexedDB) y el candado; mientras corre, el perfil en claro vive en `/dev/shm`. Por eso
  el compose sí pone `shm_size: 512m` (el `/dev/shm` de fábrica, 64 MB, no basta para un perfil con historial; ver
  «Perfil sellado»). Sin la clave, `seal_profile` falla antes de lanzar, nunca abre en claro. Las cachés del
  navegador no se guardan con el perfil sellado (se rehacen en la siguiente corrida).
  Medido con la imagen construida (2,02 GB), `--cap-drop ALL`, `no-new-privileges` y `--shm-size=512m`:
  la cuenta A guarda una cookie persistente, una de sesión y un valor en `localStorage`, y en un contenedor nuevo los
  tres vuelven; la cuenta B, en su volumen, no ve ninguno; con otra clave sale `SealedProfileError` («archivo sellado
  con otra clave») y sin clave `SealKeyError`, sin lanzar Chromium; con los contenedores parados, el volumen de A
  solo tiene `.talos_profile`, `.talos_session` (sellado) y `.talos.lock`, y el centinela no aparece en ningún archivo.
- **Docker Desktop en Windows.** El backend WSL2 es una VM aparte con su propia caché de páginas, que por defecto no
  devuelve a Windows; los perfiles con caché grande la inflan (medido sin Docker, en WSL2: ver
  [`DISENO.md`](DISENO.md)). Mitigaciones: `clean_profile_cache=True`, límites por contenedor y, en
  `.wslconfig`, `[wsl2] memory=` y `autoMemoryReclaim=gradual`. No se midió con Docker Desktop.
- **Pruebas dentro del contenedor.** Imagen con `[all,batch,mcp,tsa,warc,otel,dev]`. Los archivos de navegador,
  sesión, cuentas, candados, caché de recursos y `test_click_nav_real`: 192 aprobadas, 3 omitidas, 0 fallidas. Las 4 de
  `test_browser_cdp.py` fallaban porque el Chromium que la propia prueba lanza a mano lleva sandbox; ahora recibe
  `--no-sandbox` si existe `/.dockerenv`. Suite completa dentro del contenedor (una vez, 23 min 20 s): **2943 aprobadas, 26 omitidas, 1 fallida**; la
fallida es `test_recursos_opt.py::test_chromium_sandbox_en_el_cmdline_de_los_procesos[True]`, que pide el sandbox
real y en el contenedor por defecto no arranca (ver «Sandbox» arriba), no un fallo de Talos. Ahora esa prueba se
omite donde el kernel o el seccomp no dejan crear un espacio de usuarios y pasa con `seccomp-chromium.json`.

## Configuración requerida

### 1. Modelo (API key + link + nombre)

El modelo es enchufable vía `OpenAICompatModel`, que funciona con **cualquier endpoint OpenAI-compatible**.
Necesitas: **API key**, **base_url** y **nombre del modelo**. Solo hace falta si el sitio tiene captcha o si la
receta usa la escalera LLM/visión o el agente explorador.

```python
import os
from talos.models.openai_compat import OpenAICompatModel

model = OpenAICompatModel(
    model="accounts/fireworks/models/qwen3p6-plus",
    base_url="https://api.fireworks.ai/inference/v1",
    api_key=os.environ["FIREWORKS_API_KEY"],      # nunca en el código
)
```

| Proveedor | base_url | modelo de ejemplo |
|---|---|---|
| **Fireworks** | `https://api.fireworks.ai/inference/v1` | `accounts/fireworks/models/qwen3p6-plus` |
| **Ollama** (local, gratis) | `http://localhost:11434/v1` | `qwen2.5vl` |
| **DashScope** (Qwen nube) | `https://dashscope-intl.aliyuncs.com/compatible-mode/v1` | `qwen-vl-max` |
| **OpenRouter** | `https://openrouter.ai/api/v1` | `qwen/qwen2.5-vl-72b-instruct` |

> Para leer captchas o usar el peldaño de visión, el modelo debe ser **de visión**.

**Razonamiento apagado por defecto.** `OpenAICompatModel` manda `reasoning_effort="none"` en la extracción (y con ella
en el agente `explore` y el enrutador de recetas), como ya hacía al leer captchas: con el razonamiento encendido los
modelos fallan más. Medido el 2026-10-22 con una extracción mínima, 2 llamadas por condición: `qwen3.7-plus` pasa de
607-724 tokens de razonamiento y 11-13 s a 0 y 1,7 s; `mimo-v2.6-pro`, de 32-33 tokens y 2,1-2,4 s a 0 y 1,6-1,8 s; la
respuesta fue la misma. Se cambia por instancia: `extract_reasoning_effort="low"` (o lo que acepte el proveedor) lo
enciende y `None` no manda el parámetro (decide el proveedor). Si el endpoint rechaza el parámetro, Talos repite la
llamada sin él y lo recuerda. En la CLI (`talos explore`, `talos describe`): `TALOS_REASONING_EFFORT` (`provider` = no
mandarlo).

**Qué modelo poner (y uno por tarea).** Por costo, lo medido es con `qwen3.7-plus` y `mimo-v2.6-pro` (por
`OpenAICompatModel`): enrutador de recetas 98,3–100 % de aciertos en los pedidos resolubles y `explore` con
`observation="indexed"` 27 de 27 recetas buenas con cada uno (100 % [88-100]) en los 9 portales sintéticos (ver las
secciones de abajo; con esas cifras ninguno de los dos es mejor de forma medible). Quien quiera pagar más al ARMAR
recetas puede usar Claude con `AnthropicModel` (`pip install 'talosbrowser[anthropic] @ git+https://github.com/talos-browser/talosbrowser'`; por defecto `claude-opus-5-5`,
`effort="low"`: en Opus 5.5 el razonamiento no se puede apagar, solo graduar; nunca manda `temperature` ni `thinking`;
la salida estructurada va por `output_config.format`; un rechazo o un corte por `max_tokens` es una excepción, no un
dato). **`AnthropicModel` está probado con un cliente falso y contra el SDK real sin red (la forma de la petición y la
transformación de los esquemas de Talos), pero NO medido contra la API de Claude: no hay clave.** Los modelos de
OpenAI entran por `OpenAICompatModel("<modelo>", "https://api.openai.com/v1", api_key=...)` (en la CLI,
`TALOS_MODEL`, `TALOS_BASE_URL` y `TALOS_API_KEY`; confirma el id del modelo en tu cuenta). Los modelos de razonamiento de OpenAI pueden rechazar `temperature` o pedir `max_completion_tokens` en vez de
`max_tokens`: en la extracción (también `explore` y el enrutador), si el error nombra el parámetro, Talos repite la
llamada sin él (o con el nombre nuevo) y lo recuerda, sin perder `reasoning_effort` ni el modo JSON
(`tests/test_models.py` con un cliente falso, `tests/test_cobertura_openai_compat.py` con un servidor falso). **Los modelos de OpenAI no están medidos: no hay clave de OpenAI en el banco.** Cada función recibe
su propio modelo, así que el que arma y el que elige pueden diferir:
`explore(obj, url, AnthropicModel("claude-opus-5-5"))` y `biblioteca.decide(pedido, OpenAICompatModel("qwen3.7-plus", ...))`.
En la CLI, `TALOS_PROVIDER=openai|anthropic` (o un modelo `claude-*` sin `TALOS_BASE_URL`) y, por tarea,
`TALOS_EXPLORE_*` y `TALOS_DESCRIBE_*` (`MODEL`, `BASE_URL`, `API_KEY`, `PROVIDER`, `REASONING_EFFORT`) con caída a las
variables sin prefijo (el modelo, la URL y la clave generales solo pasan a una tarea del mismo proveedor); con
anthropic la clave sale de `TALOS_API_KEY`, `ANTHROPIC_API_KEY` o del entorno del SDK.

**Costo LLM por corrida.** `RunResult.meta["llm"]` (receta) y `Result.meta["llm"]` (ruta Source) traen las llamadas y
los tokens de ESA corrida (`calls`, `input_tokens`, `output_tokens`, `by_purpose`); `DoResult.usage`, los de la
decisión. Con `OpenAICompatModel` son exactos aunque una sola instancia atienda varios hilos a la vez (`ParallelBatch`,
`AsyncTalos`, un `ThreadPoolExecutor` propio): cada llamada se anota en la corrida del contexto que la hizo
(`tests/test_usage_por_corrida.py`, 4 corridas solapadas a la fuerza; antes cada una sumaba las llamadas de las otras).
Una llamada desde un hilo que la corrida lanza cuenta en ella si ese hilo corre en una copia del contexto
(`contextvars.copy_context().run`, `asyncio.to_thread`, o `-X thread_inherit_context=1` en 3.14; el pool de celdas de
reCAPTCHA ya lo hace); un hilo que no lo copia cuenta solo si esa es la única corrida abierta sobre el modelo, y si no,
en ninguna. `model.usage_totals()`/`reset_usage()` siguen sobre el log global de la instancia, como antes (con varias
corridas a la vez, ese log las mezcla). Un modelo propio sin ese mecanismo se lee con su `usage_totals()`, como siempre.

### 2. Cuenta de Google en el perfil (opcional)

Cada identidad usa un **perfil persistente**. Se puede asociar una cuenta de Google al perfil una vez:

```bash
talos login mi_sitio         # abre el perfil 'mi_sitio' en ventana visible -> te logueas
```

La sesión queda en `./.talos/profiles/mi_sitio/` y se reusa en cada consulta. Que eso reduzca los retos de
reCAPTCHA **no se midió aquí** (exige una cuenta real).

### 3. Otras configuraciones (`Config`)

```python
from talos import Config, Headless
Config(
    headless=Headless.INVISIBLE,     # invisible (recom.) | visible | new | old
    storage_dir="./.talos/profiles",  # dónde viven los perfiles persistentes
    evidence_dir="./.talos/evidence", # screenshots/HTML + hash de cada consulta
    proxy=None,                       # "http://user:pass@host:port" (navegador, cuenta y HTTP de su sesión)
    min_delay_ms=400, max_delay_ms=1500,  # pausa cortés entre consultas (cuando se pide throttle)
    locale="en-US", timezone="UTC",
)
```

Las 105 opciones, una por una (qué hace, para qué sirve, valores, valor por defecto y un ejemplo), están en
[`docs/opciones.md`](opciones.md); lo medido de cada una, en [Configuración](#configuración-todo-lo-que-puedes-activar).
Un nombre mal escrito falla y sugiere el correcto (`Config(heal_frme=False)` → «¿Quiso decir 'heal_frame'?»).

## Uso mínimo

```python
from talos import Talos, Config
from talos.sources.base import Source   # defines TU fuente; ver examples/quickstart.py

class MiFuente(Source):
    name = "mi_fuente"
    start_url = "https://example.com"
    def navigate(self, page, query): page.goto(self.start_url)
    def extract(self, page): return page.title()

talos = Talos(sources=[MiFuente()])     # model= solo si el sitio tiene captcha
res = talos.run("mi_fuente", "consulta", throttle=True)   # throttle=True: pausa cortés por dominio
print(res.ok, res.data, res.evidence and res.evidence.sha256)
```

En esta ruta (`Talos.run` con una `Source`) la pausa cortés solo se aplica con `throttle=True`, y es la clásica
(`min_delay_ms`–`max_delay_ms`), no la adaptativa.

## Recetas: autoría + runtime

El corazón de Talos es la **receta**: un artefacto en **datos (JSON)** que describe *cómo llegar al dato* (pasos de
navegación) y *qué leer* (esquema de extracción), con los selectores que va aprendiendo cacheados dentro. Ser datos
es lo que permite reanudar, auto-reparar y re-autorar.

**La IA autora y repara recetas; no corre cada consulta.** El runtime (`RecipeRunner`) es determinista: navega con
selectores cacheados + self-heal, resuelve el captcha donde la receta lo marca y extrae por una **escalera**:

1. selector cacheado;
2. estructura (pares etiqueta-valor y tablas);
3. schema-LLM (con modelo);
4. visión (con modelo de visión; `read_field`, no altera el texto).

Lo que resuelven los peldaños 2 y 3 se **aprende** como selector cuando hay un ancla de texto (el `td` tras el `th`
«Estado») o un id/atributo estable, y la siguiente corrida va por el peldaño 1 sin llamar al modelo (medido: 1
llamada y luego 0). Sin ancla ni id, el LLM se paga en cada corrida, salvo que se active
`Config.learn_structural_selectors` (ruta `tag:nth-of-type`; frágil ante otra maquetación, conviene con
`Field.pattern`).

En el peldaño 2, una etiqueta que se repite con valores distintos (una lista de registros con «Estado» en cada fila)
da `None` y el campo sigue la escalera, en vez de tomar la primera fila (`Config.kv_ambiguous_none`, encendido).
Tampoco una clave de una sola palabra la toma un campo más largo: con «Estado: Vigente» en la página, el campo
«Estado civil» da `None`, no «Vigente» (`Config.kv_short_keys_none`, encendido).
`Field.pattern` y `param_patterns` vienen de la receta, que puede ser ajena: un patrón que en el peor caso tardaría
(backtracking catastrófico, como `^(\w+\s?)*$`, sobre un valor largo) se aplica en un proceso aparte con plazo de
2 s (`TALOS_REGEX_TIMEOUT_S`; `0` = en el proceso y sin plazo, como antes). Si vence, el valor no se da por verificado:
el campo queda en `None` y el parámetro no pasa. Antes colgaba el proceso entero (`tests/test_hostil.py`).

### Dos formas de AUTORAR una receta

```bash
# GRABAR (manual): abre el navegador, haces la consulta a mano; ALT+clic marca un dato a extraer.
talos record https://mi-portal.example "antecedentes" --out receta.json

# EXPLORAR (agente): un agente navega hacia el objetivo y EMITE la receta. Solo lectura por defecto.
export FIREWORKS_API_KEY=...
talos explore https://mi-portal.example "buscar antecedentes del documento {doc}" \
      --param doc=123456 --out receta.json [--corpus ./corpus] [--observation classic]
```

Ambos producen el mismo artefacto. El explorador **rehúsa acciones destructivas** (borrar, pagar, publicar) salvo
`--allow-mutation` (medido: 0 peticiones a la acción destructiva). Cuando el agente espera un elemento tras un clic,
la receta lleva un paso WAIT aparte, así que en una SPA la receta emitida espera el dato. `talos explore` sale con
código 1 si el agente no llegó o no dejó ningún campo con selector verificado. Si el detector de captcha falla al leer la página, la receta no afirma «sin captcha»: `meta['explore']['captcha_no_leido']` y una entrada `{'captcha_no_leido': True}` en el transcript lo dejan dicho (`tests/test_selfheal_huella_no_inventa.py`). `record` se probó de punta a punta con
Chromium real y un servidor local (`tests/test_record_punta_a_punta.py`); `--wait-fields` agrega un paso WAIT por cada
campo grabado (opt-in), útil cuando el dato llega por XHR. `explore(..., rich_observation=True)` (opt-in) le muestra al
agente los controles fuera de `<form>`, las opciones de `select` y el HTML. `explore(..., observation="indexed")`
(el defecto desde 2026-10-23, por `Config.explore_observation`; `"classic"` es la observación de antes, con el prompt
idéntico) numera cada control visible `[n]` —también en iframes del mismo
origen y en Shadow DOM abierto— con su ubicación en el DOM (región, encabezado, formulario, tabla/fila/columna,
posición); el modelo contesta con el número, Talos deriva el selector del elemento real y guarda el `frame` del paso, y
los campos también se eligen por índice (en la CLI, `talos explore --observation classic` vuelve a la de antes). Agrega scroll con tope (`max_scrolls=6`) y `ExploreResult.answer`, una
respuesta con cita literal del texto visible (sin cita en la página es `None`). `"indexed_ctx"` e `"indexed_basic"`
son variantes para medir. Un texto de captcha solo se declara si la imagen o el campo traen un nombre de captcha
(`CaptchaInfo.named`), así un logo con un buscador ya no cuenta.

### Compilar una vez, repetir sin LLM

Medido el 2026-10-22 con `bench/agente_receta.py` en 8 portales sintéticos locales (no es un banco público), con
`qwen3.7-plus` y `mimo-v2.6-pro` y el razonamiento apagado, k = 3 exploraciones por portal y R = 10 repeticiones sin LLM:

- `explore` dejó una receta que repite 10/10 sin LLM en 38-50 % de las exploraciones (IC 95 % [21-69]); el resto se
  abstiene (`None`), nunca dio «otro dato» en las repeticiones. Costo: 5,6-7,7 mil tokens por exploración; repetir, 0.
- Con las recetas buenas, un sitio con la estructura cambiada dio 100 % correcto; con ids renombrados, 25-100 %; con
  textos cambiados, 0-100 %; con las tres cosas a la vez, 0 %. Eso era con el selector del campo como único recurso
  (`heal_fingerprint` guardaba huella solo por paso y no cambió ninguna cifra). Con la huella también por **campo**
  (2026-10-22, R = 4 sobre las 40 recetas buenas): ids renombrados 60 % → 92 % [87-96], textos cambiados 62 % → 100 %
  [98-100] (y los 60 casos de «otro dato» con textos cambiados pasan a 0), estructura 100 % → 100 %, las tres a la vez
  0 % → 0 % (se abstiene).
- `record` automatizado: 8 de 8 portales dan una receta buena, el del iframe incluido desde que `Field` lleva `frame`
  (antes 7 de 8; 88 % [78-93] correcto en la base, ahora 100 % [89-100] con R = 4).
- Con la observación clásica o rica el agente no ve el contenido de iframes ni de Shadow DOM (0/3 en la mayoría de
  las celdas). Con `observation="indexed"` llega en el 96-100 % de las exploraciones (antes 71-75 %) y deja una
  receta buena en el 75 % (qwen) y el 79 % (mimo), frente al 38 % con la observación de siempre (IC 95 % [55-88]
  y [60-91] contra [21-57]), con 5,8-6,0 mil tokens y 12 s por exploración (antes 24-30 s). El campo dentro de un
  iframe sale con su `Field.frame` (portal `iframe`: 3 de 3 recetas buenas con cada modelo; antes 0 de 3). Con el
  ancla por texto exacto (`:text-is`, antes por subcadena), la espera de los XHR del clic (`Config.wait_click_xhr`) y
  un prompt que dice que iniciar sesión con las credenciales dadas es lectura, en los 9 portales: **27 de 27 recetas
  buenas con cada modelo (100 % [88-100]; antes del prompt, mimo 26 de 27)**. Sin LLM, con la huella (por defecto),
  esas recetas aguantan textos cambiados y estructura cambiada (100 % [99-100] con los dos modelos) e ids renombrados
  (89 %, 240 de 270 por modelo, con `heal_frame` y la huella de listas apagados); con las tres cosas a la vez, 0 % (se
  abstiene); «otro dato», 0 en todas. Las 30 por modelo que faltaban con ids renombrados eran las del portal `iframe`: con
  los valores por defecto de hoy (`heal_frame` encendido) pasan 30 de 30 con qwen y 30 de 30 con mimo (2026-10-23, R = 10,
  sin LLM; textos y estructura siguen en 30 de 30, y las tres cosas a la vez, en abstención). Las
  recetas que ya había guardado el banco del mapa, corridas otra vez sin LLM: qwen 59 % → 93 % [85-97], mimo 78 % →
  90 % [82-95]. En el banco público el éxito no mejoró de forma medible (2/30 y 7/30, igual que antes; medido antes
  de anclar el iframe y de estos dos arreglos). Los bancos están en `bench/`.

Método y límites en [`DISENO.md`](DISENO.md). Reproducir:
`python bench/agente_receta.py explorar|repetir|grabar|resumen --modelo qwen` (las claves de LLM van en el `.env`
externo que lee `bench/llm_api.py`).

### CORRER la receta

```python
from talos import Talos, Recipe, RecipeRunner

recipe = Recipe.load("receta.json")
talos  = Talos(model=model)                       # model solo si hay captcha / escalera LLM
res = RecipeRunner(talos).run(recipe, query="123456",
                              checkpoint_path="run.json", resume=True)
print(res.ok, res.data, res.found, res.empty)
res.updated_recipe.save("receta.json")            # persiste los selectores APRENDIDOS
```

Argumentos de `run()` que cambian el comportamiento:

| Argumento | Por defecto | Qué hace |
|---|---|---|
| `prefer_http` | `Config.prefer_http` (False) | Intenta primero la vía HTTP (transporte aprendido o fast-path) y solo lanza Chromium si no aplica |
| `throttle` | `Config.adaptive_throttle` (False) | Ritmo por dominio; con `adaptive_throttle` se relaja con corridas limpias y sube ante bloqueos |
| `checkpoint_path` · `resume` | None · False | Reanuda desde el último checkpoint (rebobina al último GOTO). El diario guarda la URL entera de cada paso; con `Config.seal_profile` (fuera de Windows) va sellado y `resume` necesita la clave |
| `allow_mutation` | True | `False` bloquea fill/click/select/press (previsualización solo lectura) |
| `dry_run` | False | Recetas de escritura: llega hasta el submit sin enviarlo |
| `submit_ledger` | None | Registro at-most-once de envíos (obligatorio en recetas con `submit`) |
| `shadow_rate` | 0.0 | Fracción de corridas con extracción en sombra para detectar **drift** (necesita modelo) |
| `respect_robots` | False | Comprueba `robots.txt` en la URL de entrada |

- **Reanudable**: con `checkpoint_path`, `resume=True` continúa desde el último checkpoint (medido: 0 peticiones
  repetidas a lo ya hecho).
- **Auto-reparación**: si un selector muere, el runner lo re-resuelve y lo re-cachea; si no basta, el agente
  re-autora con `repair(recipe, failure, model)`, que verifica la propuesta en vivo antes de aceptarla.
- **RN-02**: un dato no hallado es `None`, nunca inventado. `res.found` cuenta los campos hallados y `res.empty`
  dice si no se halló ninguno; `Recipe.require_data=True` (opt-in) hace que «nada hallado» sea `ok=False`.
  El valor que propone el LLM en la escalera solo se acepta si aparece en el texto visible de la página
  (comparado sin tildes ni mayúsculas, números por sus dígitos, fechas por número y mes); si no, el campo queda
  `None` con procedencia `llm_rechazado:no_en_texto_visible`. Medido con un modelo que inventa
  (`bench/techo_extraccion.py`, caso D): inventos aceptados 2/2 → 0/2, y las paráfrasis de formato (tildes, fechas,
  números con separadores, siglas) se siguen aceptando (`tests/test_ladder_anclaje.py`). Exención por campo con
  `Field(derived=True)` (resúmenes, clasificaciones) y global con `Config(ground_llm=False)`. Límite: un valor
  reescrito con palabras que no están en la página (paráfrasis semántica) se rechaza salvo que el campo sea `derived`.
  `Config(ground_llm_evidence=True)` (opt-in) exige además una cita: el LLM devuelve por campo el valor y su cita literal
  (dos claves planas, `campo` y `campo_evidence`) y el valor solo entra si la cita está en el texto visible, contiene el valor
  y, en ella, en su línea o en la etiqueta estructural del DOM (`th` de la columna, `dt`, `label`/`legend`, título de la sección) aparece la etiqueta o un término de la descripción del campo (o el tipo del valor la respalda: una fecha en un campo de fecha, «se ofrece X» para el producto); las etiquetas HTML que el modelo copie en la cita se ignoran; si no, `None` con procedencia
  `llm_rechazado:evidencia_*`. Medido con un LLM real (Qwen2.5-1.5B, 16 fichas sintéticas, 90 valores): las invenciones
  aceptadas bajan de 4 a 0 (con el anclaje de siempre el modelo coló 4 `sku` inventados), pero **con un modelo de ese tamaño cuesta 30 de 90 valores correctos rechazados** (exactitud 93 → 50 %),
  porque cita mal o inventa la cita; con un Qwen3-4B (12 fichas, 68 valores) la regla de solo la línea rechazaba 13 correctos (100 → 80,9 %; IC 70,0-88,5) y con la regla actual (DOM + tipo del valor) entrega 68 de 68 (IC 94,7-100) con los 4 inventos rechazados; con un Qwen2.5-7B (mismas fichas) pasa de 40 a 64 de 68 (94,1 %; IC 85,8-97,7) y no acepta ningún invento. Contra el ataque de atribuir el valor y la cita de otro campo de la misma ficha no es más laxa que la de antes (mismos pares aceptados), pero **tampoco lo frena**: 145 de 340 pares pasan con el 7B. Detalle en [`DISENO.md`](DISENO.md).
  El schema que viaja al modelo es **compacto por defecto** (`Config(llm_compact_schema=True)`): `{"campo": "descripción
  (texto o null)"}` en vez del JSON-schema completo de Pydantic. Medido con el mismo 1,5B en 30 fichas (167 valores): −44 %
  de tokens de entrada (241 contra 427) y **−3 puntos de exactitud** (90,4 % contra 93,4 %; IC 95 % 85,0–94,0 y 88,6–96,3;
  5 valores menos, todos `ciudad`, por omisión, no por error). Para volver al completo: `Config(llm_compact_schema=False)`
  (el prompt queda idéntico al de antes). Solo aplica a `OpenAICompatModel`; otros clientes reciben el modelo marcado y
  pueden ignorarlo. Con un modelo mayor (Qwen3-4B-Instruct-2507, mismas 30 fichas) el compacto no pierde: 98,2 % (IC 94,9–99,4)
  contra 97,0 % (93,2–98,7) del completo; la pérdida de 3 puntos es del 1,5B. `ocr_extract` también manda el compacto
  con el mismo flag. Con un Qwen2.5-7B (mismas 30 fichas) el compacto cuesta 3 valores y ahorra 44 % de tokens: 97,0 % (IC 93,2-98,7) contra 98,8 % (95,7-99,7) del completo, IC solapados. Límite: tres modelos (1,5B, 4B y 7B), corpus sintético; mayores de 7B y modelos de visión (`ocr_extract`) no se midieron.
  `read()` marca `ReadResult.empty` (sin texto) y `require_content=True` (opt-in) lo vuelve `ok=False`; una respuesta
  HTTP de error (>= 400) leída por el navegador da `ok=False` con `error="HTTP <código>"` y el contenido en
  `markdown`, igual que la vía HTTP, que la rechaza (`metadata["status"]` trae el código; `Config(fail_on_http_error=False)`
  vuelve al `ok=True` de antes); una página
  armada por JS (casi sin texto más `<script>`, `#root`/`#__next`/`#app` vacío o `<noscript>` que pide JS) cae al
  navegador: en las 6 páginas de `bench/techo_evita_navegador.py` el dato salió en 6/6 (antes 3/6). Límite: una
  lista armada por JS dentro de un contenedor no estándar y con mucho texto estático no se detecta.
- **Captcha en recetas**: el motor deja el captcha resuelto y es el paso de la receta quien envía (por el
  `SubmitLedger` si es de escritura). Un captcha no resuelto da `ok=False`, también con `requires_captcha=False`.
  En una receta de lectura con el captcha al final, un captcha rechazado falla en vez de reintentar.
- **Clic que cambia de página** (`Step(nav=True)` en un `click` o un `press`, opt-in): el paso espera a que su
  navegación se confirme y a que el documento nuevo llegue a `domcontentloaded`, y solo entonces pasa al `expect` y al
  paso siguiente. `click()` de Playwright espera únicamente las navegaciones que el navegador pide mientras dura la
  acción, y solo hasta confirmarlas. Sin `nav=True` pasaban dos cosas:
  - un formulario enviado por JS con retraso (o un `submit` con la máquina cargada) dejaba leer la página anterior;
  - un destino que llega por partes se leía antes de que llegara el dato.

  Si en 1 s no se pide ninguna navegación (una SPA que solo cambia el DOM), sigue sin error. Si se pide, espera hasta
  `nav_timeout_ms`. En una receta de escritura, `nav=True` además reconcilia el write-set antes de dejar la página. Lo
  cubre `tests/test_click_nav_real.py` con Chromium real: envío por JS a los 300 ms, POST de 1,5 s, destino en dos
  partes, SPA y `browser_model="driver"`. Sin `nav`, el clic queda como antes.
- **Clic dentro de un iframe** (`Step(frame=...)`, por defecto): `click()` no espera la navegación de un iframe, así
  que con un servidor lento la escalera leía el documento viejo del iframe y el dato quedaba en `None`. Lo halló el
  banco del agente (portal `iframe`: 2 de 30 corridas con la máquina cargada; con 0,8 s de retraso en el servidor, 8
  de 8). Ahora el paso espera la navegación que el iframe pidió (con una gracia de 0,25 s si aún no la pidió) y su
  `domcontentloaded`: 12 de 12 con 0,8 s y con 3 s de retraso. `Config(wait_frame_navigation=False)` vuelve a lo de
  antes. Lo cubre `tests/test_click_nav_marco_real.py` (servidor de 1,5 s, iframe que no navega, `driver`).
- **Clic que dispara un XHR o un fetch** (SPA, por defecto): `click()` tampoco espera las peticiones que el clic
  dispara, así que la escalera leía el DOM antes de que llegara la respuesta y el dato quedaba en `None`. Lo halló el
  banco del agente (portal `spa`: las recetas sin un `wait` explícito tras el clic se abstenían en 10 de 10). Ahora un
  `click` o `press` anota los XHR/fetch que salen desde antes de la acción (de la página o de sus iframes), espera a
  que terminen todos y a que pasen 0,15 s sin peticiones nuevas (una respuesta que encadena otra petición también se
  espera), con tope de 10 s (un long-polling no termina nunca). Si el clic no dispara ninguna, solo espera una gracia
  de 0,5 s (cubre un debounce o un `setTimeout` de 300 ms antes del fetch, como el del portal); si el paso navegó, no
  espera. `Config(wait_click_xhr=False)` vuelve a lo de antes. Lo cubren `tests/test_click_xhr.py` (las ramas, con una
  página falsa) y `tests/test_click_xhr_real.py` (Chromium real: 300 ms antes de un fetch de 1,5 s, que con `False` da
  `None`; dos fetch encadenados; un clic sin petición).

### Bucles, ventanas nuevas, descargas y reporte de curaciones

Acciones nuevas de receta, todas aditivas: una receta sin ellas conserva el mismo `structural_hash` y el mismo JSON
(`tests/test_recipe_flow.py`). Llevan sus parámetros en `Step.spec` (un dict, como `repeat`/`expect`) y el parser
los valida al cargar la receta, con el error claro y el paso afectado. Cambiar un `spec` cambia el hash, así que
decertifica como cualquier otro cambio de pasos. Ninguna se admite en `login_steps`.

| Acción | `spec` | Qué hace |
|---|---|---|
| `foreach` | `items` (`"param:ids"` o `"field:ids"`), `body` (nº de pasos siguientes), `var` (def. `item`), `max` (def. 50, techo 1000), `collect` (nombre en `data`) | Repite los `body` pasos siguientes por cada elemento. Con `on_fail: "skip"` la vuelta que falla se descarta y sigue la siguiente; sin él, la corrida aborta |
| `popup` | `timeout_ms` (def. 10000) | Clic dentro de `expect_popup`; los pasos siguientes corren en la ventana nueva |
| `close_popup` | — | Cierra el popup activo y vuelve a la página anterior |
| `download` | `timeout_ms` (30000), `max_bytes` (100 MB), `dir`, `accept` | Clic dentro de `expect_download`; guarda con `talos.download.page_download` |

```python
r = Recipe("lista", start_url="https://portal.example/", params=["ids"])
r.foreach("param:ids", 3, collect="filas", on_fail="skip")      # los 3 pasos siguientes son el cuerpo
r.goto(url="{start_url}item/{item}")                            # {item} y {item_index}; {item.clave} si es dict
r.click("Continuar")
r.add_step("extract")
r.add_field("titulo", selector="#t")
res = RecipeRunner(talos).run(r, params={"ids": ["1", "2", "3"]})
res.data["filas"]   # [{"index": 0, "item": "1", "data": {"titulo": ...}}, {..., "error": "paso 2 (click): ..."}, ...]
res.meta["foreach"] # {0: {"total": 3, "ran": 3, "failed": 1, "truncated": False, "max": 50}}
```

- **`foreach`**: una entrada por vuelta en `data[collect]` (por defecto `foreach_<paso>`), así que ninguna pisa a la
  anterior; los `extract` del cuerpo escriben en el `data` de su vuelta. Una lista ausente o `None` falla el paso
  (no se inventan vueltas); una lista vacía da `[]`. Si hay más elementos que `max`, se procesan los primeros y
  `meta["foreach"][paso]["truncated"]` queda en `True` (no es silencioso). Es plano, como `repeat`: el cuerpo son
  los pasos que siguen, así que el caché de selectores y el diario siguen indexados por paso. No admite `foreach`
  anidado ni un paso `submit` dentro (se rechaza al cargar). Al reanudar desde un punto dentro del cuerpo, el bucle
  empieza de nuevo. Un popup abierto en una vuelta se cierra al terminarla.
- **`popup`**: si el clic no abre una ventana en `timeout_ms`, el paso falla («no se abrió ninguna pestaña o ventana
  nueva») y no sigue sobre la página original. Un popup sin `close_popup` se cierra al terminar el bloque `foreach`
  o la receta y la extracción final corre en la página original (para extraer del popup, un paso `extract` dentro).
  Cuentan como acciones con efecto: `allow_mutation=False` las bloquea.
- **`download`**: el resultado va en `RunResult.downloads` (y `meta["downloads"]`): `path`, `sha256`, `size`,
  `suggested_filename`, `content_type`, `url`. Si no llega el archivo, pasa de tope, llega vacío o llega una página
  HTML, el paso **falla** y no queda archivo en disco (RN-02); con `optional: true` el paso se salta y
  `downloads` queda sin esa entrada. `dir` es relativo a `Config.evidence_dir` (por defecto `downloads/`); un `dir`
  absoluto o con `..` escrito en la receta se rechaza, y una ruta absoluta se pasa por parámetro (`"dir": "{destino}"`).
  Si los elementos de un `foreach` salen de un campo de la página (`field:`), `{item}` en `dir` sigue la regla de
  ruta relativa: la página no elige dónde se escribe.
  Límite: Playwright baja el archivo entero antes de que se compruebe el tope, que luego se borra.
- **`upload`** (la regla simétrica): una ruta que es un `{param}` entero la pasa quien llama y puede ser absoluta. La
  que escribe la receta (literal o mezclada con placeholders) debe ser relativa, sin `..`, sin archivos ni carpetas
  ocultas (`.env`, `.git`, `.talos`, `.ssh`) y fuera de `storage_dir` y `evidence_dir`; si no, el paso falla.
  `Config(upload_any_path=True)` quita esa regla, para recetas que escribiste tú con rutas absolutas. El
  `{item}` de un `foreach` sobre un campo de la página no entra en la ruta de un `upload`, ni con ese interruptor: la
  página no elige qué archivo local se sube (`tests/test_runner_receta_ajena.py`, con Chromium real: el portal no
  recibe el archivo).
- **`goto`** solo navega a la web (`http`, `https`), `data:` y `about:blank`: un `goto` a `file:`, `view-source:`,
  `chrome:` o `javascript:` hace fallar el paso, en la receta y en `explore` (el modelo no puede llevar el
  navegador a un archivo local); `repair` tampoco lo abre al reconstruir el estado (`tests/test_repair_esquema.py`). `Config(goto_any_scheme=True)` lo permite, como antes.
- **Curaciones**: `meta["healings"]` está en todo resultado del navegador (lista vacía si nada se curó). Cada
  entrada: `step`, `target`, `old` (selector cacheado), `new`, `source` (`semantic`, `fingerprint`, `healed`,
  `discovered` para un iframe hallado, `semantic-direct` si no hay selector cacheable), `score` y `margin` (solo
  la fuente `fingerprint` los trae; el resto `None`). No cuentan la primera resolución de un paso sin selector ni un
  selector cacheado que sigue sirviendo.

Medido (`tests/test_recipe_flow.py`, 25 pruebas con Chromium real sobre un servidor en 127.0.0.1; la suite de
recetas, runner, descargas y huella, 409 aprobadas): `foreach` de 3 elementos con falla en el segundo (2 vueltas
con dato, 1 con error), popup que no abre (falla con el mensaje claro, con timeout de 1,5 s), descarga de 8 bytes con sha256 igual al
del archivo, y descarga sobre el tope (falla, 0 archivos en disco).

### Vía HTTP (sin navegador)

Con `prefer_http=True` (o `Config.prefer_http`/`Config.fast()`), Talos intenta antes que Chromium:

- el **transporte aprendido**: el XHR/JSON que trajo el dato en una corrida de navegador (`learn_transport`, on por
  defecto, lo aprende; solo se reejecuta con `prefer_http`);
- el **fast-path**: un GET simple a HTML estático cuyos campos ya tienen selector CSS o XPath (XPath con `lxml`).

- el **JSON embebido** (opt-in, `Config(embedded_json=True)`): si la página trae el dato como JSON dentro del HTML
  (`<script type="application/ld+json">`, `__NEXT_DATA__`, `window.__INITIAL_STATE__ = {...}`), la corrida de
  navegador busca el valor que halló en esos JSON, aprende la ruta (`recipe.embedded`, con `transport.find_path`) y
  las siguientes hacen un GET y la leen sin Chromium. Valida `pattern`, obligatorios y `confirm_field`; si la ruta
  ya no casa, descarta lo aprendido y cae al navegador. Solo `json.loads` (un `window.__X__ = ...` con JS que no
  sea JSON se descarta) y tope de 2 MB por bloque. Medido (`bench/techo_evita_navegador.py --embedded`, 5 páginas
  con el dato pintado por JS, 2.ª corrida de la misma receta): 4 de 5 por HTTP con el flag y 1 de 5 sin él (la
  SSR); ~3-12 ms por página por HTTP frente a ~1,3-1,9 s por navegador (incluye el lanzamiento de Chromium). La
  página con el dato solo en JS sin JSON embebido sigue yendo al navegador. Solo lee campos escalares; listas y
  grupos no se aprenden.

Si no aplica (selector que solo entiende el navegador, JS, login, captcha), degrada limpio al navegador. Las dos
vías guardan como evidencia el cuerpo HTTP (sha256 + archivo) y lo sellan en provenance si está configurado.

```python
from talos.fastpath import http_extract
res = http_extract(recipe, query="123456")        # None si no aplica → cae al navegador
```

### Desde asyncio (`talos.aio`)

```python
from talos import Talos
from talos.aio import AsyncTalos

async with AsyncTalos(lambda: Talos(config=cfg), max_workers=4, item_budget_s=120) as at:
    r = await at.run_recipe(recipe, "123456", params={"cedula": "123456"})   # los params declarados van aparte
    async for r in at.run_many(recipe, consultas, params_for=lambda q: {"cedula": q}):
        ...                                          # en el orden de entrada; un ítem que falla da ok=False
    rr = await at.read(url)
    await at.call(lambda w: ...)                     # algo bloqueante (SessionHost, download) en un hilo del grupo
```

- Grupo de hilos dedicados: cada uno tiene su `Talos` (la fábrica se llama una vez por hilo, como en
  `ParallelBatch`) y su perfil (`<identidad>#w<n>`, con la misma función que `ParallelBatch`). Ningún objeto de
  Playwright cruza de hilo: un fallo vuelve como `ok=False` con el texto del error. Todos los hilos comparten el
  limitador de ritmo.
- Cancelación: un ítem que no empezó no corre nunca. Un ítem en vuelo termina y su resultado se descarta; lo acota
  `item_budget_s`, el watchdog del runner. `aclose()` es idempotente. Al salir, cada hilo cierra sus clientes HTTP y
  su driver de `reuse_driver`. Sin `aclose` (loop cerrado, instancia olvidada, proceso que sale), los hilos terminan
  su ítem y salen solos.
- Medido con Chromium real (`tests/test_aio_real.py`): 5 ítems en 2 hilos, con el dato escrito por JS y con
  `reuse_driver` apagado y encendido. Tras `aclose` hay los mismos hilos y procesos hijos que antes; con
  `browser_model="driver"` queda además el `node` del proceso (sin ningún Chromium) hasta
  `talos.puente.shutdown_bridge()` o la salida. Un ítem colgado
  y cancelado se corta con `item_budget_s=6`, y `aclose` vuelve.
- `make_async_fetcher()` es `make_fetcher` sobre `curl_cffi.AsyncSession`. Reusa el mismo bucle de redirecciones
  (`httpflow.send`, dentro de un greenlet), así que conserva la `TalosSession`, las cookies con ámbito, el tope total y
  el reintento de GET; `tests/test_aio_http.py` lo compara con la versión sync. No tiene respaldo httpx: sin
  curl_cffi devuelve `None`. Cierre: `await aclose_http()`. Obedece el alto de `hostgate.use(gate)` como la sync
  (`tests/test_aio_contexto_hostgate.py`: ante un 429, 1 petición y 2 `HostBlocked`): la espera cede el loop en vez de bloquearlo, y
  al vencer el alto pasa una sola petición de prueba aunque todas las tareas compartan el hilo.
- Medido con `bench/techo_http.py` (127.0.0.1, 2 KB, misma tanda, medianas de 2–3 corridas):

  | | sin latencia | 50 ms por respuesta |
  |---|---|---|
  | `make_fetcher`, 8 hilos | 2153 rps | 138 rps |
  | `make_fetcher`, 32 hilos | – | 447 rps |
  | `make_async_fetcher`, 32 / 64 en vuelo | 1700 rps | 822 rps |
  | curl_cffi `AsyncSession` crudo (misma impersonación) | 2523 rps | 934 rps |

  Sin latencia, la vía async es más lenta que 8 hilos: todo el trabajo de Python corre en el hilo del loop. Gana
  cuando la red tarda, con muchas peticiones en vuelo y sin un hilo por cada una.
  En Windows, el loop por defecto (Proactor) obliga a curl_cffi a montar un hilo selector aparte, y lo avisa con un
  `CurlCffiWarning`. Con `asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())` ese hilo
  desaparece. Medido con 32 en vuelo y 3000 peticiones, en 3 rondas alternadas con la máquina cargada: sin latencia,
  1699/1181/1668 rps con Proactor contra 2217/1481/1798 con Selector (+8 a +30 %), lo que lo deja a la par de
  8 hilos (2145/1391/2472). Con 50 ms por respuesta no cambia (455–499 contra 482–522).

## Sesión, cuentas y HTTP

### Perfil por identidad

- **Un perfil no se abre dos veces.** Un segundo `context(identity=...)` sobre un perfil en uso lanza
  `ProfileInUseError` (candado del SO, entre hilos y procesos); con `identity_wait_s` espera a que se libere. Si el
  proceso dueño muere, el SO suelta el candado. Con `identity_fair_wait=True` (opt-in) la espera va por turno de
  llegada: el que suelta y vuelve a pedir no se cuela. Los turnos van en `<storage_dir>/.<carpeta>.cola`, fuera del
  perfil (antes, dentro, un turno era un archivo abierto y en Windows hacía fallar `import_profile(overwrite=True)` con
  alguien esperando; si `storage_dir` no deja crearla, van dentro como antes; `tests/test_espera_cambio.py`).
- **Contenedores sobre un mismo volumen.** Cada contenedor numera sus procesos aparte: en el Docker de WSL, dos
  contenedores de la imagen sobre el volumen de una cuenta tenían los dos el PID 8. Talos anotaba el PID en los
  archivos que comparten los procesos y confundía a los dos: el segundo recibía «otro hilo de este proceso lo tiene
  abierto», el turno de la espera justa de un contenedor muerto no se borraba, los dos podían mandar la petición de
  prueba de `HostGate`, el plazo del inicio de sesión que anotó uno podía cortarle antes la espera al otro
  (`SessionHost`) y dos siembras del mismo worker de `run_concurrent` usaban el mismo temporal. Ahora cada proceso se
  anota con `talos._hilo.proceso_id()` (`<pid>.<16 hex>`, otro tras un fork); `ProfileInUseError.same_process` dice
  si el dueño es este proceso y, si no, el mensaje da su PID («otro navegador (hilo o proceso) lo tiene abierto; dueño
  pid=8»). La siembra deja una marca de vida (`<temporal>.lock`, con el candado del SO), y la siguiente borra el
  temporal de una siembra cortada si su marca se deja tomar (uno sin marca, de una versión anterior, si pasa de 10
  min). No sigue enlaces: con el código de antes, un enlace con el nombre del temporal (el PID, que en un contenedor se
  adivina) hacía borrar su destino, fuera de `storage_dir` (`tests/test_proceso_id.py`; en Docker,
  `docs/docker-multicuenta.md`).
- **Relevo entre procesos.** A veces, cuando un proceso suelta el perfil, su Chromium todavía no ha terminado de
  salir, y el siguiente sale con `exitCode=21` (`RESULT_CODE_PROFILE_IN_USE`). Medido con `browser_model="driver"`:
  3 de 160 lanzamientos. Talos espera y relanza hasta dos veces (0,5 y 1,5 s). Con el banco
  `bench/concurrencia_techo.py nav --via directo --modelo driver`, 512 de 512 lanzamientos bien, con 7 salidas 21
  recuperadas. Si después de eso sigue ocupado, da `ProfileInUseError(reason="chromium_alive")`.
- **Cookies de sesión** (sin `expires`): Chromium las pierde al cerrar. Con `Config(persist_session_cookies=True)`
  Talos las guarda al cerrar y las repone al abrir (cifradas con DPAPI en Windows; sin DPAPI, con AES-256-GCM si hay
  clave de sellado y si no en claro con permiso `0600`; ver «Lo que cambia en Linux»), con tope de antigüedad
  `session_cookies_max_age_s` (12 h).
- **Export/import** del perfil: `export_profile`/`import_profile` (o la CLI). Usan la misma carpeta que el navegador:
  una identidad con separadores o `..` va a su nombre saneado (nunca fuera de `storage_dir`), igual que una que se
  llama como una carpeta interna (`.talos_*`, `http_cache`, `resource_cache`), como un nombre que pone Talos (el
  saneado de otra, `id_` + 16 hex, o el temporal de sembrar un worker, `<carpeta>.tmp-<n>` o `<carpeta>.tmp-<n>.<16
  hex>`, y su marca `….lock`) o, en Windows, que acaba en
  punto (`tests/test_identidad_reservada.py`, `tests/test_prop_cuentas.py`); con
  `Config.hide_identity`, se pasa `hide_identity=True` para que vayan al alias. La cookie de sesión solo viaja con
  `include_session=True`. Con DPAPI solo abre en el mismo usuario y equipo: en otra máquina hay que volver a
  iniciar sesión (eso no se verificó aquí). Con DPAPI y con AES abre importado con el mismo nombre de identidad (con
  AES, donde esté la misma clave). Con otro nombre, también: si viaja la cookie, el zip lleva un manifiesto
  con el nombre de la carpeta de origen (solo eso) e `import_profile` la re-sella para la de destino, con DPAPI en el
  mismo usuario y equipo y con AES con la clave (`seal_key=`, `TALOS_SEAL_KEY` o `TALOS_SEAL_KEY_FILE`). Si no se
  puede abrir (otro usuario o equipo, sin clave u otra clave) se escribe como viene y se avisa en el log
  (`profile_import_session_not_resealed`, con la causa). Un zip de antes, sin manifiesto, se importa como antes: con
  otro nombre no abre (`tests/test_dpapi_atado_identidad.py`). Lo mismo vale para `.talos_state` de `browser_model="shared"`
  (aviso `profile_import_state_not_resealed`) y, en un zip sellado, para la `.talos_session` con DPAPI. Un perfil
  sellado (`seal_profile`) se re-sella entero con `import_profile(..., seal_key=)` (ver «Perfil sellado»).
  **`overwrite=True` reemplaza el perfil, no lo mezcla** (desde 0.2.0; antes dejaba lo que el zip no traía: la sesión
  vieja, las bases de Chromium, `.talos_state`, a veces de otra cuenta): el perfil nuevo se arma en una carpeta
  hermana y se cambia de sitio con la vieja, que se borra al final; con el perfil en uso da `ProfileInUseError` sin
  tocar nada, y un error a mitad deja la vieja entera. Desde i4 los dos renombres (vieja → `.<carpeta>.viejo-<n>`,
  nueva `.<carpeta>.imp-<n>` → su sitio) se hacen con un candado hermano, `<storage_dir>/.<carpeta>.cambio` (fuera de
  la carpeta; como `.talos.lock`, no se borra nunca), y quien abre la identidad (el navegador, `import_profile`) lo
  toma un instante mientras crea la carpeta y prueba `.talos.lock`. Así otro proceso que la abre justo entre los dos
  renombres espera a que acabe el cambio y abre el perfil nuevo con su sesión (dentro de `identity_wait_s` y, con
  menos, hasta 2 s en POSIX y 6 s en Windows, lo que tardan los dos renombres con sus reintentos; después,
  `ProfileInUseError` por el cambio; antes, hasta 10 s en cada intento, también con `identity_wait_s=0`, y fuera de
  él, y el error decía que otro navegador lo tenía abierto). Antes de i4 la creaba vacía y
  corría sin la sesión de la cuenta, y el import fallaba. Un corte del proceso a mitad lo termina la siguiente apertura
  (también `export_profile` e `import_profile`): entre los dos renombres pone el nuevo en su sitio (antes quedaba un
  perfil vacío), antes del primero borra el nuevo a medias y después borra el viejo; el par `.imp-`/`.viejo-` del
  cambio cortado se termina aunque haya otras `.viejo-` que no se pudieron borrar (antes, con ellas, se abría un
  perfil vacío). Lo que no sabe interpretar (varias `.viejo-` sin carpeta y sin un único par, o un `.viejo-` junto a
  una carpeta que no salió de ese cambio, como la que creaba el hueco antes de i4) no lo toca y lo avisa en el log
  (`profile_swap_leftovers`, con los nombres y sin contenido). Una señal (Ctrl+C; SIGTERM con
  `Config.graceful_signals`) que llega justo al volver de un renombre se juzga por lo que hay en el disco (antes, tras el
  primero, si el nuevo no se podía apartar, la siguiente apertura ponía un nuevo incompleto y borraba el viejo), y una
  que llega al soltar el candado del perfil ya no deja tomado el hermano mientras viva el proceso. `export_profile` no
  toma el hermano si la carpeta está en su sitio (en un `storage_dir` de solo lectura con restos esperaba 10 s y
  fallaba); por eso compara la carpeta antes y después de recorrerla (su inodo y la ficha `.talos.gen` que cada import
  deja al azar en la carpeta que llena: el inodo solo no basta, porque en Linux dos imports seguidos le devolvían a la
  ruta el inodo de antes; sin inodo de carpeta, como en FAT, compara la ficha sola) y, si un import la
  cambió a mitad, empaqueta de nuevo, hasta 3 veces, y si no,
  `ProfileInUseError` (antes el zip llevaba archivos de las dos carpetas, de dos cuentas). La ficha no viaja en el
  zip ni se extrae de él. Un error a mitad del export ya no deja un zip a medias. En Windows, los renombres del cambio
  reintentan un `PermissionError` hasta 2 s si el destino no existe (un antivirus o el indexador con un archivo recién
  escrito abierto; antes el import fallaba al primer intento); en POSIX, un intento (`tests/test_export_cambio.py`).
  La copia nueva que un import descarta (si falla el segundo renombre) se borra tras soltar los candados (antes se borraba
  con el hermano tomado, y quien abría la identidad esperaba a que se borrara un perfil entero).
  Si
  `storage_dir` no deja crear el hermano (de solo lectura, con el perfil montado aparte), se abre como antes y se avisa
  una vez (`profile_swap_lock_unavailable`); el import con `overwrite` falla entonces sin apartar nada. En POSIX se
  hace `fsync` del perfil nuevo y del directorio tras cada renombre (corte de luz). Una identidad con la forma de esos
  nombres va al nombre con hash. Abrir cuesta ~1,5 ms más (Windows, mediana de 2000 aperturas). Lo medido está en
  `tests/test_import_recuperacion_corte.py`: cortes de verdad (`os._exit` en un subproceso) en seis puntos, el hueco con dos procesos
  y Chromium real abriendo el perfil importado con su sesión; el caso del cambio cortado, en `tests/test_revision_import_recuperacion.py`. Lo aprendido
  por receta (`Config.learned_state`, que se guarda al terminar la corrida, ya sin el candado del perfil) y la siembra
  del perfil de un worker de `run_concurrent` crean la carpeta del perfil, si falta, con el hermano tomado y tras
  terminar un cambio cortado (antes la creaban en el hueco y el viejo quedaba en `.<carpeta>.viejo-<n>`). Lo
  aprendido tampoco entra en un perfil que un import puso en su lugar mientras la corrida no tenía el candado
  (antes entraba, y sus huellas llevan texto de la página de la cuenta de antes): la corrida anota la carpeta al empezar
  (inodo y ficha, como el export) y el guardado, que tiene el hermano tomado mientras escribe, no escribe si ya es otra
  y lo avisa (`learned_state_not_saved`, `reason=profile_replaced`; `tests/test_aprendido_import.py`). También lo ve en la primera corrida de la identidad (sin carpeta al empezar, no entra en una que lleve la ficha de un
  import), con la carpeta vacía al empezar y en un sistema de archivos sin inodo de carpeta: todo import deja su ficha
  antes de escribir nada, también el que llena una identidad nueva, y un guardado que llega antes que ella hace fallar
  ese import (`ProfileInUseError`) en vez de quedar mezclados. Una ficha que no se puede leer no da la carpeta por buena
  (`tests/test_aprendido_primera.py`; en carrera, 40 vueltas, pasa uno solo). No tiene campo de `Config` (cierra
  una fuga entre cuentas). En Windows el candado se suelta justo antes de renombrar,
  con el hermano tomado (un archivo abierto impide renombrar la carpeta); en POSIX la carpeta nueva lleva el mismo
  inodo de `.talos.lock` (enlace duro), así quien lo abrió antes del cambio no es un segundo dueño. En una identidad
  nueva (carpeta vacía o sin crear) el
  import también toma el candado: con otro import o un navegador que la abre a la vez da `ProfileInUseError` (o
  `FileExistsError` sin `overwrite`) en vez de mezclar dos cuentas; también con un zip sellado, que antes
  solo rechazaba datos en claro: si otro import llenaba la identidad entre su comprobación y su candado, ponía
  su `.talos_profile` y dejaba la `.talos_session` del otro (`tests/test_aprendido_primera.py`). El zip no trae
  ni pone `.talos.lock` ni `.talos.cola` (los turnos de la espera justa) (`tests/test_revision_import_overwrite.py`).

### Del navegador a HTTP y de vuelta

```python
from talos.cookiesession import TalosSession
from talos.http import make_fetcher, cookies_to_context

sess = TalosSession.from_context(ctx)            # copia fiel de las cookies, con dominio y ruta
name, get = make_fetcher(session=sess)           # curl_cffi si está, si no httpx (TALOS_HTTP_CLIENT lo fuerza)
r = get("https://portal/panel", "es-CO", 15)     # cada salto lleva solo las cookies que le aplican
cookies_to_context(ctx, sess)                    # devuelve al navegador lo renovado (y lo borrado)
```

- Cada fetcher tiene **su** sesión; Talos sigue las redirecciones él mismo (igual con curl_cffi y httpx).
  `Authorization` y una `Cookie` explícita no pasan a otro origen.
- **Solo `http` y `https`** en `make_fetcher`, `make_requester`, `make_async_fetcher` y `download`, con los dos
  clientes: otro esquema da `SchemeNotAllowedError` sin abrir nada. Antes el curl de curl_cffi leía `file:///…` del
  disco (y `download` lo copiaba con `ok=True`) y abría `gopher:`, `dict:` o `telnet:` hacia cualquier puerto; httpx ya
  los rechazaba (`tests/test_entrada_hostil.py`). `any_scheme=True` en las tres primeras deja a curl como antes.
- **Host de una sola etiqueta** (`web`, un servicio de Docker) y `web.local` son dos hosts: la stdlib guarda la cookie
  de `web` como `web.local`, y la de uno viajaba al otro, que además podía pisarla o borrarla (también en el navegador,
  con `to_context`). Ahora ninguna va ni se toca entre los dos; con un atributo repetido vale el último, como en el
  navegador (`Domain=a.x.com; Domain=x.com` era `a.x.com`); `Domain=` igual al propio host cuando este es un sufijo
  público (`Domain=intranet` desde `intranet`) es cookie de host, y no se acepta un borrado para un sufijo público
  (`tests/test_prop_cuentas_cookies.py`, contra un modelo de RFC 6265bis). «Sufijo público» es el de la lista pública
  de sufijos de Mozilla (`talos/data/public_suffix_list.dat`, `talos/psl.py`, MPL-2.0 sin modificar), la que usa
  Chromium, con los privados: `Domain=github.io` desde `x.github.io` no se guarda (`tests/test_psl.py`).
- **Cookies particionadas (CHIPS)**: cada una guarda su partición (`partitionKey` y `_crHasCrossSiteAncestor`). Una
  petición de Talos es de nivel superior: solo lleva las de la partición del sitio de su URL. La que fijó un iframe
  dentro de otro sitio no viaja, pero vuelve intacta al navegador. Lo que el servidor fija con `Partitioned` vuelve
  bajo el sitio de la petición, y un borrado no toca las otras particiones (probado con Chromium real).
- **Renovación federada** (formulario auto-enviado WS-Fed/SAML): opt-in con `follow_autopost=True`, solo a hosts de
  la cadena o de `autopost_hosts`, nunca https→http. Si no se sigue, `r.talos.autopost_pending` dice por qué.
- **Freno por IP**: un 403/429/503 lleva `r.talos.retry_after_s` (de `Retry-After`); un 403 con `Retry-After` o con
  página de WAF se trata como transitorio. Con `Config.host_gate`, además, un alto compartido (sección siguiente).

### Sesión viva navegador ↔ HTTP (opt-in)

`from_context` copia una vez. Si navegador y HTTP se alternan, lo que uno renueva no lo ve el otro. Con un sitio que
rota la sesión en cada petición, la copia única falla 3 de 3 veces. `talos.livesession.LiveSession(ctx)` es una
`TalosSession` ligada al contexto abierto:

```python
from talos.livesession import LiveSession

with LiveSession(ctx) as live:                   # en el hilo dueño del contexto
    name, get = make_fetcher(session=live)       # también check_http(live, …) y download(…, session=live)
    page.goto(url_portal)                        # lo que el navegador renueva…
    get(url_api, "es-CO", 15)                    # …lo lleva el HTTP, y lo que el servidor renueve vuelve a ctx
```

- **Los dos sentidos**: antes de cada petición del hilo dueño se lee `ctx.cookies()` (altas, renovaciones y
  borrados), y lo que fija un `Set-Cookie` vuelve al contexto en el acto. Se respeta el mismo ámbito que en
  `TalosSession` (host, ruta, `Secure`, `SameSite`, partición) y se heredan la guarda SSRF y el egreso del contexto.
- **Hilos**: solo el hilo dueño toca el contexto. Talos lo identifica por la fibra de Playwright, sin tocar el
  contexto. Los demás hilos usan la última instantánea, y lo que renuevan queda en cola hasta que el dueño sincroniza
  (en su próxima petición, con `live.sync()` o con `live.serve(stop)`). `sync`/`serve`/`close` desde otro hilo lanzan
  `LiveSessionError` antes de tocar el contexto. Si el contexto se cierra, la sesión se desliga y el HTTP sigue con su
  jar; lo no entregado queda en `live.changes()`.
- **Quién gana**: cuando el navegador y el HTTP cambian la misma cookie a la vez, gana el navegador. La renovación
  perdida no desaparece en silencio: queda en `live.conflicts`, en `live.stats` y en un `WARNING` (sin valores). Si
  no hubo cambio concurrente, gana el último en procesarse.
- **La ventana del compare-and-set**: entre la lectura y la escritura hay una ida y vuelta al driver, y el navegador
  puede guardar ahí otro valor de la misma cookie. El protocolo no tiene un «fijar si sigue igual», y retener las
  respuestas no sirve (con la respuesta en pausa, la cookie ya está guardada). Talos vigila cada escritura: mira las
  respuestas del navegador de ese sitio cuyas cabeceras llegaron dentro de la ventana y, si su `Set-Cookie` quedó
  pisado, lo vuelve a fijar (gana el navegador) y lo cuenta (`overwritten`, `repaired`; la renovación pasa de
  `pushed` a `conflicts`). Si hay duda (dos escrituras de la cookie a menos de unos 50 ms, cookie particionada o una
  renovación del HTTP posterior), solo lo cuenta. Lo que no deja rastro, como un `document.cookie` sobre una cookie
  sin `HttpOnly` con el sitio abierto, va a `unverified`. Provocada 30 veces con Chromium real: antes, 30 de 30
  pérdidas en silencio con los dos clientes; ahora, 30 de 30 reparadas. No cubre lo que el navegador fije sin un
  evento `response` ni un evento que tarde más de 30 s (página colgada); eso no se midió.
- **Coste** (`bench/livesession.py`, 127.0.0.1, CPU compartida): leer el navegador agrega 7–10 ms por petición (razón
  2,6–12 frente a la copia en loopback), y una renovación agrega además una lectura y una escritura. Con
  `pull_every_s=1` solo se lee si el contexto recibió una respuesta, si hay algo pendiente o si pasó el plazo. Sin
  renovaciones, ese modo cuesta lo mismo que la base, pero el oyente encarece ×1,1–1,3 una navegación de 31 recursos,
  y un `document.cookie` sin respuesta de red se ve hasta `pull_every_s` después. La vigía de la ventana no agrega
  idas y vueltas si no hay carrera: en 3 rondas alternadas con y sin ella, las medianas por petición cambiaron entre
  −0,2 y +1,6 ms (dentro del ruido entre rondas). Cuando hay carrera, la sincronización que repara tarda 23–34 ms
  (contra 8–10), y tras cada escritura el oyente `response` queda puesto unos 30 s. Con `http_cache` (GET
  condicional), cada petición lee el navegador dos veces: una para la clave de la caché y otra al enviar.
- **Préstamos**: `with host.lease(b) as ls, LiveSession(ls.ctx) as live:`. Lo renovado por HTTP llega al almacén de
  la cuenta al devolver el préstamo; con la copia `ls.session`, no. Probado en `tests/test_livesession.py`, con
  Chromium real y los dos clientes.

### Freno del servidor: un alto compartido (opt-in)

`Config(host_gate=True)` (o un `talos.hostgate.HostGate(...)`, o una ruta de archivo para compartirlo entre procesos)
hace que un freno del servidor (403/429/503) detenga a **todos** los hilos que salen hacia ese grupo de hosts (dominio
registrable por la lista pública de sufijos, o `groups=`; `HostGate(group_by=heuristic_registrable_domain)` vuelve a la
heurística de antes): en cada salto HTTP y antes de cada `goto` del runner. Espera `Retry-After` si viene
(segundos o fecha HTTP, tope 600 s); si no, 10 s, ×1,5 si vuelve a frenar después de esperar, tope 60 s, y otra vez
10 s tras 120 s sin frenos, más un jitter de hasta 1 s. Al vencer pasa **una** petición de prueba (una también entre
contenedores que comparten el archivo con el mismo PID) y los demás esperan su resultado: si no es freno (un 200, pero también un 404 o un 500), salen. Obedece el freno: no rota IP, proxy, cuenta ni huella, y cambiar de proxy no abre el alto.

- Un 403 frena si trae `Retry-After`, si el grupo frenó hace menos de 120 s, si la misma URL respondió bien hace poco,
  si el cuerpo es una página de WAF o si llegan 403 de 3 URLs del grupo en 10 s; `forbidden="always"` lo trata
  siempre como freno y `"never"`, nunca.
- En el navegador, `context.on("response")` solo registra (no duerme). `RunResult.blocked` (`group`, `status`,
  `until`, `data_resource`) y `RunResult.retry_after_s` dicen qué pasó: un freno sobre un recurso de datos (document,
  script, xhr, fetch) deja la corrida en `ok=False` (un freno no es "0 resultados"); uno de imagen, fuente o estilo no
  invalida el dato.
- Medido (`tests/test_hostgate.py`, servidor local con un WAF que renueva el castigo con cada petición, 4 hilos HTTP):
  sin alto, 160 peticiones, 153 durante el castigo y ningún hilo llegó a sus 3 datos; con alto, 15 peticiones, 2
  durante el castigo (las que ya iban en vuelo) y los 4 hilos con sus 3 datos en 0,7–0,8 s. Con Chromium real
  (`tests/test_hostgate_real.py`), la corrida siguiente no envió nada durante el alto: su primera petición llegó 0,04 s
  después del fin. Entre procesos, con 3 esperando el mismo alto pasó 1 prueba y los otros 2 salieron tras su
  resultado; un proceso que muere con el bloqueo o con la prueba tomados no traba a los demás. Costo de `wait()` sin
  alto: 8 µs en memoria y 0,1 ms con archivo compartido (200 llamadas, en una máquina con otras cargas).
- Archivo compartido ocupado (en Windows, un antivirus o un indexador con la ranura abierta): `report` reintenta hasta
  `publish_retry_s` (0,25 s) y, si aun así no publica, un hilo por `HostGate` publica el aviso apenas el archivo se
  suelta (hasta `background_publish_s`, 30 s), sin esperar otro `wait()` de ese proceso; los avisos salen en el orden
  en que llegaron. `report()` sigue devolviendo `bool`; `report_detail()` dice además si el aviso quedó sin publicar
  (`deferred`) y `pending` cuántos quedan. `close()` (o `with HostGate(...)`) publica lo pendiente y termina el hilo;
  al salir del proceso se publica durante 2 s como mucho. Medido (`tests/test_hostgate_ranura_ocupada.py`, máquina de
  pruebas, 3 corridas): ranura ocupada 0,7 s → `report` vuelve a los 0,23–0,25 s con `deferred` y el hilo publica a
  31–47 ms de soltarla; entre procesos, el dueño de la prueba que no vuelve a llamar a `wait()` publica su éxito a
  31–47 ms de soltarse el bloqueo, y si sale, lo publica al salir. Con la ranura ocupada 50 ms, `report` publicó en
  80 ms y el otro proceso salió sin esperar.
  `publish_retry_s=0` y `background_publish_s=0` vuelven al comportamiento anterior.

### Token en `localStorage`/`sessionStorage` (SPA), opt-in

Muchas SPA guardan el token en el almacenamiento web y lo mandan como `Authorization: Bearer`. Con solo cookies, la
vía HTTP de esas SPA recibe 401.

```python
sess = TalosSession.from_context(ctx, web_storage=True)   # cookies + localStorage/sessionStorage por origen
sess.storage_candidates()                                  # LISTA claves que parecen tokens, sin valores ni envío
sess.bind_storage_header("https://app.ejemplo", "auth", json_path="access_token")   # → Authorization: Bearer …
name, get = make_fetcher(session=sess)
```

- **No adivina.** Capturar no manda nada: la cabecera sale solo de una regla explícita (`header=`, `scheme=`, o
  `scheme=None` para el valor crudo, y `json_path=` para un token dentro de un JSON). `localStorage` sale de
  `context.storage_state()`; `sessionStorage` (`area="sessionStorage"`), de las páginas abiertas. Es de cada
  pestaña: si dos pestañas del mismo origen tienen valores distintos para una clave (otra cuenta en cada una), esa
  clave no se captura (aviso `talos_sessionstorage_ambiguous`, solo conteos) en vez de quedarse con la última.
- **Solo al mismo origen** (esquema, host y puerto) o a los orígenes que des en `scope=[...]`, y **nunca** después
  de una redirección o un autoenvío que saque la cadena del origen de la petición, aunque el destino esté en `scope`
  o la cadena vuelva. Un valor con caracteres de control no se manda.
- **Vuelta al navegador**: tras renovar por HTTP, `sess.set_storage(origen, "auth", nuevo, json_path="access_token")`
  y `sess.storage_to_context(ctx)`. Escribe con *compare-and-set*: si el navegador cambió el valor entretanto, gana
  el navegador (`conflict`). Sin página abierta del origen, `localStorage` se escribe en una página temporal que no
  pide nada a la red; `sessionStorage` (es de cada pestaña) espera a que haya una, y va a todas las pestañas del
  origen que aún tengan el valor anterior (las que tienen otro quedan intactas).
- **Guardar**: `sess.save(ruta)` / `TalosSession.load(ruta)` va cifrado con DPAPI en Windows. Sin DPAPI va con
  AES-256-GCM si hay clave de sellado (`seal_key=`, `TALOS_SEAL_KEY` o `TALOS_SEAL_KEY_FILE`); sin clave se niega
  salvo `allow_plaintext=True` (archivo `0600`, con aviso). El proxy no se guarda: si la sesión tenía egreso, la
  cargada exige `proxy=`. La guarda SSRF heredada del contexto (`block_private_networks`, con sus exentos) sí se
  guarda: la cargada la sigue encendiendo en el HTTP que sale de ella.
- **Secretos**: el valor no va a `repr`, logs ni WARC (el WARC censura la cabecera de la regla, se llame como se
  llame; sus nombres quedan en `r.talos.secret_headers`). Lo que el servidor devuelva en el **cuerpo** (un token
  renovado) es contenido de la respuesta y va en la evidencia si la guardas. Con httpx y el registro en DEBUG,
  httpcore escribe las cabeceras de cada respuesta: Talos tacha ahí el valor de `Set-Cookie`, `Cookie`,
  `Authorization` y `Proxy-Authorization` (`tests/test_secretos_no_filtran.py`).
- Medido en `tests/test_webstorage_real.py` (Chromium real, SPA sintética en 127.0.0.1, segundo origen en
  127.0.0.2, curl_cffi y httpx): sin traspaso 401 y con la regla 200 con el dato; el token no llegó a 127.0.0.2 ni
  directo ni tras un 302; no apareció en los archivos de evidencia ni en el WARC descomprimido; la renovación volvió
  al navegador y la SPA siguió con el token nuevo. No cubre tokens que la SPA guarde solo en memoria.
- **IndexedDB** (opt-in aparte, `indexed_db=True`, exige `web_storage=True`; apagado = idéntico). Muchas SPA (p. ej.
  Firebase Auth en `firebaseLocalStorageDb`) guardan el token ahí. Usa `context.storage_state(indexed_db=True)`
  (Playwright 1.51+; con uno anterior se queda en `localStorage` y avisa en el log):

  ```python
  sess = TalosSession.from_context(ctx, web_storage=True, indexed_db=True)
  sess.bind_indexeddb_header("https://app.ejemplo", "spa", "kv", "authUser", json_path="auth.accessToken")
  sess.set_indexeddb("https://app.ejemplo", "spa", "kv", "authUser", nuevo, json_path="auth.accessToken")
  sess.storage_to_context(ctx)        # el registro vivo recibe solo esa hoja; fechas y binarios del registro quedan
  nuevo_ctx = browser.new_context(storage_state=sess.storage_state())   # contexto nuevo con el IndexedDB repuesto
  ```

  Un registro se identifica por base, almacén y clave (`talos.webstorage.idb_key`); con `json_path` se toma una hoja
  de texto, y sin él el registro debe ser una cadena. Mismo ámbito de origen, censura y `save`/`load` sellados que
  `localStorage`. **Qué viaja**: JSON, fechas (en la vista, su cadena ISO) y arreglos tipados (solo en el estado para
  un contexto nuevo). **Qué no**: Blob, Map, Set y ArrayBuffer los serializa Playwright vacíos (un contexto nuevo los
  recibe como `{}`); claves de fecha o binarias; RegExp, Error y bigint. Un registro de más de 1 MiB (o pasados 5000) no tiene vista para las reglas, y lo que pase
  de 32 MiB por origen se omite (con aviso en el log). Vuelta al navegador: el
  registro debe existir allí (Talos no lo crea) y se compara hoja por hoja (`conflict` si el navegador la cambió);
  con el origen sin página se usa la temporal sin red. Reponer el estado en un contexto **ya abierto** no está
  soportado: `storage_state()` es para `new_context` (Playwright reemplaza las bases del origen).
  Medido en `tests/test_webstorage_idb_real.py` (Chromium real, SPA con el token solo en IndexedDB, 127.0.0.2 como
  host ajeno, curl_cffi y httpx): sin `indexed_db` 401 y con la regla 200; el token no llegó a 127.0.0.2 ni directo ni
  tras un 302; no está en repr, logs ni WARC; la sesión guardada y cargada sirvió; un contexto nuevo con
  `storage_state()` leyó el token, la fecha y el binario sin otro inicio de sesión (el Blob llega vacío; el Map, vacío con Playwright 1.61 y
  completo con 1.64.1); la
  renovación volvió al registro vivo conservando fecha, binario, Blob y Map, y no pisó un cambio del navegador.
  **Sesión viva**: `LiveSession.from_context(ctx, web_storage=True, indexed_db=True)` (en el hilo dueño del contexto)
  lo captura igual y lo mantiene en cada `sync()` (y en la última de `serve()` y en `close()`): devuelve al
  navegador lo que el HTTP renovó (compare-and-set, gana el navegador) y vuelve a leer el almacenamiento web del
  navegador. No corre en las sincronizaciones por petición (leer IndexedDB cuesta mucho más que las cookies): el
  dato se refresca con `sync()`/`serve()`. Sin `indexed_db`, la sesión viva captura una vez, como antes. Medido en
  `tests/test_livesession_idb_real.py` (Chromium real, curl_cffi y httpx): sin el flag 401 y sin clave `storage` en
  `sync()`; con él, 200; la renovación del HTTP volvió al registro vivo conservando fecha y binario, un cambio del
  navegador ganó y la sesión tomó su valor, y un token renovado solo por el navegador llegó a la sesión en el
  siguiente `sync()`.
  Costo (Windows, máquina con otras cargas, mediana de 30): `from_context(web_storage=True)` 10 ms frente a 13 ms con
  `indexed_db=True` (una base de 2 almacenes); con ~1 MB en 1000 registros, 8 ms frente a 124 ms; `save` 12 ms y
  `load` 19 ms para ese 1 MB (archivo de 1,0 MB sellado); `storage_headers` 14 µs por salto.
- Costo (127.0.0.1, CPU compartida, misma tanda): `from_context(web_storage=True)` tardó 21 ms frente a 4 ms sin
  él (un origen; mediana de 30); `storage_headers` 16 µs por salto con una regla con `json_path` y 0,3 µs sin
  reglas. Las peticiones por segundo con la regla igualan a las de mandar la misma cabecera a mano (curl_cffi 1439
  frente a 1436, httpx 360 frente a 334).

### Comprobar la sesión barato y mantenerla viva

- `check_http(ctx, url, login_when=...)` → `True` / `False` / `None` con **una** petición. `False` solo si la URL
  final o el contenido casan `login_when`; `None` ante freno, error o renovación federada pendiente. Con
  `require_proxy=True` (o un contexto que lo exige) y sin proxy lanza `EgressError` sin hacer la petición.
- `Recipe.session_check`: `"page"` (por defecto, navega a `start_url` como siempre), `"http"` (solo el «sí» por
  HTTP ahorra la página; un «no» o una duda los confirma el navegador) o `"redirect"` (va directo al destino y solo
  inicia sesión si la página cae al login, con un reintento). Los dos últimos necesitan `Recipe.login_when` (sin
  él, o `"redirect"` sin paso `goto`, se comprueba con la página). `"page"` y `"http"` necesitan además
  `logged_in_when` y `start_url`: sin ellos la receta no comprueba ni inicia sesión.
- **Latido**: `keepalive(sesion, url, login_when=..., every_s=240)` o `SessionHost.start_heartbeat()`: mientras
  nadie usa la cuenta, hace esa petición, guarda lo renovado y **nunca** inicia sesión. Mientras haya un préstamo
  abierto no late, así que la sesión del sitio tiene que aguantar más de lo que dura una tarea (incluido cerrar su
  contexto, ~1,2 s medido aquí).

### Una cuenta, un inicio de sesión

```python
from talos.browser import TalosBrowser
with TalosBrowser(cfg) as tb:
    cuenta = tb.account("portal", check_url="https://portal/panel", login_when="/login",
                        login=lambda page: hacer_login(page), max_concurrent=4)
    with cuenta.lease() as lease:                # perfil del grupo de la cuenta con la sesión lista
        ...
```

`SessionHost` (uno por cuenta y proceso; `TalosBrowser.account` lo comparte entre hilos): `ensure_login()` es de
**un solo vuelo** entre hilos y procesos (los demás esperan el resultado y vuelven a comprobar antes de iniciar
otro); `lease()` reparte perfiles con tope de concurrencia; la sesión renovada se reparte a los préstamos; un inicio
que falla suelta el candado y los que esperaban reciben `LoginError`. Medido con un sitio local que invalida la
sesión anterior en cada inicio: 4 hilos con la sesión vencida → **1 inicio** y 4 de 4 con el dato (antes: 4 inicios
y 1 de 4). Una tarea que llega durante un latido lo espera, pero no más allá de su propio plazo
(`LeaseTimeoutError` / `LoginTimeoutError`). El `timeout` de una petición sin streaming (`make_fetcher`,
`make_requester`, `check_http`, el latido, `TalosSession`) es un tope TOTAL por salto con curl_cffi y con httpx (con
httpx lo impone un vigía que cierra el cliente al vencer): un servidor que gotea un byte cada 0,9 s, en el cuerpo, en
las cabeceras o tras una redirección, con `timeout=1` termina en menos de 2 s con error (`check_http` da `None`,
razón `error`). Cada redirección es otra petición con su propio tope, igual que en curl_cffi; la cadena entera no
tiene un tope común. Con streaming (descargas) el plazo sigue siendo `idle_timeout`/`total_timeout` de `download`.

- **En toda la máquina** (`machine_wide=True`, opt-in): cada préstamo toma un puesto con candado del SO, así que el
  tope vale entre procesos también con un contexto propio, y a lo sumo un proceso late por cuenta (los demás
  cuentan `cedido`; si muere, otro toma el relevo); el latido se pausa si hay préstamos o un inicio en otro proceso.
  Medido con 2 procesos, `max_concurrent=2` y 3 tareas cada uno: sin el flag, pico de **4** préstamos a la vez con
  un contexto propio (con `TalosBrowser` ya era 2: los perfiles del grupo tienen candado); con él, **2**, y las
  demás esperan o reciben `LeaseTimeoutError`. Sin el flag, el tope con un contexto propio y el latido valen
  dentro de un proceso.
- **Espera justa** (`fair_wait=True`, opt-in, con `machine_wide`): los puestos se reparten por turno FIFO entre hilos
  y procesos. Sin él, el que devuelve y vuelve a pedir se cuela: con 4 procesos × 4 hilos sobre 2 cuentas, la espera
  máxima fue 6,5-9,8 s y con él 1,9-2,0 s (3 tandas cada uno).
  `ProfileLock.acquire(wait_s, fair=True)` es lo mismo para un perfil.
- **Latido durante los préstamos** (`beat_while_busy=True`, opt-in): el latido se pausa mientras hay préstamos, así que
  un préstamo que retiene la sesión sin pedir nada más que la inactividad del portal la pierde (medido: 10-11 inicios en
  20 s con los puestos siempre ocupados; con el flag, 1). Solo para portales que no rotan la sesión en cada petición.
- **Contexto de otra cuenta** (`reject_foreign_context=True`, por defecto): `TalosBrowser.context(identidad)` marca el
  contexto (`ctx.talos_identity`), y `lease(ctx)`, `ensure_login(ctx)` o `adopt_session(ctx)` con el contexto de otra
  identidad (ni el nombre de la cuenta, ni un puesto `<cuenta>#s<i>` de su grupo, ni un worker `<cuenta>#w<n>` de
  `run_concurrent`) dan `ForeignContextError` sin ponerle ni leerle la sesión ni tocar el almacén; antes la sesión de
  la cuenta quedaba en el perfil de la otra, y `adopt_session` guardaba como suya la del perfil de otra. Un contexto
  sin marca (creado fuera de Talos, p. ej. con Playwright propio, o el por defecto de un navegador ajeno con
  `cdp_default_context`) lo marca la primera cuenta que lo usa, justo antes de ponerle o leerle la sesión y con el
  puesto ya tomado, y otra cuenta después da `ForeignContextError`; dos cuentas a la vez sobre el mismo contexto: pasa
  una sola (comprobar y marcar van bajo un candado; 0 de 300 vueltas con las dos dentro, y 300 de 300 sin el candado).
  Un préstamo o un inicio que vence esperando (`LeaseTimeoutError` por los puestos ocupados, `LoginTimeoutError`
  esperando el inicio de otro hilo o el candado de inicio) no marca el contexto: antes quedaba como de esa cuenta sin
  haber recibido nada y otra cuenta ya no podía usarlo. Para cambiar de cuenta en el mismo navegador, un contexto nuevo
  (o `reject_foreign_context=False`). La marca vive en el objeto de Python: otra conexión al mismo navegador (otro
  `TalosBrowser` con `cdp_url`) ve ese contexto sin marca aunque su jar siga con la sesión de la primera cuenta, salvo
  con `Config.account_browser_mark=True` (`SessionHost(browser_mark=True)`, opt-in): la marca va también en el
  navegador, como una cookie de sesión en `talos-cuenta.invalid` (RFC 6761: no resuelve) con `Secure`, `HttpOnly` y
  `SameSite=Strict`, cuyo nombre lleva 32 hex de SHA-256 de la carpeta de la cuenta (con `hide_identity`, el alias con
  sal). Medido con Chromium real y `cdp_default_context`: cuenta-a presta por una conexión y cuenta-b, por otra (a la
  vez, en otro hilo, y después), recibe `ForeignContextError` en `lease`, `ensure_login` y `adopt_session` sin tocar
  su almacén, mientras la misma cuenta-a pasa por la otra conexión; con todo saliendo por un proxy local y un servidor
  local que anotan cada petición, la marca no salió en ninguna, tampoco pidiendo `https://` y `http://` a ese host
  desde la página (`Secure`: no va por `http`; por `https` el proxy solo ve el `CONNECT`). Talos la deja fuera de lo
  que lee o guarda de cookies: el almacén de la cuenta, `Lease.sync`, `TalosSession.from_context` y su `save`,
  `cookies_from_context`/`jar_from_context`, `LiveSession`, `persist_session_cookies` y `browser_model="shared"`. Cada
  instancia de la cuenta pone la suya con un sufijo propio en el nombre (uno por objeto de contexto), y la que pasó con
  ella no la quita nunca (otro hilo o proceso de la cuenta puede estar usando el contexto por ella). Si dos cuentas la
  ponen a la vez y cada una ve la de la otra, la de mayor ficha quita la suya (solo la suya) y falla, y la de menor
  relee hasta 0,5 s, la ve irse y pasa; si no se va (la otra ya había pasado, es de una versión de antes o murió a
  mitad), también quita la suya y falla. La espera nunca pasa del plazo del préstamo o del inicio de sesión. Una
  entrada nueva de una cuenta que ya está dentro (otro proceso, otra conexión) que llega mientras la de otra cuenta
  espera en vano ve también la marca de su cuenta: no cede por ficha y espera, hasta 1 s, a que la otra se rinda, y
  pasa (antes fallaba). Nunca pasan las dos: pasar exige una lectura posterior a poner la suya que no vea la de otra
  cuenta, y quien pasa no la quita. Eso vale si nada vacía el jar y vuelve a poner lo que tenía: con Playwright
  1.50–1.60 (y patchright de esas versiones) `clear_cookies(name=...)` hace justo eso. En ese hueco otra cuenta, por
  otra conexión, ve el jar sin marcas y entra, y luego vuelve la marca de la que ya estaba: quedan las dos dentro.
  Medido con Chromium y el driver de 1.60 en otro proceso borrando sin parar 15 s: 1722 de 11520
  lecturas sin la marca y 11 entradas de la otra cuenta (con dos borrados a la vez, el jar queda vacío del todo); con
  1.61, 0 y 0. Por eso Talos no llama nunca a `clear_cookies` para borrar una cookie concreta: la marca, la cookie que
  el lado HTTP borró (`cookies_to_context`, `LiveSession`) y las de `site_cookies` se borran con la misma cookie
  vencida, como Playwright 1.61 por dentro (`tests/test_borrado_sin_vaciar.py`, también con Chromium: de host, de
  dominio, de otra ruta, `__Host-`, `__Secure-` y `HttpOnly`). El hueco sigue si lo abre otro código: un
  `ctx.clear_cookies(name=...)` tuyo con Playwright 1.50–1.60, u otro proceso con ese driver conectado al mismo
  navegador. Medido en `tests/test_marca.py`: con dobles que intercalan cada
  operación según un guion (la carrera simétrica, la asimétrica, tres procesos, la marca de antes) y en 150 vueltas con
  3 cuentas y 12 hilos, pasa exactamente una y no queda marca de quien no pasó; con Chromium real, cuatro hilos (dos
  por cuenta) y 80 rondas por conexiones CDP nuevas (o las que quepan en 150 s, al menos 20), siempre exactamente una
  (en una corrida con la máquina cargada, la que pasa tardó 158 ms como mucho y la que esperó en vano, 561 ms;
  Windows, Python 3.12). Antes fallaban las dos y el contexto
  quedaba de nadie hasta borrar sus cookies. Eso sigue si el contexto no deja quitar una cookie concreta (Talos la
  quita como Playwright 1.61, con la misma cookie vencida; si no puede, la deja y avisa en el log), si una de las dos
  muere a mitad sin poder quitarla (`kill -9`; con Ctrl+C, SIGTERM o un navegador que no responde, la que no pasó la
  quita al salir), o tras un jar vaciado si las dos ya habían pasado por esa conexión (ninguna quita la suya: otro hilo
  suyo puede estar usando el contexto). Chromium guarda unas 180 cookies por dominio y, al pasarse, desaloja las más
  viejas (medido). Un jar vaciado entero (`clear_cookies()`, un `login=` que empieza limpio, «borrar datos» en el
  Chrome ajeno) se la lleva, y otra cuenta puede entrar por otra conexión mientras tanto: el inicio de sesión, su
  confirmación, `adopt_session` y `Lease.sync` (también al devolver) la vuelven a poner antes de guardar el jar y la
  miran en la misma lectura que el jar que guardan; si ya está la de otra cuenta, o la suya no siguió puesta, dan
  `ForeignContextError` sin guardar su sesión como de esta ni bajarle la de esta (antes la sesión de la otra quedaba en
  el almacén de esta, con época nueva si fue el inicio; y antes también si el jar se vaciaba y la otra entraba
  entre comprobar la marca y leer el jar; en carrera, 200 vueltas, nunca pasan las dos). Una página no la ve, no la
  pisa ni la borra (medido con Chromium: `document.cookie`, `cookieStore`, `Set-Cookie` con
  `Domain=talos-cuenta.invalid` desde otro host y `Clear-Site-Data: "cookies"` y `"*"`; `tests/test_revision_marca_cuenta.py`).
  Límites: un contexto NUEVO de una conexión CDP no lo ve otra conexión (medido), así que solo importa con
  `cdp_default_context`; se va con el navegador, como la del objeto con el proceso; un proxy que descifra TLS la vería
  solo si se navega a `https://talos-cuenta.invalid/`.
  Un objeto que no admite el atributo (`__slots__`, un `__setattr__` propio) lleva la marca fuera de él (por identidad
  del objeto, sin retenerlo), y uno que tampoco admite una referencia débil da `ForeignContextError` (falla cerrado;
  antes quedaba sin protección y pasaban las dos cuentas); los contextos de Playwright síncrono y asíncrono y los del
  puente (`browser_model="driver"`) admiten el atributo (medido). Por lo mismo, una cuenta no puede
  llamarse como un puesto o un worker de otra (`cuenta-a#w1`, `a#s0`: `ValueError` al crearla; si no, `cuenta-a`
  aceptaba su contexto). `reject_foreign_context=False` vuelve a lo de antes, ni marca ni comprobación (pruebas:
  `tests/test_cuentas_fugas_sesion.py`, `tests/test_cuentas_contexto_ajeno_adopt_session.py` y `tests/test_cuentas_marca_contexto.py`, las tres también con
  Chromium, y `tests/test_prop_cuentas.py`).
- **Plazo del inicio** (`login_timeout_s`, 180 s por defecto, desde que el líder toma el candado; súbelo si el
  inicio espera a una persona, p. ej. un segundo factor): las operaciones de Playwright del
  inicio se recortan a lo que queda (también `timeout=0`); al vencer se abandona, se anota como fallo y se suelta el
  candado; quien espera recibe `LoginTimeoutError` en su propio plazo o, como mucho, 1 s después del plazo del
  líder (en otro proceso, hasta 1,5 s por el sondeo). Un `login` que vuelve tarde no se guarda. Medido con plazo
  1,5 s y un `wait_for_selector(timeout=0)` que tarda 6 s: el líder suelta el candado a los **1,6 s** (antes 8,2 s;
  sin respuesta de la página, nunca). Límite: Python puro en el hilo del líder (un `sleep`, un bucle) no se puede
  cortar, ni `wait_for_timeout` (no pasa por el cálculo de plazos de Playwright): ese hilo retiene el candado hasta
  que vuelve (6,4 s en la medición), aunque los que esperan ya recibieron `LoginTimeoutError` (a 1,7 s; quien llegó
  a los 3 s, al instante) y lo que traiga no se guarda.

### Relevo humano (opt-in)

Cuando el sitio pide algo que Talos no debe resolver (un captcha que ningún solver acierta, un código 2FA, un «¿eres
tú?»), la corrida falla. Con el relevo, Talos **se pausa y avisa**; una persona abre una página, ve el navegador de
ESA cuenta, lo resuelve con el ratón y el teclado, y la corrida sigue con la sesión guardada en el perfil. No resuelve
antibots: lo resuelve una persona, como cuando abre el sitio a mano. Apagado (`human_handoff=None`, por defecto) todo
es como antes.

```python
cfg = Config(human_handoff="remote", on_handoff=lambda n: mandar_aviso(n.url, n.identity, n.reason, n.expires_at))
talos = Talos(config=cfg)
r = talos.run_recipe(receta, "consulta")      # un captcha sin resolver pide el relevo antes de fallar
r.meta["handoffs"]                            # [{identity, mode, asked, reason, ok, how, waited_s}] (sin token ni URL)

res = talos.handoff(page, reason="código 2FA", until="url:/panel", identity="cuenta-a", browser=browser)
res.ok, res.how, res.reason, res.waited_s     # how: "human" | "timeout" | "cancelled" | "disabled"
```

- **Modos.** `"remote"`: Talos sirve en `127.0.0.1` (puerto libre, o `human_handoff_port`) una página que muestra la
  pestaña por CDP (`Page.startScreencast`, cuadros MJPEG) y le devuelve ratón, rueda y teclado
  (`Input.dispatchMouseEvent`/`dispatchKeyEvent`/`insertText`), en orden (un `POST` a la vez, en lotes), más un campo
  «Enviar texto»; Ctrl+V sobre la imagen pega el texto del portapapeles de la PERSONA (como texto, no como tecla).
  Sirve **sin ventana y dentro de Docker**, sin X ni noVNC, y solo con la biblioteca estándar. `"window"`: con ventana
  (`headless=Headless.VISIBLE`), trae la pestaña al frente y espera.
- **Cuándo termina.** `until` dice cuándo quedó resuelto: un `callable(page)`, una regex de la URL, `"url:<trozo>"`,
  `"absent:<css>"`, una URL `http(s)://…` o un selector visible; hay que verlo cierto dos veces seguidas (0,4 s entre
  mirada y mirada). Sin `until`, la persona pulsa «Listo» y Talos comprueba que el detector de captcha ya no ve el
  desafío (en modo `"window"` sin `until` hace falta un desafío que el detector vea al empezar). **RN-02:** vencer el
  tiempo (`human_handoff_timeout_s`, 600 s), cancelar o que el desafío siga ahí es `ok=False`; nunca se vuelve éxito.
  **Lo que Talos comprueba y lo que no:** con «Listo» y sin `until`, Talos solo mira que el detector de captcha no vea
  un desafío en ese momento. Si el detector no veía nada desde el principio (un desafío que no reconoce, como un
  código 2FA o un aviso propio del sitio), pulsar «Listo» da `ok=True` sin que Talos sepa si la persona resolvió algo:
  la palabra de la persona es la prueba. Para exigir una señal del sitio, pasa `until` (`"url:/panel"`, `"absent:<css>"`,
  un `callable`); entonces el éxito es esa señal vista dos veces seguidas (`tests/test_selfheal_huella_no_inventa.py`).
- **Aviso.** `Config.on_handoff(notice)` recibe `HandoffNotice(url, identity, reason, expires_at, timeout_s, mode)` para
  mandar la notificación a donde quiera (la `url` lleva el token). Corre en un hilo aparte: si tarda o se cuelga, el
  plazo sigue contando y la corrida no se queda esperando más. Además queda una línea de log sin token. La CLI
  (`talos run receta.json --handoff remote`) imprime la URL una vez en stderr.
- **En el runner.** Si un captcha queda sin resolver y `human_handoff` está puesto, se pide el relevo antes de fallar;
  si la persona lo resuelve, el paso queda `solved` (`reason="relevo_humano"`) y la receta sigue. Un `SessionHost`
  puede pedirlo desde su `login(page)` (2FA): los otros hilos esperan ese mismo inicio, sin abrir un segundo login;
  `login_timeout_s` debe cubrir `human_handoff_timeout_s` (el relevo se recorta a lo que queda del plazo del inicio).
- **En la ruta `Source`.** `Talos.run` con `sources=[...]` hace lo mismo: un captcha sin resolver pasa por el relevo
  antes de fallar, y solo cuenta como resuelto si el detector ya no lo ve (`reason="relevo_humano"`; vencido o cancelado
  falla como hoy). Quién envía: si la persona envió el formulario (la página cambió de documento, o `success_check`
  ya se cumple) Talos no envía de nuevo y va a `extract`; si solo resolvió el desafío, Talos llama a `src.submit(page)`.
  El relevo queda en `meta["handoffs"]`.
- **Ante `blocked_when`.** Con `human_handoff_on_blocked=True` (además de `human_handoff`), si el `blocked_when` de la
  receta está visible (en el gate pre-submit o en el contrato de salida) se pide el relevo hasta que deje de verse; si la
  persona lo despeja la corrida sigue, si no falla igual. Apagado por defecto: un freno por ráfaga no lo despeja una
  persona y no conviene esperar 10 minutos por él.
- **La sesión queda en el perfil.** Tras un relevo resuelto se guardan las cookies de sesión de la cuenta
  (`persist_session_cookies`, si está encendido; las cookies con vencimiento ya las guarda Chromium en el perfil). Una
  corrida nueva con el mismo perfil entra sin relevo; otra identidad no hereda nada.
- **Medido** (Windows, Chromium `Headless.NEW`, viewport por defecto, página con un contador a ~60 Hz, persona y
  navegador en la misma máquina con la CPU compartida): 51,7 cuadros/s y 16,7 kB por cuadro JPEG (calidad 70) en el
  flujo MJPEG; un clic enviado por HTTP llega a la página en una mediana de 20 ms (máximo 39 ms, 15 clics). Si el
  screencast no entrega cuadros (nada ha cambiado en la pestaña, o aún no empezó), Talos toma una captura: a los 0,8 s
  sin ningún cuadro y luego cada 3 s sin uno nuevo, para que la imagen no quede vieja.
- **Varias cuentas.** Cada relevo tiene su servidor (puerto), su token y su clave, y la página dice qué identidad es:
  desde una no se ve ni se controla otra.
- **asyncio.** `AsyncTalos.run_recipe` corre la receta en un hilo dedicado; el relevo espera ahí y el event loop sigue
  libre. `talos.handoff(page)` es síncrono: úsalo dentro de `AsyncTalos.call`.

**Seguridad** (esa página controla un navegador con la sesión iniciada; todo está en `talos/handoff.py`):

| Garantía | Cómo |
|---|---|
| Solo quien tenga la URL | Token aleatorio de 192 bits, comparación de tiempo constante, **un solo uso**: abrir la página lo gasta y entrega una clave de sesión (otros 192 bits) que autoriza el vídeo y las entradas. La clave queda en el `sessionStorage` de ESA pestaña y la URL pierde el token: **recargar sigue valiendo**; el mismo enlace en otra pestaña o en otro navegador da 403. No es una cookie a propósito: las cookies no distinguen puertos y llegarían a cualquier otro servicio de `127.0.0.1` (o al relevo de otra cuenta); el `sessionStorage` es del origen con su puerto |
| Solo loopback | Escucha en `127.0.0.1`. `human_handoff_host="0.0.0.0"` (Docker) avisa en el log; publíquelo solo en `127.0.0.1` del host (ver la guía de Docker). En Windows el puerto se abre con `SO_EXCLUSIVEADDRUSE`: con el `SO_REUSEADDR` de `http.server`, otro relevo u otro proceso se ataba al mismo puerto y recibía la visita (y el token); un puerto fijo sirve a un relevo a la vez y se reabre al terminar |
| Contra DNS rebinding y CSRF | `Host` debe ser `127.0.0.1`/`localhost`/`[::1]` con el puerto del servidor, o un `host:puerto` de `human_handoff_allowed_hosts` tal cual (sin comodines; el de Docker: `-p 127.0.0.1:9000:8765` → `["127.0.0.1:9000"]`); en los `POST`, `Origin` obligatorio y del mismo origen, `Sec-Fetch-Site` same-origin si viene, y solo `application/json` con tope de tamaño; el vídeo y el estado, solo `Sec-Fetch-Site` same-origin si viene (no se incrustan desde otro sitio ni desde otro puerto) |
| Página inerte | CSP `default-src 'none'` (script y estilo con nonce, sin recursos externos), `no-store`, `no-referrer`, `nosniff`, `X-Frame-Options: DENY`; sin cookies |
| Superficie mínima | Cuatro tipos de entrada (ratón, rueda, tecla, texto), validados, hacia ESA pestaña; no hay navegación, `evaluate` ni otras pestañas. **Sin atajos del portapapeles** (Ctrl/Meta+C/V/X, Ctrl/Shift+Insert, Shift+Delete): medido con Chromium, un Ctrl+V por CDP pega el portapapeles del equipo que corre el navegador (con ventana, el del sistema; con `browser_model="shared"`, el que comparten las cuentas de ese Chromium) |
| Recursos | 32 conexiones a la vez por relevo (las demás se cierran al aceptarlas), 3 flujos de vídeo, 10 s por operación de socket, `POST` de 32 KiB con lotes de 64 entradas, cola de 512 (un lote entra entero o es 503: medio lote dejaría una tecla apretada); JSON anidado sin fin = 400 |
| Sin filtraciones | El token no va a logs ni a `meta`; el servidor no registra rutas ni vuelca trazas; se cierra al terminar, vencer o cancelar y cierra las conexiones que queden abiertas; tras terminar, las entradas dan 410 |

Límites: quien llegue al puerto Y conozca el token controla la pestaña, así que `on_handoff` debe mandarlo por un
canal de confianza; en HTTP plano un observador de la red local ve los cuadros (con el puerto publicado solo en
`127.0.0.1` y un túnel SSH no sale de la máquina); el nombre de la identidad aparece en la página; el modo remoto es
solo Chromium (CDP). Quien llegue al puerto sin el token no controla nada, pero puede ocupar las 32 conexiones y dejar
la página sin servicio mientras dure el relevo (por eso, solo loopback). Lo que abra el enlace antes que la persona
(una vista previa que lo descargue) gasta el token: se pide otro relevo.
Pruebas: ver la fila `human_handoff` de la tabla de `Config`.

### Descargas con la sesión

```python
from talos.download import download, fetch_file
r = download(sess, "https://portal/doc.pdf", "./descargas", max_bytes=50_000_000, login_when="/login")
r = fetch_file(ctx, url, "./descargas", page_action="text=Descargar")   # HTTP y, si se abstiene, navegador
```

- Streaming con tope (corta al pasar `max_bytes`, sin temporal huérfano; si el proceso muere a mitad, la siguiente
  descarga a esa carpeta borra los `.talos-dl-*.part` que llevan más de 1 h sin tocarse), nombre desde `Content-Disposition`
  (incluido `filename*=UTF-8''…`) saneado para Windows, sin pisar archivos existentes.
- Siempre devuelve un `DownloadResult` (`ok`, `path`, `sha256`, `reason`…). Se abstiene sin dejar archivo ante
  login, HTML en vez de archivo, archivo vacío o falso (dice PDF y no lo es), freno (con `retry_after_s`) o tope.
- `fetch_file` (con `page_action`) cae al navegador solo si HTTP da login, HTML, un tipo que no casa o un archivo
  vacío; ante un freno, un 404 u otro estado, el tope, un error de red o la falta del proxy exigido devuelve ese
  fallo sin abrir la página.
  `page_download` hace lo mismo con `expect_download`. Playwright no da el avance ni deja leer a mitad, así que el
  tope se aplica mirando el parcial de Chromium (`.crdownload`) cada 50 ms y llamando `Download.cancel()` al pasarlo;
  lo que entra en ese intervalo pasa el tope en la carpeta temporal del navegador, que se borra. Medido con
  `max_bytes` de 1 MiB y un archivo de 400 MiB en loopback: sin freno, 16–27 MiB en disco antes del corte; con 2 ms
  entre trozos de 64 KiB, 1,1–2 MiB (antes bajaba los 400). Si esa carpeta no es local (navegador remoto), el
  tope vuelve a mirarse al terminar (`tests/test_download_navegador.py`). Un parcial que deja de crecer se sigue
  mirando mientras la descarga esté en curso: un servidor que se detenía más de 10 s y seguía mandando pasaba el tope
  (40 MiB con 1 MiB; `tests/test_concurrencia.py`).
- **Guarda SSRF**: `download(block_private=True, allow_hosts=...)` revisa cada salto y, sin proxy, conecta a la IP
  revisada; `fetch_file` la hereda del contexto de un `TalosBrowser` con `Config.block_private_networks` y
  `page_download` revisa la URL de la descarga. Un destino interno da `reason="blocked"` (el detalle dice el host y el
  motivo), sin archivo y sin caer al navegador (`tests/test_netguard_residuos.py`).
- `capture_request(page, predicado)` captura un postback real (formulario o fragmento HTML) para repetirlo con
  `replay(requester, overrides={...})` cambiando solo esos campos.
- **Egreso**: la sesión que nace de un contexto de `TalosBrowser` (`TalosSession.from_context`), de un préstamo
  (`lease.session`) o de `ensure_login()` lleva el `proxy`/`require_proxy` de `Config` o de la cuenta, y
  `download`, `fetch_file`, `check_http`, `keepalive` y `make_fetcher`/`make_requester(session=...)` lo usan si no
  se les da `proxy=`. Exigido y sin proxy: `download` devuelve `reason="egress"` y los demás lanzan `EgressError`,
  sin ninguna petición. Medido con un proxy local que cuenta: `tb.account(...)` con `Config(proxy=P)` comprobaba
  por la IP directa (1 directa, 0 por P) y un préstamo más su descarga, 2 directas; ahora 0 directas en los dos.
  Las sueltas también aceptan `require_proxy=`. Lo que no lleva la marca sale como siempre: registros o un `dict`
  (`make_fetcher(cookies=cookies_from_context(ctx))`), `ServiceSolver` (captcha por servicio) y los clientes LLM.
- Plazos de `download()`/`fetch_file()` (medido con un servidor local que entrega 2,5 MB en ~8 s): `timeout`
  vale por conexión/lectura (httpx: cada lectura; curl_cffi en streaming: un low-speed grueso de `ceil(timeout)` s,
  que NO corta un enlace lento pero vivo, pero tampoco detecta con precisión una pausa de pocos segundos). Con
  `idle_timeout=` (opt-in), `timeout` queda como conexión y `idle_timeout` es el máximo sin recibir bytes, igual
  en los dos clientes: al vencer devuelve `reason='error'`, `detail='idle_timeout'` y no deja parcial.
  `total_timeout` es el tope de toda la descarga: ninguna lectura espera más de lo que le queda, así que aborta
  poco después de vencer (con 6 trozos de 0,5 s y `total_timeout=1`: < 2 s en curl_cffi y en httpx;
  `detail='total_timeout'`, sin parcial).
- Memoria de `download()` con curl_cffi (medido, 1 GiB contra un servidor local, misma tanda): la cola de streaming
  de curl_cffi no tiene tope y el cuerpo se acumulaba en RAM (RSS pico 339–393 MB); ahora Talos frena al hilo de curl
  cuando el consumidor se atrasa y el pico queda en ≈49 MB (httpx: ≈47 MB), con 142–176 MB/s frente a 161–178 antes
  (dentro del ruido de una máquina con otras cargas). Mismos bytes, sha256 y errores.
- Conexión cerrada por el servidor: un `GET`/`HEAD` sin cuerpo que falla por la conexión (libcurl 7, 16, 52, 55, 56;
  httpx `RemoteProtocolError`/`ConnectError`) se repite UNA vez por una conexión nueva, dentro del mismo `timeout`
  del salto. Un `POST` o cualquier petición con cuerpo no se reintenta. Medido contra hypercorn con h2 (2500 GET
  seguidos): 2 errores `curl (16)` cerca de la petición 990 sin el reintento, 0 con él.

## Lo enchufable (interfaces)

| Pieza | Interfaz | Implementaciones |
|---|---|---|
| Modelo (visión/extracción) | `models.base.VisionModel` / `ExtractionModel` / `FieldVisionModel` | `OpenAICompatModel` |
| Solver de captcha | `captcha.solvers.CaptchaSolver` | `OcrSolver` (necesita `[ocr]`), `VisionSolver`, `HumanSolver` (captchas de texto) |
| Fuente / portal | `sources.base.Source` | ninguna incluida: defines la tuya |

## Facilita escribir scrapers (no los hace solos)

```bash
talos inspect <url>              # vuelca forms/inputs/botones/captcha
talos draft <url> mi_fuente      # redacta el borrador de un Source (con TODOs)
```

```python
from talos import locators as L
L.smart_fill(page, "Número de documento", query, strict=True)   # label/placeholder/name/id, sin importar tildes
L.smart_click(page, "Consultar")
```

`smart_fill` y `smart_click` no distinguen tildes ni mayúsculas. Si no encuentran el elemento avisan en el log y
devuelven `False`; con `strict=True` lanzan `LookupError` (para no consultar con el campo vacío).

Con varios elementos parecidos (p. ej. «Número de documento» y «Número de documento del acudiente», este antes en el DOM) gana el de nombre exacto y luego el que casa con la firma guardada del paso. `Config(strict_locators=True)` (opt-in) hace que, si aún quedan varios, el paso se aborte con `AmbiguousLocator` (nombra las candidatas) en vez de actuar sobre el primero, y que la firma vete un selector cacheado cuya etiqueta difiere mucho si la descripción halla otro elemento (permuta de id+name). Medido con `bench/mutaciones.py` (29 mutaciones × 7 pasos, sin LLM): por defecto 74 % ok / 1 % mal (antes 71 / 4); con `strict_locators` 75 % ok / 0 % mal / 25 % se abstiene; el combo «señuelo» pasó de 0/7 con 6 mal a 6/7 con 0 mal. Costo: una traducción total de la etiqueta con id cacheado se re-resuelve por semántica.

**Autorreparación sin modelo (encendida por defecto desde 2026-10-22; `Config(heal_fingerprint=False)` la apaga).** Cuando el selector cacheado y el semántico fallan a la vez (cambian el id *y* el
texto), Talos sin LLM no hallaba nada. Con `heal_fingerprint` (el defecto) guarda en cada paso que acierta una huella
estructural pequeña (`Step.fingerprint`: tag, type, name, clases, texto o etiqueta, rol, ancestros cercanos y posición
dentro de su formulario; nunca el valor que escribe el usuario) y, al fallar los dos, puntúa las candidatas del DOM vivo
con umbral **y** margen sobre la segunda (`talos/structfp.py`); sin ganadora clara se abstiene. Va antes del LLM y
marca `selector_origin='fingerprint'` (como `healed`, el gate no lo confía para un envío sin `expect`). Con ese flag, un
paso sin `frame` declarado que no halla el elemento lo busca en los iframes hijos y, si hay **una sola** coincidencia,
usa y cachea el `frame` (`frame_origin='discovered'`, no entra al hash estructural); con dos iframes iguales se abstiene.
**Huella por campo de extracción.** Con el mismo flag, un campo escalar (`Field`) que se lee con éxito por su selector
guarda `Field.fingerprint`: tag, clases, ancestros, posición dentro de su contenedor y su **etiqueta** (encabezado de
columna, `th`/`dt`, la celda anterior de una tabla clave-valor, `aria-label`, o el texto que lo precede), **nunca el
valor** (cambia en cada consulta y es el dato). Si el selector deja de dar valor y el peldaño de pares clave-valor
tampoco, la escalera busca el nodo por la huella con los mismos umbrales (0,62 de puntaje, 0,06 de margen sobre la mejor
candidata que dé *otro dato*; un `td` y el `b` que contiene son el mismo dato) y marca la procedencia
`field_rungs[campo] = 'fingerprint'`; va antes del LLM. Frenos de RN-02: una huella sin clases ni etiqueta no basta; un nodo
que ya leyó otro campo no se reparte; sin ganadora clara el campo queda en `None`. El selector hallado así no se cachea
(no se guarda una adivinanza). Los campos `many` y los grupos llevan la suya con `heal_fingerprint_lists` (encendida por defecto, ver abajo). `heal_fingerprint_text` aplica a la etiqueta. Lo aprendido se guarda y superpone en el
almacén `learned_state` (gana el archivo si el autor edita el campo) y no entra al `structural_hash`. Con
`heal_fingerprint=False`, idéntico a antes (`tests/test_field_fingerprint.py`).

**Huella de listas y grupos (`heal_fingerprint_lists`, encendida por defecto desde 2026-10-23; `Config(heal_fingerprint_lists=False)` la apaga).** Necesita `heal_fingerprint`. Una lista no es un nodo: se
identifica por su contenedor y por cómo cuelgan de él los ítems. Al leer con éxito un campo `many` o un grupo se guarda
(`Field.fingerprint`, `kind: "list"`, sin valores) la huella del contenedor común (tag, clases, ancestros y el título
que lo antecede), la ruta de tags hasta los ítems, la columna y el texto del encabezado `<th>` (según
`heal_fingerprint_text`), las clases comunes y cuántos ítems se vieron; en un grupo, además, la ruta de cada subcampo en la
fila. Si el selector no da nada se puntúan los contenedores (0,62 / 0,06) y los ítems se leen por la ruta, con la columna
que tiene hoy el encabezado guardado. Se abstiene (`None`) con dos contenedores parecidos sin margen, si el encabezado ya no
está, si el mejor contenedor está vacío (lista vacía de verdad), o si un ítem ya lo lee otro campo. No cachea un selector;
lo curado queda en `meta['healings']` y en `field_rungs` como `fingerprint`. Límite dicho: solo actúa cuando el selector
no da nada; un selector que sigue vivo pero lee otra columna (columnas permutadas con las mismas clases) no se corrige.
Medido en el portal sintético `paginada` (3 recetas de campos `many` de mimo, R = 10 por variante; sin LLM; ver
[`DISENO.md`](DISENO.md)): `ids` 0/30 → 30/30; en los otros 6 portales, idéntico con y sin la bandera. Costo: la
huella se aprende en la primera corrida que lee la lista; después no cuesta nada mientras el selector dé filas (medido:
`bench/costo_flags.py`, tabla de 40 filas con 3 campos `many`, Chromium real, dos tandas de 30 corridas alternadas; la mediana encendida quedó
por debajo de la apagada, 1,46 s frente a 1,52 y 1,64 s frente a 1,72: dentro del ruido). Apagada = idéntico a antes. Prueba: `tests/test_field_fingerprint_lists.py`.

**`Field.frame`.** Un campo puede declarar el iframe donde vive (selector CSS del `<iframe>`, o lista afuera→adentro, como
`Step.frame`): la escalera entera (selector, pares clave-valor, LLM) lee dentro de ese frame y la huella se toma y se busca
ahí; si el iframe no aparece, el campo es `None` (`field_rungs` = `marco_no_hallado`). Entra al `structural_hash` (se
declara; cambiarlo decertifica) y deja al campo fuera del fast-path HTTP y del JSON embebido. `talos record` lo graba
cuando marcas con ALT+clic un dato dentro de un iframe del mismo origen (probado de punta a punta; los de otro origen no
se probaron).

**`heal_frame`: curar el iframe que cambia de id (encendido por defecto desde 2026-10-23; `Config(heal_frame=False)` lo
apaga).** Apagado, si el sitio cambia el id o las clases del propio `<iframe>`, el paso falla y el campo sale `None`.
Encendido, un paso o campo que se resuelve dentro de su `frame` guarda una huella del `<iframe>` (`Step.frame_fp`/`Field.frame_fp`: ruta de tags de sus ancestros, `name`, `title`, la
**ruta** de `src` sin query ni fragmento, su posición entre los iframes hermanos y el encabezado que lo precede; nunca
valores; `heal_fingerprint_text` manda sobre `title` y encabezado). Si el selector declarado no aparece, los candidatos
son los iframes del **mismo origen** que el documento que los contiene, en ese nivel de anidamiento (uno de otro origen
nunca es candidato): se elige (a) por la huella, con el umbral y el margen de los pasos (el margen no cuenta la posición,
así que dos iframes gemelos no se adivinan por su orden); sin huella, (b) el único candidato donde el selector o la huella
del paso/campo resuelve; o (c) el único iframe que hay; en cualquier otro caso se abstiene (RN-02). Con una lista
afuera→adentro se cura nivel por nivel. Lo curado queda en `Step.frame_healed`/`Field.frame_healed` (el `frame` del autor y
el `structural_hash` no cambian; el runner nunca escribe la receta: viaja en `updated_recipe` y en el almacén
`learned_state`), `Step.frame_origin='healed'`, y cada curación nueva se reporta en `meta['healings']` con
`source='frame'` (viejo y nuevo selector, `via` = `fingerprint`/`probe`/`single`). Si el iframe curado deja de servir se
vuelve a curar; si el declarado vuelve a servir, se limpia lo curado. Dentro del iframe curado siguen funcionando la
huella de pasos y de campos. Límite: un iframe de otro origen que cambia de id no se cura. Medido en el portal `iframe` del
banco del agente (qwen y mimo, `observation="indexed"`, 3 recetas por modelo, más la receta grabada; R = 10 por variante;
IC 95 % de Wilson): `ids` pasa de 0 % [0-6] (0/60) a 100 % [94-100] (60/60) en las recetas del agente y de 0/10 a 10/10 en la
grabada; `textos` y `estructura` quedan igual (100 % con y sin el flag); «otro dato» es 0; `todo` sigue en 0 %
(0/60 y 0/10: id, clases y etiquetas distintas, igual que en los demás portales). En los portales sin iframes el flag no
cambia nada (por construcción; corrida corta de 7 recetas grabadas, R = 3, `ids` y `todo`: resultados idénticos con y sin él).
Costo con el iframe sano: una comprobación por cada paso o grupo de campos con `frame` (cuatro idas y vueltas a Chromium,
40–55 ms cada una en una máquina con otras cargas). Medido con `bench/costo_flags.py` en una receta con 2 pasos y 1 campo en el
iframe, servidor local, Chromium real y 30 corridas alternadas: mediana de la diferencia por pares +0,10 s sobre unos 3 s por corrida, mismos
datos. Una receta sin `frame` no paga nada. Apagado = idéntico a antes (`tests/test_heal_frame.py`,
`tests/test_heal_frame_real.py`).

```python
from talos import Config, Talos
from talos.recipe import Recipe

t = Talos(config=Config())                                # heal_frame y heal_fingerprint_lists ya vienen encendidos
r = t.run_recipe(Recipe.load("consulta.json"), query="123")
for c in r.meta.get("healings", []):                      # qué se curó en esta corrida
    print(c["source"], c.get("step", c.get("field")), c["old"], "->", c["new"])
# si el sitio renombró el iframe de «marco» a «marco-v2» (salida real, servidor local):
#   frame 1 #marco -> #marco-v2          paso 1 (escribir el documento)
#   frame 2 #marco -> #marco-v2          paso 2 (Consultar)
#   frame estado #marco -> #marco-v2     el campo «estado»; r.data == {'estado': ...} como antes del cambio

Talos(config=Config(heal_frame=False))                    # el iframe solo por su selector declarado, como antes
Talos(config=Config(heal_fingerprint_lists=False))        # sin huella de listas ni grupos, como antes
Talos(config=Config(heal_fingerprint=False))              # sin huella de pasos, campos ni listas (la del iframe sigue)
```

`Config(heal_deep_enum=True)` hace que la lista que ve el LLM atraviese el Shadow DOM abierto, funcione con iframes
(`FrameLocator`) y liste también elementos sin id/name/testid/aria-label (selector `role=…[name=…]`, o `nth` como último
recurso). Apagados = comportamiento idéntico (con prueba); `heal_deep_enum` sigue apagado por defecto.

*Dónde queda lo aprendido (`Config.learned_state`, defecto `"identity"`).* El runner nunca escribe el archivo de la receta
(sirve con recetas montadas `:ro`); lo aprendido (selector cacheado, `selector_origin`, huella, `frame` hallado, firma,
paginación, transporte, `revision`) sigue saliendo en `RunResult.updated_recipe`. Además, `RecipeRunner.run` lo guarda en
`<perfil de la identidad>/.talos_learned/<structural_hash>.json` y lo superpone al empezar la corrida siguiente si el
`structural_hash` coincide (si no, lo ignora). Vale para **toda** entrada que pase por `run_recipe`: `talos run`,
`ServicioTalos.run_recipe` del MCP y `Talos.do` (probado de punta a punta con Chromium real: corrida 1 en el sitio v1,
sitio v2 con ids y textos cambiados, corrida 2 que halla el elemento por la huella sin LLM, en las tres entradas; con una
receta de solo lectura; y sin que la identidad B vea lo de A). Solo guarda una corrida **exitosa** y solo si algo cambió; la
escritura es atómica y, si falla (disco de solo lectura), un aviso por proceso y la corrida sigue. Con `seal_profile` o
`seal_key` el archivo va sellado (DPAPI en Windows, AES-256-GCM con la clave de sellado en el resto; atado al hash, no a la
carpeta) y `export_profile`/`import_profile` lo incluyen; sin ellas va en claro con permiso 0600, como la receta.
`learned_state="shared"` usa un solo almacén para todas las identidades en `<storage_dir>/.talos_learned/` (comparten lo
aprendido: no lo uses si la huella lleva texto de la cuenta) y `None` deja todo como antes (solo `updated_recipe`). Con
`cdp_url`, `"identity"` no guarda (el perfil es del navegador ajeno y no se crea carpeta de identidad, como con
`resource_cache`); `"shared"` sí. Junto
a lo aprendido se guarda lo que traía el archivo: si después se edita a mano un paso o un campo (un selector corregido),
en ese paso o campo gana el archivo y lo aprendido sobre el valor viejo, huella incluida, se descarta; lo demás se sigue
superponiendo (`tests/test_learned.py`). `talos run
… --save` escribe además lo aprendido en el archivo de la receta (`Recipe.save`, atómico: temporal único + `os.replace`).
La huella no entra al `structural_hash` (no invalida un diario). Guarda hasta 40 caracteres del texto visible de enlaces y botones
(p. ej. «Cuenta 4471»), un dato de la cuenta que la receta compartiría con otra cuenta o con quien la publique; la firma
de siempre ya guarda la etiqueta y el placeholder de los campos, así que no es una clase de fuga nueva, pero sí suma el
texto de enlaces y botones. `Config(heal_fingerprint_text="hashed")` guarda en su lugar un conjunto de hashes de
palabras (blake2s de 4 bytes, comparado por Jaccard; es una mitigación contra leer la receta, no un cifrado: un
diccionario de palabras lo revierte) y `"none"` no guarda texto. Banco de 203 pasos, misma tanda: `"plain"` 97 / 1 / 2
(COMBO 93 / 0 / 7) frente a `"hashed"` 97 / 1 / 2 (COMBO 91 / 0 / 9, un paso menos), por eso `"plain"` sigue de defecto.

Medido con `bench/mutaciones.py` (29 mutaciones × 7 pasos = 203 por columna, sin LLM real, misma tanda; % ok / % mal /
% se abstiene; la columna `talos` es con `heal_fingerprint=False`, lo que era el defecto): `talos` 74 / 1 / 25 → con `heal_fingerprint` (ahora el defecto) 97 / 1 / 2; `talos_strict` 75 / 0 / 25 → con la huella 98 / 0 / 2
(0 pasos sobre otro elemento). El 1 % mal restante de `talos` es el de siempre (permuta total de id+name sin `strict_locators`).
Por grupo de filas (antes → después, sin `strict_locators`): COMBO (8 filas) 23 / 0 / 77 → 93 / 0 / 7; Shadow DOM (2) 50 / 0 / 50 →
100 / 0 / 0; iframe (3) 33 / 0 / 67 → 100 / 0 / 0; sin atributos (2) 50 / 0 / 50 → 100 / 0 / 0. Con el oráculo simulado,
`heal_deep_enum` lleva la enumeración de 85 / 1 / 14 a 96 / 1 / 3 (COMBO 62 → 100 %; no cruza iframes no declarados:
eso lo cubre la búsqueda de frame). Costo: ≈ +10 ms por paso medio en el banco (56 → 67 ms, CPU compartida, solo como
razón); la huella cabe en < 300 bytes de JSON por paso. Camino feliz (selector cacheado válido y firma igual): se resuelve en una sola ida y vuelta al driver en vez de tres; `bench/paso_rapido.py`, misma tanda alternada: ≈ 35 → 9 ms por paso (3,8×), y la fila de control del banco 45 → 12 ms; las cuentas ok/mal/abstiene del banco son idénticas por fila y por modo antes y después (0 diferencias en 29 filas × 11 modos), sin opción que activar. Límites: una sola página sintética; la fila «botón→div + orden
invertido» queda en 3/7 (abstiene en lugar de arriesgar). Con un LLM real (Qwen2.5-1.5B local, 29 filas × 7 pasos = 203) el
healing por LLM deja 80 % ok / 15 % sobre otro elemento / 5 % abstiene; `Config(verify_llm_heal=True)` (opt-in) exige que el
elemento que elige el LLM sea compatible con la acción (`fill` → texto, `select` → select/combobox, `click` → clicable,
`check` → casilla) y concuerde en tag/type con la firma guardada; si no, prueba el siguiente candidato o se abstiene, y el
motivo queda en `meta['healings']`. Misma tanda y mismas respuestas del modelo: **81 % ok / 8 % mal / 11 % abstiene** (los
pasos sobre otro elemento bajan de 30 a 16). El 8 % restante son elecciones de un elemento del mismo tipo que el correcto, que la
firma no distingue; si el paso trae huella (`heal_fingerprint`), la verificación también **veta la elección si otro elemento
encaja claramente mejor con la huella guardada** (≥ 0,15 de ventaja): con las mismas respuestas memorizadas, 15 → 9 pasos sobre
otro elemento (7,4 → 4,4 %; IC 95 % 4,5–11,8 y 2,3–8,2, solapados) y 166 → 167 aciertos, sin que ninguna fila empeore. Con un
modelo mayor (Qwen3-4B-Instruct-2507, Apache-2.0) el LLM solo deja 83 % ok / 5 % otro elemento / 12 % abstiene; con
verificación y huella, 84 / 2,5 / 14 %, sin superar al `similo_like` sin LLM (83 / 3 / 14 %): el LLM no aporta aciertos
sobre la heurística en este banco. Detalle en [`DISENO.md`](DISENO.md).

## Evidencia verificable

- **Rutas con navegador** (runner, `Talos.run`, `read()` cuando cae al navegador): screenshot + HTML + **SHA-256**
  + timestamp UTC en `evidence_dir`. El hash es el del archivo guardado (bytes exactos).
- **Vía HTTP** (fast-path, transporte, `read()` por HTTP): el cuerpo de la respuesta + SHA-256 (sin screenshot).
- Con `provenance_ledger`, todas esas rutas sellan la evidencia en una cadena encadenada por hash y, con
  `provenance_key`, firmada Ed25519; un tercero la verifica con la clave pública (`talos verify-evidence`).
- Alterar o reordenar entradas se detecta siempre. **Quitar entradas del final solo se detecta con un ancla**
  (`--expected-count` o `--expected-head`). Texto agregado que nadie firmó también: una clave JSON repetida en una
  entrada (`"url": "<falsa>", "url": "<real>"`, que `json.loads` resuelve con la firmada) o un campo fuera del
  contenido firmado dejan el registro sin autenticar (`tests/test_provenance_texto_no_firmado.py`).
- **Sello de tiempo RFC 3161** (opt-in, extra `[tsa]`). Con `provenance_tsa_url` Talos pide a esa TSA un token
  sobre el hash de la cabeza de la cadena, cada `provenance_tsa_every` entradas o a pedido
  (`talos.provenance.seal_timestamp(talos)`, `EvidenceLedger.timestamp()`). El token va en una **entrada de sello**
  nueva, así que las entradas ya escritas y el formato no cambian. A la TSA solo llega ese hash, por el egreso de
  Talos (con `proxy` y `require_proxy`). Un sello cubre su entrada y todas las anteriores; **no** detecta que
  falten entradas posteriores al último sello (borrar la cola con sus sellos sigue necesitando un ancla).
  `verify_file(ruta, tsa_roots=<PEM>)` comprueba la firma y la cadena de certificados de la TSA contra las raíces
  que se le pasan (los certificados que trae el token no dan confianza por sí solos), además del imprint, el nonce
  y que ninguna entrada diga una fecha posterior al sello más temprano que la cubre (con la `accuracy` del token y `tsa_skew_s` de margen).
  El informe dice hasta qué entrada está sellada la cadena (`timestamped_upto`) y cuándo (`timestamped_at`); si la
  parte sellada tiene una falla de integridad (contenido alterado, eslabón roto), no afirma ninguna fecha (`None`),
  aunque el token sea válido. Si la TSA no responde, la corrida sigue y el intento queda en la cadena sin token (no cuenta como sello).
  Medido con una TSA local (`openssl ts -reply`, raíz propia, 24 pruebas): token válido, imprint de otra entrada,
  token alterado, nonce cambiado, certificado no confiable, reloj adelantado, TSA caída, 4 hilos sin sellar dos
  veces la misma cabeza; `openssl ts -verify` también acepta el token. Con una TSA real
  (`http://timestamp.digicert.com`, hash sintético): la primera petición falló porque DigiCert entrega el conjunto de
  certificados sin el orden DER y `rfc3161-client` lo rechaza (`InvalidSetOrdering`). Talos reordena ahora solo ese
  conjunto, que está fuera de la firma, y guarda los bytes originales. Con eso, una petición del 2026-10-20 dio un
  token que verifica contra las raíces de `certifi` y que con un hash alterado no verifica (una petición, no una
  serie). `talos verify-evidence --tsa-roots <PEM|certifi>` hace lo mismo desde la línea de comandos; un ledger
  sintético sellado por DigiCert el 2026-10-21 verificó con `--tsa-roots certifi` (salida 0) y, con una entrada
  alterada, dio 1 sin afirmar fecha. Las raíces de un paquete PEM que `cryptography` no acepta se omiten (certifi
  trae una con número de serie no positivo). No hay revocación (CRL/OCSP).
- **WARC/1.1 del intercambio HTTP** (opt-in, extra `[warc]`). Con `evidence_warc=True` el fast-path escribe junto
  al cuerpo un `<nombre>.warc.gz` con un registro `response` y otro `request` (cabeceras y cuerpo,
  `WARC-Payload-Digest` = el mismo sha256 de la evidencia) y sella el sha256 del archivo en la cadena
  (`meta.warc`). A mano: `http_capture(..., exchange=resp)`. Los valores de `Cookie`, `Set-Cookie`, `Authorization`
  y `Proxy-Authorization` van censurados salvo con `evidence_warc_secrets=True`; la URL y el cuerpo de la petición
  van completos (un token en la query, una contraseña en un POST o una cabecera propia del sitio como
  `X-Auth-Token` no se censuran). En los WARC de la vía del navegador y de la vía HTTP, `secret_params` (opt-in) tapa
  los valores declarados en la URL, las cabeceras y el cuerpo de la petición (medido en `tests/test_secretos.py`). Límites: el
  cuerpo es el decodificado (`Content-Encoding` pasa a `X-Talos-Orig-Content-Encoding`), las cabeceras no son los
  bytes del socket, solo va el último salto (los anteriores en `WARC-Talos-Hops`) y con curl_cffi la petición
  lleva solo las cabeceras que puso Talos (`WARC-Talos-Request-Headers: partial`). Medido: warcio relee los
  archivos y valida sus digests (pruebas con curl_cffi y con httpx). El transporte (XHR) y `read()` todavía no
  escriben WARC.
- **WARC crudo de la vía del navegador** (opt-in `evidence_warc_raw`, con `evidence_warc`). Cada contexto del
  navegador sale por un proxy MITM local de Talos (`talos.mitm`: 127.0.0.1, puerto libre, credencial aleatoria) y
  el WARC lleva cada petición y respuesta HTTP/1.1 **tal como viajaron** dentro del TLS (cabeza y cuerpo, con su
  `Transfer-Encoding` y su `Content-Encoding`), marcadas `Talos-Capture: raw`, con `WARC-IP-Address`,
  `WARC-Protocol`, `WARC-Cipher-Suite`, el sha256 del certificado del servidor y `WARC-Talos-TLS-Verified`. Entra
  todo lo que el contexto mandó por la red desde que se instaló el registrador (documento, subrecursos, XHR,
  handshake de WebSocket); `evidence_warc_xhr` no cambia nada ahí. El proxy es del CONTEXTO, no de la página: el WARC
  de una página incluye también el tráfico de las demás pestañas y ventanas emergentes del mismo contexto mientras
  su registrador está suscrito (desde que se instala hasta que esa página se cierra); para un WARC de una sola
  página, una página por contexto (`tests/test_recursos_corridas_largas.py`). La CA es efímera y propia de cada contexto (P-256;
  su clave se descarta al firmar la hoja; la clave de la hoja solo está en claro en RAM: OpenSSL la lee cifrada desde
  un `memfd` en Linux o desde un temporal que se borra en el acto en Windows) y la acepta solo ESE Chromium, por
  `--ignore-certificate-errors-spki-list`: nada va al almacén del sistema. El proxy valida el certificado y el nombre
  del servidor (almacén de OpenSSL o de Windows; `certifi` si está vacío): si no valida, Chromium falla con
  `net::ERR_CERT_AUTHORITY_INVALID`, al servidor no le llega ninguna petición y el motivo queda en el log
  (`talos.mitm`); con `ignore_https_errors=True` no valida y lo marca. Con `block_private_networks` el mismo proxy
  revisa cada destino como el de la guarda (todas las IP, conecta a la revisada, `403`); con o sin ella encadena a
  `Config.proxy` (`http`, `https` con TLS dentro de TLS, `socks4`/`socks5`).
  Censura igual que el WARC reconstruido (`Cookie`, `Set-Cookie`, `Authorization`, `Proxy-Authorization` y
  `secret_params` en la URL, las cabeceras y el cuerpo de la petición; el cuerpo de la respuesta va intacto); la
  credencial del proxy de salida se censura siempre, también con `evidence_warc_secrets`. Topes por página: 200
  intercambios, 1 MiB por cuerpo (`WARC-Truncated: length`; el sha256 de todo el cuerpo en
  `WARC-Talos-Full-Payload-Digest`) y 8 MiB en total. Límites medidos (`tests/test_warc_crudo.py`): solo HTTP/1.1
  (a un servidor que ofrece `h2` le llega HTTP/1.1; sin el proxy Chromium elige `h2`); el TLS hasta el servidor es
  el de Python (otra huella TLS, sin completar cadenas por AIA ni revocación); de un WebSocket van el handshake y el
  `101`, no los mensajes; las `1xx` se reenvían sin grabarse; lo que Talos sirve sin red (caché de recursos) no
  aparece; con `cdp_url` se niega (`RuntimeError`). Coste medido (servidor HTTPS local, página con 12 subrecursos y
  1 XHR sin caché, mismo lote, la CPU del equipo al 96–100 %): 1,07–1,37× la latencia por página del WARC
  reconstruido y 1,12–1,35× su CPU (proceso + Chromium); el WARC pesa 83 KiB frente a 2 KiB porque lleva los 15
  intercambios con cuerpo. Contra un sitio público de prueba (bot.sannysoft.com): 22 respuestas de 8 hosts, todas
  con el certificado verificado.
- **Tiempos por salto** (siempre, sin flag). `resp.talos.timings` trae un `HopTiming` por salto (`resp.talos.timing`
  = el último) con `dns_ms`, `connect_ms`, `tls_ms`, `ttfb_ms` y `total_ms`. Con curl_cffi salen de `getinfo` de
  curl (las cinco fases); con httpx, `connect_ms`/`tls_ms` salen de `extensions["trace"]`, `ttfb_ms`/`total_ms` se
  miden alrededor y `dns_ms` queda `None` (httpx no lo separa del connect). Lo que el cliente no da es `None`; con
  la conexión reusada connect/TLS valen 0.0 y en http plano `tls_ms` es `None`. Cada salto dice además
  `http_version` (`"HTTP/1.1"`, `"HTTP/2"`, `"HTTP/3"`) y `reused` (`True` si fue por una conexión ya abierta: en
  curl, `NUM_CONNECTS` = 0; en httpx, sin eventos de connect). Probado con servidor local y los dos clientes: tras
  un 302 en keep-alive, el primer salto da `reused=False` y el segundo `True`. Costo medido con `bench/techo_http.py` (`talos_fetch`, secuencial, mediana de 5 a 8 corridas
  alternadas contra el código anterior, CPU compartida con ruido de ±20 %): curl_cffi 1106 → 1408 req/s y httpx
  476 → 450 req/s; es decir, no se distingue del ruido.
- **OpenTelemetry** (opt-in, extra `[otel]`). Con `Config(otel=True)` y `opentelemetry-api` instalado,
  `RecipeRunner.run` emite spans `talos.run_recipe` → `talos.step` → `talos.fetch` al `TracerProvider` global
  (el SDK y el exportador los pone quien integra). Atributos: receta, índice y acción del paso, método, host, ruta
  SIN query ni fragmento ni credenciales, estado, saltos, tiempos, `network.protocol.version` y
  `talos.connection_reused`; nunca valores, cookies, cabeceras ni mensajes de
  error (solo `error.type`). Apagado, o sin el paquete (aviso en el log y sin spans), no se importa
  `opentelemetry`. Probado con un exportador en memoria (`opentelemetry-sdk` 1.45, solo en las pruebas). Los
  fetch de las vías HTTP (fast-path, transporte) cuelgan de `talos.run_recipe`; los de un paso, de su `talos.step`.
- **Errores**: toda excepción propia hereda también de `talos.TalosError` y conserva su base (`RuntimeError`,
  `TimeoutError`...), así los `except` existentes no cambian. **Tipos**: el paquete lleva `py.typed` (PEP 561).
- Sin los extras, Talos funciona igual; pedir una de estas opciones falla al crear `Talos` con un mensaje que
  dice qué instalar.

## Arquitectura (capas)

```
Talos (fachada)
 ├─ recipe / runner / journal   receta JSON + runtime determinista + checkpoint reanudable
 ├─ ladder                      escalera de extracción (selector → estructura → LLM-schema → visión)
 ├─ transport / fastpath        vía HTTP: XHR aprendido y HTML estático sin navegador (con prefer_http)
 ├─ http / httpflow / cookiesession   egreso HTTP único (proxy-aware), redirecciones y sesión con ámbito
 ├─ download                    descargas con la sesión (HTTP en streaming → navegador)
 ├─ sessioncheck / account      comprobación por HTTP, latido, una cuenta = un inicio de sesión
 ├─ browser / profilelock / session_cookies / session   perfiles por identidad, candado, cookies de sesión
 ├─ throttle                    retardo cortés + AdaptiveRateLimiter
 ├─ agent / record / corpus     autor (explore), reparador (repair), grabador, corpus few-shot
 ├─ captcha/                    detector genérico + escalera de solvers + reintentos
 ├─ models/                     modelo OpenAI-compatible (visión + extracción)
 ├─ locators / healing          localizadores semánticos + self-heal
 ├─ fingerprint(+_inject) / human   fingerprint por perfil y humanización (opt-in; ver límites)
 ├─ concurrent                  ParallelBatch: un navegador por hilo
 ├─ aio                         AsyncTalos (asyncio sobre hilos dedicados) + make_async_fetcher
 ├─ durable / submitledger      idempotencia, retry, saga; at-most-once de envíos
 ├─ evidence / provenance       prueba con hash + cadena firmada
 ├─ crawler / sitemap / robots  descubrimiento de sitio + change-tracking
 └─ proxypool / breaker / dlq / metrics   egreso, resiliencia y observabilidad
```

## Configuración: TODO lo que puedes activar

`Config` es conservador a propósito: casi todo viene apagado, y apagado se comporta como antes de que la opción
existiera. **El inventario completo, opción por opción, con qué hace, para qué sirve, sus valores y un ejemplo, está en
[`docs/opciones.md`](opciones.md)**; las tablas de abajo dicen además lo medido de cada una.

Encendido por defecto (cada uno se apaga con su campo; la tabla con cómo apagarlos está en
[`docs/opciones.md`](opciones.md#encendido-por-defecto)): `wait_frame_navigation`, `wait_click_xhr`,
`merge_disable_features`, `learn_transport` (aprende, pero no cambia la ruta), `ground_llm`, `llm_compact_schema`, la
autorreparación sin LLM (`heal_fingerprint` y, desde el 2026-10-23, `heal_fingerprint_lists` y `heal_frame`),
`learned_state="identity"`, `explore_observation="indexed"`, `resource_cache` (modo `"auto"`),
`clean_browser_metrics`, el tope de caché del perfil `profile_cache_max_mb=64` y `browser_env_scrub`. Presets:

```python
from talos import Config, Talos
Talos(config=Config.fast())      # prefer_http + adaptive_throttle (lectura en objetivos no hostiles)
Talos(config=Config.stealth(proxy="http://user:pass@host:port"))   # spoof_fingerprint + humanize + adaptive_throttle
Talos(config=Config.lean())      # Headless.OLD (headless-shell) + low_end_device_mode + reuse_driver (no hostiles; ver «Recursos y seguridad»)
Talos(config=Config())           # conservador (default)
# se combinan con overrides: Config.stealth(locale="es-CO", timezone="America/Bogota")
```

### Velocidad
| Flag | Default | Qué hace | Medido |
|---|---|---|---|
| `prefer_http` | False | `run()` intenta la vía HTTP antes que Chromium | fast-path 7–14× a 100 ms de latencia (servidor local) |
| `learn_transport` | **True** | Aprende el XHR que trae el dato; se reejecuta con `prefer_http` | runner 9–10× a 100 ms; bench 2,1–2,3× frente a un navegador caliente |
| `adaptive_throttle` | False | Pausa por dominio según el riesgo observado; también es el default de `throttle` en `run()` | baja 0,05 por corrida limpia (−100 % tras ~20), por navegador y por HTTP |
| `throttle_floor_ms` · `throttle_initial_risk` | 0 · 1.0 | Piso y riesgo inicial del adaptativo | no medido hasta convergencia |
| `block_resources` | `()` | No descarga los tipos dados, en todo el contexto: `("image","media","font")` | Con assets lentos acelera 32–52 %; con assets locales sin latencia es 13–38 % más lento (3 corridas del bench: depende de la latencia y de la carga) |
| `parallel_workers` | 0 | Lote por hilos (un navegador por hilo) vía `ParallelBatch` | 3,2× con 4 hilos y Chromium real |
| `learn_structural_selectors` | False | Aprende rutas `nth-of-type` cuando no hay ancla ni id | — |
| `reuse_driver` | False | El driver de Playwright (proceso node) se lanza una vez POR HILO y los `start()` siguientes lo reusan; `stop()` solo lo suelta (se detiene al salir el proceso o con `talos.browser.shutdown_shared_driver()`). No usar en hilos efímeros: el driver de un hilo que muere queda vivo hasta que sale el proceso. Si el driver del hilo muere (node caído), el siguiente `context()` lanza otro; ante otro fallo de lanzamiento no se toca (prueba: `tests/test_sobrecosto.py`) | `start()` ≈0,5 s → 0; receta de 4 pasos 1,6–2,5 s → 1,0–1,2 s (mediana, 50 ms de latencia, `bench/perfil.py`) |

`Config.fast()` frente a `Config()`, 8 consultas al mismo dominio en servidor local: 7274 → 1156 ms (6,3×).
`SessionHost(confirm_wait="load")` (opt-in, default `"networkidle"`) no espera a que la red quede quieta al confirmar la sesión: préstamo con inicio de sesión 2,6 s → 1,6 s (mediana de 2 tandas). Solo vale si el portal decide su redirección a `/login` antes del evento `load`.

Todas las cifras son de un servidor local; con red real dependen del sitio. Mide en tu caso con
`bench/benchmark.py`.

### Recursos y seguridad (todo opt-in; apagado = comportamiento idéntico)
| Flag | Default | Qué hace | Medido |
|---|---|---|---|
| `chromium_sandbox` | False | Quita el `--no-sandbox` que Playwright pone mientras sea False: un renderer comprometido deja de correr con los permisos del usuario. En Linux necesita crear espacios de usuarios; en Docker, el perfil `examples/docker/seccomp-chromium.json` (sin `SYS_ADMIN`, ver «Docker»). Si Chromium no arranca, déjalo en False | Prueba con Chromium real: con el flag no hay `--no-sandbox` en el cmdline de ningún proceso; sin él sí. En Windows arranca y la RAM no cambia (+0,5 MB). En Linux (WSL) y en Docker con ese perfil la misma prueba pasa y además ve hijos de Chromium en otro espacio de usuarios; con el seccomp por defecto de Docker no arranca (la prueba se omite) |
| `browser_env_scrub` | `('TALOS_SEAL_KEY', 'TALOS_SEAL_KEY_FILE', 'TALOS_API_KEY', 'FIREWORKS_API_KEY')` | **Encendido por defecto** (arreglo de seguridad; no cambia nada visible): variables de entorno (nombre exacto o patrón `fnmatch`, p. ej. `"*_TOKEN"`; en Windows sin distinguir mayúsculas) que Chromium no hereda. Solo cambia el entorno de Chromium: Python y el driver de Playwright conservan las suyas. `()` = Chromium hereda todo, como antes | En Linux (Playwright 1.61), leyendo `/proc/<pid>/mem`: sin el campo, los 9 procesos de Chromium (browser, zygotes, utility, renderers, GPU) llevaban `TALOS_SEAL_KEY=<clave>` en memoria, aunque `/proc/<pid>/environ` no lo muestra (Chromium reescribe esa zona con su título); con el campo, ninguno (`tests/test_seguridad_cuentas_real.py`). El driver `node` sí la lleva |
| `low_end_device_mode` | False | Añade `--enable-low-end-device-mode`. **Es una señal que la página lee**: `navigator.deviceMemory` pasa de 32 a 2 (medido en una página `127.0.0.1`; en un contexto no seguro es `undefined` con y sin el flag) | −11 % de USS en el modo Chrome completo |
| `Headless.OLD` | — | Con Playwright 1.61 `headless=True` lanza `chrome-headless-shell` (comprobado por la ruta del ejecutable y su cmdline), no el Chrome completo. Costo: otro binario, UA `HeadlessChrome`, sin extensiones | −27 % de USS (71 vs 98 MB, 4 procesos frente a 7) |
| `kill_on_close` | False | Si Python muere a la fuerza, el árbol del navegador muere. **Windows:** mete el driver de Playwright en un Job Object con kill-on-close justo tras arrancarlo y antes de lanzar Chromium (los hijos lo heredan). **Linux/macOS:** un vigía (`talos/_vigia.py`, proceso aparte, solo librería estándar, en su propia sesión) tiene el extremo de lectura de un pipe; al morir Python el SO entrega EOF y el vigía mata con SIGKILL el árbol del driver, también lo desprendido o huérfano. Sin root y dentro de un contenedor (no usa cgroups). Con `reuse_driver` va uno por driver compartido. Si falla, no hace nada y avisa una vez en el log | Windows: un subproceso con Talos matado con `TerminateProcess` no deja ningún Chromium vivo (filtrado por su `--user-data-dir`); driver y Chromium aparecen dentro de un job. Linux (WSL Ubuntu 24.04, Chromium real): con el árbol congelado (SIGSTOP, un navegador colgado que no ve el EOF) y `kill -9` a Python, sin vigía quedan los 10 procesos (3 de 3); con vigía no queda ninguno (10 de 10, en 15–73 ms). Con el navegador sano, Chromium y node salen solos también sin vigía (3 de 3, ~0,5 s), como en Windows: el vigía cubre al colgado. macOS: ruta POSIX genérica (`ps`), sin probar. Pruebas en `tests/test_vigia_posix.py` |
| `graceful_signals` | True | **Encendido por defecto.** Mientras haya un navegador arrancado en el hilo principal, Ctrl+C (SIGINT) y SIGTERM (`docker stop`) cierran en orden: se guardan las cookies, se sella el perfil, se cierra Chromium y se sale (`KeyboardInterrupt`; SIGTERM con código 143). Antes la señal mataba el greenlet de Playwright y el `finally` que cierra el contexto giraba para siempre (Ctrl+C), o el proceso moría sin guardar (SIGTERM). Solo reemplaza el manejador por defecto: uno propio del programa no se toca, y vuelve el anterior al parar el último navegador. Una segunda SIGTERM mata en seco. `False`: como antes (`talos/_senales.py`) | Linux (WSL Ubuntu 24.04, Chromium real, `seal_profile` y `persist_session_cookies`): SIGTERM a mitad de una espera sale con 143 en 0,7–1,7 s (3 de 3), la cookie de sesión llega a la corrida siguiente, no queda el perfil en claro en `/dev/shm` ni Chromium vivo; sin el arreglo salía al instante, sin la cookie, sin sellar lo nuevo y con el perfil en claro en `/dev/shm`. Ctrl+C sale con 130; sin el arreglo, el proceso quedó con la CPU al 100 % hasta matarlo (8 min). Windows: Ctrl+C sale y guarda la cookie (sin el arreglo, colgado; cortado a los 60 s) y SIGTERM sale con 143 (sin el arreglo, código 3 y sin la cookie). Pruebas en `tests/test_senales.py` |
| `memory_limit_mb` | None | Tope de memoria del árbol (driver + Chromium, no Python); implica `kill_on_close`. **Windows:** tope de COMMIT del job; pasado el tope, la reserva falla dentro de la página y el navegador sigue vivo. Dimensiónalo con holgura (un navegador reserva ~1,5–2 GB de commit). **Linux/macOS:** aplicación BLANDA, no `memory.max` de cgroup: el vigía suma cada 0,2 s el RSS anónimo (residente menos compartido, de `/proc`) y, pasado el tope, mata el proceso más grande que no sea el driver; la pestaña muere (evento `crash`, «Page crashed») y el navegador sigue. Ojo: una llamada de Playwright EN VUELO contra esa pestaña (p. ej. un `evaluate`) no vuelve nunca (medido con SIGKILL manual al renderer: pasa con cualquier señal de muerte, y es lo que haría el OOM killer); use `page.on("crash")` y plazos. Puede pasarse entre dos lecturas | Windows: con 3000 MB, reservar bloques de 100 MB falla antes de 60 y la página sigue respondiendo; con 16000 MB no estorba. Linux (Chromium real, base 282 MB anónimos): con topes de 700, 900 y 1200 MB el vigía mató el renderer al leer 708, 938 y 1239–1290 MB (rebase de 8 a 90 MB sobre el tope); una página nueva abre y responde; un árbol chico con tope alto no se toca (prueba sintética). Prueba en `tests/test_vigia_posix.py` |
| `block_private_networks` | False | Guarda SSRF (`talos.netguard`): `read`, el fast-path y el navegador no salen a loopback, privadas, link-local (`169.254.169.254`), CGNAT, ULA, reservadas, multicast ni IPv4 mapeada en IPv6, tampoco escritas en forma rara (`2130706433`, `0x7f.1`, `0177.0.0.1`, `127.1`, dígitos de ancho completo). Un host con `%XX` se bloquea (curl y el navegador lo decodifican y leerían otro host); no se decodifica a propósito, porque la guarda y cada cliente lo harían cada uno a su modo y ningún host público lo necesita. Una IPv4 en forma no canónica (`1.2.3.4.`) también se fija a la IP revisada (curl la leía como nombre y la resolvía por su cuenta). Revisa todas las IP del DNS y cada salto (redirecciones y autoenvíos de `httpflow.send`); si no resuelve, bloquea. El fallo es `ok=False` con `destino bloqueado por block_private_networks: <host> (<motivo>)`, nunca contenido. En HTTP sin proxy conecta a la IP revisada (curl `CURLOPT_RESOLVE`, httpx con backend propio). En el navegador: ruta de contexto + un proxy local por el que sale todo, porque la ruta de Playwright no ve los saltos de una redirección. `private_network_allow` exime hosts por nombre. También en `talos.download` (`download(block_private=True)`; `fetch_file` la hereda del contexto): un destino interno da `reason='blocked'` sin archivo. Y en `make_async_fetcher(block_private=True)`, con la IP revisada fijada por tarea aunque las corrutinas compartan la `AsyncSession`; `AsyncTalos.read`/`run_recipe` la heredan del `Config` del hilo. El proxy local del navegador exige una credencial aleatoria de la instancia (otro proceso de la máquina no puede usarlo para salir con la identidad de red de Talos). Con `Config.proxy` (`http://`, `https://`, `socks5`, `socks5h`, `socks4`, `socks4a`) o un proxy del entorno (`HTTP_PROXY`…), el túnel se le pide a la IP revisada (`CONNECT <ip>:<puerto>` o SOCKS con la IP; curl con `CURLOPT_CONNECT_TO`, httpx y el proxy local con un túnel propio) con `Host`/SNI = el nombre, también para el HTTP plano: el DNS del proxy no interviene. El proxy local del navegador encadena a cualquiera de esos, con su autenticación. Sin proxy, curl (sync y aio) comprueba `primary_ip` tras conectar: otra IP, sin contenido. Con la guarda Chromium arranca con `--webrtc-ip-handling-policy=disable_non_proxied_udp` (WebRTC sin UDP, solo por el proxy) y `cdp_default_context=True` es un error (ese contexto no sale por el proxy local). **Residuos:** un proxy que no admite `CONNECT` a una IP, o que lo niega al puerto 80 del HTTP plano (Squid de fábrica: `deny CONNECT !SSL_ports`), da error en ese salto; `TALOS_NETGUARD_PROXY_DNS=1` (o `Config.block_private_proxy_dns=True`) le pasa el nombre y el rebinding en su DNS vuelve a quedar abierto (en HTTP plano por un `http://` así, solo se reenvía la primera petición de cada conexión); con `cdp_url` WebRTC depende de cómo se lanzó ese navegador (aviso en el log); un host de `private_network_allow` va por nombre | `tests/test_netguard.py`: 47 formas de host internas bloqueadas y 8 públicas que pasan; con curl_cffi y con httpx, una redirección de un servidor «público» a 127.0.0.2 se corta sin que 127.0.0.2 reciba la petición, y un nombre inexistente fijado a la IP revisada conecta (no hay segunda resolución). `tests/test_prop_egreso.py` (hypothesis): una IPv4 o IPv6 en cualquier forma se lee como la IP que se escribió y como la lee `getaddrinfo`; con curl_cffi (directo y por SOCKS5) y httpx, 127.0.0.2 no recibe ninguna petición se escriba como se escriba el host (formas de IPv4, `%XX`, userinfo, punto final) y el cliente nunca resuelve el nombre por su cuenta. Chromium real: sin la guarda la redirección entrega el contenido interno; con ella `read` da `ok=False` y el iframe y el `fetch` a 127.0.0.2 no llegan. `tests/test_netguard_residuos.py`: `download` y `fetch_file` (curl_cffi y httpx) dan `blocked` sin archivo y sin que 127.0.0.2 reciba nada, también tras una redirección; 40 corrutinas a 40 nombres con 2 transferencias a la vez llegan cada una a su IP revisada (con la entrada compartida, el modelo ingenuo, fallan 37 de 40); Chromium real con `Config.proxy` y la guarda: la redirección a 127.0.0.2 falla, la página pública se lee a través del proxy de salida, y con solo la ruta la misma redirección entrega el contenido interno. `tests/test_netguard_salida.py`: con un «público» en 127.0.0.1 y un interno en 127.0.0.2 en el mismo puerto y el DNS del proxy apuntando al interno, curl_cffi, httpx y el aio por un proxy `http://` piden `CONNECT 127.0.0.1:<puerto>` con `Host` = el nombre y leen el público (sin la guarda, o con `TALOS_NETGUARD_PROXY_DNS=1`, el proxy entrega el interno); en HTTPS el SNI es el nombre; lo mismo con `socks5h`, con `HTTP_PROXY` del entorno (curl) y con un proxy `https://` (curl, httpx y el proxy local); el proxy local encadena a socks4/4a/5/5h con la IP revisada y la credencial; el curl síncrono desviado a otra IP no entrega el contenido. Chromium real: sin la guarda una página manda 141 datagramas UDP (STUN y comprobaciones ICE) a 127.0.0.2 y abre TURN/TCP a él; con la guarda, 0 candidatos ICE y 0 paquetes, también con `extra_args` pidiendo la política `default`; con `socks5://` la redirección a 127.0.0.2 falla |
| `browser_model` | `"persistent"` | `"driver"`: un solo driver `node` de Playwright por proceso (`talos/puente.py`, API async en un hilo propio y proxies sync) en vez de uno por hilo. Manda sobre `reuse_driver`. Sigue habiendo un Chromium por perfil. Los handlers (`page.on`, `route`, …) corren en el hilo que los registró, en su siguiente llamada. Un predicado de `expect_*`/`wait_for_event` tiene un plazo de 5 s (al vencer da «no coincide»). Si el `node` muere, las llamadas en vuelo de todos los hilos fallan con `DriverDiedError` y el siguiente `start()` lo relanza. Sin Job Object (`kill_on_close`/`memory_limit_mb` no aplican; se avisa en el log). `"shared"`: el mismo `node` y un Chromium por cada `shared_contexts_per_browser` identidades abiertas a la vez; cada identidad en un contexto nuevo con su `storage_state` sellado en el perfil (qué guarda y qué no, en «Modelos de navegador», abajo) | 8 hilos × 8 identidades, mediana de 3, máquina con otras cargas, tiempos indicativos: USS 1628 → 984 MB (−40 %; 8 `node` → 1, Chromium igual), ítems/s −2 %. `ParallelBatch` de 8 workers, 8 parejas alternadas (`bench/puente_async_medir.py lote`): USS media −25 %; ítems/s sin diferencia sistemática (5 de 8 parejas a favor de `driver`, de −17 % a +19 % por pareja: es el ruido del máquina con otras cargas, tiempos indicativos; el −5 a −10 % que se había anotado no se reproduce). El loop único no es el cuello: su hilo gasta 7–12 s de CPU en lotes de 33–52 s (≤ 25 % de un núcleo) y los picos de lag (47–562 ms) no siguen al rendimiento. Linux (WSL, Ubuntu 24.04, 3 parejas): lote 0,56 → 0,61 ítems/s, 8 hilos × 8 identidades USS 1784 → 1217 MB (−32 %). Con el `node` matado a mitad, las llamadas en vuelo fallan en 0–16 ms y relanzar tarda 0,6–0,9 s. Pruebas en `tests/test_puente.py` (17 + 1 sin navegador, también con patchright). Con patchright, ver «Patchright» |
| `shared_contexts_per_browser` | 4 | Con `browser_model="shared"`: contextos abiertos a la vez por Chromium; si todos están llenos se lanza otro. Un Chromium hace en un solo hilo de su proceso de navegador las capturas de página completa de todas sus páginas: más contextos por Chromium, menos RAM y menos ritmo con páginas largas | 8 hilos × 8 identidades: 1 Chromium (8) 626 MB y 13,8 ítems/s, 2 (4) 679 MB y 18,1, 4 (2) 779 MB y 21,4; `driver` 985 MB y 21,5. Lote con página corta: 4 por Chromium da 2,72 ítems/s frente a 2,09 de `driver`; con página de 3000 filas, 0,53 frente a 1,04 (tabla en «Modelos de navegador») |
| `Config.lean()` | — | Preset: `Headless.OLD` + `low_end_device_mode` + `reuse_driver` (con `setdefault`: se puede sobrescribir). **Solo para objetivos no hostiles**: el shell es detectable y `deviceMemory` baja | Árbol completo (driver node + Chromium), 1 navegador, 1 pestaña, mediana de 3, máquina con otras cargas, tiempos indicativos: `Config()` 186 MB de USS (8 procesos de Chromium) frente a `Config.lean()` 155 MB (4 procesos), −17 %; la parte de Chromium 95 → 64 MB (−33 %). `reuse_driver` no baja la RAM en reposo (sigue habiendo un `node` de ~91 MB por hilo): evita relanzar ese driver en cada corrida del hilo |

`XhrTap` descarta en el handler las respuestas cuyo `content-length` supera `max_bytes`, sin leer el cuerpo (antes se bajaba entero y luego se tiraba); sin cabecera (chunked) sigue aplicando el tope al leer. `RobotsChecker` guarda como mucho 256 hosts (LRU).

### Modelos de navegador (`browser_model`, opt-in)

| Modelo | Procesos | Estado de cada identidad |
|---|---|---|
| persistent (defecto) | Un `node` por `TalosBrowser` (o por hilo con `reuse_driver`) y un Chromium por perfil | La carpeta del perfil de Chromium, completa |
| driver | Un `node` por proceso y un Chromium por perfil | Igual que persistent |
| shared | Un `node` por proceso y un Chromium por cada `shared_contexts_per_browser` identidades abiertas a la vez (y por combinación de `headless`, `channel`, `args` y `chromium_sandbox`); cada identidad abre un contexto nuevo | Su `storage_state` sellado en `<perfil>/.talos_state` |

Con `shared` (pruebas con Chromium real en `tests/test_shared_model.py`):

- **Aislamiento.** Dos identidades abiertas a la vez en el mismo origen y el mismo Chromium: la segunda no ve las
  cookies, localStorage, sessionStorage, IndexedDB ni Cache Storage de la primera, no usa su caché HTTP (el
  servidor recibe una petición más) y ninguna de sus peticiones lleva la cookie de la otra ni sale por una conexión
  de la otra. UA, viewport, idioma, zona horaria y proxy se pasan a `new_context` (por identidad); lo probado es el
  proxy: con la guarda SSRF, una redirección a 127.0.0.2 se corta sin llegar.
- **Qué se conserva** entre aperturas: cookies duraderas, localStorage e IndexedDB (`storage_state(indexed_db=True)`).
  Sellado como las cookies de sesión: DPAPI en Windows; AES-256-GCM con `seal_key`, `TALOS_SEAL_KEY` o
  `TALOS_SEAL_KEY_FILE` en los demás SO; sin clave, en claro con permiso 0600 y un aviso, y un archivo sellado no se
  reescribe en claro. Atado a la carpeta de la identidad: el archivo de otra, copiado, no se abre. Las cookies de
  sesión no vuelven (como en un perfil), salvo con `persist_session_cookies`. Si el archivo no se abre (otra clave,
  alterado), el contexto abre en frío y al cerrar NO se escribe encima. El clon `<base>#w<n>` de `ParallelBatch`
  recibe el estado del base resellado para su carpeta.
- **Cuándo se escribe:** al cerrar el contexto y con `TalosBrowser.save_session(ctx)`, con el candado de la identidad
  tomado (la misma identidad en dos hilos da `ProfileInUseError`). Si el Chromium o el proceso caen, se pierde lo
  cambiado desde que se abrió: el archivo queda como estaba y el siguiente contexto lanza otro Chromium.
- **Qué NO conserva frente a un perfil persistente:** historial, caché HTTP en disco y caché de código, service
  workers y Cache Storage, sessionStorage, permisos concedidos, preferencias del perfil (zoom, idioma de contenido…),
  extensiones, contraseñas y autocompletado, HSTS y el estado de red (DNS, conexiones). Valores de IndexedDB que
  Playwright no serializa (p. ej. `Blob`): sin probar. Un perfil que ya existía como persistent no se migra: al
  pasar a `shared` la identidad empieza sin su estado de Chromium.
- **Qué no aplica:** el watchdog del runner (busca el `--user-data-dir` del perfil, que el Chromium compartido no
  tiene), `kill_on_close` y `memory_limit_mb` (como con `driver`). Un Chromium compartido sin contextos se cierra a
  los 30 s; si se cae, sale del reparto.

Ritmo y RAM (Ryzen 9 9900X (Zen 5), 96 GB, Windows; máquina con otras cargas: tiempos indicativos; mediana de 3 por modelo en la misma tanda,
`bench/puente_async_medir.py`; ×N = contextos por Chromium):

| Escenario | persistent | driver | shared ×8 | shared ×4 (defecto) | shared ×2 |
|---|---|---|---|---|---|
| 8 hilos × 8 identidades, lectura ligera (`ram`): USS de Chromium + `node` + Python, ítems/s | 1635 MB · 25,1 | 985 MB · 21,5 | 626 MB · 13,8 | 679 MB · 18,1 | 779 MB · 21,4 |
| `ParallelBatch` de 8, 40 ítems, página de 60 filas (`lote --filas 60`): ítems/s · pico | 1,64 · 854 MB | 2,09 · 479 MB | 2,36 · 424 MB | 2,72 · 445 MB | — |
| Ídem, página de 3000 filas (`lote`): ítems/s · pico | 0,80 · 4678 MB | 1,04 · 4512 MB | 0,28 · 2100 MB | 0,53 · 3181 MB | 0,79 · 4959 MB |

Las dos filas de lote son con la puerta de capturas (abajo). En la tanda anterior, sin ella: 3000 filas, ×8 0,30 ·
6153 MB, ×4 0,55 · 5664 MB, ×2 0,82 · 4661 MB (persistent 0,99 · 5126, driver 1,05 · 3870); 60 filas, ×8 1,60 ·
657 MB, ×4 3,00 · 446 MB (persistent 2,23 · 1003, driver 2,32 · 440). La carga del servidor cambia entre tandas:
se compara dentro de cada una. Con páginas cortas `shared` ×4 va más rápido que `driver` con el mismo pico (lanza 2
Chromium en todo el lote; `driver`, 40: uno por ítem); con páginas muy largas va a la mitad.

En Linux (WSL Ubuntu 24.04, Python 3.12, con la puerta, mediana de 2 por modelo en la misma tanda; resultados en
`bench/resultados_recursos/*_linux.json`):

| Escenario | persistent | driver | shared ×8 | shared ×4 (defecto) | shared ×2 |
|---|---|---|---|---|---|
| `ram`: USS de Chromium + `node` + Python, ítems/s | 1776 MB · 9,5 | 1153 MB · 9,9 | 740 MB · 7,6 | 712 MB · 10,0 | — |
| `lote --filas 60`: ítems/s · pico | 1,52 · 1609 MB | 1,96 · 1020 MB | 1,42 · 595 MB | 2,15 · 655 MB | — |
| `lote` (3000 filas): ítems/s · pico | 0,43 · 10021 MB | 0,56 · 9414 MB | 0,18 · 3138 MB | 0,29 · 4335 MB | 0,39 · 7752 MB |

El mismo patrón que en Windows: ×4 iguala el ritmo de `driver` en `ram` con −38 % de RAM y lo pasa con páginas
cortas; con páginas muy largas va a la mitad.

Por qué `shared` baja en lote con páginas largas (medido): la evidencia del runner es una captura de página
completa (1265 × 54492 px en el banco) y en el proceso de navegador de Chromium ese trabajo cae en UN hilo
(≈2 s de CPU de ese hilo por captura). Con `async_api` puro, sin Talos: 8 capturas a la vez en un Chromium tardan
17–23 s; en 8 Chromium, 6,3–6,5 s. No es el puente (el mismo lote con perfiles persistentes sobre un solo driver da
1,01 ítems/s), ni `storage_state` (81 ms por ítem), ni renderers acumulados (~15 procesos estables). Remedios: más
Chromium (`shared_contexts_per_browser`) para el ritmo, y una puerta de 2 capturas completas a la vez por Chromium
para la RAM: las que esperan en fila retenían su imagen (8 en fila: pico de 4,1–4,4 GB; con la puerta, 1,5–1,7 GB
en el mismo tiempo; con 1 a la vez, 1,2 GB pero +20 % de tiempo).

### Caché de recursos (`resource_cache`, encendida por defecto)

Talos puede servir él mismo los scripts, hojas de estilo, imágenes y fuentes (`talos/resourcecache.py`). Una ruta del
contexto responde con `route.fulfill` lo que ya tiene, y un oyente de `requestfinished` guarda lo que llegó entero de
la red (una respuesta cortada termina en `requestfailed` y no se guarda). La caché está en dos niveles: **RAM
caliente** (una LRU por proceso, con un solo tope para todos los navegadores del proceso) y **disco** (índice SQLite
que comparten varios procesos, más un archivo por contenido; sobrevive a reinicios). Los dos niveles tienen tope LRU y
al pasarlo nunca sale todo de golpe: en RAM sale lo menos usado; en disco, primero lo vencido y después lo menos usado. Los topes cuentan por entrada el
cuerpo, las cabeceras y un fijo de 256 bytes, así que miles de entradas vacías tampoco los pasan. En disco el tope es
una cota superior: un cuerpo repetido se guarda una sola vez, aunque cuente en cada entrada que lo usa.

**Viene encendida desde 2026-10-21, con alcance `identity` y, desde 2026-10-22, en modo `auto`**
(se inyecta solo donde Talos ya pone otra ruta o con patchright; ver «Cuándo se inyecta»). Con `resource_cache_mode=
"always"` Talos prefiere inyectar la información aunque cueste milisegundos (con un navegador, visita caliente 73 ms con
la caché nativa frente a 249 ms con la inyectada; ver la tabla). El alcance por defecto es por identidad porque, con varias cuentas en el MISMO sitio, una
caché `shared` le serviría a la cuenta B lo que se guardó para la A (la clave lleva el sitio de nivel superior, que es
el mismo) y el sitio podría sondear con recursos únicos por cuenta si el navegador de B ya tiene uno de A: eso relaciona
las cuentas. `identity` guarda la caché dentro del perfil de cada identidad, como sus cookies. Se apaga o se cambia así:

```python
Config(resource_cache=None)                                    # apagada: Chromium usa su caché propia (más rápida con 1 navegador)
Config(resource_cache_scope="shared")                          # UNA caché general (<storage_dir>/resource_cache; tope global)
Config(resource_cache="D:/talos-cache", resource_cache_max_mb=256)   # carpeta propia, compartida
Config()                                                       # por defecto: <perfil>/TalosResourceCache, tope por identidad
```

**Cuándo se inyecta (`resource_cache_mode`).** `"auto"` (el defecto desde 2026-10-22): solo donde
Talos ya pone otra ruta en el contexto (`block_resources`, la guarda `block_private_networks`), porque con una ruta
puesta Playwright deja a Chromium sin su caché HTTP; sin rutas de Talos queda la caché nativa de Chromium, más rápida
con un navegador (tabla de abajo). `"always"`: en todo contexto con la caché encendida (lo de antes; se pide con
`Config(resource_cache_mode="always")`). XhrTap, WARC,
`capture_request` y las descargas no ponen rutas, así que no cuentan; el `block_resources` que una receta pone por
página (`page.route`, sin bloqueador en el contexto) tampoco: en `auto` ese contexto queda con la caché nativa.
**Con patchright no hay caché nativa:** patchright inyecta los `add_init_script` (Talos pone siempre el de
visibilidad) reescribiendo cada documento por una ruta, así que Chromium deja de usar su caché HTTP (medido con
patchright 1.64.1: tres `fetch` de un recurso con `max-age` llegan tres veces al servidor; con Playwright, una). Por
eso, con patchright, `auto` inyecta siempre, igual que `always` (`tests/test_resourcecache.py`).

**Límite: dos navegaciones seguidas sin nada en medio.** Lo que llega de la red se guarda en el oyente de
`requestfinished`, que le pide el cuerpo a Chromium. Con dos `goto` seguidos y ninguna otra llamada de Playwright entre
ellos, ese oyente corre cuando la página ya empezó a navegar y Chromium soltó el cuerpo («No resource with given
identifier found»): no se guarda y la visita siguiente va a la red. Con cualquier paso en medio (leer un texto, un
`wait_for_timeout(50)`) se guarda. Medido con Chromium real en un servidor local, 6 visitas con una hoja de estilos
cacheable: sin nada en medio depende del momento (en unas corridas 1 pedido, en otras 6 de 6); con un paso, 1 en todas,
con y sin `block_resources` (`tests/test_browser_real.py::test_cache_inyectada_por_defecto_sirve_las_visitas_siguientes`).
Una receta siempre hace algo entre navegaciones.

**Al cerrar el contexto justo después de `load`** (leer el dato y salir del `with`) pasaba algo parecido: el oyente
corría a la vez que `ctx.close()` y el cuerpo ya no se podía pedir (`TargetClosedError`). Medido en Linux con tres
cuentas a la vez y la caché por identidad: en 4 de 10 rondas se perdía una entrada. Ahora el cierre espera, como mucho
1 s (`talos.resourcecache.DRENAR_S`; `0` vuelve a lo de antes), a que terminen de guardarse los recursos que ese
contexto bajó de la red, y solo espera si queda alguno. Con la misma medición: 0 de 10, y la espera más larga fue de
0,39 s (`tests/test_resourcecache_drenar.py`).

**Con `seal_profile`** la caché por identidad no se apaga ni avisa: va dentro de la carpeta en RAM de esa identidad
(`<RAM>/.../datos/TalosResourceCache`, fuera del sellado: se borra al cerrar el contexto, junto con sus entradas de la
RAM del proceso). Sirve dentro de la sesión y no deja nada en claro en el disco (prueba con Chromium real: un
recurso con cuerpo único, la segunda visita sale de la caché y tras `stop()` el cuerpo no está, en bytes, en ningún
archivo bajo `storage_dir`; `tests/test_perfil_sellado_real.py`). Con `browser_model="shared"` el perfil sellado no se
abre, así que esa caché es solo RAM (sin disco). Una caché `shared` explícita o una ruta propia siguen en claro en su
carpeta, como se dijo arriba.

Una ruta propia (texto) siempre es una carpeta compartida, sea cual sea `resource_cache_scope`. Conectado por CDP (`cdp_url`) la caché NO se pone sola (el perfil no es de Talos y no se crea
carpeta de identidad): solo si se pide con una ruta. El tope `profile_cache_max_mb`
mira las carpetas de Chromium (`Default/Cache`, ...) y no cuenta ni borra `TalosResourceCache` (prueba en
`tests/test_cache_perfil.py`).

| Flag | Default | Qué hace |
|---|---|---|
| `resource_cache` | `True` | `True` = carpeta por defecto del alcance; texto o ruta = esa carpeta (siempre compartida); `None` o `False` = apagada (Chromium usa su caché propia). Con `cdp_url` solo con una ruta |
| `resource_cache_scope` | `"identity"` | `"identity"` (por defecto): una por identidad dentro de su perfil, tope por identidad; es privada, así que guarda también `private`; lo de una cuenta no se sirve a otra. `"shared"`: una caché para todos los navegadores y procesos, tope global. Solo guarda lo que una caché compartida puede guardar (RFC 9111 §3): ni `private` ni la respuesta a una petición con `Authorization` o `Cookie` sin `public`, `s-maxage` o `must-revalidate` (un `/me.js` armado con la cookie de una identidad no le llega a otra); con varias cuentas en el mismo sitio relaciona las cuentas, por eso no es el defecto |
| `resource_cache_mode` | `"auto"` | `"auto"` (defecto desde 2026-10-22): se inyecta solo en los contextos donde Talos ya pone otra ruta (`block_resources`, `block_private_networks`) o con patchright; sin ellas, la caché nativa de Chromium. `"always"`: se inyecta en todo contexto con la caché encendida. Un valor distinto da `ValueError` |
| `resource_cache_max_mb` | 64 | Tope del disco (global con `shared`, por identidad con `identity`). Cuenta las entradas; el WAL del índice suma ~1 MiB más por carpeta (checkpoint cada 256 páginas). `0` = sin disco (solo RAM) |
| `resource_cache_ram_mb` | 16 | Tope de la RAM caliente: uno por proceso para todas las cachés y navegadores. `0` = solo disco |

En los dos alcances solo se guarda un GET con 200 y vida explícita (`max-age`, `s-maxage` o `Expires`) o heurística
(10 % de la edad de `Last-Modified`, con tope de un día), menos la edad que ya trae: la mayor entre `Age` y el tiempo
desde su `Date`. Nunca se guarda `no-store`, `no-cache`, `Set-Cookie`, `Vary: *`/`Cookie`/`Authorization`, un rango,
un cuerpo que no mide lo que anuncia `Content-Length`, ni más de 8 MiB por entrada. La clave lleva el sitio de nivel
superior, como la de Chromium. Un cuerpo cuyo sha256 no cuadra no se sirve a ninguna clave y la petición va a la red
(RN-02). Lo vencido se vuelve a pedir entero. Lo servido desde aquí lleva la cabecera `x-talos-cache` con un valor
aleatorio del proceso: el alto por host no lo cuenta como respuesta del servidor, y un servidor que mande esa cabecera
no puede hacerse pasar por la caché. Si otro proceso tiene el índice ocupado, solo se salta esa operación; ante otro
error del disco, ese proceso sigue con la RAM y vuelve a probar el disco a los 60 s.

Medido (`bench/cache_inyectada.py`: servidor local con 40 ms por recurso; página de 12 recursos de 512 KiB, 60 de
2 KiB y 20 sin extensión; mediana de 4 visitas calientes; disco medido con el proceso abierto, WAL del índice
incluido, que se recorta a ~1 MiB por carpeta):

| Variante | Visita caliente | Pedidos al servidor |
|---|---|---|
| Caché propia de Chromium | 73 ms | 2 |
| Con una ruta puesta (`block_resources`) y sin caché: Chromium deja de usar la suya | 725 ms | 93 |
| `resource_cache=True` (RAM) | 249 ms | 21 (los 20 sin extensión y la página) |
| `resource_cache=True`, solo disco (`resource_cache_ram_mb=0`) | 249 ms | 21 |
| `resource_cache=True` con `block_resources` | 386 ms | 21 |
| 4 identidades, `shared` | — | 159 en total; 7,2 MB en disco |
| 4 identidades, `identity` | — | 384 en total; 28,8 MB en disco |

Segunda tanda del 2026-10-21, con la máquina cargada (mismo banco, 5 vueltas; los ms absolutos suben, valen las
razones): visita fría y caliente (ms) · pedidos al servidor en la caliente, y 4 identidades que visitan la página
una vez cada una (pedidos totales · disco de la caché):

| Variante | Fría | Caliente | Pedidos (caliente) | 4 identidades |
|---|---|---|---|---|
| Caché propia de Chromium (`resource_cache=None`) | 816 | 101 | 1 | 376 · — |
| Con ruta y sin caché | 3122 | 816 | 93 | — |
| Inyectada, RAM (`resource_cache=True`) | 912 | 462 | 21 | — |
| Inyectada, solo disco | 838 | 474 | 21 | — |
| Inyectada, `identity` (el defecto) | — | — | — | 377 · 28,8 MB |
| Inyectada, `shared` | — | — | — | 158 · 7,2 MB |

Con `identity`, cada cuenta baja los recursos una vez (4 identidades, 4 visitas frías: igual que sin caché); la
ganancia está en las visitas siguientes de la MISMA cuenta (caliente: 93 pedidos sin caché de ninguna clase frente a
21). Costo del modo `always`: la visita caliente con un navegador pasa de ~100 a ~460 ms con la carga de esa tanda
(en la primera, 73 frente a 249 ms); quien prefiera velocidad la apaga con `resource_cache=None`.

Modos `always` y `auto` frente a la caché apagada (tercera tanda del 2026-10-21, Windows, máquina con otras cargas,
`bench/cache_inyectada.py`, 5 vueltas, el mismo banco; valen las razones). Un navegador: visita fría y caliente (ms) y
pedidos de la caliente. Cuatro identidades (una visita cada una, y luego otra ronda): `goto` sumado de las cuatro (ms)
y pedidos al servidor, en la ronda fría y en la caliente:

| Variante | Fría | Caliente | Pedidos (cal.) | 4 id. fría: ms · pedidos | 4 id. caliente: ms · pedidos |
|---|---|---|---|---|---|
| Apagada (caché nativa) | 1270 | 107 | 1 | 3514 · 376 | 489 · 14 |
| Siempre (modo always) | 954 | 452 | 21 | 3749 · 378 | 5027 · 84 |
| Auto (modo auto) | 2063 (ruido de carga) | 119 | 2 | 3484 · 376 | 597 · 17 |
| Apagada + bloqueo de recursos | 1095 | 871 | 93 | 3785 · 372 | 3959 · 372 |
| Always + bloqueo de recursos | 1023 | 672 | 21 | 4019 · 383 | 5261 · 84 |
| Auto + bloqueo de recursos | 1029 | 663 | 21 | 4064 · 379 | 4284 · 84 |

Lectura: sin rutas de Talos, `auto` se comporta como la caché apagada (107 frente a 119 ms en caliente; 1 frente a 2
pedidos) y `always` cuesta ~4 veces más en caliente (452 ms) a cambio de 21 pedidos en lugar de 1. Con `block_resources`
los dos modos son iguales (la ruta ya dejó sin caché a Chromium) y la inyectada baja los pedidos de 93 a 21 y el tiempo
de 871 a ~670 ms. Con cuatro identidades la ronda fría es igual en todas (cada cuenta baja lo suyo); en la caliente,
`auto` y apagada vuelven a cerca de 0 pedidos por cuenta y `always` hace 21 por cuenta (84) y es ~8 veces más lenta.
La ganancia de `always` no es de velocidad: es que la guarda Talos, sujeta a su tope y a su alcance.

Lectura: para un solo navegador la caché propia de Chromium es más rápida (cada acierto inyectado cuesta una ida y
vuelta al driver, unos 2,5 ms). La inyectada gana con varios navegadores: con `shared`, un cuarto del disco y menos de la
mitad de los pedidos. También gana con una ruta puesta, porque ahí Chromium no cachea nada. Y su tope se cumple:
el de Chromium no se cumple. Límites: solo pasan por la caché las URL con extensión estática (`.js`, `.css`, `.png`,
`.woff2`…). Con la caché encendida Chromium tampoco guarda las demás. Una ruta de página que llama `continue_()` le
esconde sus peticiones; el `WriteGuard` deja seguir las lecturas con `fallback()` y no lo hace. Las peticiones de un service worker no pasan por ella. Con `cdp_default_context`
y una ruta explícita, la caché atiende también las pestañas del dueño mientras Talos usa ese contexto; al salir, Talos quita todo lo que le
puso (rutas, oyentes y su script de visibilidad). Pruebas en `tests/test_resourcecache.py` y
`tests/test_browser_cdp.py`.

### Sigilo: qué hay y sus límites medidos

Estas opciones hacen que un Chromium automatizado se vea como uno normal, para que portales que bloquean la automatización
funcionen con tu propia cuenta o en sitios donde tengas permiso. **Vienen apagadas** (`Config()` no activa ninguna;
`Config.stealth()` las enciende juntas). No sirven para romper protecciones de seguridad ni para saltarse un freno del
servidor: ante un `Retry-After`, Talos espera. Los captchas se resuelven primero con relevo humano; los solvers solo
actúan si tú les pasas un modelo o servicio. Ver «Uso responsable» en el [README](../README.es.md#uso-responsable).
| Flag | Default | Qué hace |
|---|---|---|
| `headless` | `INVISIBLE` | Ventana real fuera de pantalla; el UA no dice `HeadlessChrome`. `NEW` y `OLD` sí lo delatan. `True` vale `NEW` y `False`, `VISIBLE` (como en Playwright; antes de 2026-10-22 `True` abría una ventana visible, y en un contenedor sin pantalla Chromium no arrancaba). Sus flags `--disable-features` se fusionan con los de Playwright (`merge_disable_features`), como en los demás modos |
| `spoof_fingerprint` | False | Identidad por perfil (UA, platform, hardwareConcurrency, deviceMemory, languages, WebGL) inyectada en la página |
| `humanize` · `humanize_seed` | False · None | Ratón por curva Bézier antes de cada clic (la misma trayectoria solo con `humanize_seed`; sin ella cambia en cada corrida). El tecleo con cadencia humana solo en pasos `Step(mode="type")` |
| `proxy` · `require_proxy` | None · False | Egreso por proxy (con `user:pass` también en Chromium), también para la cuenta (`tb.account`: comprobación y latido) y para lo HTTP que nace de sus contextos o préstamos (ver [Descargas](#descargas-con-la-sesión)); un `proxy=` explícito manda. `require_proxy` = **fail-closed** en esas rutas: `EgressError` (o `reason="egress"` en `download`) sin ninguna petición directa, y Talos no baja los pesos del detector de captchas. Fuera de la fachada solo vale por argumento o si la sesión lo trae. La clave del proxy no sale en `repr(Config)` ni en los registros, el `repr`, `stats()` y `pins_path` de `ProxyPool`, que guarda el endpoint como sha256 (pruebas: `tests/test_secretos_no_filtran.py`, `tests/test_proxypool.py`). En `ProxyPool`, una identidad fijada a un endpoint que el pool no tiene (otro proceso con otra lista, o uno que se quitó) falla cerrado en vez de cambiar de IP; `rotate(identidad)` la mueve (a otro endpoint sano aunque el viejo no esté en cooldown; prueba: `tests/test_concurrencia.py`) y `repin_missing=True` la reasigna con un aviso. El mismo freno informado por varios workers mientras el endpoint ya está en cooldown cuenta una vez (prueba: `tests/test_proxypool_concurrencia_idempotencia.py`). Una identidad nueva va al endpoint con menos identidades fijadas, también las de otros procesos con el mismo `pins_path`, así que cuentas distintas no comparten IP mientras haya endpoints; `spread_identities=False` vuelve al primero de la lista (prueba: `tests/test_proxypool_reparto.py`). `pins_path` guarda las identidades en claro (una puede ser un correo); con `hide_identities=True` (opt-in) cada una va con su alias (`h_` + HMAC-SHA256 con la sal `.talos_names` de la carpeta del archivo, sellada con `seal_key` o `TALOS_SEAL_KEY` si hay; en `storage_dir`, la misma sal de `hide_identity`). Un archivo en claro se sigue leyendo y se reescribe al abrirlo, con los mismos endpoints, y dos procesos con el mismo `pins_path` ven los mismos pins (prueba: `tests/test_cuentas_fugas_sesion.py`). Todos los procesos que comparten el archivo deben usar el mismo valor: sin el flag, una identidad oculta no se encuentra y se fija de nuevo |
| `locale` · `timezone` | en-US · UTC | Geo del contexto |

Límites medidos: con `spoof_fingerprint` el UA declarado no coincide con
`sec-ch-ua`/`userAgentData` (versión del motor real), y los Web Workers muestran los valores reales; con Playwright
(sin patchright) un detector público marca automatización por CDP; `INVISIBLE` y `VISIBLE` dieron lo mismo. Con
`spoof_fingerprint`, cambiar `locale`/`timezone` de una identidad ya anclada no regenera su huella.

### Sesión e identidad
| Flag | Default | Qué hace |
|---|---|---|
| `strict_locators` | False | Con varios elementos candidatos tras preferir el exacto y la firma, el paso se aborta (`AmbiguousLocator`) en vez de usar el primero |
| `heal_fingerprint` | True | **Encendido por defecto desde 2026-10-22; `False` = como antes.** Guarda una huella estructural por paso (el runner nunca escribe la receta: la huella queda en `RunResult.updated_recipe` y en el almacén por identidad de `learned_state`; quien la guarde con `Recipe.save`, que es atómico, o `talos run --save`, la lleva a la receta; no entra al hash estructural) y, si fallan el selector cacheado y el semántico, elige por puntaje con umbral y margen (sin ganadora clara se abstiene); busca el elemento en iframes hijos si el paso no declara `frame`; también guarda y usa la huella de los campos de extracción escalares (`Field.fingerprint`, sin el valor) |
| `heal_fingerprint_lists` | True | **Encendida por defecto desde 2026-10-23; `False` = como antes.** La huella por campo cubre también los campos de lista (`many`) y los grupos de filas: guarda la huella del contenedor común de los ítems (tag, clases, ancestros, título que lo antecede), la ruta de tags hasta ellos, la columna y el texto de su encabezado `<th>` (modo de `heal_fingerprint_text`), nunca valores. Si el selector de la lista no da nada, elige el contenedor por la huella (umbral y margen de los campos) y lee los ítems por la ruta y la columna; se abstiene (`None`) con dos contenedores parecidos sin margen, con el encabezado ausente, con la lista vacía de verdad o si un ítem ya lo lee otro campo. No cachea un selector (cada corrida vuelve a puntuar); lo curado queda en `meta['healings']`. Requiere `heal_fingerprint`. Costo medido: ninguno mientras el selector dé filas. Ver «Autorreparación sin modelo» |
| `heal_label_strict` | True | **Encendida por defecto (2026-10-24); `False` = como antes.** Necesita `heal_fingerprint`. La huella de un campo no toma una candidata cuya etiqueta difiere de la guardada en una palabra que las distingue («Fecha de fin» por «Fecha de inicio», que por parecido de cadenas puntúa 0,89): sin otra candidata, el campo queda en `None` (RN-02). Un id cambiado, otro orden de clases, un plural, tildes o una palabra de más en la etiqueta siguen curando (`tests/test_selfheal_huella_no_inventa.py`) |
| `heal_fingerprint_text` | `"plain"` | Qué guarda la huella del texto visible (hasta 40 caracteres de enlaces y botones, p. ej. «Cuenta 4471»): `"plain"` el texto; `"hashed"` solo un conjunto de hashes de palabras comparado por Jaccard (no queda legible en la receta); `"none"` nada. Ver «Autorreparación sin modelo» |
| `learned_state` | `"identity"` | Dónde se guarda lo que aprende una receta (selector, huella, `frame` hallado, paginación, transporte): `"identity"` (defecto) = `<perfil>/.talos_learned/<structural_hash>.json`, por cuenta y sin escribir la receta; `"shared"` = un almacén en `<storage_dir>/.talos_learned/` para todas; `None` = como antes (solo `RunResult.updated_recipe`). Con `cdp_url`, `"identity"` no guarda (el perfil no es de Talos); `"shared"` sí. Ver «Autorreparación sin modelo» |
| `verify_llm_heal` | False | Un selector que propone el LLM al autorrepararse solo se acepta si su tipo es compatible con la acción y concuerda con la firma guardada; si no, se descarta (siguiente candidato o abstención) y el motivo queda en `meta['healings']`; con huella (`heal_fingerprint`) también se descarta si otro elemento encaja claramente mejor con ella; si el `expect` del paso falla tras actuar, lo sanado no se cachea |
| `ground_llm_evidence` | False | El LLM de la extracción devuelve valor + cita; el valor solo entra si la cita está en el texto visible, contiene el valor y trae (ella o su línea) la etiqueta o un término de la descripción |
| `llm_compact_schema` | True | El schema que el cliente LLM de la extracción manda en el prompt es compacto (`{"campo": "descripción (texto o null)"}`): −44 % de tokens de entrada; −3 puntos de exactitud medidos con un 1,5B y sin pérdida con un 4B. `False` = el JSON-schema completo de Pydantic de antes, byte a byte |
| `heal_deep_enum` | False | La lista de elementos para el LLM atraviesa Shadow DOM abierto, funciona con iframes y lista elementos sin id/name/testid |
| `heal_frame` | True | **Encendido por defecto desde 2026-10-23; `False` = como antes.** Cura el `frame` de un paso o campo cuando el propio `<iframe>` cambia de id o clases: guarda una huella del `<iframe>` (ancestros, `name`, `title`, ruta de `src` sin query, posición, encabezado) y, si el selector declarado no aparece, elige entre los iframes del **mismo origen** por la huella (umbral y margen), o el único donde el paso/campo resuelve, o el único que hay; si no, se abstiene (nunca de otro origen). Lo curado va en `Step.frame_healed`/`Field.frame_healed` (almacén `learned_state`, fuera del hash) y se reporta en `meta['healings']` con `source='frame'`. Cuesta una comprobación del iframe por paso o grupo de campos con `frame` (ver «Autorreparación sin modelo»); sin `frame` en la receta, nada. Apagado = idéntico a antes |
| `clean_browser_metrics` | True | Higiene del perfil, **encendida por defecto** desde 2026-10-21: Chrome con ventana (`INVISIBLE`/`VISIBLE`) deja un `BrowserMetrics/*.pma` de 4 MiB por lanzamiento que no borra (medido: 50 lanzamientos = 50 archivos, 206 MB; `NEW` y headless-shell no los crean). Se borran al cerrar el contexto; son métricas internas de Chrome, no datos de la sesión. `False` = no se tocan. Es disco, no se midió que sea RAM (prueba en `tests/test_browsermetrics.py`) |
| `clean_profile_cache` | False | Higiene del perfil: al cerrar el contexto borra `Cache`, `Code Cache` y `GPUCache` de `Default`/`Profile N` (no cookies, storage ni service workers). Medido en WSL2 (40 lanzamientos, recurso cacheable de 4 MiB): sin la bandera el perfil crece a 193 MB y la caché de páginas de la VM sube +155 MB del lanzamiento 10 al 40; con ella el perfil queda en 16,7 MB y la caché sube +0,3 MB. Coste: cada visita vuelve a descargar los recursos (prueba en `tests/test_cache_perfil.py`). Si está encendida, manda sobre `profile_cache_max_mb` |
| `profile_cache_max_mb` | 64 | Tope de esa misma caché de Chromium, **encendido por defecto** desde 2026-10-21: al cerrar el contexto, si `Cache` + `Code Cache` + `GPUCache` + las de Dawn de todos los perfiles pasan del tope, se borran (la sesión no se toca); por debajo se conservan y la siguiente visita sale de la caché. Chromium no trae un tope que sirva: `--disk-cache-size` no acota el total (`NEW` en Windows, 6 MiB nuevos por lanzamiento: con 4 MiB llegó a 31,6 MB en 6 lanzamientos y con 8 MiB a 41,6 MB en 8); en el Chromium completo solo rechaza las entradas de más de 1/8 del tope (las de 512 KiB se guardan con 4 MiB y no con 2 MiB), y headless-shell lo ignora (`bench/cache_tope.py`). Se mira al cerrar: durante la sesión puede pasarse por lo que esa sesión baje. `None` o `0` = sin tope. Para un tope que **conserve** lo más usado, ver «Caché de recursos» (`resource_cache`). Prueba en `tests/test_cache_perfil.py` |
| `persist_session_cookies` | False | Guarda y repone las cookies de sesión del perfil (DPAPI en Windows; sin DPAPI, AES-256-GCM con la clave de sellado, o en claro `0600` sin clave) |
| `site_cookies` | [] | Cookies de TU sitio (`name`, `value` y `url` o `domain`) que Talos manda solo a ese sitio, en el navegador y en las vías HTTP, para que tu WAF o tu backend lo dejen pasar sin captcha ([guía](docker-multicuenta.md#tu-propio-sitio-detrás-de-cloudflare-o-con-captcha)). Siempre de sesión: se ponen al abrir el contexto, se quitan al cerrarlo y no las guardan el perfil, `persist_session_cookies`, `shared`, la cuenta (`SessionHost`) ni `TalosSession.save`. Fuera del `repr`; mal formada es `ValueError` sin el valor. Pruebas: `tests/test_site_cookies.py` (Chromium real, 127.0.0.1 y 127.0.0.2): el sitio la recibe al navegar, en su XHR y al redirigir; el tercero nunca, ni por la redirección, ni por una imagen, ni por un `fetch` con credenciales; al reabrir sin la opción no está (`persistent` y `shared`, con `persist_session_cookies` y renovada con `Max-Age`); la cuenta y `TalosSession.save` no la guardan; un Chrome ajeno por `cdp_url` recupera la suya; `read`, fast-path, JSON embebido y transporte la mandan solo al sitio |
| `human_handoff` · `human_handoff_on_blocked` · `human_handoff_timeout_s` · `human_handoff_host` · `human_handoff_port` · `human_handoff_allowed_hosts` · `on_handoff` | None · False · 600 · 127.0.0.1 · 0 · [] · None | Relevo humano (ver «Relevo humano»): ante un captcha sin resolver (o con `Talos.handoff`), la corrida se pausa y una persona lo resuelve en el navegador de la cuenta. `"remote"` sirve una página en `human_handoff_host:human_handoff_port` (token de un solo uso, solo loopback por defecto, sin ventana, sirve en Docker; `human_handoff_allowed_hosts` acepta además esos `host:puerto` exactos en `Host`, p. ej. el puerto que publica Docker, y el primero va en la URL); `"window"` usa la ventana. Vencer, cancelar o seguir el desafío es `ok=False` (RN-02); `on_handoff(HandoffNotice)` recibe la URL, la identidad, el motivo y el vencimiento. Off = todo igual que antes. Pruebas: `tests/test_handoff.py` (doble de CDP, servidor real): token malo, `Host` y `Origin` ajenos, segundo uso y clave ajena rechazados (403), CSP sin recursos externos, coordenadas desde los metadatos del cuadro, vencimiento y «Listo» sin éxito inventado, token fuera de logs y de `meta`; un `on_handoff` colgado no alarga el plazo; `Host` del puerto publicado con `human_handoff_allowed_hosts` (y el resto 403); recargar con la clave de la pestaña y el token ya gastado; atajos del portapapeles rechazados; lotes en orden y enteros o nada; JSON anidado = 400 sin traza; 410 tras terminar; tope de 32 conexiones y cierre de las abiertas; vídeo y estado no incrustables. `tests/test_handoff_real.py` (Chromium real, portal local): la persona en un Chromium real recarga, pega SU texto (Ctrl+V por CDP pegaría el portapapeles remoto: medido) y clica en orden; el relevo con `browser_model` `persistent`, `driver` y `shared`, con los cuadros y las entradas tratados solo en el hilo que llamó a `handoff`; un relevo resuelto con un paso posterior que no se cumple no es éxito; una persona simulada por HTTP lee el cuadro MJPEG y clica el botón del desafío → `ok=True`, la cookie queda en el perfil y una corrida nueva con ese perfil entra sin relevo (cookie con vencimiento y cookie de sesión con `persist_session_cookies`); el runner con un captcha doble sin resolver pide el relevo y sigue; `tests/test_handoff_fuentes.py`: la ruta `Source` pide el relevo, envía si la persona no envió y no envía dos veces si ya envió, vencido o apagado falla como hoy; `blocked_when` (contrato y gate) lo despeja la persona, o no, o el flag apagado queda idéntico; sin el flag falla como siempre; dos identidades a la vez sin cruce; el login de una cuenta con dos hilos hace un solo inicio y un solo relevo; Chromium ajeno por `cdp_url`; `talos run --handoff`; `AsyncTalos` con el loop libre |
| `read_denoise` | False | `read()`/`to_markdown(denoise=True)`: segunda pasada de trafilatura sin los bloques de comentarios y «relacionados» de dentro de `<main>` (por `class`/`id`, solo en bloques de estructura: lo que está dentro de `pre`/`code`, como los comentarios que marcan Prism o highlight.js, no se toca), adoptada solo si no se pierde contenido (conserva ≥10 % del texto, ≥50 % si el bloque podado es una respuesta suelta tipo `.comment`/`.reply`, y ≥120 caracteres). También poda boilerplate de página: `nav`/`footer`/`aside` (no los de una cita ni los `aside` dentro del artículo), clases enteras de publicidad, cookies, compartir y paginación (`ads`, `sponsored`, `pagination`…), filas de tabla que son solo enlaces («ver más», «anterior | siguiente») cuando la tabla tiene filas de datos, y series de ≥3 respuestas con fecha (`<time>`) y clases opacas que pesan menos del 60 % del texto; si el flujo cae a la página completa, la segunda pasada también la repite sobre el HTML podado (≥30 % si solo se quitó boilerplate). Medido (corpus sintético viejo de 36 páginas y 12 tipos, misma tanda): recall 0,917 → 0,972 (ninguna página empeora; rescata las tablas con comentarios debajo), fuga de ruido 0,153 → 0,021; por tipo, sopa de `div` 0,353 → 0,176 y tabla 0,214 → 0,000. Corpus nuevo, aparte (7 tipos, 21 páginas, sin afinar contra él): fuga 0,367 → 0,010 con recall 1,0 en ambos (sopa con tarjetas, con respuestas con fecha, con publicidad y tabla con paginación a 0; los contraejemplos —hilo en sopa e índice de enlaces donde lo que parece ruido es el contenido— conservan todo). Tiempo: ≈24 ms/página con y sin poda en el corpus viejo (ruidoso: la CPU es compartida). Límites: un foro cuyas respuestas están dentro de un envoltorio `.comments` con un mensaje inicial corto se lee como comentarios y se podan; comentarios en `div` sin clase ni fecha que los distinga (la fuga que queda en la sopa) no se detectan, y una línea suelta como «Mostrando 1 a 8 de 400» sin clase tampoco; `listaprod1` sigue perdiendo recall, también con la poda apagada. Pruebas en `tests/test_readable_denoise.py`, banco `bench/techo_extraccion.py denoise` |
| `http_cache` | None | GET condicional en la vía HTTP (`read`, fast-path, `make_fetcher(http_cache=...)`): una carpeta, o `True` = `<storage_dir>/http_cache`. Guarda el cuerpo con su `ETag`/`Last-Modified` y su sha256; la re-lectura manda `If-None-Match`/`If-Modified-Since` y un 304 reusa el cuerpo (la respuesta, el `ReadResult` y el `RunResult` traen `revalidated=True` y `body_sha256`: es una revalidación, no una captura fresca; sin WARC; con `provenance_ledger` el sello también lleva `revalidated` y `body_sha256`). La clave incluye las cookies que viajan, lo que nombra `Vary`, el cliente HTTP y el proxy de salida sin su contraseña: una cuenta nunca recibe lo de otra, ni la salida por un país lo de otro. No guarda `no-store`, `Vary: *`, `Set-Cookie`, redirecciones ni más de 8 MiB por entrada, y un 200 que ya no se deja guardar borra la entrada vieja; la carpeta tiene tope LRU de 64 MiB; el cuerpo con identidad va sellado como las cookies de sesión. Un 304 sin entrada válida repite el GET sin validadores. Medido (servidor local, cuerpo de 300 KB, 30 re-lecturas): 0 bytes de cuerpo en el cable contra 9,1 MB; el tiempo en loopback es PEOR (razón con/sin 1,5 con httpx y 3,0 con curl_cffi: el costo fijo del disco y del sello pesa más que bajar 300 KB por loopback) y MEJOR con un enlace de 100 Mbit simulado (razón 0,21 con curl_cffi y 0,24 con httpx). Pruebas en `tests/test_http_cache.py` |
| `http_max_body_mb` | 64 | Tope del cuerpo de cada salto, **ya descomprimido**, en la vía HTTP sin navegador (fast-path, JSON embebido, `read`; `make_fetcher(max_body_bytes=...)`), en el transporte directo aprendido (`make_requester` sin `stream`, que usa también la alerta del pool) y en `talos.aio.make_async_fetcher(max_body_bytes=...)`, **encendido por defecto** desde 2026-10-24. Se corta al leer (curl_cffi con un `content_callback`; httpx descomprimiendo por trozos de 64 KiB) y da `BodyTooLargeError`, nunca un cuerpo cortado. Medido con una bomba gzip de 509 KB que se infla a 512 MiB: el pico de memoria del proceso subía +1025 MiB con curl_cffi y +1537 MiB con httpx; con el tope, +66 MiB con los dos. `None` = sin tope (lo de antes). Las descargas (`talos.download`) tienen su propio tope. Pruebas en `tests/test_cuerpo_tope_hostil.py`, `tests/test_cuerpo_tope_requester.py` y `tests/test_hostil.py` |
| `http_strict_decoding` | True | **Encendido por defecto** desde 2026-10-24, en las mismas vías (incluidos el transporte aprendido y `make_async_fetcher`, con `strict_decoding=`): un `Content-Encoding` que el cliente no conoce da `ContentDecodingError` con los dos clientes (curl_cffi ya fallaba; httpx entregaba los bytes crudos como texto). Con httpx, un gzip o deflate truncado o sin su cola también (antes, un 200 con el cuerpo a medias) y un gzip de varios miembros se lee entero (antes, solo el primero). Con curl_cffi también se detecta (tanda h): libcurl ya no descomprime (`HTTP_CONTENT_DECODING=0`; el `Accept-Encoding` del impersonate no cambia, medido en un servidor local) y Talos descomprime gzip, deflate, br (`brotli`/`brotlicffi`) y zstd (`compression.zstd` en 3.14+, si no `zstandard`) por trozos, con el tope sobre lo descomprimido y también en las respuestas en streaming (`iter_body`); un gzip de varios miembros se lee entero. Medido con bombas de 1 GiB (gzip 256 MiB) y un tope de 4 MiB: `BodyTooLargeError` en los tres formatos y los dos clientes, con un pico de memoria de ~tope más lo comprimido. Si falta `brotli` o `zstandard`, o el `brotli` no acota la salida por paso (< 1.2, sin `output_buffer_limit`: una bomba br de 52 bytes daba 64 MiB de un paso), curl_cffi sigue como antes (libcurl descomprime y el truncado no se detecta) y el log avisa una vez; ambos van en el extra `[fast]`, que pide `brotli>=1.2`. Con httpx y un `brotli` < 1.2 instalado aparte (tanda i, i2), Talos no anuncia `br` en `Accept-Encoding` (fija `gzip, deflate` más `zstd` si hay backend; un `Accept-Encoding` propio se respeta) cuando lee con tope, en estricto o en streaming, y si el servidor manda br igual lo lee de a un byte mirando el tope tras cada paso: medido con bombas de 64 y 256 MiB (54 y 211 bytes), un byte da como máximo 16 MiB (el `MLEN` de un meta-bloque), no los 64 MiB de un paso; la salida chica de cada byte se junta en piezas de 64 KiB (r7: de a una pieza por byte, un br de 4 MiB al azar dejaba un pico de 493 MiB) y cuesta ~0,34 s por MB comprimido con brotli 1.1.0 (40 veces lo de un paso); el log avisa una vez, también con varios hilos a la vez (r9; antes podía avisar cada uno). Con httpx, `iter_body` (descargas, `robots.txt`, sitemaps) también lee crudo y descomprime con esta cadena, por trozos (r7): antes httpx inflaba cada trozo de red de una vez con cualquier `brotli`, y una bomba br de 128 MiB en ~120 bytes dejaba un pico de 384 MiB aunque quien leía cortaba en 1 MiB; ahora menos de 24 MiB, y en estricto un gzip truncado da `ContentDecodingError` también ahí. `make_async_fetcher` solo existe con curl_cffi, que ya se cubre arriba. Pruebas en `tests/test_cuerpo_descompresion_curl.py`, `tests/test_revision_brotli_viejo.py`, `tests/test_brotli_viejo.py` y `tests/test_revision_tsc1d_migracion.py`. `identity` y la ausencia de cabecera siguen igual. `x-gzip` se descomprime como `gzip` (RFC 9110 §8.4.1.3); con `False`, como antes: httpx entrega los bytes crudos y curl_cffi los descomprime solo (prueba en `tests/test_cuerpo_tope_hostil.py`). `False` = lo de antes. Pruebas en `tests/test_cuerpo_tope_hostil.py` y `tests/test_cuerpo_tope_requester.py` |
| `render_predictor` | False | Predictor de render por ruta: guarda por (host, patrón de ruta; `/p/123` → `/p/{n}`) cuántas veces seguidas falló el intento HTTP de `read()` y del fast-path del runner. Con 3 fallos seguidos salta el intento HTTP y va directo al navegador; con una fracción de muestreo (0,1) vuelve a probar HTTP para notar que la ruta cambió, y cuenta cada mispredicción. `True` = `<storage_dir>/render_predictor.json`, o una ruta; escritura atómica y segura entre hilos; entre procesos «el último gana». Solo elige la vía: el resultado lo da el navegador como antes (RN-02). Un fallo transitorio del intento HTTP (timeout, error de conexión, 5xx, freno 403/429) NO cuenta, porque no dice nada del render (`record(..., transient=True)`); un shell JS sí. El archivo no guarda los segmentos de la ruta en claro (pueden llevar ids o correos): cada uno va como HMAC-SHA256 truncado con una sal por instalación (`<archivo>.sal`), el host queda en claro y un archivo del formato anterior se descarta al cargar. Guarda como mucho 2000 rutas (`MAX_RUTAS`): pasado el tope sale la menos usada. Medido (servidor local, 10 rutas estáticas + 10 de JS, Chromium real): 7 de 20 intentos HTTP ahorrados (los 3 de historia se pagan); tras pasar la ruta de JS a estática, 1 mispredicción detectada a las 2 y 4 lecturas (muestreo 0,25). El tiempo total bajó (razón 0,75–0,82 en dos tandas) pero con ruido grande, porque el arranque de Chromium domina y la CPU es compartida: lo firme es el ahorro de intentos. Banco en `bench/render_predictor.py`, pruebas en `tests/test_renderpredict.py` |
| `session_cookies_max_age_s` | 43200 | Antigüedad máxima de una cookie de sesión repuesta |
| `seal_key` | None | Clave de sellado sin DPAPI (base64 de 32 bytes, o los 32 bytes): AES-256-GCM, atado a la identidad, para `.talos_session`, `.talos_account` (vía `TalosBrowser.account`) y `http_cache` (`talos/seal.py`; `TalosSession.save` toma `seal_key=`). `None` = `TALOS_SEAL_KEY` o `TALOS_SEAL_KEY_FILE`; sin ninguna, en claro `0600` como antes. En Windows manda DPAPI. Fuera del `repr`. Ver «Lo que cambia en Linux» |
| `seal_profile` | False | Fuera de Windows: el perfil de Chromium queda en disco solo como `<perfil>/.talos_profile`, sellado con la clave de sellado (sin clave, `SealKeyError` antes de lanzar), y en claro solo en RAM (tmpfs) mientras el navegador está abierto (`talos/sealedprofile.py`). Descarta las cachés del navegador y apaga `resource_cache` por identidad. También sella la traza de `trace` (`<label>_trace.zip.sealed`, se abre con `talos.sealedprofile.open_trace`) y el diario de `checkpoint_path`, y `stop()` borra la clave de la memoria. En Windows no cambia nada. Ver «Perfil sellado» en «Lo que cambia en Linux» |
| `seal_profile_dir` | None | Carpeta en RAM del perfil abierto con `seal_profile`. `None` = `/dev/shm` o `$XDG_RUNTIME_DIR`, solo si son tmpfs (si no, error claro). Una carpeta dada que no es tmpfs se usa con el aviso `seal_profile_dir_not_ram` |
| `hide_identity` | False | La carpeta del perfil se llama `h_` + 32 hex de HMAC-SHA256(sal, identidad) en vez de la identidad, y los logs de Talos la nombran con ese alias (`talos/identityalias.py`). La sal va en `<storage_dir>/.talos_names`, sellada si hay clave de sellado (sin ella, en claro `0600` con el aviso `identity_names_salt_plaintext`). Con `TalosBrowser.account`, la carpeta de la cuenta (`.talos_accounts/`) lleva el mismo alias. No mueve perfiles ya creados |
| `identity_wait_s` | 0.0 | Cuánto espera `context()` si el perfil está en uso (0 = `ProfileInUseError` enseguida) |
| `identity_fair_wait` | False | Con `identity_wait_s`, el perfil se reparte por turno FIFO entre hilos y procesos (`ProfileLock.acquire(fair=True)`). Medido con `driver`, 4 procesos × 4 hilos sobre 2 identidades: espera máxima 54,1 → 12,9 s |
| `host_gate` | False | Alto compartido por grupo de hosts ante un freno del servidor (403/429/503, `Retry-After`), con reanudación por una sola petición de prueba; `True`, un `HostGate` o una ruta (entre procesos). Ver [Freno del servidor](#freno-del-servidor-un-alto-compartido-opt-in) |
| `storage_dir` | `.talos/profiles` | Perfiles persistentes por identidad |

### Evidencia y provenance
| Flag | Default | Qué hace |
|---|---|---|
| `evidence_dir` | `.talos/evidence` | Evidencia por consulta (ver arriba) |
| `provenance_ledger` | None | Cadena de evidencia encadenada por hash |
| `provenance_key` | None | Clave privada Ed25519 (PEM) para firmar la evidencia |
| `provenance_tsa_url` | None | TSA RFC 3161 para sellar la cabeza de la cadena (extra `[tsa]`) |
| `provenance_tsa_every` | 0 | Sellar cada N entradas (0 = solo a pedido) |
| `evidence_warc` | False | WARC/1.1 de la petición y la respuesta en la vía HTTP, sellado en la cadena (extra `[warc]`). En la vía del navegador (`read(prefer_http=False)`, recetas) es, salvo con `evidence_warc_raw`, una RECONSTRUCCIÓN desde Playwright (documento principal + redirecciones; no los bytes del cable; marcada `Talos-Capture: browser`; su `Payload-Digest` es el de la red, no el `sha256` del DOM de la evidencia). Con `evidence_warc_xhr=True` (opt-in) entran también los XHR/fetch de la página como registros reconstruidos (`Talos-Resource-Type`), con las mismas censuras y el tapado de `secret_params` en la petición; topes de 50 XHR, 1 MiB por cuerpo y 8 MiB en total (lo que no cabe va sin cuerpo y con `WARC-Talos-Warning`) |
| `otel` | False | Spans OpenTelemetry `run_recipe` → paso → fetch, sin datos sensibles (extra `[otel]`) |
| `evidence_warc_secrets` | False | Conservar en el WARC los valores de cookies, `Authorization` y el `usuario:clave@` de las URL (por defecto censurados; `WARC-Talos-Redacted` dice cuáles) |
| `secret_params` | () | Nombres de parámetros de receta secretos (p. ej. `("password",)`): su valor se tapa en `RunResult.meta` (rastro de lo tecleado, `meta["submitted"]`), `RunResult.error`, el diario (`RunResult.journal` y su checkpoint) y los WARC (navegador y vía HTTP); la caché de decisiones de `Talos.do` no guarda la decisión que lo lleva; en `explore` el modelo ve `{nombre}` en vez del valor (prompt y página) y el valor no queda en el transcript, la nota ni la receta; `data` no se toca. Se tapan también sus formas en URL, JSON y el formulario de una página windows-1252 (`%F1`); un valor de menos de 4 caracteres no se tapa. Sin él, `meta["submitted"]` lleva lo tecleado, contraseñas incluidas |
| `trace` | False | Trace de Playwright (`.zip`) en el runner y en `Talos.run` (`meta["trace"]`). **El zip guarda en claro las cookies, las cabeceras y lo tecleado (contraseñas incluidas)**: `secret_params` no lo alcanza (medido en `tests/test_secretos.py`). Solo para depurar, nunca con cuentas reales en un disco compartido. Con `seal_profile` (fuera de Windows) se graba en la RAM y queda solo sellada (`.zip.sealed`; `talos.sealedprofile.open_trace` la abre) |

### Autoría de recetas
| Flag | Default | Qué hace |
|---|---|---|
| `corpus_dir` | None | `explore` recupera recetas parecidas como few-shot y engorda el corpus tras cada éxito (CLI: `--corpus`) |
| `explore_observation` | "indexed" | Encendido por defecto desde 2026-10-23. Cómo ve la página el agente de `explore` cuando la llamada no pasa `observation` (también `Talos.do(learn=True)` y `talos explore` sin `--observation`): `"indexed"` = controles y campos por número, con su ubicación en el DOM, también en iframes y Shadow DOM; `"classic"` = la observación de antes (solo los controles de un `<form>`). Ver «Compilar una vez, repetir sin LLM» |

### Escritura y durabilidad
El runner trae **at-most-once durable** para recetas de escritura (`SubmitLedger`, obligatorio con `submit`), gate
pre-submit (formulario incompleto, señales de error en la página o que no se pueden leer, o un `blocked_when` que no se evalúa →
cuarentena, 0 envíos) y reintento por paso (`on_fail='retry'`, no medido; `retry:N` hasta 10 intentos y `repeat.max`
hasta 1000 vueltas: más se rechaza al llegar al paso, `tests/test_runner_receta_ajena.py`). En lectura, un
`blocked_when` que no se pudo evaluar también deja `ok=False` («no se sabe si el portal bloqueó»). Con
captcha en la receta también vale: el único clic al submit es el del ledger (medido: un reintento con el mismo
ledger queda AMBIGUO y el portal recibe **1** envío). Se prueba sin radicar con `WriteGuard`/`MockPortal`
(`talos.testing`). La clave del ledger es la receta más la consulta; si los params distinguen un envío de otro
(p. ej. el periodo), declárala con `Recipe(submit_gate={"idempotency_key": "{cedula}:{periodo}"})`, y con
`"hash_key": True` la cédula no queda en claro en el ledger. Con ledger, sin plantilla ni consulta y con params,
la corrida va a cuarentena sin enviar (la clave sería la misma para todos), y una plantilla con un placeholder
sin resolver también (`tests/test_runner_idempotencia.py`, `tests/test_cobertura_runner3.py`). Para tus flujos propios:

```python
from talos.durable import IdempotencyLedger, with_retry, run_with_compensation
led = IdempotencyLedger("idem.jsonl")             # at-most-once; un archivo que existe y no se lee lanza OSError
if not led.seen(clave): hacer_algo(); led.mark(clave)
valor = with_retry(lambda: get(url), attempts=3, backoff_ms=100)   # reintento exponencial (solo lecturas)
run_with_compensation([(crear, borrar), (subir, bajar)])           # saga: revierte en orden inverso al fallar
```

### Navegador
| Flag | Default | Qué hace |
|---|---|---|
| `viewport` | (1920, 1080) | Tamaño de la ventana |
| `nav_timeout_ms` | 30000 | Plazo de navegación |
| `wait_frame_navigation` | True | Un `click` o `press` DENTRO de un iframe que lo hace navegar espera a que cargue el documento nuevo del iframe antes del paso siguiente y de la extracción (`click()` de Playwright no espera la navegación de un iframe). Si el iframe no pide navegar en 0,25 s, sigue. `False` = como antes (ver «Clic que cambia de página») |
| `wait_click_xhr` | True | Un `click` o `press` que dispara XHR/fetch (una SPA) espera a que esas respuestas terminen y a 0,15 s sin peticiones nuevas antes del paso siguiente y de la extracción, con tope de 10 s (`click()` de Playwright no las espera). Sin petición, solo una gracia de 0,5 s (un debounce de 300 ms antes del fetch cabe); si el paso navegó, no espera. `False` = como antes (ver «Clic que cambia de página») |
| `min_delay_ms` · `max_delay_ms` | 400 · 1500 | Pausa cortés entre acciones (anti-ráfaga) |
| `extra_args` | [] | Argumentos extra de línea de comandos para Chromium |
| `strict_config` | False | Un valor sin sentido (`min_delay_ms=-1`, `min_delay_ms` > `max_delay_ms`, `proxy=5`, `headless="nuevo"`, `block_resources="image"`, un booleano escrito como texto…) construye la `Config` y avisa con `talos.config.ConfigWarning` (nombra el campo y lo que esperaba); con `True` es un `ValueError` que los lista todos. Lo que ya daba `ValueError` no cambia. Un campo mal escrito (`Config(headles=True)`) sigue siendo `TypeError`, ahora con «¿Quiso decir `headless`?» |
| `merge_disable_features` | True | Un solo `--disable-features=` (y `--enable-features=` si hay) con la unión de la lista de Playwright, la de Talos y las de `extra_args`. Chromium toma la última aparición del switch: antes la de Talos (`CalculateNativeWinOcclusion`) anulaba las ~16 funciones que apaga Playwright (medido en `INVISIBLE`, modelos `persistent` y `driver`: `ThirdPartyStoragePartitioning` volvía a estar encendida en un iframe de otro sitio; prueba en `tests/test_merge_disable_features.py`). La lista se lee del driver instalado (con la copia fija de Playwright 1.61 si no se puede leer; coinciden). `False` = args como antes. Con `cdp_url` no aplica (no se lanza nada). Con patchright (1.64.1) se lee su lista, que difiere de la de Playwright 1.61; la prueba que compara con la copia fija se omite allí |
| `cdp_url` · `cdp_allow_remote` · `cdp_default_context` | None · False · False | Conectar a un Chrome ya abierto (ver abajo) |
| `account_browser_mark` | False | `TalosBrowser.account` (`SessionHost(browser_mark=True)`): la marca de la cuenta va también en el navegador, como una cookie en `talos-cuenta.invalid` (`Secure`, `HttpOnly`, `SameSite=Strict`), y otra conexión CDP al mismo navegador ve ese contexto como ajeno (`ForeignContextError`). Talos la deja fuera de todo lo que lee o guarda de cookies; ver «Contexto de otra cuenta» |
| `private_network_allow` | () | Hosts exentos de `block_private_networks` (nombre exacto; `host:puerto`, `[::1]:8080` para IPv6, exime solo ese puerto) |
| `upload_any_path` | False | `True`: un `upload` acepta cualquier ruta que escriba la receta (absoluta, con `..`, oculta o dentro de `storage_dir`/`evidence_dir`), como antes de la regla. Con `False` solo relativa y fuera de esas carpetas. La ruta que sale de la página (`{item}` de un `foreach` sobre un campo) se rechaza siempre (`tests/test_runner_receta_ajena.py`) |
| `goto_any_scheme` | False | `True`: un `goto` de una receta o del LLM de `explore` navega a cualquier esquema (`file:`, `view-source:`, `chrome:`, `devtools:`, `javascript:`…), como antes. Con `False` solo `http`, `https`, `data:` y `about:blank`: una receta ajena (biblioteca, MCP, la que deja `explore`) o una inyección en la página que lee el agente abrían un archivo local y lo extraían o lo mandaban al modelo (`tests/test_seguridad_esquemas_goto_cdp_url.py`, con Chromium real) |
| `fail_on_http_error` | True | `False`: un `goto` de receta que recibe una página de error (5xx o 401/403/407/429) sigue y extrae de ella, como antes. Con `True` el paso falla (`meta['http_status']`): un selector que casaba con el `<h1>` de la página de error daba `ok=True` con ese texto como dato (`tests/test_pagina_error_no_es_dato_real.py`, Chromium real). Si la receta declara login, `blocked_when`, captcha o hay `human_handoff`, el `goto` sigue (el desafío de un WAF llega con 403 o 503) y la corrida solo es `ok` si el documento final ya no es de error. En `Talos.run` con una fuente propia (`Source`), un documento final de error da `ok=False` y `data=None` (`tests/test_source_http.py`). Un 404/410 no cuenta: puede ser el «no existe» del portal |
| `strict_guards` | True | `False`: una guarda de receta de forma desconocida (`when`, `until` de `repeat`, `expect_before`; p. ej. la errata `visibel:#x`) cuenta como verdadera, como antes. Con `True` el `when` o el `until` fallan el paso («guarda desconocida») en vez de correr un paso que no debía o dar el bucle por cumplido, y un `expect_before` así manda el envío a cuarentena. Además, un `repeat` con `until` que agota `max` sin cumplirlo queda en `meta['repeat'][paso]` (`until_met=False`) y en el log, y un `param_patterns` que no compila cuenta como parámetro malformado y la corrida va a cuarentena sin navegador (con `False`, el patrón se ignora, como antes) (`tests/test_rn02runner.py`) |
| `kv_ambiguous_none` | True | `False`: en el peldaño de pares clave-valor, una etiqueta que se repite con valores distintos (una lista de registros con «Estado» en cada fila) entrega el valor de la primera, como antes. Con `True` da `None` y el campo sigue la escalera (huella, LLM); si nadie lo halla, queda en `None`. La misma etiqueta repetida con el mismo valor se entrega igual (`tests/test_rn02extra.py`) |
| `kv_short_keys_none` | True | `False`: en el peldaño de pares clave-valor, un campo de varias palabras («Estado civil») toma una clave de una sola palabra que está dentro de su etiqueta («Estado: Vigente»), como antes. Con `True` esa clave no cuenta, porque le falta justo la palabra que distingue: el campo da `None` y sigue la escalera. Una clave de varias palabras («Estado civil» dentro de «Estado civil del titular») casa igual (`tests/test_prop_extraccion.py`) |
| `block_private_proxy_dns` | False | Con `block_private_networks` y un proxy de salida, que el PROXY resuelva el nombre (para uno que niega `CONNECT` a una IP; equivale a `TALOS_NETGUARD_PROXY_DNS=1`). El rebinding en el DNS del proxy queda abierto. En `True` gana; en `False` vale el entorno. Llega al navegador (proxy local), a `read`, al fast-path, al transporte y a la sesión HTTP que nace de ese `Talos` (`tests/test_netguard_proxy_dns_config.py`) |
| `embedded_json` | False | Opt-in: si la página trae el dato como JSON dentro del HTML, la corrida lo toma de ahí (ver «Vía HTTP») |
| `ground_llm` | True | RN-02: un valor del peldaño LLM solo se acepta si aparece en el texto visible de la página; `False` acepta lo que diga el modelo |
| `evidence_warc_xhr` | False | Con `evidence_warc` y la vía del navegador, también los XHR/fetch como registros reconstruidos (ver «Evidencia y provenance») |
| `evidence_warc_raw` | False | Con `evidence_warc` y la vía del navegador, el WARC CRUDO: el navegador sale por un proxy MITM local (CA efímera solo para ese Chromium; valida el certificado del servidor) y se graban los bytes HTTP/1.1 que viajaron, `Talos-Capture: raw` (ver «Evidencia y provenance») |

`headless` · `viewport` · `nav_timeout_ms` · `extra_args` · `trace` · `storage_dir`. El canal (p. ej. un Chrome o
Edge instalado) se elige con la variable de entorno `TALOS_BROWSER_CHANNEL`. Si está instalado, se usa patchright
en vez de Playwright; `TALOS_DRIVER=playwright` usa Playwright aunque patchright esté (`TALOS_DRIVER=patchright` lo
exige y otro valor es un `ValueError` al importar Talos). Lo leen igual el navegador, el puente y la lista de
`--disable-features` (`tests/test_driver_eleccion.py`: con `playwright`, un `patchright` que revienta al importarse no
llega a importarse).

**Patchright (opcional; Apache-2.0, probado 1.64.1 con Chromium 149, Windows, venv aparte).** Con él funcionan el
puente `browser_model="driver"` (17 pruebas de `tests/test_puente.py`), el navegador, el perfil y las recetas (164 aprobadas y 5 omitidas con
motivo en los archivos de navegador, puente, caché y banderas; en la primera pasada fallaron 9 pruebas por supuestos
de la prueba y no del código, y quedaron ajustadas). `browser_model="shared"` no se probó con patchright. Diferencias
medidas que hay que conocer:
- `page.evaluate`, `locator.evaluate` y `evaluate_handle` corren en un mundo AISLADO: ven el DOM pero no lo que pone el
  script de la página (`window.X`) ni lo que pone un `add_init_script`. Para el mundo principal, `isolated_context=False`.
  Talos solo lee el DOM con sus propios `evaluate`.
- No llegan eventos `console` (ni con la API sync sola); `framenavigated` sí.
- Los `add_init_script` (el de visibilidad de Talos va siempre) los inyecta con una ruta que reescribe cada documento:
  el contexto trae una ruta propia, Chromium apaga la caché HTTP (un script cacheable se pide en cada visita; `Config.block_resources` ya
  no añade ese costo) y, con ventana (`INVISIBLE`/`VISIBLE`), el documento de un iframe de OTRO sitio nunca llega: la
  página no llega a `load` (una página de 127.0.0.1 con un iframe de 127.0.0.2 agota los 15 s de `goto`; con un iframe
  del mismo origen carga en 0,1 s, y con `Headless.NEW`/`OLD` también). Se avisa una vez en el log
  (`patchright_ventana_iframes`). Usar `NEW`/`OLD`, `wait_until="domcontentloaded"` o `TALOS_DRIVER=playwright` (la
  misma página, con ventana, carga en 0,2 s). Sin arreglo en Talos: es de patchright.

**Conectar a un Chrome ya abierto (opt-in, `Config.cdp_url`).** `Config(cdp_url="http://127.0.0.1:9222")` usa
`connect_over_cdp` en vez de lanzar Chromium; el resto de la API (`context()`, recetas, `read`) no cambia. Por defecto
abre un contexto NUEVO y aislado (no ve las cookies del navegador ajeno y se cierra al terminar);
`cdp_default_context=True` usa el contexto por defecto del navegador (su sesión real) y al terminar solo cierra las
páginas que abrió Talos. Nunca cierra el navegador ni sus páginas, no toma `ProfileLock` ni toca candados (el perfil
no es suyo) y el watchdog de `item_budget_s` no mata nada. No aplican y se listan en el log (`browser_connect_cdp`):
`extra_args`, `headless`, `low_end_device_mode`, `chromium_sandbox`, `TALOS_BROWSER_CHANNEL`, `kill_on_close`/
`memory_limit_mb`, `persist_session_cookies` y `spoof_fingerprint` (el contexto lo gobierna el dueño del navegador);
el perfil por identidad tampoco se usa. Solo se admiten `127.0.0.1`/`localhost`/`::1`; otro host exige
`cdp_allow_remote=True` (CDP da control total del navegador). Medido (`tests/test_browser_cdp.py`, Chromium propio
con puerto libre y perfil temporal): conectar, correr una receta y un `read`, desconectar, el Chromium sigue vivo,
sin páginas de Talos, y al cerrarlo no queda ningún proceso. El puerto CDP no pide credencial: quien alcance ese
loopback (otro proceso del equipo, otro contenedor con la red compartida) controla el navegador y sus sesiones. A ese
Chrome no le llegan `browser_env_scrub` ni el perfil sellado (sus descargas y su perfil son del dueño); con
`seal_profile` solo la traza sale sellada (por lectura). Con varias cuentas, un Chrome por contenedor y sin red
compartida.

### Licencia

TalosBrowser es software libre bajo **Apache-2.0** (`LICENSE`; los avisos de terceros, en `NOTICE`).

## Capacidades — el catálogo

- **Recetas como datos** + `RecipeRunner` determinista + self-heal cacheado + escalera de extracción + checkpoint
  reanudable + trace.
- **Autoría**: `talos record` (a mano), `talos explore` (agente, solo lectura por defecto), `repair` (re-autora y
  verifica), corpus few-shot.
- **Velocidad**: vía HTTP (transporte aprendido y fast-path, con `prefer_http`), throttle adaptativo, bloqueo de
  recursos, concurrencia por hilos, API async (`talos.aio`).
- **Sesión**: perfiles con candado, cookies de sesión persistentes (opt-in), cookies propias de tu sitio que solo van a
  él (`site_cookies`, opt-in), traspaso navegador↔HTTP con ámbito, renovación federada (opt-in), comprobación por
  HTTP, latido, un inicio de sesión por cuenta, login-on-demand.
- **Descargas** con la sesión del navegador, con abstención ante la duda.
- **Captcha de texto**: detector genérico + escalera OCR → visión → humano. reCAPTCHA v2: el checkbox con la clave
  de pruebas pública de Google pasa; la cuadrícula (detector YOLOX + modelo) no se pudo medir aquí. hCaptcha y
  Turnstile se detectan pero no se resuelven.
- **Evidencia y provenance**: hash por consulta en todas las rutas + cadena firmada verificable por un tercero;
  opt-in, sello de tiempo RFC 3161 de la cadena y WARC del intercambio HTTP en el fast-path.
- **Descubrimiento de sitio**: `map_site` (sitemap + índice + enlaces; marca las URL que `robots.txt` prohíbe y, con
  `exclude_disallowed=True`, las omite) + `crawl` (no pide lo prohibido) + change-tracking + drift (con
  `shadow_rate` y modelo). Con `map_site(block_private=True)`, o `crawl` con `Config.block_private_networks`, la
  semilla, `robots.txt`, los sitemaps y los enlaces pasan por la guarda SSRF en cada salto
  (`tests/test_sitemap_ssrf.py`, con curl_cffi y httpx). Cada documento se lee en streaming hasta 50 MB ya
  descomprimido: un sitemap con `Content-Encoding: gzip` de 500 KB que infla 512 MB deja un pico de 3 MB con
  curl_cffi y de ~257 MB con httpx, que descomprime cada trozo de red entero (`tests/test_entrada_hostil.py`).
- **Mapa del sitio**: `talos survey` / `survey()` recorre el sitio con el navegador y deja un manual de estructura sin
  datos (`SiteManual`); `explore(site_manual=..., manual_use="prompt"|"inicio"|"ambos")` lo usa. Medido el 2026-10-22
  con qwen y mimo, k = 3, 9 portales sintéticos: **no mejora de forma demostrada** el llegar ni la calidad de la
  receta (intervalos solapados); el manual en el prompt cuesta cerca de un 58 % más de tokens y elegir el inicio ahorra
  pasos solo en el portal profundo. No se midió `"ambos"` ni sitios reales.
- **Escritura segura**: submit at-most-once (también con captcha), gate pre-submit, `talos.durable`.
- **Transversales**: `proxypool` (sticky por identidad + salud), `robots.txt`, circuit breaker, DLQ y métricas
  (estos tres no se ejercitaron en la auditoría).
- **Datos**: extracción a Pydantic, `page_to_markdown`, `read(url)` → markdown, PDF → texto (OCR opcional, local).
- **Modelo enchufable** con enrutamiento por tarea (un modelo para captcha, otro para extracción).

## CLI

```bash
talos inspect <url>                 # vuelca forms/inputs/botones/captcha de una página
talos draft <url> <nombre>          # redacta el borrador de un Source
talos sources                       # lista las fuentes incluidas (hoy ninguna: Talos es genérico)
talos record <url> <nombre> [--description "..."]   # GRABAR a mano → receta (ALT+clic = dato)
talos describe receta.json [--write]               # el LLM propone description/param_docs (solo imprime sin --write)
talos explore <url> "<objetivo>" [--corpus DIR] [--observation classic]   # EXPLORAR con un agente → receta (exit 1 si no llega)
talos survey <url> [--max-pages N] [--out manual.json] [--describe]   # MAPA del sitio (estructura, sin datos; exit 1 si no recorre ninguna página)
talos login <identidad> [--storage-dir DIR]       # abre el perfil en ventana visible para asociar una cuenta
talos run <receta.json> [--query Q] [--handoff remote|window]   # corre una receta; con --handoff, una persona resuelve los desafíos
talos export-profile <id> <zip> [--storage-dir DIR] [--include-session]
talos import-profile <id> <zip> [--storage-dir DIR] [--overwrite]
talos mcp --recipes-dir DIR [--allow-write] [--tool-per-recipe] [--cdp-url URL]   # servidor MCP por stdio (extra [mcp])
talos provenance-key --out k.pem    # genera el par Ed25519 para FIRMAR evidencia
talos verify-evidence <jsonl> [--pubkey B64] [--expected-count N] [--allow-unsigned] [--tsa-roots PEM|certifi]
```

`verify-evidence` sale con **0** si la cadena está íntegra y autenticada, **1** si falla (alterada, reordenada,
truncada contra el ancla, otra clave) y **2** si está íntegra pero sin autenticar (sin firma o sin `--pubkey`);
`--allow-unsigned` acepta ese caso con 0. Con `--tsa-roots` verifica además los sellos RFC 3161 (extra `[tsa]`) y
dice hasta qué entrada llega la fecha; un sello falso o de otra entrada, una raíz ilegible o la falta del extra dan 1.

## Servidor MCP (extra `[mcp]`)

`talos mcp --recipes-dir recetas/` (o `python -m talos.mcp`) sirve por stdio, con el SDK oficial `mcp` (MIT; sus
dependencias son MIT/BSD/Apache-2.0/PSF, en `NOTICE`; probado con `mcp` 2.3.0), tres herramientas: `read(url)`,
`run_recipe(recipe_path, query, params)` y `list_recipes()` (que devuelve también `description` y `param_docs` de
cada receta que los tenga). Sin el extra el comando sale con 2 y dice cómo
instalarlo. Por defecto es de **solo lectura**: las recetas corren con `allow_mutation=False` (el runner bloquea
fill/click/select/press, así que solo sirven recetas de navegar y extraer) y una receta con un paso `submit` se
rechaza salvo que se arranque con `--allow-write` (entonces corre con mutación y un libro de envíos en el directorio
de estado). `run_recipe` solo abre `*.json` dentro de la carpeta configurada (rechaza `..`, rutas absolutas, UNC o
de unidad antes de tocar el disco —en Windows resolver `//host/recurso` abre una conexión SMB a ese host— y enlaces
que escapen) y nada bajo carpetas ocultas ni en la evidencia o los perfiles del servidor: ahí guarda lo que bajó de la
web (el JSON del transporte, las descargas), que no es una receta del operador; `read` solo acepta http(s). Las rutas
locales las fija la receta: un `upload` cuyo archivo sale de un placeholder o un `download` con `"dir": "{param}"`
(la forma que en la librería puede ser absoluta) se rechazan antes de correr; si no, el cliente elegiría qué archivo
de la máquina se sube o dónde escribe el servidor.

**Una herramienta por receta (`--tool-per-recipe`, opt-in).** Además de las tres, expone una herramienta por receta de la
carpeta, para que el modelo del cliente solo escoja cuál llamar (ver «Biblioteca de recetas y enrutador»): nombre
seguro derivado de la ruta (`recipe_<ruta>`, solo `[a-z0-9_]`, nunca igual a `read`/`run_recipe`/`list_recipes`),
descripción de la receta (`Recipe.description`, más los campos que devuelve y si es solo lectura) y esquema JSON con
`query` opcional y cada parámetro de la receta como texto requerido, con su `param_docs`. Pasa por el mismo
`run_recipe`: las mismas garantías (carpeta acotada, solo lectura, SSRF, salidas acotadas, nunca cookies). No se ofrecen
las recetas de escritura sin `--allow-write`, las que fijan una ruta de archivo con un parámetro, ni las que tienen un
parámetro que no es un identificador ASCII, `query` o `_x`; esas siguen disponibles por `run_recipe`. La lista se
re-sincroniza con la carpeta en cada `tools/list` y en cada llamada: una receta nueva aparece (y una borrada o
modificada se actualiza) sin reiniciar el servidor; probado con el SDK 2.3.0 (`tests/test_mcp_por_receta.py`, cliente
por stdio), no con el 1.x.

**Sin redes internas (SSRF), por defecto.** El servidor arranca con `Config.block_private_networks=True`: `read` de
loopback, red privada, `169.254.169.254`, `[::1]`, `localhost` o `2130706433` devuelve `ok=False` con el motivo, sin
contenido. `run_recipe` corre con la misma guarda. De lo que el operador escribió literalmente en la receta
(`start_url`, los `goto` y la URL del transporte, sin placeholder en el esquema ni en el host) quedan exentas solo
las IP y `localhost`, y solo en el puerto escrito (o el del esquema): `http://127.0.0.1:6379/` en un parámetro de una
receta que lee `http://127.0.0.1:8123/` pasa por la guarda (`tests/test_mcp_ssrf.py`). Un nombre literal no se exime solo, porque su DNS lo controla el dueño del sitio y podría
apuntarlo a una IP interna (rebinding). Un nombre interno se declara con `--allow-host intranet.ejemplo`
(repetible). Si el host sale de `params`/`query` (`https://{host}/`, `https://a.example{sufijo}` o la URL entera
como `{query}`), o si una redirección o un subrecurso van a otra red interna, pasa por la guarda. `--allow-private`
la apaga en las dos herramientas. `max_chars` va de 1 a 200 000 (0 o negativo toma el defecto: en
`Talos.read` 0 es «sin tope»), cada enlace se corta a 2000 caracteres y un `data` de más de 1 MB en JSON da
`ok=False` (la evidencia en disco lo conserva). Las herramientas corren en un único hilo dedicado, no en el pool de
`asyncio.to_thread`. Con el SDK 2.3.0 un `print` o un `os.write(1, …)` dentro de una herramienta no ensucia el canal
del protocolo; con el SDK 1.x no está probado. Los resultados llevan los datos y la ruta y el sha256 de
la evidencia, nunca cookies. `--cdp-url` conecta a un Chrome ya abierto. Medido (`tests/test_mcp_server.py`): un
cliente MCP del SDK por stdio contra el servidor en un subproceso llama a `list_recipes`, a `read` contra un
servidor local y a `run_recipe` con una receta sintética, y las rutas con `..` se rechazan
(`tests/test_mcp_seguridad.py`: sin `--allow-private` el `read` a 127.0.0.1 da `ok=False`, la receta con host
literal 127.0.0.1 extrae el dato y la que toma la URL de `query` termina en `ERR_BLOCKED_BY_CLIENT`).

## Biblioteca de recetas y enrutador

Muchas recetas (una por tarea) en una carpeta y un LLM que solo **escoge cuál correr y con qué parámetros**; la
ejecución es la del runner determinista y no gasta tokens. Dos caminos, los dos opt-in:

- **Sin cliente MCP:** `RecipeLibrary(carpeta)` y `Talos.do(pedido, library=..., model=...)`. UNA llamada al LLM (salida
  JSON estructurada) elige la receta y extrae los parámetros; después corre la receta. El resultado (`DoResult`) lleva
  `ok`, `data`, la receta, los parámetros, `missing` y los tokens de la decisión (`usage`; con `OpenAICompatModel`,
  exactos aunque el mismo modelo atienda varios hilos a la vez: ver «Costo LLM por corrida»).
- **Con un cliente MCP:** `talos mcp --recipes-dir recetas/ --tool-per-recipe` (ver «Servidor MCP»).

```python
from talos import Talos
from talos.library import RecipeLibrary

lib = RecipeLibrary("recetas/", cache=True)          # cache: mismo pedido normalizado y mismos valores = misma decisión, sin LLM
r = Talos().do("precio del producto SKU-1234", library=lib, model=modelo)
print(r.ok, r.recipe, r.params, r.data, r.usage)     # usage: tokens de la decisión
```

**La descripción es lo que el LLM lee para escoger.** `Recipe.description` (qué hace) y `Recipe.param_docs`
(`{parametro: qué es y qué formato}`) son opcionales —un JSON viejo carga igual y no cambia— y no entran al
`structural_hash`. Se escriben a mano en el JSON, con `talos record URL nombre --description "..."`, o las propone el LLM
con `describe_recipe(receta, modelo)` / `talos describe receta.json [--write]` (UNA llamada a partir de la URL, los pasos,
los campos y los parámetros; por defecto solo imprime la propuesta y `--write` la guarda sin pisar lo escrito a mano,
salvo `--overwrite`). Lo que no se puede inferir queda vacío y se dice (`sin_documentar`). Con `learn=True`, la receta que
crea `explore` ya sale con descripción.

**Garantías (RN-02).** El LLM no ejecuta nada: su respuesta se valida. Una receta que no existe, un pedido que no encaja
con claridad o que podría ser de varias recetas, o un parámetro faltante dan `ok=False` con el motivo y qué falta
(`missing`); no se adivina. Solo cuentan los parámetros que la receta declara y se respeta `param_patterns`
(`strict_params=True` además exige que el valor aparezca en el pedido). Una receta de **escritura** (paso `submit`) no
se elige sin `allow_write=True`, y entonces corre con mutación y un libro de envíos en `<carpeta>/.talos/`. Un `upload`
o `download` cuya ruta saldría de un parámetro se rechaza (como en el MCP). `learn=True`: si ninguna encaja y el pedido
trae una URL http(s), `explore` (solo lectura) crea una receta, la describe y la guarda en la biblioteca (nunca una con
`submit` ni sin campos); la guarda de redes internas sigue siendo la `Config` que uses.

**Medido** (`bench/enrutador.py`): 20 recetas parecidas y 101 pedidos en
español e inglés con `qwen3.7-plus` y `mimo-v2.6-pro`, sin razonamiento. En los 60 pedidos resolubles ninguno de los dos
eligió una receta equivocada en ninguna de las 3 condiciones (descripción a mano, generada por el LLM o ninguna): 98,3–100 %
eligen bien (IC 95 % 91–100 %) y 96,7–100 % además con los parámetros exactos; con 60 pedidos las diferencias entre
descripciones caen dentro del IC. Se abstuvieron bien 14 de 14 sin receta, 10 de 10 de escritura y 6 de 6 con un
parámetro faltante; el punto débil son los pedidos ambiguos (11): se abstuvo el 64 % (qwen) y el 45–82 % (mimo, según la
descripción). Costo: 1,0 a 2,5 mil tokens de entrada y 50–80 de salida por decisión (la descripción suma 0,5–1,5 mil),
2–3 s; la caché de decisiones los lleva a 0. No se midió con 200 recetas ni la ejecución de la tarea.

Dos opciones de `RecipeLibrary`, apagadas por defecto (apagadas = la instrucción y el comportamiento de siempre).
`precise_missing=True` pide que, si solo falta un dato, el resultado nombre la receta y el parámetro: nombró receta y dato
en 6 de 6 (qwen) y 5 de 6 (mimo) pedidos con un parámetro faltante, frente a 2 de 6 y 3 de 6, sin perder ninguno de los 60
resolubles (IC amplios: n = 6). `ask_when_ambiguous=True` hace que el LLM liste también las otras recetas plausibles y, si
alguna es válida, el código no elige: `ok=False` con `candidates` (también en `DoResult.candidates`) para preguntar «¿cuál
de estas?». Mejora poco y no se afirma una mejora: 8 y 7 de 11 ambiguos bien abstenidos (frente a 7 y 5), con 0 de 60
resolubles perdidos; una redacción más liberal de la instrucción sí ganaba más ambiguos (10 y 9 de 11) pero perdía 9 de 60
resolubles con qwen. `decisiones.json` se escribe de forma atómica. La caché solo reusa una decisión si cada valor
guardado aparece tal cual en el pedido nuevo («SKU-abc» y «SKU-ABC», «+57…» y «57…» o «Peña» y «Pena» se normalizan
igual y vuelven a preguntar), y no guarda la que lleve un parámetro de `Config.secret_params` (`tests/test_library_cache_decisiones.py`). Detalle en [`DISENO.md`](DISENO.md).

## Notas

- Modo recomendado: `Headless.INVISIBLE`. `NEW` y `OLD` ponen `HeadlessChrome` en el UA.
- Escribe tus fuentes heredando de `Source` (o `talos draft`); confirma los selectores contra el sitio real.
- Si usas `proxy`, fija `locale`/`timezone` acordes a su geo.
- Mide antes de confiar: `bench/benchmark.py` corre contra un servidor local con Chromium real.
