"""Orquestador del piloto del banco público: muestra, corrida cortés, juez cruzado, repetición sin LLM e informe.

    python -m bench.publico.piloto muestra
    python -m bench.publico.piloto correr  --alias qwen mimo [--max-steps 15] [--tope 3000000]
    python -m bench.publico.piloto juzgar
    python -m bench.publico.piloto repro   --alias qwen mimo
    python -m bench.publico.piloto informe

Cortesía (la IP que uses no debe quedar señalada): como mucho 3 tareas a la vez, nunca dos en el mismo sitio, una
pausa de 5 a 10 s entre tareas del mismo sitio y freno por sitio tras 2 bloqueos seguidos (``lib.Freno``). Nada de
reintentos, rotación de IP, cambio de huella ni resolución de retos.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from . import lib

REPO = Path(__file__).resolve().parents[2]
RESULTADOS = Path(__file__).resolve().parent / "resultados"
OTRO = {"qwen": "mimo", "mimo": "qwen"}
TIMEOUT_TAREA = 1200
MAX_PAR = 3
OBS = ""        # modo de observación de explore ("" = el clásico del piloto original); separa carpetas, frenos e informe


def _sfx() -> str:
    return f"_{OBS}" if OBS else ""


# ---------------------------------------------------------------------------------------------------------------
# Programador cortés (puro: lo prueban los tests con trabajos falsos)
# ---------------------------------------------------------------------------------------------------------------
def programar(trabajos: list[dict], *, max_par: int = MAX_PAR, pausa: tuple[float, float] = (5.0, 10.0),
              dormir: Callable[[float], None] = time.sleep, reloj: Callable[[], float] = time.monotonic,
              rng: Optional[random.Random] = None) -> list[dict]:
    """Corre ``trabajos`` (cada uno ``{"sitio", "id", "ejecutar": fn() -> dict, "saltar": fn() -> Optional[str]}``)
    con ≤ ``max_par`` a la vez, nunca dos del mismo sitio y con ``pausa`` entre dos del mismo sitio. ``saltar``
    se consulta justo antes de lanzar: si devuelve un motivo el trabajo no corre y su resultado es ese motivo.
    Devuelve los resultados en el orden de ``trabajos``."""
    rng = rng or random.Random()
    lock = threading.Lock()
    pendientes = list(range(len(trabajos)))
    activos: set[str] = set()
    libre_desde: dict[str, float] = {}
    out: list[Optional[dict]] = [None] * len(trabajos)

    def tomar() -> Optional[int]:
        """Índice del primer trabajo lanzable ahora; -1 si hay que esperar; None si no queda nada."""
        with lock:
            if not pendientes:
                return None
            for i in list(pendientes):
                t = trabajos[i]
                motivo = t["saltar"]() if t.get("saltar") else None
                if motivo:
                    pendientes.remove(i)
                    out[i] = {"id": t["id"], "sitio": t["sitio"], "estado": motivo}
                    return -2
                if t["sitio"] in activos or reloj() < libre_desde.get(t["sitio"], 0.0):
                    continue
                pendientes.remove(i)
                activos.add(t["sitio"])
                return i
            return -1

    def obrero() -> None:
        while True:
            i = tomar()
            if i is None:
                return
            if i == -2:
                continue
            if i == -1:
                dormir(1.0)
                continue
            t = trabajos[i]
            try:
                out[i] = t["ejecutar"]()
            except Exception as exc:  # noqa: BLE001 — un trabajo roto no tumba el lote
                out[i] = {"id": t["id"], "sitio": t["sitio"], "estado": "error", "nota": f"{type(exc).__name__}: {exc!s:.200}"}
            finally:
                with lock:
                    activos.discard(t["sitio"])
                    libre_desde[t["sitio"]] = reloj() + rng.uniform(*pausa)

    with ThreadPoolExecutor(max_workers=max_par) as ex:
        for f in [ex.submit(obrero) for _ in range(max_par)]:
            f.result()
    return [o or {} for o in out]


def _lanzar(args: list[str], timeout: int) -> int:
    """Subproceso propio con árbol propio: al vencer el plazo se mata SOLO este árbol."""
    env = dict(os.environ, PYTHONPATH=str(REPO), PYTHONIOENCODING="utf-8")
    kw = {"creationflags": 0x200} if os.name == "nt" else {"start_new_session": True}   # CREATE_NEW_PROCESS_GROUP
    p = subprocess.Popen([sys.executable, "-m", *args], cwd=REPO, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    try:
        return p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
        else:
            import signal
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        return -9


# ---------------------------------------------------------------------------------------------------------------
# Comandos
# ---------------------------------------------------------------------------------------------------------------
def _carpeta(alias: str, tid: str) -> Path:
    return lib.CORRIDAS / f"{alias}{_sfx()}" / tid.replace("--", "__").replace(" ", "_")


def _muestra() -> list[dict]:
    return json.loads((RESULTADOS / "muestra_piloto.json").read_text(encoding="utf-8"))["tareas"]


def cmd_muestra(_a) -> None:
    tareas = lib.cargar_tareas()
    m = lib.muestra_piloto(tareas)
    RESULTADOS.mkdir(exist_ok=True)
    por_tipo: dict[str, int] = {}
    for t in m:
        por_tipo[t["tipo"]] = por_tipo.get(t["tipo"], 0) + 1
    doc = {"banco": "WebVoyager (MinorJerry/WebVoyager, Apache-2.0)", "semilla": 20261022, "por_sitio": 2,
           "total_banco": len(tareas), "por_tipo": por_tipo,
           "tareas": [{k: t[k] for k in ("id", "sitio", "tipo", "ref_tipo")} for t in m]}
    (RESULTADOS / "muestra_piloto.json").write_text(json.dumps(doc, indent=1), encoding="utf-8", newline="\n")
    print(len(m), "tareas;", por_tipo)


def cmd_correr(a) -> None:
    por_id = {t["id"]: t for t in lib.cargar_tareas()}
    muestra = [por_id[t["id"]] for t in _muestra()]
    freno = lib.Freno(lib.RAIZ / f"frenos{_sfx()}.json")
    gastado = {al: _tokens_previos(al) for al in a.alias}
    lk = threading.Lock()
    reserva_juez = 150_000

    def hacer(alias: str, t: dict) -> Callable[[], dict]:
        def run() -> dict:
            out = _carpeta(alias, t["id"])
            rj = out / "resultado.json"
            if rj.is_file():                                   # ya corrida: no se repite (usar otro nombre de carpeta)
                return json.loads(rj.read_text(encoding="utf-8"))
            _lanzar(["bench.publico.tarea", "explorar", "--alias", alias, "--id", t["id"], "--out", str(out),
                     "--max-steps", str(a.max_steps), *(["--observacion", OBS] if OBS else [])], TIMEOUT_TAREA)
            if rj.is_file():
                r = json.loads(rj.read_text(encoding="utf-8"))
            else:
                r = {"id": t["id"], "sitio": t["sitio"], "tipo": t["tipo"], "alias": alias, "estado": "error",
                     "nota": "el proceso de la tarea no dejó resultado (plazo vencido o caída)", "bloqueo": None,
                     "tokens": {"reales": 0}}
                out.mkdir(parents=True, exist_ok=True)
                rj.write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
            freno.registrar(t["sitio"], bool(r.get("bloqueo")))
            with lk:
                gastado[alias] += r.get("tokens", {}).get("reales", 0)
            return r
        return run

    def saltar(alias: str, t: dict) -> Callable[[], Optional[str]]:
        def f() -> Optional[str]:
            if (_carpeta(alias, t["id"]) / "resultado.json").is_file():
                return None
            if t["requiere_cuenta"]:
                return "requiere_cuenta"
            if freno.cerrado(t["sitio"]):
                return "bloqueado"
            if gastado[alias] >= a.tope - reserva_juez:
                return "tope_tokens"
            return None
        return f

    trabajos = []
    for t in muestra:                      # intercalado: los dos modelos de una tarea van seguidos
        for al in a.alias:
            trabajos.append({"id": f"{al}:{t['id']}", "sitio": t["sitio"], "ejecutar": hacer(al, t), "saltar": saltar(al, t)})
    res = programar(trabajos)
    for al in a.alias:
        nuevo: dict = {}
        for t in muestra:
            p = _carpeta(al, t["id"]) / "memo_nuevo.json"
            if p.is_file():
                nuevo.update(json.loads(p.read_text(encoding="utf-8")))
        lib.fundir_memo(al, nuevo)
    for r in res:
        if r.get("estado") in ("bloqueado", "requiere_cuenta", "tope_tokens"):
            al, tid = r["id"].split(":", 1)
            out = _carpeta(al, tid)
            out.mkdir(parents=True, exist_ok=True)
            (out / "resultado.json").write_text(json.dumps({**r, "id": tid, "alias": al, "bloqueo": None,
                                                            "tokens": {"reales": 0}}, indent=1), encoding="utf-8", newline="\n")
    print({al: gastado[al] for al in a.alias}, "tokens reales (agente)")


def _tokens_previos(alias: str) -> int:
    n = 0
    for p in (lib.CORRIDAS / f"{alias}{_sfx()}").glob("*/resultado.json"):
        try:
            n += json.loads(p.read_text(encoding="utf-8")).get("tokens", {}).get("reales", 0)
        except (OSError, ValueError):
            pass
    return n


def _leer(alias: str, tid: str) -> Optional[dict]:
    p = _carpeta(alias, tid) / "resultado.json"
    try:
        r = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # Reclasifica con la lista de frases actual: la corrida pudo hacerse con una más corta.
    if r.get("estado") == "ok" and not r.get("bloqueo"):
        r["bloqueo"] = lib.bloqueo_en_evidencia(p.parent) or (
            "nota_del_agente" if not r.get("llego") and lib.nota_de_bloqueo(r.get("nota", "")) else None)
    return r


def cmd_juzgar(a) -> None:
    sys.path.insert(0, str(REPO / "bench"))
    from llm_api import modelo as mk
    por_id = {t["id"]: t for t in lib.cargar_tareas()}
    jueces = {al: mk(al, extract_reasoning_effort="none") for al in ("qwen", "mimo")}
    for alias in a.alias:
        juez = jueces[OTRO[alias]]
        for t in _muestra():
            r = _leer(alias, t["id"])
            vp = _carpeta(alias, t["id"]) / "veredicto.json"
            if r is None or vp.is_file():
                continue
            if r.get("estado") != "ok" or r.get("bloqueo") or "respuesta" not in r:
                v = {"veredicto": 0, "motivo": "sin_juicio", "juez": OTRO[alias]}
            else:
                jpg = _carpeta(alias, t["id"]) / "final_1.jpg"
                import base64
                b64 = base64.b64encode(jpg.read_bytes()).decode() if jpg.is_file() else None
                try:
                    v = lib.juzgar(juez, por_id[t["id"]]["ques"], r["respuesta"], b64)
                    if v["veredicto"] is None:                  # sin veredicto claro: una segunda lectura
                        v = lib.juzgar(juez, por_id[t["id"]]["ques"], r["respuesta"], b64)
                except Exception as exc:  # noqa: BLE001
                    v = {"veredicto": None, "motivo": f"juez falló: {type(exc).__name__}", "juez": OTRO[alias]}
                v["juez"] = OTRO[alias]
            vp.write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
            print(alias, t["id"], v.get("veredicto"))
            # Modo indexado: además se juzga la respuesta que el agente dio al llegar (con cita literal), si la hubo.
            cp = _carpeta(alias, t["id"]) / "veredicto_cita.json"
            if r.get("answer") and not r.get("bloqueo") and not cp.is_file():
                jpg = _carpeta(alias, t["id"]) / "final_1.jpg"
                import base64
                b64 = base64.b64encode(jpg.read_bytes()).decode() if jpg.is_file() else None
                try:
                    vc = lib.juzgar(juez, por_id[t["id"]]["ques"], r["answer"], b64)
                except Exception as exc:  # noqa: BLE001
                    vc = {"veredicto": None, "motivo": f"juez falló: {type(exc).__name__}"}
                vc["juez"] = OTRO[alias]
                cp.write_text(json.dumps(vc, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")


def cmd_repro(a) -> None:
    trabajos = []
    for alias in a.alias:
        for t in _muestra():
            vp = _carpeta(alias, t["id"]) / "veredicto.json"
            if not vp.is_file() or json.loads(vp.read_text(encoding="utf-8")).get("veredicto") != 1:
                continue
            out = _carpeta(alias, t["id"])
            if (out / "repro_2_3.json").is_file():
                continue
            trabajos.append({"id": f"{alias}:{t['id']}", "sitio": t["sitio"], "saltar": None,
                             "ejecutar": (lambda o=out, al=alias, tid=t["id"]: (
                                 _lanzar(["bench.publico.tarea", "repro", "--alias", al, "--id", tid, "--out", str(o)],
                                         TIMEOUT_TAREA), {"id": tid})[1])})
    programar(trabajos)
    print(len(trabajos), "tareas repetidas")


# ---------------------------------------------------------------------------------------------------------------
# Informe
# ---------------------------------------------------------------------------------------------------------------
def causa_falla(r: dict, v: dict) -> Optional[str]:
    """Causa de la falla o None si salió bien. Reglas fijas (heurística fija, documentada aquí)."""
    if v.get("veredicto") == 1:
        return None
    est = r.get("estado")
    if est in ("bloqueado", "requiere_cuenta", "tope_tokens"):
        return est
    if r.get("bloqueo"):
        return "bloqueado"
    if est == "error" or r.get("causa_explore") == "error" or (r.get("replay1") or {}).get("error"):
        return "error_de_talos"
    if v.get("veredicto") is None:
        return "sin_veredicto"
    c = r.get("causa_explore")
    if c == "give_up":
        return "mala_lectura_de_la_tarea"
    if c == "pasos_agotados":
        return "elemento_no_hallado" if r.get("acciones_fallidas", 0) >= 3 else "pasos_agotados"
    return "respuesta_equivocada"


def _url_base(u: str) -> str:
    return (u or "").split("?")[0].split("#")[0]


def reproduce(r: dict, rep: dict) -> bool:
    """Las 3 corridas sin LLM (la 1 está en ``resultado.json``) dan ok, sin bloqueo y el mismo dato y la misma URL."""
    r1 = r.get("replay1") or {}
    if not r1.get("ok"):
        return False
    base = (json.dumps(r1.get("data"), sort_keys=True), _url_base(r1.get("url", "")))
    for n in ("2", "3"):
        x = rep.get(n)
        if not x or not x.get("ok") or x.get("bloqueo"):
            return False
        if (json.dumps(x.get("data"), sort_keys=True), _url_base(x.get("url", ""))) != base:
            return False
    return True


def _fila(alias: str, t: dict) -> dict:
    r = _leer(alias, t["id"]) or {"estado": "sin_correr"}
    vp = _carpeta(alias, t["id"]) / "veredicto.json"
    v = json.loads(vp.read_text(encoding="utf-8")) if vp.is_file() else {}
    rp = _carpeta(alias, t["id"]) / "repro_2_3.json"
    rep = json.loads(rp.read_text(encoding="utf-8")) if rp.is_file() else None
    fila = {"id": t["id"], "sitio": t["sitio"], "tipo": t["tipo"], "ref_tipo": t["ref_tipo"], "estado": r.get("estado"),
            "bloqueo": r.get("bloqueo") or (r.get("estado") == "bloqueado" and "freno_sitio") or None,
            "llego": r.get("llego"), "nota": r.get("nota"), "veredicto": v.get("veredicto"), "juez": v.get("juez"),
            "con_imagen": v.get("con_imagen"), "tokens": (r.get("tokens") or {}).get("reales", 0),
            "tokens_juez": v.get("tokens_in", 0) + v.get("tokens_out", 0),
            "segundos": r.get("segundos"), "pasos_receta": r.get("pasos_receta"), "campos": r.get("campos")}
    fila["causa"] = causa_falla(r, v)
    cp = _carpeta(alias, t["id"]) / "veredicto_cita.json"
    if r.get("answer"):             # solo modo indexado: respuesta del agente con cita literal en la página
        fila["con_cita"] = True
        fila["veredicto_cita"] = json.loads(cp.read_text(encoding="utf-8")).get("veredicto") if cp.is_file() else None
    if v.get("veredicto") == 1:
        fila["reproduce"] = None if rep is None else reproduce(r, rep)
    return fila


def tasa(filas: list[dict]) -> dict:
    n = len(filas)
    k = sum(1 for f in filas if f["veredicto"] == 1)
    p, lo, hi = lib.wilson(k, n)
    return {"n": n, "exitos": k, "tasa": round(p, 3) if n else None, "ic95": [round(lo, 3), round(hi, 3)] if n else None}


def resumen(filas: list[dict]) -> dict:
    sin_bloq = [f for f in filas if f["causa"] != "bloqueado"]
    corridas = [f for f in filas if f["estado"] in ("ok", "error")]
    media_t, p90_t = lib.media_p90([f["tokens"] for f in corridas])
    media_s, p90_s = lib.media_p90([f["segundos"] for f in corridas if f["segundos"] is not None])
    exitos = [f for f in filas if f["veredicto"] == 1]
    med = [f for f in exitos if f.get("reproduce") is not None]
    causas: dict[str, int] = {}
    for f in filas:
        if f["causa"]:
            causas[f["causa"]] = causas.get(f["causa"], 0) + 1
    return {"con_bloqueos": tasa(filas), "sin_bloqueos": tasa(sin_bloq),
            "por_tipo": {tp: {"con_bloqueos": tasa([f for f in filas if f["tipo"] == tp]),
                              "sin_bloqueos": tasa([f for f in sin_bloq if f["tipo"] == tp])} for tp in ("dato", "estado")},
            "tokens_por_tarea": {"media": round(media_t), "p90": round(p90_t), "total": sum(f["tokens"] for f in filas)},
            "segundos_por_tarea": {"media": round(media_s, 1), "p90": round(p90_s, 1)},
            "reproducen_sin_llm": {"medidas": len(med), "reproducen": sum(1 for f in med if f["reproduce"]),
                                   "exitos": len(exitos)},
            "causas": causas}


def cmd_informe(_a) -> None:
    out: dict = {"modelos": {}}
    todas: list[dict] = []
    for alias in ("qwen", "mimo"):
        filas = [_fila(alias, t) for t in _muestra()]
        out["modelos"][alias] = {"resumen": resumen(filas), "tareas": filas}
        for f in filas:
            todas.append({**f, "alias": alias})
    (RESULTADOS / f"piloto{_sfx()}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    # muestra al azar de 30 veredictos para revisión manual (fuera del repo: trae capturas y respuestas)
    juzgadas = [f for f in todas if f["veredicto"] is not None and f["causa"] not in ("bloqueado", "requiere_cuenta", "tope_tokens")
                and (_carpeta(f["alias"], f["id"]) / "veredicto.json").is_file()]
    por_id = {t["id"]: t for t in lib.cargar_tareas()}
    random.Random(7).shuffle(juzgadas)
    rev = []
    for f in juzgadas[:30]:
        c = _carpeta(f["alias"], f["id"])
        rev.append({"tarea": f["id"], "enunciado": por_id[f["id"]]["ques"], "modelo": f["alias"], "juez": f["juez"],
                    "respuesta": (_leer(f["alias"], f["id"]) or {}).get("respuesta"), "veredicto": f["veredicto"],
                    "razon_del_juez": json.loads((c / "veredicto.json").read_text(encoding="utf-8")).get("texto", "")[:600],
                    "captura": str(c / "final_1.jpg")})
    (lib.RAIZ / f"revision{_sfx()}.json").write_text(json.dumps(rev, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    print(json.dumps({al: out["modelos"][al]["resumen"] for al in out["modelos"]}, ensure_ascii=False, indent=1))


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("muestra")
    for n in ("correr", "juzgar", "repro"):
        p = sp.add_parser(n)
        p.add_argument("--alias", nargs="+", default=["qwen", "mimo"], choices=("qwen", "mimo"))
        p.add_argument("--max-steps", type=int, default=15)
        p.add_argument("--tope", type=int, default=3_000_000)
        p.add_argument("--obs", default="", choices=("", "indexed", "indexed_ctx", "indexed_basic"))
    pi = sp.add_parser("informe")
    pi.add_argument("--obs", default="", choices=("", "indexed", "indexed_ctx", "indexed_basic"))
    a = ap.parse_args(argv)
    global OBS
    OBS = getattr(a, "obs", "") or ""
    {"muestra": cmd_muestra, "correr": cmd_correr, "juzgar": cmd_juzgar, "repro": cmd_repro, "informe": cmd_informe}[a.cmd](a)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
