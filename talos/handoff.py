"""Relevo humano: Talos se pausa, una PERSONA resuelve el desafío en el navegador de ESA cuenta y la corrida sigue.

No resuelve antibots: cuando el sitio pide algo que Talos no debe resolver (un captcha, un código 2FA, un «¿eres
tú?»), la corrida avisa, espera, y una persona lo hace con el ratón y el teclado, como cuando abre el sitio a mano.
Opt-in: ``Config(human_handoff=None)`` (por defecto) = nada de esto corre.

Modos (``Config.human_handoff``):

* ``"window"``: el navegador tiene ventana (``Headless.VISIBLE``); se trae al frente y se espera.
* ``"remote"``: se sirve en ``127.0.0.1`` (o ``Config.human_handoff_host``) una página que muestra la pestaña por CDP
  (``Page.startScreencast``) y le devuelve ratón, rueda y teclado (``Input.dispatch*``). Sirve sin ventana y dentro
  de Docker, sin X ni noVNC. Solo biblioteca estándar.

Seguridad (esta página controla un navegador con la sesión iniciada de una cuenta; todo está en este archivo):

* Token aleatorio de 192 bits en la URL, comparación de tiempo constante, **un solo uso**: abrir la página lo gasta y
  entrega una clave de sesión (otros 192 bits) que autoriza el vídeo y las entradas. La clave vive en el
  ``sessionStorage`` de ESA pestaña (por origen, con el puerto: ni otro relevo ni otro servicio de 127.0.0.1 la ven,
  cosa que una cookie no garantiza) y la URL queda sin token: recargar sigue valiendo; otra pestaña con el mismo
  enlace, no.
* Cada relevo tiene su propio servidor (puerto), token y clave: desde una identidad no se ve ni se controla otra.
* ``Host`` debe ser loopback con el puerto del servidor, o uno de ``Config.human_handoff_allowed_hosts`` tal cual
  (contra DNS rebinding); ``Origin`` (obligatorio en los ``POST``) debe ser el mismo origen (contra CSRF); ``POST``
  solo ``application/json``, con tope de tamaño; vídeo y estado solo con ``Sec-Fetch-Site: same-origin`` si viene.
* CSP estricta (sin recursos externos), sin cookies, ``no-store``, ``no-referrer``.
* Solo se aceptan cuatro tipos de entrada (ratón, rueda, tecla, texto) y solo se envían a ESA pestaña. No hay
  navegación, ni ``evaluate``, ni acceso a otras pestañas, ni atajos del portapapeles (por CDP pegarían el
  portapapeles del equipo remoto: el «pegar» de la página manda el texto de la persona).
* Recursos: 32 conexiones a la vez, 3 flujos de vídeo, lotes de 64 entradas y 32 KiB por ``POST``, cola de 512
  (un lote entra entero o es 503).
* El servidor se cierra al terminar, vencer o cancelar, y cierra las conexiones abiertas. El token nunca va a logs
  ni a ``meta``: solo lo recibe ``Config.on_handoff`` (en un hilo aparte) y la línea que imprime la CLI.

Hilos: Playwright síncrono no es seguro entre hilos. Los hilos HTTP solo ENCOLAN entradas y LEEN el último cuadro;
el hilo de Playwright (el que llamó a :func:`run_handoff`) saca de la cola, llama a CDP y procesa los eventos del
screencast mientras espera (``page.wait_for_timeout``).
"""
from __future__ import annotations

import base64
import hmac
import html
import json
import logging
import os
import queue
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("talos.handoff")

MODOS = ("window", "remote")
_LOOPBACK = ("127.0.0.1", "localhost", "[::1]", "::1")
_NOMBRES_LOOPBACK = ("127.0.0.1", "localhost", "[::1]")      # como llegan en la cabecera Host
# «host:puerto» de Config.human_handoff_allowed_hosts: un nombre o IPv4, o una IPv6 entre corchetes; sin comodines.
_HOSTPUERTO_RE = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?):(\d{1,5})")
_MAX_BODY = 32768                    # un lote de entradas (la página manda hasta 64 por POST, en orden)
_MAX_LOTE = 64
_MAX_TEXTO = 2000
_MAX_CONEXIONES = 32                 # conexiones a la vez por relevo (la página usa 2 o 3): más se cierran al aceptar
_GRACIA_S = 0.6                      # tras terminar, la página aún puede leer el estado final antes del cierre
_FINALES = ("listo", "vencido", "cancelado")
# Atajos del portapapeles: por CDP, Ctrl+V pega el portapapeles del equipo REMOTO (con ventana, el del sistema; con
# browser_model="shared", el que comparten las cuentas de ese Chromium). Nunca se reenvían: el «pegar» de la página
# manda el texto del portapapeles de la PERSONA como entrada de texto.
_TECLAS_PORTAPAPELES = ("Paste", "Copy", "Cut")
_BOTONES = {"left": "left", "middle": "middle", "right": "right"}
_BTN_MASK = {"left": 1, "right": 2, "middle": 4}
# windowsVirtualKeyCode de las teclas con nombre (el resto: letra/dígito = su código ASCII en mayúscula).
_VK = {"Enter": 13, "Backspace": 8, "Tab": 9, "Escape": 27, "Delete": 46, "ArrowLeft": 37, "ArrowUp": 38,
       "ArrowRight": 39, "ArrowDown": 40, "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34, "Insert": 45,
       "Shift": 16, "Control": 17, "Alt": 18, "Meta": 91, " ": 32}


@dataclass
class HandoffResult:
    """Resultado de un relevo. ``ok`` solo es True si el desafío quedó resuelto y se comprobó (RN-02)."""
    ok: bool
    reason: str
    waited_s: float
    how: str                     # "human" | "timeout" | "cancelled" | "disabled"
    identity: str = "default"
    mode: Optional[str] = None
    asked: str = ""              # el motivo con que se pidió el relevo (``reason`` es cómo terminó)

    def as_meta(self) -> dict:
        """Lo que va a ``meta['handoffs']``: motivo, espera y resultado. Nunca el token ni la URL."""
        return {"identity": self.identity, "mode": self.mode, "asked": self.asked, "reason": self.reason,
                "ok": self.ok, "how": self.how, "waited_s": self.waited_s}


@dataclass(frozen=True)
class HandoffNotice:
    """Lo que recibe ``Config.on_handoff``. ``url`` lleva el token: no se imprime en ``repr`` ni se registra."""
    identity: str
    reason: str
    expires_at: float            # epoch (time.time()) en que vence
    timeout_s: float
    mode: str
    url: Optional[str] = field(default=None, repr=False)   # None en modo "window"


# ---------------------------------------------------------------------------------------------------------
# Corrida en curso (por hilo): de ahí salen la pestaña, la identidad y el navegador cuando no se pasan
# ---------------------------------------------------------------------------------------------------------
_TL = threading.local()


class en_curso:
    """``with en_curso(browser, identity, page):`` deja a ``Talos.handoff()`` (y al runner) saber qué pestaña,
    identidad y navegador usa ESTE hilo. Es por hilo: otro hilo con otra cuenta no lo ve."""

    def __init__(self, browser: Any, identity: str, page: Any) -> None:
        self._nuevo = (browser, identity, page)

    def __enter__(self) -> "en_curso":
        self._previo = getattr(_TL, "ctx", None)
        _TL.ctx = self._nuevo
        return self

    def __exit__(self, *exc: Any) -> None:
        _TL.ctx = self._previo


def fijar(browser: Any, identity: str, page: Any) -> Any:
    """Fija el contexto de este hilo y devuelve el previo para :func:`restaurar` (uso del runner)."""
    prev = getattr(_TL, "ctx", None)
    _TL.ctx = (browser, identity, page)
    return prev


def restaurar(prev: Any) -> None:
    _TL.ctx = prev


def navegador_actual() -> Any:
    c = getattr(_TL, "ctx", None)
    return c[0] if c else None


def identidad_actual() -> Optional[str]:
    c = getattr(_TL, "ctx", None)
    return c[1] if c else None


def pagina_actual() -> Any:
    c = getattr(_TL, "ctx", None)
    return c[2] if c else None


def guardar_sesion(browser: Any, page: Any) -> int:
    """Tras un relevo resuelto: las cookies de sesión de la cuenta van a su perfil (``persist_session_cookies``).
    Sin navegador conocido o con la opción apagada no hace nada (las cookies con vencimiento ya las guarda Chromium
    en el perfil). Devuelve cuántas guardó."""
    if browser is None:
        return 0
    try:
        return int(browser.save_session(page.context))
    except Exception as exc:  # noqa: BLE001 — apagado, otro hilo o contexto ajeno: no es un fallo del relevo
        log.debug("handoff: no se guardó la sesión (%s)", type(exc).__name__)
        return 0


# ---------------------------------------------------------------------------------------------------------
# Servidor (hilos HTTP: solo encolan y leen; nada de Playwright aquí)
# ---------------------------------------------------------------------------------------------------------
class _Estado:
    """Estado compartido entre los hilos HTTP y el hilo de Playwright de UN relevo."""

    def __init__(self, identity: str, reason: str, timeout_s: float) -> None:
        self.identity = identity
        self.reason = reason
        self.timeout_s = timeout_s
        self.token = secrets.token_urlsafe(24)       # 192 bits, en la URL, un solo uso
        self.clave = secrets.token_urlsafe(24)       # 192 bits, solo vive en la página
        self.token_usado = False
        self.mu = threading.Lock()
        self.cond = threading.Condition()
        self.seq = 0
        self.frame: Optional[bytes] = None
        self.meta: dict = {}
        self.entradas: "queue.Queue[dict]" = queue.Queue(maxsize=512)
        self.listo = threading.Event()
        self.cancelar = threading.Event()
        self.fin = threading.Event()
        self.estado = "esperando"
        self.puerto = 0
        self.hosts: frozenset = frozenset()          # valores de Host aceptados (loopback:puerto + los permitidos)
        self.deadline = 0.0
        self.streams = 0
        self.acks: list = []                         # sessionId de cuadros por confirmar (los saca el hilo de PW)

    def poner_frame(self, jpeg: bytes, meta: dict) -> None:
        with self.cond:
            self.frame, self.meta, self.seq = jpeg, meta, self.seq + 1
            self.cond.notify_all()

    def terminar(self) -> None:
        self.fin.set()
        with self.cond:
            self.cond.notify_all()


def _num01(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return float(v) if 0.0 <= v <= 1.0 else None


def es_atajo_de_portapapeles(key: str, code: str, mods: int) -> bool:
    """Ctrl/Meta+C/V/X, Ctrl/Shift+Insert, Shift+Delete y las teclas Copy/Cut/Paste (modificadores de CDP: Alt=1,
    Ctrl=2, Meta=4, Shift=8). Por CDP harían copiar o pegar con el portapapeles del equipo que corre el navegador."""
    if key in _TECLAS_PORTAPAPELES:
        return True
    if mods & (2 | 4) and (key.lower() in ("c", "v", "x") or code in ("KeyC", "KeyV", "KeyX")):
        return True
    if key == "Insert" and mods & (2 | 8):
        return True
    return key == "Delete" and bool(mods & 8)


def hosts_aceptados(puerto: int, permitidos: Any = ()) -> frozenset:
    """Valores de la cabecera ``Host`` que acepta el servidor de un relevo (contra DNS rebinding).

    Siempre ``127.0.0.1``/``localhost``/``[::1]`` con el puerto del servidor. ``permitidos``
    (``Config.human_handoff_allowed_hosts``) añade ``host:puerto`` EXACTOS, p. ej. el puerto que Docker publica en el
    host (``-p 127.0.0.1:9000:8765`` → ``"127.0.0.1:9000"``); si el host es loopback, vale con cualquiera de los tres
    nombres de loopback. Un nombre que no es loopback solo casa tal cual (sin comodines): un atacante de DNS
    rebinding necesitaría que el navegador resolviera ESE nombre exacto. Un valor mal formado es ``ValueError``."""
    if isinstance(permitidos, str):
        permitidos = [permitidos]
    out = {f"{h}:{int(puerto)}" for h in _NOMBRES_LOOPBACK}
    for v in permitidos or ():
        s = str(v).strip().lower()
        m = _HOSTPUERTO_RE.fullmatch(s)
        if not m or not 0 < int(m.group(2)) < 65536:
            raise ValueError(f"human_handoff_allowed_hosts: se esperaba 'host:puerto' (es {v!r})")
        h, p = m.group(1), int(m.group(2))
        if h in _NOMBRES_LOOPBACK:
            out.update(f"{n}:{p}" for n in _NOMBRES_LOOPBACK)
        else:
            out.add(f"{h}:{p}")
    return frozenset(out)


def validar_entrada(d: Any) -> Optional[dict]:
    """Normaliza una entrada de la página o devuelve None si no es una de las cuatro permitidas."""
    if not isinstance(d, dict):
        return None
    t = d.get("t")
    if t == "mouse":
        fx, fy = _num01(d.get("fx")), _num01(d.get("fy"))
        tipo = d.get("type")
        if fx is None or fy is None or tipo not in ("move", "down", "up"):
            return None
        boton = _BOTONES.get(d.get("button"), "left")
        clicks = d.get("clicks", 1)
        clicks = clicks if isinstance(clicks, int) and not isinstance(clicks, bool) and 1 <= clicks <= 3 else 1
        mask = d.get("buttons", 0)
        mask = mask if isinstance(mask, int) and not isinstance(mask, bool) and 0 <= mask <= 31 else 0
        return {"t": "mouse", "type": tipo, "fx": fx, "fy": fy, "button": boton, "clicks": clicks, "buttons": mask}
    if t == "wheel":
        fx, fy = _num01(d.get("fx")), _num01(d.get("fy"))
        dx, dy = d.get("dx", 0), d.get("dy", 0)
        if fx is None or fy is None:
            return None
        for v in (dx, dy):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
                return None
        return {"t": "wheel", "fx": fx, "fy": fy, "dx": max(-3000.0, min(3000.0, float(dx))),
                "dy": max(-3000.0, min(3000.0, float(dy)))}
    if t == "key":
        key, code, tipo = d.get("key"), d.get("code", ""), d.get("type")
        mods = d.get("mods", 0)
        if (tipo not in ("down", "up") or not isinstance(key, str) or not 1 <= len(key) <= 20
                or not isinstance(code, str) or len(code) > 20
                or isinstance(mods, bool) or not isinstance(mods, int) or not 0 <= mods <= 15):
            return None
        if es_atajo_de_portapapeles(key, code, mods):
            return None
        return {"t": "key", "type": tipo, "key": key, "code": code, "mods": mods}
    if t == "text":
        txt = d.get("text")
        if not isinstance(txt, str) or not 1 <= len(txt) <= _MAX_TEXTO:
            return None
        return {"t": "text", "text": txt}
    return None


_CSS = ("html,body{margin:0;background:#111;color:#eee;font:14px system-ui,sans-serif}"
        "header{padding:8px 12px;background:#222;display:flex;gap:12px;align-items:center;flex-wrap:wrap}"
        "header b{color:#9cf}#st{opacity:.8}"
        "button,input{font:inherit;padding:4px 10px}"
        "#w{padding:8px;text-align:center}#v{max-width:100%;height:auto;cursor:default;outline:2px solid #345;"
        "background:#000;user-select:none;-webkit-user-drag:none}#v:focus{outline-color:#6af}")

# La clave de la sesión vive en el sessionStorage de ESA pestaña: es por origen (con el puerto: otro relevo, u otro
# servicio en 127.0.0.1, no la ve; una cookie sí se mandaría a todos los puertos) y sobrevive a recargar. Las entradas
# van en una cola: un POST a la vez con lo acumulado, para que lleguen EN ORDEN (con fetch sueltos, un keyup podía
# llegar antes que su keydown).
_JS = r"""
(()=>{
const K=__CLAVE__,SK='talos_relevo',img=document.getElementById('v'),st=document.getElementById('st');
let k=K;
try{if(k){sessionStorage.setItem(SK,k);}else{k=sessionStorage.getItem(SK);}}catch(e){}
if(location.search){try{history.replaceState(null,'','/');}catch(e){}}
if(!k){st.textContent='sin acceso: abra en esta pestaña el enlace del aviso (es de un solo uso)';return;}
const q=p=>p+'?k='+encodeURIComponent(k);
const post=(p,o)=>fetch(q(p),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(o)}).catch(()=>{});
let cola=[],enVuelo=false;
const enviar=()=>{if(enVuelo||!cola.length)return;const lote=[];let n=0;
 while(cola.length&&lote.length<64){const s=JSON.stringify(cola[0]).length;if(lote.length&&n+s>10000)break;n+=s;lote.push(cola.shift());}
 enVuelo=true;post('/input',lote).finally(()=>{enVuelo=false;enviar();});};
const ent=o=>{cola.push(o);enviar();};
const B=['left','middle','right'];
const pos=e=>{const r=img.getBoundingClientRect();
 return {fx:Math.min(1,Math.max(0,(e.clientX-r.left)/r.width)),fy:Math.min(1,Math.max(0,(e.clientY-r.top)/r.height))};};
const mods=e=>(e.altKey?1:0)|(e.ctrlKey?2:0)|(e.metaKey?4:0)|(e.shiftKey?8:0);
let lm=0;
img.addEventListener('mousemove',e=>{const n=Date.now();if(n-lm<40)return;lm=n;
 ent(Object.assign({t:'mouse',type:'move',buttons:e.buttons},pos(e)));});
img.addEventListener('mousedown',e=>{e.preventDefault();img.focus();
 ent(Object.assign({t:'mouse',type:'down',button:B[e.button]||'left',clicks:e.detail||1,buttons:e.buttons},pos(e)));});
img.addEventListener('mouseup',e=>{e.preventDefault();
 ent(Object.assign({t:'mouse',type:'up',button:B[e.button]||'left',clicks:e.detail||1,buttons:e.buttons},pos(e)));});
img.addEventListener('wheel',e=>{e.preventDefault();
 ent(Object.assign({t:'wheel',dx:e.deltaX,dy:e.deltaY},pos(e)));},{passive:false});
img.addEventListener('contextmenu',e=>e.preventDefault());
const PP=e=>['Paste','Copy','Cut'].includes(e.key)||((e.ctrlKey||e.metaKey)&&/^[cvx]$/i.test(e.key))
 ||(e.key==='Insert'&&(e.ctrlKey||e.shiftKey))||(e.key==='Delete'&&e.shiftKey);
const tecla=(tipo)=>e=>{if(PP(e))return;e.preventDefault();ent({t:'key',type:tipo,key:e.key,code:e.code,mods:mods(e)});};
img.addEventListener('keydown',tecla('down'));img.addEventListener('keyup',tecla('up'));
document.addEventListener('paste',e=>{const t=(e.clipboardData||{}).getData&&e.clipboardData.getData('text');
 if(t&&e.target!==document.getElementById('txt')){e.preventDefault();ent({t:'text',text:t.slice(0,2000)});}});
document.getElementById('listo').onclick=()=>post('/done',{});
document.getElementById('cancelar').onclick=()=>post('/cancel',{});
document.getElementById('enviar').onclick=()=>{const i=document.getElementById('txt');
 if(i.value){ent({t:'text',text:i.value.slice(0,2000)});i.value='';}};
const ES={esperando:'esperando a la persona',comprobando:'comprobando…',desafio_sigue:'el desafío sigue ahí',
 listo:'resuelto: ya puede cerrar esta pestaña',vencido:'venció el tiempo',cancelado:'cancelado'};
let cerrado=false;
async function sondear(){try{const r=await fetch(q('/status'));if(r.status===403){cerrado=true;
 st.textContent='sin acceso: abra en esta pestaña el enlace del aviso (es de un solo uso)';return;}const s=await r.json();
 if(s.identity){document.getElementById('ident').textContent=s.identity;document.getElementById('razon').textContent=s.reason;}
 st.textContent=(ES[s.state]||s.state)+(s.left>0?' · quedan '+Math.round(s.left)+' s':'');
 if(['listo','vencido','cancelado'].includes(s.state)){cerrado=true;return;}}catch(e){}
 setTimeout(sondear,1000);}
img.addEventListener('error',()=>{if(!cerrado)setTimeout(()=>{img.src=q('/stream')+'&r='+Date.now();},1500);});
img.src=q('/stream');img.focus();sondear();
})();
"""


def _pagina(e: _Estado, nonce: str, clave: Optional[str]) -> bytes:
    """La página del relevo. Con ``clave`` (la abrió el token) la lleva para guardarla en su pestaña; sin ella (una
    recarga) no lleva ningún secreto ni la identidad: los toma de su sessionStorage y de ``/status``."""
    razon = html.escape(e.reason[:200]) if clave else ""
    ident = html.escape(e.identity[:120]) if clave else ""
    js = _JS.replace("__CLAVE__", json.dumps(clave))
    doc = (f"<!doctype html><html lang=\"es\"><head><meta charset=\"utf-8\"><title>Relevo humano</title>"
           f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
           f"<meta name=\"referrer\" content=\"no-referrer\"><style nonce=\"{nonce}\">{_CSS}</style></head><body>"
           f"<header><span>Identidad: <b id=\"ident\">{ident}</b></span><span>Motivo: <span id=\"razon\">{razon}</span></span>"
           f"<button id=\"listo\">Listo</button><button id=\"cancelar\">Cancelar</button>"
           f"<input id=\"txt\" placeholder=\"texto a escribir\" autocomplete=\"off\"><button id=\"enviar\">Enviar texto</button>"
           f"<span id=\"st\"></span></header>"
           f"<div id=\"w\"><img id=\"v\" tabindex=\"0\" alt=\"navegador\" draggable=\"false\"></div>"
           f"<script nonce=\"{nonce}\">{js}</script></body></html>")
    return doc.encode("utf-8")


def _manejador(e: _Estado) -> type:
    class H(BaseHTTPRequestHandler):
        server_version = "talos-handoff"
        sys_version = ""
        protocol_version = "HTTP/1.0"
        timeout = 10                                    # por operación de socket: un cliente lento no retiene el hilo

        def log_message(self, *a, **k) -> None:       # el log por defecto escribiría la ruta (con el token)
            pass

        # -- comprobaciones comunes -------------------------------------------------------------------
        def _comunes(self) -> None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")

        def _descartar_cuerpo(self) -> None:
            """Un POST rechazado antes de leer su cuerpo: se lee y descarta (si cabe en el tope) para que cerrar el
            socket con datos sin leer no mande un RST que el cliente vea en vez de la respuesta."""
            if self.command != "POST" or getattr(self, "_leido", False):
                return
            self._leido = True
            try:
                n = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                return
            if 0 < n <= _MAX_BODY:
                self.rfile.read(n)

        def _deny(self, code: int = 403, msg: str = "prohibido") -> None:
            self._descartar_cuerpo()
            body = msg.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._comunes()
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "").strip().lower() in e.hosts

        def _mismo_origen(self) -> bool:
            """``Sec-Fetch-Site`` (si el navegador lo manda) de la propia página: el vídeo y el estado no se incrustan
            desde otro sitio, ni desde otro puerto de 127.0.0.1."""
            sfs = self.headers.get("Sec-Fetch-Site")
            return sfs is None or sfs == "same-origin"

        def _origin_ok(self, requerido: bool) -> bool:
            org = self.headers.get("Origin")
            if org is None:
                return not requerido
            esperado = "http://" + (self.headers.get("Host") or "").strip().lower()
            if org.strip().lower() != esperado:
                return False
            sfs = self.headers.get("Sec-Fetch-Site")
            return sfs is None or sfs == "same-origin"

        def _clave_ok(self, qs: dict) -> bool:
            k = (qs.get("k") or [""])[0]
            return hmac.compare_digest(k.encode("utf-8"), e.clave.encode("utf-8"))

        def _json(self, obj: dict, code: int = 200) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._comunes()
            self.end_headers()
            self.wfile.write(body)

        # -- GET ---------------------------------------------------------------------------------------
        def do_GET(self) -> None:           # noqa: N802
            try:
                self._get()
            except (BrokenPipeError, ConnectionError, TimeoutError, OSError):
                pass

        def _get(self) -> None:
            if not self._host_ok() or not self._origin_ok(False):
                return self._deny()
            u = urlsplit(self.path)
            qs = parse_qs(u.query, keep_blank_values=True)
            if u.path == "/":
                clave: Optional[str] = None
                if "t" in qs:                           # el enlace del aviso: el token se comprueba Y se gasta
                    t = (qs.get("t") or [""])[0]
                    bueno = hmac.compare_digest(t.encode("utf-8"), e.token.encode("utf-8"))
                    with e.mu:                          # comprobar Y gastar, atómico
                        if not bueno or e.token_usado or e.fin.is_set():
                            return self._deny(403, "token inválido o ya usado")
                        e.token_usado = True
                    clave = e.clave
                # sin «t» (una recarga): la página sin secretos; la clave sale del sessionStorage de esa pestaña
                nonce = secrets.token_urlsafe(16)
                cuerpo = _pagina(e, nonce, clave)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(cuerpo)))
                self._cabeceras_seguras(nonce)
                self.end_headers()
                self.wfile.write(cuerpo)
                return
            if u.path == "/stream":
                if not self._clave_ok(qs) or not self._mismo_origen():
                    return self._deny()
                return self._stream()
            if u.path == "/status":
                if not self._clave_ok(qs) or not self._mismo_origen():
                    return self._deny()
                return self._json({"state": e.estado, "left": max(0.0, e.deadline - time.monotonic()),
                                   "identity": e.identity[:120], "reason": e.reason[:200]})
            self._deny(404, "no existe")

        def _cabeceras_seguras(self, nonce: str) -> None:
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; img-src 'self'; connect-src 'self'; "
                             f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; base-uri 'none'; "
                             "form-action 'none'; frame-ancestors 'none'")
            self._comunes()
            self.send_header("X-Frame-Options", "DENY")

        def _stream(self) -> None:
            with e.mu:
                if e.streams >= 3:
                    return self._deny(429, "demasiadas vistas")
                e.streams += 1
            try:
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=talosframe")
                self._comunes()
                self.end_headers()
                ultimo = 0
                while not e.fin.is_set():
                    with e.cond:
                        e.cond.wait_for(lambda: e.seq != ultimo or e.fin.is_set(), timeout=1.0)
                        seq, jpeg = e.seq, e.frame
                    if seq == ultimo or jpeg is None:
                        continue
                    ultimo = seq
                    self.wfile.write(b"--talosframe\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                    self.wfile.flush()
            finally:
                with e.mu:
                    e.streams -= 1

        # -- POST --------------------------------------------------------------------------------------
        def do_POST(self) -> None:          # noqa: N802
            try:
                self._post()
            except (BrokenPipeError, ConnectionError, TimeoutError, OSError):
                pass

        def _post(self) -> None:
            if not self._host_ok() or not self._origin_ok(True):
                return self._deny()
            u = urlsplit(self.path)
            if not self._clave_ok(parse_qs(u.query)):
                return self._deny()
            if u.path not in ("/input", "/done", "/cancel"):
                return self._deny(404, "no existe")
            if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                return self._deny(415, "solo application/json")
            try:
                n = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                return self._deny(400, "longitud inválida")
            if n < 0 or n > _MAX_BODY:
                return self._deny(413, "demasiado grande")
            self._leido = True
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, RecursionError):        # RecursionError: «[[[[…» anidado a miles de niveles
                return self._deny(400, "JSON inválido")
            if e.fin.is_set() or e.estado in _FINALES:  # terminó (aunque el servidor siga unos instantes): nada entra
                return self._deny(410, "el relevo terminó")
            if u.path == "/done":
                e.listo.set()
            elif u.path == "/cancel":
                e.cancelar.set()
            else:
                lote = d if isinstance(d, list) else [d]     # la página manda lotes EN ORDEN; un objeto suelto vale
                ents = [validar_entrada(x) for x in lote]
                if not 1 <= len(ents) <= _MAX_LOTE or any(x is None for x in ents):
                    return self._deny(400, "entrada no permitida")
                # El lote entra ENTERO o no entra: medio lote deja una tecla o un botón apretados. Bajo el candado
                # solo encolan los hilos HTTP; el de Playwright solo saca, así que el hueco medido no se achica.
                with e.mu:
                    cabe = e.entradas.maxsize - e.entradas.qsize() >= len(ents)
                    if cabe:
                        for ent in ents:
                            e.entradas.put_nowait(ent)
                if not cabe:
                    return self._deny(503, "cola de entradas llena")
            self.send_response(204)
            self._comunes()
            self.end_headers()

    return H


class _ServidorHTTP(ThreadingHTTPServer):
    """Un hilo por conexión, con tope (``_MAX_CONEXIONES``: la que sobra se cierra al aceptarla, sin hilo) y registro
    de las conexiones vivas para cerrarlas al terminar el relevo (un flujo MJPEG o un cliente lento no sobreviven al
    relevo). Los errores no se imprimen (``handle_error`` por defecto vuelca la traza en stderr)."""
    daemon_threads = True
    # En Windows, SO_REUSEADDR (el de HTTPServer) deja que OTRO socket se ate al mismo puerto mientras este escucha:
    # otro relevo u otro proceso local recibiría la visita de la persona (y el token). SO_EXCLUSIVEADDRUSE lo impide.
    # En Linux SO_REUSEADDR no permite eso y hace falta para reabrir un puerto fijo con conexiones en TIME_WAIT.
    allow_reuse_address = os.name != "nt"

    def __init__(self, *a: Any, **k: Any) -> None:
        self._vivas: set = set()
        self._vivas_mu = threading.Lock()
        super().__init__(*a, **k)

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def verify_request(self, request: Any, client_address: Any) -> bool:
        with self._vivas_mu:
            if len(self._vivas) >= _MAX_CONEXIONES:
                return False
            self._vivas.add(request)
        return True

    def shutdown_request(self, request: Any) -> None:
        with self._vivas_mu:
            self._vivas.discard(request)
        super().shutdown_request(request)

    def cerrar_conexiones(self) -> None:
        with self._vivas_mu:
            vivas = list(self._vivas)
        for s in vivas:
            try:
                s.shutdown(socket.SHUT_RDWR)            # despierta al hilo bloqueado en leer o escribir
            except OSError:
                pass

    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys
        log.debug("handoff: error en una petición (%s)", type(sys.exc_info()[1]).__name__)


class _ServidorIPv6(_ServidorHTTP):
    address_family = socket.AF_INET6


class _Servidor:
    """ThreadingHTTPServer de UN relevo, en un hilo propio. ``cerrar()`` lo apaga y libera el puerto."""

    def __init__(self, estado: _Estado, host: str, puerto: int) -> None:
        self.estado = estado
        clase = _ServidorIPv6 if ":" in host else _ServidorHTTP
        self.srv = clase((host.strip("[]"), int(puerto)), _manejador(estado))
        estado.puerto = self.srv.server_address[1]
        self.hilo = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.1},
                                     name="talos-handoff-http", daemon=True)
        self.hilo.start()

    @property
    def puerto(self) -> int:
        return self.estado.puerto

    def loopback(self) -> str:
        """El loopback que llega a ESTE socket: ``[::1]`` si escucha solo en IPv6 (``::1``, o ``::`` con
        ``IPV6_V6ONLY``, que en Windows es el defecto: ahí ``127.0.0.1`` da «conexión rechazada»); si no,
        ``127.0.0.1`` (IPv4, o ``::`` de doble pila, el defecto de Linux)."""
        s = self.srv.socket
        if s.family != socket.AF_INET6:
            return "127.0.0.1"
        try:
            solo_v6 = bool(s.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY))
        except (OSError, AttributeError):
            solo_v6 = True
        return "[::1]" if solo_v6 or s.getsockname()[0] == "::1" else "127.0.0.1"

    def cerrar(self) -> None:
        self.estado.terminar()
        try:
            self.srv.shutdown()
        finally:
            self.srv.cerrar_conexiones()
            self.srv.server_close()
        self.hilo.join(timeout=3)


# ---------------------------------------------------------------------------------------------------------
# Hilo de Playwright: CDP (screencast + entradas) y la espera
# ---------------------------------------------------------------------------------------------------------
def _vk(key: str) -> int:
    if key in _VK:
        return _VK[key]
    if len(key) == 1 and key.isalnum() and key.isascii():
        return ord(key.upper())
    return 0


def _despachar(cdp: Any, ent: dict, meta: dict) -> None:
    """Traduce una entrada validada a CDP. Coordenadas: fracción de la imagen × tamaño CSS del cuadro."""
    t = ent["t"]
    if t in ("mouse", "wheel") and not (meta.get("deviceWidth") and meta.get("deviceHeight")):
        return                       # sin un cuadro todavía la persona no vio nada: un clic iría a la esquina (0, 0)
    ancho = float(meta.get("deviceWidth") or 0) or 1.0
    alto = float(meta.get("deviceHeight") or 0) or 1.0
    if t in ("mouse", "wheel"):
        x, y = ent["fx"] * ancho, ent["fy"] * alto
    if t == "mouse":
        tipo = {"move": "mouseMoved", "down": "mousePressed", "up": "mouseReleased"}[ent["type"]]
        p: dict = {"type": tipo, "x": x, "y": y, "buttons": ent["buttons"]}
        if ent["type"] == "move":
            p["button"] = "left" if ent["buttons"] & 1 else ("right" if ent["buttons"] & 2 else
                                                             ("middle" if ent["buttons"] & 4 else "none"))
        else:
            p["button"], p["clickCount"] = ent["button"], ent["clicks"]
            if ent["type"] == "down":
                p["buttons"] = ent["buttons"] | _BTN_MASK[ent["button"]]
        cdp.send("Input.dispatchMouseEvent", p)
    elif t == "wheel":
        cdp.send("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": x, "y": y,
                                              "deltaX": ent["dx"], "deltaY": ent["dy"]})
    elif t == "key":
        key, mods = ent["key"], ent["mods"]
        p = {"key": key, "code": ent["code"], "modifiers": mods, "windowsVirtualKeyCode": _vk(key)}
        if ent["type"] == "up":
            p["type"] = "keyUp"
        else:
            imprimible = len(key) == 1 and not (mods & (1 | 2 | 4))
            p["type"] = "keyDown"
            if imprimible:
                p["text"] = key
            elif key == "Enter":
                p["text"] = "\r"
        cdp.send("Input.dispatchKeyEvent", p)
    elif t == "text":
        cdp.send("Input.insertText", {"text": ent["text"]})


def _plazo_restante(page: Any) -> Optional[float]:
    """Segundos que quedan del plazo del inicio de sesión (``account._TopePlazo``), si esta pestaña lo tiene."""
    try:
        ts = page._impl_obj._timeout_settings
        if getattr(ts, "activo", False) and hasattr(ts, "_deadline"):
            return max(0.0, ts._deadline - time.monotonic())
    except Exception:  # noqa: BLE001
        pass
    return None


def _evaluar(page: Any, until: Any, listo: bool) -> Optional[bool]:
    """¿Quedó resuelto? True/False, o None si no toca mirar todavía (sin ``until`` y sin «Listo»)."""
    try:
        if until is None:
            if not listo:
                return None
            from .captcha.detector import detect
            return not detect(page).present
        if callable(until):
            return bool(until(page))
        if isinstance(until, re.Pattern):
            return bool(until.search(page.url or ""))
        s = str(until)
        if s.startswith("absent:"):
            return page.locator(s[7:].strip()).count() == 0
        if s.startswith("url:"):
            return s[4:].strip() in (page.url or "")
        if s.startswith(("http://", "https://")):
            return (page.url or "").startswith(s)
        loc = page.locator(s)
        return loc.count() > 0 and loc.first.is_visible()
    except Exception as exc:  # noqa: BLE001 — navegando o sin contexto: aún no resuelto (RN-02: nunca un éxito)
        log.debug("handoff: no se pudo evaluar until (%s)", type(exc).__name__)
        return False


def run_handoff(page: Any, *, mode: str, identity: str = "default", reason: str = "verificación",
                until: Any = None, timeout_s: float = 600.0, host: str = "127.0.0.1", port: int = 0,
                on_handoff: Optional[Callable[[HandoffNotice], Any]] = None,
                _hook: Optional[Callable[[HandoffNotice], Any]] = None,
                allowed_hosts: Any = ()) -> HandoffResult:
    """Pausa hasta que una persona resuelva el desafío de ``page``. Llamar desde el hilo de Playwright de la page.

    ``until``: ``callable(page)->bool``, regex (se busca en ``page.url``), ``"url:<trozo>"``, ``"absent:<css>"``,
    una URL ``http(s)://…`` (prefijo) o un selector CSS (visible). Sin ``until`` la persona pulsa «Listo» y se
    comprueba que el detector de captcha ya no ve nada. RN-02: vencer el tiempo o seguir el desafío ahí = ``ok=False``.
    ``allowed_hosts``: ``host:puerto`` que también se aceptan en ``Host`` (ver :func:`hosts_aceptados`); el primero
    es el de la URL del aviso. ``on_handoff`` corre en un hilo aparte: si tarda o se cuelga, el plazo sigue contando."""
    if mode not in MODOS:
        raise ValueError(f"modo de relevo desconocido: {mode!r} (uno de {MODOS})")
    if isinstance(allowed_hosts, str):
        allowed_hosts = [allowed_hosts]
    permitidos = [str(v).strip().lower() for v in (allowed_hosts or ())]
    hosts_aceptados(0, permitidos)                      # mal formado → ValueError antes de abrir nada
    timeout_s = float(timeout_s)
    if timeout_s != timeout_s:                          # NaN: «ahora >= deadline» nunca sería cierto (sin vencimiento)
        timeout_s = 0.0
    resto = _plazo_restante(page)
    if resto is not None:
        timeout_s = min(timeout_s, max(0.0, resto - 1.0))
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    ident = str(identity)
    e = _Estado(ident, str(reason), timeout_s)
    e.deadline = deadline
    srv: Optional[_Servidor] = None
    cdp = None
    try:
        url = None
        if mode == "remote":
            if host not in _LOOPBACK:
                log.warning("relevo humano: escucha en %s, que NO es loopback. Cualquiera que llegue a ese puerto y "
                            "conozca el token controla el navegador de la cuenta: publíquelo solo en 127.0.0.1 del "
                            "host (-p 127.0.0.1:P:P) o por túnel SSH", host)
            srv = _Servidor(e, host, port)
            e.hosts = hosts_aceptados(srv.puerto, permitidos)
            anfitrion = srv.loopback()                  # el que escribe la persona
            publico = permitidos[0] if permitidos else f"{anfitrion}:{srv.puerto}"
            url = f"http://{publico}/?t={e.token}"
            cdp = page.context.new_cdp_session(page)
            _arrancar_screencast(cdp, e)
        else:
            try:
                page.bring_to_front()
            except Exception as exc:  # noqa: BLE001
                log.debug("handoff: bring_to_front falló (%s)", type(exc).__name__)
        notice = HandoffNotice(identity=ident, reason=str(reason), expires_at=time.time() + timeout_s,
                               timeout_s=timeout_s, mode=mode, url=url)
        log.warning("relevo humano pedido: identidad=%s modo=%s motivo=%s vence en %.0f s", ident, mode, reason,
                    timeout_s)
        avisos = [cb for cb in (on_handoff, _hook) if cb is not None]
        if avisos:
            threading.Thread(target=_avisar, args=(avisos, notice), name="talos-handoff-aviso", daemon=True).start()
        how, motivo = _esperar(page, e, cdp, until, deadline, ventana=(mode == "window"))
    finally:
        if e.estado not in _FINALES:
            e.estado = "cancelado"
        _soltar(cdp)
        if srv is not None:
            _cerrar_tras_estado(srv)
    waited = round(time.monotonic() - t0, 2)
    ok = how == "human"
    return HandoffResult(ok=ok, reason=motivo, waited_s=waited, how=how, identity=ident, mode=mode,
                         asked=str(reason)[:200])


def _avisar(avisos: list, notice: HandoffNotice) -> None:
    """Llama a los avisos en su propio hilo: un webhook lento o colgado no detiene la espera ni el vencimiento. Solo
    reciben el :class:`HandoffNotice` (nada de Playwright). Un aviso que falla no cancela la espera."""
    for cb in avisos:
        try:
            cb(notice)
        except Exception as exc:  # noqa: BLE001
            log.warning("relevo humano: el aviso falló (%s)", type(exc).__name__)


def _cerrar_tras_estado(srv: _Servidor) -> None:
    """Deja ``_GRACIA_S`` para que la página lea el estado final y luego cierra el servidor."""
    time.sleep(_GRACIA_S)
    srv.cerrar()


def _dims_jpeg(b: bytes) -> Optional[tuple[int, int]]:
    """``(ancho, alto)`` de un JPEG por su marcador SOF, o ``None`` si no se puede leer."""
    if b[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(b)
    while i + 4 <= n:
        if b[i] != 0xFF:
            return None
        m = b[i + 1]
        if m == 0xFF:                                   # relleno entre marcadores
            i += 1
            continue
        if m == 0x01 or 0xD0 <= m <= 0xD7:              # marcadores sin longitud
            i += 2
            continue
        largo = int.from_bytes(b[i + 2:i + 4], "big")
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            if i + 9 > n:
                return None
            alto, ancho = int.from_bytes(b[i + 5:i + 7], "big"), int.from_bytes(b[i + 7:i + 9], "big")
            return (ancho, alto) if ancho and alto else None
        if largo < 2:
            return None
        i += 2 + largo
    return None


def _cuadro_cuadra(jpeg: bytes, meta: dict) -> bool:
    """El cuadro tiene la proporción que dice su metadata (``deviceWidth`` × ``deviceHeight``, a cualquier escala).
    Chromium a veces entrega primero un cuadro en blanco y recortado (1920×636 con metadata de 1920×1080): la persona
    clicaría sobre una imagen cuyas fracciones no son las de la página. Sin tamaño legible no se descarta nada."""
    dims = _dims_jpeg(jpeg)
    w, h = meta.get("deviceWidth"), meta.get("deviceHeight")
    if not dims or not isinstance(w, (int, float)) or not isinstance(h, (int, float)) or w <= 0 or h <= 0:
        return True
    prop = dims[0] / dims[1]
    alto_util = h - float(meta.get("offsetTop") or 0)
    return any(abs(prop - w / a) <= 0.02 * (w / a) for a in (h, alto_util) if a > 0)


def _arrancar_screencast(cdp: Any, e: _Estado) -> None:
    pendientes = e.acks

    def _frame(p: dict) -> None:
        try:
            jpeg, meta = base64.b64decode(p["data"]), dict(p.get("metadata") or {})
            if _cuadro_cuadra(jpeg, meta):
                e.poner_frame(jpeg, meta)
            else:
                log.debug("relevo humano: cuadro descartado (%s con metadata %sx%s)", _dims_jpeg(jpeg),
                          meta.get("deviceWidth"), meta.get("deviceHeight"))
            pendientes.append(p["sessionId"])               # confirmado igual, o el screencast se detiene
        except Exception:  # noqa: BLE001
            pass
    cdp.on("Page.screencastFrame", _frame)
    cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70, "everyNthFrame": 1})


def _soltar(cdp: Any) -> None:
    if cdp is None:
        return
    for fn in (lambda: cdp.send("Page.stopScreencast"), cdp.detach):
        try:
            fn()
        except Exception:  # noqa: BLE001 — la pestaña pudo cerrarse
            pass


def _captura_respaldo(page: Any, cdp: Any, e: _Estado) -> None:
    """Un cuadro por captura de pantalla cuando el screencast no entrega (página quieta o recién conectada)."""
    r = cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 70})
    # El tamaño por CDP (no ``window.innerWidth``, que el sitio puede redefinir para desviar los clics).
    vv = (cdp.send("Page.getLayoutMetrics") or {}).get("cssVisualViewport") or {}
    dim = [vv.get("clientWidth"), vv.get("clientHeight")]
    if not (dim[0] and dim[1]):
        dim = page.evaluate("() => [window.innerWidth, window.innerHeight]")
    e.poner_frame(base64.b64decode(r["data"]), {"deviceWidth": dim[0], "deviceHeight": dim[1]})


def _esperar(page: Any, e: _Estado, cdp: Any, until: Any, deadline: float, *, ventana: bool) -> tuple[str, str]:
    """Bucle del hilo de Playwright. Devuelve ``(how, motivo)``."""
    visto_al_inicio = None
    if ventana and until is None:
        try:
            from .captcha.detector import detect
            visto_al_inicio = bool(detect(page).present)
        except Exception:  # noqa: BLE001
            visto_al_inicio = False
        if not visto_al_inicio:
            return "cancelled", "sin_desafio_detectable: en modo window sin until hace falta un desafío que el detector vea"
    estables, prox_eval = 0, 0.0
    seq_vista, t_cuadro = -1, time.monotonic()
    acks = e.acks
    while True:
        ahora = time.monotonic()
        if ahora >= deadline:
            e.estado = "vencido"
            return "timeout", "desafio_sigue" if (e.listo.is_set() and until is None) else "vencio_el_tiempo"
        if e.cancelar.is_set():
            e.estado = "cancelado"
            return "cancelled", "cancelado_por_la_persona"
        try:
            if cdp is not None:
                for _ in range(80):                            # entradas pendientes (tope por vuelta)
                    try:
                        ent = e.entradas.get_nowait()
                    except queue.Empty:
                        break
                    _despachar(cdp, ent, e.meta)
                while acks:
                    cdp.send("Page.screencastFrameAck", {"sessionId": acks.pop(0)})
                with e.cond:
                    seq = e.seq
                if seq != seq_vista:
                    seq_vista, t_cuadro = seq, ahora
                elif ahora - t_cuadro > (0.8 if seq == 0 else 3.0):   # screencast mudo: un cuadro por captura
                    t_cuadro = ahora
                    _captura_respaldo(page, cdp, e)
            if ahora >= prox_eval:
                prox_eval = ahora + 0.4
                # En ventana no hay «Listo»: el desafío que el detector vio al empezar hace de pedido de comprobación.
                r = _evaluar(page, until, e.listo.is_set() or bool(visto_al_inicio))
                if r is None:
                    pass
                elif r:
                    estables += 1
                    if estables >= 2:
                        e.estado = "listo"
                        return "human", "resuelto"
                else:
                    estables = 0
                    if e.listo.is_set():
                        e.estado = "desafio_sigue"
            page.wait_for_timeout(250 if ventana else 15)      # bombea los eventos de CDP/Playwright
        except Exception as exc:  # noqa: BLE001 — pestaña cerrada o navegador caído: no hay a quién esperar
            e.estado = "cancelado"
            log.warning("relevo humano: se perdió la pestaña (%s)", type(exc).__name__)
            return "cancelled", "pagina_cerrada"
