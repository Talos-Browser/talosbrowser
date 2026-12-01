"""E2E del relevo humano DENTRO de un contenedor (Docker de WSL, Linux). No va en pytest: necesita Docker.

Uso, desde WSL y en la raíz del repo (solo biblioteca estándar; el python3 del sistema basta):

    python3 docker/e2e_relevo.py                  # construye la imagen, corre todo y limpia
    python3 docker/e2e_relevo.py --sin-construir  # reutiliza la imagen talos-e2e-relevo:prueba
    python3 docker/e2e_relevo.py --conservar      # no borra contenedor, volumen ni imagen al terminar

Qué hace: construye la imagen del repo, corre `talos run receta.json --handoff remote --handoff-host 0.0.0.0` en un
contenedor con volumen propio y el puerto publicado SOLO en 127.0.0.1, contra un sitio local con un captcha de texto
que ningún solver resuelve (`docker/e2e_relevo/sitio.py`). Desde fuera hace de persona (abre el enlace del aviso,
clica el campo, teclea la respuesta y Enter) y comprueba la corrida y los bordes: `Host` ajeno, token de un solo uso,
puertos no publicados, puerto cerrado al terminar, perfil en el volumen y una segunda corrida sin relevo. Termina con
código 0 solo si todo pasa. Solo toca recursos `talos-e2e-relevo*`."""
from __future__ import annotations

import argparse
import http.client
import json
import re
import secrets
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
IMAGEN = "talos-e2e-relevo:prueba"
CONTENEDOR = "talos-e2e-relevo"
VOLUMEN = "talos-e2e-relevo-perfil"
VOLUMEN_B = "talos-e2e-relevo-perfil-b"          # para la prueba de la señal
PUERTO_RELEVO = 8765                     # dentro del contenedor
PUERTO_SITIO = 8800                      # dentro del contenedor, solo en su loopback
CAMPO = (100, 250, 200, 40)              # el mismo de docker/e2e_relevo/sitio.py (left, top, ancho, alto)
RESULTADOS: list[tuple[str, bool, str]] = []


def docker(*args: str, check: bool = True, timeout: float = 900, entrada: str | None = None) -> subprocess.CompletedProcess:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, input=entrada)
    if check and r.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])}… falló ({r.returncode}): {r.stderr.strip()[-600:]}")
    return r


def comprobar(nombre: str, ok: bool, detalle: str = "") -> bool:
    RESULTADOS.append((nombre, bool(ok), detalle))
    print(f"[{'PASA' if ok else 'FALLA'}] {nombre}" + (f"  ({detalle})" if detalle else ""), flush=True)
    return bool(ok)


def puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def esperar(cond, plazo: float, paso: float = 0.5):
    fin = time.monotonic() + plazo
    while time.monotonic() < fin:
        v = cond()
        if v:
            return v
        time.sleep(paso)
    return None


# ---- la persona -----------------------------------------------------------------------------------------------------
class Persona:
    """Habla HTTP con la página del relevo desde fuera del contenedor (el puerto publicado)."""

    def __init__(self, url: str, ip: str | None = None):
        u = urllib.parse.urlsplit(url)
        self.host, self.port = ip or u.hostname, (PUERTO_RELEVO if ip else u.port)
        self.hostport = f"{u.hostname}:{u.port}"
        self.path = u.path + ("?" + u.query if u.query else "")
        self.clave = None

    def _conn(self):
        return http.client.HTTPConnection(self.host, self.port, timeout=15)

    def get(self, path, headers=None):
        c = self._conn()
        try:
            c.request("GET", path, headers=headers or {})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def abrir(self) -> int:
        st, cuerpo = self.get(self.path)
        if st == 200:
            self.clave = re.search(rb'const K="([^"]+)"', cuerpo).group(1).decode()
        return st

    def estado(self):
        st, cuerpo = self.get(f"/status?k={self.clave}")
        return json.loads(cuerpo) if st == 200 else {"http": st}

    def cuadro(self) -> bytes:
        c = self._conn()
        try:
            c.request("GET", f"/stream?k={self.clave}")
            r = c.getresponse()
            assert r.status == 200, r.status
            f = r.fp
            assert f.readline().strip() == b"--talosframe"
            largo = 0
            while True:
                ln = f.readline().strip()
                if not ln:
                    break
                if ln.lower().startswith(b"content-length:"):
                    largo = int(ln.split(b":")[1])
            return f.read(largo)
        finally:
            c.close()

    def post(self, path, obj) -> int:
        c = self._conn()
        try:
            c.request("POST", f"{path}?k={self.clave}", body=json.dumps(obj),
                      headers={"Content-Type": "application/json", "Origin": f"http://{self.hostport}"})
            r = c.getresponse()
            r.read()
            return r.status
        finally:
            c.close()

    def entrada(self, obj) -> None:
        assert self.post("/input", obj) == 204, obj

    def clic(self, fx, fy):
        self.entrada({"t": "mouse", "type": "move", "fx": fx, "fy": fy})
        self.entrada({"t": "mouse", "type": "down", "fx": fx, "fy": fy, "button": "left", "clicks": 1})
        self.entrada({"t": "mouse", "type": "up", "fx": fx, "fy": fy, "button": "left", "clicks": 1})

    def teclear(self, texto: str):
        for ch in texto:
            code = f"Key{ch.upper()}" if ch.isalpha() else f"Digit{ch}"
            for tipo in ("down", "up"):
                self.entrada({"t": "key", "type": tipo, "key": ch, "code": code, "mods": 0})

    def enter(self):
        for tipo in ("down", "up"):
            self.entrada({"t": "key", "type": tipo, "key": "Enter", "code": "Enter", "mods": 0})


def dims_jpeg(b: bytes) -> tuple[int, int]:
    assert b[:2] == b"\xff\xd8", "no es un JPEG"
    i = 2
    while i < len(b) - 9:
        m = b[i + 1]
        n = struct.unpack(">H", b[i + 2:i + 4])[0]
        if m in (0xC0, 0xC1, 0xC2):
            h, w = struct.unpack(">HH", b[i + 5:i + 9])
            return w, h
        i += 2 + n
    raise AssertionError("JPEG sin SOF")


# ---- el contenedor --------------------------------------------------------------------------------------------------
def lanzar(puerto: int, respuesta: str, query: str, extra: list[str] | None = None, volumen: str = VOLUMEN) -> None:
    """Crea el contenedor, le copia el sitio y la receta y lo arranca. Corre el sitio y `talos run` con relevo; al
    terminar deja el código de salida en el log (``CODIGO=n``) y se queda vivo para poder inspeccionarlo."""
    orden = (f"python /srv/e2e/sitio.py {PUERTO_SITIO} & sleep 1; "
             f"python -m talos.cli run /srv/e2e/receta.json --query {query} --handoff remote "
             f"--handoff-host 0.0.0.0 --handoff-port {PUERTO_RELEVO} --handoff-allow-host 127.0.0.1:{puerto} "
             f"--handoff-timeout 120 > /tmp/salida.json; echo CODIGO=$? >&2; sleep 3600")
    docker("create", "--name", CONTENEDOR, "--shm-size=512m", "-v", f"{volumen}:/data",
           "-p", f"127.0.0.1:{puerto}:{PUERTO_RELEVO}", "-e", f"SITIO_RESPUESTA={respuesta}", *(extra or []),
           IMAGEN, "sh", "-c", orden)
    docker("cp", str(RAIZ / "docker" / "e2e_relevo") + "/.", f"{CONTENEDOR}:/srv/e2e")
    docker("start", CONTENEDOR)


def log() -> str:
    r = docker("logs", CONTENEDOR, check=False)
    return r.stdout + r.stderr


def salida_json() -> dict:
    return json.loads(docker("exec", CONTENEDOR, "cat", "/tmp/salida.json").stdout)


def codigo_final() -> tuple[int] | None:
    """(código,) cuando la corrida terminó, None si sigue (una tupla, porque el código 0 es falso para `esperar`)."""
    m = re.search(r"CODIGO=(\d+)", log())
    return (int(m.group(1)),) if m else None


def limpiar(imagen: bool = True) -> None:
    docker("rm", "-f", CONTENEDOR, check=False)
    docker("volume", "rm", "-f", VOLUMEN, check=False)
    docker("volume", "rm", "-f", VOLUMEN_B, check=False)
    if imagen:
        docker("rmi", "-f", IMAGEN, check=False)


# ---- el recorrido ---------------------------------------------------------------------------------------------------
def corrida_con_relevo(puerto: int) -> str:
    respuesta = secrets.token_hex(3)[:5].upper()
    lanzar(puerto, respuesta, "DOC-123")
    m = esperar(lambda: re.search(r"Abra (http://\S+)", log()), 120)
    if not comprobar("el aviso con la URL sale en el log del contenedor", bool(m)):
        print(log()[-1500:])
        return ""
    url = m.group(1)
    comprobar("la URL usa el host:puerto publicado por Docker", url.startswith(f"http://127.0.0.1:{puerto}/?t="), url.split("?")[0])
    p = Persona(url)

    # --- bordes ANTES de abrir con el token (nada de esto debe gastarlo)
    st, _ = p.get(p.path, {"Host": f"otro.ejemplo:{puerto}"})
    comprobar("Host ajeno con token válido -> 403", st == 403, f"http {st}")
    st, _ = p.get("/?t=" + "x" * 43)
    comprobar("token equivocado -> 403", st == 403, f"http {st}")
    st, _ = p.get("/status?k=nada")
    comprobar("/status sin la clave -> 403", st == 403, f"http {st}")
    ip = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", CONTENEDOR).stdout.strip()
    try:
        st, _ = Persona(url, ip=ip).get("/")           # por la IP del contenedor: el Host que manda es «ip:8765»
    except OSError as exc:
        st = f"{type(exc).__name__}"
    comprobar("por la IP del contenedor, con su Host natural -> 403 (no está en la lista)", st == 403, f"{ip} -> {st}")
    try:
        socket.create_connection((ip, PUERTO_SITIO), timeout=3).close()
        sitio_visible = True
    except OSError:
        sitio_visible = False
    comprobar("el sitio de prueba (loopback del contenedor) no se ve desde fuera", not sitio_visible)
    try:
        socket.create_connection(("127.0.0.1", PUERTO_SITIO), timeout=3).close()
        publicado = True
    except OSError:
        publicado = False
    comprobar("un puerto no publicado (8800 en el host) no responde", not publicado)

    # --- abrir con el token: sirve; la misma URL en una segunda pestaña no
    st = p.abrir()
    comprobar("abrir el enlace sirve la página (200) y entrega la clave", st == 200 and bool(p.clave), f"http {st}")
    st2, _ = Persona(url).get(p.path)
    comprobar("el mismo enlace en una segunda pestaña -> 403", st2 == 403, f"http {st2}")
    estado = p.estado()
    comprobar("/status dice que espera a la persona", estado.get("state") not in (None, "") and "http" not in estado,
              json.dumps({k: estado.get(k) for k in ("state", "identity", "reason")}, ensure_ascii=False))
    jpg = p.cuadro()
    w, h = dims_jpeg(jpg)
    comprobar("el flujo entrega un cuadro JPEG del navegador del contenedor", w > 0 and h > 0, f"{w}x{h}")

    # --- la persona resuelve: clic en el campo, escribe la respuesta, Enter
    l, t, cw, ch = CAMPO
    p.clic((l + cw / 2) / w, (t + ch / 2) / h)
    p.teclear(respuesta)
    p.enter()
    fin = esperar(codigo_final, 90, 1.0)
    codigo = fin[0] if fin else None
    comprobar("la corrida termina con código 0", codigo == 0, f"código {codigo}")
    try:
        s = salida_json()
    except Exception as exc:  # noqa: BLE001
        s = {}
        print("salida.json:", type(exc).__name__)
    comprobar("ok=True con el dato", s.get("ok") is True and (s.get("data") or {}).get("estado") == "VIGENTE"
              and (s.get("data") or {}).get("doc") == "DOC-123", json.dumps(s.get("data"), ensure_ascii=False))
    h0 = (s.get("handoffs") or [{}])[0]
    comprobar("meta['handoffs'] tiene un relevo ok=True por una persona",
              len(s.get("handoffs") or []) == 1 and h0.get("ok") is True and h0.get("how") == "human",
              json.dumps({k: h0.get(k) for k in ("ok", "how", "waited_s")}))
    comprobar("ni el token ni la URL quedan en la salida", "?t=" not in json.dumps(s) and "http" not in json.dumps(s.get("handoffs")))

    # --- después de la corrida
    def cerrado():
        try:
            Persona(url).get("/")
            return False
        except (OSError, http.client.HTTPException):
            return True
    comprobar("al terminar, el puerto publicado ya no atiende", bool(esperar(cerrado, 15)))
    r = docker("exec", CONTENEDOR, "python", "-c",
               f"import socket,sys\ntry:\n socket.create_connection(('127.0.0.1',{PUERTO_RELEVO}),timeout=2)\n print('abierto')\n"
               "except OSError:\n print('cerrado')", check=False)
    comprobar("dentro del contenedor nadie escucha en 8765", r.stdout.strip() == "cerrado", r.stdout.strip() or r.stderr[-200:])
    ls = docker("exec", CONTENEDOR, "sh", "-c", "ls -d /data/.talos/profiles/*/ 2>&1; find /data -type f | wc -l", check=False)
    comprobar("la carpeta del perfil quedó en el volumen (/data/.talos/profiles/cuenta_e2e)",
              "cuenta_e2e" in ls.stdout, ls.stdout.strip().replace("\n", " | ")[:200])
    quien = docker("exec", CONTENEDOR, "id", "-u").stdout.strip()
    comprobar("el proceso corre sin privilegios (uid 1000)", quien == "1000", f"uid {quien}")
    return respuesta


def corrida_sin_relevo(puerto: int, respuesta: str) -> None:
    """Contenedor NUEVO sobre el mismo volumen: la cookie del perfil basta, no hay desafío ni relevo."""
    docker("rm", "-f", CONTENEDOR, check=False)
    comprobar("el volumen sobrevive al contenedor", docker("volume", "inspect", VOLUMEN, check=False).returncode == 0)
    lanzar(puerto, respuesta, "DOC-456")
    fin = esperar(codigo_final, 120, 1.0)
    codigo = fin[0] if fin else None
    s = salida_json() if codigo is not None else {}
    comprobar("segunda corrida (contenedor nuevo, mismo volumen): ok sin relevo",
              codigo == 0 and s.get("ok") is True and (s.get("data") or {}).get("doc") == "DOC-456"
              and not s.get("handoffs") and "RELEVO HUMANO" not in log(),
              f"código {codigo}, handoffs {s.get('handoffs')}")


_LISTAR = (
    "import os\n"
    "for d in os.listdir('/proc'):\n"
    " if d.isdigit() and int(d) != os.getpid():\n"
    "  try:\n"
    "   c = open('/proc/%s/cmdline' % d, 'rb').read().replace(b'\\0', b' ').decode()\n"
    "  except OSError:\n"
    "   continue\n"
    "  if PATRON in c and (not INICIO or c.startswith(PATRON)): print(d)\n")
_SONDA = ("import socket\n"
          "try:\n"
          " socket.create_connection(('127.0.0.1', %d), timeout=2)\n"
          " print('abierto')\n"
          "except OSError:\n"
          " print('cerrado')\n")


def procesos(patron: str, inicio: bool = False) -> list[int]:
    """PIDs del contenedor cuya línea de comandos contiene `patron` (sin `ps`, que la imagen no trae)."""
    r = docker("exec", CONTENEDOR, "python", "-c", _LISTAR.replace("PATRON", repr(patron)).replace("INICIO", repr(inicio)), check=False)
    return [int(x) for x in r.stdout.split()]


def corrida_con_senal(puerto: int) -> None:
    """SIGTERM a `talos run` MIENTRAS espera a la persona (lo que haría un `docker stop` bien encaminado): debe salir
    pronto, sin dejar Chromium vivo ni el candado del perfil, y el puerto del relevo cerrado."""
    docker("rm", "-f", CONTENEDOR, check=False)
    docker("volume", "create", VOLUMEN_B)
    lanzar(puerto, "K7Q2X", "DOC-789", volumen=VOLUMEN_B)
    if not esperar(lambda: re.search(r"Abra (http://\S+)", log()), 120):
        comprobar("señal: el relevo se pidió", False)
        return
    pids = procesos("python -m talos.cli", inicio=True)
    comprobar("señal: hay un `talos run` esperando a la persona", bool(pids) and bool(procesos("chrom")), f"pids {pids}")
    t0 = time.monotonic()
    docker("exec", CONTENEDOR, "python", "-c", "import os, signal; os.kill(%d, signal.SIGTERM)" % pids[0], check=False)
    fin = esperar(codigo_final, 30, 0.5)
    comprobar("señal: SIGTERM durante el relevo termina `talos run` en menos de 30 s", bool(fin),
              f"código {fin[0] if fin else None} en {time.monotonic() - t0:.1f} s")
    time.sleep(2)
    comprobar("señal: no quedan procesos de Chromium", not procesos("chrom"), f"{procesos('chrom')}")
    comprobar("señal: el puerto del relevo quedó cerrado", docker(
        "exec", CONTENEDOR, "python", "-c",
        _SONDA % PUERTO_RELEVO,
        check=False).stdout.strip() == "cerrado")
    docker("rm", "-f", CONTENEDOR, check=False)
    # un contenedor nuevo sobre el MISMO volumen: el candado no puede haber quedado tomado (ProfileInUseError)
    lanzar(puerto, "K7Q2X", "DOC-790", volumen=VOLUMEN_B)
    ok = esperar(lambda: re.search(r"Abra (http://\S+)", log()) or "ProfileInUse" in log(), 120)
    comprobar("señal: tras la señal, el perfil se reabre (vuelve a pedir relevo, sin ProfileInUseError)",
              bool(ok) and "ProfileInUse" not in log())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--sin-construir", action="store_true", help="reutiliza la imagen si ya existe")
    ap.add_argument("--conservar", action="store_true", help="no borra contenedor, volumen ni imagen")
    a = ap.parse_args()
    t0 = time.monotonic()
    puerto = puerto_libre()
    try:
        limpiar(imagen=False)
        if not (a.sin_construir and docker("image", "inspect", IMAGEN, check=False).returncode == 0):
            print("construyendo la imagen (varios minutos la primera vez)…", flush=True)
            docker("build", "-t", IMAGEN, str(RAIZ), timeout=1800)
        comprobar("la imagen del repo se construyó", docker("image", "inspect", IMAGEN, check=False).returncode == 0)
        docker("volume", "create", VOLUMEN)
        respuesta = corrida_con_relevo(puerto)
        if respuesta:
            corrida_sin_relevo(puerto, respuesta)
            corrida_con_senal(puerto)
    except Exception as exc:  # noqa: BLE001
        comprobar("el recorrido terminó sin excepción", False, f"{type(exc).__name__}: {exc}"[:400])
        try:
            print(log()[-2500:])
        except Exception:  # noqa: BLE001
            pass
    finally:
        if not a.conservar:
            limpiar()
    malas = [n for n, ok, _ in RESULTADOS if not ok]
    print(f"\n{len(RESULTADOS) - len(malas)} de {len(RESULTADOS)} comprobaciones pasan en {time.monotonic() - t0:.0f} s")
    return 1 if malas else 0


if __name__ == "__main__":
    sys.exit(main())
