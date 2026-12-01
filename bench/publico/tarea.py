"""Una tarea del banco público en su propio proceso: explorar (con LLM), repetir la receta sin LLM y responder.

    python -m bench.publico.tarea explorar --alias qwen --id Allrecipes--3 --out <carpeta> [--max-steps 15]
    python -m bench.publico.tarea repro    --alias qwen --id Allrecipes--3 --out <carpeta> --desde 2 --hasta 3

``run_tarea`` y ``repetir`` son importables (las pruebas las usan con un modelo doble y un sitio local).
Cada tarea usa su propio perfil y su carpeta de evidencia dentro de ``out``: nada se comparte entre tareas.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import time
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

from . import lib

ALTO_CAPTURA = 1400          # píxeles de alto de la captura que ve el juez (la parte de arriba de la página final)
ANCHO_CAPTURA = 1280


class Respuesta(BaseModel):
    respuesta: str = Field(description="Respuesta a la tarea, solo con lo que muestra la página. "
                                       "Si la página no la muestra, exactamente: NO_ENCONTRADO.")


def _jpeg_b64(png: Path, destino: Path) -> Optional[str]:
    """Recorta la parte de arriba de la captura, la baja a ANCHO_CAPTURA y la guarda en JPEG. Base64 o None."""
    try:
        from PIL import Image
        im = Image.open(png).convert("RGB")
        im = im.crop((0, 0, im.width, min(im.height, int(ALTO_CAPTURA * im.width / ANCHO_CAPTURA))))
        if im.width > ANCHO_CAPTURA:
            im = im.resize((ANCHO_CAPTURA, int(im.height * ANCHO_CAPTURA / im.width)))
        b = io.BytesIO()
        im.save(b, "JPEG", quality=80)
        destino.write_bytes(b.getvalue())
        return base64.b64encode(b.getvalue()).decode()
    except Exception:  # noqa: BLE001 — sin captura el juez usa solo el texto y se dice
        return None


def _config(out: Path):
    from talos import Config
    from talos.config import Headless
    return Config(headless=Headless.NEW, storage_dir=out / "perfil", evidence_dir=out / "ev")


def repetir(receta, out: Path, n: int, *, config=None) -> dict:
    """Corre la receta SIN LLM (``Talos`` sin modelo) y devuelve ``{ok, found, data, error, texto, titulo, url,
    captura_b64, segundos}``. La captura de la corrida n queda en ``out/final_<n>.jpg``."""
    from talos import RecipeRunner, Talos
    from talos.readable import to_markdown
    cfg = config or _config(out)
    t0 = time.time()
    try:
        res = RecipeRunner(Talos(config=cfg)).run(receta, query="")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "found": 0, "data": None, "error": f"{type(exc).__name__}: {exc!s:.200}", "texto": "",
                "titulo": "", "url": "", "captura_b64": None, "segundos": round(time.time() - t0, 1)}
    texto = titulo = ""
    url = getattr(res.evidence, "url", "") or ""
    b64 = None
    ev = res.evidence
    if ev is not None and ev.html_path and Path(ev.html_path).is_file():
        html = Path(ev.html_path).read_text(encoding="utf-8", errors="replace")
        try:
            doc = to_markdown(html, base_url=url, main_content=False, include_links=False, max_chars=12000)
            texto, titulo = doc.markdown, doc.title or ""
        except Exception:  # noqa: BLE001
            texto = ""
    if ev is not None and ev.screenshot_path and Path(ev.screenshot_path).is_file():
        b64 = _jpeg_b64(Path(ev.screenshot_path), out / f"final_{n}.jpg")
    return {"ok": bool(res.ok), "found": res.found, "data": res.data, "error": res.error, "texto": texto,
            "titulo": titulo, "url": url, "captura_b64": b64, "segundos": round(time.time() - t0, 1)}


def _causa_explore(note: str) -> str:
    if note == "arrived":
        return "llego"
    if note.startswith("give_up"):
        return "give_up"
    if note.startswith("exploración interrumpida") or note.startswith("el modelo no decidió"):
        return "error"
    return "pasos_agotados"


def run_tarea(tarea: dict, modelo: lib.MemoModelo, out: Path, *, max_steps: int = 15, config=None,
              observacion: str = "") -> dict:
    """Explora, repite una vez la receta (captura del estado final) y pide la respuesta. Nunca lanza."""
    from talos.agent import explore
    out.mkdir(parents=True, exist_ok=True)
    cfg = config or _config(out)
    r: dict[str, Any] = {"id": tarea["id"], "sitio": tarea["sitio"], "tipo": tarea["tipo"], "alias": getattr(modelo, "alias", ""),
                         "max_steps": max_steps, "bloqueo": None, "estado": "ok"}
    t0 = time.time()
    modelo.fase = "explore"
    try:
        ex = explore(tarea["ques"], tarea["web"], modelo, config=cfg, allow_mutation=False, max_steps=max_steps,
                     name=tarea["id"].replace("--", "_"), identity="t",
                     observation=observacion or "classic")      # sin la opción, la de antes (las corridas guardadas)
    except Exception as exc:  # noqa: BLE001 — un bug de Talos o del navegador: se cuenta como «error», no tumba el lote
        r.update(estado="error", nota=f"{type(exc).__name__}: {exc!s:.200}", segundos_explore=round(time.time() - t0, 1))
        return _cerrar(r, modelo, out, t0)
    r["segundos_explore"] = round(time.time() - t0, 1)
    r["nota"] = ex.note
    r["ok_explore"] = ex.ok
    r["llego"] = ex.note == "arrived"
    r["captcha_visto"] = bool(ex.recipe.requires_captcha)
    r["pasos_receta"] = len(ex.recipe.steps)
    r["campos"] = [f.name for f in ex.recipe.fields]
    r["acciones_ok"] = sum(1 for t in ex.transcript if t.get("ok"))
    r["acciones_fallidas"] = sum(1 for t in ex.transcript if t.get("ok") is False)
    r["acciones_rehusadas"] = sum(1 for t in ex.transcript if t.get("refused"))
    r["causa_explore"] = _causa_explore(ex.note)
    if observacion:      # la respuesta que el agente dio al llegar, solo si su cita está literal en la página (RN-02)
        r["observacion"] = observacion
        r["answer"], r["answer_quote"] = ex.answer, ex.answer_quote
    if not r["llego"] and lib.nota_de_bloqueo(ex.note):             # el agente dice que la página lo bloquea
        r["bloqueo"] = "nota_del_agente"
    r["transcript"] = ex.transcript
    try:
        ex.recipe.save(out / "receta.json")
    except Exception as exc:  # noqa: BLE001
        r["error_guardar"] = f"{type(exc).__name__}: {exc!s:.100}"
    # Si el explorador ya vio un reto y no llegó, no se vuelve a visitar el sitio (no insistir).
    if r["bloqueo"] or (r["captcha_visto"] and not r["llego"]):
        r["bloqueo"] = r["bloqueo"] or "captcha_visto"
        return _cerrar(r, modelo, out, t0)
    rp = repetir(ex.recipe, out, 1, config=cfg)
    r["replay1"] = {k: rp[k] for k in ("ok", "found", "data", "error", "url", "segundos")}
    r["hay_captura"] = rp["captura_b64"] is not None
    r["bloqueo"] = lib.detectar_bloqueo(rp["texto"], rp["titulo"], rp["url"])
    if r["bloqueo"]:
        return _cerrar(r, modelo, out, t0)
    modelo.fase = "respuesta"
    t1 = time.time()
    try:
        contenido = (f"TAREA: {tarea['ques']}\n\nDATOS EXTRAÍDOS POR LA RECETA: "
                     f"{json.dumps(rp['data'], ensure_ascii=False) if rp['data'] else '(ninguno)'}\n\n"
                     f"PÁGINA FINAL ({rp['url']}):\n{rp['texto'][:8000]}")
        ans = modelo.extract(contenido, Respuesta, "Responde la TAREA usando SOLO lo que muestran la página y los "
                             "datos. No inventes: si no aparece, responde NO_ENCONTRADO. Sé breve y concreto.")
        r["respuesta"] = ans.respuesta
    except Exception as exc:  # noqa: BLE001
        r["respuesta"] = ""
        r["error_respuesta"] = f"{type(exc).__name__}: {exc!s:.120}"
    r["segundos_respuesta"] = round(time.time() - t1, 1)
    return _cerrar(r, modelo, out, t0)


def _cerrar(r: dict, modelo: lib.MemoModelo, out: Path, t0: float) -> dict:
    r["segundos"] = round(time.time() - t0, 1)
    r["tokens"] = {"por_fase": modelo.por_fase, "reales": modelo.tokens_reales(), "aciertos_memo": modelo.aciertos,
                   "llamadas": modelo.llamadas}
    (out / "resultado.json").write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8", newline="\n")
    (out / "memo_nuevo.json").write_text(json.dumps(modelo.memo_nuevo, ensure_ascii=False), encoding="utf-8",
                                         newline="\n")
    return r


def _tarea_por_id(i: str) -> dict:
    for t in lib.cargar_tareas():
        if t["id"] == i:
            return t
    raise SystemExit(f"tarea desconocida: {i}")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("modo", choices=("explorar", "repro"))
    ap.add_argument("--alias", required=True)
    ap.add_argument("--id", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-steps", type=int, default=15)
    ap.add_argument("--observacion", default="")
    ap.add_argument("--desde", type=int, default=2)
    ap.add_argument("--hasta", type=int, default=3)
    a = ap.parse_args(argv)
    out = Path(a.out)
    tarea = _tarea_por_id(a.id)
    if a.modo == "explorar":
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from llm_api import modelo as mk
        m = lib.MemoModelo(mk(a.alias, extract_reasoning_effort="none"), a.alias, lib.cargar_memo(a.alias))
        r = run_tarea(tarea, m, out, max_steps=a.max_steps, observacion=a.observacion)
        print(json.dumps({k: r.get(k) for k in ("id", "estado", "nota", "bloqueo", "segundos")}, ensure_ascii=False))
        return 0
    from talos import Recipe
    receta = Recipe.load(out / "receta.json")
    reps = {}
    for n in range(a.desde, a.hasta + 1):
        rp = repetir(receta, out, n)
        rp.pop("captura_b64", None)
        rp["bloqueo"] = lib.detectar_bloqueo(rp.pop("texto"), rp.pop("titulo"), rp["url"])
        reps[str(n)] = rp
    (out / f"repro_{a.desde}_{a.hasta}.json").write_text(json.dumps(reps, ensure_ascii=False, indent=1),
                                                         encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
