"""Provenance grado-tribunal: registro de evidencia encadenado por hash, firmado y verificable por un tercero.

Hoy cada consulta produce una :class:`talos.result.Evidence` (screenshot + HTML + sha256 + timestamp). Eso
prueba QUÉ se vio y CUÁNDO, pero descansa en la buena fe del operador: nada impide borrar o alterar una prueba
a posteriori. Este módulo eleva la evidencia a **cadena de custodia demostrable**:

- **Encadenado por hash (append-only).** Cada entrada enlaza el hash de la anterior (estilo Merkle/blockchain).
  Alterar una entrada, quitar una del MEDIO o reordenar rompe el enlace ``prev`` de TODAS las siguientes →
  manipulación evidente. **Salvedad (cola):** como los enlaces van hacia ATRÁS, borrar las ÚLTIMAS N entradas
  NO rompe ningún eslabón — una cadena truncada por la cola sigue verificando como íntegra. Para detectar ese
  truncado/vaciado hace falta un ANCLA EXTERNA (``expected_count``/``expected_head`` en :func:`verify_chain`,
  p.ej. de un checkpoint firmado aparte); sin ella, el verificador no puede afirmar que la cola está completa.
- **Firmado (Ed25519).** Cada entrada se firma con la clave privada del operador. Un tercero —un juez, un
  auditor— verifica con la clave PÚBLICA que la entrada es auténtica y no fue tocada, **sin tener que confiar
  en quien la produjo**. La clave privada nunca sale del operador.
- **Verificable sin red.** :func:`verify_chain` recomputa hashes y firmas de forma local y determinista.

Es el foso que un servicio hospedado (Kitesurf, Firecrawl) NO puede ofrecer: al correr en infraestructura de un
tercero, ese tercero queda en medio de la cadena de custodia y la rompe. Talos corre en la infra del cliente.

Sellado de tiempo RFC 3161 (opt-in, extra ``[tsa]``, :mod:`talos.tsa`): cada ``tsa_every`` entradas, o a pedido
(:meth:`EvidenceLedger.timestamp`), se pide a una TSA un token sobre el ``entry_hash`` de la cabeza y se guarda como
una ENTRADA DE SELLO más de la cadena (``meta={"tsa": {...}}``), encadenada y firmada como las demás. Va como
entrada propia y no como campo de la entrada sellada porque el token se pide DESPUÉS de escribirla: meterlo en ella
cambiaría su hash (y reescribir la línea rompería el append-only y el caché de :meth:`EvidenceLedger._refresh`).
Un token ancla la entrada sellada y, por los enlaces ``prev``, toda la cadena anterior; lo posterior queda sin
fecha hasta el próximo sello. :func:`verify_file` con ``tsa_roots=`` lo comprueba y dice hasta qué entrada llega.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Tuple

from ._rutas import resolver
from .errors import TalosError

# Tope defensivo al VERIFICAR (verify_file): un tercero/juez verifica evidencia producida por un operador
# POSIBLEMENTE adversario; un ledger.jsonl gigante no debe agotar la memoria del verificador antes de reportar.
_MAX_VERIFY_BYTES = 256 * 1024 * 1024        # 256 MB de JSONL (millones de entradas) — muy holgado, corta el abuso

# Locks por-ARCHIVO (keyed por ruta resuelta): serializan los append de VARIOS EvidenceLedger que escriben el
# MISMO archivo dentro de un proceso (p.ej. N workers de ParallelBatch, un-Talos-por-hilo → N ledgers, un archivo).
# Sin esto, dos hilos calculan prev/seq desde su vista en memoria rancia y duplican el eslabón (cadena inválida).
#
# WeakValueDictionary (no dict normal): la entrada del lock se EVICTA sola cuando ningún EvidenceLedger vivo lo
# referencia, así el registro no crece sin cota en un proceso de larga vida que abre ledgers para muchas rutas
# distintas (p.ej. un registro por identidad/fecha). Cada instancia guarda una referencia FUERTE en ``self._lock``,
# de modo que dos EvidenceLedger VIVOS de la misma ruta comparten el MISMO lock (la serialización se preserva) y la
# clave desaparece solo cuando ambos mueren.
_FILE_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
_FILE_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    # Normalización ÚNICA e incondicional: ``resolve()`` (strict=False sobre rutas inexistentes desde Py3.6) resuelve
    # symlinks y '..' para relativas Y absolutas. Antes se usaba ``absolute()`` para relativas (sin resolver), así que
    # dos EvidenceLedger que apuntaban al MISMO archivo por strings distintos ('ledger.jsonl' vs 'sub/../ledger.jsonl'
    # o un cwd con un componente symlink) obtenían locks DISTINTOS → los append no se excluían → eslabones duplicados.
    # ``normcase`` ADEMÁS colapsa el CASING y los separadores en Windows (FS case-insensitive, el entorno objetivo):
    # sobre una ruta aún INEXISTENTE ``resolve()`` preserva el casing dado, así que 'ledger.jsonl' vs 'LEDGER.JSONL'
    # (el MISMO archivo en NTFS) daban claves —y locks— distintos y los append concurrentes se entrelazaban
    # (entradas perdidas, 'prev' roto). En POSIX ``normcase`` es un no-op: no cambia nada allí.
    key = os.path.normcase(str(resolver(path)))
    with _FILE_LOCKS_GUARD:
        lk = _FILE_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _FILE_LOCKS[key] = lk        # la ref fuerte la mantiene el caller (EvidenceLedger._lock); aquí solo se indexa
        return lk


# Bytes del final de lo ya parseado que cada ``append`` relee y compara con lo que vio la última vez: prueban que lo
# cacheado sigue en su sitio (nadie truncó ni reescribió el archivo) sin releerlo entero. Va por CONTENIDO y no por
# ``mtime``: en NTFS la marca depende del tic del reloj y de cuándo se actualiza, y una reescritura del mismo tamaño
# dentro del mismo tic sería indistinguible por ``stat``. 4 KiB ≈ las ~9 últimas entradas (≈450 B cada una).
_TAIL_SIG_BYTES = 4096

# Separadores de línea al RELEER el registro (ver ``EvidenceLedger._parse``).
_SEPARADORES = re.compile(rb"[\n\r\x0b\x0c\x1c\x1d\x1e]")


# Candados de SELLADO por archivo (mismo patrón que ``_FILE_LOCKS``): evitan que dos EvidenceLedger del mismo
# archivo en un proceso pidan a la vez el sello que toca (dos tokens para la misma cola). Entre procesos no hay
# candado: el peor caso es un sello de más, que no rompe nada.
_TSA_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()


def _tsa_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(str(resolver(path)))
    with _FILE_LOCKS_GUARD:
        lk = _TSA_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _TSA_LOCKS[key] = lk
        return lk


def is_timestamp_entry(entry) -> bool:
    """¿Es una entrada de sello de tiempo (``meta={"tsa": {...}}``)? (El token, o el intento fallido.)"""
    meta = entry.get("meta") if isinstance(entry, dict) else None
    return isinstance(meta, dict) and isinstance(meta.get("tsa"), dict) and "stamped" in meta["tsa"]


def _abrir_sin_crear(path, flags):
    """``opener`` de ``open(..., "a+b")`` que NO crea el archivo (FileNotFoundError si no existe)."""
    return os.open(path, flags & ~os.O_CREAT)


GENESIS = ""                       # ``prev`` de la primera entrada (no hay anterior)
ALG_SIGNED = "sha256+ed25519"
ALG_UNSIGNED = "sha256"

# Campos que componen el CONTENIDO firmado/hasheado de una entrada (en orden estable). ``entry_hash`` y
# ``signature`` se derivan de ellos y NO forman parte del canónico.
_CONTENT_KEYS = ("seq", "captured_at", "url", "sha256", "meta", "prev", "alg")


class ProvenanceError(TalosError, Exception):
    """Clave inválida, dependencia ausente o entrada malformada."""


# --------------------------------------------------------------------------
# canónico / hash
# --------------------------------------------------------------------------
def _canonical(content: dict) -> bytes:
    """Serialización determinista del contenido de una entrada (claves ordenadas, sin espacios). Es lo que se
    hashea y se firma: dos entradas con el mismo contenido dan EXACTAMENTE los mismos bytes."""
    payload = {k: content.get(k) for k in _CONTENT_KEYS}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str).encode("utf-8")


def _entry_hash(content: dict) -> str:
    return hashlib.sha256(_canonical(content)).hexdigest()


# --------------------------------------------------------------------------
# claves (Ed25519) — la privada NUNCA se distribuye
# --------------------------------------------------------------------------
def generate_keypair() -> Tuple[bytes, str]:
    """Crea un par Ed25519 para firmar evidencia. Devuelve ``(private_pem, public_b64)``.

    ``private_pem`` (PKCS8, sin cifrar) se guarda en un lugar seguro del operador; ``public_b64`` (32 bytes en
    base64) se publica/entrega para que cualquiera verifique. Perder la privada = no poder firmar nueva
    evidencia (la ya firmada sigue verificándose). Filtrarla = alguien más puede firmar evidencia falsa."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as e:  # pragma: no cover
        raise ProvenanceError(f"falta la dependencia 'cryptography': {e}") from e
    priv = Ed25519PrivateKey.generate()
    pem = priv.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())
    pub_b64 = base64.b64encode(priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode("ascii")
    return pem, pub_b64


def _load_private(private_pem: bytes):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = serialization.load_pem_private_key(private_pem, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ProvenanceError("la clave privada no es Ed25519")
    return key


def _sign(private_pem: bytes, canonical: bytes) -> str:
    return base64.b64encode(_load_private(private_pem).sign(canonical)).decode("ascii")


def _verify_sig(public_b64: str, canonical: bytes, signature_b64: str) -> bool:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as e:  # pragma: no cover
        raise ProvenanceError(f"falta la dependencia 'cryptography': {e}") from e
    try:
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_b64))
        pub.verify(base64.b64decode(signature_b64), canonical)
        return True
    except Exception:  # noqa: BLE001 — firma inválida / clave mal formada / etc. → no verifica
        return False


# --------------------------------------------------------------------------
# el registro (JSONL append-only)
# --------------------------------------------------------------------------
class EvidenceLedger:
    """Registro de evidencia encadenado por hash, persistido como JSONL append-only (una entrada por línea).

    Ser JSONL —datos, no binario opaco— es a propósito: el registro es inspeccionable, versionable y
    verificable con herramientas estándar, en la misma línea que la receta-como-datos y el diario.

    Escritores: los ``EvidenceLedger`` de un mismo PROCESO que comparten el archivo (N hilos, un Talos por hilo) se
    serializan con un candado por archivo (``_lock_for``, solo entre hilos). Entre PROCESOS no hay candado: un
    escritor de otro proceso que escriba ENTRE dos append se ve (el caché lo detecta y lee su cola), pero dos
    procesos escribiendo A LA VEZ pueden duplicar el eslabón. Para eso, un registro por identidad/proceso.
    """

    def __init__(self, path: "str | Path", *, private_pem: Optional[bytes] = None,
                 tsa_url: Optional[str] = None, tsa_every: int = 0, tsa_timeout: float = 10.0,
                 tsa_requester=None, tsa_proxy: Optional[str] = None, tsa_require_proxy: bool = False):
        """``tsa_url`` (opt-in; ``None`` = sin sellado de tiempo, idéntico a antes): TSA RFC 3161 para
        :meth:`timestamp`. ``tsa_every`` > 0 además sella SOLO cada tantas entradas de evidencia (dentro de
        :meth:`append`, que no lanza aunque la TSA falle). La petición sale por el egreso de Talos
        (:func:`talos.http.make_requester` con ``tsa_proxy``/``tsa_require_proxy``) salvo que se pase
        ``tsa_requester``. Con ``tsa_url`` y sin el extra ``[tsa]`` → :class:`talos.tsa.TimestampUnavailableError`."""
        self.path = Path(path)
        self.private_pem = private_pem
        self.tsa_url = tsa_url or None
        self.tsa_every = max(0, int(tsa_every or 0))
        self.tsa_timeout = float(tsa_timeout)
        self._tsa_requester = tsa_requester
        self._tsa_egreso = (tsa_proxy, bool(tsa_require_proxy))
        if self.tsa_url:
            from .tsa import require
            require()                         # sin el extra: falla AQUÍ, con el mensaje de cómo instalarlo
        self._lock = _lock_for(self.path)     # serializa append entre EvidenceLedger que comparten este archivo
        # Caché mínima de lo ya parseado, para no releer el archivo entero en cada append: en memoria solo la
        # cuenta, la última entrada (la cabeza) y el índice del último sello de tiempo (RAM constante; ``entries()``
        # lee del disco). Lo demás vive en el archivo.
        self._lc: Optional[dict] = None       # la última entrada confirmada (la cabeza que se sella con la TSA)
        self._tsc = -1                        # índice de la última entrada de sello entre las confirmadas
        self._prov: List[dict] = []           # entradas del fragmento final sin salto de línea (normalmente ninguna)
        self._ncommitted = 0                  # entradas de líneas TERMINADAS en '\n'; las demás son provisionales
        self._off = 0                         # byte justo tras el último '\n' parseado (lo anterior no se relee)
        self._sig = b""                       # los últimos bytes antes de ``_off`` (≤ _TAIL_SIG_BYTES), para validar
        self._end = 0                         # tamaño del archivo que se vio al parsear
        self._fid: Optional[tuple] = None     # (st_dev, st_ino) del archivo parseado; None = sin caché válido
        with self._lock:
            try:
                with open(self.path, "rb") as fh:
                    self._refresh(fh)
            except (FileNotFoundError, NotADirectoryError):
                pass                          # no existe aún: registro vacío (no se crea hasta el primer append)

    @staticmethod
    def _parse(data: bytes) -> List[dict]:
        """Entradas de la cadena contenidas en ``data`` (JSONL).

        Corta las líneas en los mismos separadores ASCII que antes (``read_text`` + ``str.splitlines()``: '\\n',
        '\\r' suelto, '\\r\\n', \\v, \\f, \\x1c-\\x1e), byte a byte —ninguno forma parte de una secuencia UTF-8
        multibyte—, así que parsear por trozos cortados tras un '\\n' da lo mismo que parsear el archivo entero.
        NO corta en U+0085/U+2028/U+2029 (``splitlines`` sí lo hacía): ``json.dumps(ensure_ascii=False)`` los deja
        crudos dentro de las cadenas, así que una entrada con ellos en ``url``/``meta`` se perdía al releer y el
        siguiente append duplicaba ``seq``/``prev`` (cadena rota). :func:`verify_file` tampoco corta en ellos."""
        out: List[dict] = []
        for raw in _SEPARADORES.split(data):
            # ``errors="replace"`` (no "strict"): un write desgarrado por un crash puede partir un carácter UTF-8
            # multibyte (realista si url/meta traen no-ASCII, p. ej. una URL acentuada) dejando una secuencia truncada
            # (un byte líder 0xc3 suelto). Con "strict" eso lanzaría UnicodeDecodeError y volvería INABRIBLE —y por
            # tanto in-appendable— TODO el registro, rompiendo la garantía documentada de 'saltar lo corrupto y seguir'.
            # Con "replace" la cola desgarrada se vuelve U+FFFD, falla ``json.loads`` y cae en el manejo de línea
            # corrupta de abajo, preservando las entradas íntegras/firmadas previas. (Ningún separador forma parte de
            # una secuencia multibyte: decodificar por línea equivale a decodificar el archivo entero.)
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            # Tolerante a líneas corruptas (igual que IdempotencyLedger._load): una única línea truncada por un
            # crash NO debe volver inabrible TODO el registro (fail-open silencioso del sellado). Se salta y sigue.
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, RecursionError):   # anidación patológica = línea corrupta
                continue
            # Un dict JSON-válido pero SIN ``entry_hash`` (edición externa, append de otra herramienta, o corrupción
            # que dejó un dict parcial pero bien formado) NO es una entrada de la cadena: conservarlo haría que el
            # siguiente ``append`` leyera ``self.head`` sobre él y reventara con KeyError. Se descarta igual que una
            # línea corrupta, para que la promesa de 'saltar lo corrupto y seguir' cubra también dicts malformados.
            if isinstance(rec, dict) and "entry_hash" in rec:
                out.append(rec)
        return out

    def _refresh(self, fh) -> bytes:
        """Pone el caché al día con el archivo abierto (binario) en ``fh``; devuelve sus últimos ≤4 KiB.

        Lo ya parseado se da por inmutable (registro append-only) mientras se cumplan las tres cosas: el archivo es
        el MISMO (``st_dev``/``st_ino`` del handle: un reemplazo por ``os.replace`` cambia el id), sigue teniendo al
        menos ``_off`` bytes y los últimos bytes antes de ``_off`` son los que se vieron (``_sig``). Entonces solo se
        lee y parsea la cola nueva desde ``_off`` (lo que agregaron otros objetos u otros procesos desde el último
        append). Si algo falla —truncado, reemplazo, reescritura cerca del final— se recarga desde el byte 0.

        La línea final sin '\\n' (un append desgarrado, o uno a medias de otro proceso) se parsea como antes pero
        queda PROVISIONAL: ``_off`` no la pasa, así que se vuelve a leer y parsear en el próximo append.
        Límite (igual de manipulación evidente que antes): una reescritura en el MEDIO del archivo que deje intactos
        tamaño y últimos 4 KiB no se relee; ``verify_file`` la sigue detectando."""
        st = os.fstat(fh.fileno())
        fid = (st.st_dev, st.st_ino)
        mismo = self._fid == fid
        self._fid = None                          # hasta terminar: si algo lanza a mitad, se recarga desde cero
        data = b""
        incremental = False
        if mismo:
            base = self._off - len(self._sig)
            fh.seek(base)
            data = fh.read()
            incremental = data.startswith(self._sig)
        if not incremental:                       # sin caché, otro archivo, truncado o reescrito: desde cero
            base, data = 0, b""
            fh.seek(0)
            data = fh.read()
            self._ncommitted, self._off, self._sig = 0, 0, b""
            self._lc, self._tsc, self._prov = None, -1, []
        nuevo = data[len(self._sig):]             # bytes desde ``_off`` hasta el fin del archivo
        nl = nuevo.rfind(b"\n")
        nuevas = self._parse(nuevo[:nl + 1]) if nl >= 0 else []     # líneas completas: se confirman
        provisionales = self._parse(nuevo[nl + 1:])                 # fragmento final sin salto de línea
        self._confirmar(nuevas)
        self._prov = provisionales                # se re-parsean en el próximo refresh
        if nl >= 0:                               # ``_off`` avanza hasta el último '\n'
            self._sig = data[:len(self._sig) + nl + 1][-_TAIL_SIG_BYTES:]
            self._off += nl + 1
        self._end = base + len(data)
        self._fid = fid
        return data[-_TAIL_SIG_BYTES:]

    def _confirmar(self, nuevas: List[dict]) -> None:
        """Incorpora ``nuevas`` (entradas de líneas terminadas) al estado mínimo en memoria."""
        for e in nuevas:
            if is_timestamp_entry(e):
                self._tsc = self._ncommitted
            self._ncommitted += 1
            self._lc = e

    @property
    def head(self) -> str:
        """``entry_hash`` de la última entrada (el eslabón al que enlaza la próxima). ``GENESIS`` si está vacío."""
        # ``.get`` (no indexado) como defensa en profundidad: aunque ``_parse`` ya filtra dicts sin ``entry_hash``,
        # una entrada sin la clave nunca debe tumbar el sellado con KeyError — degrada a GENESIS y sigue.
        ultima = self._ultima()
        return ultima.get("entry_hash", GENESIS) if ultima is not None else GENESIS

    def _ultima(self) -> Optional[dict]:
        return self._prov[-1] if self._prov else self._lc

    def __len__(self) -> int:
        return self._ncommitted + len(self._prov)

    def entries(self) -> List[dict]:
        """Las entradas de la cadena, leídas del DISCO (no se guardan en memoria: la RAM no crece con la corrida)."""
        with self._lock:
            try:
                with open(self.path, "rb") as fh:
                    return self._parse(fh.read())
            except (FileNotFoundError, NotADirectoryError):
                return []

    def append(self, *, sha256: str, url: Optional[str] = None, captured_at: Optional[str] = None,
               meta: Optional[dict] = None) -> dict:
        """Sella una pieza de evidencia como nueva entrada de la cadena y la persiste. Devuelve la entrada (ver
        :meth:`_append`). Con ``tsa_url`` y ``tsa_every`` > 0, al completar ``tsa_every`` entradas desde el último
        sello pide uno (:meth:`timestamp`); un fallo de la TSA queda en el log y como intento en la cadena, nunca
        se propaga: la entrada de evidencia ya está escrita."""
        entry = self._append(sha256=sha256, url=url, captured_at=captured_at, meta=meta)
        if self.tsa_url and self.tsa_every:
            try:
                self._sellar(automatico=True)
            except Exception as exc:  # noqa: BLE001 — el sellado de tiempo es best-effort en la corrida
                import logging
                from .tsa import safe_error
                logging.getLogger("talos.provenance").warning("sellado de tiempo omitido: %s", safe_error(exc))
        return entry

    def _desde_ultimo_sello(self) -> int:
        """Entradas tras la última de sello (o desde el inicio). Bajo ``self._lock``. Incremental: solo mira las
        entradas nuevas desde la última llamada; si el caché se recargó (otra lista), recuenta desde cero."""
        ultimo = self._tsc
        for i, e in enumerate(self._prov):
            if is_timestamp_entry(e):
                ultimo = self._ncommitted + i
        return len(self) - 1 - ultimo

    def timestamp(self, url: Optional[str] = None) -> Optional[dict]:
        """Pide YA un sello de tiempo RFC 3161 sobre la cabeza y lo agrega a la cadena. Devuelve la entrada de
        sello, o ``None`` si la cadena está vacía. Si la TSA falla, la entrada agregada es el INTENTO (``meta["tsa"]
        ["error"]``, sin token) y se registra un aviso; no lanza por la red. ``url`` reemplaza a ``tsa_url``."""
        return self._sellar(automatico=False, url=url)

    def _sellar(self, *, automatico: bool, url: Optional[str] = None) -> Optional[dict]:
        import logging
        from datetime import datetime, timezone

        from .tsa import TimestampError, request_token, safe_error
        destino = url or self.tsa_url
        if not destino:
            raise ProvenanceError("sin TSA: pasa tsa_url al crear el EvidenceLedger o url= a timestamp()")
        candado = _tsa_lock_for(self.path)
        # Automático: si otro objeto del mismo archivo ya está sellando, no se espera (ese sello cubre esta cola).
        if not candado.acquire(blocking=not automatico):
            return None
        try:
            with self._lock:
                try:
                    with open(self.path, "rb") as fh:
                        self._refresh(fh)         # la cabeza REAL (otro objeto pudo agregar o sellar ya)
                except FileNotFoundError:
                    return None
                if not len(self):
                    return None
                if automatico and self._desde_ultimo_sello() < self.tsa_every:
                    return None
                cabeza = self._ultima()
                canonical = _canonical({k: cabeza.get(k) for k in _CONTENT_KEYS})
                sellada, seq = cabeza.get("entry_hash"), cabeza.get("seq")
            from .http import redact_url
            info = {"stamped": sellada, "stamped_seq": seq, "hash_alg": "sha256"}
            if hashlib.sha256(canonical).hexdigest() != sellada:
                error: Optional[str] = "la cabeza no verifica (entry_hash distinto de su contenido): no se sella"
            else:
                error = None
                if self._tsa_requester is None:
                    from .tsa import default_requester
                    proxy, req = self._tsa_egreso
                    try:
                        self._tsa_requester = default_requester(proxy=proxy, require_proxy=req)
                    except Exception as exc:  # noqa: BLE001 — sin cliente HTTP o egreso exigido sin proxy
                        error = safe_error(exc)
                if error is None:
                    try:
                        tok = request_token(canonical, destino, requester=self._tsa_requester,
                                            timeout=self.tsa_timeout)
                    except TimestampError as exc:
                        error = str(exc)
            if error is not None:
                logging.getLogger("talos.provenance").warning("sellado de tiempo RFC 3161 fallido (entrada %s): %s",
                                                              seq, error)
                info["error"] = error[:300]
                return self._append(sha256=sellada or "", url=redact_url(destino),
                                    captured_at=datetime.now(timezone.utc).isoformat(), meta={"tsa": info})
            info["tsr"], info["nonce"] = tok["tsr"], tok["nonce"]
            der = base64.b64decode(tok["tsr"])
            return self._append(sha256=hashlib.sha256(der).hexdigest(), url=redact_url(destino),
                                captured_at=tok["gen_time"], meta={"tsa": info})
        finally:
            candado.release()

    def _append(self, *, sha256: str, url: Optional[str] = None, captured_at: Optional[str] = None,
                meta: Optional[dict] = None) -> dict:
        """Sella una pieza de evidencia como nueva entrada de la cadena y la persiste. Devuelve la entrada.

        ``captured_at`` debe venir del momento de captura (ISO-8601 UTC, el de :class:`Evidence`); no se genera
        aquí para no romper la reproducibilidad ni depender del reloj en el momento del sellado.

        Concurrencia: bajo el lock por-archivo se pone al día el estado con el disco (``_refresh``: solo la cola
        nueva, o todo si el archivo cambió por detrás) antes de calcular ``seq``/``prev``, de modo que dos
        EvidenceLedger que comparten el archivo (N workers, un-Talos-por-hilo) NO dupliquen el eslabón desde vistas
        en memoria rancias — la cadena grado-tribunal se mantiene válida bajo paralelismo. Una sola apertura del
        archivo por append (antes eran tres y una relectura completa)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            try:
                fh = open(self.path, "a+b", opener=_abrir_sin_crear)
            except FileNotFoundError:
                # Registro nuevo: se arma (y firma) la entrada ANTES de crear el archivo, para que un fallo de firma o
                # de serialización no deje un archivo vacío (como antes, que solo lo creaba al escribir).
                self._ncommitted, self._off, self._sig, self._fid = 0, 0, b"", None
                self._lc, self._tsc, self._prov = None, -1, []
                self._build(sha256, url, captured_at, meta)
                fh = open(self.path, "a+b")
            with fh:
                cola = self._refresh(fh)       # estado REAL del archivo (no la vista en memoria, quizá rancia)
                entry, linea = self._build(sha256, url, captured_at, meta)

                # Durabilidad + atomicidad del append (igual que IdempotencyLedger._append): si el último byte del
                # archivo no es '\n' (append TORN previo por un corte a mitad), anteponer un '\n' AÍSLA ese fragmento
                # como su propia línea corrupta (que _parse ya salta) en vez de FUSIONARLO con esta entrada. Tras
                # escribir, fsync empuja a disco: un corte tras esto NO pierde la evidencia recién sellada.
                # Mismos bytes que el modo texto de antes: '\n' → ``os.linesep`` ('\r\n' en Windows); el JSON nunca
                # lleva un '\n' crudo (``json.dumps`` lo escapa).
                eol = os.linesep.encode("ascii")
                out = (eol if cola[-1:] not in (b"", b"\n") else b"") + linea + eol
                try:
                    fh.write(out)
                    fh.flush()
                    try:
                        os.fsync(fh.fileno())
                    except Exception:  # noqa: BLE001 — algunos FS/handles no soportan fsync; el flush ya empujó al SO
                        pass
                    fin = os.fstat(fh.fileno()).st_size
                except BaseException:
                    self._fid = None           # quizá quedó escrito a medias: el próximo append relee desde cero
                    raise
            if fin == self._end + len(out):    # nadie más escribió entre la lectura y el write: el caché sigue al día
                self._confirmar(self._prov + [entry])   # el fragmento provisional queda aislado en su línea
                self._prov = []
                self._sig = (cola + out)[-_TAIL_SIG_BYTES:]
                self._off = self._end = fin
            else:                              # otro proceso escribió a la vez (no soportado): releer todo la próxima
                self._fid = None
                self._prov = self._prov + [entry]
            return entry

    def _build(self, sha256, url, captured_at, meta) -> Tuple[dict, bytes]:
        """Arma y firma la entrada que sigue a la vista actual; devuelve ``(entrada, línea JSON en bytes)``.
        ``default=str`` iguala el serializador con _canonical (lo firmado == lo que se escribe): un ``meta`` con
        datetime/Decimal/Path/set se firma Y se persiste, en vez de firmar OK y reventar el write."""
        content = {
            "seq": len(self),
            "captured_at": captured_at,
            "url": url,
            "sha256": sha256,
            "meta": meta or {},
            "prev": self.head,
            "alg": ALG_SIGNED if self.private_pem else ALG_UNSIGNED,
        }
        canonical = _canonical(content)
        entry = dict(content)
        entry["entry_hash"] = hashlib.sha256(canonical).hexdigest()
        entry["signature"] = _sign(self.private_pem, canonical) if self.private_pem else ""
        return entry, json.dumps(entry, ensure_ascii=False, default=str).encode("utf-8")

    def append_evidence(self, evidence, meta: Optional[dict] = None) -> Optional[dict]:
        """Sella una :class:`talos.result.Evidence`. Devuelve ``None`` si la evidencia no tiene ``sha256`` (no
        hay nada demostrable que anclar)."""
        sha = getattr(evidence, "sha256", None)
        if not sha:
            return None
        warc_sha = getattr(evidence, "warc_sha256", None)
        if warc_sha:                          # opt-in (Config.evidence_warc): el WARC del intercambio queda sellado
            meta = dict(meta or {})
            warc_path = getattr(evidence, "warc_path", None)
            meta["warc"] = {"sha256": warc_sha, "file": Path(warc_path).name if warc_path else None}
        return self.append(sha256=sha, url=getattr(evidence, "url", None),
                           captured_at=getattr(evidence, "captured_at", None), meta=meta)


def seal_evidence(talos, evidence, meta: Optional[dict] = None) -> bool:
    """Sella ``evidence`` en el registro ENCADENADO de ``talos.config.provenance_ledger`` (si está configurado).

    Punto único para TODAS las rutas que producen evidencia (runner, ``Talos.run`` con Source, ``read(evidence=True)``).
    El registro se cachea en la instancia (``talos._prov_ledger``) para que el enlace ``prev`` sea correcto entre
    corridas; firma con ``config.provenance_key`` si está. Best-effort: un fallo se REGISTRA pero NUNCA rompe el run.
    Devuelve True si se añadió una entrada."""
    import logging
    import os as _os
    cfg = getattr(talos, "config", None)
    ledger_path = getattr(cfg, "provenance_ledger", None)
    if not ledger_path or evidence is None:
        return False
    try:
        def _norm(x) -> str:
            # Misma ruta REAL aunque cambie el string (casing en Windows, 'sub/..', relativa vs absoluta).
            return _os.path.normcase(str(resolver(x)))

        led = _ledger_de(talos, cfg, ledger_path, _norm)
        return led.append_evidence(evidence, meta=meta) is not None
    except Exception as exc:  # noqa: BLE001 — provenance es opcional; nunca romper el run
        logging.getLogger("talos.provenance").warning("no se pudo sellar la evidencia en provenance: %s", exc)
        return False


def _ledger_de(talos, cfg, ledger_path, _norm) -> "EvidenceLedger":
    """El registro cacheado en ``talos._prov_ledger`` (o uno nuevo con la clave y la TSA de la config)."""
    led = getattr(talos, "_prov_ledger", None)
    if led is None or _norm(led.path) != _norm(ledger_path):
        key_path = getattr(cfg, "provenance_key", None)
        priv = Path(key_path).read_bytes() if key_path else None
        tsa_url = getattr(cfg, "provenance_tsa_url", None)
        tsa = {}
        if tsa_url:                           # opt-in: sin TSA en la config, el registro es idéntico a antes
            tsa = dict(tsa_url=tsa_url, tsa_every=int(getattr(cfg, "provenance_tsa_every", 0) or 0),
                       tsa_proxy=getattr(cfg, "proxy", None),
                       tsa_require_proxy=bool(getattr(cfg, "require_proxy", False)))
        try:
            led = EvidenceLedger(ledger_path, private_pem=priv, **tsa)
        except ProvenanceError as exc:
            if not tsa:
                raise
            # Falta el extra [tsa] (Talos() ya lo habría rechazado; aquí solo si la config cambió después): la
            # evidencia se sigue sellando en la cadena, sin sello de tiempo, y se dice fuerte.
            import logging
            logging.getLogger("talos.provenance").error("sin sello de tiempo: %s", exc)
            led = EvidenceLedger(ledger_path, private_pem=priv)
        talos._prov_ledger = led
    return led


def check_optional_extras(cfg) -> None:
    """Falla AL CREAR Talos, con cómo instalarlo, si la config pide un extra opcional que no está: el sellado de
    tiempo (``provenance_tsa_url`` → ``[tsa]``) o el WARC (``evidence_warc`` → ``[warc]``). Sin esas opciones no
    hace nada (ni importa nada)."""
    if getattr(cfg, "provenance_tsa_url", None):
        from .tsa import require
        require()
    if getattr(cfg, "evidence_warc", False):
        from .warc import require as require_warc
        require_warc()


def seal_timestamp(talos) -> Optional[dict]:
    """Sello de tiempo A PEDIDO sobre la cabeza del registro de ``talos.config.provenance_ledger``, con la TSA de
    ``config.provenance_tsa_url``. Devuelve la entrada de sello (o el intento fallido, ``meta["tsa"]["error"]``), o
    ``None`` si la cadena está vacía. Sin registro o sin TSA configurados → :class:`ProvenanceError`."""
    import os as _os
    cfg = getattr(talos, "config", None)
    ledger_path = getattr(cfg, "provenance_ledger", None)
    if not ledger_path or not getattr(cfg, "provenance_tsa_url", None):
        raise ProvenanceError("sello a pedido: falta config.provenance_ledger o config.provenance_tsa_url")

    def _norm(x) -> str:
        return _os.path.normcase(str(resolver(x)))
    return _ledger_de(talos, cfg, ledger_path, _norm).timestamp()


# --------------------------------------------------------------------------
# verificación (para un TERCERO: solo necesita el JSONL y la clave pública)
# --------------------------------------------------------------------------
@dataclass
class VerifyReport:
    ok: bool
    count: int
    signed: bool
    problems: List[dict] = field(default_factory=list)
    authenticated: bool = False   # True SOLO si se verificaron firmas Ed25519 Y la cadena está íntegra (implica ok)
    # Sello de tiempo RFC 3161 (solo si se verificó con ``tsa_roots``): ``seq`` de la última entrada anclada por un
    # token VÁLIDO (ella y todas las anteriores existían en ``timestamped_at``, el genTime de ese token); las
    # posteriores no tienen fecha verificable. ``None`` también si la parte sellada tiene una falla de integridad.
    # ``timestamps``: un informe por entrada de sello.
    timestamped_upto: Optional[int] = None
    timestamped_at: Optional[str] = None
    timestamps: List[dict] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


def _verificar_sellos(entries: List[dict], roots, intermediates, skew_s: float,
                      problems: List[dict]) -> Tuple[List[dict], Optional[int], Optional[str]]:
    """Verifica cada entrada de sello contra la raíz de confianza dada. Agrega a ``problems`` lo que NO cuadra
    (token falso o alterado, imprint de otra entrada, nonce distinto, fechas imposibles) y devuelve
    ``(informes, última entrada anclada, su genTime)``. Un INTENTO fallido registrado no es un problema: solo se
    informa (deja la cola sin fecha, lo que ya dice ``timestamped_upto``)."""
    from .tsa import load_certs, parse_iso, require, tolerance, verify_token
    require()                                            # sin el extra [tsa]: el mensaje de cómo instalarlo, primero
    raices, inter = load_certs(roots), load_certs(intermediates)
    informes: List[dict] = []
    validos: List[Tuple[int, int, Any]] = []             # (stamped_seq, índice del sello, genTime) de los válidos
    tol_por_sello = {}
    for i, e in enumerate(entries):
        if not is_timestamp_entry(e):
            continue
        t = e["meta"]["tsa"]
        inf = {"index": i, "stamped_seq": t.get("stamped_seq"), "ok": False, "reason": "", "gen_time": None,
               "tsa": e.get("url")}
        informes.append(inf)
        if "tsr" not in t:
            inf["attempt_failed"] = True
            inf["reason"] = f"intento de sellado fallido: {str(t.get('error') or '')[:200]}"
            continue
        s, sellada = t.get("stamped_seq"), t.get("stamped")
        if (not isinstance(s, int) or isinstance(s, bool) or not 0 <= s < i or not isinstance(entries[s], dict)
                or entries[s].get("entry_hash") != sellada or not isinstance(sellada, str)):
            inf["reason"] = "el sello apunta a una entrada que no está en la cadena (stamped/stamped_seq)"
        else:
            try:
                der = base64.b64decode(str(t.get("tsr")), validate=True)
                nonce = int(str(t.get("nonce")))
                digest = bytes.fromhex(sellada)
            except (ValueError, TypeError):
                inf["reason"] = "sello mal formado (token, nonce o hash ilegibles)"
            else:
                if hashlib.sha256(der).hexdigest() != e.get("sha256"):
                    inf["reason"] = "sha256 del sello distinto de su token"
                else:
                    r = verify_token(str(t["tsr"]), digest, roots=raices, intermediates=inter, nonce=nonce)
                    inf["reason"] = r["reason"]
                    if r["ok"]:
                        gt = r["gen_time"]
                        inf["gen_time"], inf["tsa_name"] = gt.isoformat(), r["tsa"]
                        if parse_iso(e.get("captured_at")) != gt:
                            inf["reason"] = "captured_at del sello distinto del genTime de su token"
                        else:
                            inf["ok"] = True
                            validos.append((s, i, gt))
                            tol_por_sello[i] = tolerance(r["accuracy_s"], skew_s)
        if not inf["ok"]:
            problems.append({"index": i, "reason": f"sello de tiempo inválido: {inf['reason']}"})
    if not validos:
        return informes, None, None
    # Fechas: un token sobre la entrada s prueba que s y TODAS las anteriores ya existían en su genTime. La cota de
    # la entrada j es entonces el genTime MÁS TEMPRANO entre los tokens con stamped_seq >= j (no solo el «suyo»): un
    # sello tardío de una entrada vieja no la tapa. Ninguna entrada puede decir que se capturó después de su cota
    # (reloj local adelantado o fecha alterada). Que un token posterior tenga un genTime anterior NO es
    # manipulación (sellos pedidos en paralelo), así que no se marca. O(n + k log k).
    por_s = sorted(validos, key=lambda v: v[0], reverse=True)
    k, cota = 0, None                                      # cota = (genTime + tolerancia, genTime, índice del sello)
    for j in range(por_s[0][0], -1, -1):
        while k < len(por_s) and por_s[k][0] >= j:
            _s, i_s, gt_s = por_s[k]
            lim = gt_s + tol_por_sello[i_s]
            if cota is None or lim < cota[0]:
                cota = (lim, gt_s, i_s)
            k += 1
        ej = entries[j]
        if cota is None or not isinstance(ej, dict) or is_timestamp_entry(ej):
            continue
        cap = parse_iso(ej.get("captured_at"))
        if cap is not None and cap > cota[0]:
            problems.append({"index": j, "reason": f"captured_at {ej.get('captured_at')} posterior al sello de "
                                                   f"tiempo que la cubre ({cota[1].isoformat()}, entrada {cota[2]}): "
                                                   "reloj local adelantado o fecha alterada"})
    s, i, gt = max(validos, key=lambda v: v[0])
    return informes, s, gt.isoformat()


def verify_chain(entries: List[dict], public_b64: Optional[str] = None, *,
                 expected_head: Optional[str] = None, expected_count: Optional[int] = None,
                 require_signed: bool = False, tsa_roots=None, tsa_intermediates=None,
                 tsa_skew_s: float = 1.0) -> VerifyReport:
    """Verifica la integridad de la cadena y (si se da ``public_b64``) las firmas. NO confía en el operador:
    recomputa todo. Reporta cada problema con su índice y motivo.

    Comprueba, por entrada: (1) ``entry_hash`` recomputado == almacenado (contenido intacto); (2) ``prev`` ==
    ``entry_hash`` de la anterior (eslabón intacto, orden intacto); (3) ``seq`` correlativo; (4) firma válida
    contra la clave pública, si se pide.

    Anclas EXTERNAS (opcionales) contra el truncado de la cola / vaciado, que el enlace hash-hacia-atrás NO
    detecta por sí solo (borrar las últimas N entradas no rompe ningún eslabón): ``expected_count`` y
    ``expected_head`` (el ``entry_hash`` de la última entrada esperada, p.ej. de un checkpoint firmado aparte).
    Si se pasan y no coinciden → problema. ``require_signed=True`` exige que TODAS las entradas estén firmadas y
    verificadas (cierra el downgrade 'quitar firmas + bajar alg a sha256'): sin ``public_b64``, o con una entrada
    sin firma, se marca problema aunque la cadena sea estructuralmente consistente.

    Sello de tiempo RFC 3161 (opt-in; sin ``tsa_roots`` no se mira, como antes): con ``tsa_roots`` (la raíz o raíces
    de confianza de la TSA: PEM/DER en bytes, rutas o ``x509.Certificate``; ``tsa_intermediates`` opcional) cada
    entrada de sello se verifica: firma y cadena de la TSA hasta esas raíces, imprint == ``entry_hash`` sellado,
    nonce registrado, y fechas (ninguna entrada anclada con ``captured_at`` posterior al genTime más temprano que la
    cubre, más la precisión del token y ``tsa_skew_s``). Lo que falle es un problema. El reporte dice
    hasta qué entrada llega el sello (``timestamped_upto``/``timestamped_at``) y el detalle (``timestamps``). Sin el
    extra ``[tsa]`` → :class:`talos.tsa.TimestampUnavailableError`."""
    problems: List[dict] = []
    prev_hash = GENESIS
    any_signed = False
    all_sig_ok = True                                    # todas las entradas firmadas Y verificadas con la pública

    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):                  # línea JSON válida pero NO un objeto (42, [..], "x", null)
            problems.append({"index": i, "reason": "entrada no es un objeto JSON (registro manipulado)"})
            all_sig_ok = False
            prev_hash = None                             # rompe el eslabón para la(s) siguiente(s)
            continue
        content = {k: entry.get(k) for k in _CONTENT_KEYS}
        canonical = _canonical(content)
        recomputed = hashlib.sha256(canonical).hexdigest()

        if entry.get("entry_hash") != recomputed:
            problems.append({"index": i, "reason": "entry_hash no coincide (contenido alterado)"})
        if entry.get("prev") != prev_hash:
            problems.append({"index": i, "reason": "prev roto (entrada alterada, quitada o reordenada)"})
        if entry.get("seq") != i:
            problems.append({"index": i, "reason": f"seq fuera de orden (esperado {i}, es {entry.get('seq')})"})
        sobra = sorted(str(k) for k in entry if k not in _CONTENT_KEYS and k not in ("entry_hash", "signature"))
        if sobra:                                        # texto del registro que nadie firmó ni hasheó
            problems.append({"index": i, "reason": f"campos fuera del contenido firmado: {', '.join(sobra)[:200]}"})

        sig = entry.get("signature") or ""
        if sig:
            any_signed = True
            if public_b64 is None:
                problems.append({"index": i, "reason": "entrada firmada pero no se dio clave pública para verificar"})
                all_sig_ok = False
            elif not _verify_sig(public_b64, canonical, sig):
                problems.append({"index": i, "reason": "firma inválida (no la produjo el titular, o hay manipulación)"})
                all_sig_ok = False
        else:
            all_sig_ok = False
            if public_b64 is not None:
                problems.append({"index": i, "reason": "se esperaba firma (se dio clave pública) pero la entrada no está firmada"})

        prev_hash = entry.get("entry_hash") or recomputed

    # Anclas externas de longitud/cabeza (opcionales): protegen contra tail-truncation y vaciado total.
    if expected_count is not None and len(entries) != expected_count:
        problems.append({"index": -1,
                         "reason": f"conteo inesperado (esperado {expected_count}, hay {len(entries)}): "
                                   "¿cola truncada o vaciado?"})
    actual_head = (entries[-1].get("entry_hash") if entries and isinstance(entries[-1], dict) else GENESIS)
    if expected_head is not None and actual_head != expected_head:
        problems.append({"index": -1, "reason": "head inesperado: la última entrada no coincide con el ancla externa"})

    sellos: Tuple[List[dict], Optional[int], Optional[str]] = ([], None, None)
    if tsa_roots is not None:
        de_cadena = [p["index"] for p in problems if isinstance(p.get("index"), int) and p["index"] >= 0]
        sellos = _verificar_sellos(entries, tsa_roots, tsa_intermediates, tsa_skew_s, problems)
        # Un token válido prueba que la cadena SELLADA existía, no lo que hoy se lee en ella: si la parte sellada
        # tiene una falla de integridad (contenido alterado, eslabón roto, firma inválida) no se afirma ninguna
        # fecha, igual que ``authenticated`` es todo o nada. Una fecha imposible no cuenta: el contenido es el
        # sellado y sí existía (test_reloj_local_adelantado_se_detecta).
        if sellos[1] is not None and any(i <= sellos[1] for i in de_cadena):
            sellos = (sellos[0], None, None)

    # Autenticación: True SOLO si se VERIFICARON firmas (≥1, todas casan con la pública) Y la cadena está
    # estructuralmente ÍNTEGRA (sin problemas). Cada firma Ed25519 cubre el contenido PROPIO de su entrada, no su
    # POSICIÓN: reordenar/empalmar entradas legítimamente firmadas rompe los enlaces prev/seq (problems≠∅) pero deja
    # las firmas válidas. Sin el 'and not problems', un tercero que mire solo `authenticated` aceptaría una secuencia
    # reordenada (p.ej. alterar el orden temporal de capturas) como auténtica → aquí NUNCA. (`ok` = not problems.)
    authenticated = bool(public_b64) and any_signed and all_sig_ok and not problems
    if require_signed and not authenticated:
        problems.append({"index": -1,
                         "reason": "se exigió cadena firmada pero no está autenticada (sin clave pública, "
                                   "o alguna entrada sin firma / firma inválida)"})

    return VerifyReport(ok=not problems, count=len(entries), signed=any_signed,
                        problems=problems, authenticated=authenticated,
                        timestamps=sellos[0], timestamped_upto=sellos[1], timestamped_at=sellos[2])


def verify_file(path: "str | Path", public_b64: Optional[str] = None, *,
                expected_head: Optional[str] = None, expected_count: Optional[int] = None,
                require_signed: bool = False, tsa_roots=None, tsa_intermediates=None,
                tsa_skew_s: float = 1.0) -> VerifyReport:
    """Carga un registro JSONL y verifica su cadena. Punto de entrada para un tercero. ``tsa_roots``/
    ``tsa_intermediates``/``tsa_skew_s``: verificación opcional de los sellos de tiempo (ver :func:`verify_chain`).

    Lee en STREAMING con tope defensivo (``_MAX_VERIFY_BYTES``): el archivo lo produce un operador posiblemente
    adversario, así que un JSONL gigante NO debe agotar la memoria del verificador antes de reportar nada."""
    p = Path(path)
    if not p.exists():
        return VerifyReport(ok=False, count=0, signed=False,
                            problems=[{"index": -1, "reason": f"no existe el registro: {p}"}])
    # Tope defensivo PRIMERO, sobre el tamaño real del archivo — NO sobre líneas ya troceadas: ``for line in fh``
    # materializa una línea COMPLETA en RAM antes de que el cuerpo del bucle compruebe nada, así que un JSONL
    # adversario de 2 GB en UNA sola línea sin '\n' agotaría la memoria del verificador ANTES del chequeo por-línea.
    # El adversario controla los delimitadores; no podemos confiar en ellos para acotar memoria. ``stat().st_size``
    # cota el consumo a ``_MAX_VERIFY_BYTES`` sin leer aún nada. (La lectura por BLOQUES acotados de abajo es la
    # segunda barrera por si el archivo crece durante la lectura: cuenta bytes por bloque, no por línea.)
    try:
        size = p.stat().st_size
    except OSError as e:
        return VerifyReport(ok=False, count=0, signed=False,
                            problems=[{"index": -1, "reason": f"no se pudo leer el registro: {e}"}])
    if size > _MAX_VERIFY_BYTES:
        return VerifyReport(ok=False, count=0, signed=False,
                            problems=[{"index": -1,
                                       "reason": f"el registro excede el tope de {_MAX_VERIFY_BYTES} bytes"}])
    entries: List[dict] = []
    corruptas: List[dict] = []
    total = 0
    lineno = 0

    def _tope() -> VerifyReport:
        return VerifyReport(ok=False, count=len(entries), signed=False,
                            problems=[{"index": len(entries),
                                       "reason": f"el registro excede el tope de {_MAX_VERIFY_BYTES} bytes"}])

    def _procesar_linea(raw: bytes) -> None:
        """Procesa UNA línea (ya acotada en bytes por el lector por bloques de abajo)."""
        nonlocal lineno
        lineno += 1
        # ``errors="replace"`` (no "strict"): el registro lo produce un operador POSIBLEMENTE adversario, así que un
        # byte no-UTF-8 crudo (p. ej. 0xff inyectado) NO debe hacer CRASHear la verificación con UnicodeDecodeError
        # y hacer que verify_file parezca un fallo de herramienta en vez de reportar el tamper. Con "replace" la
        # línea ofensiva se vuelve JSON inválido y fluye por la ruta de línea corrupta (registrada en ``corruptas``,
        # ok forzado a False), preservando la tamper-evidencia por-entrada en lugar de reventar.
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            return
        repetidas: List[str] = []

        def _pares(pares):
            # Una clave repetida (``"url": "<falsa>", "url": "<real>"``) la resuelve ``json.loads`` con la ÚLTIMA,
            # que es la firmada: la entrada verificaba y quien lee la línea (o un parser que toma la primera) veía
            # otro valor. Se anota en cualquier nivel (también dentro de ``meta``).
            d: dict = {}
            for k, v in pares:
                if k in d:
                    repetidas.append(k)
                d[k] = v
            return d

        try:
            rec = json.loads(line, object_pairs_hook=_pares)
        except (json.JSONDecodeError, RecursionError):   # anidación patológica = línea corrupta
            # Tolerante igual que EvidenceLedger._parse: una única línea truncada por un crash —aislada como su
            # propia línea por el ``need_sep`` del append— NO debe volver INABRIBLE todo el registro para el
            # tercero. Antes se abortaba TODA la verificación al primer error (return): la evidencia legítima y
            # firmada quedaba inverificable justo en el escenario que el módulo dice soportar. Ahora se cuenta el
            # salto como problema (con su índice/línea) y se SIGUE verificando el resto → el juez/auditor obtiene
            # un reporte por-entrada sin perder las entradas íntegras/firmadas.
            corruptas.append({"index": len(entries),
                              "reason": f"línea JSONL corrupta (línea {lineno}) — se omite y se sigue"})
            return
        # MISMO filtro que EvidenceLedger._parse: un objeto JSON-válido pero que NO es una entrada de la cadena
        # —un no-dict (42, [], "x", null), o un dict SIN ``entry_hash`` (edición externa, append de otra
        # herramienta, o un write desgarrado que quedó JSON-válido)— NO debe alimentarse a ``verify_chain`` como
        # si fuera la entrada del índice i. Si se colara, verify_chain la trataría como entrada intermedia y
        # dispararía EN CASCADA 'prev roto'/'seq fuera de orden' sobre TODAS las entradas legítimas SIGUIENTES
        # (el índice se corre y el eslabón ``prev`` se recomputa desde la basura), marcando evidencia firmada e
        # INTACTA como manipulada → un juez concluiría 'MANIPULADA' sobre una cadena íntegra. Se ANOTA como
        # corrupta (fuerza ok=False y se sigue reportando) y se OMITE, de modo que las entradas genuinas queden
        # CONTIGUAS y sus prev/seq/firmas verifiquen contra la cadena REAL.
        if not isinstance(rec, dict):
            corruptas.append({"index": len(entries),
                              "reason": f"entrada no es un objeto JSON (línea {lineno}) — se omite y se sigue"})
            return
        if "entry_hash" not in rec:
            corruptas.append({"index": len(entries),
                              "reason": f"línea JSON sin entrada de cadena (sin entry_hash, "
                                        f"línea {lineno}) — se omite y se sigue"})
            return
        if repetidas:
            corruptas.append({"index": len(entries),
                              "reason": f"clave JSON duplicada en la entrada ({', '.join(sorted(set(repetidas)))[:120]}; "
                                        f"línea {lineno}): un lector puede ver otro valor que el firmado"})
        entries.append(rec)

    try:
        # SEGUNDA barrera de memoria: lectura BINARIA por bloques ACOTADOS con ensamblado manual de líneas — NUNCA
        # ``for line in fh``. El tope por ``stat().st_size`` de arriba se mide UNA vez antes de abrir; un archivo
        # que CRECE durante la lectura (o un FIFO / re-escrito tras el stat) con una única línea gigante sin '\n'
        # haría que el readline interno materializara la línea ENTERA en RAM antes de que un contador por-línea
        # pudiera cortar → OOM del verificador (juez/CI), exactamente el DoS que el tope dice cubrir. Contando los
        # bytes POR BLOQUE antes de acumularlos, ni el buffer ni ninguna línea pueden superar ``_MAX_VERIFY_BYTES``.
        with p.open("rb") as fh:
            buf = b""
            while True:
                chunk = fh.read(1 << 20)                 # bloques de 1 MB: cota dura de avance por iteración
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_VERIFY_BYTES:            # corta ANTES de acumular: el buffer nunca crece sin cota
                    return _tope()
                buf += chunk
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    raw, buf = buf[:nl], buf[nl + 1:]
                    _procesar_linea(raw)
            if buf:                                      # última línea sin '\n' final (append torn / EOF sin salto)
                _procesar_linea(buf)
    except OSError as e:
        return VerifyReport(ok=False, count=len(entries), signed=False,
                            problems=[{"index": -1, "reason": f"no se pudo leer el registro: {e}"}])
    report = verify_chain(entries, public_b64, expected_head=expected_head,
                          expected_count=expected_count, require_signed=require_signed,
                          tsa_roots=tsa_roots, tsa_intermediates=tsa_intermediates, tsa_skew_s=tsa_skew_s)
    if corruptas:
        # Las líneas corruptas se anteponen y fuerzan ok=False. ``authenticated`` también cae a False para preservar
        # el invariante 'authenticated ⇒ ok': un archivo con basura no está limpio aunque sus entradas válidas casen.
        report.problems = corruptas + report.problems
        report.ok = False
        report.authenticated = False
    return report
