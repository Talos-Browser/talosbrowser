<div align="center">

<img src=".github/assets/logo.svg" alt="TalosBrowser logo" width="112">

# TalosBrowser

**Arma una tarea web una vez y repítela cuantas veces quieras: sin LLM y con prueba de lo que se vio.**

[![Licencia: Apache-2.0](https://img.shields.io/badge/licencia-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#instalación)
[![Versión 0.2.1](https://img.shields.io/badge/versi%C3%B3n-0.2.1-informational.svg)](CHANGELOG.md)
[![Windows | Linux](https://img.shields.io/badge/plataforma-Windows%20%7C%20Linux-lightgrey.svg)](#instalación)

[Qué hace](#qué-hace) · [Instalación](#instalación) · [Inicio rápido](#inicio-rápido) · [Recetas](#recetas-en-30-segundos) · [Uso responsable](#uso-responsable) · [Documentación](#documentación) · [English](README.md)

</div>

<!-- mcp-name: io.github.Talos-Browser/talos-mcp -->

Librería Python (3.10+, Windows y Linux) para **automatizar la web de forma repetible y verificable**: entra con tu propia
cuenta, llena un formulario, lee el resultado y deja la prueba de lo que vio. Usa Chromium estándar a través de Playwright
(o patchright, si está instalado) más una capa de control. No es un Chromium recompilado. Es para quien repite la misma consulta web una y otra vez (portales, formularios, cuentas
propias) y necesita que siga funcionando cuando el sitio cambia, sin pagar un LLM en cada corrida.

La idea central es la **receta**: un JSON con los pasos de una consulta. Se arma una vez, a mano o con un agente con LLM;
después corre sin LLM, se repara sola cuando el sitio cambia y, cuando puede, se salta el navegador y va por HTTP.

## Qué hace

| Para... | Talos tiene | Medido |
|---|---|---|
| Leer una página como Markdown | `Talos().read(url)`: HTTP primero; Chromium solo si la página lo pide | 2,0 s por HTTP en un sitio público; la poda opcional de ruido (`read_denoise`) baja lo que se cuela de 0,153 a 0,021 con el mismo recall |
| Repetir una consulta en un portal web: entrar, llenar, enviar, leer | Recetas JSON con un runtime determinista que corre sin LLM | 11 de 11 casos de integración (servidor local y Chromium real) pasan con curl_cffi y con httpx; el script que los corre no se publica |
| Armar la receta | A mano (`talos record`) o con un agente con LLM (`talos explore`) | `explore`: 27 de 27 recetas buenas con dos modelos baratos en 9 portales sintéticos propios; `record`: 8 de 8 |
| Que la receta aguante cambios del sitio | Autorreparación sin LLM (huella de pasos, campos, listas e iframes), y con LLM si hay uno | Textos o estructura cambiados: 100 %. Ids renombrados: 89 % con la huella sola; con `heal_frame`, 60 de 60 en los casos de iframe. Las tres cosas a la vez: 0 %, porque se abstiene en vez de adivinar |
| Varias cuentas propias | Un perfil persistente con candado por cuenta; un solo inicio de sesión por cuenta aunque lo pidan varios hilos o procesos; latido | 4 hilos, 1 inicio de sesión y 4 de 4 con el dato; varias cuentas en Docker con el perfil sellado ([guía](docs/docker-multicuenta.md)) |
| Llevar la sesión del navegador a HTTP y de vuelta | `TalosSession`, `LiveSession`, cookies con su ámbito, renovación federada | 4 de los 11 casos de integración de arriba (el mismo script, no publicado) |
| Ir más rápido y gastar menos | Vía HTTP aprendida (sin navegador), JSON embebido, caché, modelos de navegador que comparten procesos | Fast-path 7-14x más rápido contra un servidor local con 100 ms de latencia; 8 cuentas a la vez en 679 MB con `browser_model="shared"`, frente a 1635 MB |
| Que una persona tome el control | Relevo humano: la persona usa el navegador de la cuenta desde una página local, también en Docker | Pruebas con Chromium real y un portal local |
| Probar lo que se vio | sha256 de cada consulta, cadena firmada, sello de tiempo RFC 3161 y WARC | `talos verify-evidence` detecta una entrada borrada o cambiada |
| Dárselo a un agente (Claude, etc.) | Servidor MCP por stdio, de solo lectura por defecto (`--allow-write` habilita recetas de escritura) y con guarda contra SSRF por defecto | Un cliente MCP real contra el servidor |

Las cifras salen de los scripts de [`bench/`](bench/README.md) y de corridas cuyas transcripciones crudas con modelos no se
publican; el repositorio conserva los resultados agregados. Los tiempos se midieron en un Ryzen 9 9900X (Zen 5), 96 GB,
Windows, con otras cargas en la máquina: son indicativos.

**Lo que no hace, o no está medido:**

- No escribe un scraper solo en cualquier sitio. El agente `explore` va bien en portales con formularios (los 9
  sintéticos) y mal en sitios reales públicos: dos modelos resolvieron 2 y 7 de 30 tareas de WebVoyager (una cifra por modelo).
- No inventa. Un dato que no encuentra es `None`, un captcha sin resolver nunca cuenta como éxito, y la autorreparación
  se abstiene si no hay un ganador claro. Sin LLM no sobrevive a un rediseño total (ids, clases y textos cambiados a la
  vez).
- No se midió: macOS; la cuadrícula de imágenes de reCAPTCHA; el OCR real; el `login` interactivo; llevar un perfil a
  otra máquina.
- Límite de seguridad conocido: con `seal_profile` (solo fuera de Windows; en Windows DPAPI ya protege las cookies) el perfil está cifrado en el disco, pero en claro en la RAM mientras
  el navegador corre.

Casi todo es opt-in, y apagado se comporta como antes de que la opción existiera. Todas las opciones están en
[`docs/opciones.md`](docs/opciones.md).

## Instalación

```bash
pip install "talosbrowser[fast,read]"
playwright install chromium        # una vez; solo hace falta para las rutas con navegador (recetas, páginas armadas por JS)
```

En Linux (un servidor, un contenedor, `python:slim`) corre, como root o con `sudo`:

```bash
apt-get update && apt-get install -y libatomic1     # el driver de Playwright (Node) lo necesita; las imágenes slim no lo traen
playwright install --with-deps chromium             # Chromium más las bibliotecas del sistema que necesita
```

Sin `libatomic1`, hasta `playwright install` muere con `libatomic.so.1: cannot open shared object file` (medido en
`python:3.12-slim`: `--with-deps` solo no lo arregla, porque el driver no arranca para instalar nada). En Linux sin `DISPLAY` ni `WAYLAND_DISPLAY`, `Config()` lanza Chromium
sin ventana (`Headless.NEW`) por su cuenta; donde hay pantalla conserva la ventana fuera de pantalla.

La primera descarga de `playwright install chromium` pesa unos 743 MB (alrededor de 1 minuto); después queda en caché.

Extras: `[fast]` (cliente HTTP con TLS tipo Chrome, fast-path), `[read]` (página a Markdown), `[vision]` (cualquier modelo
compatible con OpenAI), `[anthropic]`, `[ocr]`, `[detector]`, `[service]`, `[pdf]`, `[batch]`; `[all]` instala todos esos (en Python 3.15 `[detector]` omite `onnxruntime`, que aún no tiene rueda allí, así que el
detector de objetos del captcha queda apagado); aparte: `[mcp]`, `[tsa]`, `[warc]`,
`[otel]`, `[docs]` (referencia de la API) y `[dev]` (pruebas). Sin `[fast,read]`, `read()` no tiene con qué convertir el HTML: devuelve
`ok=False` con un error que nombra el `pip install "talosbrowser[read,fast]"` exacto (y `meta["hint"]`). Con `pip install talosbrowser` a secas no basta para `read()`: usa la línea de arriba. En Windows, crea el venv en una ruta corta (p. ej. `C:\envs\talos`) si
`pip` falla por una ruta larga de Playwright.

**OCR para PDF escaneados.** Talos acepta cualquier OCR por el parámetro `ocr=`. Para usar [LegereOCR](https://github.com/legere-ocr-full/legereocr)
(del mismo autor, Apache-2.0), instálalo con `pip install legereocr`, y después `Talos(ocr=LegereOcr())` (`from talos import LegereOcr`).
`talos.ocr_legere.default_ocr()` devuelve `None` si no está instalado.

## Inicio rápido

```python
from talos import Talos

r = Talos().read("https://quotes.toscrape.com/")    # HTTP primero; Chromium solo si la página lo exige
print(r.ok, r.meta["path"], r.markdown[:80])         # True http ...
```

## Úsalo desde un cliente MCP

Para darle a un agente (Claude Desktop, Claude Code, Cursor) las herramientas `read`, `run_recipe` y `list_recipes`, instala `pip install "talosbrowser[mcp,fast,read]"` y pega esto en la configuración MCP del cliente (Claude Desktop: `claude_desktop_config.json`; Cursor: `.cursor/mcp.json`; Claude Code: `.mcp.json` o `claude mcp add`):

```json
{
  "mcpServers": {
    "talos": {
      "command": "talos",
      "args": ["mcp", "--recipes-dir", "/ruta/absoluta/a/recetas"]
    }
  }
}
```

`--recipes-dir` conviene siempre, con ruta absoluta: el cliente arranca el servidor desde su propio directorio de trabajo, y `run_recipe` solo ejecuta recetas dentro de esa carpeta (puede estar vacía; `read` funciona igual). Por defecto es de solo lectura; agrega `--allow-write` solo para recetas que envían formularios. Si `talos` no está en el `PATH` del cliente, pon la ruta completa de `talos` (o `python -m talos.mcp`) en `command`. Todas las opciones: `talos mcp --help`.

Ficha en Glama: <https://glama.ai/mcp/servers/Talos-Browser/talosbrowser>.

## Recetas en 30 segundos

```python
from talos import Talos, Recipe, RecipeRunner

receta = Recipe("citas", start_url="https://quotes.toscrape.com/")
receta.goto(url="{start_url}")
receta.add_step("extract")
receta.add_field("primera_cita", selector=".quote .text")
receta.add_field("autores", selector=".quote .author", many=True)

res = RecipeRunner(Talos()).run(receta)
print(res.ok, res.data["primera_cita"][:40], len(res.data["autores"]))   # True ... 10
receta.save("citas.json")          # una receta es JSON plano: se versiona
```

Se vuelve a correr desde la línea de comandos, o la arma una persona o un agente:

```bash
talos run citas.json
talos record https://mi-portal.example "consulta" --out receta.json     # haces la consulta a mano una vez
talos explore https://mi-portal.example "buscar el registro de {id}" --param id=1234567   # un agente con LLM emite la receta
```

`explore` necesita un modelo: define `TALOS_MODEL`, `TALOS_BASE_URL` y `TALOS_API_KEY` para cualquier endpoint compatible con
OpenAI, o `TALOS_PROVIDER=anthropic` para Anthropic.

Más recetas (bucles, ventanas nuevas, descargas, login, relevo humano, solo HTTP, asyncio) están en la
[guía de uso](docs/GUIA.md).

## Uso responsable

Talos trae funciones que hacen que un Chromium automatizado se vea como uno normal: `Config.stealth()` (una huella de
navegador coherente por identidad, `spoof_fingerprint`, y movimiento de ratón humano, `humanize`), soporte de proxy y un
cliente HTTP de fast-path (`[fast]`) que envía una huella TLS tipo Chrome. Existen para que portales que bloquean los
navegadores automatizados funcionen en un uso legítimo, con tu propia cuenta o en sitios donde tengas permiso. Vienen
**apagadas** (`Config()` no activa ninguna) y no son para romper protecciones de seguridad.

- Ante un freno del servidor, Talos espera lo que pide (`Retry-After`); no rota IP, proxy ni cuenta para saltárselo.
- Captchas: primero una persona. El relevo humano deja que alguien resuelva el desafío en el navegador de la propia
  cuenta. Los solvers automáticos (OCR de texto, modelo de visión, servicios) son opt-in y para sitios donde tengas
  permiso de usarlos. El checkbox de reCAPTCHA v2 solo se midió con la clave de prueba pública de Google.
- Si el sitio es tuyo, `Config.site_cookies` manda una cookie secreta que tu WAF o tu backend pueden reconocer
  ([guía](docs/docker-multicuenta.md)).
- Respeta los términos de uso de cada sitio, su `robots.txt` y las leyes que te apliquen, incluidas las de protección de
  datos. Eres responsable de lo que automatizas.

## Documentación

- [`docs/GUIA.md`](docs/GUIA.md): guía de uso: API, recetas, sesiones, relevo humano, Docker, CLI y configuración.
- [`docs/DISENO.md`](docs/DISENO.md): cómo está construido.
- [`docs/opciones.md`](docs/opciones.md) y [`docs/configurables.md`](docs/configurables.md): todas las opciones.
- [`docs/docker-multicuenta.md`](docs/docker-multicuenta.md): varias cuentas en Docker.
- [`bench/README.md`](bench/README.md): los bancos de donde salen las cifras.
- [`SECURITY.md`](SECURITY.md): cómo reportar una vulnerabilidad.

## Autor

Creado y mantenido por **Cristian Camilo Robledo Cuellar** · [soft-solutions.org](https://soft-solutions.org) · cristiancamilorobledo@gmail.com

¿Necesitas automatización web hecha para tus propios portales y cuentas? Desarrollo software a la medida y hago consultoría: escríbeme por el sitio web o por correo.

## Licencia

Apache-2.0, ver [`LICENSE`](LICENSE) y [`NOTICE`](NOTICE). © 2026 Cristian Camilo Robledo Cuellar.
