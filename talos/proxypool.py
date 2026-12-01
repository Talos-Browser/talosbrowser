"""Pool de proxies / gestor de egreso: "lo de la IP".

Talos egresa por UNA IP. Para gov = la IP INSTITUCIONAL (actor honesto). Este pool gestiona uno o más endpoints
de egreso con las reglas ya fijadas:

- **STICKY-POR-IDENTIDAD** (no negociable): una misma identidad SIEMPRE sale por el mismo endpoint. Rotar la IP
  bajo un perfil cálido = "cookie confiable, red nueva" → resetea la reputación de reCAPTCHA. IP+cookies rotan JUNTAS.
- **SALUD/COOLDOWN**: un endpoint que da ban/429/503 entra en cooldown (reusa ``is_systemic_failure``); honra
  ``Retry-After``. Recuperable por tiempo (no un breaker permanente: un endpoint no muere para siempre).
- **IP institucional = pool-de-1 ``trusted``**: hace backoff, pero NUNCA se elimina (caer a la IP cruda de
  datacenter delataría a la institución). Sin alternativa sana → **FAIL-CLOSED** (``EgressError``), jamás IP directa.
- **``allow_residential=False``**: los residenciales son riesgo legal/reputacional para una entidad pública →
  detrás de este flag + visto bueno legal. Se descartan al construir el pool (con log).

Compone con at-most-once: el proxy se fija por-RUN (congelado); un ban NO reintenta el mismo ítem (el ledger/
AMBIGUO mandan); la rotación es asunto del PRÓXIMO run, jamás mid-submit. Integración (Option 2, sin tocar
browser.py): ``with_proxy(config, identity)`` → ``dataclasses.replace(config, proxy=ep.url)`` ANTES del navegador.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, List, Optional

from .breaker import is_systemic_failure
from .http import EgressError, redact_url
from .metrics import identity_label
from .submitledger import _os_lock, _os_unlock

if TYPE_CHECKING:
    from .config import Config
    from .runner import RunResult

log = logging.getLogger("talos.proxypool")

_PREFIJO_CLAVE = "sha256:"
_ALIAS = re.compile(r"h_[0-9a-f]{32}")   # una identidad ya oculta en pins_path (talos.identityalias.alias)


def _clave_disco(url: str) -> str:
    """Cómo se guarda un endpoint en ``pins_path``: el sha256 de su URL. Identifica el endpoint (dos URL con el mismo
    host y distinto usuario, como las sesiones fijas de un proveedor, dan claves distintas) sin dejar ``user:pass`` en
    claro en el disco."""
    return _PREFIJO_CLAVE + hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class ProxyEndpoint:
    url: str                          # "http://[user:pass@]host:port" (user:pass se separa en username/password para Chromium)
    label: str = ""
    geo: str = ""
    trusted: bool = False             # institucional/dueño: backoff sí, eliminar NUNCA
    residential: bool = False         # riesgo legal/reputacional gov → requiere allow_residential=True

    def __repr__(self) -> str:        # la URL puede llevar user:pass: nunca en un repr (registros, trazas)
        return (f"ProxyEndpoint(url={redact_url(self.url)!r}, label={self.label!r}, geo={self.geo!r}, "
                f"trusted={self.trusted!r}, residential={self.residential!r})")


class ProxyPool:
    """Gestiona endpoints de egreso con rotación sticky-por-identidad, salud/cooldown y fail-closed.

    Uso::

        pool = ProxyPool([ProxyEndpoint("http://ip-institucional:3128", trusted=True)])
        cfg = pool.with_proxy(base_config, identity="_base")   # dataclasses.replace(proxy=...)
        res = Talos(config=cfg).run_recipe(receta, cedula)
        pool.report_result(pool.current("_base"), res, retry_after_s=None)   # realimenta la salud
    """

    def __init__(self, endpoints: List[ProxyEndpoint], *, cooldown_s: float = 300.0,
                 breaker_threshold: int = 3, allow_residential: bool = False,
                 pins_path: "str | Path | None" = None, clock: Optional[Callable[[], float]] = None,
                 repin_missing: bool = False, spread_identities: bool = True, hide_identities: bool = False,
                 seal_key: Any = None):
        self._clock = clock or time.monotonic
        # Opt-in: en pins_path cada identidad va con su alias (talos.identityalias: h_ + HMAC-SHA256 con la sal
        # <carpeta de pins_path>/.talos_names, sellada con seal_key / TALOS_SEAL_KEY si hay), no en claro (una identidad
        # puede ser un correo). En la misma carpeta que storage_dir, el alias es el de Config.hide_identity.
        self.hide_identities = bool(hide_identities)
        self._seal_key = seal_key
        # Una identidad NUEVA va al endpoint sano con menos identidades fijadas (también las de otros procesos con el
        # mismo pins_path): cuentas distintas no comparten IP mientras haya endpoints. False → el primero de la lista
        # entre pares, como antes (todas las cuentas nuevas acababan en la misma IP).
        self.spread_identities = bool(spread_identities)
        # Un pin a un endpoint que este pool no tiene (lo fijó otro proceso con otra lista, o se quitó de la lista):
        # False (defecto) → acquire falla cerrado y la identidad no cambia de IP sin que nadie lo decida (rotate);
        # True → se reasigna a otro endpoint sano, con un aviso en el log (lo de antes, pero no en silencio).
        self.repin_missing = bool(repin_missing)
        self.cooldown_s = float(cooldown_s)
        self.breaker_threshold = max(1, int(breaker_threshold))
        self.allow_residential = allow_residential
        kept: List[ProxyEndpoint] = []
        for ep in endpoints:
            if ep.residential and not allow_residential:
                log.warning("proxypool: descartado endpoint RESIDENCIAL %s (allow_residential=False; riesgo gov)",
                            ep.label or redact_url(ep.url))
                continue
            kept.append(ep)
        self._endpoints = kept
        self._by_url = {ep.url: ep for ep in kept}
        self._by_key = {_clave_disco(ep.url): ep.url for ep in kept}   # clave en disco -> url
        self._cooldown_until: dict = {}       # url -> monotonic hasta cuando está en cooldown
        self._consec: dict = {}               # url -> fallos sistémicos consecutivos
        self._rotadas: dict = {}              # identity -> url que soltó rotate (el próximo acquire elige otro)
        # El pool es un SINGLETON compartido (sticky-por-identidad solo es real con una instancia común), así que
        # acquire/report/rotate hacen read-modify-write sobre _pins/_consec/_cooldown_until desde varios hilos.
        # Un lock reentrante serializa esas secciones (evita pins/backoff perdidos y el _save_pins entrelazado).
        self._lock = threading.RLock()
        self._prof_disco = 0                  # profundidad del candado de disco tomado por esta instancia (reentrante)
        self.pins_path = Path(pins_path) if pins_path else None
        # identity -> url (sticky). Un pin de OTRO proceso a un endpoint que esta instancia no conoce queda con su
        # clave de disco (opaca): acquire lo trata como fijado y no disponible (fail-closed), igual que antes.
        self._pins: dict = self._load_pins()

    # --- persistencia de pins (sticky durable entre corridas) -------------------------------------
    # En disco cada pin es la clave sha256 del endpoint (:func:`_clave_disco`), nunca la URL: la URL lleva la clave
    # del proxy. Un archivo de antes, con URL en claro, se sigue leyendo y se reescribe con claves al guardar.
    def _a_disco(self, v: str) -> str:
        return v if v.startswith(_PREFIJO_CLAVE) else _clave_disco(v)

    def _de_disco(self, v: str) -> str:
        return self._by_key.get(v, v)

    def _clave_id(self, identity: str) -> str:
        """Clave de ``identity`` en los pins (memoria y disco): su alias con ``hide_identities`` y ``pins_path``; si
        no, ella misma (sin archivo no hay nada que ocultar)."""
        if not (self.hide_identities and self.pins_path):
            return identity
        from .identityalias import alias
        return alias(self.pins_path.parent, identity, self._seal_key)

    @contextmanager
    def _candado_disco(self):
        """Candado del SO sobre ``<pins_path>.lock`` (el de :mod:`talos.submitledger`): serializa ENTRE procesos la
        lectura-fusión-escritura de los pins. Sin él, dos procesos que guardan a la vez se pisaban: el segundo
        escribía su vista vieja del disco y el pin que el primero acababa de fijar se perdía (sondeo en Windows: 2
        procesos x 150 identidades dejaban 296-298 pins de 300). Reentrante dentro de la instancia (se toma con
        ``self._lock``). Best-effort como la persistencia: si no se puede tomar, se sigue como antes."""
        if not self.pins_path or self._prof_disco:
            self._prof_disco += 1
            try:
                yield
            finally:
                self._prof_disco -= 1
            return
        fh, tomado = None, False
        try:
            try:
                self.pins_path.parent.mkdir(parents=True, exist_ok=True)
                fh = open(self.pins_path.with_suffix(self.pins_path.suffix + ".lock"), "a+")
                _os_lock(fh)
                tomado = True
            except Exception:  # noqa: BLE001 — sin candado del SO se sigue con el threading.RLock (como antes)
                pass
            self._prof_disco += 1
            try:
                yield
            finally:
                self._prof_disco -= 1
        finally:
            if fh is not None:
                if tomado:
                    try:
                        _os_unlock(fh)
                    except Exception:  # noqa: BLE001
                        pass
                fh.close()

    def _load_pins(self) -> dict:
        # Se conservan TODOS los pins, también los de endpoints que esta instancia no conoce (quedan con su clave de
        # disco, opaca). Descartarlos aquí hacía que la PRIMERA llamada de esa identidad la fijara a otro endpoint y
        # el guardado pisara su pin en disco: la cuenta cambiaba de IP sin aviso.
        with self._candado_disco():
            pins = {k: self._de_disco(v) for k, v in self._read_pins_disk().items()}
            if self.hide_identities and self.pins_path:
                # Un archivo de antes (o de un proceso sin hide_identities): cada identidad en claro pasa a su alias, con
                # el mismo endpoint (no cambia de IP), y se reescribe ya, sin esperar a que se use. Si ya hay un pin con
                # ese alias, gana ese (es el que usan los procesos con hide_identities).
                claras = {k: self._clave_id(k) for k in pins if not _ALIAS.fullmatch(k)}
                if claras:
                    self._pins = {}
                    self._guardar_pins(renamed=claras)
                    pins = {claras.get(k, k): v for k, v in sorted(pins.items(), key=lambda kv: kv[0] not in claras)}
            return pins

    def _read_pins_disk(self) -> dict:
        """Lee el mapa identity→url del DISCO tal cual (sin filtrar por endpoints presentes: preservar el pin de
        OTRO proceso, aunque apunte a un endpoint que ESTA instancia no conoce, es más seguro que borrarlo). {} si
        falta o no parsea."""
        d = self._pins_disco_o_none()
        return {} if d is None else d

    def _pins_disco_o_none(self) -> Optional[dict]:
        """Como :meth:`_read_pins_disk`, pero ``None`` si el archivo existe y no se puede leer como pins."""
        if self.pins_path and self.pins_path.exists():
            try:
                d = json.loads(self.pins_path.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    return {k: v for k, v in d.items() if isinstance(v, str)}
            except Exception:  # noqa: BLE001 — disco ilegible
                return None
            return None
        return {}

    def _save_pins(self, *, removed: Optional[str] = None, changed: Optional[str] = None) -> None:
        with self._candado_disco():
            self._guardar_pins(removed=removed, changed=changed)

    def _guardar_pins(self, *, removed: Optional[str] = None, changed: Optional[str] = None,
                      renamed: Optional[dict] = None) -> None:
        if not self.pins_path:
            return
        tmp = None
        try:
            self.pins_path.parent.mkdir(parents=True, exist_ok=True)
            # READ-MODIFY-WRITE CON MERGE sobre el disco (mismo blindaje que corpus.add via _disk_index_entries): NO
            # volcar ciegamente self._pins. Un segundo proceso que comparta pins_path pudo fijar OTRA identidad entre
            # nuestra carga (__init__) y este guardado; reescribir con solo self._pins BORRARÍA ese pin ajeno → esa
            # identidad rotaría de IP bajo un perfil caliente y resetearía la reputación reCAPTCHA (justo lo que la
            # stickiness 'no negociable' existe para impedir). Releemos el disco y FUSIONAMOS: self._pins gana en SUS
            # claves (esta corrida), pero conservamos las AJENAS. `removed` (rotate) se elimina explícito para que la
            # fusión no lo RESUCITE desde disco. La vista en memoria absorbe los pins ajenos (coherencia sticky).
            # Solo gana el pin que ESTA operación fijó (``changed``): el resto de la vista en memoria puede ser vieja
            # (otro proceso rotó esa cuenta después de nuestra carga) y reescribirla devolvía la cuenta a su endpoint
            # quemado; los dos contenedores la alternaban de IP (pasada f5).
            # Sin archivo (aún no se escribió: disco de solo lectura, volumen lleno) o ilegible, la base es la memoria
            # (como antes): si no, los pins de esta corrida se perdían en cada guardado fallido y la cuenta cambiaba de IP.
            # Se lee por _read_pins_disk, como en la carga (la prueba f4 de dos procesos intercepta esa lectura).
            merged = self._read_pins_disk()
            if not merged and (not self.pins_path.exists() or self._pins_disco_o_none() is None):
                merged = dict(self._pins)
            elif changed is not None and changed in self._pins:
                merged[changed] = self._pins[changed]
            if removed is not None:
                merged.pop(removed, None)
            for viejo, nuevo in (renamed or {}).items():     # hide_identities: la identidad en claro → su alias
                if viejo in merged:
                    merged.setdefault(nuevo, merged.pop(viejo))
            disco = {k: self._a_disco(v) for k, v in merged.items()}
            nueva_vista = {k: self._de_disco(v) for k, v in disco.items()}
            # Tmp ÚNICO por escritura (pid+uuid): un tmp FIJO ('.tmp') hacía que dos escrituras concurrentes
            # (dos hilos/procesos) se pisaran el MISMO archivo → JSON torn que os.replace publicaba como pins reales,
            # y _load_pins luego fallaba y devolvía {} (se PERDÍAN TODOS los pins sticky → rotación de IP bajo perfil
            # caliente). Un nombre único por escritura elimina la colisión.
            tmp = self.pins_path.with_suffix(self.pins_path.suffix + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
            tmp.write_text(json.dumps(disco, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.pins_path)
            self._pins = nueva_vista             # solo si se escribió: si no, la memoria sigue con los pins de la corrida
        except Exception:  # noqa: BLE001 — persistir el pin es best-effort (en memoria sigue sticky esta corrida)
            if tmp is not None:
                try:
                    tmp.unlink()                   # limpiar el temporal si el replace falló
                except Exception:  # noqa: BLE001
                    pass

    # --- salud --------------------------------------------------------------------------------------
    def _available(self, ep: ProxyEndpoint, now: float) -> bool:
        return now >= self._cooldown_until.get(ep.url, 0.0)

    def _choose(self, healthy: List[ProxyEndpoint], disco: Optional[dict] = None) -> ProxyEndpoint:
        # Prefiere el trusted (institucional); con spread_identities, el de menos identidades fijadas (las de este
        # proceso y las que ``disco`` trae de otros); entre pares, el de menos fallos consecutivos recientes.
        if not self.spread_identities:
            return sorted(healthy, key=lambda e: (not e.trusted, self._consec.get(e.url, 0)))[0]
        pins = {k: self._de_disco(v) for k, v in (disco or {}).items()}
        pins.update(self._pins)
        fijadas = Counter(pins.values())
        return sorted(healthy, key=lambda e: (not e.trusted, fijadas.get(e.url, 0), self._consec.get(e.url, 0)))[0]

    # --- API ----------------------------------------------------------------------------------------
    def acquire(self, identity: str, domain: Optional[str] = None) -> ProxyEndpoint:
        """Endpoint de egreso para ``identity`` (sticky). ``EgressError`` si no hay ninguno sano (fail-closed:
        NUNCA se cae a la IP directa). NO auto-rota un pin caído (rotar resetea reputación → usa :meth:`rotate`)."""
        with self._lock, ExitStack() as pila:
            now = self._clock()
            clave = self._clave_id(identity)             # hide_identities: su alias, en memoria y en disco
            pinned_url = self._pins.get(clave)
            disco: dict = {}
            if not pinned_url and self.pins_path:
                # Otro proceso pudo fijarla DESPUÉS de nuestra carga: se relee el disco antes de elegir uno, para no
                # fijarla a otro endpoint y pisar su pin al guardar. Con el candado de disco tomado hasta guardar, dos
                # procesos que fijan a la vez la misma identidad nueva acaban en el mismo endpoint.
                pila.enter_context(self._candado_disco())
                disco = self._read_pins_disk()
                v = disco.get(clave)
                if v:
                    pinned_url = self._pins[clave] = self._de_disco(v)
            if pinned_url:
                ep = self._by_url.get(pinned_url)
                if ep is not None and self._available(ep, now):
                    return ep                             # sticky: misma identidad → mismo endpoint (reputación)
                if ep is not None:
                    raise EgressError(
                        f"endpoint fijado a identidad '{identity_label(identity)}' en cooldown → fail-closed (no IP "
                        "directa; usa rotate(identidad) para mover a otro endpoint, aceptando el coste de reputación)")
                if not self.repin_missing:
                    raise EgressError(
                        f"proxypool: el endpoint fijado a la identidad '{identity_label(identity)}' no está en este "
                        "pool → fail-closed (no se la mueve de IP en silencio; rotate(identidad) la mueve, aceptando "
                        "el coste de reputación, o repin_missing=True)")
                log.warning("proxypool: el endpoint fijado a la identidad '%s' no está en este pool; se reasigna "
                            "(repin_missing=True)", identity_label(identity))
            healthy = [ep for ep in self._endpoints if self._available(ep, now)]
            if not healthy:
                raise EgressError("proxypool: sin endpoint de egreso sano (todos en cooldown) → fail-closed, no IP directa")
            soltada = self._rotadas.pop(clave, None)
            if soltada is not None:
                # Tras rotate, OTRO endpoint: el viejo sano volvía a salir (el de menos identidades o el primero) y la
                # cuenta seguía en la misma IP sin aviso (pasada f6). Sin alternativa sana, el mismo (nunca IP directa).
                otros = [e for e in healthy if e.url != soltada]
                if otros:
                    healthy = otros
                else:
                    log.warning("proxypool: rotate de la identidad '%s' sin otro endpoint sano: sigue en el mismo",
                                identity_label(identity))
            ep = self._choose(healthy, disco)
            self._pins[clave] = ep.url
            self._save_pins(changed=clave)
            log.info("proxypool: identidad '%s' fijada a %s", identity_label(identity), ep.label or redact_url(ep.url))
            return ep

    def current(self, identity: str) -> Optional[ProxyEndpoint]:
        """El endpoint actualmente fijado a ``identity`` (sin adquirir uno nuevo), o None."""
        with self._lock:
            return self._by_url.get(self._pins.get(self._clave_id(identity), ""))

    def report(self, endpoint: Optional[ProxyEndpoint], *, systemic: bool,
               retry_after_s: Optional[float] = None) -> None:
        """Realimenta la salud de un endpoint. ``systemic=True`` (ban/429/503/ambiguo) → cooldown (honra
        ``retry_after_s`` si viene; si no, ``cooldown_s``). Un no-sistémico (éxito/dato) resetea la racha. Un
        sistémico que llega con el endpoint YA en cooldown es el mismo freno (otro worker que lo informa): no sube la
        racha; solo alarga la espera si trae un ``retry_after_s`` mayor."""
        if endpoint is None:
            return
        url = endpoint.url
        with self._lock:
            if not systemic:
                self._consec[url] = 0
                return
            now = self._clock()
            hasta = self._cooldown_until.get(url, 0.0)
            if now < hasta:
                # Ya está en cooldown: es el MISMO freno, informado por las peticiones que salieron antes del alto (cada
                # worker del lote informa el suyo). Un freno es un evento: no sube la racha (con 16 workers llegaba a
                # 300 s * 2**13 ≈ 28 días). Solo se alarga la espera si el sitio pide un Retry-After mayor.
                if retry_after_s and retry_after_s > 0 and now + float(retry_after_s) > hasta:
                    self._cooldown_until[url] = now + float(retry_after_s)
                return
            self._consec[url] = self._consec.get(url, 0) + 1
            base = retry_after_s if (retry_after_s and retry_after_s > 0) else self.cooldown_s
            # backoff: tras N sistémicos consecutivos, alarga el cooldown (2x por strike sobre el umbral)
            exp = min(max(0, self._consec[url] - self.breaker_threshold), 1100)   # 2**1024 ya no cabe en un float
            mult = 2 ** exp if self._consec[url] >= self.breaker_threshold else 1
            try:
                espera = float(base * mult)
            except OverflowError:                 # racha de ~1000+: no cabe en un float (ya era «para siempre»)
                espera = float("inf")
            self._cooldown_until[url] = self._clock() + espera
            log.warning("proxypool: endpoint %s en cooldown %.0fs (racha=%d%s)",
                        endpoint.label or redact_url(url), espera, self._consec[url],
                        ", trusted" if endpoint.trusted else "")

    def report_result(self, endpoint: Optional[ProxyEndpoint], result: "RunResult",
                      retry_after_s: Optional[float] = None) -> None:
        """Como :meth:`report` pero clasifica el fallo con ``is_systemic_failure`` (RunResult)."""
        self.report(endpoint, systemic=is_systemic_failure(result), retry_after_s=retry_after_s)

    def rotate(self, identity: str) -> None:
        """Suelta el pin de ``identity`` → el próximo ``acquire`` de esta instancia le asigna otro endpoint sano,
        aunque el viejo no esté en cooldown (sin alternativa sana, el mismo, con un aviso). Decisión EXPLÍCITA
        (rotar resetea la reputación del perfil): úsalo cuando el endpoint actual está quemado y hay alternativa."""
        with self._lock:
            clave = self._clave_id(identity)
            old = self._pins.pop(clave, None)
            if old:
                self._rotadas[clave] = old
            self._save_pins(removed=clave)         # `removed`: la fusión RMW no debe resucitar el pin desde disco
        if old:
            log.info("proxypool: identidad '%s' liberada de %s (rotación explícita)", identity_label(identity), redact_url(old))

    def with_proxy(self, config: "Config", identity: str, domain: Optional[str] = None) -> "Config":
        """``dataclasses.replace(config, proxy=<endpoint sano para identity>)``. ``EgressError`` si no hay egreso
        (fail-closed). Resuelve el proxy ANTES del navegador — browser.py queda intacto (Integration Option 2)."""
        ep = self.acquire(identity, domain)
        return dataclasses.replace(config, proxy=ep.url)

    def stats(self) -> dict:
        """Estado operativo: endpoints, cuáles en cooldown, pins vigentes (para observabilidad/alerta). Las URLs van
        SIN credenciales (:func:`~talos.http.redact_url`): esto se registra y se muestra."""
        with self._lock:
            now = self._clock()
            return {
                "endpoints": [redact_url(ep.url) for ep in self._endpoints],
                "en_cooldown": [redact_url(u) for u, until in self._cooldown_until.items() if now < until],
                "pins": {k: redact_url(v) for k, v in self._pins.items()},
            }
