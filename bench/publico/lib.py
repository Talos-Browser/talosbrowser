"""Biblioteca del arnés del banco público tareas de WebVoyager, muestra, memo, bloqueos, juez y estadística.

Todo lo de aquí es PURO (sin red ni navegador) salvo ``juzgar``, que llama al modelo juez que le pasen.
El dataset NO está en el repo: vive en ``~/talos-bench-publico/datos/`` (o bajo ``TALOS_BENCH_PUBLICO``; lo baja ``bajar_datos.py``).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

RAIZ = Path(os.environ.get("TALOS_BENCH_PUBLICO") or (Path.home() / "talos-bench-publico"))
DATOS = RAIZ / "datos"
CORRIDAS = RAIZ / "corridas"
AQUI = Path(__file__).resolve().parent
MEMO_DIR = AQUI.parent / "llm_real"

# ---------------------------------------------------------------------------------------------------------------
# Tareas
# ---------------------------------------------------------------------------------------------------------------
_CUENTA_RE = re.compile(r"\b(log ?in|sign ?in|my account|my cart|my orders|wish ?list|saved (?:list|recipes)|"
                        r"my profile|subscribe|create an account|register)\b", re.I)
# «dato»: la tarea pide devolver un valor (qué, cuánto, cuál…). «estado»: pide dejar la página en cierto estado
# (buscar, filtrar, ordenar, mostrar). Heurística por palabras: la tabla del piloto dice cuántas caen en cada una.
_DATO_RE = re.compile(r"\b(what|which|who|whom|when|where|how (?:many|much|long|far|old|tall|big)|tell me|"
                      r"provide|give me|list (?:the|all)|identify|find (?:the|out)|name (?:the|a)|calculate|"
                      r"compute|compare|summari[sz]e|determine|check (?:the|if|whether)|is there|are there|"
                      r"how do|convert|solve|look up the)\b", re.I)


_VENCIDA_RE = re.compile(r"\b(?:19\d\d|20[01]\d|202[0-5])\b")


def vencida(ques: str) -> bool:
    """El enunciado fija una fecha de un año ya pasado (vuelos, reservas, eventos): imposible de cumplir hoy."""
    return bool(_VENCIDA_RE.search(ques))


def cargar_tareas(datos: Path = DATOS) -> list[dict]:
    """Tareas de WebVoyager con su tipo de referencia (golden/possible) y la clasificación del arnés."""
    ref = json.loads((datos / "reference_answer.json").read_text(encoding="utf-8"))
    tipo_ref: dict[str, str] = {}
    for sitio, bloque in ref.items():
        for a in bloque.get("answers", []):
            tipo_ref[f"{sitio}--{a['id']}"] = a.get("type", "")
    out = []
    for linea in (datos / "WebVoyager_data.jsonl").read_text(encoding="utf-8").splitlines():
        if not linea.strip():
            continue
        t = json.loads(linea)
        out.append({"id": t["id"], "sitio": t["web_name"], "ques": t["ques"], "web": t["web"],
                    "ref_tipo": tipo_ref.get(t["id"], ""), "tipo": clasificar_tipo(t["ques"]),
                    "requiere_cuenta": requiere_cuenta(t["ques"]), "vencida": vencida(t["ques"])})
    return out


def requiere_cuenta(ques: str) -> bool:
    return bool(_CUENTA_RE.search(ques))


def clasificar_tipo(ques: str) -> str:
    """'dato' (buscar un dato) o 'estado' (llegar a un estado). Sin pregunta de valor → 'estado'."""
    return "dato" if _DATO_RE.search(ques) else "estado"


def muestra_piloto(tareas: list[dict], por_sitio: int = 2, semilla: int = 20261022) -> list[dict]:
    """Estratifica: por sitio, la mitad corta y la larga del enunciado (proxy de dificultad: más restricciones =
    texto más largo), sin tareas que piden cuenta ni con fecha vencida. Determinista con la semilla."""
    rng = random.Random(semilla)
    sitios = sorted({t["sitio"] for t in tareas})
    out: list[dict] = []
    for s in sitios:
        c = sorted((t for t in tareas if t["sitio"] == s and not t["requiere_cuenta"] and not t["vencida"]), key=lambda t: len(t["ques"]))
        if len(c) < por_sitio:
            out.extend(c)
            continue
        # por_sitio tramos iguales por longitud; una tarea al azar de cada tramo
        n = len(c)
        for k in range(por_sitio):
            tramo = c[k * n // por_sitio:(k + 1) * n // por_sitio]
            out.append(rng.choice(tramo))
    return out


# ---------------------------------------------------------------------------------------------------------------
# Estadística
# ---------------------------------------------------------------------------------------------------------------
def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float, float]:
    """(p, bajo, alto) del intervalo de Wilson al 95 %. n=0 → (nan, nan, nan)."""
    if n <= 0:
        return (float("nan"),) * 3
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return p, max(0.0, c - h), min(1.0, c + h)


def media_p90(xs: list[float]) -> tuple[float, float]:
    xs = sorted(xs)
    if not xs:
        return (float("nan"), float("nan"))
    p90 = xs[min(len(xs) - 1, math.ceil(0.9 * len(xs)) - 1)]
    return sum(xs) / len(xs), p90


# ---------------------------------------------------------------------------------------------------------------
# Bloqueos
# ---------------------------------------------------------------------------------------------------------------
_BLOQUEO_FUERTE = (
    "unusual traffic", "are you a robot", "not a robot", "verify you are human", "verifying you are human",
    "verify you're human", "just a moment", "attention required", "access denied", "pardon our interruption",
    "press & hold", "press and hold", "robot check", "enable javascript and cookies to continue",
    "request blocked", "too many requests", "403 forbidden", "429 too many", "checking your browser",
    "performing security verification", "security check", "automated queries", "/sorry/index",
    "sorry, we just need to make sure", "to continue, please type the characters", "bot detection",
    "experiencing an access issue",
)
_NOTA_BLOQUEO_RE = re.compile(r"block|bloque|captcha|access (?:issue|denied)|acceso denegado|403|429|unusual traffic|"
                              r"tr[aá]fico inusual|cloudflare|robot", re.I)


def nota_de_bloqueo(nota: str) -> bool:
    """El agente se rindió (o no llegó) y su propia nota habla de un bloqueo: se cuenta como bloqueo."""
    return bool(_NOTA_BLOQUEO_RE.search(nota or ""))


def bloqueo_en_evidencia(carpeta: Path) -> Optional[str]:
    """Relee el HTML de evidencia de la corrida (``carpeta/ev``) y busca una página de bloqueo. Sirve para
    reclasificar corridas hechas con una lista de frases más corta."""
    for h in sorted(Path(carpeta, "ev").glob("*.html")):
        crudo = h.read_text(encoding="utf-8", errors="replace")
        t = re.sub(r"<(script|style)\b.*?</\1>", " ", crudo, flags=re.S | re.I)
        t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t)).strip()
        m = re.search(r"<title[^>]*>(.*?)</title>", crudo, re.S | re.I)
        b = detectar_bloqueo(t, (m.group(1) if m else ""))
        if b:
            return b
    return None
_BLOQUEO_DEBIL = ("captcha", "recaptcha", "cloudflare", "forbidden", "blocked")


def detectar_bloqueo(texto: str, titulo: str = "", url: str = "") -> Optional[str]:
    """Motivo del bloqueo visto en la página final (captcha, 403/429, tráfico inusual, reto de Cloudflare) o None.
    Frases fuertes en cualquier parte; palabras débiles solo si la página es corta (una página de reto lo es)."""
    t = f"{titulo}\n{url}\n{texto}".lower()
    for f in _BLOQUEO_FUERTE:
        if f in t[:6000]:
            return f
    if len(texto) < 1500:
        for f in _BLOQUEO_DEBIL:
            if f in t:
                return f
    return None


class Freno:
    """Freno por sitio: dos bloqueos seguidos y el sitio queda cerrado para el resto de tareas (de cualquier modelo,
    porque la IP es la misma). Persistente en un JSON; seguro entre hilos."""

    def __init__(self, ruta: Path, umbral: int = 2):
        self.ruta, self.umbral, self._lk = Path(ruta), umbral, threading.Lock()
        try:
            self.estado: dict[str, dict] = json.loads(self.ruta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.estado = {}

    def cerrado(self, sitio: str) -> bool:
        with self._lk:
            return bool(self.estado.get(sitio, {}).get("cerrado"))

    def registrar(self, sitio: str, bloqueado: bool) -> None:
        with self._lk:
            e = self.estado.setdefault(sitio, {"seguidos": 0, "cerrado": False, "bloqueos": 0})
            if bloqueado:
                e["seguidos"] += 1
                e["bloqueos"] += 1
                if e["seguidos"] >= self.umbral:
                    e["cerrado"] = True
            else:
                e["seguidos"] = 0
            self.ruta.parent.mkdir(parents=True, exist_ok=True)
            self.ruta.write_text(json.dumps(self.estado, indent=1), encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------------------------------------------
# Memo del LLM (repetir sin costo)
# ---------------------------------------------------------------------------------------------------------------
class MemoModelo:
    """Envuelve un ``ExtractionModel``: cachea ``extract`` por (modelo, instrucción, schema, contenido) y cuenta
    tokens por fase (``fase`` = 'explore' | 'respuesta' | …). Un acierto del memo no gasta tokens reales pero suma
    los que costó la primera vez a ``tokens_memo`` (para poder repetir una corrida sin perder la cifra de costo).
    No guarda claves: solo respuestas ya validadas. ``memo_nuevo`` son las entradas de ESTA corrida (el proceso padre
    las funde en el archivo común, así los subprocesos no se pisan al escribir)."""

    def __init__(self, interno: Any, alias: str, memo_base: Optional[dict] = None):
        self.interno, self.alias = interno, alias
        self.memo_base = memo_base or {}
        self.memo_nuevo: dict[str, dict] = {}
        self.fase = "explore"
        self.por_fase: dict[str, dict] = {}
        self.aciertos = 0
        self.llamadas = 0

    def __getattr__(self, nombre):            # lo demás (read_captcha…) pasa al modelo real
        return getattr(self.interno, nombre)

    @staticmethod
    def clave(alias: str, content: str, schema, instruction: Optional[str]) -> str:
        h = hashlib.sha256()
        for parte in (alias, getattr(schema, "__name__", str(schema)), json.dumps(schema.model_json_schema(), sort_keys=True),
                      instruction or "", content):
            h.update(parte.encode("utf-8"))
            h.update(b"\0")
        return h.hexdigest()

    def _sumar(self, ent, real: bool) -> None:
        f = self.por_fase.setdefault(self.fase, {"llamadas": 0, "entrada": 0, "salida": 0, "memo": 0, "tokens_memo": 0})
        f["llamadas"] += 1
        if real:
            f["entrada"] += ent["in"]
            f["salida"] += ent["out"]
        else:
            f["memo"] += 1
            f["tokens_memo"] += ent["in"] + ent["out"]

    def extract(self, content: str, schema, instruction: Optional[str] = None):
        self.llamadas += 1
        k = self.clave(self.alias, content, schema, instruction)
        ent = self.memo_base.get(k) or self.memo_nuevo.get(k)
        if ent is not None:
            self.aciertos += 1
            self._sumar(ent, False)
            return schema.model_validate(ent["r"])
        antes = len(self.interno.usage_log)
        r = self.interno.extract(content, schema, instruction)
        nuevos = self.interno.usage_log[antes:]
        ent = {"r": r.model_dump(mode="json"), "in": sum(u["prompt_tokens"] for u in nuevos),
               "out": sum(u["completion_tokens"] for u in nuevos)}
        self.memo_nuevo[k] = ent
        self._sumar(ent, True)
        return r

    def tokens_reales(self) -> int:
        return sum(f["entrada"] + f["salida"] for f in self.por_fase.values())


def cargar_memo(alias: str) -> dict:
    p = MEMO_DIR / f"memo_publico_{alias}.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def fundir_memo(alias: str, nuevo: dict) -> None:
    if not nuevo:
        return
    m = cargar_memo(alias)
    m.update(nuevo)
    MEMO_DIR.mkdir(parents=True, exist_ok=True)
    (MEMO_DIR / f"memo_publico_{alias}.json").write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8",
                                                          newline="\n")


# ---------------------------------------------------------------------------------------------------------------
# Juez (WebVoyager, método oficial: evaluation/auto_eval.py, Apache-2.0, MinorJerry/WebVoyager)
# ---------------------------------------------------------------------------------------------------------------
from .juez_prompts import SYSTEM_PROMPT, USER_PROMPT  # noqa: E402


def parse_veredicto(texto: str) -> Optional[int]:
    """Igual que el oficial: 'NOT SUCCESS' → 0, 'SUCCESS' → 1, ninguno → None (veredicto no concluyente)."""
    if "NOT SUCCESS" in texto:
        return 0
    if "SUCCESS" in texto:
        return 1
    return None


def juzgar(juez: Any, tarea: str, respuesta: str, imagen_b64: Optional[str], *, max_tokens: int = 1000) -> dict:
    """Pide el veredicto al modelo juez (``OpenAICompatModel``, razonamiento apagado). Devuelve
    ``{veredicto, texto, tokens_in, tokens_out, con_imagen}``. Con imagen: la captura final, como el oficial."""
    user = USER_PROMPT.replace("<task>", tarea).replace("<answer>", respuesta or "(sin respuesta)").replace(
        "<num>", "1" if imagen_b64 else "0")
    contenido: list[dict] = [{"type": "text", "text": user}]
    if imagen_b64:
        contenido.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{imagen_b64}"}})
    contenido.append({"type": "text", "text": "Your verdict:\n"})
    extra = {"extra_body": {"reasoning_effort": "none"}}
    t0 = time.time()
    r = juez._client.chat.completions.create(
        model=juez.model, temperature=0, max_tokens=max_tokens, **extra,
        messages=[{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": contenido}])
    juez._record_usage(r, "juez")
    msg = r.choices[0].message
    texto = (msg.content or "").strip() or (getattr(msg, "reasoning_content", "") or "").strip()
    u = getattr(r, "usage", None)
    return {"veredicto": parse_veredicto(texto), "texto": texto, "con_imagen": bool(imagen_b64),
            "tokens_in": int(getattr(u, "prompt_tokens", 0) or 0), "tokens_out": int(getattr(u, "completion_tokens", 0) or 0),
            "segundos": round(time.time() - t0, 1)}
