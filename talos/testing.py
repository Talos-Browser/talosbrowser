"""Harness para testear ESCRITURA sin crear registros reales.

Escribir en un portal es IRREVERSIBLE: no se puede "probar en vivo" un submit contra el sitio real sin
radicar de verdad. Este módulo da dos herramientas complementarias para probar recetas de escritura de forma
segura y determinista:

- :class:`WriteGuard` — un "condón de red" **fail-closed** (vía ``page.route``): la receta llena el portal REAL
  renderizado, pero TODA petición de escritura (POST/PUT/PATCH/DELETE) se intercepta. Un stub la responde con una
  confirmación FALSA (el server jamás la recibe) o, si no hay stub, se **aborta** (nunca "pasa por accidente"). Su
  ``ledger`` registra cada intento de escritura = la **verdad objetiva de qué se HABRÍA enviado**, independiente de
  lo que anote la receta. Es la aserción reina: *"el ledger de escrituras está vacío"* prueba que nada salió.

- :class:`MockPortal` — un formulario sintético local (``http.server`` en un puerto efímero) con ESTADO: valida,
  registra los envíos recibidos y renderiza un testigo de "ya radicado". Para tests de CI **sin red** y para medir
  idempotencia de forma objetiva: ``portal.post_count`` = cuántos POST recibió (no lo que diga el diario).

Ninguna de las dos toca el sitio real. Se enchufan al runner por el seam ``RecipeRunner.run(page_hook=...)``.
"""
from __future__ import annotations

import fnmatch
import re
import threading
import time
import weakref
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _safe(fn: Callable[[], Any]) -> None:
    """Ejecuta una acción de ``route`` tragando errores: un handler de ``page.route`` que lanza CUELGA la
    navegación de Playwright (la request queda sin resolver). Fallar-cerrado aquí = no romper la page."""
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


def _glob(pattern: str, url: str) -> bool:
    """Match de URL por glob (``fnmatch``: ``*`` cruza ``/``). Los patrones de stub los escribe el autor del test."""
    return fnmatch.fnmatch(url, pattern)


def _post_data(request: Any) -> Optional[str]:
    """Cuerpo de la petición (best-effort). Multipart/binario puede venir None — no rompe el ledger."""
    try:
        return request.post_data
    except Exception:  # noqa: BLE001
        return None


@dataclass
class Stub:
    """Respuesta FALSA para una petición de escritura interceptada (el server real jamás la recibe).

    ``url`` es un glob (``**/enviar*``). ``require_state``/``set_state`` = máquina de estados estilo WireMock
    para simular un portal con memoria (virgen → radicado): el stub matchea solo si el estado actual ==
    ``require_state`` (o es None), y al matchear transiciona a ``set_state``. ``delay_ms`` grande + ausencia de
    ``expect_after`` en la receta = simula el timeout ambiguo."""

    method: str = "POST"
    url: str = "**"
    status: int = 200
    body: str = ""
    content_type: str = "text/html; charset=utf-8"
    headers: Optional[dict] = None
    require_state: Optional[str] = None
    set_state: Optional[str] = None
    delay_ms: int = 0


class WriteGuard:
    """Guardarraíl de red fail-closed para correr una receta de escritura sin que nada salga al server.

    Uso::

        guard = WriteGuard(stubs=[Stub(url="**/enviar*", body="<div id='radicado'>RAD-1</div>",
                                       set_state="radicado")])
        runner.run(receta, query, params, page_hook=guard.install, block_service_workers=True)
        assert guard.count("POST") == 1          # la receta intentó UN envío
        # ... y ninguno llegó al server real (todos fueron fulfilled/aborted por el guard)

    ``on_unmatched_write``: ``"abort"`` (default, fail-closed) o ``"continue"`` (PELIGROSO: deja pasar al server —
    solo para casos controlados). Toda escritura queda en ``ledger`` pase lo que pase."""

    def __init__(self, *, allow_methods=("GET", "HEAD", "OPTIONS"), stubs: Optional[list[Stub]] = None,
                 on_unmatched_write: str = "abort", initial_state: Optional[str] = None):
        self.allow_methods = {m.upper() for m in allow_methods}
        self.stubs = list(stubs or [])
        self.on_unmatched_write = on_unmatched_write
        self.state = initial_state
        self.ledger: list[dict] = []
        self._seq = 0
        self._lock = threading.Lock()
        self._contextos: list = []                      # contextos con la ruta puesta (referencia, no id)
        self._paginas: list = []                        # pages con la ruta puesta (para ``uninstall``)
        self._pasadas: "weakref.WeakSet" = weakref.WeakSet()   # escrituras que se dejaron seguir (modo continue)

    # --- seam: se pasa como page_hook al runner ---------------------------------------------------
    def install(self, page: Any) -> None:
        """Instala la intercepción sobre la page (``page_hook`` del runner) y sobre su contexto: ``page.route`` no ve
        la petición inicial de una ventana emergente (un ``<form target=_blank method=post>`` salía al servidor real
        sin pasar por el ``ledger``) ni las de otras pestañas del contexto. En la page manda la ruta de la page, como
        antes; en las demás, la del contexto (sus lecturas siguen con ``fallback()``)."""
        page.route("**/*", self._handle)
        self._paginas.append(page)
        try:
            ctx = page.context
            if any(c is ctx for c in self._contextos) or not callable(getattr(ctx, "route", None)):
                return
            ctx.route("**/*", self._handle_contexto)
            self._contextos.append(ctx)
        except Exception:  # noqa: BLE001 — un doble sin contexto: solo la page
            pass

    def uninstall(self) -> None:
        """Quita las rutas que ``install`` puso en las pages y en sus contextos (best-effort: un contexto o una page
        ya cerrados se ignoran). Idempotente; el ``ledger`` y los contadores se conservan. También sirve como
        gestor de contexto: ``with WriteGuard(...) as guard:`` desinstala al salir."""
        paginas, self._paginas = self._paginas, []
        contextos, self._contextos = self._contextos, []
        for page in paginas:
            _safe(lambda: page.unroute("**/*", self._handle))
        for ctx in contextos:
            _safe(lambda: ctx.unroute("**/*", self._handle_contexto))

    def __enter__(self) -> "WriteGuard":
        return self

    def __exit__(self, *exc) -> None:
        self.uninstall()

    def _handle_contexto(self, route: Any) -> None:
        """Ruta del contexto (popups y otras pestañas): las escrituras como en la page; las lecturas siguen con
        ``fallback()``, así las otras rutas del contexto (guarda SSRF, ``block_resources``) siguen aplicando."""
        if route.request in self._pasadas:              # la ruta de la página ya la anotó y la dejó seguir
            _safe(route.fallback)
            return
        self._atender(route, route.fallback)

    def _match_stub(self, method: str, url: str) -> Optional[Stub]:
        for st in self.stubs:
            if st.method.upper() != method:
                continue
            if not _glob(st.url, url):
                continue
            if st.require_state is not None and st.require_state != self.state:
                continue
            return st
        return None

    def _handle(self, route: Any) -> None:      # un solo parámetro: Playwright le pasa (route, request) si hay dos
        """Ruta de la página. Lo que deja seguir va con ``fallback()``: ``continue_()`` lo mandaba directo a la red y
        se lo escondía a las rutas del contexto (la guarda SSRF ``RouteGuard``, la caché de subrecursos,
        ``block_resources``); con la guarda solo en la ruta, la página leía un destino interno. Sin más rutas,
        ``fallback()`` es ``continue_()``."""
        self._atender(route, route.fallback)

    def _atender(self, route: Any, seguir: Callable[[], Any]) -> None:
        req = route.request
        method = (getattr(req, "method", "GET") or "GET").upper()
        url = getattr(req, "url", "")
        if method in self.allow_methods or method not in _WRITE_METHODS:
            _safe(seguir)                                   # lectura/navegación → server real (o MockPortal)
            return
        # ESCRITURA: registrar SIEMPRE (verdad objetiva), luego decidir stub/abort.
        with self._lock:
            self._seq += 1
            entry = {"seq": self._seq, "method": method, "url": url, "post_data": _post_data(req)}
            self.ledger.append(entry)
        st = self._match_stub(method, url)
        if st is not None:
            if st.set_state is not None:
                self.state = st.set_state
            if st.delay_ms:
                time.sleep(st.delay_ms / 1000.0)
            entry["resolution"] = "fulfilled"
            _safe(lambda: route.fulfill(status=st.status, content_type=st.content_type,
                                        headers=st.headers or {}, body=st.body))
            return
        if self.on_unmatched_write == "continue":           # PELIGROSO (opt-in explícito)
            entry["resolution"] = "passed"
            try:                                            # la ruta del contexto no la anota otra vez
                self._pasadas.add(req)
            except TypeError:                               # un doble sin weakref
                pass
            _safe(seguir)
        else:
            entry["resolution"] = "aborted"                 # fail-closed: la escritura NO prevista NO sale
            _safe(route.abort)

    # --- aserciones de test -----------------------------------------------------------------------
    def writes(self, method: Optional[str] = None) -> list[dict]:
        """Intentos de escritura registrados (opcionalmente filtrados por método)."""
        m = method.upper() if method else None
        return [e for e in self.ledger if m is None or e["method"] == m]

    def count(self, method: str = "POST") -> int:
        """Cuántas escrituras del método dado se intentaron (la métrica objetiva de idempotencia)."""
        return len(self.writes(method))

    def escaped(self) -> list[dict]:
        """Escrituras que SALIERON al server (resolution='passed'): debe estar vacío en un run fail-closed."""
        return [e for e in self.ledger if e.get("resolution") == "passed"]


# =====================================================================================================
# MockPortal — formulario sintético local con estado (CI sin red)
# =====================================================================================================

_FORM_TMPL = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Portal de prueba</title></head>
<body>
<h1>Radicación de prueba</h1>
<form id="buscador" action="/buscar" onsubmit="return false">
  <input id="q" name="q" type="text" required placeholder="Buscar en el sitio"><button type="submit">Buscar</button>
</form>
{witness}
{error}
<form id="f" method="POST" action="/enviar">
  <label for="cedula">Cédula</label>
  <input id="cedula" name="cedula" type="text" required pattern="\\d{{6,10}}"
         value="{cedula}"{cedula_invalid}>
  <label for="tipo">Tipo</label>
  <select id="tipo" name="tipo" required>
    <option value=""{tipo_none}>-- seleccione --</option>
    <option value="natural"{tipo_natural}>Persona natural</option>
    <option value="juridica"{tipo_juridica}>Persona jurídica</option>
  </select>
  <input id="acepto" name="acepto" type="checkbox" value="si"{acepto_checked} required>
  <label for="acepto">Acepto los términos</label>
  <label for="pais">País (typeahead, opcional)</label>
  <input id="pais" name="pais" type="text" role="combobox" aria-controls="opciones" aria-expanded="false"
         autocomplete="off">
  <ul id="opciones" role="listbox"></ul>
  <label for="ed">Observaciones (contenteditable, opcional)</label>
  <div id="ed" contenteditable="true" style="border:1px solid #999;min-height:2em"></div>
  <input id="cuerpo" name="cuerpo" type="hidden">
  <label for="fnativa">Fecha nativa (opcional)</label>
  <input id="fnativa" name="fnativa" type="date">
  <label for="ftexto">Fecha texto enmascarado (opcional)</label>
  <input id="ftexto" name="ftexto" type="text" placeholder="dd/mm/aaaa">
  <button id="enviar" type="submit">Enviar</button>
</form>
__COMBOBOX_JS__
</body></html>"""

# Combobox APG COMPLETO (aria-controls/aria-expanded/aria-activedescendant, min_chars=2, teclado ArrowDown/Enter/
# Escape, tipeo PARCIAL mostrando el nombre completo). Fuera del .format (llaves JS).
_COMBOBOX_JS = """<script>
(function(){
  var data=["Colombia","Colombia Britanica","Costa Rica","Chile","Peru"];
  var inp=document.getElementById('pais'), ul=document.getElementById('opciones');
  var items=[], active=-1;
  function close(){ ul.innerHTML=''; items=[]; active=-1; if(inp){ inp.setAttribute('aria-expanded','false');
    inp.removeAttribute('aria-activedescendant'); } }
  function commit(v){ inp.value=v; close(); }
  function setActive(n){
    items.forEach(function(li){ li.classList.remove('active'); li.setAttribute('aria-selected','false'); });
    if(n>=0 && n<items.length){ active=n; items[n].classList.add('active');
      items[n].setAttribute('aria-selected','true'); inp.setAttribute('aria-activedescendant', items[n].id); } }
  function render(){
    var q=inp.value.trim().toLowerCase(); ul.innerHTML=''; items=[]; active=-1;
    if(q.length<2){ inp.setAttribute('aria-expanded','false'); return; }        // min_chars = 2
    data.filter(function(d){return d.toLowerCase().indexOf(q)>=0;}).forEach(function(d,idx){
      var li=document.createElement('li'); li.setAttribute('role','option'); li.id='opt-'+idx; li.textContent=d;
      li.addEventListener('mousedown', function(e){ e.preventDefault(); commit(d); });
      ul.appendChild(li); items.push(li);
    });
    inp.setAttribute('aria-expanded', items.length ? 'true' : 'false');
  }
  if(inp){
    inp.addEventListener('input', render);
    inp.addEventListener('keydown', function(e){
      if(e.key==='ArrowDown'){ e.preventDefault(); if(items.length) setActive((active+1)%items.length); }
      else if(e.key==='ArrowUp'){ e.preventDefault(); if(items.length) setActive((active-1+items.length)%items.length); }
      else if(e.key==='Enter'){ if(active>=0){ e.preventDefault(); commit(items[active].textContent); } }
      else if(e.key==='Escape'){ close(); }
    });
  }
  // Editor con MODELO-espejo (estilo Quill/ProseMirror): el form envia el HIDDEN, no el DOM del div.
  var ed=document.getElementById('ed'), hid=document.getElementById('cuerpo');
  if(ed && hid) ed.addEventListener('input', function(){ hid.value = ed.innerText; });
  // Mascara de fecha en el input de texto: reformatea al blur (17/7/2026 -> 17/07/2026) = ECO_TRANSFORMADO real.
  var ft=document.getElementById('ftexto');
  if(ft) ft.addEventListener('blur', function(){
    var m=ft.value.match(/^(\\d{1,2})\\/(\\d{1,2})\\/(\\d{4})$/);
    if(m){ ft.value=('0'+m[1]).slice(-2)+'/'+('0'+m[2]).slice(-2)+'/'+m[3]; }
  });
})();
</script>"""

# Wrapper con iframe que embebe el formulario (GET /marco) — para probar Step.frame en vivo.
_MARCO_HTML = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Portal con marco</title></head>
<body><h1>Portal con marco (iframe)</h1>
<iframe id="marco" src="/" width="720" height="820" style="border:1px solid #ccc"></iframe>
</body></html>"""

_CONFIRM_TMPL = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Radicado</title></head>
<body>
<h1>Envío exitoso</h1>
<div id="radicado">{radicado}</div>
<p>Cédula radicada: <span id="eco-cedula">{cedula}</span></p>
</body></html>"""


def _sel(cond: bool) -> str:
    return " selected" if cond else ""


def _form_html(*, error: Optional[str] = None, witness_radicado: Optional[str] = None,
               values: Optional[dict] = None) -> str:
    v = values or {}
    ced = str(v.get("cedula", ""))
    err_html = (f'<div class="invalid-feedback" role="alert" aria-live="assertive">{error}</div>'
                if error else "")
    wit_html = (f'<div id="radicado" class="ya-radicado">{witness_radicado}</div>'
                if witness_radicado else "")
    html = _FORM_TMPL.format(
        witness=wit_html, error=err_html, cedula=ced,
        cedula_invalid=' aria-invalid="true" class="is-invalid"' if error else "",
        tipo_none=_sel(v.get("tipo", "") == ""), tipo_natural=_sel(v.get("tipo") == "natural"),
        tipo_juridica=_sel(v.get("tipo") == "juridica"),
        acepto_checked=" checked" if v.get("acepto") else "",
    )
    return html.replace("__COMBOBOX_JS__", _COMBOBOX_JS)


def _confirm_html(radicado: str, values: dict) -> str:
    return _CONFIRM_TMPL.format(radicado=radicado, cedula=str(values.get("cedula", "")))


class MockPortal:
    """Formulario sintético local con ESTADO (``ThreadingHTTPServer`` en puerto efímero).

    - ``GET /``  → el formulario. Si ``?cedula=X`` ya fue radicada Y ``entry_witness=True`` → incluye el testigo
      ``#radicado`` en la propia página de entrada (modela un portal que deja consultar "ya radicado").
    - ``POST /enviar`` → valida (cédula ``\\d{6,10}`` + tipo + acepto). Inválido → re-renderiza con señales de
      error (``role=alert``, ``aria-invalid``, ``.invalid-feedback``). Válido → REGISTRA y devuelve la página de
      confirmación con ``#radicado`` (el testigo de ``expect_after``).

    ``post_count`` = POST VÁLIDOS recibidos = la métrica objetiva de idempotencia. Context manager."""

    def __init__(self, *, entry_witness: bool = True):
        self.entry_witness = entry_witness
        self.received: list[dict] = []
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # --- estado -----------------------------------------------------------------------------------
    @property
    def post_count(self) -> int:
        with self._lock:
            return len(self.received)

    def record(self, data: dict) -> int:
        with self._lock:
            self.received.append(data)
            return len(self.received)

    def has_cedula(self, cedula: str) -> bool:
        if not cedula:
            return False
        with self._lock:
            return any(r.get("cedula") == cedula for r in self.received)

    @property
    def base_url(self) -> str:
        assert self._server is not None, "MockPortal no iniciado (usa 'with MockPortal() as p:')"
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def retarget(self, recipe: Any) -> Any:
        """Reapunta ``recipe.start_url`` (y los GOTO cuyo destino sea un placeholder) al server local."""
        recipe.start_url = self.base_url + "/"
        for s in getattr(recipe, "steps", []):
            if getattr(s, "action", None) == "goto" and not (s.url or "").startswith("http"):
                s.url = self.base_url + "/"
        return recipe

    # --- ciclo de vida ----------------------------------------------------------------------------
    def __enter__(self) -> "MockPortal":
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler())
        self._server.portal = self  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def _make_handler() -> type:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:  # silencio en tests
            return

        def _send(self, status: int, body: str) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            _safe(lambda: self.wfile.write(data))

        def do_GET(self) -> None:  # noqa: N802
            portal: MockPortal = self.server.portal  # type: ignore[attr-defined]
            parsed = urlparse(self.path)
            if parsed.path.startswith("/marco"):          # wrapper con iframe (embebe el form) → prueba Step.frame
                self._send(200, _MARCO_HTML)
                return
            cedula = (parse_qs(parsed.query).get("cedula") or [""])[0]
            witness = f"RAD-{cedula}" if (portal.entry_witness and portal.has_cedula(cedula)) else None
            self._send(200, _form_html(witness_radicado=witness))

        def do_POST(self) -> None:  # noqa: N802
            portal: MockPortal = self.server.portal  # type: ignore[attr-defined]
            length = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
            form = {k: v[0] for k, v in parse_qs(raw).items()}
            valid = bool(re.fullmatch(r"\d{6,10}", form.get("cedula", ""))) and \
                bool(form.get("tipo")) and bool(form.get("acepto"))
            if not valid:
                self._send(200, _form_html(error="Datos inválidos o incompletos", values=form))
                return
            n = portal.record(form)
            self._send(200, _confirm_html(f"RAD-{n:05d}", form))

    return _Handler
