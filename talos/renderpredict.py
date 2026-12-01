"""Predictor de render por ruta (opt-in, ``Config.render_predictor``).

``read(prefer_http=True)`` y el fast-path del runner intentan HTTP y, si no basta, caen al navegador. En una ruta que
SIEMPRE necesita navegador, el intento HTTP fallido se paga en cada lectura. Este módulo recuerda, por
(host, patrón de ruta), cuántas veces seguidas falló el intento HTTP; con historia suficiente se salta y se va
directo al navegador, y con una fracción de muestreo vuelve a probar HTTP para notar que la ruta cambió (como el
``RenderingTypePredictor`` de Crawlee).

RN-02: el predictor SOLO elige la vía; nunca convierte un fallo en éxito ni inventa un dato. Saltar HTTP no cambia
lo que el navegador devuelva.

Privacidad: el archivo NO guarda los segmentos de la ruta (pueden llevar ids, correos o tokens): cada segmento que no
es ``{n}`` se guarda como un HMAC-SHA256 truncado con una sal por instalación (archivo hermano ``<archivo>.sal``,
creado una vez; sin él, quien lea solo el JSON no puede adivinar rutas). El host sí queda en claro. Los archivos del
formato anterior (rutas en claro) se descartan al cargar: es solo una pista, se reaprende.

Persistencia opcional (JSON, escritura atómica con ``os.replace``, candado entre hilos). Entre procesos: «el último
gana» (cada proceso carga al abrir y reescribe su vista completa); basta porque el contenido es solo una pista.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import re
import threading
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from ._atomico import reemplazar
from ._hilo import proceso_id

HTTP, SKIP, PROBE = "http", "skip", "probe"

_ID = re.compile(r"^(?:\d+|[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|[0-9a-fA-F]{16,}|\d[\w.-]*\d)$")
_CAMPOS = ("http_ok", "http_fail", "racha", "saltos", "errores")
# Tope de rutas recordadas (LRU): los slugs (``/producto/camisa-azul-xl``) no se agrupan como los ids, así que cada
# página sería una entrada nueva y el JSON (que se reescribe en cada lectura) crecería sin fin.
MAX_RUTAS = 2000
_VERSION = 2                      # 2 = segmentos con HMAC; sin versión = formato en claro (se descarta)


def patron_ruta(url: str) -> tuple:
    """(host, patrón): los segmentos numéricos o tipo id pasan a ``{n}`` (``/p/123`` y ``/p/456`` comparten)."""
    p = urlsplit(url or "")
    segs = ["{n}" if _ID.match(s) else s.lower() for s in p.path.split("/")]
    return (p.hostname or "").lower(), "/".join(segs) or "/"


class RenderPredictor:
    """``decide(url)`` → ``HTTP`` (probar HTTP), ``SKIP`` (ir directo al navegador) o ``PROBE`` (muestreo: probar
    HTTP aunque la historia diga navegador). ``record(url, ok, decision)`` anota el resultado del intento HTTP."""

    def __init__(self, path: Optional[Path] = None, *, min_history: int = 3, sample: float = 0.1,
                 rng: Optional[random.Random] = None):
        self.path = Path(path) if path else None
        self.min_history = max(1, int(min_history))
        self.sample = min(1.0, max(0.0, float(sample)))
        self._rng = rng or random.Random()
        self._sal: Optional[bytes] = None
        self._lock = threading.Lock()
        self._d: Dict[str, Dict[str, int]] = {}
        self.mispredictions = 0                      # sondas que mostraron que HTTP ya bastaba
        if self.path is not None:
            self._load()

    def _sal_bytes(self) -> bytes:
        """Sal por instalación: la del archivo hermano ``.sal`` (se crea una vez, atómica) o, sin archivo, efímera."""
        if self._sal is None:
            sal = None
            if self.path is not None:
                sf = self.path.with_name(self.path.name + ".sal")
                for _ in range(2):
                    try:
                        sal = bytes.fromhex(sf.read_text(encoding="ascii").strip())
                        if len(sal) >= 16:
                            break
                        sal = None
                    except (OSError, ValueError):
                        sal = None
                    try:
                        sf.parent.mkdir(parents=True, exist_ok=True)
                        fd = os.open(sf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                        with os.fdopen(fd, "w", encoding="ascii") as f:
                            f.write(os.urandom(32).hex())
                    except OSError:
                        pass                          # ya existe (otro proceso) o no se puede escribir: se relee
            self._sal = sal or os.urandom(32)
        return self._sal

    def _key(self, url: str) -> str:
        h, p = patron_ruta(url)
        sal = self._sal_bytes()
        segs = [s if s in ("", "{n}") else hmac.new(sal, s.encode("utf-8"), hashlib.sha256).hexdigest()[:12]
                for s in p.split("/")]
        return f"{h}|{'/'.join(segs)}"

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if raw.get("v") != _VERSION:
                return                                # formato anterior (rutas en claro): se parte de cero
            for k, v in list((raw.get("rutas") or {}).items())[-MAX_RUTAS:]:
                self._d[k] = {n: int(v.get(n, 0)) for n in _CAMPOS}
            self.mispredictions = int(raw.get("mispredicciones", 0))
        except (OSError, ValueError, AttributeError, TypeError):
            self._d = {}                              # archivo ausente o dañado: se parte de cero

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f"{self.path.name}.{proceso_id()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps({"v": _VERSION, "rutas": self._d, "mispredicciones": self.mispredictions},
                                      ensure_ascii=False), encoding="utf-8", newline="\n")
            reemplazar(tmp, self.path)
        except OSError:
            pass                                      # una pista que no se puede guardar no tumba la lectura

    def _usar(self, k: str) -> Optional[Dict[str, int]]:
        """La entrada de ``k``, marcada como la más reciente del LRU (``None`` si no hay)."""
        e = self._d.pop(k, None)
        if e is not None:
            self._d[k] = e
        return e

    def decide(self, url: str) -> str:
        with self._lock:
            e = self._usar(self._key(url))
            if not e or e["racha"] < self.min_history:
                return HTTP
            if self._rng.random() < self.sample:
                return PROBE
            e["saltos"] += 1
            self._save()
            return SKIP

    def record(self, url: str, ok: bool, decision: str = HTTP, *, transient: bool = False) -> None:
        """Anota el resultado de un intento HTTP (``ok`` = la vía HTTP bastó). No llamar tras un SKIP.

        ``transient=True`` (timeout, error de conexión, 5xx, freno 403/429) con ``ok=False``: un fallo de red no dice
        nada del render de la ruta, así que NO se anota (ni suma racha ni la rompe)."""
        if transient and not ok:
            return
        with self._lock:
            k = self._key(url)
            e = self._usar(k)
            if e is None:
                while len(self._d) >= MAX_RUTAS:              # sale la menos usada
                    self._d.pop(next(iter(self._d)))
                e = self._d[k] = dict.fromkeys(_CAMPOS, 0)
            if ok:
                if decision == PROBE:
                    self.mispredictions += 1          # se predijo «navegador» y HTTP bastaba
                    e["errores"] += 1
                e["http_ok"] += 1
                e["racha"] = 0
            else:
                e["http_fail"] += 1
                e["racha"] += 1
            self._save()

    def stats(self, url: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._d.get(self._key(url), {}), mispredicciones=self.mispredictions)


_REG: Dict[str, RenderPredictor] = {}
_REG_LOCK = threading.Lock()


def para_config(cfg: Any) -> Optional[RenderPredictor]:
    """Predictor compartido (por archivo) según ``Config.render_predictor``: ``False``/``None`` = apagado (None),
    ``True`` = ``<storage_dir>/render_predictor.json``, texto/ruta = ese archivo."""
    v = getattr(cfg, "render_predictor", False)
    if v is None or v is False or v == "":
        return None
    if v is True:
        sd = getattr(cfg, "storage_dir", None)
        if sd is None:
            return None
        v = Path(sd) / "render_predictor.json"
    k = str(Path(v).absolute())
    with _REG_LOCK:
        if k not in _REG:
            _REG[k] = RenderPredictor(Path(v))
        return _REG[k]
