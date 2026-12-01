# Varias cuentas en Docker

Guía práctica para administrar un sitio desde varias cuentas propias, cada una con su perfil persistente (cookies,
historial, caché) en su propio contenedor y su propio volumen. Es el uso previsto de Talos en Linux. Las cifras y
las pruebas que respaldan cada afirmación están en la guía de uso, sección [Docker](GUIA.md#docker); aquí solo van
los pasos y qué hace cada pieza. Los archivos de esta guía son `Dockerfile`, `docker/entrypoint.sh` y, en
`examples/docker/`, `docker-compose.yml`, `cuenta.py` y `seccomp-chromium.json`.

Docker se usa solo con el daemon de Linux (en Windows, el de WSL), nunca contra servicios de otro proyecto.

## Qué obtienes

- **Un volumen por cuenta.** El perfil de `cuenta-a` vive en el volumen `cuenta_a`; `cuenta-b` no lo monta y no ve
  sus cookies, su historial ni su caché.
- **Una clave de sellado por cuenta.** En Linux no hay DPAPI: con la clave, las cookies de sesión, el estado de la
  cuenta y el perfil de Chromium quedan sellados en el volumen (con el contenedor parado, solo hay archivos
  sellados). Quien saque la clave de un contenedor no abre el volumen de otra cuenta.
- **El sandbox de Chromium encendido**, sin `--privileged` ni `SYS_ADMIN`, con un perfil seccomp incluido.

## Pasos

Desde la raíz del repo.

```bash
# 1) La imagen (Python 3.12 + Talos + Chromium + Xvfb + tini). Con [read] si vas a usar Talos.read().
docker build -t talos:local --build-arg TALOS_EXTRAS=fast,read .

# 2) Una clave de 32 bytes por cuenta, FUERA del repo y del volumen.
cd examples/docker
head -c 32 /dev/urandom > talos_seal_key_a && head -c 32 /dev/urandom > talos_seal_key_b
chmod 0400 talos_seal_key_*   # la lee el uid 1000 del contenedor: si `id -u` no da 1000, sudo chown 1000 talos_seal_key_*

# 3) Correr una cuenta (el compose monta su volumen y su clave).
docker compose -f docker-compose.yml run --rm cuenta-a
```

Debe imprimir una línea `cuenta=cuenta-a titulo=... cookies=N`. Una segunda corrida sobre el mismo volumen recupera
las cookies persistentes.

Comprobado el 2026-10-22 con el Docker de WSL (Ubuntu 24.04), siguiendo estos pasos tal cual
(`TALOS_EXTRAS=fast,read`: 2,09 GB y 5 min 47 s de construcción) contra un sitio de prueba dentro de la red del compose,
que pone una cookie duradera y otra de sesión y escribe en el título las que recibe: la primera corrida de `cuenta-a`
no trae ninguna; la segunda, en un contenedor nuevo, trae las dos (la de sesión también, por
`persist_session_cookies`); `cuenta-b` no trae ninguna. Con los contenedores parados, el volumen de `cuenta-a` tiene 3
archivos (el perfil y la sesión sellados y el candado) y ninguno contiene el valor de las cookies. Cada corrida, con
arranque de Xvfb y Chromium con sandbox, tardó 12–13 s. Para agregar una cuenta, copia el servicio `cuenta-a` en `docker-compose.yml`, cambia su
nombre, `TALOS_CUENTA`, el volumen y el secreto, y crea su clave. Si varias cuentas comparten una carpeta montada
desde Windows o macOS (Docker Desktop), `Cuenta` y `cuenta` son ahí la misma carpeta: Talos lo rechaza con
`ValueError` en vez de darles el mismo perfil (`tests/test_account_nombres_confundibles.py`, también sobre drvfs en WSL). Una identidad
que se llama como una carpeta interna de `storage_dir` (`.talos_accounts`, `http_cache`…) o que acaba en punto en
Windows va a una carpeta con hash, nunca a la carpeta interna ni a la de otra cuenta (`tests/test_identidad_reservada.py`).

Comprobado otra vez el 2026-10-26, con un script que sigue la guía y prueba además el uso real;
pasan las 20 comprobaciones. La imagen se construye (2,14 GB; 105 s con las capas de antes en caché) y la guía tal
cual da lo de arriba (3–4 s por corrida). `cuenta-a` y `cuenta-b` a la vez traen cada una solo sus cookies. Con un
contenedor que tiene abierto el perfil de `cuenta-a`, otro sobre el mismo volumen con `identity_wait_s=0` recibe
`ProfileInUseError` enseguida: «otro navegador (hilo o proceso) lo tiene abierto; dueño pid=8». Los dos contenedores
tenían el PID 8, y antes el mensaje decía «otro hilo de este proceso» (docs/GUIA.md, «Contenedores sobre un mismo
volumen»). Un tercero con `identity_fair_wait=True` deja su turno en `profiles/.cuenta-a.cola`, fuera del perfil,
espera 21,5 s y abre el perfil que selló el primero, con la cookie de sesión; la cola queda vacía. `docker stop` con
la sesión abierta cierra en 1,4 s con código 143, guarda la sesión y sella el perfil, y la corrida siguiente la trae.
En reposo, ningún archivo de los dos volúmenes contiene el valor de una cookie y el de `cuenta-b` no tiene nada de
`cuenta-a`: en cada uno quedan el perfil y la sesión sellados y el candado, y fuera del perfil el candado hermano
(`.cuenta-a.cambio`) y, en el de `cuenta-a`, la carpeta vacía de la cola.

Las pruebas, dentro de la imagen (`TALOS_EXTRAS=fast,read,batch,dev`, con el perfil seccomp, `cap_drop:
ALL` y `no-new-privileges`, como el compose): los 108 archivos de perfiles, candados, cuentas, siembra, sellado,
import, export y sesión, más los de Docker, dan 2122 aprobadas y 130 omitidas (lo de Windows y los extras que esa
imagen no lleva), sin fallas. La imagen no lleva `tests/`, `examples/`, `bench/` ni `docker/`: van montados, y sin
ellos fallan las pruebas que leen el perfil seccomp, su generador o el banco de extracción (la del generador pasó en
una segunda corrida de su archivo, ya con `docker/` montado).

## Qué hace cada pieza

| Pieza | Para qué | Dónde |
|---|---|---|
| `seccomp=./seccomp-chromium.json`, `cap_drop: [ALL]`, `no-new-privileges` | Deja a Chromium crear su sandbox sin privilegios | `docker-compose.yml` |
| `chromium_sandbox=True` | Quita el `--no-sandbox` que Playwright pone por defecto; sin el perfil seccomp Chromium no arranca | `Config` en `cuenta.py` |
| `seal_profile=True` + `TALOS_SEAL_KEY_FILE` | Perfil sellado en el volumen; en claro solo en `/dev/shm` mientras corre | `Config` y `environment:` |
| `shm_size: 512m` y `tmpfs: /tmp` | `/dev/shm` de 64 MB no alcanza para el perfil en claro; `/tmp` en RAM evita escribir temporales en disco | `docker-compose.yml` |
| `persist_session_cookies=True` | Las cookies de sesión sobreviven al reinicio del contenedor | `Config` |
| `timezone=` y `locale=` | La variable `TZ` no llega a Chromium: va por `Config` | `Config` |
| `hide_identity=True` (opcional) | La carpeta del perfil se llama `h_<hash>` y los logs de Talos usan ese alias, no el nombre de la cuenta | `Config` |
| `TALOS_DRIVER=playwright` (opcional) | Usa Playwright aunque haya patchright instalado | `environment:` |
| `TALOS_XVFB=0` (opcional) | No levanta Xvfb (con `Headless.NEW` u `OLD` no hace falta) | `environment:` |

La configuración de una cuenta, tal como la usa `cuenta.py` (con `hide_identity` agregado):

```python
from pathlib import Path
from talos import Config, Headless

cfg = Config(
    headless=Headless.INVISIBLE,                 # el entrypoint de la imagen levanta Xvfb
    storage_dir=Path("/data/.talos/profiles"),   # el volumen de ESTA cuenta
    persist_session_cookies=True,
    seal_profile=True,                           # pide TALOS_SEAL_KEY_FILE; sin clave falla antes de lanzar
    chromium_sandbox=True,                       # pide el seccomp-chromium.json del compose
    hide_identity=True,                          # opcional: carpeta y logs con alias
    timezone="America/Bogota",
    locale="es-CO",
)
```

## Adaptarlo a tu sitio

`cuenta.py` abre `TALOS_URL` con `browser.context(cuenta)` y sale. Cámbialo por lo tuyo:

- Una **receta** (`Recipe` + `RecipeRunner`, ver docs/GUIA.md, «Recetas»), o `Talos(config=cfg).read(url)`.
- Un solo inicio de sesión por cuenta aunque la pidan varios hilos: `SessionHost` (docs/GUIA.md, «Una cuenta, un inicio de
  sesión»). Con la clave de sellado, su estado queda sellado en el volumen.
- **Recetas compartidas y de solo lectura.** Monta la carpeta de recetas con `:ro` y la misma receta para todas las
  cuentas: lo que cada cuenta aprende al correrla (selector cacheado, huella estructural, `frame`) se guarda en el
  volumen de **esa** cuenta, en `<perfil>/.talos_learned/<structural_hash>.json` (`Config.learned_state="identity"`, el
  defecto), sellado con la clave de la cuenta si la hay. Así el texto «Juan Pérez ▾» de la huella de la cuenta A no llega
  a B ni a la receta que publiques, y dos contenedores no se pisan. Cuando el sitio cambia, la huella guardada es la que
  halla el elemento sin LLM. Si corriges a mano un selector de la receta compartida, en ese paso gana la receta en todas
  las cuentas (lo aprendido sobre el selector viejo se descarta). `talos run receta.json --save` además reescribe la
  receta (solo si su carpeta es escribible; si no, imprime el resultado igual, avisa en stderr y sale con 1).
- Varias cuentas en **un** contenedor es posible (`browser.context("cuenta-a")`, `browser.context("cuenta-b")`: un
  perfil por identidad), pero comparten el volumen y el proceso. Para que una cuenta no se filtre a otra, un
  contenedor y un volumen por cuenta.

## Resolver un desafío a mano (relevo humano)

Cuando el sitio pide un captcha, un código 2FA o un «¿eres tú?» que Talos no debe resolver, el contenedor (sin ventana)
puede pausarse y dejar que una persona lo resuelva desde su navegador, sin X ni noVNC (docs/GUIA.md, «Relevo humano»). La
página muestra el navegador de ESA cuenta; cada contenedor tiene la suya.

```python
cfg = Config(
    ...,                                         # lo de arriba
    human_handoff="remote",
    human_handoff_host="0.0.0.0",                # dentro del contenedor: escuchar en todas sus interfaces
    human_handoff_port=8765,                     # fijo, para poder publicarlo
    human_handoff_allowed_hosts=["127.0.0.1:9001"],   # el host:puerto que publica Docker (y el de la URL del aviso)
    human_handoff_timeout_s=600,
    on_handoff=lambda n: print(n.reason, n.expires_at, flush=True) or enviar(n.url),   # n.url lleva el token
)
```

```yaml
    ports:
      - "127.0.0.1:9001:8765"        # SOLO en el loopback del host; 9001 = el de human_handoff_allowed_hosts
```

1. El contenedor llama a `on_handoff` con la URL (`http://127.0.0.1:9001/?t=<token>`) y se queda esperando (en el log
   hay una línea sin token). Mándala por un canal de confianza: quien tenga la URL controla la pestaña.
2. En el host, abre esa URL. El token es de un solo uso: abrirlo lo gasta y la página guarda su clave en esa pestaña,
   así que recargar sigue valiendo, pero el mismo enlace en otra pestaña o en otro navegador da 403. Resuelve el
   desafío con el ratón y el teclado (Ctrl+V pega tu texto, p. ej. un código) y, si hace falta, pulsa «Listo».
3. La corrida sigue con la sesión guardada en el volumen de la cuenta; la siguiente corrida entra sin relevo.

El relevo también se pide en la ruta `Source` (captcha sin resolver) y, con `human_handoff_on_blocked=True`, cuando el
`blocked_when` de una receta está visible y una persona puede despejarlo (no lo actives para frenos por ráfaga).

El servidor revisa `Host` contra DNS rebinding: acepta `127.0.0.1`, `localhost` o `[::1]` con el puerto del servidor
(8765, dentro del contenedor) y los `host:puerto` de `human_handoff_allowed_hosts` tal cual (con un host de loopback,
cualquiera de los tres nombres con ese puerto). Sin esa lista, `-p 127.0.0.1:9001:8765` da 403: publique `8765:8765` o
declare `["127.0.0.1:9001"]`. La CLI lo acepta como `--handoff-allow-host 127.0.0.1:9001` (repetible).

**Comprobado dentro de un contenedor** (2026-10-22, otra vez el 2026-10-23 con el cierre ordenado y el
2026-10-26: 28 de 28 en 146 s, el SIGTERM durante el relevo en 1,8 s;
Docker de WSL, Ubuntu 24.04, imagen con `TALOS_EXTRAS=fast`, `Headless.NEW` de la CLI): `python3 docker/e2e_relevo.py`
desde WSL (añade `--sin-construir` para reutilizar la imagen y `--conservar` para no borrar nada; con
`TALOS_DOCKER_E2E=1`, `tests/test_docker_e2e_relevo.py` lo corre). Construye la imagen, corre `talos run receta.json
--handoff remote --handoff-host 0.0.0.0 --handoff-port 8765 --handoff-allow-host 127.0.0.1:<puerto>` con `-p
127.0.0.1:<puerto>:8765` y un volumen propio, contra un sitio local con un captcha de texto que ningún solver resuelve
(`docker/e2e_relevo/`), y desde fuera hace de persona: abre la URL del log, lee `/status`, recibe el cuadro
(1920x1080), clica el campo, teclea la respuesta y Enter. Pasan las 28 comprobaciones: la corrida termina `ok=True`
con el dato y `meta["handoffs"]` con `ok=True` y `how="human"` (2–3 s de espera); `Host` ajeno, token equivocado y
`/status` sin clave dan 403; el mismo enlace en una segunda pestaña da 403; por la IP del contenedor con su `Host`
natural da 403; el sitio (loopback del contenedor) y un puerto no publicado no responden; al terminar el puerto del
relevo se cierra (fuera y dentro); el perfil queda en `/data/.talos/profiles/cuenta_e2e` del volumen y un contenedor
nuevo sobre él entra sin relevo; el proceso corre con uid 1000; y un SIGTERM a `talos run` mientras espera termina con
código 143 sin Chromium vivo y sin dejar el perfil tomado (~1 s antes del cierre ordenado; 4,0 s con él, con la CPU
del servidor saturada por otro trabajo). No hizo falta cambiar código de Talos. No se midió: el flujo con ratón y
teclado reales de una persona (el cliente envía los mismos eventos por HTTP), fuentes de otros idiomas, `docker stop`
con el `sh -c` del script (la señal se manda a `talos run`).

**Apagar el contenedor.** `docker stop` manda SIGTERM al proceso (con `init: true`, tini se lo pasa a Python). Con el
navegador abierto, Talos cierra en orden (`Config.graceful_signals`, encendido por defecto): guarda las cookies de
sesión, sella el perfil, cierra Chromium y sale con código 143. Medido en Linux sin Docker (WSL Ubuntu 24.04, Chromium
real, `seal_profile` y `persist_session_cookies`): 0,7–1,7 s (3 de 3), y la cookie llega a la corrida siguiente. Antes
de esto, SIGTERM mataba en seco: lo cambiado en el perfil desde que se abrió no se sellaba y la cookie de sesión se
perdía. En el contenedor, el e2e de arriba pasa sus 28 comprobaciones con el cierre ordenado. Un programa con su
propio manejador de SIGTERM lo conserva, y entonces el cierre ordenado le toca a él.

Desde **otra máquina**, no publiques el puerto en `0.0.0.0`: usa un túnel SSH hacia el host con el mismo puerto local
que el publicado (`ssh -L 9001:127.0.0.1:9001 usuario@host`, y abre `http://127.0.0.1:9001/?t=...`); otro puerto local
necesita su entrada en `human_handoff_allowed_hosts`. Con `human_handoff_host` distinto de loopback Talos avisa en el
log. Con varios contenedores en el mismo host, un puerto publicado distinto por cuenta; con un grupo de cuentas en un
contenedor, `human_handoff_port=0` (libre) no se puede publicar de antemano y un puerto fijo sirve a un relevo a la vez
(el segundo lanza `OSError` al abrir el puerto: en el runner, ese paso falla y la corrida no es un éxito).

## Tu propio sitio detrás de Cloudflare o con captcha

Talos no resuelve Turnstile, hCaptcha ni los desafíos de Cloudflare. Si el sitio es **tuyo**, lo correcto es que el
sitio deje pasar a Talos: le das un secreto que solo tú conoces y el sitio lo revisa antes del captcha. Talos lo manda
como una cookie (`Config.site_cookies`) y solo a tu sitio.

Es una cookie y no una cabecera porque una cabecera agregada por Talos seguiría viajando si tu sitio redirige a otro
host (medido con Playwright 1.61: la ruta no ve ese salto). La cookie la acota el navegador por dominio y ruta.

**1. Genera el secreto**, fuera del repo y del volumen, como la clave de sellado:

```bash
python -c "import secrets;print(secrets.token_urlsafe(32))" > secretos/paso_cuenta_a
```

**2. Talos lo manda.** En `cuenta.py`, con el archivo montado como secreto y su ruta en una variable del compose:

```python
from pathlib import Path

paso = Path(os.environ["PASO_SITIO_FILE"]).read_text().strip()
cfg = Config(..., site_cookies=[{"name": "talos_paso", "value": paso, "url": "https://mi-sitio.com/"}])
```

Con `url`, la cookie va solo a ese host, no a `www.` ni a otros subdominios. Para incluirlos, usa
`"domain": ".mi-sitio.com"`. El navegador la manda en cada navegación, iframe, imagen y XHR a tu sitio, y nunca a otro
host, aunque tu sitio redirija ahí. Las vías HTTP sin navegador (fast-path, JSON embebido, transporte aprendido y `read`)
hacen lo mismo en cada salto. Se pone al abrir el contexto y se quita al cerrarlo, así que no queda en el perfil del
volumen, ni en el registro de la cuenta (`SessionHost`), ni en lo que guarda `TalosSession.save`.

**3a. Cloudflare: una regla que la reconozca.** En el panel de la zona, en las *custom rules* del WAF (según la versión
del panel, *Security → WAF → Custom rules* o *Security → Security rules*), crea una regla con la acción **Skip** y esta
expresión:

```
(http.host eq "mi-sitio.com" and http.cookie contains "talos_paso=<el secreto>")
```

Marca lo que debe saltar: las *custom rules* que siguen, las *rate limiting rules*, *Super Bot Fight Mode*, las reglas
administradas y, si los usas, *Browser Integrity Check* y *Security Level*. Ponla **primera** en la lista. `http.cookie`
es la cabecera `Cookie` entera como texto: `contains` basta, siempre que el nombre y el valor sean largos y únicos.

Límites que documenta Cloudflare:

- El *Bot Fight Mode* del plan gratuito **no se puede saltar** con una regla: Skip, Bypass y Allow no le hacen nada.
- Ese modo no actúa si antes casa una *IP Access rule*. Si Talos sale siempre por la misma IP, crea una *IP Access
  rule* con la acción *Allow* para la IP de salida de tu servidor.
- El *Super Bot Fight Mode* (Pro, Business y Enterprise) sí admite la regla Skip de arriba.

**3b. Tu backend: no pedir el captcha a quien trae la cookie.** Si el captcha (Turnstile o hCaptcha) lo pone tu
aplicación, revisa la cookie antes de mostrarlo o de validar el token, comparando en tiempo constante:

```python
import hmac
import os

PASO = os.environ["PASO_SITIO"]                      # el mismo secreto, en el servidor del sitio


def es_talos(request) -> bool:
    return hmac.compare_digest(request.cookies.get("talos_paso", ""), PASO)

# en el formulario: si es_talos(request), no se muestra el widget ni se exige el token
```

En un entorno de pruebas puedes dejar el captcha puesto y usar las claves de prueba de cada proveedor, que siempre
pasan:

| Proveedor | Sitekey | Secreto |
|---|---|---|
| Turnstile | `1x00000000000000000000AA` | `1x0000000000000000000000000000000AA` |
| hCaptcha | `10000000-ffff-ffff-ffff-000000000001` | `0x0000000000000000000000000000000000000000` |

Esas claves no protegen de nada: nunca las uses en producción. Un secreto de producción rechaza el token de prueba.

**Cuidado con:**

- Quien tenga el secreto se salta tu protección. Rótalo como una contraseña: cámbialo a la vez en la regla y en el
  archivo montado. No lo pongas en la receta, el código ni los logs. Talos no lo muestra en el `repr` de `Config` ni en
  sus errores.
- Por http (sin TLS) viaja en claro. Talos avisa con `ConfigWarning` fuera de loopback.
- La evidencia WARC con `evidence_warc_secrets=True` y la traza de Playwright (`trace=True`) guardan las cabeceras tal
  como viajaron, incluida esta cookie. Con `evidence_warc_secrets=False` (el defecto), el WARC la censura.
- `map_site` no la manda, porque descubre URLs sin `Config`. `crawl` la manda en cada receta que corre, pero no en su
  descubrimiento (que es `map_site`).
- Si aun así aparece un desafío (otra regla, un cambio en el sitio), resuélvelo con el relevo humano de arriba.

**Comprobado** en `tests/test_site_cookies.py`, con Chromium real y servidores locales: tu sitio en 127.0.0.1 y un
tercero en 127.0.0.2.

- El sitio recibe la cookie al navegar, en su XHR y en el salto que redirige. El tercero nunca la recibe, ni por esa
  redirección ni por la imagen o el `fetch` con credenciales que le pide la página.
- Al reabrir el perfil sin la opción, la cookie no está, con `persistent` y con `shared`, con
  `persist_session_cookies=True` y también si el sitio la renovó con `Max-Age`. Lo que la cuenta lee del contexto
  no la trae, y `TalosSession.save` no la escribe.
- En un Chrome ajeno por `cdp_url`, al soltarlo vuelve la cookie que el dueño ya tenía con esa clave.
- `read`, el fast-path, el JSON embebido y el transporte aprendido la mandan solo al sitio.

No se midió contra Cloudflare real: no hay aquí una zona de pruebas.

## Cuando algo falla

| Síntoma | Causa y qué hacer |
|---|---|
| `Chromium sandboxing failed!` | Falta el perfil seccomp o `cap_drop`/`no-new-privileges` lo cambian. Usa `security_opt: seccomp=./seccomp-chromium.json`. Si tu host restringe los espacios de usuarios (AppArmor en Ubuntu 24.04), pon `chromium_sandbox=False` y asume que la barrera es el contenedor. |
| `SealKeyError` | No hay clave: monta el secreto y fija `TALOS_SEAL_KEY_FILE` (32 bytes o su base64). |
| `SealedProfileError` (sellado con otra clave) | El volumen se creó con otra clave. Usa la de esa cuenta; no se abre en claro. |
| `TargetClosedError` al arrancar, sin pantalla | `Headless.INVISIBLE` necesita Xvfb: no pongas `TALOS_XVFB=0`, o usa `Headless.NEW`. |
| `ProfileInUseError` | Otro proceso (o contenedor) tiene abierto ese perfil: un perfil, un proceso. |
| Permiso denegado en `/data` | Un montaje de carpeta del host necesita `chown 1000`; un volumen con nombre ya lo hereda. |
| Se acaba la memoria | `mem_limit: 1536m` cabe un Chromium; sube el límite si abres varias pestañas. |

## Lo que no se midió

Docker Desktop en Windows (solo el de WSL), macOS y la restricción de AppArmor sobre los espacios de usuarios; ver
docs/GUIA.md, «Docker».
