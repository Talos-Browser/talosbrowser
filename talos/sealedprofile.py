"""Perfil de Chromium sellado en reposo (``Config.seal_profile``, opt-in; fuera de Windows).

Por qué. En Linux la base ``Cookies`` del perfil va cifrada ``v10`` con la clave fija «peanuts» (en la práctica, en
claro), y ``Local Storage``, ``IndexedDB``, la caché HTTP y el resto del perfil van en claro (medido en WSL con
Playwright 1.61: un centinela puesto en ``localStorage`` y en IndexedDB aparece tal cual en sus ``.log`` de LevelDB).
Dar a Chromium una clave propia (``--password-store=gnome-libsecret``) no alcanza: sin libsecret ni un Secret Service
cae a ``v10`` sin avisar, y aun con llavero solo cifra los valores de ``Cookies`` y las contraseñas, no el
almacenamiento web ni la caché. Así que, con ``seal_profile``, el perfil vive en disco solo como UN archivo sellado
(``<perfil>/.talos_profile``, AES-256-GCM de :mod:`talos.seal`, atado a la carpeta de la identidad) y, mientras el
navegador está abierto, en claro en una carpeta en RAM (tmpfs: ``/dev/shm`` o ``$XDG_RUNTIME_DIR``, o la que diga
``Config.seal_profile_dir``).

Ciclo, siempre con el :class:`~talos.profilelock.ProfileLock` del perfil tomado (un solo dueño):

* **Abrir**: borra el temporal de un sellado que murió a mitad (solo tiene trozos cifrados), migra un perfil en claro
  que hubiera en el disco, y extrae el sellado en ``<ram>/talos-<uid>/<hash del perfil>/datos``. Al terminar la
  extracción escribe la marca ``.completo`` (fuera de ``datos``).
* **Cerrar** (Chromium ya cerrado): sella ``datos`` por trozos en ``.talos_profile.tmp``, ``fsync``, ``os.replace``
  y ``fsync`` de la carpeta; después borra la marca y, por último, la carpeta en RAM.

Recuperación si el proceso muere a mitad (``kill -9``):

* Durante la sesión o el sellado: en disco queda el sellado anterior entero (el reemplazo es atómico) y, como mucho,
  un ``.tmp`` con trozos cifrados que se borra al abrir. En el disco nunca hay nada en claro.
* La carpeta en RAM de un dueño muerto (lo sabemos porque tenemos su candado) se REUSA si tiene la marca: es el
  estado más nuevo, como el perfil en disco tras un corte sin sellado (Chromium se recupera de su propio corte). Sin
  la marca (murió extrayendo, o ya había empezado a borrarla) se descarta y se extrae de nuevo. Si la RAM se perdió
  (contenedor reiniciado), vuelve el estado del último cierre: se pierde lo hecho desde la última apertura. Si se
  borra con el perfil abierto, ``close`` falla y tampoco sella nada (nunca publica un perfil vacío encima).
* Antes de reusar se comprueba que la clave abre el sellado del disco: sin clave o con otra, error, como al abrir.
  La marca guarda el id del sellado que se extrajo: si el del disco es otro (un ``import_profile`` encima, o el
  dueño murió justo después de publicar el sellado nuevo), manda el disco y la RAM se descarta.

Re-sellar para otra carpeta (:func:`reseal_file`): cada trozo se autentica con el contexto de origen y se sella con
el del destino en un archivo nuevo; el claro (el tar comprimido) solo pasa por memoria, un trozo a la vez. Lo usan los
workers de ``run_concurrent`` (:func:`seed_copy`, sin candados: el sellado del disco siempre está entero) y
``talos.session.import_profile`` cuando el destino es otra carpeta.

Formato v1 de ``.talos_profile``: ``b"TSP1" | versión (1 B) | id del archivo (16 B, aleatorio)`` y luego trozos
``bandera (1 B: 1 = último) | largo (4 B) | blob de seal_aes``. Cada trozo lleva ~1 MiB de un tar comprimido con
zlib, sellado con propósito ``chromium-profile`` y contexto ``carpeta \\0 id del archivo \\0 índice \\0 bandera``: un
trozo de otra identidad, de otro archivo, fuera de orden o un final cortado no pasa la autenticación. La memoria es
la de un trozo, no la del perfil. Solo se archivan carpetas y archivos regulares (sin enlaces), con permisos 0700 y
0600 al extraer.

No entra al sellado (se descarta al cerrar): candados de Chromium, ``BrowserMetrics``, ``Crashpad`` y las cachés
regenerables (``Cache``, ``Code Cache``, ``GPUCache``, las de Dawn y de sombreadores). Las descargas de Chromium van
a ``<ram>/…/descargas`` (``downloads_path``; se borran al cerrar). Fuera de lo que cubre: lo que Chromium o Playwright
escriben en el temporal (la memoria compartida de Chromium y las trazas: hay un aviso si ``/tmp`` no es tmpfs, y en
Docker conviene montarlo así), la caché compartida
``resource_cache`` (solo guarda lo público), la RAM misma (tmpfs puede ir al swap) y quien controle el proceso en
marcha (lee la clave y la carpeta en RAM). Volver a un sellado viejo de la misma identidad (copiarlo encima) no se
detecta: un contador o una marca en el mismo volumen (``.talos.lock``, un archivo aparte, o dentro del sellado) los
copia igual quien copia el sellado viejo, y uno en la RAM se pierde al reiniciar el contenedor, que es cuando actúa
quien tiene el disco; haría falta un contador monótono fuera de su alcance (otro servicio, un TPM). En Windows no
cambia nada: DPAPI ya protege ``Cookies`` y ``seal_profile`` no hace nada allí (lo avisa).
"""
from __future__ import annotations

import errno
import hashlib
import io
import logging
import os
import re
import shutil
import stat
import tarfile
import threading
import time
import zlib
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from . import seal as S
from .metrics import get_logger, identity_label, log_kv
from .session_cookies import SessionFileError

SEALED_NAME = ".talos_profile"
_TMP = SEALED_NAME + ".tmp"
_MIGRANDO = SEALED_NAME + ".migrando"
_MAGIC = b"TSP1"
_VERSION = 1
_LARGO_ID = 16
_CABECERA = len(_MAGIC) + 1 + _LARGO_ID
_PROPOSITO = "chromium-profile"
TROZO = 1 << 20                       # bytes comprimidos por trozo sellado
_MAX_BLOB = 64 << 20                  # tope al leer el largo de un trozo (un archivo alterado no reserva GB)
NIVEL_ZLIB = 1                        # medido (bench/perfil_sellado.py, perfil de 3,06 MB con datos al azar): el
                                      # nivel 6 achica un 2 % más (1,67 frente a 1,71 MB) y sella 2,4 veces más lento
_MARCA = ".completo"
_MARCA_V = b"TSP1:"                   # contenido de la marca: esto + el id (hex) del sellado extraído ("" si no había)
_DATOS = "datos"
_DESCARGAS = "descargas"              # downloads_path de Chromium, en la RAM y fuera del sellado
_TRAZAS = "trazas"                    # traces_dir de Playwright (Config.trace), en la RAM y fuera del sellado
TRACE_SUFFIX = ".sealed"              # <label>_trace.zip.sealed: la traza de Config.trace con el perfil sellado
_CTX_TRAZA = "\0trace"                # atadura de una traza: ninguna carpeta de perfil lleva \0 en el nombre
ESPERA_MIGRACION_S = 30.0             # seed_copy: cuánto espera a que otro termine de migrar la base en claro
_RAM_MINIMA = 256 << 20               # menos libre que esto en la carpeta en RAM → aviso (Chromium escribe ahí)

# Lo que no se sella: candados de Chromium y lo regenerable. Raíz del user-data-dir y dentro de Default/Profile N.
_FUERA_RAIZ = frozenset({"SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "BrowserMetrics",
                         "Crashpad", "ShaderCache", "GrShaderCache", "GraphiteDawnCache", "component_crx_cache",
                         "extensions_crx_cache", "TalosResourceCache"})
_FUERA_SUB = frozenset({"Cache", "Code Cache", "GPUCache", "DawnCache", "DawnWebGPUCache", "DawnGraphiteCache",
                        "GPUPersistentCache"})


def _log():
    return get_logger("talos.sealedprofile")


class SealedProfileError(SessionFileError):
    """El perfil sellado no se pudo abrir, sellar o migrar. El mensaje dice la causa, nunca contenido ni la clave."""


# ---- cuándo aplica ---------------------------------------------------------------------------------------------------
_AVISO_WINDOWS = threading.Event()


def applies(config: Any) -> bool:
    """¿Hay que sellar el perfil? ``Config.seal_profile`` y fuera de Windows. En Windows (DPAPI ya protege
    ``Cookies``) no cambia nada: un aviso por proceso."""
    if not getattr(config, "seal_profile", False):
        return False
    if S.has_dpapi():
        if not _AVISO_WINDOWS.is_set():
            _AVISO_WINDOWS.set()
            log_kv(_log(), logging.WARNING, "seal_profile_not_applied", reason="windows_dpapi")
        return False
    return True


def refuse_if_sealed(profile_dir: "str | Path", identity: str) -> None:
    """Abrir SIN sellado un perfil que está sellado crearía uno vacío en claro a su lado y la cuenta perdería la sesión
    sin aviso: se niega con un error claro."""
    if (Path(profile_dir) / SEALED_NAME).exists():
        raise SealedProfileError(f"el perfil de la identidad {identity_label(identity)!r} está sellado: ábralo con "
                                 "Config(seal_profile=True) y su clave de sellado (fuera de Windows)")


def open_for(config: Any, profile_dir: "str | Path", identity: str) -> "Optional[SealedProfile]":
    """Lo llama :meth:`talos.browser.TalosBrowser.context` con el candado del perfil tomado: el perfil sellado ya
    abierto en RAM, o ``None`` si no aplica (y entonces se niega a abrir en claro uno sellado)."""
    if not applies(config):
        refuse_if_sealed(profile_dir, identity)
        return None
    sp = SealedProfile(profile_dir, identity=identity, key=getattr(config, "seal_key", None),
                       ram_dir=getattr(config, "seal_profile_dir", None))
    sp.open()
    return sp


def data_dir_for(config: Any, profile_dir: "str | Path") -> Path:
    """El ``--user-data-dir`` que verá Chromium para ``profile_dir`` (sin crear nada): la carpeta en RAM si se sella,
    si no el propio perfil. Sirve, p. ej., para el marcador del watchdog del runner."""
    if not applies(config):
        return Path(profile_dir)
    return _raiz_por_perfil(_ram_base(getattr(config, "seal_profile_dir", None)), Path(profile_dir)) / _DATOS


# ---- carpeta en RAM ----------------------------------------------------------------------------------------------------
def _desescapar(campo: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), campo)


def fs_type(path: "str | Path", mountinfo: Optional[str] = None) -> Optional[str]:
    """Tipo de sistema de archivos de ``path`` según ``/proc/self/mountinfo`` (``tmpfs``, ``ext4``…); ``None`` si
    no se sabe (otro SO). ``mountinfo`` = ese texto ya leído (pruebas)."""
    txt = mountinfo
    if txt is None:
        try:
            txt = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    real = os.path.realpath(str(path)) if mountinfo is None else str(path)
    mejor, tipo = -1, None
    for linea in txt.splitlines():
        izq, sep, der = linea.partition(" - ")
        campos = izq.split()
        if not sep or len(campos) < 5 or not der.split():
            continue
        mp = _desescapar(campos[4])
        dentro = mp == "/" or real == mp or real.startswith(mp.rstrip("/") + "/")
        if dentro and len(mp) >= mejor:
            mejor, tipo = len(mp), der.split()[0]
    return tipo


def _es_ram(path: "str | Path") -> Optional[bool]:
    t = fs_type(path)
    return None if t is None else t in ("tmpfs", "ramfs")


def _ram_base(explicita: Any) -> Path:
    """La carpeta en RAM donde vive el claro. Explícita (``Config.seal_profile_dir``): se usa (con aviso si no es
    tmpfs). Por defecto: ``/dev/shm`` y si no ``$XDG_RUNTIME_DIR``, solo si son tmpfs. Ninguna → error claro: nunca
    se cae al disco en silencio."""
    if explicita:
        return Path(explicita)
    for cand in ("/dev/shm", os.environ.get("XDG_RUNTIME_DIR", "")):
        if cand and os.path.isdir(cand) and os.access(cand, os.W_OK | os.X_OK) and _es_ram(cand):
            return Path(cand)
    raise SealedProfileError("seal_profile: no hay carpeta en RAM (tmpfs) para el perfil abierto (/dev/shm o "
                             "$XDG_RUNTIME_DIR); indique una con Config.seal_profile_dir")


_AVISADAS: set = set()              # carpetas explícitas que no son tmpfs, ya avisadas (un aviso por proceso)
_AVISO_TMP = threading.Event()


def _avisar_tmp_en_disco(tmp: Optional[str] = None) -> bool:
    """Un aviso por proceso si el temporal (``$TMPDIR`` o ``/tmp``) no es tmpfs: Playwright pone las descargas de
    Chromium en la RAM (``downloads_path``), pero Chromium sigue creando ahí su memoria compartida (Playwright le pasa
    ``--disable-dev-shm-usage``: medido, 181 mapeos de ``/tmp/.org.chromium.Chromium.* (deleted)`` en ext4 con
    ``seal_profile``) y Playwright, sus trazas. En Docker: montar ``/tmp`` como tmpfs. Devuelve si avisó."""
    if _AVISO_TMP.is_set():
        return False
    import tempfile
    ruta = tmp if tmp is not None else tempfile.gettempdir()
    if _es_ram(ruta) is not False:                    # tmpfs, o no se sabe (otro SO): sin aviso
        return False
    _AVISO_TMP.set()
    log_kv(_log(), logging.WARNING, "seal_profile_tmp_on_disk", path=ruta,
           reason="Chromium pone su memoria compartida en el temporal; montarlo como tmpfs (Docker: tmpfs /tmp)")
    return True


def _uid() -> str:
    getuid = getattr(os, "getuid", None)
    return str(getuid()) if getuid else "".join(c for c in os.environ.get("USERNAME", "u") if c.isalnum()) or "u"


def _raiz_por_perfil(base: Path, prof: Path) -> Path:
    clave = os.path.normcase(os.path.abspath(str(prof))).encode("utf-8", "surrogatepass")
    return base / f"talos-{_uid()}" / hashlib.sha256(clave).hexdigest()[:24]


def _raiz_propia(base: Path) -> Path:
    """``<base>/talos-<uid>``: carpeta 0700, nuestra y no un enlace (``/dev/shm`` es de todos: otro usuario podría
    haberla creado antes o dejar un enlace)."""
    if not base.is_dir():
        if os.path.lexists(str(base)):
            raise SealedProfileError(f"seal_profile_dir no es una carpeta: {base}")
        base.mkdir(parents=True, mode=0o700, exist_ok=True)
    if _es_ram(base) is False and str(base) not in _AVISADAS:
        _AVISADAS.add(str(base))
        log_kv(_log(), logging.WARNING, "seal_profile_dir_not_ram", path=str(base))
    raiz = base / f"talos-{_uid()}"
    try:
        os.mkdir(str(raiz), 0o700)
    except FileExistsError:
        pass
    st = os.lstat(str(raiz))
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise SealedProfileError(f"{raiz} no es una carpeta propia (¿un enlace?): no se abre ahí el perfil")
    getuid = getattr(os, "getuid", None)
    if getuid is not None:
        if st.st_uid != getuid():
            raise SealedProfileError(f"{raiz} es de otro usuario: no se abre ahí el perfil")
        if st.st_mode & 0o077:
            os.chmod(str(raiz), 0o700)
    return raiz


# ---- archivo sellado por trozos --------------------------------------------------------------------------------------
def _contexto(base: str, archivo_id: bytes, i: int, ultimo: bool) -> str:
    return f"{base}\0{archivo_id.hex()}\0{i}\0{1 if ultimo else 0}"


class _Escritor(io.RawIOBase):
    """Recibe el tar, lo comprime y escribe trozos sellados de ~``TROZO`` bytes: memoria acotada a un trozo."""

    def __init__(self, f, key: "S.SealKey", contexto: str, *, trozo: int = TROZO, nivel: int = NIVEL_ZLIB):
        super().__init__()
        self._f, self._key, self._ctx, self._trozo = f, key, contexto, max(1, int(trozo))
        self._id = os.urandom(_LARGO_ID)
        self._z = zlib.compressobj(nivel)
        self._buf = bytearray()
        self._i = 0
        self.claro = 0
        self.sellado = _CABECERA
        f.write(_MAGIC + bytes([_VERSION]) + self._id)

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        n = len(b)
        self.claro += n
        self._buf += self._z.compress(bytes(b))
        while len(self._buf) >= self._trozo:
            self._emitir(bytes(self._buf[:self._trozo]), False)
            del self._buf[:self._trozo]
        return n

    def terminar(self) -> None:
        self._buf += self._z.flush()
        while len(self._buf) > self._trozo:
            self._emitir(bytes(self._buf[:self._trozo]), False)
            del self._buf[:self._trozo]
        self._emitir(bytes(self._buf), True)
        self._buf.clear()

    def _emitir(self, datos: bytes, ultimo: bool) -> None:
        blob = S.seal_aes(datos, self._key, purpose=_PROPOSITO, context=_contexto(self._ctx, self._id, self._i, ultimo))
        self._f.write(bytes([1 if ultimo else 0]) + len(blob).to_bytes(4, "big") + blob)
        self.sellado += 5 + len(blob)
        self._i += 1


class _Lector(io.RawIOBase):
    """Lee trozos sellados en orden, los autentica y devuelve el tar descomprimido (memoria: un trozo)."""

    def __init__(self, f, key: "Optional[S.SealKey]", contexto: str):
        super().__init__()
        self._f, self._key, self._ctx = f, key, contexto
        cab = f.read(_CABECERA)
        if len(cab) < _CABECERA or not cab.startswith(_MAGIC):
            raise SealedProfileError("no es un perfil sellado de Talos (o está truncado)")
        if cab[len(_MAGIC)] != _VERSION:
            raise SealedProfileError(f"versión de perfil sellado no admitida ({cab[len(_MAGIC)]})")
        self._id = cab[len(_MAGIC) + 1:]
        self._z = zlib.decompressobj()
        self._buf = bytearray()
        self._pos = 0
        self._i = 0
        self._fin = False

    def readable(self) -> bool:
        return True

    def _trozo(self) -> Optional[bytes]:
        if self._fin:
            return None
        enc = self._f.read(5)
        if len(enc) < 5:
            raise SealedProfileError("perfil sellado truncado (falta el último trozo)")
        bandera, largo = enc[0], int.from_bytes(enc[1:5], "big")
        if bandera not in (0, 1) or largo > _MAX_BLOB:
            raise SealedProfileError(f"perfil sellado alterado (trozo {self._i})")
        blob = self._f.read(largo)
        if len(blob) < largo:
            raise SealedProfileError("perfil sellado truncado (trozo incompleto)")
        try:
            claro = S.open_aes(blob, self._key, purpose=_PROPOSITO,
                               context=_contexto(self._ctx, self._id, self._i, bandera == 1))
        except SessionFileError as exc:
            if self._i == 0:                  # sin clave, otra clave, otra identidad: la causa de seal tal cual
                raise SealedProfileError(f"perfil sellado: {exc}") from None
            raise SealedProfileError(f"perfil sellado alterado o truncado (trozo {self._i})") from None
        self._i += 1
        self._fin = bandera == 1
        return claro

    def _rellenar(self) -> bool:
        while True:
            if self._z.unconsumed_tail:
                out = self._z.decompress(self._z.unconsumed_tail, TROZO)
            else:
                claro = self._trozo()
                if claro is None:
                    return False
                if self._z.eof:
                    if claro:
                        raise SealedProfileError("perfil sellado alterado (datos tras el final)")
                    continue
                out = self._z.decompress(claro, TROZO)
            if self._z.unused_data:
                raise SealedProfileError("perfil sellado alterado (datos tras el final)")
            if out:
                self._buf = bytearray(out)
                self._pos = 0
                return True

    def readinto(self, b) -> int:
        if self._pos >= len(self._buf) and not self._rellenar():
            return 0
        n = min(len(b), len(self._buf) - self._pos)
        b[:n] = self._buf[self._pos:self._pos + n]
        self._pos += n
        return n

    def terminar(self) -> None:
        """Consume hasta el último trozo y exige el final exacto: sin él, el archivo se cortó."""
        while self._rellenar():
            self._pos = len(self._buf)
        if not self._fin or not self._z.eof:
            raise SealedProfileError("perfil sellado truncado (falta el final)")
        if self._f.read(1):
            raise SealedProfileError("perfil sellado alterado (datos tras el último trozo)")


def _excluido(partes: tuple) -> bool:
    if partes[0].startswith(".talos"):           # archivos propios de Talos (candado, cola, sesión, el sellado)
        return True
    if len(partes) == 1:
        return partes[0] in _FUERA_RAIZ
    return (len(partes) == 2 and partes[1] in _FUERA_SUB
            and (partes[0] == "Default" or partes[0].startswith("Profile ")))


def _recorrer(raiz: Path, rel: tuple = ()):
    """(partes, ruta, es_carpeta) de lo que se sella, en orden estable; sin enlaces, sockets ni FIFOs."""
    try:
        entradas = sorted(os.scandir(str(raiz.joinpath(*rel)) if rel else str(raiz)), key=lambda e: e.name)
    except FileNotFoundError:
        return
    for e in entradas:
        partes = rel + (e.name,)
        if _excluido(partes):
            continue
        if e.is_dir(follow_symlinks=False):
            yield partes, Path(e.path), True
            yield from _recorrer(raiz, partes)
        elif e.is_file(follow_symlinks=False):
            yield partes, Path(e.path), False


def seal_dir(src: "str | Path", dst: "str | Path", key: "S.SealKey", context: str, *, trozo: int = TROZO,
             nivel: int = NIVEL_ZLIB) -> dict:
    """Sella la carpeta ``src`` en el archivo ``dst`` (lo crea 0600 y le hace ``fsync``; NO lo publica: eso es el
    ``os.replace`` del llamador). Devuelve ``{"files", "bytes_plain", "bytes_sealed"}``."""
    src = Path(src)
    n = 0
    fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        w = _Escritor(f, key, context, trozo=trozo, nivel=nivel)
        with tarfile.open(fileobj=w, mode="w|", format=tarfile.PAX_FORMAT, encoding="utf-8",
                          errors="surrogateescape") as tar:
            for partes, ruta, carpeta in _recorrer(src):
                ti = tarfile.TarInfo("/".join(partes))
                ti.uid = ti.gid = 0
                ti.uname = ti.gname = ""
                if carpeta:
                    ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o700, int(os.stat(str(ruta)).st_mtime)
                    tar.addfile(ti)
                    continue
                with open(ruta, "rb") as fi:
                    st = os.fstat(fi.fileno())
                    ti.type, ti.mode, ti.size, ti.mtime = tarfile.REGTYPE, 0o600, st.st_size, int(st.st_mtime)
                    tar.addfile(ti, fi)
                n += 1
        w.terminar()
        f.flush()
        os.fsync(f.fileno())
    return {"files": n, "bytes_plain": w.claro, "bytes_sealed": w.sellado}


def _destino(raiz: Path, nombre: str) -> Path:
    p = PurePosixPath(nombre)
    partes = p.parts
    if (not partes or p.is_absolute() or any(x in ("", ".", "..") for x in partes)
            or any("\\" in x or "\0" in x or (os.name == "nt" and ":" in x) for x in partes)):
        raise SealedProfileError("perfil sellado con una ruta no admitida")
    return raiz.joinpath(*partes)


def open_dir(src: "str | Path", dst: "str | Path", key: "Optional[S.SealKey]", context: str) -> dict:
    """Extrae el perfil sellado ``src`` en la carpeta ``dst`` (ya creada y vacía). Cada trozo se autentica antes de
    usarse y se exige el final exacto; ante cualquier fallo lanza :class:`SealedProfileError` (y quien llama borra
    ``dst``). Devuelve ``{"files", "bytes_plain"}``."""
    dst = Path(dst)
    n = tam = 0
    with open(src, "rb") as f:
        r = _Lector(f, key, context)
        try:
            with tarfile.open(fileobj=r, mode="r|", encoding="utf-8", errors="surrogateescape") as tar:
                for m in tar:
                    dest = _destino(dst, m.name)
                    if m.isdir():
                        dest.mkdir(mode=0o700, parents=True, exist_ok=True)
                        continue
                    if not m.isreg():
                        raise SealedProfileError("perfil sellado con un miembro no admitido (solo archivos y carpetas)")
                    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                    with os.fdopen(fd, "wb") as fo:
                        shutil.copyfileobj(tar.extractfile(m), fo, 1 << 20)
                    try:
                        os.utime(str(dest), (m.mtime, m.mtime))
                    except OSError:
                        pass
                    n += 1
                    tam += m.size
            r.terminar()
        except tarfile.TarError as exc:
            raise SealedProfileError(f"perfil sellado ilegible ({type(exc).__name__})") from None
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise SealedProfileError(f"sin espacio en la carpeta en RAM para abrir el perfil ({dst})") from None
            raise
    return {"files": n, "bytes_plain": tam}


def seal_file(src: "str | Path", dst: "str | Path", key: "S.SealKey", context: str) -> dict:
    """Sella el archivo ``src`` (por trozos, como el perfil) y lo publica en ``dst`` de forma atómica (``.tmp``,
    ``fsync``, ``os.replace``). Si falla, ``dst`` no cambia y el ``.tmp`` (solo trozos cifrados) se borra. El ``.tmp``
    es de esta llamada: dos trazas con la misma etiqueta a la vez no escriben el mismo temporal (gana la última)."""
    dst = Path(dst)
    tmp = dst.with_name(f"{dst.name}.{os.getpid()}-{os.urandom(6).hex()}.tmp")
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as fo, open(src, "rb") as fi:
            w = _Escritor(fo, key, context)
            shutil.copyfileobj(fi, w, TROZO)
            w.terminar()
            fo.flush()
            os.fsync(fo.fileno())
        _publicar(tmp, dst)
    except BaseException:
        _quitar(tmp)
        raise
    return {"bytes_plain": w.claro, "bytes_sealed": w.sellado}


def open_file(src: "str | Path", dst: "str | Path", key: "Optional[S.SealKey]", context: str) -> dict:
    """Abre un archivo de :func:`seal_file` en ``dst`` (0600; lo crea, no lo pisa). Cada trozo se autentica y se
    exige el final exacto; si falla, :class:`SealedProfileError` y ``dst`` se borra."""
    dst = Path(dst)
    with open(src, "rb") as fi:
        r = _Lector(fi, key, context)
        fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as fo:
                shutil.copyfileobj(r, fo, TROZO)
                r.terminar()
        except BaseException:
            _quitar(dst)
            raise
    return {"bytes_plain": dst.stat().st_size}


def open_trace(src: "str | Path", dst: "str | Path | None" = None, *, key: Any = None) -> Path:
    """Abre una traza de ``Config.trace`` grabada con el perfil sellado (``<label>_trace.zip.sealed``) en ``dst``
    (por defecto, la misma ruta sin ``.sealed``), lista para ``playwright show-trace``. ``key``: la clave de
    sellado (si no, ``TALOS_SEAL_KEY`` / ``TALOS_SEAL_KEY_FILE``). Sin clave, con otra o alterada: error claro y
    nada escrito. El ``.zip`` que deja está en claro: ábralo donde no importe (p. ej. una carpeta en RAM)."""
    src = Path(src)
    if dst is None:
        if not src.name.endswith(TRACE_SUFFIX):
            raise ValueError(f"open_trace: {src.name} no termina en {TRACE_SUFFIX}; indique dst")
        dst = src.with_name(src.name[:-len(TRACE_SUFFIX)])
    open_file(src, dst, S.resolve_key(key), _CTX_TRAZA)
    return Path(dst)


def _sellar_traza(src: "str | Path", dst: "str | Path", key: "S.SealKey", identity: Any) -> Path:
    dst = Path(dst)
    sellada = dst.with_name(dst.name + TRACE_SUFFIX)
    try:
        st = seal_file(src, sellada, key, _CTX_TRAZA)
    finally:
        _quitar(Path(src))                            # el claro de la RAM, se haya sellado o no
    log_kv(_log(), logging.INFO, "trace_sealed", identity=identity, path=sellada.name, **st)
    return sellada


class TraceSealer:
    """Lo que el navegador usa para sellar una traza cuando no hay un :class:`SealedProfile` abierto
    (``browser_model='shared'`` con ``seal_profile``): el ``.zip`` se escribe en ``<RAM>/talos-<uid>/trazas`` y se
    sella con la clave. Sin clave, :class:`~talos.seal.SealKeyError`; sin carpeta en RAM, :class:`SealedProfileError`
    (la traza se pierde, nunca queda en claro)."""

    def __init__(self, config: Any, identity: Optional[str] = None):
        k = S.resolve_key(getattr(config, "seal_key", None))
        if k is None:
            raise S.SealKeyError("seal_profile=True necesita una clave de sellado para la traza")
        self._key = k
        self.identity = identity
        self._raiz = _raiz_propia(_ram_base(getattr(config, "seal_profile_dir", None)))

    def traces_dir(self) -> Path:
        d = self._raiz / _TRAZAS
        try:
            os.mkdir(str(d), 0o700)
        except FileExistsError:
            pass
        return d

    def seal_trace(self, src: "str | Path", dst: "str | Path") -> Path:
        return _sellar_traza(src, dst, self._key, self.identity)


def check_key(src: "str | Path", key: "Optional[S.SealKey]", context: str) -> None:
    """¿La clave abre el sellado de esta identidad? Autentica solo el primer trozo; si no, el error de :func:`open_dir`."""
    with open(src, "rb") as f:
        _Lector(f, key, context)._trozo()


def _resellar(fi, fo, key: "S.SealKey", src_context: str, dst_context: str) -> dict:
    """Copia el perfil sellado de ``fi`` a ``fo`` cambiando su atadura: cada trozo se autentica con
    ``src_context`` y se sella con ``dst_context`` bajo un id de archivo nuevo. Ni se descomprime ni se extrae: el
    claro (el tar comprimido) solo pasa por memoria, un trozo a la vez."""
    r = _Lector(fi, key, src_context)
    w = _Escritor(fo, key, dst_context)
    while True:
        claro = r._trozo()
        if claro is None:
            break
        w._emitir(claro, r._fin)
    if fi.read(1):
        raise SealedProfileError("perfil sellado alterado (datos tras el último trozo)")
    return {"chunks": w._i, "bytes_sealed": w.sellado}


def reseal_file(src: "str | Path", dst: "str | Path", key: "S.SealKey", src_context: str, dst_context: str) -> dict:
    """Re-sella el perfil sellado ``src`` (de la carpeta ``src_context``) en ``dst``, atado a la carpeta
    ``dst_context``. Crea ``dst`` 0600 con ``fsync`` y NO lo publica (eso es el ``os.replace`` de quien llama). Sin
    clave, con otra, de otra identidad, alterado o truncado: :class:`SealedProfileError` (y ``dst`` se borra)."""
    with open(src, "rb") as fi:                       # sin origen (FileNotFoundError) no se crea el destino
        fd = os.open(str(dst), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as fo:
                st = _resellar(fi, fo, key, src_context, dst_context)
                fo.flush()
                os.fsync(fo.fileno())
        except BaseException:
            _quitar(Path(dst))
            raise
    return st


def _id_archivo(path: Path) -> bytes:
    """El id (16 B) de la cabecera del sellado; ``b""`` si no existe o no es un sellado de Talos."""
    try:
        with open(path, "rb") as f:
            cab = f.read(_CABECERA)
    except FileNotFoundError:
        return b""
    return cab[len(_MAGIC) + 1:] if len(cab) == _CABECERA and cab.startswith(_MAGIC) else b""


def _hay_claro(prof: Path) -> bool:
    """¿Hay en la carpeta del perfil algo que no es de Talos (un perfil de Chromium en claro)?"""
    try:
        return any(not p.name.startswith(".talos") for p in prof.iterdir())
    except FileNotFoundError:
        return False


def seed_copy(src_prof: "str | Path", dst_dir: "str | Path", dst_context: str, *, key: Any = None,
              wait_s: float = ESPERA_MIGRACION_S) -> Optional[dict]:
    """Siembra en ``dst_dir`` (carpeta nueva que quien llama publica con ``os.replace``) el perfil sellado de
    ``src_prof`` re-sellado para la carpeta ``dst_context``: así abre allí (copiado tal cual daría «otra identidad»)
    y el claro nunca toca el disco. Lo usan los workers de ``run_concurrent``. Devuelve las cifras, o ``None`` si la
    base no tiene nada que sembrar (el worker empieza de cero, como sin perfil base en disco).

    No toma ningún candado (ni el de la base ni el del destino), así que no puede haber interbloqueo, y el dueño de la
    base (el worker 0, que la abre sin espera por defecto) nunca la encuentra ocupada por una siembra:

    * Lo normal: ``.talos_profile`` siempre está entero (se publica con ``os.replace``; quien ya lo abrió sigue
      leyendo el archivo anterior), así que se re-sella sin candado. Es el estado del último cierre de la base: lo que
      la base tenga abierto en RAM en ese momento (o lo de un dueño muerto) no entra.
    * La base aún en claro (``seal_profile`` recién puesto): se sella su claro directo al destino; si mientras tanto
      alguien empezó a migrarla (apareció ``.migrando`` o el sellado), se descarta y se espera el sellado.
    * Una migración en curso (``.migrando`` sin sellado): se espera el sellado hasta ``wait_s``; si no llega, ``None``.

    Si la base tiene ``.talos_session`` sellado (cookies de sesión), viaja re-sellado también; el resto de lo de Talos
    (candado, cola, almacén de la cuenta) no."""
    k = S.resolve_key(key)
    if k is None:
        raise S.SealKeyError("seal_profile=True necesita una clave de sellado para sembrar el perfil del worker: "
                             "define TALOS_SEAL_KEY (base64 de 32 bytes), TALOS_SEAL_KEY_FILE o Config.seal_key")
    src_prof, dst_dir = Path(src_prof), Path(dst_dir)
    sellado, marca, destino = src_prof / SEALED_NAME, src_prof / _MIGRANDO, dst_dir / SEALED_NAME
    st: Optional[dict] = None
    if not sellado.exists() and not marca.exists() and _hay_claro(src_prof):
        try:
            st = dict(seal_dir(src_prof, destino, k, dst_context), source="plain")
        except BaseException:
            _quitar(destino)
            raise
        if sellado.exists() or marca.exists():       # se cruzó con la migración de la base: lo leído puede ir a medias
            _quitar(destino)
            st = None
    if st is None:
        limite = time.monotonic() + max(0.0, float(wait_s))
        while not sellado.exists() and marca.exists() and time.monotonic() < limite:
            time.sleep(0.05)
        try:
            st = dict(reseal_file(sellado, destino, k, src_prof.name, dst_context), source="sealed")
        except FileNotFoundError:
            return None                              # nada sellado que sembrar (base vacía o migración que no llegó)
    try:
        _resellar_sesion(src_prof, dst_dir, k, dst_context)
    except Exception as exc:  # noqa: BLE001 — las cookies de sesión son best-effort: sin ellas se re-inicia sesión
        log_kv(_log(), logging.WARNING, "profile_seal_seed_session_skipped", error=type(exc).__name__)
    log_kv(_log(), logging.INFO, "profile_seal_seeded", source=st["source"], bytes_sealed=st.get("bytes_sealed"))
    return st


def _resellar_sesion(src_prof: Path, dst_dir: Path, key: "S.SealKey", dst_context: str) -> bool:
    """``.talos_session`` (cookies de sesión) va atado a la carpeta del perfil como el sellado: si está sellado con
    AES, se re-sella para ``dst_context``; si no (en claro o DPAPI) no se copia, para no duplicar un claro."""
    from .session_cookies import _PROPOSITO as _P_SESION
    from .session_cookies import SESSION_FILE
    try:
        raw = (src_prof / SESSION_FILE).read_bytes()
    except FileNotFoundError:
        return False
    if not S.is_sealed(raw):
        return False
    blob = S.seal_aes(S.open_aes(raw, key, purpose=_P_SESION, context=src_prof.name), key, purpose=_P_SESION,
                      context=dst_context)
    fd = os.open(str(dst_dir / SESSION_FILE), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    return True


# ---- utilidades de disco ---------------------------------------------------------------------------------------------
def _fsync_carpeta(d: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# Windows: os.replace da PermissionError mientras otro hilo o proceso reemplaza el mismo destino (dos trazas con la
# misma etiqueta a la vez). Se reintenta por plazo, como Recipe.save.
_REPLACE_WAIT_S = 2.0


def _publicar(tmp: Path, dst: Path) -> None:
    from ._atomico import reemplazar
    reemplazar(str(tmp), str(dst), _REPLACE_WAIT_S)


def _quitar(p: Path) -> None:
    try:
        p.unlink()
    except FileNotFoundError:
        pass


def _borrar(p: Path) -> None:
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(str(p))
    else:
        _quitar(p)


# ---- el perfil -------------------------------------------------------------------------------------------------------
class SealedProfile:
    """Perfil de Chromium de una identidad, sellado en disco y abierto en RAM. Usar con el candado del perfil tomado::

        sp = SealedProfile(perfil, identity="a", key=clave)    # SealKeyError sin clave
        datos = sp.open()          # el --user-data-dir para Chromium (en RAM)
        ...                        # Chromium abierto y cerrado
        sp.close()                 # sella y borra el claro de la RAM
    """

    def __init__(self, profile_dir: "str | Path", *, identity: Optional[str] = None, key: Any = None,
                 ram_dir: Any = None, chunk: int = TROZO):
        k = S.resolve_key(key)
        if k is None:
            raise S.SealKeyError("seal_profile=True necesita una clave de sellado: define TALOS_SEAL_KEY (base64 de "
                                 "32 bytes), TALOS_SEAL_KEY_FILE o Config.seal_key")
        self._key = k
        self.prof = Path(profile_dir)
        self.identity = identity if identity is not None else self.prof.name
        self.context = self.prof.name                      # misma atadura que .talos_session (carpeta del perfil)
        self.sealed_path = self.prof / SEALED_NAME
        self._base = _ram_base(ram_dir)
        self.root = _raiz_por_perfil(self._base, self.prof)
        self.dir = self.root / _DATOS
        self._chunk = chunk
        self._open = False
        self.stats: dict = {}

    def __repr__(self) -> str:
        return f"SealedProfile(identity={identity_label(self.identity)!r}, key={self._key.key_id}, open={self._open})"

    @property
    def is_open(self) -> bool:
        return self._open

    def downloads_dir(self) -> Path:
        """Carpeta de las descargas de Chromium (``downloads_path``) mientras el perfil está abierto: en la RAM, junto
        a ``datos`` y fuera de él (no entra al sellado), 0700, y se borra con la carpeta en RAM al cerrar. Sin ella,
        Playwright las deja en su temporal (``/tmp/playwright-artifacts-*``, en el disco del contenedor), y si el
        driver muere a la fuerza (``kill_on_close``) quedan ahí en claro (medido en WSL)."""
        d = self.root / _DESCARGAS
        try:
            os.mkdir(str(d), 0o700)
        except FileExistsError:
            pass
        _avisar_tmp_en_disco()
        return d

    def traces_dir(self) -> Path:
        """Carpeta de las trazas de Playwright (``traces_dir``, ``Config.trace``) mientras el perfil está abierto: en
        la RAM, fuera de ``datos``, 0700; se borra con la carpeta en RAM al cerrar. Sin ella, Playwright graba la traza
        (capturas, DOM, cabeceras con ``Cookie``) en su temporal, en el disco."""
        d = self.root / _TRAZAS
        try:
            os.mkdir(str(d), 0o700)
        except FileExistsError:
            pass
        return d

    def seal_trace(self, src: "str | Path", dst: "str | Path") -> Path:
        """Sella la traza ``src`` (un ``.zip`` en :meth:`traces_dir`) en ``dst`` + ``.sealed`` con la clave de este
        perfil, borra ``src`` y devuelve la ruta sellada (:func:`open_trace` la abre)."""
        return _sellar_traza(src, dst, self._key, self.identity)

    # ---- abrir -------------------------------------------------------------------------------------------------------
    def open(self) -> Path:
        """Deja el perfil en claro en RAM y devuelve esa carpeta. Error claro (y nada tocado en disco) si la clave no
        abre el sellado o no es de esta identidad."""
        if self._open:
            return self.dir
        t0 = time.perf_counter()
        _raiz_propia(self._base)
        _quitar(self.prof / _TMP)                          # sellado que murió a mitad: solo trozos cifrados
        migrado = self._migrar()
        if (self.root.exists() and not migrado and (self.root / _MARCA).exists() and self.dir.is_dir()
                and self._ram_vigente()):
            if self.sealed_path.exists():
                check_key(self.sealed_path, self._key, self.context)
            self.stats = {"recovered": True}
            log_kv(_log(), logging.WARNING, "profile_seal_recovered", identity=self.identity)
        else:
            if os.path.lexists(str(self.root)):
                _borrar(self.root)                         # extracción a medias o carpeta de antes de migrar
            os.mkdir(str(self.root), 0o700)
            os.mkdir(str(self.dir), 0o700)
            try:
                aid = _id_archivo(self.sealed_path)
                st = (open_dir(self.sealed_path, self.dir, self._key, self.context)
                      if self.sealed_path.exists() else {"files": 0, "bytes_plain": 0})
                (self.root / _MARCA).write_bytes(_MARCA_V + aid.hex().encode("ascii"))
            except BaseException:
                shutil.rmtree(str(self.root), ignore_errors=True)
                raise
            self.stats = dict(st, recovered=False)
        self._open = True
        self.stats["open_s"] = round(time.perf_counter() - t0, 4)
        self._avisar_poca_ram()
        log_kv(_log(), logging.INFO, "profile_unsealed", identity=self.identity, **self.stats)
        return self.dir

    def _ram_vigente(self) -> bool:
        """¿La RAM de un dueño muerto sale del sellado que hay ahora en el disco? La marca guarda el id del sellado
        que se extrajo; si el del disco es otro (se importó otro encima, o el dueño murió tras publicar el sellado
        nuevo, que ya lleva lo de la RAM), manda el disco. Una marca vacía (de antes de guardar el id) se reusa."""
        try:
            marca = (self.root / _MARCA).read_bytes()
        except OSError:
            return False
        if not marca.startswith(_MARCA_V):
            return True
        if marca[len(_MARCA_V):] == _id_archivo(self.sealed_path).hex().encode("ascii"):
            return True
        log_kv(_log(), logging.WARNING, "profile_seal_ram_stale", identity=self.identity)
        return False

    def _avisar_poca_ram(self) -> None:
        try:
            v = os.statvfs(str(self.root))
            libre = v.f_bavail * v.f_frsize
        except (AttributeError, OSError):
            return
        if libre < _RAM_MINIMA:
            log_kv(_log(), logging.WARNING, "seal_profile_low_ram", identity=self.identity,
                   free_mb=round(libre / 2**20, 1))

    def _en_claro(self) -> list:
        """Lo que hay en el perfil de DISCO y no es de Talos: un perfil de Chromium en claro."""
        try:
            return sorted(p for p in self.prof.iterdir() if not p.name.startswith(".talos"))
        except FileNotFoundError:
            return []

    def _migrar(self) -> bool:
        """Perfil en claro en el disco y sin sellado → se sella y se borra el claro. Con la marca ``.migrando`` un
        corte a mitad se retoma: si el sellado ya se publicó, solo falta borrar el claro; si no, se repite."""
        marca = self.prof / _MIGRANDO
        claro = self._en_claro()
        if not marca.exists():
            if not claro:
                return False
            if self.sealed_path.exists():
                raise SealedProfileError(
                    f"el perfil de la identidad {identity_label(self.identity)!r} tiene datos en claro junto al sellado "
                    "(¿se abrió sin seal_profile?): no se mezclan; mueva o borre esos datos (o el sellado) y vuelva a abrir")
            marca.write_bytes(b"")
            _fsync_carpeta(self.prof)
        t0 = time.perf_counter()
        st: dict = {}
        if not self.sealed_path.exists():
            tmp = self.prof / _TMP
            try:
                st = seal_dir(self.prof, tmp, self._key, self.context, trozo=self._chunk)
                os.replace(str(tmp), str(self.sealed_path))
                _fsync_carpeta(self.prof)
            except BaseException:
                _quitar(tmp)
                raise
        for p in claro:
            _borrar(p)
        _quitar(marca)
        _fsync_carpeta(self.prof)
        log_kv(_log(), logging.WARNING, "profile_seal_migrated", identity=self.identity,
               files=st.get("files", 0), seconds=round(time.perf_counter() - t0, 3))
        return True

    # ---- cerrar ------------------------------------------------------------------------------------------------------
    def close(self) -> dict:
        """Sella la carpeta en RAM (Chromium ya cerrado), la publica atómica y borra el claro. Si falla, el sellado
        anterior queda intacto y el claro queda SOLO en RAM, con su marca, para recuperarlo al reabrir."""
        if not self._open:
            return {}
        self._open = False
        t0 = time.perf_counter()
        if not self.dir.is_dir() or not (self.root / _MARCA).is_file():
            # La carpeta en RAM se borró con el perfil abierto (RemoveIPC de systemd-logind en /dev/shm, el
            # $XDG_RUNTIME_DIR que se borra al salir la última sesión, una limpieza a mano): sellarla publicaría un
            # perfil VACÍO encima del bueno y la cuenta perdería su sesión sin aviso. Lo que quede (la marca sin
            # ``datos``) se borra: la siguiente apertura extrae el sellado anterior en vez de «recuperar» la nada.
            _quitar(self.root / _MARCA)
            shutil.rmtree(str(self.root), ignore_errors=True)
            raise SealedProfileError("la carpeta en RAM del perfil desapareció mientras estaba abierto: no se sella y "
                                     "queda el sellado anterior (se pierde lo de esta sesión)")
        tmp = self.prof / _TMP
        try:
            st = seal_dir(self.dir, tmp, self._key, self.context, trozo=self._chunk)
            os.replace(str(tmp), str(self.sealed_path))
            _fsync_carpeta(self.prof)
        except BaseException:
            _quitar(tmp)
            raise
        _quitar(self.root / _MARCA)        # primero la marca: una carpeta sin marca nunca se vuelve a sellar
        shutil.rmtree(str(self.root), ignore_errors=True)
        st["close_s"] = round(time.perf_counter() - t0, 4)
        log_kv(_log(), logging.INFO, "profile_sealed", identity=self.identity, **st)
        return st
